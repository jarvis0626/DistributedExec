"""A whole cluster on one computer: real host process, real worker agents, real HTTP, breakable network.

The only stand-in is ProcessExecutor, which runs a chunk in a plain Python process instead of a
container. It has NO isolation and exists only here, so these tests also run where Docker cannot.
Run as a script, this file is one worker agent.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import requests
from distributedexec import agent as agent_module
from distributedexec.agent import Agent, write_json

FLAGS = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
CHILD = '''
import json, sys, time, traceback
request = json.loads(sys.stdin.buffer.read())
started = time.monotonic()
try:
    scope = {}
    exec(compile(request['code'], 'task.py', 'exec'), scope)
    response = {'status': 'succeeded', 'result': scope[request['function_name']](request['data'])}
except BaseException:
    response = {'status': 'script_error', 'error': traceback.format_exc()}
response['run_seconds'] = time.monotonic() - started
open(sys.argv[1], 'w').write(json.dumps(response))
'''


class ProcessExecutor:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def reconcile(self): pass
    def sweep(self): pass

    def execute(self, task, stop, log, persist):
        started, output = time.monotonic(), self.root / (task['attempt_id'] + '.out')
        child = subprocess.Popen([sys.executable, '-I', '-c', CHILD, str(output)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=FLAGS)
        def pump():
            for line in child.stdout:
                log('stdout', line.decode('utf-8', 'replace'))
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        child.stdin.write(json.dumps(task).encode())
        child.stdin.close()
        response = None
        while child.poll() is None:
            if stop.is_set() or time.monotonic() - started > task['timeout']:
                child.kill()
                response = {'status': 'interrupted' if stop.is_set() else 'timeout', 'error': 'stopped'}
            time.sleep(.005)
        reader.join(timeout=2)
        response = response or json.loads(output.read_text())
        output.unlink(missing_ok=True)
        persist(response | {'runtime_id': 'process', 'exit_code': child.returncode, 'duration': time.monotonic() - started})


class Link:
    """A TCP relay between one worker and the host that can be slowed down or cut."""
    def __init__(self, port):
        self.target, self.cut, self.delay, self.pairs = port, False, 0, []
        self.server = socket.create_server(('127.0.0.1', 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                near, _ = self.server.accept()
            except OSError:
                return
            try:
                if self.cut:
                    raise OSError
                far = socket.create_connection(('127.0.0.1', self.target), timeout=5)
                far.settimeout(None)
            except OSError:
                near.close()
                continue
            self.pairs.append((near, far))
            for a, b in ((near, far), (far, near)):
                threading.Thread(target=self.relay, args=(a, b), daemon=True).start()

    def relay(self, source, target):
        try:
            while data := source.recv(65536):
                time.sleep(self.delay)
                target.sendall(data)
        except OSError:
            pass
        for item in (source, target):
            try:
                item.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            item.close()

    def set_cut(self, cut):
        self.cut = cut
        if cut:
            for pair in self.pairs:
                for item in pair:
                    try:
                        item.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            self.pairs.clear()


class Cluster:
    def __init__(self, directory):
        self.directory, self.token = Path(directory), 'test-' + uuid.uuid4().hex
        self.headers = {'Authorization': 'Bearer ' + self.token}
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.port = probe.getsockname()[1]
        self.url = f'http://127.0.0.1:{self.port}'
        self.processes, self.links = {}, {}
        self.start_host()

    def start_host(self):
        code = ("import sys, uvicorn; from distributedexec.api import create_app; "
                "uvicorn.run(create_app(sys.argv[1], sys.argv[2]), host='127.0.0.1', port=int(sys.argv[3]), log_level='warning', timeout_keep_alive=30)")
        self.processes['host'] = subprocess.Popen([sys.executable, '-c', code, str(self.directory / 'workspace'), self.token, str(self.port)], cwd=ROOT, creationflags=FLAGS)
        self.until(self.healthy, 20)

    def healthy(self):
        try:
            return requests.get(self.url + '/health', timeout=1).ok
        except requests.RequestException:
            return False

    def add_worker(self, name, concurrency=1, wait=True):
        directory = self.directory / name
        profile = directory / 'profile.json'
        if not profile.exists():
            code = self.post('/api/desktop/pairing')['code']
            pair = self.post('/api/pair', {'code': code, 'name': name, 'cpu': concurrency, 'memory_mb': 256 * concurrency, 'concurrency': concurrency})
            self.links[name] = Link(self.port)
            directory.mkdir()
            write_json(profile, {'host': f'http://127.0.0.1:{self.links[name].port}', 'worker_id': pair['worker_id'], 'credential': pair['credential'],
                'credential_ref': '', 'endpoint': '', 'service_dir': str(directory), 'concurrency': concurrency})
        self.processes[name] = subprocess.Popen([sys.executable, __file__, str(profile)], cwd=ROOT, creationflags=FLAGS)
        if wait:
            self.until(lambda: any(w['name'] == name and w['runtime_id'] and w['mode'] == 'accepting' and w['heartbeat_age'] < 3 for w in self.get('/api/status')['workers']), 20)

    def kill(self, name):
        self.processes[name].kill()
        self.processes[name].wait(timeout=5)

    def get(self, route):
        response = requests.get(self.url + route, headers=self.headers, timeout=10)
        response.raise_for_status()
        return response.json()

    def post(self, route, value=None):
        response = requests.post(self.url + route, json=value, headers=self.headers, timeout=20)
        response.raise_for_status()
        return response.json()

    def submit(self, code, data, **settings):
        return self.post('/api/run', {'code': code, 'dataset': data, **settings})['job_id']

    def until(self, check, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(.02)
        raise AssertionError('Timed out waiting for the cluster')

    def finish(self, job, timeout=40):
        return self.until(lambda: (d := self.get('/api/jobs/' + job))['status'] not in ('queued', 'running') and d, timeout)

    def close(self):
        for process in self.processes.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        for link in self.links.values():
            link.server.close()


def worker_main(profile):
    config = json.loads(Path(profile).read_text(encoding='utf-8'))
    agent_module.load = lambda _: config['credential']
    worker = Agent(config, executor=ProcessExecutor(Path(config['service_dir']) / 'work'))
    worker.prepare = lambda: setattr(worker, 'runtime_id', 'process')
    worker.run()


if __name__ == '__main__':
    worker_main(sys.argv[1])
