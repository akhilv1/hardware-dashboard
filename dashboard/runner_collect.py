"""GitHub Actions self-hosted runner utilisation for the dashboard.

Each run samples the runner containers on this host's Docker, and optionally on other
Docker hosts reached over SSH (for example VMs on this machine), keeps job and utilisation history in
SQLite next to the snapshot, and publishes an allowlisted JSON summary.

Sources, all local:
- Job start/finish times: the runner listener's log lines "Running job: <name>" and
  "Job <name> completed with result: <result>". Only those two shapes (plus the
  "Listening for Jobs" heartbeat) are parsed; every other log line is discarded
  unread and never stored or published.
- CPU and memory: cgroup v2 counters of the runner container and of the sidecar
  whose network namespace it joins (a Docker-in-Docker daemon), counted together.
- GPU: `nvidia-smi` compute processes whose cgroup belongs to a runner or sidecar.

Sources are set with NEOFAND_RUNNER_SOURCES, a comma-separated list of `local` (this
host's Docker socket, the default) and `ssh:<alias>` (an alias from the service
account's ~/.ssh/config, used with BatchMode and strict host-key checking). Over SSH
the collector runs only `docker ps/inspect/logs` and one fixed read-only probe of
cgroup counters, CPU count, memory size and GPU presence.

No GitHub API token is used, so queued jobs that never reached this host are not
visible. Missing readings stay null rather than becoming zero.
"""
import calendar
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time

SERVICE_PATTERN = re.compile(os.environ.get('NEOFAND_RUNNER_SERVICE_PATTERN', r'^(?:gh-|github-)?runner(?:[-_]?\d+)?$'))
MAX_RUNNERS = 64
SAMPLE_RETENTION_DAYS = 90
JOB_RETENTION_DAYS = 365
MAX_INTERVAL = 600  # A gap longer than this (host asleep, collector stopped) is not attributed.
RESULTS = ('Succeeded', 'Failed', 'Canceled', 'Cancelled', 'Abandoned', 'Skipped')
WINDOWS = {'24h': (86400, 900), '7d': (7 * 86400, 7200), '30d': (30 * 86400, 21600)}

PS_FORMAT = ('{"id":{{json .ID}},"name":{{json .Names}},"state":{{json .State}},'
             '"project":{{json (.Label "com.docker.compose.project")}},'
             '"service":{{json (.Label "com.docker.compose.service")}}}')
INSPECT_FORMAT = ('{"id":{{json .Id}},"name":{{json .Name}},"running":{{.State.Running}},'
                  '"started_at":{{json .State.StartedAt}},"network_mode":{{json .HostConfig.NetworkMode}},'
                  '"nano_cpus":{{.HostConfig.NanoCpus}},"cpu_quota":{{.HostConfig.CpuQuota}},'
                  '"cpu_period":{{.HostConfig.CpuPeriod}},"memory":{{.HostConfig.Memory}},'
                  '"privileged":{{.HostConfig.Privileged}},'
                  '"device_requests":{{if .HostConfig.DeviceRequests}}{{len .HostConfig.DeviceRequests}}{{else}}0{{end}},'
                  '"devices":{{if .HostConfig.Devices}}{{len .HostConfig.Devices}}{{else}}0{{end}}}')

LINE = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z (.*)$')
START = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\dZ: Running job: (.{1,400})$')
FINISH = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\dZ: Job (.{1,400}) completed with result: (\w{1,20})$')
LISTEN = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\dZ: Listening for Jobs$')
SCOPE = re.compile(r'(?:docker-|/docker/)([0-9a-f]{64})(?:\.scope)?')
SOURCE = re.compile(r'(?:local|ssh:[A-Za-z0-9][A-Za-z0-9._-]{0,62})')
CONTAINER_ID = re.compile(r'^[0-9a-f]{64}$')
SSH_OPTIONS = ('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=yes',
               '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2', '-o', 'ControlMaster=no',
               '-o', 'ControlPath=none', '-o', 'UpdateHostKeys=no', '-o', 'ClearAllForwardings=yes',
               '-o', 'ForwardAgent=no', '-o', 'IdentitiesOnly=yes', '-T')
RUN_BUDGET = 55  # Seconds for all SSH reads in one run; the unit's TimeoutStartSec is 75.
# Each remote source gets its own slice for discovery and for log reads, so one stalled host
# cannot use up the time of the others.
MAX_INT = 2**62
_deadline = [None]
_slices = {}


def plan_budget(source_list, start=None):
    """Give each remote source an equal slice of the run budget, per phase (discovery, logs)."""
    start = time.monotonic() if start is None else start
    remote = [s for s in source_list if s != 'local']
    _slices.clear()
    if not remote:
        _deadline[0] = None
        return
    part = RUN_BUDGET / 2 / len(remote)
    for phase, offset in (('discover', 0), ('logs', RUN_BUDGET / 2)):
        for i, source in enumerate(remote):
            _slices[(source, phase)] = start + offset + part * (i + 1)


def budget(source, phase):
    """Set the SSH deadline for this source and phase (no-op for local)."""
    if source != 'local':
        _deadline[0] = _slices.get((source, phase), _deadline[0])
