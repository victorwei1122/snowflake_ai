from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import snowflake.connector

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.auth import connector_private_key_bytes, create_keypair_jwt, public_key_fingerprint
from app.config import load_settings


def _build_tools_payload(settings) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    tools: list[dict[str, Any]] = [
        {
            "tool_spec": {
                "type": "cortex_search",
                "name": "SearchOrders",
                "description": "Search the grounded TPCH order summaries indexed in Cortex Search.",
            }
        }
    ]
    tool_resources: dict[str, dict[str, Any]] = {
        "SearchOrders": {
            "search_service": settings.search_service_fqn,
            "title_column": "DOCUMENT_TITLE",
            "id_column": "DOC_ID",
            "max_results": 8,
            "columns_and_descriptions": {
                "ORDER_SUMMARY": {
                    "description": "Natural-language order summary containing customer, nation, date, status, total price, priority, segment, and comment.",
                    "type": "string",
                    "searchable": True,
                    "filterable": False,
                },
                "CUSTOMER_NAME": {
                    "description": "Customer name, for example Customer#000000001.",
                    "type": "string",
                    "searchable": False,
                    "filterable": True,
                },
                "NATION_NAME": {
                    "description": "Customer nation, for example GERMANY, BRAZIL, or CANADA.",
                    "type": "string",
                    "searchable": False,
                    "filterable": True,
                },
                "MARKET_SEGMENT": {
                    "description": "Customer market segment, such as BUILDING, AUTOMOBILE, or HOUSEHOLD.",
                    "type": "string",
                    "searchable": False,
                    "filterable": True,
                },
                "ORDER_STATUS": {
                    "description": "Order status code such as F, O, or P.",
                    "type": "string",
                    "searchable": False,
                    "filterable": True,
                },
                "ORDER_PRIORITY": {
                    "description": "Order priority such as 1-URGENT or 5-LOW.",
                    "type": "string",
                    "searchable": False,
                    "filterable": True,
                },
            },
        }
    }

    if settings.analyst_enabled:
        tools.append(
            {
                "tool_spec": {
                    "type": "cortex_analyst_text_to_sql",
                    "name": settings.analyst_tool_name,
                    "description": "Translate analytical questions into SQL over the TPCH order semantic view and execute them in Snowflake.",
                }
            }
        )
        analyst_resource: dict[str, Any] = {
            "execution_environment": {
                "type": "warehouse",
                "warehouse": settings.warehouse,
                "query_timeout": settings.analyst_query_timeout_seconds,
            }
        }
        if settings.analyst_semantic_view:
            analyst_resource["semantic_view"] = settings.analyst_semantic_view
        if settings.analyst_semantic_model_file:
            analyst_resource["semantic_model_file"] = settings.analyst_semantic_model_file
        tool_resources[settings.analyst_tool_name] = analyst_resource

    if settings.enable_web_search:
        tools.append(
            {
                "tool_spec": {
                    "type": "web_search",
                    "name": settings.web_search_tool_name,
                    "description": "Search the public web for recent information that is not present in Snowflake data.",
                }
            }
        )
        tool_resources[settings.web_search_tool_name] = {
            "max_results": settings.web_search_max_results,
        }

    if settings.generic_tool_enabled:
        tools.append(
            {
                "tool_spec": {
                    "type": "generic",
                    "name": settings.generic_tool_name,
                    "description": settings.generic_tool_description or "Invoke a custom Snowflake function or procedure.",
                    "input_schema": settings.generic_tool_input_schema(),
                }
            }
        )
        tool_resources[settings.generic_tool_name] = {
            "type": settings.generic_tool_resource_type,
            "execution_environment": {
                "type": "warehouse",
                "warehouse": settings.warehouse,
                "query_timeout": settings.generic_tool_query_timeout_seconds,
            },
            "identifier": settings.generic_tool_identifier,
        }

    return tools, tool_resources


def _build_instructions(settings) -> dict[str, Any]:
    orchestration_parts = [
        "Use Cortex Search for evidence-based lookup, retrieval, and grounded summaries over the indexed TPCH order documents."
    ]
    sample_questions = [
        {"question": "Which customer segments show the highest-value orders?"},
        {"question": "Summarize the most expensive orders from Germany."},
        {"question": "What order-status patterns show up in the indexed data?"},
    ]

    if settings.analyst_enabled:
        orchestration_parts.append(
            "Use Cortex Analyst for aggregation, ranking, averages, totals, time-series, and other structured analytical questions."
        )
        sample_questions.append(
            {"question": "Which market segment has the largest average order value?"}
        )

    if settings.enable_web_search:
        orchestration_parts.append(
            "Use Web Search only for fresh external information that cannot come from the TPCH sample data or other configured Snowflake tools."
        )
        sample_questions.append(
            {"question": "Compare this demo's TPCH findings with a recent public shipping trend you find on the web."}
        )

    if settings.generic_tool_enabled:
        orchestration_parts.append(
            f"Use {settings.generic_tool_name} when the user asks for a quick brief or direct lookup for one specific order id."
        )
        sample_questions.append(
            {"question": "Give me a short brief for order 42501."}
        )

    orchestration_parts.append(
        "If the available data or tools are insufficient, say so clearly instead of guessing."
    )

    return {
        "system": (
            "You are a grounded analytics assistant. Choose the most appropriate tool for the question, "
            "cite what the answer is based on in plain language, and do not invent unsupported facts."
        ),
        "response": (
            "Give concise answers. When you use retrieved or computed evidence, explain the basis briefly in plain language."
        ),
        "orchestration": " ".join(orchestration_parts),
        "sample_questions": sample_questions,
    }


