# Snowflake Cortex Agent Demo

This repo builds a grounded Snowflake Cortex Agent and a local Dockerized UI for chatting with it.

By default the agent uses Cortex Search, and the deployment script can now also attach optional Cortex Analyst, Web Search, and Generic custom tools through environment variables.

The current architecture has two distinct halves:

1. Snowflake deployment
   Creates a grounding table from `SNOWFLAKE_SAMPLE_DATA`, a Cortex Search service, a Snowflake-persisted chat history table, and a Cortex Agent definition with configurable optional tools.
2. Local app
   Runs a FastAPI UI in Docker, sends prompts to Snowflake, and renders the returned markdown-like answer in a cleaner chat interface.

## What is the best memory model here?

The most practical option for this project is:

- keep the agent execution in Snowflake
- persist conversation history in a Snowflake table
- on each turn, load recent history from Snowflake and resend that context to `SNOWFLAKE.CORTEX.DATA_AGENT_RUN`

Why this is the best fit for this repo:

- it survives app restarts and Docker restarts
- it keeps all conversation state in the same Snowflake environment as the agent
- it does not depend on the REST thread APIs that were not supported in this account for agent runs
- it is simple to inspect, audit, and extend later with summaries or retention rules

Important nuance:

- the agent is still effectively stateless at run time
- “memory” is implemented by replaying recent messages from the persisted Snowflake history table
- this is durable memory, but not native server-side thread memory managed by Snowflake’s REST thread model

## Architecture

```mermaid
flowchart LR
    U[Browser UI<br/>localhost:8000] --> A[FastAPI App<br/>Docker container]
    A --> H[(Snowflake Chat History<br/>AI_AGENT.PUBLIC.AGENT_CHAT_HISTORY)]
    A --> R[DATA_AGENT_RUN]
    R --> G[Cortex Agent<br/>TPCH_GROUNDED_AGENT]
    G --> S[Cortex Search Service<br/>TPCH_ORDER_SEARCH]
    G --> V[Semantic View<br/>TPCH_ORDER_SEMANTIC_VIEW]
    G --> F[Generic Function<br/>GET_ORDER_BRIEF]
    G -. optional .-> W[Web Search]
    S --> T[(Grounding Table<br/>TPCH_ORDER_GROUNDING)]
    V --> T
    F --> T
    A --> U
```

Snowflake wiring in this repo:

- `TPCH_ORDER_GROUNDING` is the shared base table built from `SNOWFLAKE_SAMPLE_DATA.TPCH_SF1`.
- `TPCH_ORDER_SEARCH` indexes `ORDER_SUMMARY` from that table for semantic retrieval.
- `TPCH_ORDER_SEMANTIC_VIEW` exposes the same dataset as dimensions, facts, and metrics for Cortex Analyst.
- `GET_ORDER_BRIEF(order_id)` is a demo SQL UDF that turns one order id into a compact text summary.
- `TPCH_GROUNDED_AGENT` is created with tool definitions that point at those Snowflake objects.
- `SNOWFLAKE.CORTEX.DATA_AGENT_RUN(...)` executes the agent, while chat history is persisted separately in `AGENT_CHAT_HISTORY`.

## Request Flow

```text
User prompt
  ->
Browser sends {thread_id, message}
  ->
FastAPI loads prior turns from AI_AGENT.PUBLIC.AGENT_CHAT_HISTORY
  ->
FastAPI appends the new user message
  ->
FastAPI sends only the most recent N turns to SNOWFLAKE.CORTEX.DATA_AGENT_RUN
  ->
Snowflake agent chooses the best configured tool:
  - Cortex Search -> TPCH_ORDER_SEARCH -> TPCH_ORDER_GROUNDING
  - Cortex Analyst -> TPCH_ORDER_SEMANTIC_VIEW
  - Generic Tool -> GET_ORDER_BRIEF
  - optional Web Search -> public web
  ->
Snowflake model returns an answer
  ->
FastAPI saves both the user message and assistant reply back to the history table
  ->
UI renders formatted markdown/table output
```

