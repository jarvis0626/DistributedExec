"""This file runs ONLY in a resource-limited job container.

It serves chunks of ONE job, one at a time, for as long as the worker keeps the container. Starting a
container costs far more than running a small chunk, so that cost is paid once per job instead of once
per chunk. Isolation between chunks is kept by forking: every chunk gets a new process that loads the
submitted module from scratch and dies afterwards, so no global, seed, thread or file carries over.

    /input/task.py            the submitted module, read-only
    /input/<id>.json          one request, placed there atomically by the worker
    /output/<id>.started      the request was seen
    /output/<id>.stdout .stderr   live output, capped
    /output/<id>.result.json  the outcome, renamed into place when complete
"""
import importlib.util
import json
import os
import resource
import selectors
import shutil
import signal
import sys
import time
import traceback

INPUT, OUTPUT = '/input', '/output'
MAX_RESULT = 4 * 1024 * 1024
MAX_LOG = 256 * 1024
IDLE_EXIT_SECONDS = 60


def run_child(name, request):
    """In the forked process: load the module, call the function, write the outcome."""
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_RESULT, MAX_RESULT))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    try:
        # If memory runs out, the kernel should end this process and leave the server able to report it.
        with open('/proc/self/oom_score_adj', 'w') as f:
            f.write('1000')
    except OSError:
        pass
    started = time.monotonic()
    try:
        spec = importlib.util.spec_from_file_location('submitted_task', INPUT + '/task.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        function = getattr(module, request['function_name'])
        if not callable(function):
            raise TypeError('Requested name must be callable')
        result = function(request['data'])
        if not isinstance(result, list):
            response = {'status': 'invalid_result', 'error': 'Function must return a JSON-serializable list'}
        else:
            try:
                serialized = json.dumps(result, allow_nan=False, ensure_ascii=True, separators=(',', ':'))
                if len(serialized) > MAX_RESULT - 1024:
                    raise ValueError('Output exceeds 4 MiB')
                response = {'status': 'succeeded', 'result': result}
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                response = {'status': 'invalid_result', 'error': str(exc)}
    except BaseException:
        response = {'status': 'script_error', 'error': traceback.format_exc()[-32768:]}
    response['run_seconds'] = time.monotonic() - started
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    # Structured result has its own file; stdout/stderr are never interpreted as JSON results.
    with open(f'{OUTPUT}/{name}.tmp', 'w', encoding='utf-8') as f:
        json.dump(response, f, allow_nan=False, ensure_ascii=True, separators=(',', ':'))


def kill_stragglers():
    """End every process the chunk left behind. On Linux, kill(-1) spares the caller and PID 1."""
    if os.path.exists('/.dockerenv') and os.getpid() != 1:
        try:
            os.kill(-1, signal.SIGKILL)
        except ProcessLookupError:
            pass


def oom_kills():
    try:
        with open('/sys/fs/cgroup/memory.events') as f:
            return dict(line.split() for line in f)['oom_kill']
    except (OSError, KeyError, ValueError):
        return None


def clean(name):
    """Remove everything a chunk wrote apart from its own outcome and logs."""
    for root in ('/tmp', '/dev/shm', OUTPUT):
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if root == OUTPUT and entry.name.startswith(name + '.'):
                continue
            try:
                shutil.rmtree(entry.path) if entry.is_dir(follow_symlinks=False) else os.unlink(entry.path)
            except OSError:
                pass


def serve(name):
    with open(f'{OUTPUT}/{name}.started', 'w'):
        pass
    with open(f'{INPUT}/{name}.json', encoding='utf-8') as f:
        request = json.load(f)
    kills = oom_kills()
    pipes = {stream: os.pipe() for stream in ('stdout', 'stderr')}
    child = os.fork()
    if child == 0:
        code = 1
        try:
            os.setsid()
            for fd, stream in ((1, 'stdout'), (2, 'stderr')):
                os.dup2(pipes[stream][1], fd)
            for ends in pipes.values():
                os.close(ends[0])
                os.close(ends[1])
            run_child(name, request)
            code = 0
        finally:
            os._exit(code)
    del request
    selector = selectors.DefaultSelector()
    files, budget = {}, MAX_LOG
    for stream, (reader, writer) in pipes.items():
        os.close(writer)
        os.set_blocking(reader, False)
        files[reader] = open(f'{OUTPUT}/{name}.{stream}', 'wb', buffering=0)
        selector.register(reader, selectors.EVENT_READ)

    def pump(timeout):
        nonlocal budget
        moved = False
        for key, _ in selector.select(timeout) if selector.get_map() else ():
            content = os.read(key.fd, 65536)
            if not content:
                selector.unregister(key.fd)
                continue
            moved = True
            # Past the cap output is read and dropped, so a chatty script is never blocked on a full pipe.
            if budget > 0:
                files[key.fd].write(content[:budget])
                budget -= len(content)
        return moved

    while True:
        pump(0.02)
        if not selector.get_map():
            time.sleep(0.002)  # the function closed its own output; do not spin
        pid, status = os.waitpid(child, os.WNOHANG)
        if pid:
            break
    kill_stragglers()
    while pump(0):
        pass
    selector.close()
    for reader, file in files.items():
        os.close(reader)
        file.close()
    outcome = f'{OUTPUT}/{name}.tmp'
    if status or not os.path.isfile(outcome) or os.path.islink(outcome):
        killed = os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
        if killed and (kills is None or oom_kills() != kills):
            response = {'status': 'oom', 'error': 'Function exceeded its memory budget'}
        else:
            response = {'status': 'script_error',
                'error': f'The process ended before returning a result (exit status {os.waitstatus_to_exitcode(status)})'}
        if os.path.lexists(outcome):
            os.unlink(outcome)
        with open(outcome, 'x', encoding='utf-8') as f:
            json.dump(response, f)
    clean(name)
    with open(f'{OUTPUT}/{name}.exit', 'w') as f:
        f.write(str(os.waitstatus_to_exitcode(status)))
    os.replace(outcome, f'{OUTPUT}/{name}.result.json')


def main():
    served, idle_since = set(), time.monotonic()
    # Exiting when idle means a crashed worker cannot leave containers running forever.
    while time.monotonic() - idle_since < IDLE_EXIT_SECONDS:
        # Listing the directory, not testing one path, avoids cached "not found" answers on shared mounts.
        names = [entry[:-5] for entry in os.listdir(INPUT) if entry.endswith('.json') and entry[:-5] not in served]
        for name in names:
            served.add(name)
            serve(name)
            idle_since = time.monotonic()
        if not names:
            time.sleep(0.01)


if __name__ == '__main__':
    main()