# Fixed remote probe: cgroup v2 counters for the given container IDs, then host CPU count,
# memory size and whether an NVIDIA device exists. IDs are validated as 64 hex characters.
REMOTE_PROBE = (
    'for id in "$@"; do d=/sys/fs/cgroup/system.slice/docker-$id.scope; [ -d "$d" ] || d=/sys/fs/cgroup/docker/$id; '
    'c=$(sed -n "s/^usage_usec //p" "$d/cpu.stat" 2>/dev/null); m=$(cat "$d/memory.current" 2>/dev/null); '
    'echo "cg $id ${c:--} ${m:--}"; done; echo "cpus $(nproc)"; '
    'echo "mem $(sed -n "s/^MemTotal: *\\([0-9]*\\) kB/\\1/p" /proc/meminfo)"; '
    'if ls /dev/nvidia0 >/dev/null 2>&1; then echo "gpu yes"; else echo "gpu no"; fi')


# ---------------------------------------------------------------- host reads

def docker(*args, limit=4 * 1024 * 1024, raw=False):
    # Explicit local socket: never follow DOCKER_HOST/context to another machine.
    with tempfile.TemporaryFile() as output:
        subprocess.run(['docker', '--host', 'unix:///var/run/docker.sock', *args], stdout=output,
                       stderr=subprocess.STDOUT if args[:1] == ('logs',) else subprocess.DEVNULL,
                       timeout=20, check=True, env={**os.environ, 'DOCKER_CONFIG': '/nonexistent'})
        if output.tell() > limit:
            raise ValueError('Docker output exceeds size limit')
        output.seek(0)
        data = output.read()
        return data if raw else data.decode(errors='replace')


def sources(spec=None):
    """Configured Docker sources, in order, without duplicates; `local` when unset or invalid."""
    spec = os.environ.get('NEOFAND_RUNNER_SOURCES', 'local') if spec is None else spec
    found = []
    for item in (part.strip() for part in spec.split(',')):
        if item and SOURCE.fullmatch(item) and item not in found:
            found.append(item)
    return found or ['local']


def ssh(host, command, limit=4 * 1024 * 1024, timeout=20, raw=False):
    """Run one remote command; stop it as soon as it exceeds `limit` bytes or the run's time budget."""
    import selectors
    end = time.monotonic() + timeout
    if _deadline[0] is not None:
        end = min(end, _deadline[0])
    if end - time.monotonic() <= 0:
        raise subprocess.TimeoutExpired('ssh', 0)
    proc = subprocess.Popen(['ssh', *SSH_OPTIONS, host, '--', command], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    chunks, size = [], 0
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired('ssh', timeout)
                if not sel.select(left):
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise ValueError('SSH output exceeds size limit')
                chunks.append(chunk)
        code = proc.wait(timeout=max(0.1, end - time.monotonic()))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
    if code != 0:
        raise subprocess.CalledProcessError(code, 'ssh')
    data = b''.join(chunks)
    return data if raw else data.decode(errors='replace')


def source_docker(source, *args, limit=4 * 1024 * 1024, raw=False):
    if source == 'local':
        return docker(*args, limit=limit, raw=raw)
    command = shlex.join(['docker', *args]) + (' 2>&1' if args[:1] == ('logs',) else ' 2>/dev/null')
    return ssh(source[4:], command, limit=limit, raw=raw)


def bounded(value, lo=0, hi=MAX_INT):
    """An int within [lo, hi], else None (remote output is not trusted)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi else None


def clean_rows(text):
    """JSON objects from Docker's one-per-line output; anything malformed is dropped."""
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line) if line and len(line) < 65536 else None
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and isinstance(row.get('id'), str) and CONTAINER_ID.match(row['id']):
            rows.append({k: v for k, v in row.items() if isinstance(v, (str, int, bool)) or v is None})
    return rows


def as_text(value, default=None):
    return value[:200] if isinstance(value, str) else default


def remote_probe(source, ids):
    """({id: (cpu_usec, mem_bytes)}, cpus, mem_bytes, has_gpu) from one SSH call."""
    ids = [i for i in ids if CONTAINER_ID.match(i)]
    out = ssh(source[4:], shlex.join(['sh', '-c', REMOTE_PROBE, 'probe', *ids]), limit=1024 * 1024)
    counters, cpus, mem, has_gpu = {}, None, None, False
    for line in out.splitlines():
        parts = line.split()
        try:
            if parts[0] == 'cg' and len(parts) == 4 and CONTAINER_ID.match(parts[1]):
                counters[parts[1]] = tuple(None if v == '-' else bounded(int(v)) for v in parts[2:])
            elif parts[0] == 'cpus' and len(parts) == 2:
                cpus = bounded(int(parts[1]), 1, 4096)
            elif parts[0] == 'mem' and len(parts) == 2:
                mem = bounded(int(parts[1]) * 1024)
            elif parts[:2] == ['gpu', 'yes']:
                has_gpu = True
        except (IndexError, ValueError):
            continue
    return counters, cpus, mem, has_gpu


def cgroup_dir(container_id, root=Path('/sys/fs/cgroup')):
    for candidate in (root / 'system.slice' / f'docker-{container_id}.scope', root / 'docker' / container_id):
        if candidate.is_dir():
            return candidate
    return None


def read_cgroup(container_id, root=Path('/sys/fs/cgroup')):
    """Cumulative CPU microseconds and current memory, or None for each unreadable value."""
    path = cgroup_dir(container_id, root)
    cpu = memory = None
    if path:
        try:
            for line in (path / 'cpu.stat').read_text().splitlines():
                key, _, value = line.partition(' ')
                if key == 'usage_usec':
                    cpu = int(value)
        except (OSError, ValueError):
            cpu = None
        try:
            memory = int((path / 'memory.current').read_text().strip())
        except (OSError, ValueError):
            memory = None
    return cpu, memory


