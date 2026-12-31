'use strict';
const $ = id => document.getElementById(id);
const COLORS = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'];
// The scheduler counts a computer as silent after 10 s and gives up on it after 30 s. Heartbeats come every 3 s.
const MISSED = 5, SILENT = 10;
const DEMO = 'def task(data):\n    import time\n    time.sleep(3)\n    return [item * item for item in data]';
const tiles = new Map(), cards = new Map(), marks = new Map();
let busy = false, shownJob = null, submitting = false;

function node(tag, text = '', className = '') {
  const element = document.createElement(tag); element.textContent = text; element.className = className; return element;
}
function csrf() { return decodeURIComponent(document.cookie.split('; ').find(x => x.startsWith('distributedexec_csrf='))?.split('=')[1] || ''); }
async function api(path, options = {}) {
  const response = await fetch(path, { credentials: 'same-origin', ...options, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf(), ...options.headers } });
  if (response.ok) return response.json();
  const error = new Error((await response.json().catch(() => ({}))).detail || 'Request failed'); error.status = response.status; throw error;
}
/** A computer keeps its color and letter for as long as the page is open. */
function mark(id) {
  if (!marks.has(id)) marks.set(id, { color: COLORS[marks.size] || '#8a9ab0', letter: marks.size < 26 ? String.fromCharCode(65 + marks.size) : String(marks.size + 1) });
  return marks.get(id);
}
function notice(text) { $('notice').textContent = text; $('notice').hidden = !text; }
function silent(worker) { return !worker.online || worker.heartbeat_age > SILENT; }
function condition(worker, running) {
  const age = Math.floor(worker.heartbeat_age);
  if (!worker.online) return 'Disconnected';
  if (silent(worker)) return 'Silent for ' + age + ' s. Its work is given to others';
  if (worker.heartbeat_age > MISSED) return 'No signal for ' + age + ' s';
  if (worker.resting_seconds > 0) return 'Resting after repeated failures';
  if (worker.mode !== 'accepting') return worker.mode[0].toUpperCase() + worker.mode.slice(1);
  return running ? 'Working' : 'Ready';
}
function showComputers(state) {
  const ids = new Set(state.workers.map(worker => worker.id));
  for (const [id, card] of cards) if (!ids.has(id)) { card.remove(); cards.delete(id); }
  for (const worker of state.workers) {
    let card = cards.get(worker.id);
    if (!card) {
      card = node('article', '', 'computer'); const { color, letter } = mark(worker.id); card.style.setProperty('--pc', color);
      const title = node('h2'); title.append(node('span', letter, 'letter'), node('span', worker.name));
      card.append(title, node('p', '', 'muted condition'), node('div', '', 'tiles'), node('p', '', 'finished'));
      cards.set(worker.id, card); $('computers').append(card);
    }
    const running = state.attempts.filter(attempt => attempt.worker_id === worker.id && attempt.state === 'running').length;
    card.classList.toggle('silent', silent(worker));
    card.querySelector('.condition').textContent = condition(worker, running);
    card.querySelector('.finished').textContent = worker.accepted + (worker.accepted === 1 ? ' result' : ' results') + ' accepted';
  }
  $('noComputers').hidden = state.workers.length > 0;
}
/** Where every tile belongs now. A chunk with a backup copy is on two computers at once. */
function layout(state) {
  const places = [], live = new Map();
  for (const attempt of state.attempts) {
    if (attempt.state === 'running' && cards.has(attempt.worker_id)) live.set(attempt.ordinal, [...(live.get(attempt.ordinal) || []), attempt]);
  }
  const winner = new Map(state.attempts.filter(attempt => attempt.state === 'succeeded').map(attempt => [attempt.ordinal, attempt.worker_id]));
  const running = attempt => ({ home: cards.get(attempt.worker_id).querySelector('.tiles'), worker: attempt.worker_id, look: 'running' });
  // Above the tile limit the server sends no chunk list, so only the running ones are drawn.
  const chunks = state.chunks || [...live.keys()].map(ordinal => ({ ordinal, state: 'running' }));
  for (const chunk of chunks) {
    const [first, ...copies] = live.get(chunk.ordinal) || [], key = 'chunk' + chunk.ordinal;
    if (chunk.state === 'succeeded') places.push({ key, chunk, home: $('done'), worker: winner.get(chunk.ordinal), look: 'on' });
    else if (first) places.push({ key, chunk, ...running(first) });
    else places.push({ key, chunk, home: $('waiting'), look: '' });
    for (const copy of copies) places.push({ key: copy.id, chunk, ...running(copy), look: 'running copy', from: key });
  }
  return places;
}
function showTiles(state) {
  const before = new Map([...tiles].map(([key, tile]) => [key, { box: tile.getBoundingClientRect(), worker: tile.dataset.worker }]));
  const places = layout(state), keep = new Set(places.map(place => place.key));
  // A result flies from the computer that produced it, even when that was the backup copy.
  const copyOf = new Map([...tiles].filter(([, tile]) => tile.dataset.from).map(([key, tile]) => [tile.dataset.from + tile.dataset.worker, before.get(key).box]));
  for (const [key, tile] of tiles) if (!keep.has(key)) { tile.remove(); tiles.delete(key); }
  const order = new Map();
  for (const { key, chunk, home, worker, look, from } of places) {
    let tile = tiles.get(key);
    if (!tile) { tile = node('div'); tiles.set(key, tile); }
    const origin = copyOf.get(key + worker) && before.get(key)?.worker !== worker ? copyOf.get(key + worker) : before.get(key)?.box || before.get(from)?.box;
    const { color = 'transparent', letter = '' } = worker ? mark(worker) : {}, name = state.workers.find(item => item.id === worker)?.name;
    tile.className = 'tile ' + look; tile.style.setProperty('--pc', color); tile.dataset.worker = worker || ''; tile.dataset.from = from || '';
    tile.replaceChildren(node('span', String(chunk.ordinal + 1)), ...(look === 'on' ? [node('small', letter)] : []));
    tile.title = 'Chunk ' + (chunk.ordinal + 1) + (look === 'on' ? ': finished on ' + (name || 'a removed computer') : look ? ': running on ' + name + (from ? ' (backup copy)' : '') : ': waiting');
    const position = order.get(home) || 0; order.set(home, position + 1);
    if (home.children[position] !== tile) home.insertBefore(tile, home.children[position] || null);
    tile.origin = origin;
  }
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  for (const { key } of places) {
    const tile = tiles.get(key), box = tile.getBoundingClientRect(), { origin } = tile; delete tile.origin;
    if (!origin) continue;
    const x = origin.left - box.left, y = origin.top - box.top;
    if (Math.abs(x) + Math.abs(y) > 2) tile.animate([{ transform: `translate(${x}px, ${y}px)`, zIndex: 5 }, { transform: 'none', zIndex: 5 }], { duration: 650, easing: 'cubic-bezier(.3,.7,.2,1)' });
  }
}
/** Built only from recorded attempts, so a reload or a restarted host tells the same story. */
function showStory(state) {
  const items = [], start = state.job.created, byChunk = new Map(), chunk = attempt => 'Chunk ' + (attempt.ordinal + 1);
  const add = (at, text, kind = '') => items.push({ at, text, kind });
  for (const attempt of state.attempts) byChunk.set(attempt.ordinal, [...(byChunk.get(attempt.ordinal) || []), attempt]);
  for (const attempts of byChunk.values()) attempts.forEach((attempt, index) => {
    const previous = attempts[index - 1];
    if (previous) add(attempt.started, chunk(attempt) + (attempt.speculative ? ': ' + attempt.worker_name + ' started a backup copy, because ' + previous.worker_name + ' was silent or slow' :
      ' moved from ' + previous.worker_name + ' to ' + attempt.worker_name), 'alert');
    if (attempt.speculative && attempt.state === 'succeeded') add(attempt.finished, chunk(attempt) + ': the backup on ' + attempt.worker_name + ' finished first, and its result was accepted', 'good');
    if (attempt.state === 'expired') add(attempt.finished, chunk(attempt) + ': ' + attempt.worker_name + ' lost its claim after 30 s of silence', 'alert');
  });
  for (const worker of state.workers) if (silent(worker) && state.attempts.some(a => a.worker_id === worker.id)) add(worker.heartbeat, 'Last signal from ' + worker.name, 'alert');
  // The job closes in the same moment as its last chunk; list it after that chunk.
  if (state.job.finished) add(state.job.finished + .001, state.job.status === 'succeeded' ? 'Job finished. All ' + state.job.total_chunks + ' chunks are there, in input order' : 'Job ' + state.job.status, state.job.status === 'succeeded' ? 'good' : 'alert');
  add(start, 'Job submitted and cut into ' + state.job.total_chunks + ' chunks');
  const shown = items.filter(item => item.at >= start).sort((a, b) => b.at - a.at).slice(0, 9);
  if ($('story').dataset.shown === JSON.stringify(shown)) return;  // do not make a screen reader repeat it
  $('story').dataset.shown = JSON.stringify(shown);
  $('story').replaceChildren(...shown.map(item => {
    const row = node('li', '', item.kind); row.append(node('time', (item.at - start).toFixed(1) + ' s'), item.text); return row;
  }));
}
function show(state) {
  const { job } = state; $('board').hidden = false;
  if (job?.id !== shownJob) { shownJob = job?.id; for (const tile of tiles.values()) tile.remove(); tiles.clear(); }
  showComputers(state);
  const active = job && ['queued', 'running'].includes(job.status), ready = state.workers.some(worker => worker.mode === 'accepting' && !silent(worker));
  $('demo').disabled = submitting || active || !ready;
  if (!job) { $('summary').textContent = 'No jobs yet. Start the demo job, then unplug a computer.'; $('story').replaceChildren(); return; }
  const waiting = job.total_chunks - job.done_chunks - job.running_chunks;
  $('summary').textContent = 'Job ' + job.id.slice(0, 8) + ' - ' + job.status + ' - ' + ((job.finished || state.server_time) - job.created).toFixed(0) + ' s';
  $('waitingCount').textContent = active ? waiting : 0; $('doneCount').textContent = job.done_chunks + ' of ' + job.total_chunks;
  $('progress').max = job.total_chunks || 1; $('progress').value = job.done_chunks;
  showTiles(state); showStory(state);
}
async function poll() {
  if (busy) return;
  busy = true;
  try { show(await api('/api/live')); notice(''); }
  catch (error) {
    $('demo').disabled = true;
    notice(error.status === 401 ? 'Sign in first: choose Open dashboard in the desktop launcher, then open Live view from there.' :
      'The host cannot be reached. This page reconnects by itself.');
  } finally { busy = false; }
}
$('demo').addEventListener('click', async () => {
  submitting = true; $('demo').disabled = true;
  try {
    await api('/api/run', { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({
      code: DEMO, dataset: Array.from({ length: 24 }, (_, index) => index + 1), function_name: 'task', chunk_size: 1, cpu: 1, memory_mb: 256, timeout: 60 }) });
  } catch (error) { notice(error.message); }
  submitting = false; poll();
});
async function start() {
  const ticket = new URLSearchParams(location.hash.slice(1)).get('ticket'); history.replaceState(null, '', location.pathname);
  if (ticket) await api('/api/session', { method: 'POST', body: JSON.stringify({ ticket }) }).catch(() => {});
  await poll(); setInterval(poll, 400);
}
start();
