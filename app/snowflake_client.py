from __future__ import annotations

import json
from threading import Lock
from typing import Any

import snowflake.connector

from app.auth import connector_private_key_bytes
from app.config import Settings


def _extract_text(value: Any) -> str:
    # DATA_AGENT_RUN returns a JSON structure with mixed content blocks.
    # For the UI we currently surface only the assistant's plain-text blocks.
    if isinstance(value, dict):
        chunks: list[str] = []
        for item in value.get("content", []):
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                chunks.append(item["text"].strip())
        if chunks:
            return "\n\n".join(chunk for chunk in chunks if chunk)
    return "No assistant text was returned."


class SnowflakeSqlClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._conn = None
        self._lock = Lock()

    def _connect(self):
        # Keep the connector session alive so repeat prompts do not pay the full
        # connect/auth/bootstrap cost every single time.
        return snowflake.connector.connect(
            account=self.settings.account,
            user=self.settings.user,
            password=self.settings.password,
            private_key=connector_private_key_bytes(
                self.settings.private_key_path,
                self.settings.private_key_passphrase,
            ),
            role=self.settings.role,
            warehouse=self.settings.warehouse,
            database=self.settings.database,
            schema=self.settings.schema,
            client_session_keep_alive=True,
        )

    def _get_connection(self):
        # Reuse a single connector session when possible, but transparently heal
        # it if Snowflake has expired or closed the session.
        if self._conn is None:
            self._conn = self._connect()
            return self._conn

        try:
            self._conn.cursor().execute("SELECT 1")
        except Exception:
            self._conn = self._connect()
        return self._conn

    def load_thread_history(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT ROLE, CONTENT_TEXT
                    FROM {self.settings.chat_history_table}
                    WHERE THREAD_ID = %s
                    ORDER BY MESSAGE_INDEX
                    """,
                    (thread_id,),
                )
                rows = cur.fetchall()

        return [
            {
                "role": role,
                "content": [{"type": "text", "text": content_text}],
            }
            for role, content_text in rows
        ]

    def save_thread_messages(
        self,
        *,
        thread_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        if not messages:
            return

        # Message ordering lives in Snowflake so the app can restart without
        # losing context. We compute the next index server-side to avoid trusting
        # any browser state for sequence integrity.
        with self._lock:
            conn = self._get_connection()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COALESCE(MAX(MESSAGE_INDEX), 0) FROM {self.settings.chat_history_table} WHERE THREAD_ID = %s",
                    (thread_id,),
                )
                start_index = cur.fetchone()[0]

                for offset, message in enumerate(messages, start=1):
                    text_blocks = [
                        block.get("text", "")
                        for block in message.get("content", [])
                        if isinstance(block, dict) and block.get("type") == "text"
                    ]
                    cur.execute(
                        f"""
                        INSERT INTO {self.settings.chat_history_table}
                          (THREAD_ID, MESSAGE_INDEX, ROLE, CONTENT_TEXT, MESSAGE_JSON)
                        SELECT %s, %s, %s, %s, PARSE_JSON(%s)
                        """,
                        (
                            thread_id,
                            start_index + offset,
                            message.get("role"),
                            "\n\n".join(part for part in text_blocks if part),
                            json.dumps(message),
                        ),
                    )

    def run_agent(
        self,
        *,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        # DATA_AGENT_RUN is stateless, so the caller must supply the context that
        # should act as memory for this turn.
        body = {
            "messages": messages,
            "stream": False,
        }
        with self._lock:
            conn = self._get_connection()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT SNOWFLAKE.CORTEX.DATA_AGENT_RUN(%s, %s)",
                    (self.settings.agent_fqn, json.dumps(body)),
                )
                row = cur.fetchone()

        raw = row[0]
        if isinstance(raw, str):
            data = json.loads(raw)
        else:
            data = raw

        return {
            "raw": data,
            "assistant_text": _extract_text(data),
        }
