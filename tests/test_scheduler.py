"""Scheduling decisions of the version 2 coordinator, on a clock the test controls."""
import json
import re
import sqlite3
import time
import pytest
from test_store import store, register, submit, complete
from distributedexec.models import Completion, Heartbeat, LogRequest, RunRequest
from distributedexec.paths import assets
from distributedexec.store import Conflict, Store, encode, digest, one, statements, LEASE_SECONDS, QUARANTINE_AFTER


def beat(store, worker, *tasks):
    return store.heartbeat(worker, Heartbeat(attempts=[t['attempt_id'] for t in tasks], runtime_id='sha256:test'))['renewed']


def finish(store, worker, task, status, **values):
    return store.complete(worker, task['attempt_id'], task['attempt_token'], Completion(status=status, runtime_id='t', **values))


def test_small_job_is_not_starved_by_a_huge_one(store):
    worker = register(store, cpu=4, concurrency=4)
    huge, small = submit(store, list(range(50))), submit(store, [1, 2])
    assert [store.claim(worker)['job_id'] for _ in range(4)] == [huge, small, huge, small]


def test_failed_chunk_moves_to_another_computer(store):
    bad, good = register(store, 'bad'), register(store, 'good')
    submit(store, [1])
    finish(store, bad, store.claim(bad), 'infrastructure', error='disk full')
    store.time[0] += 3
    beat(store, bad); beat(store, good)
    assert store.claim(bad) is None
    assert store.claim(good)


def test_failed_chunk_returns_to_the_only_computer(store):
    only = register(store)
    submit(store, [1])
    finish(store, only, store.claim(only), 'infrastructure')
    store.time[0] += 3
    beat(store, only)
    assert store.claim(only)


def test_placement_preference_cannot_deadlock(store):
    first, second = register(store, 'first'), register(store, 'second')
    submit(store, [1])
    finish(store, first, store.claim(first), 'infrastructure')
    for _ in range(4):  # the other computer stays eligible but never asks for work
        store.time[0] += 9
        beat(store, first); beat(store, second)
    assert store.claim(first)


def test_repeatedly_failing_worker_is_quarantined_then_forgiven(store):
    worker = register(store)
    for _ in range(QUARANTINE_AFTER):
        job = submit(store, [1])
        finish(store, worker, store.claim(worker), 'infrastructure')
        store.cancel(job)
    submit(store, [1])
    assert store.claim(worker) is None
    assert store.status()['workers'][0]['resting_seconds'] == 30
    store.time[0] += 31
    beat(store, worker)
    complete(store, worker, store.claim(worker))
    assert store.status()['workers'][0]['fail_streak'] == 0


def test_script_errors_never_quarantine_a_worker(store):
    worker = register(store)
    for _ in range(5):
        submit(store, [1])
        finish(store, worker, store.claim(worker), 'script_error', error='bug in the script')
    assert store.status()['workers'][0]['fail_streak'] == 0


def run_three_quick_chunks(store, slow, fast):
    """Four chunks: `slow` holds the first while `fast` finishes the rest in one second each."""
    held = store.claim(slow)
    for _ in range(3):
        task = store.claim(fast)
        store.time[0] += 1
        complete(store, fast, task)
    return held


def test_slow_chunk_gets_a_backup_and_first_result_wins(store):
    slow, fast = register(store, 'slow'), register(store, 'fast')
    job = submit(store, [1, 2, 3, 4])
    held = run_three_quick_chunks(store, slow, fast)
    assert store.claim(fast) is None  # not slow enough yet
    store.time[0] += 4
    beat(store, slow, held); beat(store, fast)
    backup = store.claim(fast)
    assert backup['chunk_id'] == held['chunk_id']
    assert store.claim(fast) is None
    complete(store, fast, backup)
    assert store.job(job)['status'] == 'succeeded'
    assert beat(store, slow, held) == {}  # tells the slow computer to stop
    with pytest.raises(Conflict):
        complete(store, slow, held, [999])
    assert store.result(job) == [1, 2, 3, 4]
    stats = store.job(job)['stats']
    assert (stats['backups'], stats['backup_wins']) == (1, 1)


