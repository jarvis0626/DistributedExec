"""Time the same jobs on two source trees, with real host and worker processes on this computer.

    python tools/compare_versions.py <tree> <scenario>

Chunks run in plain processes (tests/support.py), so this measures scheduling and transfer only.
Container startup, which version 2 also saves, is measured by tests/test_docker.py.
"""
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(sys.argv[1]).resolve() / 'tests'))
from support import Cluster

DOUBLE = 'def task(data): return [x * 2 for x in data]'


def timed(cluster, code, data, timeout=90, **settings):
    started = time.monotonic()
    job = cluster.submit(code, data, **settings)
    detail = cluster.finish(job, timeout)
    assert detail['status'] == 'succeeded', detail['error']
    cluster.get(f'/api/jobs/{job}/result')
    return time.monotonic() - started


def tiny(cluster):
    """40 one-item chunks on two workers with two slots each."""
    cluster.add_worker('one', 2); cluster.add_worker('two', 2)
    return min(timed(cluster, DOUBLE, list(range(40)), chunk_size=1) for _ in range(3))


def large(cluster):
    """A 5 MB dataset in 100 chunks on the same two workers."""
    cluster.add_worker('one', 2); cluster.add_worker('two', 2)
    return timed(cluster, 'def task(data): return [len(x) for x in data]', ['x' * 10000] * 500, chunk_size=5)


def killed(cluster):
    """Kill the only busy worker one second into a three-second chunk while another sits idle."""
    cluster.add_worker('victim')
    job = cluster.submit('def task(data):\n    import time\n    time.sleep(3)\n    return data', [1], chunk_size=1)
    cluster.until(lambda: cluster.get('/api/jobs/' + job)['attempts'])
    cluster.add_worker('other')
    cluster.kill('victim')
    started = time.monotonic()
    cluster.finish(job, 60)
    return time.monotonic() - started


if __name__ == '__main__':
    cluster = Cluster(tempfile.mkdtemp())
    try:
        print(json.dumps({'scenario': sys.argv[2], 'tree': Path(sys.argv[1]).name, 'seconds': round(globals()[sys.argv[2]](cluster), 2)}))
    except Exception as exc:
        print(json.dumps({'scenario': sys.argv[2], 'tree': Path(sys.argv[1]).name, 'error': f'{type(exc).__name__}: {exc}'[:200]}))
    finally:
        cluster.close()