```mermaid
sequenceDiagram
    participant User
    participant UI as Browser UI
    participant API as FastAPI App
    participant Hist as Snowflake History Table
    participant Run as DATA_AGENT_RUN
    participant Agent as Cortex Agent
    participant Search as Cortex Search
    participant Analyst as Cortex Analyst
    participant Generic as Generic Tool
    participant Web as Web Search
    participant Ground as TPCH_ORDER_GROUNDING
    participant View as TPCH_ORDER_SEMANTIC_VIEW
    participant Func as GET_ORDER_BRIEF

    User->>UI: Enter prompt
    UI->>API: POST /api/chat {thread_id, message}
    API->>Hist: Load prior messages for thread_id
    Hist-->>API: Prior conversation turns
    API->>Run: Call DATA_AGENT_RUN with recent turns
    Run->>Agent: Execute agent
    alt Retrieval question
        Agent->>Search: Retrieve grounded documents
        Search->>Ground: Search order summaries
        Ground-->>Search: Matching TPCH order rows
        Search-->>Agent: Relevant TPCH order summaries
    else Analytical question
        Agent->>Analyst: Generate and run SQL
        Analyst->>View: Query semantic view
        View-->>Analyst: Aggregated result set
        Analyst-->>Agent: Structured analytics result
    else One-order brief
        Agent->>Generic: Invoke custom tool
        Generic->>Func: Call GET_ORDER_BRIEF(order_id)
        Func->>Ground: Lookup matching order
        Ground-->>Func: Order details
        Func-->>Generic: Compact text brief
        Generic-->>Agent: Tool result
    else Fresh external context
        Agent->>Web: Search public web
        Web-->>Agent: Recent external results
    end
    Agent-->>Run: Final grounded answer
    Run-->>API: JSON response
    API->>Hist: Save user + assistant messages
    API-->>UI: response, elapsed_ms, thread_id
    UI-->>User: Render formatted answer
```

## Snowflake Objects Created

- `AI_AGENT.PUBLIC.TPCH_ORDER_GROUNDING`
  Natural-language grounding documents built from TPCH sample orders.
- `AI_AGENT.PUBLIC.TPCH_ORDER_SEARCH`
  Cortex Search service over `ORDER_SUMMARY`.
- `AI_AGENT.PUBLIC.AGENT_CHAT_HISTORY`
  Persistent conversation storage used by the app.
- `AI_AGENT.PUBLIC.TPCH_GROUNDED_AGENT`
  The Cortex Agent definition.

Optional tool resources can also be attached to the agent definition:

- Cortex Analyst via a semantic view or staged semantic model file
- Web Search with a configurable result cap
- Generic tool backed by a Snowflake function or procedure

This repo now creates two extra demo objects automatically during deploy:

- `AI_AGENT.PUBLIC.TPCH_ORDER_SEMANTIC_VIEW`
  A semantic view over the TPCH grounding table for Cortex Analyst questions.
- `AI_AGENT.PUBLIC.GET_ORDER_BRIEF`
  A demo SQL UDF that returns a compact one-order brief for the Generic tool.

How those objects are wired into the agent:

- Tool `SearchOrders` points to `AI_AGENT.PUBLIC.TPCH_ORDER_SEARCH`.
- Tool `OrderAnalyst` points to `AI_AGENT.PUBLIC.TPCH_ORDER_SEMANTIC_VIEW` and uses the configured warehouse as its execution environment.
- Tool `CustomTool` points to `AI_AGENT.PUBLIC.GET_ORDER_BRIEF`.
- Tool `WebSearch` is only added if `SNOWFLAKE_ENABLE_WEB_SEARCH=true`.

## Why the app uses SQL instead of the REST run endpoint

In this account:

- agent creation through the REST API worked
- agent execution through the REST `:run` endpoint returned `390400 Bad request; operation not supported`
- `SNOWFLAKE.CORTEX.DATA_AGENT_RUN(...)` worked

So the project uses:

- REST for create/update agent definition
- SQL for running the deployed agent

## Repository Walkthrough

### App files