def test_original_can_beat_its_backup(store):
    slow, fast = register(store, 'slow'), register(store, 'fast')
    job = submit(store, [1, 2, 3, 4])
    held = run_three_quick_chunks(store, slow, fast)
    store.time[0] += 4
    beat(store, slow, held); beat(store, fast)
    backup = store.claim(fast)
    complete(store, slow, held)
    with pytest.raises(Conflict):
        complete(store, fast, backup)
    assert store.job(job)['status'] == 'succeeded'


def test_silent_computer_is_covered_before_its_lease_ends(store):
    silent, idle = register(store, 'silent'), register(store, 'idle')
    submit(store, [1])
    held = store.claim(silent)
    store.time[0] += 11
    assert 11 < LEASE_SECONDS
    beat(store, idle)
    assert store.claim(idle)['chunk_id'] == held['chunk_id']


def test_losing_one_of_two_copies_does_not_restart_the_chunk(store):
    silent, idle = register(store, 'silent'), register(store, 'idle')
    job = submit(store, [1])
    store.claim(silent)
    store.time[0] += 11
    beat(store, idle)
    backup = store.claim(idle)
    store.time[0] += 20
    beat(store, idle, backup)
    store.reap()
    detail = store.job(job)
    assert detail['chunks'][0]['state'] == 'running' and detail['chunks'][0]['current_attempt'] == backup['attempt_id']
    complete(store, idle, backup)
    assert store.job(job)['status'] == 'succeeded'


def test_backups_can_be_turned_off(store):
    silent, idle = register(store, 'silent'), register(store, 'idle')
    submit(store, [1], speculative=False)
    store.claim(silent)
    store.time[0] += 11
    beat(store, idle)
    assert store.claim(idle) is None


def test_interruptions_do_not_use_up_the_retry_budget(store):
    worker = register(store)
    job = submit(store, [1])
    for _ in range(6):
        finish(store, worker, store.claim(worker), 'interrupted')  # no waiting: requeued at once
    complete(store, worker, store.claim(worker))
    assert store.job(job)['status'] == 'succeeded'


def test_lost_claim_reply_is_recovered_by_the_next_heartbeat(store):
    worker = register(store)
    submit(store, [1])
    lost = store.claim(worker)  # imagine the reply never arrived
    store.time[0] += 5
    beat(store, worker)
    assert store.claim(worker) is None  # may still be on the wire
    store.time[0] += 6
    beat(store, worker)
    again = store.claim(worker)
    assert again['chunk_id'] == lost['chunk_id'] and again['attempt_id'] != lost['attempt_id']


def test_one_lost_connection_is_one_strike(store):
    worker = register(store, cpu=8, concurrency=8, memory_mb=8192)
    submit(store, list(range(8)))
    for _ in range(8):
        assert store.claim(worker)
    store.time[0] += LEASE_SECONDS + 1
    store.reap()
    assert store.status()['workers'][0]['fail_streak'] == 1


def test_automatic_chunk_size_follows_the_cluster(store):
    def chunks(data, **settings):
        return store.job(store.submit(RunRequest(code='x', dataset=data, **settings)))['total_chunks']
    assert chunks(list(range(8))) == 8
    assert chunks(list(range(1000))) == 8  # nobody online: assume two slots
    register(store, 'a', cpu=4, concurrency=4)
    register(store, 'b', cpu=2, concurrency=4)
    assert chunks(list(range(2400))) == 24  # (4 + 2 slots) * 4
    assert chunks(list(range(2400)), chunk_size=1000) == 3
    assert chunks(['x' * 1024 * 1024] * 9, memory_mb=1024) == 9  # large items are not bundled
    assert chunks([]) == 0


def test_large_job_claims_stay_fast(store):
    """Version 1 needed ten seconds for this single claim, longer than workers wait for a reply."""
    worker = register(store)
    submit(store, ['x' * 10000] * 1000)
    started = time.perf_counter()
    assert store.claim(worker)
    assert time.perf_counter() - started < 1


def test_usage_counter_matches_a_full_scan(store):
    worker = register(store)
    submit(store, ['ü' * 50, 2])
    task = store.claim(worker)
    store.append_log(worker, task['attempt_id'], task['attempt_token'], LogRequest(seq=0, text='ü'))
    complete(store, worker, task)
    with store.read() as conn:
        scanned = sum(one(conn, f'SELECT COALESCE(SUM(LENGTH(CAST({column} AS BLOB))),0) AS n FROM {table}')['n'] for table, column in
            [('job_code', 'code'), ('chunk_inputs', 'data'), ('chunk_results', 'result'), ('logs', 'text'), ('events', 'message')])
        assert store.storage_size(conn) == scanned


