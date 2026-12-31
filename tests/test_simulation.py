"""Deterministic simulation: random failure schedules against the real scheduler and database.

Every seed is one reproducible story in which workers crash, restart, go silent, answer late, lose
replies, send things twice and fail, while the coordinator itself restarts. Whatever happens, a job
that succeeds must hold exactly the right answer, and once the failures stop every job must end.
Run more stories with DISTRIBUTEDEXEC_SEEDS=2000.
"""
import os
import random
import pytest
from sqlalchemy import event
from distributedexec.models import Completion, Heartbeat, PairRequest, RunRequest
from distributedexec.store import Conflict, Store, MAX_ATTEMPTS, one, rows

SEEDS = int(os.environ.get('DISTRIBUTEDEXEC_SEEDS', '60'))
FIRST_SEED = int(os.environ.get('DISTRIBUTEDEXEC_FIRST_SEED', '0'))  # lets several processes share a long run


def answer(data):
    return [{'input': x, 'value': x * 2 + 1} for x in data]


class World:
    def __init__(self, path, seed):
        self.path, self.random, self.now = path, random.Random(seed), 1000.0
        self.open()
        self.workers = []
        for index in range(self.random.randint(2, 5)):
            slots = self.random.randint(1, 3)
            code = self.store.rotate_pairing()['code']
            pair = self.store.pair(PairRequest(code=code, name=f'w{index}', cpu=slots, memory_mb=256 * slots, concurrency=slots), str(index))
            self.workers.append({'key': pair['credential'], 'held': {}, 'speed': self.random.choice([1, 1, 2, 12]), 'silent_until': 0, 'late': []})
        self.jobs = {}

    def open(self):
        self.store = Store(self.path, clock=lambda: self.now)
        @event.listens_for(self.store.engine, 'connect')
        def fast(db, _):
            db.execute('PRAGMA synchronous=OFF')
        self.store.engine.dispose()

    def submit(self):
        data = [self.random.randrange(1000) for _ in range(self.random.randint(0, 12))]
        request = RunRequest(code='x', dataset=data, chunk_size=self.random.choice([None, 1, 2, 5]), priority=self.random.randint(-1, 1),
            speculative=self.random.random() < .8)
        self.jobs[self.store.submit(request)] = data

    def beat(self, worker):
        if worker['silent_until'] > self.now:
            return
        renewed = self.store.heartbeat(worker['key'], Heartbeat(attempts=list(worker['held']), runtime_id='r'))['renewed']
        for ident in [x for x in worker['held'] if x not in renewed]:
            worker['late'].append(worker['held'].pop(ident))  # stopped, yet its result might still turn up

    def claim(self, worker, chaos):
        if worker['silent_until'] > self.now:
            return
        task = self.store.claim(worker['key'])
        if task and not (chaos and self.random.random() < .05):  # otherwise the reply was lost
            worker['held'][task['attempt_id']] = task | {'ready': self.now + self.random.uniform(.5, 3) * worker['speed']}

    def send(self, worker, task, status='succeeded'):
        completion = Completion(status=status, result=answer(task['data']) if status == 'succeeded' else None, runtime_id='r', duration=1)
        return self.store.complete(worker['key'], task['attempt_id'], task['attempt_token'], completion)

    def finish(self, worker, chaos):
        for ident, task in list(worker['held'].items()):
            if task['ready'] > self.now or worker['silent_until'] > self.now:
                continue
            worker['held'].pop(ident)
            roll = self.random.random() if chaos else 1
            try:
                self.send(worker, task, 'infrastructure' if roll < .06 else 'interrupted' if roll < .1 else 'succeeded')
            except Conflict:
                continue
            if .1 <= roll < .3:
                assert self.send(worker, task)['duplicate']  # the acknowledgement was lost, so it is sent again

    def chaos(self):
        worker, roll = self.random.choice(self.workers), self.random.random()
        if roll < .04:
            worker['held'].clear()  # crash and restart: it remembers nothing
        elif roll < .08:
            worker['silent_until'] = self.now + self.random.uniform(1, 60)  # keeps computing, unreachable
        elif roll < .10:
            self.store.engine.dispose()
            self.open()  # coordinator restart
        elif roll < .12 and self.jobs:
            self.store.cancel(self.random.choice(list(self.jobs)))
        elif roll < .3 and worker['late']:
            with pytest.raises(Conflict):
                self.send(worker, worker['late'].pop())

    def check(self):
        with self.store.read() as conn:
            assert not rows(conn, """SELECT c.id FROM chunks c LEFT JOIN attempts a ON a.chunk_id=c.id GROUP BY c.id HAVING
                SUM(a.state='running')>2 OR (c.state='running')!=(COALESCE(SUM(a.state='running'),0)>0)
                OR (c.state='succeeded')!=(COALESCE(SUM(a.state='succeeded'),0)=1) OR COALESCE(SUM(a.state='succeeded'),0)>1""")
            assert not rows(conn, """SELECT j.id FROM jobs j WHERE done_chunks!=(SELECT COUNT(*) FROM chunks c WHERE c.job_id=j.id AND c.state='succeeded')
                OR (j.status='succeeded')!=(j.done_chunks=j.total_chunks)""")
            assert not rows(conn, """SELECT w.id FROM workers w JOIN attempts a ON a.worker_id=w.id AND a.state='running' JOIN chunks c ON c.id=a.chunk_id
                JOIN jobs j ON j.id=c.job_id WHERE a.lease_until>:t GROUP BY w.id HAVING COUNT(*)>w.concurrency OR SUM(j.cpu)>w.cpu+.001""", t=self.now)

    def step(self, chaos):
        self.now += self.random.uniform(.2, 2)
        for worker in self.workers:
            self.beat(worker)
            self.finish(worker, chaos)
            self.claim(worker, chaos)
        self.store.reap()
        if chaos:
            self.chaos()
        self.check()


@pytest.mark.parametrize('seed', range(FIRST_SEED, FIRST_SEED + SEEDS))
def test_any_failure_schedule_ends_with_correct_results(tmp_path, seed):
    world = World(tmp_path, seed)
    try:
        for _ in range(3):
            world.submit()
        for index in range(60):
            if index % 20 == 10:
                world.submit()
            world.step(chaos=True)
        for _ in range(600):
            if not world.store.status()['active_jobs']:
                break
            world.step(chaos=False)
        for job, data in world.jobs.items():
            detail = world.store.job(job)
            if detail['status'] == 'succeeded':
                assert world.store.result(job) == answer(data)
            elif detail['status'] == 'failed':
                assert max(chunk['failures'] for chunk in detail['chunks']) == MAX_ATTEMPTS, detail['error']
            else:
                assert detail['status'] == 'cancelled', f"job never ended: {detail['queued_reason']}"
    finally:
        world.store.engine.dispose()
