"""Whole-system failure tests with real processes, real HTTP and a network that can be cut."""
import time
import pytest
import requests
from support import Cluster

DOUBLE = 'def task(data): return [x * 2 for x in data]'
SLOW = 'def task(data):\n    import time\n    print("started", data, flush=True)\n    time.sleep({seconds})\n    return [x * 2 for x in data]'


@pytest.fixture
def cluster(tmp_path):
    value = Cluster(tmp_path)
    yield value
    value.close()


def running(cluster, job, count=1):
    return cluster.until(lambda: cluster.get('/api/jobs/' + job)['running_chunks'] >= count)


def test_two_workers_share_a_job_and_keep_order(cluster):
    cluster.add_worker('one', 2); cluster.add_worker('two', 2)
    job = cluster.submit(DOUBLE, list(range(200)), chunk_size=5)
    detail = cluster.finish(job)
    assert detail['status'] == 'succeeded', detail['error']
    assert cluster.get(f'/api/jobs/{job}/result') == [x * 2 for x in range(200)]
    assert {w['name'] for w in detail['stats']['workers']} == {'one', 'two'}


def test_idle_worker_starts_new_work_immediately(cluster):
    cluster.add_worker('one')
    time.sleep(1.5)  # it is now waiting inside a held request
    detail = cluster.finish(cluster.submit(DOUBLE, [1]))
    assert detail['stats']['wait_seconds'] < .25


def test_killed_worker_is_covered_by_the_other(cluster):
    cluster.add_worker('victim')
    job = cluster.submit(SLOW.format(seconds=3), [1, 2], chunk_size=1)
    running(cluster, job)
    cluster.kill('victim')
    killed = time.monotonic()
    cluster.add_worker('rescuer')
    detail = cluster.finish(job)
    assert detail['status'] == 'succeeded'
    assert cluster.get(f'/api/jobs/{job}/result') == [2, 4]
    assert detail['stats']['backup_wins'] == 1
    assert time.monotonic() - killed < 25  # version 1 had to wait out the full 30-second lease first


def test_restarted_worker_gives_its_chunk_back_at_once(cluster):
    cluster.add_worker('one')
    job = cluster.submit(SLOW.format(seconds=2), [1])
    running(cluster, job)
    time.sleep(.5)
    cluster.kill('one')
    restarted = time.monotonic()
    cluster.add_worker('one', wait=False)
    detail = cluster.finish(job)
    assert [a['state'] for a in detail['attempts']] == ['interrupted', 'succeeded']
    assert time.monotonic() - restarted < 12


def test_short_network_cut_loses_nothing(cluster):
    cluster.add_worker('one')
    job = cluster.submit(SLOW.format(seconds=4), [1, 2], chunk_size=2)
    running(cluster, job)
    cluster.links['one'].set_cut(True)
    time.sleep(6)  # the chunk finishes while the host is unreachable
    cluster.links['one'].set_cut(False)
    detail = cluster.finish(job)
    assert [a['state'] for a in detail['attempts']] == ['succeeded']
    assert cluster.get(f'/api/jobs/{job}/result') == [2, 4]
    assert any('started' in log['text'] for log in cluster.get(f'/api/jobs/{job}/logs'))


def test_host_crash_and_restart_mid_job(cluster):
    cluster.add_worker('one', 2)
    job = cluster.submit(SLOW.format(seconds=1), list(range(8)), chunk_size=1)
    running(cluster, job, 2)
    cluster.kill('host')
    time.sleep(2)
    cluster.start_host()
    detail = cluster.finish(job)
    assert detail['status'] == 'succeeded'
    assert cluster.get(f'/api/jobs/{job}/result') == [x * 2 for x in range(8)]
    assert detail['stats']['lost_attempts'] == 0


def test_large_payloads_survive_a_slow_link(cluster):
    cluster.add_worker('one', 2)
    cluster.links['one'].delay = .01
    data = [{'id': i, 'text': 'distributed ' * 40} for i in range(4000)]
    job = cluster.submit('def task(data): return data', data)
    assert cluster.finish(job)['status'] == 'succeeded'
    assert cluster.get(f'/api/jobs/{job}/result') == data


def test_cancel_stops_running_work_and_frees_the_worker(cluster):
    cluster.add_worker('one')
    job = cluster.submit(SLOW.format(seconds=60), [1])
    running(cluster, job)
    cluster.post(f'/api/jobs/{job}/cancel')
    detail = cluster.finish(cluster.submit(DOUBLE, [4]), 15)
    assert detail['status'] == 'succeeded'


def test_script_error_fails_once_with_its_traceback(cluster):
    cluster.add_worker('one')
    detail = cluster.finish(cluster.submit('def task(data): return 1 / 0', [1]))
    assert detail['status'] == 'failed' and 'ZeroDivisionError' in detail['error']
    assert len(detail['attempts']) == 1


def test_metrics_need_authentication(cluster):
    assert requests.get(cluster.url + '/metrics', timeout=5).status_code == 401
    response = requests.get(cluster.url + '/metrics', headers=cluster.headers, timeout=5)
    assert 'distributedexec_workers_online 0' in response.text


def test_compression_bomb_is_refused(cluster):
    import gzip
    body = gzip.compress(b'[' + b'0' * (64 * 1024 * 1024) + b']')
    response = requests.post(cluster.url + '/api/run', data=body, timeout=20,
        headers=cluster.headers | {'Content-Encoding': 'gzip', 'Content-Type': 'application/json'})
    assert response.status_code == 413
