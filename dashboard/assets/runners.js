(() => {
 'use strict';
 // GitHub Actions runner utilisation: jobs, busy share, peak concurrency, CPU, memory and GPU.
 const finite = Number.isFinite;
 const make = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined && text !== null) n.textContent = text; if (cls) n.className = cls; return n; };
 const NS = 'http://www.w3.org/2000/svg';
 const svg = (tag, attrs = {}) => { const n = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; };
 const bytes = n => { if (!finite(n)) return '—'; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return n.toFixed(i ? 1 : 0) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB'][i]; };
 const pct = n => finite(n) ? (n >= 10 || n === 0 ? n.toFixed(0) : n.toFixed(1)) + '%' : '—';
 const cores = n => finite(n) ? (n >= 10 ? n.toFixed(0) : n.toFixed(1)) + ' cores' : '—';
 const dur = s => { if (!finite(s)) return '—'; if (s < 60) return Math.round(s) + 's'; if (s < 3600) return Math.floor(s / 60) + 'm ' + String(Math.round(s % 60)).padStart(2, '0') + 's'; const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return h < 48 ? `${h}h ${m}m` : `${Math.round(s / 86400)}d`; };
 const when = ts => finite(ts) ? new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
 const WINDOWS = [['24h', 'Last 24 hours'], ['7d', 'Last 7 days'], ['30d', 'Last 30 days']];
 const store = (key, fallback) => { try { return localStorage.getItem(key) || fallback; } catch (_) { return fallback; } };
 const save = (key, value) => { try { localStorage.setItem(key, value); } catch (_) { /* private mode */ } };
 let data = null, pending = null;
 let windowKey = store('chassisdeck.runners.window', '7d'), poolKey = store('chassisdeck.runners.pool', 'all');
 window.neofandRunnersAvailable = null;

 function table(head, rows, numeric = [], wrapCols = []) {
  const wrap = make('div', undefined, 'runners-table'), t = make('table'), tr = make('tr');
  head.forEach((h, i) => { const th = make('th', h); if (numeric.includes(i)) th.className = 'num'; tr.append(th); });
  const thead = make('thead'); thead.append(tr); const body = make('tbody');
  for (const row of rows) { const r = make('tr'); row.forEach((cell, i) => { const td = make('td'); if (cell instanceof Node) td.append(cell); else td.textContent = cell ?? '—'; if (numeric.includes(i)) td.className = 'num'; else if (wrapCols.includes(i)) td.className = 'wrap'; r.append(td); }); body.append(r); }
  if (!rows.length) { const r = make('tr'), td = make('td', 'No jobs recorded in this period.', 'empty'); td.colSpan = head.length; r.append(td); body.append(r); }
  t.append(thead, body); wrap.append(t); return wrap;
 }
 function badge(text, kind) { return make('span', text, 'runners-badge ' + (kind || '')); }
 const resultKind = r => r === 'Succeeded' ? 'good' : r === 'Failed' || r === 'Interrupted' ? 'bad' : r === 'Running' ? 'live' : 'warn';

 /* Single-axis time chart: average as an area, peak as a line, optional dashed reference. */
 function chart({ title, caption, timeline, avgKey, maxKey, avgLabel, maxLabel, ref, refLabel, format, bucket }) {
  const card = make('div', undefined, 'runners-chart');
  const head = make('div', undefined, 'runners-chart-head'); head.append(make('h3', title), make('span', caption, 'runners-caption'));
  const legend = make('div', undefined, 'runners-legend');
  for (const [cls, label] of [['avg', avgLabel], ['max', maxLabel], ...(finite(ref) ? [['ref', refLabel]] : [])]) { const item = make('span'); item.append(make('i', undefined, 'key ' + cls), document.createTextNode(label)); legend.append(item); }
  head.append(legend); card.append(head);
  const W = 720, H = 190, L = 44, R = 10, T = 10, B = 24;
  const pts = timeline.filter(p => finite(p[avgKey]) || finite(p[maxKey]));
  const plot = make('div', undefined, 'runners-plot');
  if (!pts.length) { plot.append(make('p', 'No measurements in this period yet.', 'runners-empty')); card.append(plot); return card; }
  const t0 = timeline[0].t, t1 = timeline[timeline.length - 1].t + bucket;
  let top = Math.max(...pts.map(p => Math.max(p[avgKey] ?? 0, p[maxKey] ?? 0)), finite(ref) ? ref : 0) * 1.08 || 1;
  const step = top <= 4 ? 1 : top <= 10 ? 2 : top <= 25 ? 5 : top <= 60 ? 10 : 20; top = Math.ceil(top / step) * step;
  const x = t => L + (t - t0) / (t1 - t0) * (W - L - R), y = v => T + (1 - v / top) * (H - T - B);
  const art = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': `${title}. ${caption}` });
  for (let v = 0; v <= top + 1e-9; v += step) { art.append(svg('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: 'grid' })); const tx = svg('text', { x: L - 6, y: y(v) + 4, class: 'tick', 'text-anchor': 'end' }); tx.textContent = format(v, true); art.append(tx); }
  const span = t1 - t0, labels = 6;
  for (let i = 0; i <= labels; i++) { const t = t0 + span * i / labels, tx = svg('text', { x: x(t), y: H - 6, class: 'tick', 'text-anchor': i === 0 ? 'start' : i === labels ? 'end' : 'middle' }); tx.textContent = new Date(t * 1000).toLocaleString([], span <= 2 * 86400 ? { hour: '2-digit', minute: '2-digit' } : { month: 'short', day: 'numeric' }); art.append(tx); }
  // Break the series wherever a bucket has no measurement instead of drawing through it.
  const runs = [], add = key => { let run = []; for (const p of timeline) { if (finite(p[key])) run.push(p); else if (run.length) { runs.push([key, run]); run = []; } } if (run.length) runs.push([key, run]); };
  add(avgKey); add(maxKey);
  for (const [key, run] of runs) {
   const mid = p => x(p.t + bucket / 2);
   if (key === avgKey) {
    const d = run.map((p, i) => `${i ? 'L' : 'M'}${mid(p).toFixed(1)},${y(p[key]).toFixed(1)}`).join('') + `L${mid(run[run.length - 1]).toFixed(1)},${y(0)}L${mid(run[0]).toFixed(1)},${y(0)}Z`;
    art.append(svg('path', { d, class: 'area' }));
   } else {
    art.append(svg('path', { d: run.map((p, i) => `${i ? 'L' : 'M'}${mid(p).toFixed(1)},${y(p[key]).toFixed(1)}`).join(''), class: 'peak' }));
   }
  }
  if (finite(ref)) art.append(svg('line', { x1: L, x2: W - R, y1: y(ref), y2: y(ref), class: 'ref' }));
  const cross = svg('line', { y1: T, y2: H - B, class: 'cross', visibility: 'hidden' }); art.append(cross);
  const tip = make('div', undefined, 'runners-tip'); tip.hidden = true;
  const hit = svg('rect', { x: L, y: T, width: W - L - R, height: H - T - B, class: 'hit' });
  const show = ev => {
   const box = art.getBoundingClientRect(), vx = (ev.clientX - box.left) / box.width * W;
   const t = t0 + (vx - L) / (W - L - R) * (t1 - t0); const p = timeline.find(q => t >= q.t && t < q.t + bucket); if (!p) return hide();
   cross.setAttribute('x1', x(p.t + bucket / 2)); cross.setAttribute('x2', x(p.t + bucket / 2)); cross.setAttribute('visibility', 'visible');
   tip.replaceChildren(make('strong', `${when(p.t)} – ${new Date((p.t + bucket) * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`));
   for (const [label, value] of [[avgLabel, format(p[avgKey])], [maxLabel, format(p[maxKey])], ['Jobs started', String(p.jobs ?? '—')]]) { const r = make('div'); r.append(make('span', label), make('b', value)); tip.append(r); }
   tip.hidden = false; const left = (ev.clientX - box.left) / box.width * 100; tip.style.left = Math.min(left, 72) + '%';
  };
  const hide = () => { cross.setAttribute('visibility', 'hidden'); tip.hidden = true; };
  hit.addEventListener('pointermove', show); hit.addEventListener('pointerleave', hide); art.append(hit);
  plot.append(art, tip); card.append(plot); return card;
 }

 function tiles(w, d) {
  const box = make('div', undefined, 'runners-tiles');
  const hostCpu = d.host_cpus;
  const fails = (w.results?.Failed || 0) + (w.results?.Interrupted || 0);
  const gpuText = d.gpu?.status !== 'ok' ? 'Unavailable' : finite(w.gpu_peak_bytes) && w.gpu_peak_bytes > 0 ? bytes(w.gpu_peak_bytes) : 'None used';
  const access = d.gpu?.runner_access || [];
  const gpuNote = access.includes('devices') ? 'GPU assigned to some runners' : access.includes('privileged') ? 'No GPU assigned · privileged DinD could open host GPUs' : 'No GPU assigned to runners';
  const items = [
   ['Utilization', pct(w.utilization_pct), w.coverage_seconds ? `Busy share of online runner time · measured over ${dur(w.coverage_seconds)}` : 'Starts once the collector has two samples'],
   ['Jobs', String(w.jobs), `${w.results?.Succeeded || 0} succeeded · ${fails} failed${w.results?.Cancelled ? ` · ${w.results.Cancelled} cancelled` : ''}${w.running ? ` · ${w.running} running` : ''}`],
   ['Peak concurrent', `${w.peak_concurrent} / ${w.runners}`, w.peak_concurrent_at ? `First reached ${when(w.peak_concurrent_at)}` : 'No overlapping jobs'],
   w.saturated_by_pool
    ? ['A pool fully busy', dur(w.saturated_seconds), w.saturated_seconds > 0 ? Object.entries(w.saturated_by_pool).filter(([, v]) => v > 0).map(([p, v]) => `${p} ${dur(v)}`).join(' · ') + ' · new jobs would queue' : 'No pool was ever saturated in this period']
    : ['All runners busy', dur(w.saturated_seconds), w.saturated_seconds > 0 ? 'Every runner in this pool busy · new jobs would queue' : 'Never saturated in this period'],
   ['CPU cores', finite(w.cpu_peak_cores) ? `${w.cpu_avg_cores.toFixed(1)} / ${w.cpu_peak_cores.toFixed(1)}` : '—', finite(w.cpu_peak_cores) ? `Average / peak${hostCpu ? ` · host has ${hostCpu} threads` : ''}${w.cpu_peak_at ? ` · peak ${when(w.cpu_peak_at)}` : ''}` : 'Measured from the first collector sample'],
   ['Memory peak', bytes(w.mem_peak_bytes), finite(w.mem_peak_bytes) && d.host_memory_bytes ? `${pct(w.mem_peak_bytes / d.host_memory_bytes * 100)} of host RAM · runners + DinD` : 'Runners + DinD sidecars'],
   ['GPU', gpuText, gpuNote],
   ['Job time', dur(w.duration_p50_seconds), finite(w.duration_p95_seconds) ? `Median · p95 ${dur(w.duration_p95_seconds)}` : 'Median duration']
  ];
  for (const [label, value, note] of items) { const t = make('div', undefined, 'runners-tile'); t.append(make('span', label), make('strong', value), make('span', note)); box.append(t); }
  return box;
 }

 function render(d) {
  data = d;
  const target = document.getElementById('runners-content'); if (!target) return;
  window.neofandRunnersAvailable = true;
  const stale = d.status !== 'ok' || Date.now() / 1000 - d.timestamp > 120;
  if (typeof state !== 'undefined' && state.tab === 'runners') {
   if (d.timestamp) window.neofandRuntime?.sample([{ ts: d.timestamp }]);
   if (stale) window.neofandRuntime?.error();
   const header = document.getElementById('hdrstate'); if (header) { header.textContent = stale ? 'Runner readings delayed' : 'Runner telemetry connected'; header.className = stale ? 'warn' : 'good'; }
  }
  document.getElementById('runners-status').textContent = (stale ? 'Delayed · retained snapshot' : 'Local runner containers') + ' · ' + (d.timestamp ? new Date(d.timestamp * 1000).toLocaleString() : 'No successful sample');
  const pools = d.pools || [];
  if (poolKey !== 'all' && !pools.includes(poolKey)) poolKey = 'all';
  if (!d.windows?.[windowKey]) windowKey = '7d';
  const w = d.windows?.[windowKey]?.[poolKey];
  target.replaceChildren();
  const controls = make('div', undefined, 'runners-controls');
  const seg = (items, current, onPick, label) => { const g = make('div', undefined, 'runners-seg'); g.setAttribute('role', 'group'); g.setAttribute('aria-label', label); for (const [key, text] of items) { const b = make('button', text); b.type = 'button'; b.setAttribute('aria-pressed', String(key === current)); b.addEventListener('click', () => { onPick(key); render(data); }); g.append(b); } return g; };
  controls.append(seg(WINDOWS.map(([k]) => [k, k]), windowKey, k => { windowKey = k; save('chassisdeck.runners.window', k); }, 'Period'),
   seg([['all', 'All pools'], ...pools.map(p => [p, p])], poolKey, k => { poolKey = k; save('chassisdeck.runners.pool', k); }, 'Runner pool'));
  target.append(controls);
  if (!w) { target.append(make('p', 'No runner containers found on this host.', 'runners-note')); return; }
  target.append(tiles(w, d));
  const runnersInPool = (d.runners || []).filter(r => poolKey === 'all' || r.pool === poolKey);
  const cpuLimit = runnersInPool.reduce((s, r) => s + (r.cpu_limit || 0), 0);
  const charts = make('div', undefined, 'runners-charts');
  const label = WINDOWS.find(([k]) => k === windowKey)[1];
  charts.append(
   chart({ title: 'Busy runners', caption: `${label} · per ${dur(w.bucket_seconds)}`, timeline: w.timeline, avgKey: 'busy_avg', maxKey: 'busy_max', avgLabel: 'Average busy', maxLabel: 'Peak concurrent', ref: w.runners, refLabel: `${w.runners} runners`, bucket: w.bucket_seconds, format: (v, tick) => finite(v) ? (tick ? String(v) : v.toFixed(v % 1 ? 1 : 0)) : '—' }),
   chart({ title: 'Runner CPU', caption: `${label} · runners + DinD sidecars`, timeline: w.timeline, avgKey: 'cpu_avg', maxKey: 'cpu_max', avgLabel: 'Average cores', maxLabel: 'Peak cores (30 s sample)', ref: d.host_cpus, refLabel: `${d.host_cpus} host threads`, bucket: w.bucket_seconds, format: (v, tick) => finite(v) ? (tick ? String(v) : v.toFixed(1) + ' cores') : '—' }));
  target.append(charts);

  const allocated = runnersInPool.reduce((s, r) => s + (r.mem_limit || 0), 0);
  if (d.host_cpus && cpuLimit) target.append(make('p', `Allocated limits: ${cpuLimit.toFixed(0)} CPUs and ${bytes(allocated)} across ${runnersInPool.length} runners${runnersInPool.some(r => r.sidecar) ? ' and their DinD sidecars' : ''} — ${(cpuLimit / d.host_cpus).toFixed(1)}× the host's ${d.host_cpus} threads${d.host_memory_bytes ? ` and ${(allocated / d.host_memory_bytes).toFixed(1)}× its ${bytes(d.host_memory_bytes)} RAM` : ''}. Limits are ceilings, not reservations.`, 'runners-note'));

  target.append(make('h3', 'Runners', 'runners-section'));
  target.append(table(['Runner', 'Pool', 'Status', 'Current job', `Jobs (${windowKey})`, `Busy (${windowKey})`, 'CPU now', 'Memory now', 'Limits'],
   runnersInPool.map(r => [r.runner, r.pool,
    r.state !== 'running' ? badge('stopped', 'bad') : r.busy ? badge('busy', 'live') : badge('idle', 'good'),
    r.busy ? `${r.job} · ${dur(Date.now() / 1000 - r.job_started)}` : '—',
    String(r.windows?.[windowKey]?.jobs ?? '—'), pct(r.windows?.[windowKey]?.busy_pct), cores(r.cpu_cores), bytes(r.mem_bytes),
    `${finite(r.cpu_limit) ? r.cpu_limit.toFixed(0) + ' CPU' : '—'} · ${bytes(r.mem_limit)}`]), [4, 5, 6, 7], [3]));

  target.append(make('h3', 'Job types by CPU', 'runners-section'));
  target.append(table(['Job', 'Pool', 'Runs', 'Failed', 'Median time', 'p95 time', 'Avg CPU', 'Peak CPU', 'Peak memory', 'CPU time'],
   (w.job_types || []).map(t => [t.name, t.pool, String(t.runs), String(t.failed), dur(t.p50_seconds), dur(t.p95_seconds), cores(t.avg_cores), cores(t.peak_cores), bytes(t.peak_mem_bytes), finite(t.cpu_seconds) ? dur(t.cpu_seconds) : '—']), [2, 3, 4, 5, 6, 7, 8, 9], [0]));

  target.append(make('h3', 'Recent jobs', 'runners-section'));
  target.append(table(['Started', 'Job', 'Runner', 'Result', 'Duration', 'Avg CPU', 'Peak CPU', 'Peak memory'],
   (d.recent_jobs || []).filter(j => poolKey === 'all' || j.pool === poolKey).slice(0, 25).map(j => [when(j.started), j.name, `${j.pool} · ${j.runner}`, badge(j.result, resultKind(j.result)), dur(j.duration_seconds), cores(j.avg_cores), cores(j.peak_cores), bytes(j.peak_mem_bytes)]), [4, 5, 6, 7], [1]));

  target.append(make('p', `Job timing comes from each runner's own log (job start and result lines only). CPU and memory are the runner's and its DinD sidecar's cgroup counters, sampled about every 30 seconds, so a job's peak is a 30-second average; jobs from before the first sample have no CPU reading. GPU use is any GPU process inside those containers. Jobs queued on GitHub that never reached this host are not visible without a GitHub API token.${d.history_since ? ` CPU history since ${when(d.history_since)}.` : ''}`, 'runners-note'));
  for (const warning of d.warnings || []) target.append(make('p', warning, 'runners-note'));
 }

 window.neofandRunnersRefresh = () => {
  if (pending) return pending;
  pending = (async () => {
   const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 5000);
   try { const r = await fetch('/hardware/api/runners', { cache: 'no-store', signal: controller.signal }); if (!r.ok) throw Error(); render(await r.json()); }
   catch (_) {
    if (typeof state !== 'undefined' && state.tab === 'runners') { window.neofandRuntime?.error(); const header = document.getElementById('hdrstate'); if (header) { header.textContent = 'Runner readings unavailable'; header.className = 'warn'; } }
    if (window.neofandRunnersAvailable === null) window.neofandRunnersAvailable = false;
    const status = document.getElementById('runners-status'); if (status) status.textContent = 'Runner snapshot unavailable. Enable the host runner collector to populate this page.';
   }
   finally { clearTimeout(timer); pending = null; if (typeof applyVisibility === 'function') applyVisibility(); }
  })(); return pending;
 };
 document.addEventListener('DOMContentLoaded', () => window.neofandRunnersRefresh());
})();
