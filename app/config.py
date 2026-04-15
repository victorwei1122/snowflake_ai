from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _optional(name: str, default: str) -> str:
    return os.getenv(name, default)


def _optional_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _optional_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return int(value)


@dataclass(frozen=True)
class Settings:
    # These values define which Snowflake account and objects the app targets.
    account: str
    account_identifier: str
    account_host: str
    user: str
    password: str | None
    role: str
    warehouse: str
    database: str
    schema: str
    agent_name: str
    search_service: str
    chat_history_table: str
    semantic_view_name: str
    demo_generic_function_name: str
    analyst_tool_name: str
    analyst_semantic_view: str | None
    analyst_semantic_model_file: str | None
    analyst_query_timeout_seconds: int
    enable_web_search: bool
    web_search_tool_name: str
    web_search_max_results: int
    generic_tool_name: str
    generic_tool_description: str | None
    generic_tool_resource_type: str | None
    generic_tool_identifier: str | None
    generic_tool_input_schema_json: str | None
    generic_tool_query_timeout_seconds: int
    private_key_path: Path
    private_key_passphrase: str | None
    app_host: str
    app_port: int

    @property
    def agent_fqn(self) -> str:
        return f"{self.database}.{self.schema}.{self.agent_name}"

    @property
    def search_service_fqn(self) -> str:
        return f"{self.database}.{self.schema}.{self.search_service}"

    @property
    def chat_history_table_fqn(self) -> str:
        return f"{self.database}.{self.schema}.{self.chat_history_table}"

    @property
    def semantic_view_fqn(self) -> str:
        return f"{self.database}.{self.schema}.{self.semantic_view_name}"

    @property
    def demo_generic_function_fqn(self) -> str:
        return f"{self.database}.{self.schema}.{self.demo_generic_function_name}"

    @property
    def analyst_enabled(self) -> bool:
        return bool(self.analyst_semantic_view or self.analyst_semantic_model_file)

    @property
    def generic_tool_enabled(self) -> bool:
        return bool(
            self.generic_tool_identifier
            and self.generic_tool_resource_type
            and self.generic_tool_input_schema_json
        )

    def enabled_tool_labels(self) -> list[str]:
        labels = ["Cortex Search"]
        if self.analyst_enabled:
            labels.append("Cortex Analyst")
        if self.enable_web_search:
            labels.append("Web Search")
        if self.generic_tool_enabled:
            labels.append("Generic Tool")
        return labels

    def generic_tool_input_schema(self) -> dict[str, Any] | None:
        if not self.generic_tool_input_schema_json:
            return None
        return json.loads(self.generic_tool_input_schema_json)


