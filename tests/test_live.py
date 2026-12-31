"""The live page: its data, and a real browser watching a real worker get killed."""
import os
from pathlib import Path
import time
import pytest
from distributedexec.models import RunRequest, PairRequest, Heartbeat, Completion
from distributedexec.store import Store
from support import Cluster

CODE = 'def task(data): return data'


@pytest.fixture
def store(tmp_path):
    database = Store(tmp_path, clock=lambda: database.now)
    database.now = 1000.0
    yield database
    database.engine.dispose()


def join(store, name):
    code = store.rotate_pairing()['code']
    credential = store.pair(PairRequest(code=code, name=name), 'local')['credential']
    store.heartbeat(credential, Heartbeat(runtime_id='sha256:test'))
    return credential


def finish(store, worker, task):
    store.complete(worker, task['attempt_id'], task['attempt_token'], Completion(status='succeeded', result=task['data'], runtime_id='sha256:test'))


def test_empty_workspace(store):
    assert store.live() == {'job': None, 'chunks': None, 'attempts': [], 'server_time': 1000.0, 'workers': []}


def test_shows_the_active_job_and_who_finished_what(store):
    worker = join(store, 'laptop')
    first = store.submit(RunRequest(code=CODE, dataset=[1, 2], chunk_size=1))
    finish(store, worker, store.claim(worker))
    store.now += 1
    second = store.submit(RunRequest(code=CODE, dataset=[1], chunk_size=1, priority=-5))
    store.cancel(second)
    live = store.live()
    assert live['job']['id'] == first, 'an unfinished job comes before a newer finished one'
    assert [c['state'] for c in live['chunks']] == ['succeeded', 'queued']
    assert live['attempts'][0]['worker_name'] == 'laptop'
    assert live['workers'][0]['accepted'] == 1


def test_large_jobs_send_no_chunk_list(store):
    join(store, 'laptop')
    store.submit(RunRequest(code=CODE, dataset=list(range(121)), chunk_size=1))
    live = store.live()
    assert live['chunks'] is None and live['job']['total_chunks'] == 121


def test_a_lost_computer_stays_visible_only_if_it_took_part(store):
    helper = join(store, 'helper')
    join(store, 'bystander')
    store.submit(RunRequest(code=CODE, dataset=[1], chunk_size=1))
    assert store.claim(helper)
    store.now += 60
    workers = store.live()['workers']
    assert [(w['name'], w['online']) for w in workers] == [('helper', False)]


@pytest.mark.browser
def test_browser_follows_a_computer_being_unplugged(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    edge = Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe'
    executable = os.environ.get('DISTRIBUTEDEXEC_BROWSER') or (str(edge) if edge.exists() else None)
    if not executable:
        pytest.skip('Set DISTRIBUTEDEXEC_BROWSER to an installed Chromium browser executable')
    shots = os.environ.get('LIVE_SCREENSHOTS')
    cluster = Cluster(tmp_path)
    try:
        for name in ('Study PC', 'Laptop', 'Office PC'):
            cluster.add_worker(name, concurrency=2)
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=executable)
            page = browser.new_page(viewport={'width': 1280, 'height': 860})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f"{cluster.url}/live#ticket={cluster.post('/api/desktop/ticket')['ticket']}")
            page.wait_for_selector('.computer >> nth=2')
            page.click('#demo:enabled')
            victim = page.locator('.computer', has_text='Laptop')
            victim.locator('.tile.running >> nth=1').wait_for()
            page.wait_for_timeout(800)
            if shots: page.screenshot(path=f'{shots}/live-1.png', full_page=True)
            cluster.kill('Laptop')
            page.wait_for_selector('.computer.silent .condition:has-text("Silent for")', timeout=15000)
            page.locator('.tile.copy').first.wait_for(timeout=30000)
            page.wait_for_timeout(700)
            if shots: page.screenshot(path=f'{shots}/live-2.png', full_page=True)
            page.wait_for_selector('#story li:has-text("Job finished")', timeout=60000)
            assert page.locator('#done .tile.on').count() == 24
            assert page.locator('#story li:has-text("backup on")').count() >= 1
            assert page.locator('.tile.running').count() == 0
            page.wait_for_timeout(700)
            if shots: page.screenshot(path=f'{shots}/live-3.png', full_page=True)
            page.set_viewport_size({'width': 390, 'height': 800})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if shots: page.screenshot(path=f'{shots}/live-4.png')
            assert not errors
            browser.close()
        job = cluster.get('/api/live')['job']['id']
        assert cluster.get(f'/api/jobs/{job}/result') == [n * n for n in range(1, 25)]
    finally:
        cluster.close()