- [app/config.py](/Users/zihanwei/Desktop/projects/snowflake_ai/app/config.py:1)
  Loads environment variables and computes fully qualified object names.
- [app/auth.py](/Users/zihanwei/Desktop/projects/snowflake_ai/app/auth.py:1)
  Handles Snowflake key-pair auth helpers and JWT creation for REST calls.
- [app/snowflake_client.py](/Users/zihanwei/Desktop/projects/snowflake_ai/app/snowflake_client.py:1)
  Reuses the Snowflake connection, runs the agent, and persists chat history.
- [app/main.py](/Users/zihanwei/Desktop/projects/snowflake_ai/app/main.py:1)
  FastAPI routes for the UI and chat API.
- [app/static/app.js](/Users/zihanwei/Desktop/projects/snowflake_ai/app/static/app.js:1)
  Browser-side chat logic and markdown/table rendering.
- [app/static/styles.css](/Users/zihanwei/Desktop/projects/snowflake_ai/app/static/styles.css:1)
  Visual design for the local UI.

### Deployment files

- [scripts/deploy_snowflake.py](/Users/zihanwei/Desktop/projects/snowflake_ai/scripts/deploy_snowflake.py:1)
  Creates database objects and registers the agent definition.
- [sql/register_public_key.sql](/Users/zihanwei/Desktop/projects/snowflake_ai/sql/register_public_key.sql:1)
  Helper SQL to attach your generated public key to your Snowflake user.

## Key Management

Private keys must never be committed.

This repo ignores everything under `keys/` except `keys/.gitkeep`:

```gitignore
keys/*
!keys/.gitkeep
```

That means each developer should generate their own key pair locally and place it at:

```text
keys/snowflake_rsa_key.p8
keys/snowflake_rsa_key.pub
```

Do not reuse someone else’s private key.

## Generate Your Own Key Pair

Example:

```bash
openssl genrsa -aes256 -out keys/snowflake_rsa_key.p8 2048
openssl rsa -in keys/snowflake_rsa_key.p8 -pubout -out keys/snowflake_rsa_key.pub
```

Then register the public key on your Snowflake user and point `.env` at the same file path.

## Configuration

Copy `.env.example` to `.env` and fill in your own Snowflake details.

Key fields:

```env
SNOWFLAKE_ACCOUNT=your-account
SNOWFLAKE_USER=your-user
SNOWFLAKE_ROLE=your-role
SNOWFLAKE_WAREHOUSE=your-warehouse
SNOWFLAKE_DATABASE=AI_AGENT
SNOWFLAKE_SCHEMA=PUBLIC
SNOWFLAKE_AGENT_NAME=TPCH_GROUNDED_AGENT
SNOWFLAKE_SEARCH_SERVICE=TPCH_ORDER_SEARCH
SNOWFLAKE_CHAT_HISTORY_TABLE=AGENT_CHAT_HISTORY
SNOWFLAKE_SEMANTIC_VIEW_NAME=TPCH_ORDER_SEMANTIC_VIEW
SNOWFLAKE_DEMO_GENERIC_FUNCTION_NAME=GET_ORDER_BRIEF
SNOWFLAKE_PRIVATE_KEY_PATH=keys/snowflake_rsa_key.p8
SNOWFLAKE_PRIVATE_KEY_PASSPHRASE=your-passphrase
```

Optional tool settings:

```env
# Cortex Analyst: enabled out of the box against the deployed semantic view
SNOWFLAKE_ANALYST_TOOL_NAME=OrderAnalyst
SNOWFLAKE_ANALYST_SEMANTIC_VIEW=AI_AGENT.PUBLIC.TPCH_ORDER_SEMANTIC_VIEW
# optional alternative instead of SNOWFLAKE_ANALYST_SEMANTIC_VIEW
SNOWFLAKE_ANALYST_SEMANTIC_MODEL_FILE=@AI_AGENT.PUBLIC.SEMANTIC_STAGE/orders.yaml
SNOWFLAKE_ANALYST_QUERY_TIMEOUT_SECONDS=60

# Web Search
SNOWFLAKE_ENABLE_WEB_SEARCH=false
SNOWFLAKE_WEB_SEARCH_TOOL_NAME=WebSearch
SNOWFLAKE_WEB_SEARCH_MAX_RESULTS=8

# Generic custom function or procedure: enabled out of the box against the demo UDF
SNOWFLAKE_GENERIC_TOOL_NAME=CustomTool
SNOWFLAKE_GENERIC_TOOL_DESCRIPTION=Fetch a compact Snowflake-generated brief for a specific TPCH order id.
SNOWFLAKE_GENERIC_TOOL_RESOURCE_TYPE=function
SNOWFLAKE_GENERIC_TOOL_IDENTIFIER=AI_AGENT.PUBLIC.GET_ORDER_BRIEF
SNOWFLAKE_GENERIC_TOOL_INPUT_SCHEMA_JSON={"type":"object","properties":{"order_id":{"type":"string","description":"TPCH order id"}},"required":["order_id"]}
SNOWFLAKE_GENERIC_TOOL_QUERY_TIMEOUT_SECONDS=60
```

Notes:

- Analyst is enabled only when `SNOWFLAKE_ANALYST_SEMANTIC_VIEW` or `SNOWFLAKE_ANALYST_SEMANTIC_MODEL_FILE` is set.
- By default this repo sets `SNOWFLAKE_ANALYST_SEMANTIC_VIEW` to the semantic view created by the deploy script.
- Web Search requires account-level enablement in Snowflake.
- By default this repo enables the Generic tool against the deployed `GET_ORDER_BRIEF` SQL function.
- For current Cortex Agents REST payloads, Analyst SQL execution is configured via the Analyst tool resource `execution_environment` rather than a separate tool spec in this repo.

## Deploy

Install dependencies:

```bash
python3 -m pip install -r requirements.txt
```

Deploy Snowflake objects:

```bash
python3 scripts/deploy_snowflake.py
```

Run the local UI:

```bash
docker compose up --build
```

Then open:

```text
http://localhost:8000
```

## How memory works now

### Persisted memory flow

```text
thread_id in browser
  ->
history rows in AGENT_CHAT_HISTORY
  ->
latest turns loaded by FastAPI
  ->
recent turns sent into DATA_AGENT_RUN
  ->
assistant answer stored back in AGENT_CHAT_HISTORY
```

```mermaid
flowchart TD
    A[User prompt] --> B[Browser keeps thread_id]
    B --> C[FastAPI loads thread history from Snowflake]
    C --> D[Append latest user message]
    D --> E[Trim to recent N messages]
    E --> F[Call SNOWFLAKE.CORTEX.DATA_AGENT_RUN]
    F --> G[Cortex Agent retrieves from Cortex Search]
    G --> H[Grounded response returned]
    H --> I[Persist user and assistant turns to Snowflake]
    I --> J[Render markdown and table output in UI]
```

### What survives a restart

- browser refresh: yes, as long as the page still has the same `thread_id`
- FastAPI restart: yes, history is in Snowflake
- Docker restart: yes, history is in Snowflake
- Snowflake table deletion: no

## Performance notes

The slowest part is still Snowflake-side execution:

- Cortex Search retrieval
- model reasoning
- answer generation

This repo now reduces extra overhead by:

- reusing a Snowflake connector session
- truncating the replayed conversation to the most recent turns
- persisting history in Snowflake instead of only app memory

The project now supports a hybrid tool setup:

- Cortex Search for grounded document-style retrieval
- Cortex Analyst for aggregation and structured analytical prompts
- Web Search for fresh external context
- Generic tools for your own Snowflake functions or procedures

Out of the box after `python3 scripts/deploy_snowflake.py`, the demo agent is ready for prompts like:

- `Which market segment has the highest average order value?`
- `Count orders by nation and show the top 5.`
- `Give me a short brief for order 42501.`

Useful future upgrades would be:

- store a running conversation summary in Snowflake and send that instead of many raw turns
- create and deploy a first-class semantic view for TPCH so Analyst works out of the box
- add routing telemetry so the UI shows which tool the agent chose for each answer