def gpu_processes(proc=Path('/proc')):
    """{container_id: bytes} of GPU memory held by processes in Docker cgroups; None if unreadable."""
    try:
        out = subprocess.run(['nvidia-smi', '--query-compute-apps=pid,used_memory', '--format=csv,noheader,nounits'],
                             capture_output=True, text=True, timeout=15, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    usage = {}
    for line in out.splitlines():
        try:
            pid, used = (int(part.strip()) for part in line.split(','))
            text = (proc / str(pid) / 'cgroup').read_text()
        except (OSError, ValueError):
            continue
        for match in SCOPE.finditer(text):
            usage[match.group(1)] = usage.get(match.group(1), 0) + used * 1024 * 1024
    return usage


def host_memory(meminfo=Path('/proc/meminfo')):
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith('MemTotal:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def cpu_limit(detail):
    if detail.get('nano_cpus'):
        return detail['nano_cpus'] / 1e9
    if detail.get('cpu_quota', 0) > 0 and detail.get('cpu_period', 0) > 0:
        return detail['cpu_quota'] / detail['cpu_period']
    return None


# ---------------------------------------------------------------- log parsing

def clean_name(text):
    text = re.sub(r'[\x00-\x1f\x7f]', ' ', text).strip()
    return text[:120] or 'Unnamed job'


def parse_logs(text, after_ns=0):
    """Allowlisted runner events newer than after_ns: (ns, kind, name, result)."""
    events = []
    # Bytes are decoded one line at a time, so a large log never exists as one decoded string.
    for raw in (io.BytesIO(text) if isinstance(text, bytes) else io.StringIO(text)):
        if isinstance(raw, bytes):
            raw = raw.decode(errors='replace')
        match = LINE.match(raw.rstrip('\n'))
        if not match:
            continue
        stamp, fraction, message = match.groups()
        seconds = calendar.timegm(time.strptime(stamp, '%Y-%m-%dT%H:%M:%S'))
        ns = int(seconds) * 10**9 + int((fraction or '0').ljust(9, '0'))
        if ns <= after_ns:
            continue
        message = message.rstrip('\r')
        if found := START.match(message):
            events.append((ns, 'start', clean_name(found.group(1)), None))
        elif found := FINISH.match(message):
            result = found.group(2) if found.group(2) in RESULTS else 'Other'
            events.append((ns, 'finish', clean_name(found.group(1)), 'Cancelled' if result == 'Canceled' else result))
        elif LISTEN.match(message):
            events.append((ns, 'listen', None, None))
    return events


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS containers(
  id TEXT PRIMARY KEY, runner TEXT NOT NULL, pool TEXT NOT NULL, sidecar_id TEXT,
  started_at TEXT, log_cursor_ns INTEGER NOT NULL DEFAULT 0, last_sample REAL,
  last_cpu_usec INTEGER, last_listen REAL, open_job INTEGER, source TEXT NOT NULL DEFAULT 'local');
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, runner TEXT NOT NULL, pool TEXT NOT NULL, container_id TEXT,
  name TEXT NOT NULL, started REAL NOT NULL, finished REAL, result TEXT,
  cpu_seconds REAL NOT NULL DEFAULT 0, cpu_covered REAL NOT NULL DEFAULT 0,
  peak_cores REAL, peak_mem_bytes INTEGER, gpu_peak_bytes INTEGER);
CREATE INDEX IF NOT EXISTS jobs_finished ON jobs(finished);
CREATE INDEX IF NOT EXISTS jobs_started ON jobs(started);
CREATE TABLE IF NOT EXISTS samples(
  ts REAL NOT NULL, pool TEXT NOT NULL, interval REAL NOT NULL, runners INTEGER NOT NULL,
  online INTEGER NOT NULL, busy_seconds REAL NOT NULL, cpu_core_seconds REAL,
  mem_bytes INTEGER, cpu_limit REAL, mem_limit INTEGER, gpu_bytes INTEGER,
  PRIMARY KEY(ts, pool));
"""


def open_db(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    if 'source' not in {row[1] for row in db.execute('PRAGMA table_info(containers)')}:
        db.execute("ALTER TABLE containers ADD COLUMN source TEXT NOT NULL DEFAULT 'local'")
    return db


# ---------------------------------------------------------------- collection

def inspected(d):
    """Typed fields from one `docker inspect` row."""
    return dict(id=d['id'], running=d.get('running') is True, started_at=as_text(d.get('started_at')),
                network_mode=as_text(d.get('network_mode'), ''),
                nano_cpus=bounded(d.get('nano_cpus')) or 0, cpu_quota=bounded(d.get('cpu_quota')) or 0,
                cpu_period=bounded(d.get('cpu_period')) or 0, memory=bounded(d.get('memory')) or 0,
                privileged=d.get('privileged') is True, device_requests=bounded(d.get('device_requests')) or 0,
                devices=bounded(d.get('devices')) or 0)


def discover(source='local'):
    rows, seen = [], set()
    for row in clean_rows(source_docker(source, 'ps', '--all', '--no-trunc', '--format', PS_FORMAT)):
        if row['id'] not in seen:
            seen.add(row['id'])
            rows.append(dict(id=row['id'], name=as_text(row.get('name'), ''), project=as_text(row.get('project')),
                             service=as_text(row.get('service'))))
    runners = [r for r in rows if SERVICE_PATTERN.match(r.get('service') or '') or
               (not r.get('service') and SERVICE_PATTERN.match(r.get('name') or ''))][:MAX_RUNNERS]
    ids = [r['id'] for r in runners]
    details = {d['id']: inspected(d) for d in clean_rows(source_docker(source, 'inspect', '--format', INSPECT_FORMAT, *ids))} if ids else {}
    sidecars = {}
    for d in details.values():
        mode = d.get('network_mode') or ''
        if mode.startswith('container:'):
            sidecars[d['id']] = mode.split(':', 1)[1]
    sidecar_ids = sorted({s for s in sidecars.values() if re.fullmatch('[0-9a-f]{64}', s)})
    sidecar_details = {d['id']: inspected(d) for d in clean_rows(source_docker(source, 'inspect', '--format', INSPECT_FORMAT, *sidecar_ids))} if sidecar_ids else {}
    found = []
    for r in runners:
        d = details.get(r['id'])
        if not d:
            continue
        pool = r.get('project') or 'standalone'
        service = r.get('service') or r.get('name')
        side = sidecar_details.get(sidecars.get(r['id']))
        limits = [cpu_limit(d)] + ([cpu_limit(side)] if side else [])
        mems = [d.get('memory') or None] + ([side.get('memory') or None] if side else [])
        gpu_access = 'devices' if (d.get('device_requests') or (side or {}).get('device_requests')) else \
            'privileged' if (d.get('privileged') or (side or {}).get('privileged')) else 'none'
        found.append(dict(id=r['id'], source=source, key=f'{pool}/{service}', runner=str(service)[:80], pool=str(pool)[:80],
                          running=bool(d.get('running')), started_at=d.get('started_at'),
                          sidecar_id=side['id'] if side else None,
                          cpu_limit=sum(limits) if all(x is not None for x in limits) else None,
                          mem_limit=sum(mems) if all(mems) else None, gpu_access=gpu_access))
    return found


def overlap(start, end, lo, hi):
    return max(0.0, min(end, hi) - max(start, lo))


CAPACITY = {}


def collect(db, now=None, cgroup_root=Path('/sys/fs/cgroup'), source_list=None):
    now = now or time.time()
    warnings = []
    source_list = source_list or sources()
    runners, failed, counters, cpus, mems, no_gpu = [], set(), {}, [], [], set()
    plan_budget(source_list)
    known_ids = {row[0] for row in db.execute('SELECT id FROM containers')}
    for source in source_list:
        budget(source, 'discover')
        try:
            found = discover(source)
            if source == 'local':
                cpus.append(os.cpu_count())
                mems.append(host_memory())
            else:
                ids = [i for r in found for i in (r['id'], r['sidecar_id']) if i]
                probe, host_cpus, host_mem, has_gpu = remote_probe(source, ids)
                counters.update(probe)
                cpus.append(host_cpus)
                mems.append(host_mem)
                if not has_gpu:
                    no_gpu.add(source)
            runners += found
        except Exception:
            if len(source_list) == 1:
                raise
            failed.add(source)
            warnings.append('Runners on one Docker host could not be read; its readings are missing for now.')
    if failed and len(failed) == len(source_list):
        raise OSError('No runner source could be read')
    # The same runner name in the same pool on two hosts (e.g. after a move): keep the running one.
    # An ID claimed by two sources belongs to the one listed first in NEOFAND_RUNNER_SOURCES.
    first_by_id = {}
    for r in runners:
        first_by_id.setdefault(r['id'], r)
    runners = [r for r in runners if first_by_id[r['id']] is r]
    # Prefer the running copy, then the copy already tracked, then the most recently started.
    runners.sort(key=lambda r: (r['running'], r['id'] in known_ids, r['started_at'] or ''), reverse=True)
    unique, ids_seen = {}, set()
    for r in runners:
        if r['id'] not in ids_seen:
            ids_seen.add(r['id'])
            unique.setdefault((r['runner'], r['pool']), r)
    runners = list(unique.values())
    for r in runners:
        if r['source'] in no_gpu:
            r['gpu_access'] = 'none'
    # Capacity is unknown, not smaller, while any host is unreadable.
    CAPACITY.update(cpus=sum(cpus) if cpus and all(cpus) and not failed else None,
                    memory=sum(mems) if mems and all(mems) and not failed else None,
                    label='local-docker' if source_list == ['local'] else 'docker')
    gpu = gpu_processes() if 'local' in source_list else {}
    known = {row['id']: dict(row) for row in db.execute('SELECT * FROM containers')}
    by_key = {}
    for row in known.values():
        by_key.setdefault(row['runner'] + '\0' + row['pool'], []).append(row)
    live = []
    for r in runners:
        state = known.get(r['id'])
        # A recreated container replaces the previous one for the same runner: close its open job.
        for old in by_key.get(r['runner'] + '\0' + r['pool'], []):
            if old['id'] != r['id'] and old.get('source', 'local') not in failed:
                if old['open_job']:
                    db.execute("UPDATE jobs SET finished=?, result='Interrupted' WHERE id=? AND finished IS NULL",
                               (old['last_sample'] or now, old['open_job']))
                db.execute('DELETE FROM containers WHERE id=?', (old['id'],))
        if state and state['started_at'] != r['started_at'] and state['open_job']:
            # Restarted in place: the job it was running cannot have completed normally.
            db.execute("UPDATE jobs SET finished=?, result='Interrupted' WHERE id=? AND finished IS NULL",
                       (state['last_sample'] or now, state['open_job']))
            state['open_job'] = None
            state['last_cpu_usec'] = None
        if not state:
            state = dict(id=r['id'], runner=r['runner'], pool=r['pool'], log_cursor_ns=0, last_sample=None,
                         last_cpu_usec=None, last_listen=None, open_job=None)
            db.execute('INSERT INTO containers(id, runner, pool, started_at, source) VALUES (?,?,?,?,?)',
                       (r['id'], r['runner'], r['pool'], r['started_at'], r['source']))
        r['state'] = state
        live.append(r)
    # Containers on a host that could not be read this time are not gone; keep their state.
    gone = {cid for cid in set(known) - {r['id'] for r in runners} if known[cid].get('source', 'local') not in failed}
    for cid in gone:
        if known[cid]['open_job']:
            db.execute("UPDATE jobs SET finished=?, result='Interrupted' WHERE id=? AND finished IS NULL",
                       (known[cid]['last_sample'] or now, known[cid]['open_job']))
        db.execute('DELETE FROM containers WHERE id=?', (cid,))

    # Read logs host by host in the configured order, matching the per-host time slices.
    order = {source: i for i, source in enumerate(source_list)}
    live.sort(key=lambda r: order.get(r['source'], len(order)))
    pools = {}
    for r in live:
        state = r['state']
        cursor = state['log_cursor_ns'] or 0
        events = []
        try:
            # First sight backfills at most the summary horizon; later runs read only new lines.
            start_ns = cursor or int((now - 31 * 86400) * 1e9)
            since = ['--since', f'{start_ns // 10**9}.{start_ns % 10**9:09d}']
            budget(r['source'], 'logs')
            events = parse_logs(source_docker(r['source'], 'logs', '--timestamps', *since, r['id'], limit=16 * 1024 * 1024, raw=True), cursor)
        except Exception:
            warnings.append('Some runner logs could not be read; job timing may be incomplete.')
        if r['source'] == 'local':
            read = lambda ident: read_cgroup(ident, cgroup_root)
        else:
            read = lambda ident: counters.get(ident, (None, None))
        cpu_runner, mem_runner = read(r['id']) if r['running'] else (None, None)
        cpu_side, mem_side = read(r['sidecar_id']) if r['sidecar_id'] and r['running'] else (None, None) if r['sidecar_id'] else (0, 0)
        cpu_usec = cpu_runner + cpu_side if cpu_runner is not None and cpu_side is not None else None
        mem_now = mem_runner + mem_side if mem_runner is not None and mem_side is not None else None
        gpu_now = None if gpu is None else gpu.get(r['id'], 0) + (gpu.get(r['sidecar_id'], 0) if r['sidecar_id'] else 0)
        prev = state['last_sample']
        interval = now - prev if prev and 0 < now - prev <= MAX_INTERVAL else None
        lo = prev if interval else now

        # Replay job events. Jobs opened or closed here keep exact log timestamps.
        touched = {}
        open_job = state['open_job']
        if open_job:
            row = db.execute('SELECT id, started FROM jobs WHERE id=?', (open_job,)).fetchone()
            touched[open_job] = [row['started'] if row else lo, now] if row else None
            if not row:
                open_job = None
        for ns, kind, name, result in events:
            ts = ns / 1e9
            if kind == 'listen':
                state['last_listen'] = max(state['last_listen'] or 0, ts)
            elif kind == 'start':
                if open_job:
                    db.execute("UPDATE jobs SET finished=?, result='Unknown' WHERE id=?", (ts, open_job))
                    if touched.get(open_job):
                        touched[open_job][1] = ts
                open_job = db.execute('INSERT INTO jobs(runner, pool, container_id, name, started) VALUES (?,?,?,?,?)',
                                      (r['runner'], r['pool'], r['id'], name, ts)).lastrowid
                touched[open_job] = [ts, now]
            elif kind == 'finish' and open_job:
                db.execute('UPDATE jobs SET finished=?, result=? WHERE id=?', (ts, result, open_job))
                if touched.get(open_job):
                    touched[open_job][1] = ts
                open_job = None
            state['log_cursor_ns'] = max(state['log_cursor_ns'] or 0, ns)
        if not r['running'] and open_job:
            db.execute("UPDATE jobs SET finished=?, result='Interrupted' WHERE id=?", (prev or now, open_job))
            open_job = None

        # Attribute this interval's CPU to the jobs that ran in it (idle runners use ~none).
        busy = 0.0
        delta = None
        if interval and cpu_usec is not None and state['last_cpu_usec'] is not None and cpu_usec >= state['last_cpu_usec']:
            delta = (cpu_usec - state['last_cpu_usec']) / 1e6
        shares = {}
        for job_id, span in touched.items():
            if span:
                part = overlap(span[0], span[1], lo, now) if interval else 0.0
                if part > 0:
                    shares[job_id] = part
                    busy += part
        for job_id, part in shares.items():
            if delta is not None and busy > 0:
                cores = delta / busy
                if r['cpu_limit']:
                    cores = min(cores, r['cpu_limit'])
                db.execute('UPDATE jobs SET cpu_seconds=cpu_seconds+?, cpu_covered=cpu_covered+?, '
                           'peak_cores=MAX(COALESCE(peak_cores,0),?) WHERE id=?',
                           (delta * part / busy, part, cores, job_id))
            if mem_now is not None:
                db.execute('UPDATE jobs SET peak_mem_bytes=MAX(COALESCE(peak_mem_bytes,0),?) WHERE id=?', (mem_now, job_id))
            if gpu_now is not None:
                db.execute('UPDATE jobs SET gpu_peak_bytes=MAX(COALESCE(gpu_peak_bytes,0),?) WHERE id=?', (gpu_now, job_id))

        state.update(open_job=open_job, last_sample=now, last_cpu_usec=cpu_usec)
        db.execute('UPDATE containers SET started_at=?, sidecar_id=?, log_cursor_ns=?, last_sample=?, last_cpu_usec=?, '
                   'last_listen=?, open_job=? WHERE id=?',
                   (r['started_at'], r['sidecar_id'], state['log_cursor_ns'], now, cpu_usec, state['last_listen'], open_job, r['id']))
        r.update(busy_job=open_job, cpu_cores=delta / interval if delta is not None and interval else None,
                 mem_bytes=mem_now, gpu_bytes=gpu_now, last_listen=state['last_listen'])

        pool = pools.setdefault(r['pool'], dict(runners=0, online=0, busy=0.0, cpu=0.0, cpu_ok=True, mem=0, mem_ok=True,
                                                cpu_limit=0.0, cpu_limit_ok=True, mem_limit=0, mem_limit_ok=True,
                                                gpu=0, gpu_ok=gpu is not None, interval=interval))
        pool['runners'] += 1
        pool['online'] += 1 if r['running'] else 0
        pool['busy'] += busy
        if r['running']:
            if delta is None:
                pool['cpu_ok'] = False
            else:
                pool['cpu'] += delta
            if mem_now is None:
                pool['mem_ok'] = False
            else:
                pool['mem'] += mem_now
            pool['gpu'] += gpu_now or 0
        pool['interval'] = pool['interval'] or interval
        if r['cpu_limit'] is None:
            pool['cpu_limit_ok'] = False
        else:
            pool['cpu_limit'] += r['cpu_limit']
        if r['mem_limit'] is None:
            pool['mem_limit_ok'] = False
        else:
            pool['mem_limit'] += r['mem_limit']

    for name, p in pools.items():
        if p['interval']:
            db.execute('INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (now, name, p['interval'], p['runners'], p['online'], p['busy'],
                        p['cpu'] if p['cpu_ok'] else None, p['mem'] if p['mem_ok'] else None,
                        p['cpu_limit'] if p['cpu_limit_ok'] else None, p['mem_limit'] if p['mem_limit_ok'] else None,
                        p['gpu'] if p['gpu_ok'] else None))
    db.execute('DELETE FROM samples WHERE ts < ?', (now - SAMPLE_RETENTION_DAYS * 86400,))
    db.execute('DELETE FROM jobs WHERE COALESCE(finished, started) < ? AND finished IS NOT NULL', (now - JOB_RETENTION_DAYS * 86400,))
    db.commit()
    return live, gpu, warnings


# ---------------------------------------------------------------- summary

def percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def concurrency(spans, lo, hi):
    """Peak concurrent jobs, when it first happened, and seconds spent at each level."""
    edges = []
    for start, end in spans:
        start, end = max(start, lo), min(end, hi)
        if end > start:
            edges += [(start, 1), (end, -1)]
    edges.sort(key=lambda e: (e[0], e[1]))
    level = peak = 0
    peak_at = None
    at_level = {}
    last = lo
    for ts, step in edges:
        at_level[level] = at_level.get(level, 0) + ts - last
        last = ts
        level += step
        if level > peak:
            peak, peak_at = level, ts
    at_level[level] = at_level.get(level, 0) + hi - last
    return peak, peak_at, at_level


def saturated_spans(spans, lo, hi, cap):
    """Intervals where at least `cap` jobs overlap (every runner in the pool busy)."""
    if not cap:
        return []
    edges = sorted([(max(a, lo), 1) for a, b in spans if min(b, hi) > max(a, lo)] +
                   [(min(b, hi), -1) for a, b in spans if min(b, hi) > max(a, lo)], key=lambda e: (e[0], e[1]))
    level, opened, out = 0, None, []
    for ts, step in edges:
        level += step
        if level >= cap and opened is None:
            opened = ts
        elif level < cap and opened is not None:
            out.append((opened, ts))
            opened = None
    if opened is not None:
        out.append((opened, hi))
    return out


def union_seconds(intervals):
    total, end = 0.0, None
    for a, b in sorted(intervals):
        if end is None or a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


def summarise(db, live, gpu, warnings, now=None):
    now = now or time.time()
    first = db.execute('SELECT MIN(ts - interval) FROM samples').fetchone()[0]
    # Job timing is known from log history before sampling began; capacity and CPU are not.
    earliest_job = db.execute('SELECT MIN(started) FROM jobs').fetchone()[0]
    known_from = min(x for x in (first, earliest_job, now) if x is not None)
    pools = sorted({r['pool'] for r in live})
    capacity = {p: sum(1 for r in live if r['pool'] == p) for p in pools}
    all_jobs = [dict(row) for row in db.execute('SELECT * FROM jobs WHERE COALESCE(finished, ?) >= ?', (now, now - 31 * 86400))]
    samples = [dict(row) for row in db.execute('SELECT * FROM samples WHERE ts >= ?', (now - 31 * 86400,))]

    def span(job):
        return job['started'], job['finished'] if job['finished'] is not None else now

    windows = {}
    for label, (length, bucket) in WINDOWS.items():
        lo = now - length
        covered_from = max(lo, first) if first else None
        out = {}
        pool_saturation = {}
        for pool in pools:
            spans = [span(j) for j in all_jobs if j['pool'] == pool and span(j)[1] > lo]
            pool_saturation[pool] = saturated_spans(spans, lo, now, capacity.get(pool, 0))
        for pool in pools + ['all']:
            jobs = [j for j in all_jobs if pool == 'all' or j['pool'] == pool]
            rows = [s for s in samples if s['ts'] > lo and (pool == 'all' or s['pool'] == pool)]
            done = [j for j in jobs if j['finished'] is not None and j['finished'] >= lo]
            spans = [span(j) for j in jobs if span(j)[1] > lo]
            cap = sum(capacity.values()) if pool == 'all' else capacity.get(pool, 0)
            peak, peak_at, levels = concurrency(spans, lo, now)
            # Utilisation needs a capacity measurement, so it covers only the sampled part of the window.
            online_seconds = sum(s['online'] * s['interval'] for s in rows)
            busy_seconds = sum(overlap(a, b, covered_from, now) for a, b in spans) if covered_from else 0
            by_ts = {}
            for s in rows:
                slot = by_ts.setdefault(s['ts'], [0.0, 0.0, 0, True, True, 0, True])
                slot[1] = s['interval']
                if s['cpu_core_seconds'] is None:
                    slot[3] = False
                else:
                    slot[0] += s['cpu_core_seconds']
                if s['mem_bytes'] is None:
                    slot[4] = False
                else:
                    slot[2] += s['mem_bytes']
                if s['gpu_bytes'] is None:
                    slot[6] = False
                else:
                    slot[5] += s['gpu_bytes']
            cpu_rates = [(ts, v[0] / v[1]) for ts, v in by_ts.items() if v[3] and v[1]]
            mem_values = [(ts, v[2]) for ts, v in by_ts.items() if v[4]]
            gpu_values = [v[5] for v in by_ts.values() if v[6]]
            cpu_seconds = sum(v[0] for v in by_ts.values() if v[3])
            cpu_time = sum(v[1] for v in by_ts.values() if v[3])
            peak_cpu = max(cpu_rates, key=lambda x: x[1], default=(None, None))
            peak_mem = max(mem_values, key=lambda x: x[1], default=(None, None))
            durations = [j['finished'] - j['started'] for j in done]
            results = {}
            for j in done:
                results[j['result'] or 'Other'] = results.get(j['result'] or 'Other', 0) + 1
            # Timeline buckets for the charts.
            timeline = []
            start = lo - (lo % bucket)
            while start < now:
                end = min(start + bucket, now)
                inside = [(ts, v) for ts, v in by_ts.items() if start < ts <= end]
                b_peak, _, _ = concurrency(spans, start, end)
                b_cpu = [v[0] / v[1] for _, v in inside if v[3] and v[1]]
                b_cpu_sec = sum(v[0] for _, v in inside if v[3])
                b_cpu_time = sum(v[1] for _, v in inside if v[3])
                b_mem = [v[2] for _, v in inside if v[4]]
                measured = end > known_from
                timeline.append(dict(
                    t=round(start), busy_avg=round(sum(overlap(a, b, start, end) for a, b in spans) / (end - start), 3) if measured else None,
                    busy_max=b_peak if measured else None,
                    cpu_avg=round(b_cpu_sec / b_cpu_time, 3) if b_cpu_time else None,
                    cpu_max=round(max(b_cpu), 3) if b_cpu else None,
                    mem_max=max(b_mem) if b_mem else None,
                    jobs=sum(1 for a, _ in spans if start <= a < end)))
                start += bucket
            types = {}
            for j in done:
                t = types.setdefault((j['pool'], j['name']), dict(pool=j['pool'], name=j['name'], runs=0, failed=0, durations=[],
                                                                  cpu_seconds=0.0, covered=0.0, peak_cores=None, peak_mem_bytes=None))
                t['runs'] += 1
                t['failed'] += 1 if j['result'] == 'Failed' else 0
                t['durations'].append(j['finished'] - j['started'])
                t['cpu_seconds'] += j['cpu_seconds']
                t['covered'] += j['cpu_covered']
                if j['peak_cores'] is not None:
                    t['peak_cores'] = max(t['peak_cores'] or 0, j['peak_cores'])
                if j['peak_mem_bytes'] is not None:
                    t['peak_mem_bytes'] = max(t['peak_mem_bytes'] or 0, j['peak_mem_bytes'])
            job_types = sorted((dict(pool=t['pool'], name=t['name'], runs=t['runs'], failed=t['failed'],
                                     p50_seconds=percentile(t['durations'], .5), p95_seconds=percentile(t['durations'], .95),
                                     cpu_seconds=round(t['cpu_seconds'], 1) if t['covered'] else None,
                                     avg_cores=round(t['cpu_seconds'] / t['covered'], 2) if t['covered'] else None,
                                     peak_cores=t['peak_cores'], peak_mem_bytes=t['peak_mem_bytes'])
                                for t in types.values()), key=lambda t: (-(t['cpu_seconds'] or 0), -t['runs']))[:25]
            out[pool] = dict(
                runners=cap, jobs=len(done), running=sum(1 for j in jobs if j['finished'] is None), results=results,
                utilization_pct=round(busy_seconds / online_seconds * 100, 2) if online_seconds else None,
                coverage_seconds=round(now - covered_from) if covered_from else 0,
                peak_concurrent=peak, peak_concurrent_at=peak_at,
                # For all pools together: time during which any one pool had every runner busy.
                saturated_seconds=round(union_seconds([i for v in pool_saturation.values() for i in v]) if pool == 'all'
                                        else sum(v for k, v in levels.items() if cap and k >= cap)),
                saturated_by_pool={p: round(union_seconds(v)) for p, v in pool_saturation.items()} if pool == 'all' else None,
                cpu_avg_cores=round(cpu_seconds / cpu_time, 3) if cpu_time else None,
                cpu_peak_cores=round(peak_cpu[1], 3) if peak_cpu[1] is not None else None, cpu_peak_at=peak_cpu[0],
                mem_peak_bytes=peak_mem[1], mem_peak_at=peak_mem[0],
                gpu_peak_bytes=max(gpu_values) if gpu_values else None,
                duration_p50_seconds=percentile(durations, .5), duration_p95_seconds=percentile(durations, .95),
                bucket_seconds=bucket, timeline=timeline, job_types=job_types)
        windows[label] = out

    def runner_window(r, length):
        lo = now - length
        mine = [span(j) for j in all_jobs if j['runner'] == r['runner'] and j['pool'] == r['pool'] and span(j)[1] > lo]
        covered_from = max(lo, first) if first else None
        busy = sum(overlap(a, b, covered_from, now) for a, b in mine) if covered_from else 0
        done = sum(1 for j in all_jobs if j['runner'] == r['runner'] and j['pool'] == r['pool'] and j['finished'] is not None and j['finished'] >= lo)
        return dict(jobs=done, busy_pct=round(busy / (now - covered_from) * 100, 2) if covered_from and now > covered_from else None)

    jobs_by_id = {j['id']: j for j in all_jobs}
    runner_rows = []
    for r in sorted(live, key=lambda r: (r['pool'], [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', r['runner'])])):
        job = jobs_by_id.get(r['busy_job'])
        runner_rows.append(dict(
            runner=r['runner'], pool=r['pool'], state='running' if r['running'] else 'stopped',
            busy=bool(job), job=job['name'] if job else None, job_started=job['started'] if job else None,
            cpu_cores=round(r['cpu_cores'], 3) if r['cpu_cores'] is not None else None, mem_bytes=r['mem_bytes'],
            cpu_limit=r['cpu_limit'], mem_limit=r['mem_limit'], gpu_access=r['gpu_access'], gpu_bytes=r['gpu_bytes'],
            sidecar=bool(r['sidecar_id']), last_listen=r['last_listen'],
            windows={label: runner_window(r, length) for label, (length, _) in WINDOWS.items()}))
    recent = [dict(runner=j['runner'], pool=j['pool'], name=j['name'], started=j['started'], finished=j['finished'],
                   result=j['result'] if j['finished'] is not None else 'Running',
                   duration_seconds=(j['finished'] or now) - j['started'],
                   cpu_seconds=round(j['cpu_seconds'], 1) if j['cpu_covered'] else None,
                   avg_cores=round(j['cpu_seconds'] / j['cpu_covered'], 2) if j['cpu_covered'] else None,
                   peak_cores=j['peak_cores'], peak_mem_bytes=j['peak_mem_bytes'], gpu_peak_bytes=j['gpu_peak_bytes'])
              for j in sorted(all_jobs, key=lambda j: j['started'], reverse=True)[:40]]
    return dict(timestamp=now, status='ok', source=CAPACITY.get('label', 'local-docker'), history_since=first,
                host_cpus=CAPACITY.get('cpus', os.cpu_count()), host_memory_bytes=CAPACITY.get('memory', host_memory()),
                gpu=dict(status='ok' if gpu is not None else 'unavailable',
                         runner_access=sorted({r['gpu_access'] for r in live})),
                pools=pools, runners=runner_rows, windows=windows, recent_jobs=recent,
                warnings=sorted(set(warnings)))


# ---------------------------------------------------------------- output

def trusted_parent(path):
    parent = Path(path).parent
    st = parent.stat()
    if parent.is_symlink() or st.st_uid != os.geteuid() or st.st_mode & 0o022 or Path(path).is_symlink():
        raise PermissionError('Untrusted output path')
    return parent


def write_snapshot(path, data):
    path = Path(path)
    parent = trusted_parent(path)
    fd, temp = tempfile.mkstemp(prefix='.runners-', dir=parent)
    try:
        with os.fdopen(fd, 'w') as out:
            os.fchmod(out.fileno(), 0o644)
            json.dump(data, out, allow_nan=False, separators=(',', ':'))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(path):
    path = Path(path)
    database = path.with_suffix('.sqlite')
    try:
        trusted_parent(database)
        db = open_db(database)
        os.chmod(database, 0o600)
        try:
            live, gpu, warnings = collect(db)
            data = summarise(db, live, gpu, warnings)
        finally:
            db.close()
    except Exception:  # Any failure: keep the last snapshot, marked stale.
        # Keep the last useful summary, without exposing raw command or database errors.
        try:
            if path.is_symlink():
                raise ValueError('Symlink snapshot')
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = dict(timestamp=0, runners=[], pools=[], windows={})
        data.update(status='unavailable', attempted_at=time.time(),
                    warnings=['Runner collection failed; any retained readings may be stale.'])
    write_snapshot(path, data)


if __name__ == '__main__':
    main(sys.argv[1])
