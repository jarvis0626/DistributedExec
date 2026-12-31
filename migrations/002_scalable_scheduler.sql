-- Version 2: keep the rows that scheduling touches small, and make every hot query O(1) or indexed.
-- Large values (code, chunk input, chunk result) move into side tables. SQLite stores a large value
-- as a linked list of overflow pages, so any column declared after one costs a walk over all of it.
CREATE TABLE job_code (job_id TEXT PRIMARY KEY REFERENCES jobs(id), code TEXT NOT NULL);
CREATE TABLE chunk_inputs (chunk_id TEXT PRIMARY KEY REFERENCES chunks(id), data TEXT NOT NULL);
CREATE TABLE chunk_results (chunk_id TEXT PRIMARY KEY REFERENCES chunks(id), result TEXT NOT NULL);
CREATE TABLE usage (id INTEGER PRIMARY KEY CHECK(id=1), bytes INTEGER NOT NULL);
INSERT INTO usage VALUES (1, 0);

-- Workspace usage is maintained by triggers, inside the same transaction as the write itself,
-- so no code path can forget to count something and nothing ever re-scans the tables.
CREATE TRIGGER usage_code AFTER INSERT ON job_code BEGIN UPDATE usage SET bytes=bytes+LENGTH(CAST(NEW.code AS BLOB)); END;
CREATE TRIGGER usage_input AFTER INSERT ON chunk_inputs BEGIN UPDATE usage SET bytes=bytes+LENGTH(CAST(NEW.data AS BLOB)); END;
CREATE TRIGGER usage_result AFTER INSERT ON chunk_results BEGIN UPDATE usage SET bytes=bytes+LENGTH(CAST(NEW.result AS BLOB)); END;
CREATE TRIGGER usage_log AFTER INSERT ON logs BEGIN UPDATE usage SET bytes=bytes+LENGTH(CAST(NEW.text AS BLOB)); END;
CREATE TRIGGER usage_event AFTER INSERT ON events BEGIN UPDATE usage SET bytes=bytes+LENGTH(CAST(NEW.message AS BLOB)); END;
CREATE TRIGGER usage_artifact AFTER INSERT ON artifacts BEGIN UPDATE usage SET bytes=bytes+NEW.size; END;

ALTER TABLE jobs ADD COLUMN function_name TEXT NOT NULL DEFAULT 'task';
ALTER TABLE jobs ADD COLUMN chunk_size INTEGER NOT NULL DEFAULT 1000;
ALTER TABLE jobs ADD COLUMN cpu REAL NOT NULL DEFAULT 1;
ALTER TABLE jobs ADD COLUMN memory_mb INTEGER NOT NULL DEFAULT 256;
ALTER TABLE jobs ADD COLUMN timeout INTEGER NOT NULL DEFAULT 120;
ALTER TABLE jobs ADD COLUMN speculative INTEGER NOT NULL DEFAULT 1;
ALTER TABLE jobs ADD COLUMN total_chunks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN done_chunks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN output_bytes INTEGER NOT NULL DEFAULT 0;

ALTER TABLE chunks ADD COLUMN failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chunks ADD COLUMN result_items INTEGER;
ALTER TABLE attempts ADD COLUMN speculative INTEGER NOT NULL DEFAULT 0;
ALTER TABLE attempts ADD COLUMN run_seconds REAL;
ALTER TABLE attempts ADD COLUMN warm INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workers ADD COLUMN fail_streak INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workers ADD COLUMN cooldown_until REAL NOT NULL DEFAULT 0;

UPDATE jobs SET function_name=json_extract(payload,'$.function_name'), chunk_size=json_extract(payload,'$.chunk_size'),
 cpu=json_extract(payload,'$.cpu'), memory_mb=json_extract(payload,'$.memory_mb'), timeout=json_extract(payload,'$.timeout'),
 total_chunks=(SELECT COUNT(*) FROM chunks c WHERE c.job_id=jobs.id),
 done_chunks=(SELECT COUNT(*) FROM chunks c WHERE c.job_id=jobs.id AND c.state='succeeded'),
 output_bytes=(SELECT COALESCE(SUM(LENGTH(result)),0) FROM chunks c WHERE c.job_id=jobs.id);
INSERT INTO job_code SELECT id, json_extract(payload,'$.code') FROM jobs;
INSERT INTO chunk_inputs SELECT id, data FROM chunks;
INSERT INTO chunk_results SELECT id, result FROM chunks WHERE result IS NOT NULL;
UPDATE chunks SET failures=attempt_count, result_items=json_array_length(result);
UPDATE usage SET bytes=bytes
 +(SELECT COALESCE(SUM(LENGTH(CAST(text AS BLOB))),0) FROM logs)
 +(SELECT COALESCE(SUM(LENGTH(CAST(message AS BLOB))),0) FROM events)
 +(SELECT COALESCE(SUM(size),0) FROM artifacts);
-- The dataset now lives once, in chunk_inputs; a retry rebuilds its request from there.
ALTER TABLE jobs DROP COLUMN payload;
ALTER TABLE chunks DROP COLUMN data;
ALTER TABLE chunks DROP COLUMN result;

DROP INDEX chunk_queue;
CREATE INDEX chunk_queue ON chunks(job_id, state, ordinal);
CREATE INDEX job_active ON jobs(status, priority);
CREATE INDEX attempt_chunk ON attempts(chunk_id, state);
CREATE INDEX attempt_worker ON attempts(worker_id, state);
INSERT INTO schema_version VALUES (2);
