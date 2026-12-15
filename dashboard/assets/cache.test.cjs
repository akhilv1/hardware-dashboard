const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'cache.js'), 'utf8');
const ORIGIN = 'https://dash.example';

function memoryCaches() {
  const stores = new Map();
  return {
    stores,
    async open(name) {
      if (!stores.has(name)) stores.set(name, new Map());
      const map = stores.get(name);
      return {
        async match(request) { const hit = map.get(request.url); return hit ? hit.clone() : undefined; },
        async put(request, response) { map.set(request.url, response.clone()); },
        async keys() { return [...map.keys()].map(url => new Request(url)); },
        async delete(request) { return map.delete(request.url); },
      };
    },
    async delete(name) { return stores.delete(name); },
  };
}

/* A fresh "page load": new script instance, shared Cache Storage. */
function page(caches, clock, responder) {
  const calls = [], timers = [], events = [];
  const target = new EventTarget();
  const fakeFetch = async (input, init) => {
    const request = input instanceof Request ? input : new Request(new URL(String(input), ORIGIN + '/hardware/'), init);
    calls.push(request.url.replace(ORIGIN, ''));
    return responder(request);
  };
  const window = {
    fetch: fakeFetch, isSecureContext: true,
    addEventListener: (type, fn) => target.addEventListener(type, fn),
    dispatchEvent: (event) => { events.push(event.type); return target.dispatchEvent(event); },
  };
  const context = vm.createContext({
    window, location: new URL(ORIGIN + '/hardware/'), caches, URL, URLSearchParams, Request, Response, CustomEvent,
    Date: { now: () => clock.now }, setTimeout: (fn, ms) => timers.push({ at: clock.now + ms, fn }), Promise, console,
  });
  vm.runInContext(source, context);
  const tick = async () => { for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); };
  const advance = async (ms) => {
    clock.now += ms;
    for (const t of timers.splice(0).sort((a, b) => a.at - b.at)) { if (t.at <= clock.now) t.fn(); else timers.push(t); }
    await tick();
  };
  return { fetch: window.fetch, calls, events, tick, advance };
}

const json = (body, init = {}) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' }, ...init });

(async () => {
  const caches = memoryCaches();
  const clock = { now: 1_000_000 };
  let version = 1;
  const responder = (request) => {
    const url = new URL(request.url);
    if (url.pathname === '/hardware/api/broken') return new Response('nope', { status: 503 });
    if (url.pathname === '/hardware/assets/x.js') return new Response('js', { headers: { 'Content-Type': 'text/javascript' } });
    return json({ path: url.pathname, version, ts: clock.now });
  };

  // First visit: nothing saved, so everything is live; responses get saved.
  let p = page(caches, clock, responder);
  let r = await p.fetch('/hardware/api/latest', { cache: 'no-store' });
  assert.equal((await r.json()).version, 1);
  assert.deepEqual(p.calls, ['/hardware/api/latest']);
  await p.fetch('/hardware/api/broken');
  await p.fetch('/hardware/api/updates/status');
  await p.fetch('/hardware/api/updates/settings', { method: 'POST', body: '{}' });
  await p.tick();
  const saved = [...caches.stores.get('chassisdeck-api-v1').keys()].map(u => u.replace(ORIGIN, ''));
  assert.deepEqual(saved, ['/hardware/api/latest'], 'failed, Updates and POST responses are never saved');
  assert.deepEqual(p.events, [], 'no redraw when nothing was served from a saved copy');

  // Second visit: the saved copy answers at once, the live request runs in the background,
  // and exactly one redraw is requested when it lands.
  version = 2; clock.now += 60_000;
  p = page(caches, clock, responder);
  r = await p.fetch('/hardware/api/latest', { cache: 'no-store' });
  assert.equal((await r.json()).version, 1, 'startup answer comes from the saved copy');
  assert.ok(r.headers.get('x-chassisdeck-saved'));
  await p.tick();
  assert.deepEqual(p.calls, ['/hardware/api/latest'], 'live request still made in the background');
  await p.advance(100);
  assert.deepEqual(p.events, ['chassisdeck:fresh']);
  // The redraw reads the live copy without another request, and does not loop.
  r = await p.fetch('/hardware/api/latest');
  assert.equal((await r.json()).version, 2);
  await p.advance(100);
  assert.deepEqual(p.events, ['chassisdeck:fresh'], 'one redraw only');
  // A hand-over nobody claims expires: a later request for it is live.
  await p.advance(4000);
  // After startup, ordinary readings are always live.
  version = 3;
  r = await p.fetch('/hardware/api/latest');
  assert.equal((await r.json()).version, 3);
  assert.equal(p.calls.length, 2);

  // Metrics catalogue: reused for 10 minutes, then a saved copy is served while it renews,
  // without forcing a redraw.
  r = await p.fetch('/hardware/api/metrics');
  const before = p.calls.length;
  await p.advance(5 * 60_000);
  await p.fetch('/hardware/api/metrics');
  assert.equal(p.calls.length, before, 'metrics reused within 10 minutes');
  await p.advance(6 * 60_000);
  const events = p.events.length;
  await p.fetch('/hardware/api/metrics');
  await p.advance(100);
  assert.equal(p.calls.length, before + 1, 'renewed in the background after 10 minutes');
  assert.equal(p.events.length, events, 'catalogue renewal does not force a redraw');

  // History: one copy per channel set and bucket width, reused for one bucket.
  const series = (from, to, step) => `/hardware/api/series?subsystem=gpu&name=a,b&from=${from}&to=${to}&step=${step}`;
  const n = p.calls.length;
  await p.fetch(series(100, 700, 60));
  await p.advance(30_000);
  await p.fetch(series(130, 730, 60));
  assert.equal(p.calls.length, n + 1, 'same bucket width, moved window: reused');
  await p.fetch(series(130, 730, 120));
  assert.equal(p.calls.length, n + 2, 'different bucket width: fetched');
  await p.advance(31_000);
  await p.fetch(series(160, 760, 60));
  assert.equal(p.calls.length, n + 3, 'after one bucket: fetched');

  // Non-API and cross-origin requests pass straight through.
  await p.fetch('/hardware/assets/x.js');
  await p.fetch('https://elsewhere.example/hardware/api/latest');
  assert.equal(p.calls.length, n + 5);

  // Saved copies older than a day are not used at startup.
  clock.now += 2 * 86400_000;
  p = page(caches, clock, responder);
  version = 9;
  r = await p.fetch('/hardware/api/latest');
  assert.equal((await r.json()).version, 9);

  console.log('Client cache: startup copies, single redraw, live after startup, metrics/history reuse, never-cached routes passed');
})().catch(error => { console.error(error); process.exit(1); });
