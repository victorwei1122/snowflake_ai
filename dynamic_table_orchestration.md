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
CREATE SCHEMA IF NOT EXISTS DBT;

-- Registry to track dynamic table dependency mappings and status
CREATE TABLE IF NOT EXISTS DBT.DT_UPSTREAM_REGISTRY (
    dt_fqn VARCHAR,
    base_fqn VARCHAR,
    stream_name VARCHAR,
    has_change BOOLEAN DEFAULT FALSE
);

-- Table used to consume stream offsets (advances bookmarks)
CREATE TABLE IF NOT EXISTS DBT.REFRESH_LOG (
    refresh_timestamp TIMESTAMP_TZ,
    dynamic_table_name VARCHAR
);

-- =====================================================================
-- 2. CREATE THE ORCHESTRATOR PROCEDURE
-- =====================================================================
CREATE OR REPLACE PROCEDURE DBT.RUN_DT_ORCHESTRATOR()
RETURNS VARCHAR
LANGUAGE SQL
EXECUTE AS CALLER
AS
$$
DECLARE
    -- Cursor to iterate through all registered dynamic table -> source table mappings
    c_relations CURSOR FOR 
        SELECT dt_fqn, base_fqn, stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY;

    -- Cursor to find dynamic tables that need a refresh
    c_changed_dts CURSOR FOR 
        SELECT DISTINCT dt_fqn 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    -- Cursor to find all changed streams that need to be consumed/cleared
    c_changed_streams CURSOR FOR 
        SELECT dt_fqn, stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    sql_cmd VARCHAR;
    has_data BOOLEAN;
    refreshed_list VARCHAR := '';
    curr_db VARCHAR;
BEGIN
    -- Fetch the database currently in context
    SELECT CURRENT_DATABASE() INTO :curr_db;

    -- Step A: Clear the registry table for this run
    DELETE FROM DBT.DT_UPSTREAM_REGISTRY;

    -- Step B: Re-populate registry with current running dynamic tables in UDM schema and their upstream inputs
    INSERT INTO DBT.DT_UPSTREAM_REGISTRY (dt_fqn, base_fqn, stream_name)
    SELECT 
        dt,
        base,
        curr_db || '.DBT.STRM_' || clean_dt || '_ON_' || clean_base
    FROM (
        SELECT 
            database_name || '.' || schema_name || '.' || name AS dt,
            f.value:DATABASE_NAME::STRING || '.' || f.value:SCHEMA_NAME::STRING || '.' || f.value:NAME::STRING AS base,
            REPLACE(REPLACE(REPLACE(dt, '"', ''), '.', '_'), '-', '_') AS clean_dt,
            REPLACE(REPLACE(REPLACE(base, '"', ''), '.', '_'), '-', '_') AS clean_base
        FROM TABLE(INFORMATION_SCHEMA.DYNAMIC_TABLE_GRAPH_HISTORY()) AS graph,
             LATERAL FLATTEN(input => graph.inputs) AS f
        WHERE graph.valid_to IS NULL 
          AND graph.scheduling_state = 'RUNNING'
          AND graph.database_name = :curr_db
          AND graph.schema_name = 'UDM' -- Target ONLY dynamic tables inside UDM schema
          -- Ignore dynamic tables dependent on other dynamic tables (Snowflake cascades these automatically)
          AND f.value:OBJECT_TYPE::STRING != 'DYNAMIC TABLE'
    );

    -- Step C: Loop relations to ensure STREAMS exist and check for changes
    FOR rec IN c_relations DO
        -- 1. Automatically change Target Lag to DOWNSTREAM to prevent automatic warehouse wake-up
        BEGIN
            EXECUTE IMMEDIATE 'ALTER DYNAMIC TABLE ' || rec.dt_fqn || ' SET TARGET_LAG = DOWNSTREAM';
        EXCEPTION
            WHEN OTHER THEN
                NULL; -- Ignore if the caller role lacks permissions to modify target lag
        END;

        -- 2. Ensure the stream exists in DBT schema
        sql_cmd := 'CREATE STREAM IF NOT EXISTS ' || rec.stream_name || ' ON TABLE ' || rec.base_fqn;
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
        EXCEPTION
            WHEN OTHER THEN
                -- If it fails, enable Change Tracking on base table first, then create the stream
                BEGIN
                    EXECUTE IMMEDIATE 'ALTER TABLE ' || rec.base_fqn || ' SET CHANGE_TRACKING = TRUE';
                    EXECUTE IMMEDIATE sql_cmd;
                EXCEPTION
                    WHEN OTHER THEN
                        NULL; -- Skip if the object type doesn't support streams (e.g. view without change tracking enabled)
                END;
        END;

        -- 3. Evaluate if stream has changes (processed in Cloud Services, stays fast)
        has_data := FALSE;
        BEGIN
            sql_cmd := 'SELECT SYSTEM$STREAM_HAS_DATA(\'' || rec.stream_name || '\')';
            EXECUTE IMMEDIATE sql_cmd INTO :has_data;
        EXCEPTION
            WHEN OTHER THEN
                has_data := FALSE;
        END;

        -- 4. Mark as changed in registry if stream contains data
        IF (has_data = TRUE) THEN
            UPDATE DBT.DT_UPSTREAM_REGISTRY 
            SET has_change = TRUE 
            WHERE dt_fqn = rec.dt_fqn AND base_fqn = rec.base_fqn;
        END IF;
    END FOR;

    -- Step D: Refresh all dynamic tables that have detected changes
    FOR rec_dt IN c_changed_dts DO
        sql_cmd := 'ALTER DYNAMIC TABLE ' || rec_dt.dt_fqn || ' REFRESH';
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
            refreshed_list := refreshed_list || rec_dt.dt_fqn || ', ';
        EXCEPTION
            WHEN OTHER THEN
                NULL; -- Skip if refresh fails
        END;
    END FOR;

    -- Step E: Consume all changed streams to advance their offsets (marking changes as processed)
    FOR rec_strm IN c_changed_streams DO
        sql_cmd := 'INSERT INTO DBT.REFRESH_LOG (refresh_timestamp, dynamic_table_name) ' ||
                   'SELECT CURRENT_TIMESTAMP(), \'' || rec_strm.dt_fqn || '\' FROM ' || rec_strm.stream_name || ' LIMIT 1';
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
        EXCEPTION
            WHEN OTHER THEN
                NULL; -- Skip if stream offset cannot be advanced
        END;
    END FOR;

    -- Step F: Return results summary
    IF (LEN(refreshed_list) > 0) THEN
        RETURN 'Successfully refreshed: ' || SUBSTR(refreshed_list, 1, LEN(refreshed_list) - 2);
    ELSE
        RETURN 'No dynamic tables required refreshing.';
    END IF;
END;
$$;

-- =====================================================================
-- 3. CREATE THE SINGLE ORCHESTRATION TASK (SERVERLESS RECOMMENDED)
-- =====================================================================
-- We omit the WAREHOUSE parameter to make this a Serverless Task.
-- Serverless tasks are billed per-second, which is perfect for short-running tasks
-- and avoids the cost of keeping a dedicated virtual warehouse active 24/7.
CREATE OR REPLACE TASK DBT.TSK_DT_ORCHESTRATOR
  SCHEDULE = '1 MINUTE' -- Runs check frequency
AS
  CALL DBT.RUN_DT_ORCHESTRATOR();

-- Resume the task to activate orchestration
ALTER TASK DBT.TSK_DT_ORCHESTRATOR RESUME;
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
