"""Single-coordinator SQLAlchemy/SQLite store. Write transactions start IMMEDIATE.

Everything that decides *what runs where* is in this file. Nothing here does network or container
work and the clock is injected, so tests/test_simulation.py can replay thousands of failure
schedules against the real scheduler.
"""
import hashlib
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from sqlalchemy import create_engine, event, text
from pydantic import BaseModel, Field, ConfigDict
from .models import RunRequest
from .paths import assets

MAX_UPLOAD = 16 * 1024 * 1024
MAX_OUTPUT = 4 * 1024 * 1024
MAX_JOB_OUTPUT = 32 * 1024 * 1024
MAX_LOG = 256 * 1024
MAX_WORKSPACE = 512 * 1024 * 1024
LEASE_SECONDS = 30       # a chunk is reassigned once its worker has not renewed for this long
SUSPECT_SECONDS = 10     # silent this long: gets no new work, and its chunks qualify for a backup copy
ORPHAN_SECONDS = 10      # grace before a chunk the worker does not know about is taken back
MAX_ATTEMPTS = 3         # infrastructure failures allowed per chunk
MAX_LAUNCHES = 12        # absolute cap, including interruptions that are nobody's fault
STRAGGLER_FACTOR = 2.0   # a chunk is slow when it runs this many times the job's median
STRAGGLER_MIN_SECONDS = 5
STRAGGLER_MIN_SAMPLES = 3
QUARANTINE_AFTER = 3     # consecutive infrastructure failures before a worker is rested
QUARANTINE_BASE, QUARANTINE_MAX = 30, 300
CHUNKS_PER_SLOT = 4      # automatic chunk sizing: enough pieces that fast computers can take more
AUTO_CHUNK_BYTES = 1024 * 1024
SCHEMA_VERSION = 2


class Limits(BaseModel):
    model_config = ConfigDict(extra='forbid')
    upload_bytes: int = Field(default=MAX_UPLOAD, ge=1024, le=MAX_UPLOAD)
    chunk_output_bytes: int = Field(default=MAX_OUTPUT, ge=1024, le=MAX_OUTPUT)
    job_output_bytes: int = Field(default=MAX_JOB_OUTPUT, ge=1024, le=MAX_JOB_OUTPUT)
    attempt_log_bytes: int = Field(default=MAX_LOG, ge=1024, le=MAX_LOG)
    workspace_bytes: int = Field(default=MAX_WORKSPACE, ge=16 * 1024 * 1024, le=1024 ** 4)
    chunks_per_job: int = Field(default=10000, ge=1, le=10000)


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def uid():
    return str(uuid.uuid4())


class Conflict(Exception):
    pass


def rows(conn, sql, **params):
    return [dict(x) for x in conn.execute(text(sql), params).mappings()]


def one(conn, sql, **params):
    result = rows(conn, sql, **params)
    return result[0] if result else None


def run(conn, sql, **params):
    return conn.execute(text(sql), params)


def steady_clock():
    """Wall-clock time that never jumps: an NTP correction must not expire every lease at once."""
    offset = time.time() - time.monotonic()
    return lambda: offset + time.monotonic()


def statements(source):
    """Split a SQL script, keeping trigger bodies (which contain semicolons) in one piece."""
    pending = ''
    for line in source.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ''