def connect():
    # This connector session is used for SQL deployment steps: creating tables,
    # the Cortex Search service, and the Snowflake-backed chat history table.
    settings = load_settings()
    return snowflake.connector.connect(
        account=settings.account,
        user=settings.user,
        password=settings.password,
        private_key=connector_private_key_bytes(
            settings.private_key_path,
            settings.private_key_passphrase,
        ),
        role=settings.role,
        warehouse=settings.warehouse,
        database=settings.database,
        schema=settings.schema,
    )


def execute_statements() -> None:
    # The grounding table reshapes TPCH rows into natural-language documents so
    # Cortex Search can retrieve them semantically during agent execution.
    settings = load_settings()
    statements = [
        f"CREATE DATABASE IF NOT EXISTS {settings.database}",
        f"CREATE SCHEMA IF NOT EXISTS {settings.database}.{settings.schema}",
        f"USE DATABASE {settings.database}",
        f"USE SCHEMA {settings.schema}",
        f"""
        CREATE TABLE IF NOT EXISTS {settings.chat_history_table} (
            THREAD_ID STRING NOT NULL,
            MESSAGE_INDEX NUMBER NOT NULL,
            ROLE STRING NOT NULL,
            CONTENT_TEXT STRING,
            MESSAGE_JSON VARIANT,
            CREATED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP()
        )
        """,
        f"""
        CREATE OR REPLACE TABLE TPCH_ORDER_GROUNDING AS
        SELECT
            O.O_ORDERKEY::STRING AS DOC_ID,
            'Order ' || O.O_ORDERKEY::STRING AS DOCUMENT_TITLE,
            CONCAT(
                'Order ', O.O_ORDERKEY::STRING,
                ' was placed by customer ', C.C_NAME,
                ' from nation ', N.N_NAME,
                ' on ', TO_VARCHAR(O.O_ORDERDATE),
                '. Status: ', O.O_ORDERSTATUS,
                '. Total price: ', TO_VARCHAR(O.O_TOTALPRICE),
                '. Order priority: ', O.O_ORDERPRIORITY,
                '. Clerk: ', O.O_CLERK,
                '. Ship priority: ', O.O_SHIPPRIORITY::STRING,
                '. Market segment: ', C.C_MKTSEGMENT,
                '. Comment: ', O.O_COMMENT
            ) AS ORDER_SUMMARY,
            C.C_NAME AS CUSTOMER_NAME,
            N.N_NAME AS NATION_NAME,
            C.C_MKTSEGMENT AS MARKET_SEGMENT,
            O.O_ORDERDATE AS ORDER_DATE,
            O.O_TOTALPRICE AS TOTAL_PRICE,
            O.O_ORDERSTATUS AS ORDER_STATUS,
            O.O_ORDERPRIORITY AS ORDER_PRIORITY
        FROM SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.ORDERS O
        JOIN SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.CUSTOMER C
          ON O.O_CUSTKEY = C.C_CUSTKEY
        JOIN SNOWFLAKE_SAMPLE_DATA.TPCH_SF1.NATION N
          ON C.C_NATIONKEY = N.N_NATIONKEY
        QUALIFY ROW_NUMBER() OVER (ORDER BY O.O_TOTALPRICE DESC) <= 2500
        """,
        f"""
        CREATE OR REPLACE SEMANTIC VIEW {settings.semantic_view_name}
          TABLES (
            orders AS TPCH_ORDER_GROUNDING PRIMARY KEY (DOC_ID)
          )
          FACTS (
            orders.total_price AS TOTAL_PRICE
          )
          DIMENSIONS (
            orders.order_id AS DOC_ID,
            orders.document_title AS DOCUMENT_TITLE,
            orders.customer_name AS CUSTOMER_NAME,
            orders.nation_name AS NATION_NAME,
            orders.market_segment AS MARKET_SEGMENT,
            orders.order_status AS ORDER_STATUS,
            orders.order_priority AS ORDER_PRIORITY,
            orders.order_date AS ORDER_DATE
          )
          METRICS (
            orders.order_count AS COUNT(order_id),
            orders.total_order_value AS SUM(total_price),
            orders.avg_order_value AS AVG(total_price),
            orders.max_order_value AS MAX(total_price),
            orders.min_order_value AS MIN(total_price)
          )
          COMMENT = 'Semantic view over TPCH grounded orders for Cortex Analyst demos.'
          AI_SQL_GENERATION 'Use this semantic view for TPCH order analytics. DOC_ID is the order id. TOTAL_PRICE is the order value. ORDER_DATE is the order date. CUSTOMER_NAME, NATION_NAME, MARKET_SEGMENT, ORDER_STATUS, and ORDER_PRIORITY are the main slicing dimensions.'
          AI_QUESTION_CATEGORIZATION 'Use this semantic view for ranking, aggregation, grouping, average, count, total, minimum, and maximum questions about TPCH orders.'
        """,
        f"""
        CREATE OR REPLACE CORTEX SEARCH SERVICE {settings.search_service}
          ON ORDER_SUMMARY
          ATTRIBUTES CUSTOMER_NAME, NATION_NAME, MARKET_SEGMENT, ORDER_STATUS, ORDER_PRIORITY
          WAREHOUSE = {settings.warehouse}
          TARGET_LAG = '1 day'
        AS
        SELECT
          DOC_ID,
          DOCUMENT_TITLE,
          ORDER_SUMMARY,
          CUSTOMER_NAME,
          NATION_NAME,
          MARKET_SEGMENT,
          ORDER_STATUS,
          ORDER_PRIORITY
        FROM TPCH_ORDER_GROUNDING
        """,
        f"""
        CREATE OR REPLACE FUNCTION {settings.demo_generic_function_name}(ORDER_ID STRING)
        RETURNS STRING
        LANGUAGE SQL
        COMMENT = 'Return a compact text brief for one TPCH order id.'
        AS
        $$
            COALESCE(
                (
                    SELECT CONCAT(
                        'Order ', DOC_ID,
                        ' belongs to ', CUSTOMER_NAME,
                        ' in ', NATION_NAME,
                        ', segment ', MARKET_SEGMENT,
                        ', dated ', TO_VARCHAR(ORDER_DATE),
                        ', status ', ORDER_STATUS,
                        ', priority ', ORDER_PRIORITY,
                        ', total price ', TO_VARCHAR(TOTAL_PRICE),
                        '.'
                    )
                    FROM TPCH_ORDER_GROUNDING
                    WHERE DOC_ID = ORDER_ID
                ),
                CONCAT('No TPCH order was found for order id ', ORDER_ID, '.')
            )
        $$
        """,
    ]

    with connect() as conn:
        with conn.cursor() as cur:
            for statement in statements:
                print(f"\n--- Executing ---\n{statement.strip()}\n")
                cur.execute(statement)