def load_settings() -> Settings:
    account = _required("SNOWFLAKE_ACCOUNT")
    account_identifier = os.getenv("SNOWFLAKE_ACCOUNT_IDENTIFIER", account)
    account_host = os.getenv(
        "SNOWFLAKE_ACCOUNT_HOST",
        f"https://{account}.snowflakecomputing.com",
    )
    settings = Settings(
        account=account,
        account_identifier=account_identifier,
        account_host=account_host.rstrip("/"),
        user=_required("SNOWFLAKE_USER"),
        password=os.getenv("SNOWFLAKE_PASSWORD") or None,
        role=_optional("SNOWFLAKE_ROLE", "ACCOUNTADMIN"),
        warehouse=_required("SNOWFLAKE_WAREHOUSE"),
        database=_optional("SNOWFLAKE_DATABASE", "CORTEX_AGENT_DEMO"),
        schema=_optional("SNOWFLAKE_SCHEMA", "PUBLIC"),
        agent_name=_optional("SNOWFLAKE_AGENT_NAME", "TPCH_GROUNDED_AGENT"),
        search_service=_optional("SNOWFLAKE_SEARCH_SERVICE", "TPCH_ORDER_SEARCH"),
        chat_history_table=_optional("SNOWFLAKE_CHAT_HISTORY_TABLE", "AGENT_CHAT_HISTORY"),
        semantic_view_name=_optional("SNOWFLAKE_SEMANTIC_VIEW_NAME", "TPCH_ORDER_SEMANTIC_VIEW"),
        demo_generic_function_name=_optional("SNOWFLAKE_DEMO_GENERIC_FUNCTION_NAME", "GET_ORDER_BRIEF"),
        analyst_tool_name=_optional("SNOWFLAKE_ANALYST_TOOL_NAME", "OrderAnalyst"),
        analyst_semantic_view=(
            os.getenv("SNOWFLAKE_ANALYST_SEMANTIC_VIEW")
            or f"{_optional('SNOWFLAKE_DATABASE', 'CORTEX_AGENT_DEMO')}.{_optional('SNOWFLAKE_SCHEMA', 'PUBLIC')}.{_optional('SNOWFLAKE_SEMANTIC_VIEW_NAME', 'TPCH_ORDER_SEMANTIC_VIEW')}"
        ),
        analyst_semantic_model_file=os.getenv("SNOWFLAKE_ANALYST_SEMANTIC_MODEL_FILE") or None,
        analyst_query_timeout_seconds=_optional_int("SNOWFLAKE_ANALYST_QUERY_TIMEOUT_SECONDS", 60),
        enable_web_search=_optional_bool("SNOWFLAKE_ENABLE_WEB_SEARCH", False),
        web_search_tool_name=_optional("SNOWFLAKE_WEB_SEARCH_TOOL_NAME", "WebSearch"),
        web_search_max_results=_optional_int("SNOWFLAKE_WEB_SEARCH_MAX_RESULTS", 8),
        generic_tool_name=_optional("SNOWFLAKE_GENERIC_TOOL_NAME", "CustomTool"),
        generic_tool_description=(
            os.getenv("SNOWFLAKE_GENERIC_TOOL_DESCRIPTION")
            or "Fetch a compact Snowflake-generated brief for a specific TPCH order id."
        ),
        generic_tool_resource_type=os.getenv("SNOWFLAKE_GENERIC_TOOL_RESOURCE_TYPE") or "function",
        generic_tool_identifier=(
            os.getenv("SNOWFLAKE_GENERIC_TOOL_IDENTIFIER")
            or f"{_optional('SNOWFLAKE_DATABASE', 'CORTEX_AGENT_DEMO')}.{_optional('SNOWFLAKE_SCHEMA', 'PUBLIC')}.{_optional('SNOWFLAKE_DEMO_GENERIC_FUNCTION_NAME', 'GET_ORDER_BRIEF')}"
        ),
        generic_tool_input_schema_json=(
            os.getenv("SNOWFLAKE_GENERIC_TOOL_INPUT_SCHEMA_JSON")
            or '{"type":"object","properties":{"order_id":{"type":"string","description":"TPCH order identifier such as 12345."}},"required":["order_id"]}'
        ),
        generic_tool_query_timeout_seconds=_optional_int("SNOWFLAKE_GENERIC_TOOL_QUERY_TIMEOUT_SECONDS", 60),
        private_key_path=Path(_required("SNOWFLAKE_PRIVATE_KEY_PATH")),
        private_key_passphrase=os.getenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or None,
        app_host=_optional("APP_HOST", "0.0.0.0"),
        app_port=int(_optional("APP_PORT", "8000")),
    )

    if settings.analyst_semantic_view and settings.analyst_semantic_model_file:
        raise RuntimeError(
            "Provide only one of SNOWFLAKE_ANALYST_SEMANTIC_VIEW or "
            "SNOWFLAKE_ANALYST_SEMANTIC_MODEL_FILE."
        )

    if settings.generic_tool_resource_type and settings.generic_tool_resource_type not in {"function", "procedure"}:
        raise RuntimeError(
            "SNOWFLAKE_GENERIC_TOOL_RESOURCE_TYPE must be 'function' or 'procedure'."
        )

    generic_parts = [
        settings.generic_tool_resource_type,
        settings.generic_tool_identifier,
        settings.generic_tool_input_schema_json,
    ]
    if any(generic_parts) and not all(generic_parts):
        raise RuntimeError(
            "To enable the generic tool, set SNOWFLAKE_GENERIC_TOOL_RESOURCE_TYPE, "
            "SNOWFLAKE_GENERIC_TOOL_IDENTIFIER, and SNOWFLAKE_GENERIC_TOOL_INPUT_SCHEMA_JSON."
        )

    if settings.generic_tool_input_schema_json:
        try:
            schema = settings.generic_tool_input_schema()
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "SNOWFLAKE_GENERIC_TOOL_INPUT_SCHEMA_JSON must be valid JSON."
            ) from exc
        if not isinstance(schema, dict):
            raise RuntimeError(
                "SNOWFLAKE_GENERIC_TOOL_INPUT_SCHEMA_JSON must decode to a JSON object."
            )

    return settings
