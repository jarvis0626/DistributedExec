import threading
import uuid
import pytest
from distributedexec.runtime import DockerExecutor, selected_endpoint, check_runtime, client_for
from distributedexec.store import digest, encode

pytestmark = pytest.mark.docker


@pytest.fixture
def executor(tmp_path):
    endpoint = selected_endpoint()[1]
    if check_runtime(endpoint)['state'] != 'ready':
        pytest.skip('Prepare a local Linux Docker runtime before integration tests')
    worker = str(uuid.uuid4())
    value = DockerExecutor(endpoint, worker, tmp_path / 'attempts')
    yield value
    value.reconcile()


def task(code, data=None, **settings):
    data = [1, 2] if data is None else data
    return {'attempt_id': str(uuid.uuid4()), 'code': code, 'data': data, 'function_name': 'task',
        'cpu': 1, 'memory_mb': 128, 'timeout': 20, 'workspace_id': 'test',
        'code_hash': digest(code), 'input_hash': digest(encode(data)), **settings}


def test_success_logs_and_cleanup(executor):
    logs, persisted = [], []
    result = executor.execute(task('def task(data):\n    import sys\n    print("hello")\n    print("error stream", file=sys.stderr)\n    return [x * 2 for x in data]'),
        threading.Event(), lambda stream, line: logs.append((stream, line)), persist=persisted.append)
    assert result['status'] == 'succeeded', result
    assert result['result'] == [2, 4]
    assert any(name == 'stdout' and 'hello' in text for name, text in logs)
    assert any(name == 'stderr' and 'error stream' in text for name, text in logs)
    assert persisted == [result]
    executor.close()  # the container is kept for the job's next chunk until then
    assert list(executor.root.iterdir()) == []


@pytest.mark.parametrize('code,status', [
    ('def task(data):\n    raise RuntimeError("intentional")', 'script_error'),
    ('def task(data):\n    return {"wrong": True}', 'invalid_result'),
    ('def task(data):\n    return [float("nan")]', 'invalid_result'),
    ('def task(data):\n    import time\n    time.sleep(60)\n    return data', 'timeout'),
    ('def task(data):\n    x = [bytearray(16 * 1024 * 1024) for _ in range(64)]\n    return data', 'oom'),
])
def test_failures(executor, code, status):
    response = executor.execute(task(code, timeout=2 if status == 'timeout' else 20, memory_mb=64 if status == 'oom' else 128), threading.Event())
    assert response['status'] == status, response
    assert response['exit_code'] is not None
    assert list(executor.root.iterdir()) == []


def test_cancellation_and_hardening(executor):
    stop = threading.Event()
    result = []
    job = task('def task(data):\n    import time\n    time.sleep(60)\n    return data')
    thread = threading.Thread(target=lambda: result.append(executor.execute(job, stop)))
    thread.start()
    client = client_for(executor.endpoint)
    try:
        import time
        containers = []
        for _ in range(60):
            containers = client.containers.list(filters={'label': f'org.distributedexec.attempt={job["attempt_id"]}'})
            if containers:
                break
            time.sleep(0.1)
        assert containers
        host = containers[0].attrs['HostConfig']
        assert host['ReadonlyRootfs']
        assert host['NetworkMode'] == 'none'
        assert host['Memory'] == host['MemorySwap'] == 128 * 1048576
        assert host['PidsLimit'] == 64
        assert host['CapDrop'] == ['ALL']
        assert containers[0].attrs['Config']['User'] == '65532:65532'
        stop.set()
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert result[0]['status'] == 'interrupted'
        assert not client.containers.list(all=True, filters={'label': f'org.distributedexec.attempt={job["attempt_id"]}'})
    finally:
        stop.set()
        thread.join(timeout=20)
        client.close()


def test_end_to_end_sqlite_container_order(executor, tmp_path):
    from distributedexec.store import Store
    from distributedexec.models import RunRequest, PairRequest, Heartbeat, Completion
    database = Store(tmp_path / 'workspace')
    try:
        pairing = database.rotate_pairing()
        worker = database.pair(PairRequest(code=pairing['code'], name='integration', cpu=2, concurrency=2), 'local')['credential']
        database.heartbeat(worker, Heartbeat(runtime_id=check_runtime(executor.endpoint)['image_id']))
        job = database.submit(RunRequest(code='def task(data): return [x * 3 for x in data]', dataset=[1, 2, 3, 4], chunk_size=2))
        tasks = [database.claim(worker), database.claim(worker)]
        for chunk in reversed(tasks):
            response = executor.execute(chunk, threading.Event())
            assert response['status'] == 'succeeded', response
            database.complete(worker, chunk['attempt_id'], chunk['attempt_token'], Completion.model_validate(response))
        assert database.result(job) == [3, 6, 9, 12]
    finally:
        database.engine.dispose()


