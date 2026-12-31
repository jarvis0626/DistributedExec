"""Worker service. No submitted Python code executes in this process.

One thread per concern, so none can delay another:
  claimer    holds a request open at the host until there is a chunk to run
  execute    one per running chunk: container, then report
  heartbeat  renews leases every three seconds and learns which chunks to stop
  reporter   sends live logs, and replays anything the host has not confirmed
  safety     stops a chunk whose lease could not be renewed in time
"""
import gzip
import json
import logging
import random
import threading
import time
import uuid
from pathlib import Path
import requests
from .credentials import load
from .models import Completion
from .paths import private_file
from .runtime import DockerExecutor, check_runtime
from .store import encode

LOG = logging.getLogger(__name__)
CLAIM_WAIT = 8


def write_json(path, value):
    staging = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        private_file(staging, encode(value))
        for attempt in range(6):
            try:
                staging.replace(path)
                return
            except OSError as exc:
                # Windows readers can briefly deny replacement; retain the last complete file.
                if getattr(exc, 'winerror', None) not in (5, 32, 33) or attempt == 5:
                    raise
                time.sleep(.02 * (attempt + 1))
    finally:
        staging.unlink(missing_ok=True)


class Agent:
    def __init__(self, config, executor=None):
        self.config = config
        self.host = config['host'].rstrip('/')
        self.credential = load(config['credential_ref'])
        if not self.credential:
            raise RuntimeError('Stored worker credential unavailable; pair again')
        self.root = Path(config['service_dir']).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.outbox = self.root / 'outbox'
        self.outbox.mkdir(exist_ok=True)
        self.executor = executor or DockerExecutor(config['endpoint'], config['worker_id'])
        self.active = {}
        self.unreported = set()  # finished, but the host has not confirmed the result yet
        self.reporting = set()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.mode = 'accepting'
        self.error = None
        self.connection = 'connecting'
        self.runtime_id = None
        self.hb_wake = threading.Event()
        self.hb_ready = threading.Event()
        self.slot_wake = threading.Event()
        self.report_wake = threading.Event()
        self.sent_logs = {}
        self.protocol = 1  # learned from the host's first heartbeat reply
        self.sessions = threading.local()

    def session(self):
        # One kept-open connection per thread instead of a new TCP handshake for every call.
        if not hasattr(self.sessions, 'value'):
            self.sessions.value = requests.Session()
        return self.sessions.value

    def request(self, route, payload=None, token=None, retry=True, timeout=(3, 5)):
        headers = {'Authorization': 'Bearer ' + self.credential, 'Content-Type': 'application/json'}
        if token:
            headers['X-Attempt-Token'] = token
        body = b'' if payload is None else encode(payload).encode('ascii')
        if self.protocol >= 2 and len(body) > 2048:
            body = gzip.compress(body, compresslevel=1)
            headers['Content-Encoding'] = 'gzip'
        last = None
        for index in range(3 if retry else 1):
            try:
                response = self.session().post(self.host + route, data=body, headers=headers, timeout=timeout)
                response.raise_for_status()
                return response.json()
            except requests.HTTPError:
                raise
            except requests.RequestException as exc:
                last = exc
                if index < 2 and retry:
                    self.stop.wait(0.5 * (index + 1))
        raise last

    def heartbeat(self):
        while not self.stop.is_set():
            with self.lock:
                ids = list(self.active)
                # Finished-but-unconfirmed chunks are still ours; the host must not hand them out again.
                known = (ids + [x for x in self.unreported if x not in self.active])[:32]
            sent = time.monotonic()
            try:
                response = self.request('/api/worker/heartbeat', {'attempts': known, 'mode': self.mode, 'runtime_id': self.runtime_id}, retry=False)
                self.protocol = response.get('protocol', 1)
                with self.lock:
                    for attempt in ids:
                        active = self.active.get(attempt)
                        if not active:
                            continue
                        if attempt in response['renewed']:
                            # Use the send time, not the receive time: response latency never extends safety.
                            active['deadline'] = sent + response['renewed'][attempt] - 5
                        else:
                            active['stop'].set()
                self.connection = 'connected'
                self.error = None
                self.hb_ready.set()
            except Exception as exc:
                self.connection = 'disconnected'
                self.error = str(exc)[:1500]
                if isinstance(exc, requests.HTTPError) and exc.response.status_code == 401:
                    self.mode = 'stopped'
                    self.stop_now()
            finally:
                self.hb_wake.wait(3)
                self.hb_wake.clear()

    def stop_now(self):
        self.mode = 'stopped'
        with self.lock:
            for item in self.active.values():
                item['stop'].set()

    def commands(self):
        path = self.root / 'command.json'
        if not path.exists():
            return
        try:
            command = json.loads(path.read_text(encoding='utf-8'))['command']
            path.unlink(missing_ok=True)
            if command == 'stop':
                self.stop_now()
            elif command in ('paused', 'accepting', 'draining'):
                self.mode = command
            self.hb_wake.set()
            self.slot_wake.set()
        except (OSError, ValueError, KeyError):
            pass

    # --- Reporting ------------------------------------------------------------------------------

    def report(self, path):
        """Send what the host has not confirmed yet. Returns False when another thread is already on it."""
        with self.lock:
            if path.stem in self.reporting:
                return False
            self.reporting.add(path.stem)
        try:
            if path.exists():
                self.send_report(path)
            return True
        finally:
            with self.lock:
                self.reporting.discard(path.stem)

    def send_report(self, path):
        pending = json.loads(path.read_text(encoding='utf-8'))
        task = pending['task']
        ident = task['attempt_id']
        route = f"/api/worker/attempts/{ident}"
        try:
            for log in pending['logs'][self.sent_logs.get(ident, 0):]:
                try:
                    self.request(route + '/logs', log, task['attempt_token'])
                except requests.HTTPError as exc:
                    # A tighter coordinator log limit should truncate logs, not lose the completion.
                    if exc.response.status_code != 409 or 'log limit' not in exc.response.text.lower():
                        raise
                self.sent_logs[ident] = log['seq'] + 1
            if pending.get('completion'):
                completion = pending['completion']
                if self.protocol < 2:
                    completion = {key: value for key, value in completion.items() if key not in ('run_seconds', 'warm')}
                try:
                    self.request(route + '/complete', completion, task['attempt_token'], timeout=(3, 30))
                except requests.HTTPError as exc:
                    if exc.response.status_code not in (413, 422):
                        raise
                    # Sending the same bytes again can never succeed, so fail the chunk with the reason.
                    self.request(route + '/complete', completion | {'status': 'invalid_result', 'result': None,
                        'error': f'Host refused this result (HTTP {exc.response.status_code})'}, task['attempt_token'])
                path.unlink(missing_ok=True)
        except requests.HTTPError as exc:
            if exc.response.status_code in (401, 409, 404):
                LOG.info('Discarding rejected stale report for attempt %s (HTTP %s)', ident, exc.response.status_code)
                path.unlink(missing_ok=True)
            else:
                raise
        if not path.exists():
            self.sent_logs.pop(ident, None)
            with self.lock:
                self.unreported.discard(ident)
                item = self.active.get(ident)
                if item:
                    item['reported'].set()

    def reporter(self):
        while not self.stop.is_set():
            self.report_wake.wait(1)
            self.report_wake.clear()
            for path in list(self.outbox.glob('*.json'))[:32]:
                if self.stop.is_set():
                    break
                try:
                    self.report(path)
                except Exception:
                    pass  # Durable outbox is replayed with the same sequence IDs and completion hash.

    def recover_outbox(self):
        """After a crash: results that were already durable are sent, unfinished chunks are given back."""
        for path in self.outbox.glob('*.json'):
            try:
                pending = json.loads(path.read_text(encoding='utf-8'))
                if not pending.get('completion'):
                    pending['completion'] = Completion(status='interrupted', error='Worker restarted during this chunk',
                        runtime_id=self.runtime_id or 'unknown').model_dump()
                    write_json(path, pending)
                self.unreported.add(pending['task']['attempt_id'])
            except (OSError, ValueError, KeyError):
                LOG.warning('Removing unreadable outbox entry %s', path.name)
                path.unlink(missing_ok=True)
        self.report_wake.set()

    # --- Running --------------------------------------------------------------------------------

    def safety(self, owner_alive):
        while not self.stop.is_set():
            if not owner_alive():
                self.stop_now()
            with self.lock:
                for item in self.active.values():
                    if time.monotonic() >= item['deadline']:
                        item['stop'].set()
            self.stop.wait(0.1)

    def claimer(self):
        failures = 0
        while not self.stop.is_set():
            with self.lock:
                free = len(self.active) < self.config['concurrency']
            if self.mode != 'accepting' or not self.hb_ready.is_set() or not free:
                self.slot_wake.wait(0.2)
                self.slot_wake.clear()
                continue
            sent = time.monotonic()
            try:
                task = self.request(f'/api/worker/claim?wait={CLAIM_WAIT}', retry=False, timeout=(3, CLAIM_WAIT + 15))
                failures = 0
            except Exception as exc:
                self.error = str(exc)[:1500]
                failures += 1
                # Jitter keeps a room full of workers from returning in step after the host restarts.
                self.stop.wait(min(5, .3 * 2 ** min(failures, 5)) * random.uniform(.5, 1))
                continue
            if task.get('attempt_id') and not self.stop.is_set():
                ident = task['attempt_id']
                with self.lock:
                    self.active[ident] = {'stop': threading.Event(), 'deadline': sent + task['lease_seconds'] - 5,
                        'reported': threading.Event(), 'cpu': task['cpu'], 'memory_mb': task['memory_mb'], 'ordinal': task['ordinal'], 'job_id': task['job_id']}
                    if self.mode == 'stopped':
                        self.active[ident]['stop'].set()
                threading.Thread(target=self.execute, args=(task,), daemon=True).start()
            elif time.monotonic() - sent < .3:
                self.stop.wait(.3)  # a host without long polling answers at once

    def execute(self, task):
        attempt = task['attempt_id']
        with self.lock:
            item = self.active[attempt]
        spool = self.outbox / (attempt + '.json')
        pending = {'task': {'attempt_id': attempt, 'attempt_token': task['attempt_token']}, 'logs': [], 'completion': None}
        spool_lock = threading.Lock()

        def log(stream, content):
            with spool_lock:
                pending['logs'].append({'seq': len(pending['logs']), 'stream': stream, 'text': content})
                write_json(spool, pending)
            self.report_wake.set()

        def persist(response):
            completion = Completion.model_validate(response).model_dump()
            with self.lock:
                self.unreported.add(attempt)
            with spool_lock:
                pending['completion'] = completion
                write_json(spool, pending)

        try:
            write_json(spool, pending)
            try:
                self.executor.execute(task, item['stop'], log, persist=persist)
            except Exception as exc:
                self.error = str(exc)[:1500]
                LOG.exception('Attempt execution failed: %s', attempt)
                if not pending['completion']:
                    # Say so now; staying silent would cost the job a full lease timeout.
                    persist({'status': 'infrastructure', 'error': str(exc)[:32768], 'runtime_id': self.runtime_id or 'unknown'})
            delay = .05
            while not item['reported'].is_set() and time.monotonic() < item['deadline']:
                try:
                    busy = not self.report(spool)
                except Exception:
                    busy, delay = False, min(2, delay * 2)
                item['reported'].wait(.02 if busy else delay)
        except Exception as exc:
            self.error = str(exc)[:1500]
            LOG.exception('Attempt report failed: %s', attempt)
        finally:
            with self.lock:
                self.active.pop(attempt, None)
            self.slot_wake.set()

    def prepare(self):
        runtime = check_runtime(self.config['endpoint'])
        if runtime['state'] != 'ready':
            raise RuntimeError(runtime['message'])
        self.runtime_id = runtime['image_id']

    def run(self, owner_alive=lambda: True):
        self.prepare()
        self.executor.reconcile()
        self.recover_outbox()
        threads = [threading.Thread(target=target, args=args, daemon=True) for target, args in
                   ((self.heartbeat, ()), (self.reporter, ()), (self.safety, (owner_alive,)), (self.claimer, ()))]
        for thread in threads:
            thread.start()
        try:
            while True:
                self.commands()
                if not owner_alive():
                    self.stop_now()
                with self.lock:
                    snapshots = [{key: item[key] for key in ('cpu', 'memory_mb', 'ordinal', 'job_id')} | {'id': ident} for ident, item in self.active.items()]
                try:
                    write_json(self.root / 'state.json', {'connection': self.connection, 'mode': self.mode, 'error': self.error,
                        'active': snapshots, 'reserved_cpu': sum(x['cpu'] for x in snapshots),
                        'reserved_memory_mb': sum(x['memory_mb'] for x in snapshots), 'updated': time.time()})
                except OSError:
                    LOG.warning('Status file is busy; it will be written again shortly')
                if self.mode in ('draining', 'stopped') and not snapshots:
                    break
                self.executor.sweep()
                self.stop.wait(0.3)
        finally:
            self.stop_now()
            until = time.monotonic() + 12
            while self.active and time.monotonic() < until:
                time.sleep(0.1)
            self.stop.set()
            for event in (self.hb_wake, self.slot_wake, self.report_wake):
                event.set()
            for thread in threads[:3]:  # the claimer may be inside a held request; it is a daemon thread
                thread.join(timeout=9)
            try:
                self.request('/api/worker/heartbeat', {'attempts': [], 'mode': 'stopped', 'runtime_id': self.runtime_id}, retry=False)
            except Exception:
                pass
            self.executor.reconcile()
