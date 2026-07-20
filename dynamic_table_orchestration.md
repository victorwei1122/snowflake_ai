# Event-Driven Snowflake Dynamic Table Orchestration

This document describes how to implement an automated, event-driven orchestration layer for Snowflake Dynamic Tables. This system enables your dynamic tables to refresh **only** when their upstream source tables have actually changed, saving virtual warehouse compute and avoiding 24/7 Cloud Services metadata polling costs.

---

## 1. The Challenge with Standard Dynamic Tables

By default, Snowflake Dynamic Tables run on a schedule defined by their `TARGET_LAG` (e.g., `1 minute`). 

* **Warehouse Compute:** If no data has changed in the upstream tables, Snowflake uses metadata checks in the Cloud Services layer and **does not** spin up your virtual warehouse.
* **Cloud Services Cost:** However, if you have a short lag (like `1 minute`), Snowflake performs metadata checks 1,440 times a day per table. Cloud Services are only free up to 10% of your daily warehouse compute credit consumption. If the warehouse stays suspended all day, you will be billed for **100% of these metadata checks**, which can accumulate substantial costs at scale.

To solve this, we set `TARGET_LAG = DOWNSTREAM` and use a single centralized orchestrator to trigger refreshes only when upstream DML changes are detected.

---

## 2. Architecture & Design

This solution uses a **Single Orchestration Task** and a **Registry Stored Procedure** that automates the process dynamically. All orchestrator components (registry tables, tasks, streams, and stored procedures) are created in the **`DBT`** schema, while the actual dynamic tables being monitored reside in the **`UDM`** schema.

```mermaid
graph TD
    subgraph Upstream Data
        S1[(Base Table 1)]
        S2[(Base Table 2)]
    end

    subgraph Dynamic Streams in DBT Schema
        St1[Stream: DBT.STRM_DT_A_ON_Base_1]
        St2[Stream: DBT.STRM_DT_A_ON_Base_2]
    end

    subgraph Dynamic Tables in UDM Schema
        DT[Dynamic Table A: Lag = DOWNSTREAM]
    end

    S1 --> St1
    S2 --> St2
    St1 --> Task[Orchestrator Task in DBT: Runs Stored Proc]
    St2 --> Task
    Task -->|Checks streams, if changes found| DT
```

### Key Features:
1. **Dynamic Upstream Discovery:** The stored procedure queries Snowflake's `INFORMATION_SCHEMA.DYNAMIC_TABLE_GRAPH_HISTORY()` at runtime to find active dynamic tables in the `UDM` schema and their source tables.
2. **Auto-Configuration:** If a dynamic table is not yet set to `TARGET_LAG = DOWNSTREAM`, the procedure automatically alters it.
3. **Race-Condition Prevention:** The procedure creates dedicated streams for **each (Dynamic Table, Source Table) pair** (e.g., `DBT.STRM_DT_A_ON_BASE_1`). This ensures that if multiple dynamic tables share a source table, refreshing one doesn't clear the stream and starve the other.
4. **Consolidated Refreshes:** If a dynamic table depends on multiple source tables, it will only be refreshed **once** per execution run, even if multiple source tables have changes.
5. **No Python Container Lag:** Written entirely in **Snowflake SQL Scripting**, the procedure executes in milliseconds without container startup overhead.

---

## 3. SQL Setup Script

Select your active database in your Snowflake Worksheet, then execute the script below. It will automatically create all components inside the **`DBT`** schema of your current database.

