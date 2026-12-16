import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import runner_collect as rc

T0 = 1_800_000_000  # Synthetic epoch for every test.
REAL_GPU_PROCESSES = rc.gpu_processes


def stamp(ts):
    import time
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ts)) + '.000000000Z'


def line(ts, message):
    import time
    return f"{stamp(ts)} {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(ts))}Z: {message}"


class FakeHost:
    """Stands in for Docker, cgroups and nvidia-smi."""

    def __init__(self, cgroup_root):
        self.root = Path(cgroup_root)
        self.runners = {}  # id -> dict(service, project, started_at, running, sidecar, log lines)
        self.gpu = {}

    def add(self, cid, service='runner-1', project='ci-pool', sidecar=None, cpus=2.0):
        self.runners[cid] = dict(service=service, project=project, started_at='2027-01-15T00:00:00Z', running=True,
                                 sidecar=sidecar, logs=[], cpus=cpus)
        for ident in filter(None, (cid, sidecar)):
            (self.root / 'system.slice' / f'docker-{ident}.scope').mkdir(parents=True, exist_ok=True)
            self.cpu(ident, 0, 0)

    def cpu(self, ident, usec, memory):
        path = self.root / 'system.slice' / f'docker-{ident}.scope'
        (path / 'cpu.stat').write_text(f'usage_usec {usec}\nuser_usec {usec}\nsystem_usec 0\n')
        (path / 'memory.current').write_text(f'{memory}\n')

    def docker(self, *args, limit=None, raw=False):
        if raw:
            return self.docker(*args, limit=limit).encode()
        if args[0] == 'ps':
            rows = [dict(id=cid, name=f"{r['project']}-{r['service']}-1", state='running' if r['running'] else 'exited',
                         project=r['project'], service=r['service']) for cid, r in self.runners.items()]
            rows.append(dict(id='f' * 64, name='unrelated-db', state='running', project='app', service='postgres'))
            return '\n'.join(json.dumps(r) for r in rows)
        if args[0] == 'inspect':
            out = []
            for ident in args[3:]:
                r = self.runners.get(ident)
                if r:
                    out.append(dict(id=ident, name='/x', running=r['running'], started_at=r['started_at'],
                                    network_mode=f"container:{r['sidecar']}" if r['sidecar'] else 'bridge',
                                    nano_cpus=int(r['cpus'] * 1e9), cpu_quota=0, cpu_period=0, memory=2**30,
                                    privileged=False, device_requests=0, devices=0))
                else:
                    out.append(dict(id=ident, name='/dind', running=True, started_at='x', network_mode='default',
                                    nano_cpus=int(2e9), cpu_quota=0, cpu_period=0, memory=2**30,
                                    privileged=True, device_requests=0, devices=0))
            return '\n'.join(json.dumps(o) for o in out)
        if args[0] == 'logs':
            return '\n'.join(self.runners[args[-1]]['logs'])
        raise AssertionError(args)


class RunnerCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = FakeHost(Path(self.tmp.name) / 'cg')
        self.db = rc.open_db(':memory:')
        patches = [patch('runner_collect.docker', self.host.docker),
                   patch('runner_collect.gpu_processes', lambda: dict(self.host.gpu))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_at(self, now):
        live, gpu, warnings = rc.collect(self.db, now=now, cgroup_root=self.host.root)
        return rc.summarise(self.db, live, gpu, warnings, now=now)

    def test_log_allowlist_discards_everything_else(self):
        text = '\n'.join([
            line(T0, 'Running job: build'),
            line(T0 + 1, 'export AWS_SECRET_ACCESS_KEY=hunter2'),
            stamp(T0 + 2) + ' token ghp_abcdefghijklmnopqrstuvwxyz0123456789',
            line(T0 + 3, 'Job build completed with result: Succeeded'),
            line(T0 + 4, 'Listening for Jobs'),
            line(T0 + 5, 'Job weird completed with result: Exploded'),
        ])
        events = rc.parse_logs(text)
        self.assertEqual([e[1] for e in events], ['start', 'finish', 'listen', 'finish'])
        self.assertEqual(events[3][3], 'Other')
        self.assertNotIn('hunter2', json.dumps(events))
        self.assertNotIn('ghp_', json.dumps(events))
        self.assertEqual(rc.parse_logs(text, after_ns=events[1][0]), events[2:])
        self.assertEqual(rc.clean_name('a\x1b[31mb' + 'x' * 300)[:5], 'a [31')
        self.assertLessEqual(len(rc.clean_name('x' * 300)), 120)

    def test_job_cpu_memory_and_utilisation(self):
        a, side = 'a' * 64, 'b' * 64
        self.host.add(a, sidecar=side)
        self.run_at(T0)  # First sample: baseline only.
        self.host.runners[a]['logs'] = [line(T0 + 10, 'Running job: unit tests')]
        self.host.cpu(a, 20_000_000, 300 * 2**20)
        self.host.cpu(side, 10_000_000, 200 * 2**20)
        d = self.run_at(T0 + 30)
        job = self.db.execute('SELECT * FROM jobs').fetchone()
        self.assertIsNone(job['finished'])
        self.assertAlmostEqual(job['cpu_seconds'], 30.0)  # runner + sidecar, all in the busy 20 s
        self.assertAlmostEqual(job['peak_cores'], 1.5)
        self.assertEqual(job['peak_mem_bytes'], 500 * 2**20)
        self.assertTrue(d['runners'][0]['busy'])
        self.assertEqual(d['runners'][0]['job'], 'unit tests')
        self.host.runners[a]['logs'].append(line(T0 + 45, 'Job unit tests completed with result: Failed'))
        self.host.cpu(a, 26_000_000, 300 * 2**20)
        self.host.cpu(side, 10_000_000, 200 * 2**20)
        d = self.run_at(T0 + 60)
        job = self.db.execute('SELECT * FROM jobs').fetchone()
        self.assertEqual((job['finished'], job['result']), (T0 + 45, 'Failed'))
        self.assertAlmostEqual(job['cpu_seconds'], 36.0)
        w = d['windows']['24h']['all']
        self.assertEqual((w['jobs'], w['results'], w['peak_concurrent']), (1, {'Failed': 1}, 1))
        self.assertAlmostEqual(w['utilization_pct'], 35 / 60 * 100, places=1)
        self.assertEqual(w['gpu_peak_bytes'], 0)
        self.assertEqual(d['recent_jobs'][0]['result'], 'Failed')
        self.assertEqual(w['job_types'][0]['runs'], 1)

    def test_peak_concurrency_and_saturation(self):
        peak, at, levels = rc.concurrency([(0, 10), (5, 15), (5, 8)], 0, 20)
        self.assertEqual((peak, at), (3, 5))
        self.assertEqual(levels, {1: 10, 3: 3, 2: 2, 0: 5})  # 0-5 one, 5-8 three, 8-10 two, 10-15 one, 15-20 none
        self.assertEqual(sum(levels.values()), 20)
        a, b = 'a' * 64, 'c' * 64
        self.host.add(a, service='runner-1')
        self.host.add(b, service='runner-2')
        self.host.runners[a]['logs'] = [line(T0 - 100, 'Running job: x'), line(T0 - 40, 'Job x completed with result: Succeeded')]
        self.host.runners[b]['logs'] = [line(T0 - 70, 'Running job: y'), line(T0 - 10, 'Job y completed with result: Cancelled')]
        d = self.run_at(T0)  # Backfilled from logs on first sight.
        w = d['windows']['24h']['ci-pool']
        self.assertEqual((w['peak_concurrent'], w['saturated_seconds'], w['jobs']), (2, 30, 2))
        self.assertIsNone(w['utilization_pct'])  # No capacity sample yet: unknown, not 0%.
        self.assertIsNone(d['recent_jobs'][0]['cpu_seconds'])

    def test_saturation_is_per_pool_and_unioned_for_all(self):
        self.assertEqual(rc.saturated_spans([(0, 10), (5, 15)], 0, 20, 2), [(5, 10)])
        self.assertEqual(rc.saturated_spans([(0, 10)], 0, 20, 0), [])
        self.assertEqual(rc.union_seconds([(0, 10), (5, 12), (20, 25)]), 17)
        a, b, c = 'a' * 64, 'c' * 64, 'd' * 64
        self.host.add(a, service='runner-1', project='pool-a')
        self.host.add(b, service='runner-2', project='pool-a')
        self.host.add(c, service='runner-1', project='pool-b')
        self.host.runners[a]['logs'] = [line(T0 - 100, 'Running job: x'), line(T0 - 40, 'Job x completed with result: Succeeded')]
        self.host.runners[b]['logs'] = [line(T0 - 70, 'Running job: y'), line(T0 - 10, 'Job y completed with result: Succeeded')]
        self.host.runners[c]['logs'] = [line(T0 - 50, 'Running job: z'), line(T0 - 20, 'Job z completed with result: Succeeded')]
        w = self.run_at(T0)['windows']['24h']
        self.assertEqual(w['pool-a']['saturated_seconds'], 30)   # T0-70 .. T0-40
        self.assertEqual(w['pool-b']['saturated_seconds'], 30)   # its only runner, T0-50 .. T0-20
        self.assertEqual(w['all']['saturated_seconds'], 50)      # union T0-70 .. T0-20
        self.assertEqual(w['all']['saturated_by_pool'], {'pool-a': 30, 'pool-b': 30})
        self.assertIsNone(w['pool-a']['saturated_by_pool'])

    def test_restart_and_start_without_finish(self):
        a = 'a' * 64
        self.host.add(a)
        self.run_at(T0)
        self.host.runners[a]['logs'] = [line(T0 + 5, 'Running job: first'), line(T0 + 20, 'Running job: second')]
        self.run_at(T0 + 30)
        rows = self.db.execute('SELECT name, result, finished FROM jobs ORDER BY id').fetchall()
        self.assertEqual([tuple(r) for r in rows], [('first', 'Unknown', T0 + 20), ('second', None, None)])
        self.host.runners[a]['started_at'] = '2027-01-15T01:00:00Z'  # Restarted in place.
        self.host.cpu(a, 0, 0)
        self.run_at(T0 + 60)
        self.assertEqual(self.db.execute("SELECT result FROM jobs WHERE name='second'").fetchone()[0], 'Interrupted')

    def test_missing_cgroup_is_unavailable_not_zero(self):
        a = 'a' * 64
        self.host.add(a)
        self.run_at(T0)
        (self.host.root / 'system.slice' / f'docker-{a}.scope' / 'cpu.stat').unlink()
        d = self.run_at(T0 + 30)
        self.assertIsNone(d['runners'][0]['cpu_cores'])
        self.assertIsNone(d['windows']['24h']['all']['cpu_avg_cores'])
        sample = self.db.execute('SELECT cpu_core_seconds FROM samples').fetchone()
        self.assertIsNone(sample[0])

    def test_gpu_processes_map_to_runner_cgroups(self):
        a, side = 'a' * 64, 'b' * 64
        self.host.add(a, sidecar=side)
        self.host.gpu = {side: 512 * 2**20}
        self.run_at(T0)
        d = self.run_at(T0 + 30)
        self.assertEqual(d['runners'][0]['gpu_bytes'], 512 * 2**20)
        self.assertEqual(d['runners'][0]['gpu_access'], 'privileged')
        with tempfile.TemporaryDirectory() as proc:
            (Path(proc) / '42').mkdir()
            (Path(proc) / '42' / 'cgroup').write_text(f'0::/system.slice/docker-{side}.scope/docker/{"e" * 64}\n')
            with patch('subprocess.run') as run:
                run.return_value.stdout = '42, 1024\n99, 5\n'
                self.assertEqual(REAL_GPU_PROCESSES(Path(proc)), {side: 1024 * 2**20, 'e' * 64: 1024 * 2**20})
            with patch('subprocess.run', side_effect=FileNotFoundError):
                self.assertIsNone(REAL_GPU_PROCESSES(Path(proc)))

    def test_unrelated_containers_ignored(self):
        self.host.add('a' * 64)
        d = self.run_at(T0)
        self.assertEqual([r['runner'] for r in d['runners']], ['runner-1'])

    def test_symlink_and_writable_parent_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            victim = root / 'victim'
            victim.write_text('untouched')
            target = root / 'runners.json'
            target.symlink_to(victim)
            with self.assertRaises(PermissionError):
                rc.write_snapshot(target, {})
            self.assertEqual(victim.read_text(), 'untouched')
            target.unlink()
            root.chmod(0o777)
            with self.assertRaises(PermissionError):
                rc.write_snapshot(target, {})

    def test_failed_collection_retains_snapshot_and_marks_stale(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'runners.json'
            path.write_text(json.dumps(dict(timestamp=123, runners=[dict(runner='x')], status='ok')))
            with patch('runner_collect.collect', side_effect=OSError('private socket error')):
                rc.main(path)
            d = json.loads(path.read_text())
            self.assertEqual((d['timestamp'], d['status']), (123, 'unavailable'))
            self.assertNotIn('private socket error', json.dumps(d))
            self.assertEqual(oct((Path(temp) / 'runners.sqlite').stat().st_mode & 0o777), '0o600')


class RemoteSourceTests(unittest.TestCase):
    """Runners on other Docker hosts, read over SSH (the ssh() call is faked)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local = FakeHost(Path(self.tmp.name) / 'local')
        self.remote = FakeHost(Path(self.tmp.name) / 'remote')
        self.remote_up = True
        self.calls = []
        self.db = rc.open_db(':memory:')
        for p in (patch('runner_collect.docker', self.local.docker),
                  patch('runner_collect.gpu_processes', lambda: {}),
                  patch('runner_collect.ssh', self.ssh)):
            p.start()
            self.addCleanup(p.stop)

    def ssh(self, host, command, limit=None, timeout=20, raw=False):
        if raw:
            return self.ssh(host, command, limit=limit, timeout=timeout).encode()
        import shlex
        self.calls.append((host, command))
        if not self.remote_up:
            raise rc.subprocess.CalledProcessError(255, 'ssh')
        self.assertEqual(host, 'vm1')
        argv = shlex.split(command)
        if argv[:2] == ['sh', '-c']:
            self.assertEqual(argv[2], rc.REMOTE_PROBE)
            out = []
            for ident in argv[4:]:
                path = self.remote.root / 'system.slice' / f'docker-{ident}.scope'
                cpu = (path / 'cpu.stat').read_text().split()[1]
                mem = (path / 'memory.current').read_text().strip()
                out.append(f'cg {ident} {cpu} {mem}')
            return '\n'.join(out + ['cpus 8', 'mem 16384000', 'gpu no'])
        self.assertEqual(argv[0], 'docker')
        return self.remote.docker(*[a for a in argv[1:] if a not in ('2>&1', '2>/dev/null')])

    def run_at(self, now, spec):
        live, gpu, warnings = rc.collect(self.db, now=now, cgroup_root=self.local.root, source_list=rc.sources(spec))
        return rc.summarise(self.db, live, gpu, warnings, now=now)

    def test_sources_are_validated(self):
        self.assertEqual(rc.sources(''), ['local'])
        self.assertEqual(rc.sources('ssh:vm1, local,ssh:vm1,ssh:-oProxyCommand=x,ssh:a b'), ['ssh:vm1', 'local'])

    def test_remote_runner_readings_and_capacity(self):
        a, side = 'a' * 64, 'b' * 64
        self.remote.add(a, project='pool-vm', sidecar=side)
        self.remote.runners[a]['logs'] = [line(T0 + 5, 'Running job: build')]
        self.run_at(T0, 'ssh:vm1')
        self.remote.cpu(a, 10_000_000, 100)
        self.remote.cpu(side, 20_000_000, 200)
        d = self.run_at(T0 + 30, 'ssh:vm1')
        r = d['runners'][0]
        self.assertEqual((r['pool'], r['cpu_cores'], r['mem_bytes'], r['gpu_access']), ('pool-vm', 1.0, 300, 'none'))
        self.assertEqual((d['host_cpus'], d['host_memory_bytes']), (8, 16384000 * 1024))
        self.assertTrue(all(c[1].startswith(('docker ', 'sh -c ')) for c in self.calls))

    def test_unreachable_host_keeps_open_jobs(self):
        a, b = 'a' * 64, 'c' * 64
        self.local.add(b, service='runner-2', project='pool-local')
        self.remote.add(a, project='pool-vm')
        self.remote.runners[a]['logs'] = [line(T0 + 5, 'Running job: build')]
        self.run_at(T0 + 10, 'local,ssh:vm1')
        self.remote_up = False
        d = self.run_at(T0 + 40, 'local,ssh:vm1')
        self.assertTrue(d['warnings'])
        job = self.db.execute('SELECT finished, result FROM jobs').fetchone()
        self.assertEqual(tuple(job), (None, None))
        self.remote_up = True
        self.remote.runners[a]['logs'].append(line(T0 + 60, 'Job build completed with result: Succeeded'))
        self.run_at(T0 + 70, 'local,ssh:vm1')
        self.assertEqual(self.db.execute('SELECT result FROM jobs').fetchone()[0], 'Succeeded')

    def test_all_sources_failing_raises(self):
        self.remote_up = False
        with patch('runner_collect.docker', side_effect=OSError('down')):
            with self.assertRaises(OSError):
                self.run_at(T0, 'local,ssh:vm1')

    def test_moved_runner_keeps_the_running_copy(self):
        old, new = 'a' * 64, 'd' * 64
        self.local.add(old, project='pool')
        self.local.runners[old]['running'] = False
        self.remote.add(new, project='pool')
        d = self.run_at(T0, 'local,ssh:vm1')
        self.assertEqual([(r['runner'], r['state']) for r in d['runners']], [('runner-1', 'running')])

    def test_hostile_remote_output_is_dropped_not_fatal(self):
        a = 'a' * 64
        self.local.add('c' * 64, service='runner-2', project='pool-local')
        self.remote.add(a, project='pool-vm')
        real = self.remote.docker
        def hostile(*args, limit=None, raw=False):
            out = real(*args, limit=limit, raw=raw)
            if raw:
                return out
            if args[0] == 'ps':
                return out + '\n[1,2]\n{"id": 5}\n' + '[' * 5000 + ']' * 5000 + '\n{"id":"' + 'a' * 64 + '","service":"other"}'
            if args[0] == 'inspect':
                return out.replace('"started_at": "2027-01-15T00:00:00Z"', '"started_at": 7').replace('"memory": 1073741824', '"memory": "x"')
            return out
        self.remote.docker = hostile
        self.remote.cpu(a, 10**30, -5)
        d = self.run_at(T0, 'local,ssh:vm1')
        self.assertEqual(sorted(r['pool'] for r in d['runners']), ['pool-local', 'pool-vm'])
        self.assertEqual(d['status'], 'ok')

    def test_failed_host_copy_is_not_replaced_by_another_hosts_copy(self):
        a, b = 'a' * 64, 'd' * 64
        self.remote.add(a, project='pool')
        self.remote.runners[a]['logs'] = [line(T0 + 5, 'Running job: build')]
        self.run_at(T0 + 10, 'local,ssh:vm1')
        self.local.add(b, project='pool')
        self.remote_up = False
        self.run_at(T0 + 40, 'local,ssh:vm1')
        self.assertEqual(tuple(self.db.execute('SELECT finished, result FROM jobs').fetchone()), (None, None))

    def test_capacity_unknown_while_a_host_is_down(self):
        self.local.add('c' * 64, project='pool-local')
        self.remote_up = False
        d = self.run_at(T0, 'local,ssh:vm1')
        self.assertEqual((d['host_cpus'], d['host_memory_bytes']), (None, None))

    def test_logs_parse_from_bytes_line_by_line(self):
        data = (line(T0, 'Running job: build \U0001f680') + '\n' + line(T0 + 9, 'Job build \U0001f680 completed with result: Succeeded')).encode()
        events = rc.parse_logs(data)
        self.assertEqual([e[1] for e in events], ['start', 'finish'])

    def test_budget_slices_are_per_source(self):
        rc.plan_budget(['local', 'ssh:a', 'ssh:b'], start=0)
        rc.budget('ssh:a', 'discover'); a = rc._deadline[0]
        rc.budget('ssh:b', 'discover'); b = rc._deadline[0]
        rc.budget('ssh:b', 'logs'); c = rc._deadline[0]
        self.assertEqual((a, b, c), (rc.RUN_BUDGET / 4, rc.RUN_BUDGET / 2, rc.RUN_BUDGET))

    def test_id_claimed_by_two_sources_belongs_to_the_first(self):
        a = 'a' * 64
        self.local.add(a, service='runner-1', project='pool-local')
        self.remote.add(a, service='runner-9', project='pool-vm')
        self.remote.runners[a]['started_at'] = '2099-01-01T00:00:00Z'
        d = self.run_at(T0, 'local,ssh:vm1')
        self.assertEqual([r['pool'] for r in d['runners']], ['pool-local'])


if __name__ == '__main__':
    unittest.main()