def test_reconcile_leaves_unrelated_containers(executor):
    from distributedexec.runtime import approved_image
    client = client_for(executor.endpoint)
    unrelated = owned = None
    try:
        image = approved_image(client, executor.endpoint)
        unrelated = client.containers.create(image, labels={'org.distributedexec.test': 'unrelated'})
        owned = client.containers.create(image, labels={'org.distributedexec.app': 'DistributedExec', 'org.distributedexec.worker': executor.worker_id})
        executor.reconcile()
        client.containers.get(unrelated.id)
        import docker
        with pytest.raises(docker.errors.NotFound):
            client.containers.get(owned.id)
    finally:
        if unrelated: unrelated.remove(force=True)
        client.close()


def test_hash_mismatch_rejects_and_cleans(executor):
    job = task('def task(data): return data')
    job['code_hash'] = 'altered'
    with pytest.raises(RuntimeError, match='hash mismatch'):
        executor.execute(job, threading.Event())
    assert list(executor.root.iterdir()) == []


def same_job(code, *datasets, **settings):
    return [task(code, data, job_id='job-1', **settings) for data in datasets]


def test_container_is_reused_within_a_job_and_never_across_jobs(executor):
    first, second = same_job('def task(data): return data', [1], [2])
    other = task('def task(data): return data', [3], job_id='job-2')
    results = [executor.execute(value, threading.Event()) for value in (first, second, other)]
    assert [r['status'] for r in results] == ['succeeded'] * 3, results
    assert [r['result'] for r in results] == [[1], [2], [3]]
    assert [r['warm'] for r in results] == [False, True, False]
    assert results[1]['duration'] < results[0]['duration']
    print(f"\nTIMING first chunk {results[0]['duration']:.3f}s, reused container {results[1]['duration']:.3f}s")


def test_chunks_sharing_a_container_cannot_see_each_other(executor):
    code = """
import os, subprocess, sys
seen = []
def task(data):
    seen.append(data[0])
    outputs = sorted(os.listdir('/output'))
    files = os.listdir('/tmp')
    processes = [p for p in os.listdir('/proc') if p.isdigit()]
    open('/tmp/left-behind', 'w').write('secret')
    open('/output/left-behind', 'w').write('secret')
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], start_new_session=True)
    return [seen, files, len(processes), outputs]
"""
    results = [executor.execute(value, threading.Event()) for value in same_job(code, [1], [2], [3])]
    assert [r['warm'] for r in results] == [False, True, True], results
    for index, value in enumerate(results, 1):
        assert value['result'][0] == [index]
        assert value['result'][1] == []
        assert value['result'][2] == results[0]['result'][2]
        assert 'left-behind' not in value['result'][3]


def test_process_that_exits_early_is_a_script_error(executor):
    result = executor.execute(task('def task(data):\n    import os\n    os._exit(7)'), threading.Event())
    assert result['status'] == 'script_error' and result['exit_code'] == 7, result


def test_huge_output_is_capped_without_blocking_the_function(executor):
    logs = []
    result = executor.execute(task('def task(data):\n    for _ in range(200000): print("x" * 99)\n    return data'),
        threading.Event(), lambda stream, text: logs.append(text))
    assert result['status'] == 'succeeded', result
    assert sum(map(len, logs)) == 256 * 1024


def test_unresponsive_reused_container_is_replaced(executor):
    first, second = same_job('def task(data): return data', [1], [2])
    executor.execute(first, threading.Event())
    executor.idle[0].container.pause()
    result = executor.execute(second, threading.Event())
    assert result['status'] == 'succeeded' and result['result'] == [2] and not result['warm'], result


def test_forged_result_file_is_not_trusted(executor):
    code = """def task(data):
    import os
    open(next('/output/' + n[:-8] + '.tmp' for n in os.listdir('/output') if n.endswith('.started')), 'w').write('{"status": "infrastructure"}')
    os._exit(0)"""
    result = executor.execute(task(code), threading.Event())
    assert result['status'] == 'invalid_result', result


def test_standard_library_module_annotations(executor):
    code = 'from __future__ import annotations\nfrom dataclasses import dataclass, asdict\n@dataclass\nclass Row:\n    value: int\ndef task(data):\n    return [asdict(Row(x)) for x in data]'
    result = executor.execute(task(code), threading.Event())
    assert result['status'] == 'succeeded', result
    assert result['result'] == [{'value': 1}, {'value': 2}]
