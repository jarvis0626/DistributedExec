import codecs
import json
import logging
import os
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
import docker
import requests
from docker.types import LogConfig
from pydantic import ValidationError
from .models import Completion
from .paths import assets, data_dir, private_file
from .store import encode, digest, MAX_OUTPUT, MAX_LOG

LOG = logging.getLogger(__name__)
IMAGE = 'distributedexec-runtime:stdlib-v2'


def remove_attempt(path, root):
    if path.is_symlink() or path.resolve().parent != root.resolve():
        raise RuntimeError('Refusing cleanup outside the owned attempt directory')
    def writable(function, filename, error):
        file = Path(filename)
        if file.is_symlink():
            file.unlink()
            return
        os.chmod(file, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        function(filename)
    shutil.rmtree(path, onexc=writable)


def selected_endpoint():
    """Read the selected Docker CLI context without executing its CLI or silently switching."""
    root = Path(os.environ.get('DOCKER_CONFIG', Path.home() / '.docker'))
    config = json.loads((root / 'config.json').read_text(encoding='utf-8')) if (root / 'config.json').exists() else {}
    context = os.environ.get('DOCKER_CONTEXT') or config.get('currentContext', 'default')
    if context == 'default':
        endpoint = os.environ.get('DOCKER_HOST') or ('npipe:////./pipe/docker_engine' if os.name == 'nt' else 'unix:///var/run/docker.sock')
    else:
        endpoint = None
        for path in (root / 'contexts' / 'meta').glob('*/meta.json'):
            info = json.loads(path.read_text(encoding='utf-8'))
            if info.get('Name') == context:
                endpoint = info['Endpoints']['docker']['Host']
                break
        if endpoint is None:
            raise RuntimeError(f'Docker context {context} has no readable endpoint')
    if not endpoint.startswith(('npipe://', 'unix://')):
        raise RuntimeError(f'Context {context} uses a remote daemon. V1 requires a local named pipe or Unix socket.')
    return context, endpoint


def client_for(endpoint=None):
    selected = endpoint or selected_endpoint()[1]
    if not selected.startswith(('npipe://', 'unix://')):
        raise RuntimeError('Only local Docker endpoints are supported')
    if os.name == 'nt':
        for directory in [Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs/DockerDesktop/resources/bin',
                          Path('C:/Program Files/Docker/Docker/resources/bin')]:
            if (directory / 'docker-credential-desktop.exe').is_file() and str(directory) not in os.environ.get('PATH', '').split(os.pathsep):
                os.environ['PATH'] = str(directory) + os.pathsep + os.environ.get('PATH', '')
    return docker.DockerClient(base_url=selected, timeout=8)


def runtime_hash():
    return digest((assets() / 'runtime' / 'Dockerfile').read_text(encoding='utf-8') +
                  (assets() / 'runtime' / 'runner.py').read_text(encoding='utf-8'))


def approval_path(endpoint):
    return data_dir() / 'runtime' / (digest(endpoint) + '.json')


def approved_image(client, endpoint):
    path = approval_path(endpoint)
    if not path.exists():
        raise RuntimeError('Prepare the approved runtime first')
    approval = json.loads(path.read_text(encoding='utf-8'))
    if approval['context_hash'] != runtime_hash():
        raise RuntimeError('Runtime changed; prepare it again')
    image = client.images.get(approval['image_id'])
    return image.id


def check_runtime(endpoint=None):
    client = None
    try:
        context, selected = selected_endpoint()
        endpoint = endpoint or selected
        client = client_for(endpoint)
        info = client.info()
        if info['OSType'] != 'linux':
            return {'state': 'wrong mode', 'message': 'Switch Docker Desktop to Linux containers', 'endpoint': endpoint}
        try:
            image = approved_image(client, endpoint)
            return {'state': 'ready', 'message': 'Approved runtime ready', 'image_id': image, 'endpoint': endpoint, 'context': context,
                    'daemon_cpu': info['NCPU'], 'daemon_memory_mb': info['MemTotal'] // 1048576}
        except (RuntimeError, docker.errors.ImageNotFound):
            return {'state': 'preparing runtime', 'message': 'Docker is ready. Select Prepare runtime.', 'endpoint': endpoint, 'context': context}
    except Exception as exc:
        installed = (Path.home() / '.docker').exists() or shutil.which('docker') is not None
        state = 'failed' if isinstance(exc, (RuntimeError, ValueError)) else ('installed but stopped' if installed else 'missing')
        return {'state': state, 'message': str(exc)[:1000]}
    finally:
        if client:
            client.close()


def prepare_runtime(endpoint, progress=lambda _: None, cancel=None):
    client = client_for(endpoint)
    try:
        if client.info()['OSType'] != 'linux':
            raise RuntimeError('Linux containers are required')
        stream = client.api.build(path=str(assets() / 'runtime'), tag=IMAGE, decode=True, rm=True)
        try:
            for item in stream:
                if cancel and cancel.is_set():
                    raise RuntimeError('Runtime preparation cancelled; existing approval is unchanged')
                if 'error' in item:
                    raise RuntimeError(item['error'])
                detail = item.get('progressDetail', {})
                progress(item.get('stream') or f"{item.get('id', '')} {item.get('status', 'Preparing runtime')} {detail.get('current', '')}/{detail.get('total', '')}".strip())
        finally:
            stream.close()
        if cancel and cancel.is_set():
            raise RuntimeError('Runtime preparation cancelled')
        image = client.images.get(IMAGE)
        private_file(approval_path(endpoint), encode({'image_id': image.id, 'context_hash': runtime_hash()}))
        return image.id
    finally:
        client.close()


PICKUP_SECONDS = 3   # a reused container that has not seen its next chunk by now is replaced
IDLE_SECONDS = 15    # an unused container is removed after this long


class LogTail:
    """Follows the capped output files and forwards them in batches instead of line by line."""
    def __init__(self, box, name, emit):
        self.sources = {stream: [box.output_dir / f'{name}.{stream}', 0, codecs.getincrementaldecoder('utf-8')('replace')]
                        for stream in ('stdout', 'stderr')}
        self.emit = emit
        self.last = 0

    def poll(self, final=False):
        if not final and time.monotonic() - self.last < .25:
            return
        self.last = time.monotonic()
        for stream, source in self.sources.items():
            path, position, decoder = source
            try:
                if path.is_symlink():
                    continue
                with open(path, 'rb') as f:
                    f.seek(position)
                    content = f.read(MAX_LOG - position)
            except OSError:
                continue
            source[1] += len(content)
            for offset in range(0, len(content), 8000):
                part = decoder.decode(content[offset:offset + 8000])
                if part:
                    self.emit(stream, part)


class JobContainer:
    """One hardened container that runs the chunks of a single job, one after another."""
    def __init__(self, executor, task):
        self.key = executor.key(task)
        self.root = executor.root
        self.path = self.root / str(uuid.uuid4())
        self.input_dir, self.output_dir = self.path / 'input', self.path / 'output'
        self.container = None
        self.used = 0
        self.idle_since = time.monotonic()
        self.client = client_for(executor.endpoint)
        try:
            self.image = approved_image(self.client, executor.endpoint)
            self.input_dir.mkdir(parents=True)
            self.output_dir.mkdir()
            os.chmod(self.output_dir, 0o777)
            os.chmod(self.input_dir, 0o755)
            self.place('task.py', task['code'])
        except Exception:
            self.discard()
            raise

    def place(self, name, content):
        """Appears in the container complete or not at all, whatever the two sides are doing."""
        staging = self.input_dir / (name + '.part')
        staging.write_text(content, encoding='utf-8', newline='')
        os.chmod(staging, 0o444)
        staging.replace(self.input_dir / name)

    def start(self, executor, task):
        self.container = self.client.containers.create(self.image, detach=True, network_mode='none', user='65532:65532',
            read_only=True, cap_drop=['ALL'], security_opt=['no-new-privileges:true'], pids_limit=64,
            nano_cpus=int(task['cpu'] * 1e9), mem_limit=task['memory_mb'] * 1048576,
            memswap_limit=task['memory_mb'] * 1048576, init=True,
            tmpfs={'/tmp': 'rw,noexec,nosuid,size=16777216,mode=1777'}, shm_size=1048576,
            volumes={str(self.input_dir): {'bind': '/input', 'mode': 'ro'}, str(self.output_dir): {'bind': '/output', 'mode': 'rw'}},
            log_config=LogConfig(type='json-file', config={'max-size': '1m', 'max-file': '1'}),
            labels={'org.distributedexec.app': 'DistributedExec', 'org.distributedexec.worker': executor.worker_id,
                    'org.distributedexec.workspace': task['workspace_id'], 'org.distributedexec.job': task.get('job_id', ''),
                    'org.distributedexec.attempt': task['attempt_id']})
        self.container.start()

    def oversized(self):
        size, entries = 0, 0
        for base, directories, files in os.walk(self.output_dir, followlinks=False):
            entries += len(files) + len(directories)
            for filename in files:
                try:
                    size += (Path(base) / filename).lstat().st_size
                except OSError:
                    pass  # removed between listing and measuring
            if size > 8 * 1024 * 1024 or entries > 256:
                return True
        return False

    def clear(self, name):
        request = self.input_dir / (name + '.json')
        os.chmod(request, stat.S_IWRITE | stat.S_IREAD)  # Windows refuses to delete read-only files
        for path in [request, *self.output_dir.glob(name + '.*')]:
            path.unlink(missing_ok=True)

    def discard(self):
        try:
            if self.container:
                self.container.remove(force=True)
        except docker.errors.NotFound:
            pass
        except Exception:
            LOG.exception('Container removal failed; the next reconciliation retries it')
        finally:
            self.client.close()
            if self.path.exists():
                try:
                    remove_attempt(self.path, self.root)
                except OSError:
                    LOG.exception('Attempt directory cleanup failed; the next reconciliation retries it')


class DockerExecutor:
    def __init__(self, endpoint, worker_id, root=None):
        self.endpoint = endpoint
        self.worker_id = worker_id
        self.root = Path(root or data_dir() / 'attempts' / worker_id).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.idle = []
        self.lock = threading.Lock()

    # --- Container reuse ------------------------------------------------------------------------

    @staticmethod
    def key(task):
        """Containers are only ever shared by chunks of the same job, never across jobs."""
        return (task.get('job_id'), task['code_hash'], task['cpu'], task['memory_mb'])

    def take(self, task):
        """A matching idle container, or None. Idle containers of other jobs make room first."""
        with self.lock:
            match = next((box for box in self.idle if task.get('job_id') and box.key == self.key(task)), None)
            others = [box for box in self.idle if box is not match and box.key != self.key(task)]
            self.idle = [box for box in self.idle if box is not match and box not in others]
        for box in others:
            box.discard()
        return match

    def sweep(self, older_than=IDLE_SECONDS):
        with self.lock:
            stale = [box for box in self.idle if time.monotonic() - box.idle_since >= older_than]
            self.idle = [box for box in self.idle if box not in stale]
        for box in stale:
            box.discard()

    def close(self):
        self.sweep(older_than=0)

    # --------------------------------------------------------------------------------------------

    def reconcile(self):
        self.close()
        # Docker Desktop can briefly stall even after its readiness probe. Owned
        # cleanup is idempotent, but must finish before the worker accepts work.
        for attempt in range(3):
            client = None
            try:
                client = client_for(self.endpoint)
                for container in client.containers.list(all=True, filters={'label': ['org.distributedexec.app=DistributedExec', f'org.distributedexec.worker={self.worker_id}']}):
                    container.remove(force=True)
                for path in self.root.iterdir():
                    if path.is_symlink():
                        continue
                    if path.is_dir() and path.resolve().parent == self.root:
                        remove_attempt(path, self.root)
                return
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise
            finally:
                if client is not None:
                    client.close()
            time.sleep(.2 * (attempt + 1))

    def execute(self, task, stop, log=lambda *_: None, persist=lambda _: None):
        started = time.monotonic()
        if digest(task['code']) != task['code_hash'] or digest(encode(task['data'])) != task['input_hash']:
            raise RuntimeError('Input or code hash mismatch')
        name = str(uuid.UUID(task['attempt_id']))
        box = self.take(task)
        warm = box is not None
        response = {}
        reusable = False
        try:
            while True:
                if box is None:
                    box = JobContainer(self, task)
                response = self.run_chunk(box, task, name, stop, log, started, warm)
                if response is not None:
                    break
                # The kept container did not react: use a fresh one, within the same attempt.
                LOG.warning('Reused container did not pick up attempt %s; starting a new one', name)
                box.discard()
                box, warm = None, False
            reusable = response['status'] == 'succeeded' and not stop.is_set()
        except Exception as exc:
            response = {'status': 'infrastructure', 'error': str(exc)[:32768]}
        response.update(runtime_id=box.image if box and hasattr(box, 'image') else 'unavailable',
            duration=time.monotonic() - started, warm=warm)
        try:
            persist(response)
            return response
        finally:
            if box:
                if reusable:
                    try:
                        box.clear(name)
                        box.used += 1
                        box.idle_since = time.monotonic()
                        with self.lock:
                            self.idle.append(box)
                    except OSError:
                        box.discard()
                else:
                    box.discard()

    def run_chunk(self, box, task, name, stop, log, started, warm):
        """Run one chunk in this container. None means a reused container never picked it up."""
        if stop.is_set():
            return {'status': 'interrupted', 'error': 'Stopped before container start'}
        box.place(name + '.json', encode({'function_name': task['function_name'], 'data': task['data']}))
        if not warm:
            box.start(self, task)
        result, seen = box.output_dir / (name + '.result.json'), box.output_dir / (name + '.started')
        placed = checked = time.monotonic()
        tail = LogTail(box, name, log)
        verdict = None
        while not result.exists():
            now = time.monotonic()
            if stop.is_set():
                verdict = {'status': 'interrupted', 'error': 'Interrupted: cancellation, stop or lease safety deadline'}
            elif now - started > task['timeout']:
                verdict = {'status': 'timeout', 'error': f"Wall-clock timeout ({task['timeout']}s)"}
            elif warm and now - placed > PICKUP_SECONDS and not seen.exists():
                return None
            elif now - checked > .5:
                checked = now
                if box.oversized():
                    verdict = {'status': 'invalid_result', 'error': 'Output directory watchdog limit exceeded'}
                else:
                    box.container.reload()
                    if box.container.status in ('exited', 'dead') and not result.exists():
                        if warm and not seen.exists():
                            return None
                        break
            if verdict:
                try:
                    box.container.kill()
                except docker.errors.APIError:
                    pass  # it ended by itself in the meantime
                box.container.wait(timeout=8)
                break
            tail.poll()
            time.sleep(.01)
        tail.poll(final=True)
        if result.exists() and not verdict:
            return self.read_result(result, box.output_dir / (name + '.exit'))
        box.container.reload()
        state = box.container.attrs['State']
        if state.get('OOMKilled') and (not verdict or verdict['status'] not in ('interrupted', 'timeout')):
            verdict = {'status': 'oom', 'error': 'Container exceeded memory budget'}
        verdict = verdict or {'status': 'infrastructure', 'error': f"Container ended unexpectedly (exit code {state['ExitCode']})"}
        return verdict | {'exit_code': state['ExitCode']}

    @staticmethod
    def read_result(path, exit_path):
        """Everything in this file was written by submitted code's process, so nothing in it is trusted."""
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_OUTPUT:
            return {'status': 'invalid_result', 'error': 'Missing, symlinked or oversized structured result', 'exit_code': 0}
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            response = {key: value[key] for key in ('status', 'result', 'error', 'run_seconds') if key in value}
            Completion.model_validate(response | {'runtime_id': 'check'})
            if response['status'] not in ('succeeded', 'script_error', 'invalid_result', 'oom'):
                raise ValueError('Unexpected status')
            if response['status'] == 'succeeded' and not isinstance(response.get('result'), list):
                raise ValueError('Result is not a list')
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError, ValidationError):
            return {'status': 'invalid_result', 'error': 'Malformed structured result', 'exit_code': 0}
        try:
            code = 0 if exit_path.is_symlink() or exit_path.stat().st_size > 16 else int(exit_path.read_text())
        except (OSError, ValueError):
            code = 0
        return response | {'exit_code': code}