class Store:
    def __init__(self, workspace, clock=None):
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.clock = clock or steady_clock()
        self.on_work = lambda: None  # the API replaces this to wake workers that are waiting for a chunk
        limits = self.workspace / 'limits.json'
        self.limits = Limits.model_validate_json(limits.read_text(encoding='utf-8')) if limits.exists() else Limits()
        self.database = self.workspace / 'coordinator.sqlite'
        self.engine = create_engine('sqlite:///' + str(self.database),
            connect_args={'check_same_thread': False, 'timeout': 5}, pool_size=8, max_overflow=32)

        @event.listens_for(self.engine, 'connect')
        def configure(db, _):
            db.isolation_level = None
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA busy_timeout=5000')
            db.execute('PRAGMA journal_mode=WAL')

        self.migrate()

    def migrate(self):
        with self.read() as conn:
            exists = one(conn, "SELECT name FROM sqlite_master WHERE name='schema_version'")
            version = one(conn, 'SELECT MAX(version) AS version FROM schema_version')['version'] if exists else 0
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError('Unsupported workspace schema version')
        if version:
            # Keep the untouched original next to the upgraded database, so an older app can still open it.
            backup = self.workspace / f'coordinator.v{version}-backup.sqlite'
            if not backup.exists():
                staging = backup.with_suffix('.tmp')
                staging.unlink(missing_ok=True)
                source, target = sqlite3.connect(self.database), sqlite3.connect(staging)
                try:
                    source.backup(target)
                finally:
                    source.close()
                    target.close()
                staging.replace(backup)
        with self.tx() as conn:
            for path in sorted((assets() / 'migrations').glob('*.sql')):
                if int(path.name[:3]) > version:
                    for statement in statements(path.read_text(encoding='utf-8')):
                        conn.exec_driver_sql(statement)

    @contextmanager
    def tx(self):
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @contextmanager
    def read(self):
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            yield conn
            conn.rollback()

    def event(self, conn, job, kind, message):
        run(conn, 'INSERT INTO events(job_id,created,kind,message) VALUES (:j,:t,:k,:m)',
            j=job, t=self.clock(), k=kind, m=message[:2000])

    def storage_size(self, conn):
        return one(conn, 'SELECT bytes FROM usage WHERE id=1')['bytes']

    # --- Submission -----------------------------------------------------------------------------

    def slots(self, conn, cpu, memory_mb):
        """How many chunks of this size the computers online now could run side by side."""
        now = self.clock()
        workers = rows(conn, """SELECT cpu,memory_mb,concurrency FROM workers WHERE heartbeat>:h AND revoked=0
            AND expires>:t AND mode='accepting' AND runtime_id IS NOT NULL""", h=now - SUSPECT_SECONDS, t=now)
        return sum(min(w['concurrency'], int(w['cpu'] / cpu + .00001), w['memory_mb'] // memory_mb) for w in workers)

    def auto_chunk_size(self, conn, req, payload_size):
        items = len(req.dataset)
        # Several chunks per slot: a fast computer simply takes more of them, so nobody waits for the
        # slowest one, while each chunk stays large enough to be worth its overhead.
        pieces = max(2, self.slots(conn, req.cpu, req.memory_mb)) * CHUNKS_PER_SLOT
        size = -(-items // pieces)
        size = min(size, max(1, AUTO_CHUNK_BYTES * items // max(1, payload_size)))
        return min(1000000, max(size, -(-items // self.limits.chunks_per_job), 1))

    def submit(self, req, key=None, parent=None):
        payload = encode(req.model_dump())
        if len(payload) > self.limits.upload_bytes:
            raise Conflict('Upload exceeds the configured limit')
        if req.chunk_size and (len(req.dataset) + req.chunk_size - 1) // req.chunk_size > self.limits.chunks_per_job:
            raise Conflict('Too many chunks; increase chunk size (maximum 10,000 chunks per job)')
        fingerprint = digest(payload)
        with self.tx() as conn:
            if key:
                old = one(conn, 'SELECT * FROM jobs WHERE idempotency_key=:key', key=key)
                if old:
                    if old['payload_hash'] != fingerprint or old['parent_id'] != parent:
                        raise Conflict('Idempotency key reused with different payload')
                    return old['id']
            if self.storage_size(conn) + len(payload) > self.limits.workspace_bytes:
                raise Conflict('Workspace upload budget exhausted; create a new workspace')
            job = uid()
            now = self.clock()
            size = req.chunk_size or self.auto_chunk_size(conn, req, len(payload))
            pieces = [encode(req.dataset[start:start + size]) for start in range(0, len(req.dataset), size)]
            run(conn, '''INSERT INTO jobs(id,parent_id,status,created,finished,priority,payload_hash,code_hash,input_hash,idempotency_key,
                function_name,chunk_size,cpu,memory_mb,timeout,speculative,total_chunks)
                VALUES (:id,:parent,:s,:t,:f,:p,:hash,:code,:input,:key,:fn,:size,:cpu,:mem,:timeout,:spec,:total)''',
                id=job, parent=parent, s='queued' if pieces else 'succeeded', t=now, f=None if pieces else now,
                p=req.priority, hash=fingerprint, code=digest(req.code), input=digest(encode(req.dataset)), key=key,
                fn=req.function_name, size=size, cpu=req.cpu, mem=req.memory_mb, timeout=req.timeout,
                spec=int(req.speculative), total=len(pieces))
            run(conn, 'INSERT INTO job_code VALUES (:j,:c)', j=job, c=req.code)
            if pieces:
                ids = [uid() for _ in pieces]
                conn.execute(text("""INSERT INTO chunks(id,job_id,ordinal,input_hash,state,available)
                    VALUES (:id,:job,:i,:hash,'queued',:t)"""),
                    [{'id': ids[i], 'job': job, 'i': i, 'hash': digest(data), 't': now} for i, data in enumerate(pieces)])
                conn.execute(text('INSERT INTO chunk_inputs VALUES (:id,:data)'),
                    [{'id': ids[i], 'data': data} for i, data in enumerate(pieces)])
            self.event(conn, job, 'submitted', f'{len(pieces)} chunks waiting for an eligible worker' if pieces else 'Empty input completed')
        self.on_work()
        return job

    def request(self, job):
        """Rebuild the original submission of a stored job, for a retry."""
        with self.read() as conn:
            row = one(conn, 'SELECT j.*,c.code FROM jobs j JOIN job_code c ON c.job_id=j.id WHERE j.id=:j', j=job)
            if not row:
                raise KeyError(job)
            dataset = []
            for chunk in rows(conn, 'SELECT i.data FROM chunks c JOIN chunk_inputs i ON i.chunk_id=c.id WHERE c.job_id=:j ORDER BY c.ordinal', j=job):
                dataset.extend(json.loads(chunk['data']))
        return row['status'], RunRequest(code=row['code'], dataset=dataset, speculative=bool(row['speculative']),
            **{key: row[key] for key in ('function_name', 'chunk_size', 'priority', 'cpu', 'memory_mb', 'timeout')})

    # --- Workers --------------------------------------------------------------------------------

    def rotate_pairing(self):
        code = secrets.token_hex(5).upper()
        with self.tx() as conn:
            run(conn, 'INSERT OR REPLACE INTO pairing VALUES (1,:h,:t)', h=digest(code), t=self.clock() + 600)
        # The launcher and the joining PC compare this with their own clocks, so give wall time, not the steady clock.
        return {'code': code, 'expires': time.time() + 600}

    def pair(self, req, address):
        now = self.clock()
        # Commit rate limiting even for failed requests.
        with self.tx() as conn:
            limit = one(conn, 'SELECT * FROM pair_limits WHERE address=:a', a=address)
            if limit and now - limit['window'] < 60 and limit['failures'] >= 5:
                raise Conflict('Pairing rate limit; wait one minute')
            failures = limit['failures'] + 1 if limit and now - limit['window'] < 60 else 1
            window = limit['window'] if limit and now - limit['window'] < 60 else now
            run(conn, 'INSERT OR REPLACE INTO pair_limits VALUES (:a,:w,:f)', a=address, w=window, f=failures)
            pairing = one(conn, 'SELECT * FROM pairing WHERE id=1')
            valid = pairing and pairing['expires'] > now and secrets.compare_digest(pairing['code_hash'], digest(req.code.strip().upper()))
            if valid:
                credential, worker = secrets.token_urlsafe(32), uid()
                run(conn, '''INSERT INTO workers(id,name,credential_hash,created,expires,heartbeat,mode,cpu,memory_mb,concurrency)
                    VALUES (:id,:n,:h,:t,:e,:t,'paused',:cpu,:mem,:con)''',
                    id=worker, n=req.name, h=digest(credential), t=now, e=now + 30 * 86400,
                    cpu=req.cpu, mem=req.memory_mb, con=req.concurrency)
        if not valid:
            raise Conflict('Invalid or expired pairing code')
        return {'worker_id': worker, 'credential': credential, 'expires': now + 30 * 86400}

    def worker(self, conn, credential):
        worker = one(conn, 'SELECT * FROM workers WHERE credential_hash=:h', h=digest(credential))
        if not worker or worker['revoked'] or worker['expires'] <= self.clock():
            raise PermissionError('Worker credential expired or revoked')
        return worker

    def heartbeat(self, credential, req):
        requeued = False
        with self.tx() as conn:
            worker = self.worker(conn, credential)
            now = self.clock()
            run(conn, 'UPDATE workers SET heartbeat=:t,mode=:m,runtime_id=:r WHERE id=:id',
                t=now, m=req.mode, r=req.runtime_id, id=worker['id'])
            valid, known = {}, set(req.attempts)
            for active in rows(conn, """SELECT a.*,c.job_id,c.attempt_count,c.failures,c.state AS chunk_state,j.cancel_requested,j.status AS job_state
                    FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id
                    WHERE a.worker_id=:w AND a.state='running' AND a.lease_until>:t""", w=worker['id'], t=now):
                if active['id'] in known:
                    if active['chunk_state'] == 'running' and not active['cancel_requested'] and active['job_state'] in ('queued', 'running'):
                        run(conn, 'UPDATE attempts SET lease_until=:t WHERE id=:id', t=now + LEASE_SECONDS, id=active['id'])
                        valid[active['id']] = LEASE_SECONDS
                elif now - active['started'] > ORPHAN_SECONDS:
                    # The worker is alive but has never heard of this chunk: the claim reply was lost, or
                    # the worker restarted. Take it back now instead of waiting for the lease to run out.
                    self.close_attempt(conn, active, 'interrupted', 'Worker no longer holds this chunk')
                    self.requeue(conn, active, 'Worker no longer holds this chunk', blame=False)
                    requeued = True
        if requeued:
            self.on_work()
        return {'renewed': valid, 'lease_seconds': LEASE_SECONDS, 'protocol': 2}

    # --- Scheduling -----------------------------------------------------------------------------

    def claim(self, credential):
        """Next chunk for this worker, or None."""
        wire = self.claim_wire(credential)
        return json.loads(wire) if wire else None

    def claim_wire(self, credential):
        """The same as JSON text. Chunk input is passed through without ever being parsed here."""
        with self.tx() as conn:
            worker = self.worker(conn, credential)
            now = self.clock()
            if (worker['mode'] != 'accepting' or now - worker['heartbeat'] > SUSPECT_SECONDS or not worker['runtime_id']
                    or worker['cooldown_until'] > now):
                return None
            active = one(conn, """SELECT COUNT(*) AS n,COALESCE(SUM(j.cpu),0) AS cpu,COALESCE(SUM(j.memory_mb),0) AS memory
                FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id
                WHERE a.worker_id=:w AND a.state='running' AND a.lease_until>:t""", w=worker['id'], t=now)
            if active['n'] >= worker['concurrency']:
                return None
            # Priority first. Within a priority, the job with the fewest running chunks goes next, so a
            # huge job cannot starve a small one submitted after it. Ties fall back to submission order.
            jobs = rows(conn, """SELECT j.id,j.cpu,j.memory_mb,j.timeout,j.function_name,j.code_hash,j.speculative,
                    (SELECT COUNT(*) FROM chunks c WHERE c.job_id=j.id AND c.state='running') AS running
                FROM jobs j WHERE j.status IN ('queued','running') AND j.cancel_requested=0 AND j.cpu<=:cpu AND j.memory_mb<=:memory
                ORDER BY j.priority DESC,running,j.rowid""",
                cpu=worker['cpu'] - active['cpu'] + .00001, memory=worker['memory_mb'] - active['memory'])
            for job in jobs:
                chunk = self.queued_chunk(conn, job, worker, now)
                if chunk:
                    return self.assign(conn, job, chunk, worker, now)
            for job in jobs:  # Nothing is waiting: spend the idle slot on insurance.
                chunk = job['speculative'] and job['running'] and self.straggler(conn, job, worker, now)
                if chunk:
                    return self.assign(conn, job, chunk, worker, now, speculative=True)
            return None

    def queued_chunk(self, conn, job, worker, now):
        # A chunk that failed here goes to a different computer when one could take it. After 30
        # seconds without a taker the preference lapses, so it can never become a deadlock.
        return one(conn, """SELECT c.id,c.ordinal,c.input_hash FROM chunks c
            WHERE c.job_id=:j AND c.state='queued' AND c.available<=:t AND NOT (
                c.failures>0 AND c.available>:t-30
                AND EXISTS (SELECT 1 FROM attempts a WHERE a.chunk_id=c.id AND a.worker_id=:w AND a.state IN ('infrastructure','expired'))
                AND EXISTS (SELECT 1 FROM workers o WHERE o.id!=:w AND o.revoked=0 AND o.expires>:t AND o.heartbeat>:h AND o.mode='accepting'
                    AND o.runtime_id IS NOT NULL AND o.cooldown_until<=:t AND o.cpu>=:cpu AND o.memory_mb>=:memory
                    AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.chunk_id=c.id AND a.worker_id=o.id AND a.state IN ('infrastructure','expired'))))
            ORDER BY c.ordinal LIMIT 1""", j=job['id'], t=now, w=worker['id'], h=now - SUSPECT_SECONDS, cpu=job['cpu'], memory=job['memory_mb'])

    def straggler(self, conn, job, worker, now):
        """A running chunk worth a second copy on this idle worker: its computer went quiet, or it is
        far slower than this job's other chunks. The first copy to finish wins."""
        done = one(conn, """SELECT COUNT(*) AS n FROM attempts a JOIN chunks c ON c.id=a.chunk_id
            WHERE c.job_id=:j AND a.state='succeeded'""", j=job['id'])['n']
        slow_after = None
        if done >= STRAGGLER_MIN_SAMPLES:
            median = one(conn, """SELECT a.finished-a.started AS s FROM attempts a JOIN chunks c ON c.id=a.chunk_id
                WHERE c.job_id=:j AND a.state='succeeded' ORDER BY s LIMIT 1 OFFSET :k""", j=job['id'], k=done // 2)['s']
            slow_after = max(STRAGGLER_MIN_SECONDS, STRAGGLER_FACTOR * median)
        return one(conn, """SELECT c.id,c.ordinal,c.input_hash FROM chunks c
            JOIN attempts a ON a.chunk_id=c.id AND a.state='running' JOIN workers w ON w.id=a.worker_id
            WHERE c.job_id=:j AND c.state='running' AND a.worker_id!=:me AND c.attempt_count<:cap
              AND (w.heartbeat<:quiet OR (:slow IS NOT NULL AND :t-a.started>:slow))
              AND (SELECT COUNT(*) FROM attempts x WHERE x.chunk_id=c.id AND x.state='running')=1
              AND NOT EXISTS (SELECT 1 FROM attempts x WHERE x.chunk_id=c.id AND x.worker_id=:me)
            ORDER BY a.started LIMIT 1""", j=job['id'], me=worker['id'], cap=MAX_LAUNCHES, quiet=now - SUSPECT_SECONDS, slow=slow_after, t=now)

    def assign(self, conn, job, chunk, worker, now, speculative=False):
        attempt, token = uid(), secrets.token_urlsafe(32)
        run(conn, """INSERT INTO attempts(id,chunk_id,worker_id,token_hash,state,started,lease_until,speculative)
            VALUES (:id,:c,:w,:h,'running',:t,:lease,:s)""",
            id=attempt, c=chunk['id'], w=worker['id'], h=digest(token), t=now, lease=now + LEASE_SECONDS, s=int(speculative))
        run(conn, "UPDATE chunks SET state='running',current_attempt=:a,attempt_count=attempt_count+1 WHERE id=:id", a=attempt, id=chunk['id'])
        run(conn, "UPDATE jobs SET status='running' WHERE id=:id AND status='queued'", id=job['id'])
        self.event(conn, job['id'], 'backup' if speculative else 'claimed',
            f"Chunk {chunk['ordinal']} {'backup copy' if speculative else 'assigned'} to {worker['name']}")
        stored = one(conn, 'SELECT i.data,c.code FROM chunk_inputs i,job_code c WHERE i.chunk_id=:c AND c.job_id=:j', c=chunk['id'], j=job['id'])
        meta = encode({'attempt_id': attempt, 'attempt_token': token, 'job_id': job['id'], 'chunk_id': chunk['id'],
            'ordinal': chunk['ordinal'], 'code': stored['code'], 'function_name': job['function_name'],
            'cpu': job['cpu'], 'memory_mb': job['memory_mb'], 'timeout': job['timeout'],
            'code_hash': job['code_hash'], 'input_hash': chunk['input_hash'], 'lease_seconds': LEASE_SECONDS,
            'workspace_id': digest(str(self.workspace))[:16]})
        return meta[:-1] + ',"data":' + stored['data'] + '}'

    # --- Outcomes -------------------------------------------------------------------------------

    def attempt(self, conn, credential, attempt, token, live=True):
        worker = self.worker(conn, credential)
        row = one(conn, '''SELECT a.*,c.job_id,c.state AS chunk_state,c.attempt_count,c.failures,j.status AS job_state,j.cancel_requested
            FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id WHERE a.id=:id''', id=attempt)
        if not row or row['worker_id'] != worker['id'] or not secrets.compare_digest(row['token_hash'], digest(token)):
            raise PermissionError('Attempt ownership mismatch')
        if live and (row['state'] != 'running' or row['lease_until'] <= self.clock() or row['chunk_state'] != 'running'
                     or row['cancel_requested'] or row['job_state'] not in ('queued', 'running')):
            raise Conflict('Attempt is stale, expired or cancelled')
        return row

    def close_attempt(self, conn, attempt, state, error=None):
        run(conn, "UPDATE attempts SET state=:s,finished=:t,error=:e WHERE id=:a AND state='running'",
            s=state, t=self.clock(), e=error, a=attempt['id'])

    def fail_job(self, conn, job, error, state='failed'):
        now = self.clock()
        run(conn, "UPDATE jobs SET status=:s,error=:e,finished=:t WHERE id=:j AND status IN ('queued','running')", s=state, e=error, t=now, j=job)
        run(conn, "UPDATE attempts SET state='cancelled',finished=:t WHERE state='running' AND chunk_id IN (SELECT id FROM chunks WHERE job_id=:j)", t=now, j=job)
        run(conn, "UPDATE chunks SET state='cancelled' WHERE job_id=:j AND state IN ('queued','running')", j=job)
        self.event(conn, job, state, error)

    def settle(self, conn, job):
        """A job with no running chunk is shown as queued again until something picks it up."""
        run(conn, "UPDATE jobs SET status='queued' WHERE id=:j AND status='running' AND NOT EXISTS (SELECT 1 FROM chunks WHERE job_id=:j AND state='running')", j=job)

    def sibling(self, conn, attempt):
        return one(conn, "SELECT id FROM attempts WHERE chunk_id=:c AND state='running' AND id!=:a LIMIT 1", c=attempt['chunk_id'], a=attempt['id'])

    def requeue(self, conn, attempt, error, blame=True):
        """Put a chunk back after its attempt was closed. Only blamed failures use up the retry budget."""
        failures = attempt['failures'] + int(blame)
        run(conn, 'UPDATE chunks SET failures=:f WHERE id=:c', f=failures, c=attempt['chunk_id'])
        other = self.sibling(conn, attempt)
        if other:  # The backup copy is still running and now carries the chunk alone.
            run(conn, 'UPDATE chunks SET current_attempt=:a WHERE id=:c', a=other['id'], c=attempt['chunk_id'])
        elif failures < MAX_ATTEMPTS and attempt['attempt_count'] < MAX_LAUNCHES:
            run(conn, "UPDATE chunks SET state='queued',current_attempt=NULL,available=:t WHERE id=:c",
                t=self.clock() + (2 ** failures if blame else 0), c=attempt['chunk_id'])
            self.settle(conn, attempt['job_id'])
            self.event(conn, attempt['job_id'], 'retry_wait', error)
        else:
            run(conn, "UPDATE chunks SET state='failed' WHERE id=:c", c=attempt['chunk_id'])
            self.fail_job(conn, attempt['job_id'], 'Infrastructure attempt limit reached: ' + error)

    def blame_worker(self, conn, worker_id):
        """Rest a computer that keeps failing, for longer each time, so it cannot eat a whole queue."""
        streak = one(conn, 'SELECT fail_streak FROM workers WHERE id=:w', w=worker_id)['fail_streak'] + 1
        rest = min(QUARANTINE_MAX, QUARANTINE_BASE * 2 ** min(10, streak - QUARANTINE_AFTER)) if streak >= QUARANTINE_AFTER else 0
        run(conn, 'UPDATE workers SET fail_streak=:s,cooldown_until=:c WHERE id=:w', s=streak, c=self.clock() + rest if rest else 0, w=worker_id)

    def complete(self, credential, attempt_id, token, req):
        serialized = encode(req.model_dump())
        fingerprint = digest(serialized)
        wake = False
        with self.tx() as conn:
            attempt = self.attempt(conn, credential, attempt_id, token, live=False)
            if attempt['completion_hash']:
                if attempt['completion_hash'] != fingerprint:
                    raise Conflict('Completion retransmission changed payload')
                return {'accepted': True, 'duplicate': True}
            self.attempt(conn, credential, attempt_id, token)
            output = encode(req.result) if req.status == 'succeeded' and req.result is not None else None
            if req.status == 'succeeded' and output is None:
                raise Conflict('Successful output must be a JSON list')
            if len(serialized) > self.limits.chunk_output_bytes:
                req = req.model_copy(update={'status': 'invalid_result', 'result': None, 'error': 'Chunk output exceeds configured limit'})
            elif output:
                size = one(conn, 'SELECT output_bytes FROM jobs WHERE id=:j', j=attempt['job_id'])['output_bytes']
                if size + len(output) > self.limits.job_output_bytes or self.storage_size(conn) + len(output) * 2 > self.limits.workspace_bytes:
                    req = req.model_copy(update={'status': 'invalid_result', 'result': None, 'error': 'Job or workspace output budget exhausted'})
            now = self.clock()
            run(conn, '''UPDATE attempts SET state=:s,finished=:t,completion_hash=:h,error=:e,runtime_id=:r,exit_code=:x,duration=:d,
                run_seconds=:rs,warm=:warm WHERE id=:id''', s=req.status, t=now, h=fingerprint, e=req.error, r=req.runtime_id,
                x=req.exit_code, d=req.duration, rs=req.run_seconds, warm=int(req.warm), id=attempt_id)
            error = req.error or req.status
            if req.status == 'succeeded':
                # First finished copy wins. Any other copy is closed here, in the same transaction, so
                # its late result can only be rejected and its worker is told to stop at its next heartbeat.
                run(conn, "UPDATE attempts SET state='superseded',finished=:t WHERE chunk_id=:c AND state='running'", t=now, c=attempt['chunk_id'])
                run(conn, 'INSERT INTO chunk_results VALUES (:c,:r)', c=attempt['chunk_id'], r=output)
                run(conn, "UPDATE chunks SET state='succeeded',current_attempt=:a,result_items=:n WHERE id=:c",
                    a=attempt_id, n=len(req.result), c=attempt['chunk_id'])
                run(conn, 'UPDATE jobs SET done_chunks=done_chunks+1,output_bytes=output_bytes+:n WHERE id=:j', n=len(output), j=attempt['job_id'])
                run(conn, "UPDATE jobs SET status='succeeded',finished=:t WHERE id=:j AND done_chunks=total_chunks AND cancel_requested=0", t=now, j=attempt['job_id'])
                self.settle(conn, attempt['job_id'])
                run(conn, 'UPDATE workers SET fail_streak=0,cooldown_until=0 WHERE id=:w AND fail_streak>0', w=attempt['worker_id'])
            elif req.status == 'infrastructure':
                self.blame_worker(conn, attempt['worker_id'])
                self.requeue(conn, attempt, error)
                wake = True
            elif req.status == 'interrupted':
                self.requeue(conn, attempt, error, blame=False)
                wake = True
            elif req.status == 'timeout' and self.sibling(conn, attempt):
                self.requeue(conn, attempt, error, blame=False)  # a slow computer; let the backup copy decide
            else:
                run(conn, "UPDATE chunks SET state='failed' WHERE id=:c", c=attempt['chunk_id'])
                self.fail_job(conn, attempt['job_id'], error)
            self.event(conn, attempt['job_id'], req.status, f"Chunk completion: {req.status}")
        if wake:
            self.on_work()
        return {'accepted': True, 'duplicate': False}

    def append_log(self, credential, attempt, token, req):
        with self.tx() as conn:
            self.attempt(conn, credential, attempt, token, live=False)
            old = one(conn, 'SELECT * FROM logs WHERE attempt_id=:a AND seq=:s', a=attempt, s=req.seq)
            if old:
                if old['text'] != req.text or old['stream'] != req.stream:
                    raise Conflict('Log sequence reused with different content')
                return
            self.attempt(conn, credential, attempt, token)
            size = one(conn, 'SELECT COALESCE(SUM(LENGTH(CAST(text AS BLOB))),0) AS n FROM logs WHERE attempt_id=:a', a=attempt)['n']
            if size + len(req.text.encode('utf-8')) > self.limits.attempt_log_bytes or self.storage_size(conn) + len(req.text.encode('utf-8')) > self.limits.workspace_bytes:
                raise Conflict('Attempt log limit reached')
            run(conn, 'INSERT INTO logs VALUES (:a,:s,:stream,:text,:t)', a=attempt, s=req.seq, stream=req.stream, text=req.text, t=self.clock())

    def reap(self):
        with self.tx() as conn:
            now = self.clock()
            expired = rows(conn, '''SELECT a.*,c.job_id,c.state AS chunk_state,c.attempt_count,c.failures,j.cancel_requested,j.status AS job_state,w.revoked
                FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id JOIN workers w ON w.id=a.worker_id
                WHERE a.state='running' AND (a.lease_until<=:t OR w.revoked=1 OR w.expires<=:t)''', t=now)
            for attempt in expired:
                # Failing one chunk can already have closed the others of its job.
                state = one(conn, 'SELECT a.state,j.status FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id WHERE a.id=:a', a=attempt['id'])
                if state['state'] != 'running':
                    continue
                self.close_attempt(conn, attempt, 'expired', 'Lease expired or worker revoked')
                if attempt['cancel_requested'] or state['status'] not in ('queued', 'running'):
                    run(conn, "UPDATE chunks SET state='cancelled' WHERE id=:c AND state='running'", c=attempt['chunk_id'])
                else:
                    self.requeue(conn, attempt, 'Lease expired or worker revoked')
            # One lost connection is one strike, however many chunks that computer was holding.
            for worker in {attempt['worker_id'] for attempt in expired if not attempt['revoked']}:
                self.blame_worker(conn, worker)
            run(conn, 'DELETE FROM sessions WHERE expires<=:t', t=now)
            run(conn, 'DELETE FROM tickets WHERE expires<=:t', t=now)
            run(conn, 'DELETE FROM pair_limits WHERE window<:t', t=now - 3600)
        if expired:
            self.on_work()

    def cancel(self, job):
        with self.tx() as conn:
            row = one(conn, 'SELECT * FROM jobs WHERE id=:j', j=job)
            if not row:
                raise KeyError(job)
            if row['status'] in ('queued', 'running'):
                run(conn, 'UPDATE jobs SET cancel_requested=1 WHERE id=:j', j=job)
                self.fail_job(conn, job, 'Cancelled by user', 'cancelled')

    # --- Reading --------------------------------------------------------------------------------

    def result_parts(self, conn, job, limit=-1):
        row = one(conn, 'SELECT status FROM jobs WHERE id=:j', j=job)
        if not row:
            raise KeyError(job)
        if row['status'] != 'succeeded':
            raise Conflict('Result is available after successful completion')
        return [part['result'] for part in rows(conn, '''SELECT r.result FROM chunks c JOIN chunk_results r ON r.chunk_id=c.id
            WHERE c.job_id=:j ORDER BY c.ordinal LIMIT :n''', j=job, n=limit)]

    def result_text(self, job):
        """The combined JSON list. Parts are already canonical JSON, so joining them needs no parsing."""
        with self.read() as conn:
            return '[' + ','.join(part[1:-1] for part in self.result_parts(conn, job) if part != '[]') + ']'

    def result(self, job):
        return json.loads(self.result_text(job))

    def preview(self, job, count=10):
        with self.read() as conn:
            items = []
            for part in self.result_parts(conn, job, count):
                items.extend(json.loads(part))
            total = one(conn, 'SELECT COALESCE(SUM(result_items),0) AS n FROM chunks WHERE job_id=:j', j=job)['n']
            if len(items) < count and total > len(items):  # the first chunks returned very little
                items = [item for part in self.result_parts(conn, job) for item in json.loads(part)]
            return {'items': items[:count], 'total_items': total}

    def job(self, job, limit=-1):
        with self.read() as conn:
            row = one(conn, 'SELECT * FROM jobs WHERE id=:j', j=job)
            if not row:
                raise KeyError(job)
            row.pop('idempotency_key')
            row['chunks'] = rows(conn, 'SELECT id,ordinal,state,current_attempt,attempt_count,failures,available FROM chunks WHERE job_id=:j ORDER BY ordinal LIMIT :n', j=job, n=limit)
            row['attempts'] = rows(conn, '''SELECT * FROM (SELECT a.id,a.chunk_id,c.ordinal,a.worker_id,w.name AS worker_name,a.state,a.started,a.finished,a.lease_until,a.error,
                a.runtime_id,a.exit_code,a.duration,a.run_seconds,a.warm,a.speculative
                FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN workers w ON w.id=a.worker_id WHERE c.job_id=:j ORDER BY a.started DESC LIMIT :n) ORDER BY started''', j=job, n=limit)
            row['completed_chunks'] = row['done_chunks']
            states = {x['state']: x['n'] for x in rows(conn, 'SELECT state,COUNT(*) AS n FROM chunks WHERE job_id=:j GROUP BY state', j=job)}
            row['running_chunks'], row['queued_chunks'] = states.get('running', 0), states.get('queued', 0)
            row['events'] = rows(conn, 'SELECT * FROM events WHERE job_id=:j ORDER BY id DESC LIMIT 100', j=job)
            row['stats'] = self.stats(conn, row)
            row['server_time'] = self.clock()
            row['queued_reason'] = self.queued_reason(conn, row) if row['queued_chunks'] else None
            return row

    def stats(self, conn, job):
        """What distribution bought this job: compute time done per second of waiting."""
        by_worker = rows(conn, """SELECT w.name,a.worker_id,SUM(a.state='succeeded') AS chunks,COUNT(*) AS attempts,
                SUM(CASE WHEN a.state='succeeded' THEN COALESCE(a.run_seconds,a.duration,0) ELSE 0 END) AS seconds,
                SUM(CASE WHEN a.state='succeeded' THEN COALESCE(a.duration,0) ELSE 0 END) AS busy,
                SUM(a.speculative) AS backups,SUM(a.speculative AND a.state='succeeded') AS backup_wins,SUM(a.warm) AS warm,
                SUM(a.state IN ('infrastructure','expired','interrupted')) AS lost
            FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN workers w ON w.id=a.worker_id
            WHERE c.job_id=:j GROUP BY a.worker_id ORDER BY chunks DESC""", j=job['id'])
        started = one(conn, 'SELECT MIN(a.started) AS t FROM attempts a JOIN chunks c ON c.id=a.chunk_id WHERE c.job_id=:j', j=job['id'])['t']
        total = lambda key: sum(w[key] or 0 for w in by_worker)
        wall = max(0, (job['finished'] or self.clock()) - started) if started else 0
        return {'wait_seconds': max(0, (started or self.clock()) - job['created']) if job['total_chunks'] else 0,
            'wall_seconds': wall, 'compute_seconds': total('seconds'), 'overhead_seconds': max(0, total('busy') - total('seconds')),
            'speedup': total('seconds') / wall if wall else None, 'attempts': total('attempts'), 'lost_attempts': total('lost'),
            'backups': total('backups'), 'backup_wins': total('backup_wins'), 'warm_starts': total('warm'), 'workers': by_worker}

    def queued_reason(self, conn, job):
        now = self.clock()
        earliest = one(conn, "SELECT MIN(available) AS t FROM chunks WHERE job_id=:j AND state='queued'", j=job['id'])['t']
        online = rows(conn, 'SELECT * FROM workers WHERE heartbeat>:h AND revoked=0 AND expires>:t', h=now - LEASE_SECONDS, t=now)
        eligible = [w for w in online if w['mode'] == 'accepting' and w['runtime_id'] and w['cpu'] >= job['cpu'] and w['memory_mb'] >= job['memory_mb']]
        if earliest > now:
            return f'Infrastructure retry backoff: next chunk eligible in {earliest - now:.1f}s'
        if not online:
            return 'Waiting for a worker to connect and heartbeat'
        if not eligible:
            return 'Online workers are paused, missing their runtime, or have CPU/RAM budgets smaller than this job needs'
        if all(w['cooldown_until'] > now for w in eligible):
            return f"Every eligible worker is resting after repeated failures; the next one returns in {min(w['cooldown_until'] for w in eligible) - now:.0f}s"
        return 'Waiting for an accepting worker to claim queued chunks; running attempts may reserve its CPU/RAM/concurrency'

    def status(self):
        with self.read() as conn:
            now = self.clock()
            jobs = rows(conn, '''SELECT id,status,created,finished,priority,parent_id,error,total_chunks,done_chunks AS completed_chunks
                FROM jobs ORDER BY created DESC LIMIT 100''')
            workers = rows(conn, 'SELECT id,name,heartbeat,mode,cpu,memory_mb,concurrency,runtime_id,revoked,expires,fail_streak,cooldown_until FROM workers ORDER BY created')
            active = rows(conn, '''SELECT a.id,a.worker_id,j.cpu,j.memory_mb FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN jobs j ON j.id=c.job_id
                WHERE a.state='running' AND a.lease_until>:t''', t=now)
            for worker in workers:
                worker['heartbeat_age'] = max(0, now - worker['heartbeat'])
                worker['online'] = worker['heartbeat_age'] < LEASE_SECONDS and not worker['revoked'] and worker['expires'] > now
                worker['resting_seconds'] = max(0, worker['cooldown_until'] - now)
                mine = [a for a in active if a['worker_id'] == worker['id']]
                worker['active_attempts'] = [a['id'] for a in mine]
                worker['reserved_cpu'] = sum(a['cpu'] for a in mine)
                worker['reserved_memory_mb'] = sum(a['memory_mb'] for a in mine)
            active_jobs = one(conn, "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued','running')")['n']
            return {'jobs': jobs, 'workers': workers, 'active_jobs': active_jobs, 'server_time': now}

    def live(self, tiles=120, attempts=400):
        """The newest active job, or else the newest one, for a page that asks several times a second."""
        with self.read() as conn:
            now = self.clock()
            job = one(conn, '''SELECT id,status,created,finished,total_chunks,done_chunks FROM jobs
                ORDER BY status IN ('queued','running') DESC, created DESC LIMIT 1''')
            shown, history, accepted = None, [], {}
            if job:
                job['running_chunks'] = one(conn, "SELECT COUNT(*) AS n FROM chunks WHERE job_id=:j AND state='running'", j=job['id'])['n']
                if job['total_chunks'] <= tiles:
                    shown = rows(conn, 'SELECT ordinal,state FROM chunks WHERE job_id=:j ORDER BY ordinal', j=job['id'])
                history = rows(conn, '''SELECT * FROM (SELECT a.id,c.ordinal,a.worker_id,w.name AS worker_name,a.state,a.started,a.finished,a.speculative
                    FROM attempts a JOIN chunks c ON c.id=a.chunk_id JOIN workers w ON w.id=a.worker_id
                    WHERE c.job_id=:j ORDER BY a.started DESC LIMIT :n) ORDER BY started''', j=job['id'], n=attempts)
                accepted = {x['k']: x['n'] for x in rows(conn, '''SELECT a.worker_id AS k,COUNT(*) AS n FROM attempts a JOIN chunks c ON c.id=a.chunk_id
                    WHERE c.job_id=:j AND a.state='succeeded' GROUP BY a.worker_id''', j=job['id'])}
            workers = rows(conn, 'SELECT id,name,heartbeat,mode,cooldown_until FROM workers WHERE revoked=0 AND expires>:t ORDER BY created', t=now)
            involved = {a['worker_id'] for a in history}
            for worker in workers:
                worker['heartbeat_age'] = max(0, now - worker['heartbeat'])
                worker['online'] = worker['heartbeat_age'] < LEASE_SECONDS
                worker['resting_seconds'] = max(0, worker.pop('cooldown_until') - now)
                worker['accepted'] = accepted.get(worker['id'], 0)
            return {'job': job, 'chunks': shown, 'attempts': history, 'server_time': now,
                'workers': [w for w in workers if w['online'] or w['id'] in involved]}

    def metrics(self):
        """Prometheus text format, computed from durable state so a coordinator restart loses nothing."""
        with self.read() as conn:
            now, lines = self.clock(), []

            def metric(name, kind, about, samples):
                lines.extend([f'# HELP distributedexec_{name} {about}', f'# TYPE distributedexec_{name} {kind}'])
                lines.extend(f'distributedexec_{name}{labels} {value}' for labels, value in samples)

            def grouped(name, kind, about, label, sql, **params):
                metric(name, kind, about, [('{%s="%s"}' % (label, x['k']), x['n']) for x in rows(conn, sql, **params)])

            grouped('jobs', 'gauge', 'Jobs by status.', 'status', 'SELECT status AS k,COUNT(*) AS n FROM jobs GROUP BY status')
            grouped('chunks', 'gauge', 'Chunks by state; queued is the backlog.', 'state', 'SELECT state AS k,COUNT(*) AS n FROM chunks GROUP BY state')
            grouped('attempts_total', 'counter', 'Finished attempts by outcome.', 'outcome', "SELECT state AS k,COUNT(*) AS n FROM attempts WHERE state!='running' GROUP BY state")
            totals = one(conn, """SELECT COALESCE(SUM(speculative),0) AS backups,COALESCE(SUM(speculative AND state='succeeded'),0) AS wins,
                COALESCE(SUM(warm),0) AS warm,COUNT(duration) AS n,COALESCE(SUM(duration),0) AS seconds FROM attempts""")
            metric('backup_attempts_total', 'counter', 'Backup copies started for slow or silent workers.', [('', totals['backups'])])
            metric('backup_wins_total', 'counter', 'Backup copies that finished first.', [('', totals['wins'])])
            metric('warm_starts_total', 'counter', 'Chunks run in an already started container.', [('', totals['warm'])])
            metric('attempt_seconds', 'summary', 'Time from container dispatch to result.', [('_sum', totals['seconds']), ('_count', totals['n'])])
            oldest = one(conn, "SELECT MIN(available) AS t FROM chunks WHERE state='queued'")['t']
            metric('oldest_queued_chunk_seconds', 'gauge', 'Age of the oldest waiting chunk; alert on this one.', [('', max(0, now - oldest) if oldest else 0)])
            workers = one(conn, '''SELECT COALESCE(SUM(heartbeat>:h),0) AS online,COALESCE(SUM(cooldown_until>:t),0) AS resting
                FROM workers WHERE revoked=0 AND expires>:t''', h=now - LEASE_SECONDS, t=now)
            metric('workers_online', 'gauge', 'Workers with a recent heartbeat.', [('', workers['online'])])
            metric('workers_quarantined', 'gauge', 'Workers resting after repeated failures.', [('', workers['resting'])])
            metric('storage_bytes', 'gauge', 'Workspace content size.', [('', self.storage_size(conn))])
            metric('storage_limit_bytes', 'gauge', 'Workspace content budget.', [('', self.limits.workspace_bytes)])
            return '\n'.join(lines) + '\n'