def create_or_replace_agent() -> None:
    # Agent creation still goes through the REST API because that endpoint works
    # in this account, even though the REST run endpoint did not.
    settings = load_settings()
    token = create_keypair_jwt(
        account_identifier=settings.account_identifier,
        user=settings.user,
        private_key_path=settings.private_key_path,
        passphrase=settings.private_key_passphrase,
    )
    tools, tool_resources = _build_tools_payload(settings)
    payload = {
        "name": settings.agent_name,
        "comment": "Grounded demo agent over Snowflake sample TPCH orders.",
        "instructions": _build_instructions(settings),
        "orchestration": {
            "budget": {
                "seconds": 60,
                "tokens": 12000,
            }
        },
        "tools": tools,
        "tool_resources": tool_resources,
    }

    url = (
        f"{settings.account_host}/api/v2/databases/{settings.database}"
        f"/schemas/{settings.schema}/agents?createMode=orReplace"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT",
    }

    response = httpx.post(url, headers=headers, json=payload, timeout=180.0)
    response.raise_for_status()
    print("\n--- Agent created/updated ---")
    print(json.dumps(response.json(), indent=2))


def main() -> None:
    settings = load_settings()
    print(f"Deploying Snowflake assets to {settings.database}.{settings.schema}")
    print(f"Agent: {settings.agent_name}")
    print(f"Search service: {settings.search_service}")
    print(f"Chat history table: {settings.chat_history_table}")
    print(f"Semantic view: {settings.semantic_view_name}")
    print(f"Demo generic function: {settings.demo_generic_function_name}")
    print(f"Enabled agent tools: {', '.join(settings.enabled_tool_labels())}")
    print(f"Public key fingerprint: {public_key_fingerprint(settings.private_key_path, settings.private_key_passphrase)}")
    execute_statements()
    create_or_replace_agent()


if __name__ == "__main__":
    main()
