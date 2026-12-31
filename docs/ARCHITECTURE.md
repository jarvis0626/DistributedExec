# Architecture and execution semantics

```mermaid
flowchart LR
  L[PySide6 launcher] -->|Owns hidden service processes| H[FastAPI coordinator]
  L -->|Owns agent| W[Worker agent]
  L -->|One-use local ticket| B[Browser + local Monaco]
  B -->|Session + CSRF| H
  H --> S[(SQLite WAL: sole coordinator owner)]
  H --> A[Workspace artifacts]
  W -->|Pairing then unique bearer credential| H
  W -->|Independent heartbeat and lease renewal| H
  W -->|Claim / input / ordered log IDs / completion| H
  W --> D[Selected local Docker daemon]
  D --> C[One constrained container per chunk]
  C --> O[Dedicated attempt output]
  O -->|Durable local outbox, then authenticated transfer| H
```

The `task(data) -> list` model: input is an ordered JSON array, cut into chunks; each chunk's list result is
joined in input order. The host and the worker agent never import submitted code. Only runtime/runner.py
does, inside the container. Container stdout/stderr are independent of the result file. An empty job
returns `[]` without a container.

| File | Responsibility |
|---|---|
| store.py | Every scheduling decision, as short SQLite transactions. No network, containers or real clock. |
| api.py | HTTP, authentication, limits, and holding claim requests open until there is work. |
| agent.py | The worker: claiming, heartbeats, reporting and the local safety deadline, one thread each. |
| runtime.py | Containers: hardening, reuse within a job, limits, cleanup. |
| runtime/runner.py | Inside the container: one forked process per chunk. |

## Scheduling

Workers pull. An idle worker holds `POST /api/worker/claim?wait=8` open; submitting or requeueing work wakes
it at once, and a one-second tick covers work that becomes available through time alone. A claim is one
`BEGIN IMMEDIATE` transaction, so two workers can never get the same queued chunk. In order, it:

1. Skips workers that are paused, silent for 10 seconds, resting after failures, or out of CPU, RAM or slots.
   Reservations are container limits, not measured usage.
2. Orders jobs by priority, then fewest running chunks (fair sharing), then submission order.
3. Takes the first available chunk, passing over chunks that already failed on this computer while another
   eligible one has not tried them, for at most 30 seconds.
4. With nothing queued, starts a backup copy of a chunk whose worker has been silent for 10 seconds, or that has
   run at least 5 seconds and twice the job's median (after three completions). At most two copies run, never on
   the same computer. `speculative: false` turns this off for a job.

Without an explicit chunk size, a job is cut into about four chunks per slot online (at least two slots are
assumed), at most about 1 MiB of input each. Fast computers then simply take more chunks.

Claims stay cheap because large values live in side tables (job_code, chunk_inputs, chunk_results) and jobs keep
running totals. SQLite walks a value's whole overflow chain to reach a column stored after it, and version 1 also
evaluated `json_extract` over the full dataset once per candidate chunk: one claim on a 10 MB job of 1,000 chunks
took ten seconds. Triggers maintain workspace usage inside the same transaction as each write.

## States

| Entity | Transitions |
|---|---|
| Job | queued → running → succeeded; running → queued when no chunk is running; queued/running → failed or cancelled; empty → succeeded |
| Chunk | queued → running → succeeded; running → queued when its last running attempt is lost; → cancelled with its job; → failed on a deterministic failure or the attempt limit |
| Attempt | running → succeeded, superseded (another copy won), script_error, invalid_result, timeout, oom, infrastructure, interrupted, expired or cancelled; history is kept |
| Worker | accepting, paused, draining or stopped; online comes from heartbeat age; resting after repeated infrastructure failures |

## Leases and exactly one accepted result

An attempt holds a 30-second lease, renewed by a heartbeat every three seconds. The host's clock is wall time
advanced by the monotonic clock, so a time correction cannot expire every lease at once. The worker keeps its own
deadline, measured from when it *sent* the last successful heartbeat minus five seconds, and stops the container
when it passes. So a worker gives up before the host gives its chunk away.

Accepting a result requires a running attempt with a live lease, its secret token, a valid credential and an active
job. In the same transaction the chunk is marked succeeded and any other copy is closed. Later results are refused.
An identical retransmission gets the same acknowledgement; a changed one conflicts.

Execution is **at least once**: a chunk may run more than once, but exactly one result is accepted. External side
effects are not deduplicated.

- **Blamed failures** (container failure, expired lease) allow three per chunk, waiting two then four seconds. Three in
  a row on one worker rest it for 30 seconds, doubling to five minutes. Losing a connection counts once, however many
  chunks were running.
- **Interruptions** (stopping or restarting a worker) requeue at once and are not blamed. Twelve launches is the hard cap.
- **Script errors, invalid output, timeouts and out-of-memory** fail the job without retry: they would fail again.
  A timeout while another copy runs leaves the decision to that copy.
- A worker that does not list a chunk it was given ten seconds ago never received it. The host takes it back.

The worker writes logs and the result to a disk outbox before sending, and replays them after an outage or restart.
Cancellation is durable: whichever transaction commits first, completion or cancellation, decides.

## Containers

Starting a container costs far more than running a small chunk, so a worker keeps it for the job's next chunk. The
key is job, code, CPU and memory; containers are never shared between jobs. The worker places a request file by atomic
rename; the runner forks a process that loads the module from scratch, then kills everything left behind and clears
writable directories. Only success allows reuse. A reused container that has not picked up its chunk within three
seconds is replaced within the same attempt.

## Upgrading

Opening a version 1 workspace first copies it to `coordinator.v1-backup.sqlite`, then migrates it in one transaction.
Version 1 workers can stay connected to a version 2 host; they poll instead of waiting.

## Limits

Defaults: upload 16 MiB, individual output 4 MiB, total job output 32 MiB, logs 256 KiB per attempt,
workspace content budget 512 MiB, 10,000 chunks per job. To reduce limits, put a `limits.json` in the
workspace before starting its host. Keys are `upload_bytes`, `chunk_output_bytes`, `job_output_bytes`,
`attempt_log_bytes`, `workspace_bytes`, `chunks_per_job`; validation rejects unknown/out-of-range values.
Maximum transfer/output caps remain the defaults in V1; the workspace content budget may be raised.

The workspace budget counts persisted payload/data/results/logs/events/artifacts. SQLite index/page/WAL
overhead and filesystem metadata can use extra disk space; this is an application content budget, not a
hard disk quota. Logs are bounded per attempt and process logs rotate. Archives are never purged automatically:
stop hosting, back up the workspace, then choose a new workspace when its budget is exhausted.

## Implementation references

- [SQLAlchemy SQLite transaction control](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html)
- [Docker SDK container API](https://docker-py.readthedocs.io/en/stable/containers.html)
- [FastAPI security](https://fastapi.tiangolo.com/tutorial/security/)
- [PyInstaller runtime and frozen process behavior](https://pyinstaller.org/en/stable/runtime-information.html)
- [Qt for Python deployment](https://doc.qt.io/qtforpython-6/deployment/deployment-pyinstaller.html)