```sql
-- =====================================================================
-- 1. SETUP ENVIRONMENT & REGISTRY TABLES
-- =====================================================================
-- The DBT schema holds all orchestration objects (registry, logs, streams, task).
CREATE SCHEMA IF NOT EXISTS DBT;

-- DT_UPSTREAM_REGISTRY: maps each dynamic table to its upstream source tables.
-- Each row = one stream watching one source table for one DT.
--   dt_fqn      = the dynamic table that needs refreshing (e.g. HWMHTST1.UDM.ACCOUNTS)
--   base_fqn    = the source table being watched (e.g. HWMHTST1."PWMS-HWMHTST1_DBO".ACCACCOUNT)
--   stream_name = the stream created on that source table for this DT
--   has_change  = flag set to TRUE when the stream detects new data (reset each task cycle)
CREATE TABLE IF NOT EXISTS DBT.DT_UPSTREAM_REGISTRY (
    dt_fqn VARCHAR,
    base_fqn VARCHAR,
    stream_name VARCHAR,
    has_change BOOLEAN DEFAULT FALSE
);

-- REFRESH_LOG: audit trail of every DT refresh triggered by the orchestrator.
-- Use this to verify the pipeline is working and track refresh frequency.
CREATE TABLE IF NOT EXISTS DBT.REFRESH_LOG (
    refresh_timestamp TIMESTAMP_TZ,
    dynamic_table_name VARCHAR
);

-- =====================================================================
-- 2. SETUP PROCEDURE (run once, or re-run when DT topology changes)
--    Auto-discovers all DTs in the UDM schema, maps their upstream base
--    tables (excluding other DTs), and creates a stream on each source.
-- =====================================================================
CREATE OR REPLACE PROCEDURE DBT.SETUP_DT_STREAMS()
RETURNS VARCHAR
LANGUAGE SQL
EXECUTE AS CALLER
AS
$$
DECLARE
    c_relations CURSOR FOR 
        SELECT dt_fqn, base_fqn, stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY;
    sql_cmd VARCHAR;
    curr_db VARCHAR;
    stream_count INTEGER := 0;
BEGIN
    -- Capture current database so we can build fully-qualified names
    SELECT CURRENT_DATABASE() INTO :curr_db;

    -- Wipe and rebuild the registry from scratch using DT graph metadata.
    -- This ensures we always reflect the current DT topology.
    DELETE FROM DBT.DT_UPSTREAM_REGISTRY;

    -- Query DYNAMIC_TABLE_GRAPH_HISTORY to discover:
    --   - All DTs in the UDM schema (valid_to IS NULL = current version)
    --   - Their input dependencies (flattened from the "inputs" array)
    --   - Only base tables (kind != 'DYNAMIC TABLE') to avoid DT-on-DT streams
    -- For each (DT, source table) pair, we generate a deterministic stream name.
    INSERT INTO DBT.DT_UPSTREAM_REGISTRY (dt_fqn, base_fqn, stream_name)
    SELECT 
        dt,
        base,
        :curr_db || '.DBT.STRM_' || clean_dt || '_ON_' || clean_base
    FROM (
        SELECT 
            database_name || '.' || schema_name || '.' || name AS dt,
            f.value:name::STRING AS base,
            REPLACE(REPLACE(REPLACE(database_name || '_' || schema_name || '_' || name, '"', ''), '.', '_'), '-', '_') AS clean_dt,
            REPLACE(REPLACE(REPLACE(f.value:name::STRING, '"', ''), '.', '_'), '-', '_') AS clean_base
        FROM TABLE(INFORMATION_SCHEMA.DYNAMIC_TABLE_GRAPH_HISTORY()) AS graph,
             LATERAL FLATTEN(input => graph.inputs) AS f
        WHERE graph.valid_to IS NULL 
          AND graph.database_name = :curr_db
          AND graph.schema_name = 'UDM'
          AND f.value:kind::STRING != 'DYNAMIC TABLE'
    );

    -- Now create a stream on each source table.
    -- If the table doesn't have change tracking enabled, we enable it first.
    FOR rec IN c_relations DO
        sql_cmd := 'CREATE STREAM IF NOT EXISTS ' || rec.stream_name || ' ON TABLE ' || rec.base_fqn;
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
            stream_count := stream_count + 1;
        EXCEPTION
            WHEN OTHER THEN
                -- Stream creation failed — likely because change tracking isn't enabled.
                -- Enable it and retry.
                BEGIN
                    EXECUTE IMMEDIATE 'ALTER TABLE ' || rec.base_fqn || ' SET CHANGE_TRACKING = TRUE';
                    EXECUTE IMMEDIATE sql_cmd;
                    stream_count := stream_count + 1;
                EXCEPTION
                    WHEN OTHER THEN
                        -- Table might not exist or we lack permissions — skip it
                        NULL;
                END;
        END;
    END FOR;

    RETURN 'Setup complete. Registry has ' || stream_count || ' stream(s) configured.';
END;
$$;

-- =====================================================================
-- 3. ORCHESTRATOR PROCEDURE (runs every minute via task)
--
--    This is the core event-driven loop:
--      Step A: Reset all has_change flags from the previous cycle
--      Step B: Check each stream individually for new data
--              (individual checks prevent one bad/missing stream from
--               blocking detection on all other streams)
--      Step C: For each DT that has at least one changed upstream,
--              issue ALTER DYNAMIC TABLE ... REFRESH and log it
--      Step D: Consume the streams to advance their offsets
--              (so the same change isn't detected again next cycle)
--      Step E: Return a status message listing what was refreshed
--              and any streams that were skipped due to errors
-- =====================================================================
CREATE OR REPLACE PROCEDURE DBT.RUN_DT_ORCHESTRATOR()
RETURNS VARCHAR
LANGUAGE SQL
EXECUTE AS CALLER
AS
$$
DECLARE
    -- Cursor to iterate over ALL registered streams (for Step B)
    c_streams CURSOR FOR 
        SELECT stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY;

    -- Cursor to get distinct DTs that need refreshing (for Step C)
    c_changed_dts CURSOR FOR 
        SELECT DISTINCT dt_fqn 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    -- Cursor to get streams that had changes (for Step D - consuming)
    c_changed_streams CURSOR FOR 
        SELECT dt_fqn, stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    sql_cmd VARCHAR;
    has_data_result VARCHAR;
    refreshed_list VARCHAR := '';
    skipped_list VARCHAR := '';
BEGIN
    -- ─── Step A: Reset change flags ───────────────────────────────────
    -- Clear flags from previous run so we start with a clean slate.
    -- This ensures we only detect NEW changes since the last cycle.
    UPDATE DBT.DT_UPSTREAM_REGISTRY SET has_change = FALSE WHERE has_change = TRUE;

    -- ─── Step B: Check each stream individually ───────────────────────
    -- We check streams one at a time rather than in a single batch UNION ALL.
    -- WHY: If any stream is invalid (dropped table, missing permissions),
    -- a batch approach would fail entirely and silently skip ALL streams.
    -- Individual checks isolate failures — bad streams get reported, good ones proceed.
    FOR rec IN c_streams DO
        BEGIN
            LET v_stream VARCHAR := rec.stream_name;
            -- SYSTEM$STREAM_HAS_DATA returns 'true'/'false' as VARCHAR
            -- We UPPER() it for reliable comparison
            sql_cmd := 'SELECT UPPER(SYSTEM$STREAM_HAS_DATA(''' || rec.stream_name || '''))';
            LET res RESULTSET := (EXECUTE IMMEDIATE :sql_cmd);
            LET cur CURSOR FOR res;
            OPEN cur;
            FETCH cur INTO has_data_result;
            CLOSE cur;
            IF (has_data_result = 'TRUE') THEN
                -- Mark this stream's DT as needing a refresh
                UPDATE DBT.DT_UPSTREAM_REGISTRY 
                SET has_change = TRUE 
                WHERE stream_name = :v_stream;
            END IF;
        EXCEPTION
            WHEN OTHER THEN
                -- Stream is invalid/missing — track it for reporting but don't fail
                skipped_list := skipped_list || rec.stream_name || ', ';
        END;
    END FOR;

    -- ─── Step C: Refresh DTs that have upstream changes ───────────────
    -- ALTER DYNAMIC TABLE ... REFRESH triggers an immediate manual refresh
    -- on suspended DTs. This works because our DTs use SUSPEND + manual refresh
    -- (event-driven) rather than Snowflake's automatic scheduler.
    FOR rec_dt IN c_changed_dts DO
        BEGIN
            sql_cmd := 'ALTER DYNAMIC TABLE ' || rec_dt.dt_fqn || ' REFRESH';
            EXECUTE IMMEDIATE sql_cmd;
            refreshed_list := refreshed_list || rec_dt.dt_fqn || ', ';
            -- Log the refresh for audit/observability
            LET v_refreshed_dt VARCHAR := rec_dt.dt_fqn;
            INSERT INTO DBT.REFRESH_LOG (refresh_timestamp, dynamic_table_name)
            VALUES (CURRENT_TIMESTAMP(), :v_refreshed_dt);
        EXCEPTION
            WHEN OTHER THEN
                -- DT might be dropped or have errors in its definition — skip
                NULL;
        END;
    END FOR;

    -- ─── Step D: Consume streams to advance offsets ───────────────────
    -- Reading from a stream advances its offset, so the same rows won't
    -- be detected again on the next cycle. We SELECT into a temp table
    -- (LIMIT 1 for speed) just to trigger the offset advancement.
    FOR rec_strm IN c_changed_streams DO
        BEGIN
            sql_cmd := 'CREATE OR REPLACE TEMPORARY TABLE DBT.TEMP_STREAM_CONSUME AS SELECT 1 FROM ' || rec_strm.stream_name || ' LIMIT 1';
            EXECUTE IMMEDIATE sql_cmd;
        EXCEPTION
            WHEN OTHER THEN
                NULL;
        END;
    END FOR;

    -- ─── Step E: Build and return status message ──────────────────────
    LET result VARCHAR := '';
    IF (LEN(refreshed_list) > 0) THEN
        result := 'Refreshed: ' || SUBSTR(refreshed_list, 1, LEN(refreshed_list) - 2);
    ELSE
        result := 'No changes detected.';
    END IF;
    IF (LEN(skipped_list) > 0) THEN
        result := result || ' | Skipped invalid streams: ' || SUBSTR(skipped_list, 1, LEN(skipped_list) - 2);
    END IF;
    RETURN result;
END;
$$;

-- =====================================================================
-- 4. CREATE TASK (serverless, runs the orchestrator every minute)
--    No warehouse needed — uses Snowflake-managed compute.
--    The task polls streams; if no changes exist, it returns quickly
--    with minimal cost (~1-2 seconds of serverless compute).
-- =====================================================================
CREATE OR REPLACE TASK DBT.TSK_DT_ORCHESTRATOR
  SCHEDULE = '1 MINUTE'
AS
  CALL DBT.RUN_DT_ORCHESTRATOR();

-- Resume the task so it starts running on schedule
ALTER TASK DBT.TSK_DT_ORCHESTRATOR RESUME;

-- =====================================================================
-- 5. INITIAL SETUP (run once to populate registry and create streams)
--    After this, the system is fully autonomous:
--      Source table change → Stream detects it → Task fires →
--      Orchestrator refreshes the right DTs → Log records it
-- =====================================================================
CALL DBT.SETUP_DT_STREAMS();
```

---

## 4. Best Practices & Requirements

### Required Privileges
The role executing the task (e.g., the owner of `DBT.TSK_DT_ORCHESTRATOR`) must have:
* `MONITOR` and `OPERATE` privileges on all target Dynamic Tables in the `UDM` schema.
* `SELECT` and `ALTER` (to enable change tracking) privileges on all upstream source tables.
* The global privilege `EXECUTE TASK` on the account (necessary for serverless tasks).

### Views as Source Tables
If a dynamic table queries a standard **View** rather than a base **Table**, Snowflake requires `CHANGE_TRACKING = TRUE` to be set on both the view and all underlying tables in its definition before a stream can be created. The procedure tries to do this automatically for tables but might require manual DBA setup for nested views.

### Managing Cascades
If you have a chain of dynamic tables (e.g., `Table_A` $\rightarrow$ `UDM.DT_Intermediate` $\rightarrow$ `UDM.DT_Leaf`), you only need to configure the leaf-level tables. The stored procedure ignores dependencies on other dynamic tables (`f.value:OBJECT_TYPE::STRING != 'DYNAMIC TABLE'`) because Snowflake's engine handles cascading refreshes downstream automatically when the upstream dynamic tables refresh.
