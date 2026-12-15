/* Client-side API cache: draw the page immediately from the last saved readings,
 * then replace them with live ones.
 *
 * - Startup: for the first few seconds after the page opens, a GET to
 *   /hardware/api/* that has a saved copy is answered from that copy at once, and
 *   the live request continues in the background. When every background request
 *   has finished, a `chassisdeck:fresh` event asks the page to refresh, and the
 *   live responses (now in memory) replace the saved ones.
 * - /api/metrics, the channel catalogue, is slow to build and rarely changes. It
 *   is reused for 10 minutes, and a saved copy up to a day old is used while a
 *   new one loads.
 * - /api/series history is reused for one bucket width (the request's `step`),
 *   because a new bucket cannot exist sooner.
 * - Everything else is fetched live after startup, as before.
 *
 * Saved copies never pretend to be current. Each reading carries its own sample
 * timestamp, and the page already marks old samples Delayed. Saved copies live
 * in the browser's Cache Storage for this origin only, are dropped after seven
 * days, and are never written for non-JSON or failed responses.
 * The authenticated Updates API is never cached.
 */
(() => {
  'use strict';
  const STORE = 'chassisdeck-api-v1';
  const BOOT_MS = 8000;
  const KEEP_MS = 7 * 86400 * 1000;
  const SAVED_HEADER = 'x-chassisdeck-saved';
  const nativeFetch = window.fetch.bind(window);
  const memory = new Map();
  const started = Date.now();
  let background = 0, freshQueued = false, booting = true, storePromise = null;
  const handOver = new Set();  // Live results fetched behind a startup copy, owed once to the redraw.
  setTimeout(() => { booting = false; }, BOOT_MS);

  const canStore = () => typeof caches !== 'undefined' && window.isSecureContext;
  const openStore = () => (storePromise ||= caches.open(STORE).catch(() => null));

  function classify(url) {
    if (url.origin !== location.origin || !url.pathname.startsWith('/hardware/api/')) return null;
    const path = url.pathname.slice('/hardware/api'.length);
    if (path === '/updates' || path.startsWith('/updates/')) return null;
    if (path === '/metrics') return { key: url.pathname + url.search, reuseMs: 10 * 60 * 1000, staleMs: 86400 * 1000, alwaysStale: true };
    if (path === '/series') {
      // One saved copy per channel set and bucket width; the time window moves.
      const params = new URLSearchParams(url.search);
      const step = Math.max(10, Number(params.get('step')) || 10);
      params.delete('from'); params.delete('to');
      return { key: url.pathname + '?' + params.toString(), exact: url.pathname + url.search, reuseMs: step * 1000, staleMs: 86400 * 1000 };
    }
    return { key: url.pathname + url.search, reuseMs: 0, staleMs: 86400 * 1000 };
  }

  function clone(entry) {
    return new Response(entry.body, { status: 200, headers: { 'Content-Type': 'application/json', [SAVED_HEADER]: String(entry.saved) } });
  }

  async function readSaved(key) {
    if (!canStore()) return null;
    const store = await openStore(); if (!store) return null;
    const hit = await store.match(new Request(location.origin + key));
    if (!hit) return null;
    const saved = Number(hit.headers.get(SAVED_HEADER)) || 0;
    return { body: await hit.text(), saved };
  }

  async function writeSaved(key, body, saved) {
    if (!canStore()) return;
    try {
      const store = await openStore(); if (!store) return;
      await store.put(new Request(location.origin + key), new Response(body, { headers: { 'Content-Type': 'application/json', [SAVED_HEADER]: String(saved) } }));
    } catch (_) { /* Quota or private browsing: caching is optional. */ }
  }

  function settle(fromBoot) {
    if (--background > 0 || freshQueued || !fromBoot) return;
    freshQueued = true;
    booting = false;  // The redraw below must read live data, not saved copies again.
    // Let the in-flight render finish before asking for a redraw with live data.
    setTimeout(() => {
      freshQueued = false;
      window.dispatchEvent(new CustomEvent('chassisdeck:fresh'));
      setTimeout(() => handOver.clear(), 3000);  // Unclaimed hand-overs must not go stale.
    }, 50);
  }

  async function live(rule, request) {
    const response = await nativeFetch(request);
    const type = response.headers.get('Content-Type') || '';
    if (response.ok && type.includes('json')) {
      const body = await response.clone().text();
      const saved = Date.now();
      memory.set(rule.key, { body, saved, exact: rule.exact });
      writeSaved(rule.key, body, saved);
    }
    return response;
  }

  window.fetch = function chassisDeckFetch(input, init) {
    let url, method;
    try {
      const request = input instanceof Request ? input : null;
      url = new URL(request ? request.url : String(input), location.href);
      method = (init?.method || request?.method || 'GET').toUpperCase();
    } catch (_) { return nativeFetch(input, init); }
    const rule = method === 'GET' ? classify(url) : null;
    if (!rule) return nativeFetch(input, init);
    const request = new Request(url.href, { ...init, cache: 'no-store' });
    const now = Date.now();
    const held = memory.get(rule.key);
    if (held && now - held.saved < rule.reuseMs) return Promise.resolve(clone(held));
    // The redraw after startup gets the live result its background request just fetched.
    if (handOver.delete(rule.key) && held) return Promise.resolve(clone(held));
    // Already fetched live during this page visit: startup has nothing older to offer.
    if (booting && held && held.saved >= started) return Promise.resolve(clone(held));
    if (!(booting || rule.alwaysStale)) return live(rule, request);
    const fromBoot = booting;
    return (async () => {
      const saved = held || await readSaved(rule.key).catch(() => null);
      if (!saved || now - saved.saved > rule.staleMs) return live(rule, request);
      // Answer from the saved copy now, and fetch the live one in the background.
      background++;
      live(rule, request).then(() => { if (fromBoot) handOver.add(rule.key); }, () => {}).finally(() => settle(fromBoot));
      return clone(saved);
    })();
  };

  // Housekeeping: drop saved copies older than a week.
  window.addEventListener('load', () => setTimeout(async () => {
    if (!canStore()) return;
    try {
      const store = await openStore(); if (!store) return;
      for (const request of await store.keys()) {
        const hit = await store.match(request);
        if (!hit || Date.now() - (Number(hit.headers.get(SAVED_HEADER)) || 0) > KEEP_MS) await store.delete(request);
      }
    } catch (_) { /* optional */ }
  }, 5000));

  window.chassisDeckCache = { clear: () => { memory.clear(); return canStore() ? caches.delete(STORE) : Promise.resolve(false); } };
})();