def test_retry_rebuilds_the_original_submission(store):
    job = submit(store, [1, 'zwei', {'three': [3]}], cpu=.5, timeout=9, priority=2)
    store.cancel(job)
    status, request = store.request(job)
    assert status == 'cancelled'
    assert request.dataset == [1, 'zwei', {'three': [3]}]
    assert (request.cpu, request.timeout, request.priority, request.chunk_size) == (.5, 9, 2, 1)


def test_preview_and_metrics(store):
    worker = register(store)
    job = submit(store, [1, 2, 3])
    for result in ([], [], list(range(20))):
        complete(store, worker, store.claim(worker), result)
    assert store.preview(job) == {'items': list(range(10)), 'total_items': 20}
    metrics = store.metrics()
    assert 'distributedexec_attempts_total{outcome="succeeded"} 3' in metrics
    for line in metrics.splitlines():
        assert line.startswith('# ') or re.fullmatch(r'[a-z_]+(\{[a-z]+="[a-z_]+"\})? [-0-9.e]+', line), line


def version_one_workspace(path):
    """Rows exactly as version 1.2.0 wrote them."""
    db = sqlite3.connect(path / 'coordinator.sqlite')
    for statement in statements((assets() / 'migrations/001_initial.sql').read_text(encoding='utf-8')):
        db.execute(statement)
    def payload(data):
        return encode({'code': 'def task(data): return data', 'dataset': data, 'function_name': 'task', 'chunk_size': 1,
            'priority': 0, 'cpu': 1.0, 'memory_mb': 256, 'timeout': 120})
    for ident, status, results in (('done', 'succeeded', ['[10]', '[20]']), ('open', 'queued', ['[10]', None])):
        db.execute("INSERT INTO jobs VALUES (?,NULL,?,1,?,0,?,?,?,?,NULL,NULL,0)", (ident, status, 2 if status == 'succeeded' else None,
            payload([1, 2]), digest(payload([1, 2])), digest('def task(data): return data'), digest('[1,2]')))
        for index, result in enumerate(results):
            db.execute('INSERT INTO chunks VALUES (?,?,?,?,?,?,NULL,?,0,?)', (f'{ident}-{index}', ident, index, f'[{index + 1}]',
                digest(f'[{index + 1}]'), 'succeeded' if result else 'queued', int(bool(result)), result))
    db.execute("INSERT INTO events(job_id,created,kind,message) VALUES ('done',1,'submitted','hello')")
    db.commit()
    db.close()


def test_version_one_workspace_is_upgraded_with_a_backup(tmp_path):
    version_one_workspace(tmp_path)
    for _ in range(2):  # opening it again changes nothing
        upgraded = Store(tmp_path)
        assert upgraded.result('done') == [10, 20]
        assert upgraded.request('open')[1].dataset == [1, 2]
        assert upgraded.job('open')['completed_chunks'] == 1
        upgraded.engine.dispose()
    upgraded = Store(tmp_path)
    try:
        worker = register(upgraded)
        task = upgraded.claim(worker)
        assert task['data'] == [2]
        complete(upgraded, worker, task, [20])
        assert upgraded.result('open') == [10, 20]
    finally:
        upgraded.engine.dispose()
    backup = sqlite3.connect(tmp_path / 'coordinator.v1-backup.sqlite')
    assert backup.execute('SELECT MAX(version) FROM schema_version').fetchone() == (1,)
    assert json.loads(backup.execute("SELECT payload FROM jobs WHERE id='done'").fetchone()[0])['dataset'] == [1, 2]
    backup.close()


def test_newer_workspace_is_refused(store):
    with store.tx() as conn:
        conn.exec_driver_sql('INSERT INTO schema_version VALUES (99)')
    with pytest.raises(RuntimeError, match='Unsupported'):
        Store(store.workspace)


def test_result_after_the_lease_ended_is_refused_even_before_cleanup_runs(store):
    worker = register(store)
    submit(store, [1])
    task = store.claim(worker)
    store.time[0] += LEASE_SECONDS + 1
    with pytest.raises(Conflict):
        complete(store, worker, task)
