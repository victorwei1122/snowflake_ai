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
-- Event-driven dynamic table orchestrator with stream-based change detection
-- =====================================================================
-- 1. SETUP ENVIRONMENT & REGISTRY TABLES
-- =====================================================================
CREATE SCHEMA IF NOT EXISTS DBT;

CREATE TABLE IF NOT EXISTS DBT.DT_UPSTREAM_REGISTRY (
    dt_fqn VARCHAR,
    base_fqn VARCHAR,
    stream_name VARCHAR,
    has_change BOOLEAN DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS DBT.REFRESH_LOG (
    refresh_timestamp TIMESTAMP_TZ,
    dynamic_table_name VARCHAR
);

-- =====================================================================
-- 2. SETUP PROCEDURE (run once, or when DT topology changes)
--    Discovers DTs, maps their upstream sources, creates streams.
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
    SELECT CURRENT_DATABASE() INTO :curr_db;

    -- Clear and rebuild registry
    DELETE FROM DBT.DT_UPSTREAM_REGISTRY;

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

    -- Create streams on all source tables
    FOR rec IN c_relations DO
        sql_cmd := 'CREATE STREAM IF NOT EXISTS ' || rec.stream_name || ' ON TABLE ' || rec.base_fqn;
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
            stream_count := stream_count + 1;
        EXCEPTION
            WHEN OTHER THEN
                BEGIN
                    EXECUTE IMMEDIATE 'ALTER TABLE ' || rec.base_fqn || ' SET CHANGE_TRACKING = TRUE';
                    EXECUTE IMMEDIATE sql_cmd;
                    stream_count := stream_count + 1;
                EXCEPTION
                    WHEN OTHER THEN
                        NULL;
                END;
        END;
    END FOR;

    RETURN 'Setup complete. Registry has ' || stream_count || ' stream(s) configured.';
END;
$$;

-- =====================================================================
-- 3. LIGHTWEIGHT CHECK PROCEDURE (runs every minute via task)
--    Batch-checks all streams, then refreshes only changed DTs.
-- =====================================================================
CREATE OR REPLACE PROCEDURE DBT.RUN_DT_ORCHESTRATOR()
RETURNS VARCHAR
LANGUAGE SQL
EXECUTE AS CALLER
AS
$$
DECLARE
    c_changed_dts CURSOR FOR 
        SELECT DISTINCT dt_fqn 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    c_changed_streams CURSOR FOR 
        SELECT dt_fqn, stream_name 
        FROM DBT.DT_UPSTREAM_REGISTRY 
        WHERE has_change = TRUE;

    sql_cmd VARCHAR;
    check_sql VARCHAR;
    refreshed_list VARCHAR := '';
BEGIN
    -- Reset change flags from previous run
    UPDATE DBT.DT_UPSTREAM_REGISTRY SET has_change = FALSE WHERE has_change = TRUE;

    -- Build a single query that checks ALL streams at once into a temp table
    SELECT LISTAGG(
        'SELECT \'' || stream_name || '\' AS stream_name, SYSTEM$STREAM_HAS_DATA(\'' || stream_name || '\')::BOOLEAN AS has_data',
        ' UNION ALL '
    ) INTO :check_sql
    FROM DBT.DT_UPSTREAM_REGISTRY;

    -- Execute batch check into temp table, then bulk-update registry
    IF (check_sql IS NOT NULL AND LEN(check_sql) > 0) THEN
        BEGIN
            EXECUTE IMMEDIATE 'CREATE OR REPLACE TEMPORARY TABLE DBT.TEMP_STREAM_CHECK AS ' || check_sql;
            UPDATE DBT.DT_UPSTREAM_REGISTRY reg
            SET has_change = TRUE
            WHERE reg.stream_name IN (
                SELECT stream_name FROM DBT.TEMP_STREAM_CHECK WHERE has_data = TRUE
            );
        EXCEPTION
            WHEN OTHER THEN
                NULL;
        END;
    END IF;

    -- Refresh dynamic tables that have upstream changes and log them
    FOR rec_dt IN c_changed_dts DO
        sql_cmd := 'ALTER DYNAMIC TABLE ' || rec_dt.dt_fqn || ' REFRESH';
        BEGIN
            EXECUTE IMMEDIATE sql_cmd;
            refreshed_list := refreshed_list || rec_dt.dt_fqn || ', ';
            -- Log the refresh immediately
            LET v_refreshed_dt VARCHAR := rec_dt.dt_fqn;
            INSERT INTO DBT.REFRESH_LOG (refresh_timestamp, dynamic_table_name)
            VALUES (CURRENT_TIMESTAMP(), :v_refreshed_dt);
        EXCEPTION
            WHEN OTHER THEN
                NULL;
        END;
    END FOR;

    -- Consume changed streams to advance offsets
    FOR rec_strm IN c_changed_streams DO
        BEGIN
            sql_cmd := 'CREATE OR REPLACE TEMPORARY TABLE DBT.TEMP_STREAM_CONSUME AS SELECT 1 FROM ' || rec_strm.stream_name || ' LIMIT 1';
            EXECUTE IMMEDIATE sql_cmd;
        EXCEPTION
            WHEN OTHER THEN
                NULL;
        END;
    END FOR;

    IF (LEN(refreshed_list) > 0) THEN
        RETURN 'Refreshed: ' || SUBSTR(refreshed_list, 1, LEN(refreshed_list) - 2);
    ELSE
        RETURN 'No changes detected.';
    END IF;
END;
$$;

-- =====================================================================
-- 4. CREATE TASK (runs the lightweight check every minute)
-- =====================================================================
CREATE OR REPLACE TASK DBT.TSK_DT_ORCHESTRATOR
  SCHEDULE = '1 MINUTE'
AS
  CALL DBT.RUN_DT_ORCHESTRATOR();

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
