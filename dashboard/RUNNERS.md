# GitHub runner utilization

The Runners page shows how hard self-hosted GitHub Actions runners on one or more Docker hosts are working, so you can tell whether the pool is too small, too large or about right:

- **Utilization**: busy runner time as a share of online runner time.
- **Jobs**: completed jobs and their results, the median and p95 job duration, and the job types that use the most CPU.
- **Peak concurrency**: the most jobs running at once, and how long every runner in a pool was busy. New jobs queue on GitHub during that time.
- **CPU and memory**: cores and memory used by the runners and their Docker-in-Docker sidecars, against the host's threads and RAM and the containers' configured limits.
- **GPU**: any GPU process running inside a runner or sidecar, and whether runners can reach a GPU at all.

Periods are the last 24 hours, 7 days or 30 days, for all pools or for one Compose project.

## How it is measured

`runner_collect.py` runs every 30 seconds as a host service and writes `telemetry/runners.json`, with its history in `telemetry/runners.sqlite` (mode `0600`).

| Reading | Source | Precision |
|---|---|---|
| Job start, finish, result | The runner listener's own log lines `Running job: <name>` and `Job <name> completed with result: <result>` | Exact log timestamps. On first start, history is backfilled from the retained container log (up to 31 days) |
| Busy share, concurrency, saturation | The job intervals above | Exact |
| Capacity for utilization | Runner containers online at each sample | 30-second samples, so utilization covers only the time since the collector started |
| CPU | cgroup v2 `cpu.stat` `usage_usec` for the runner and the sidecar whose network namespace it joins | Exact CPU time per interval. A job's peak is the busiest 30-second interval it ran in |
| Memory | cgroup v2 `memory.current`, runner + sidecar | Sampled every 30 seconds |
| GPU | `nvidia-smi` compute processes whose `/proc/<pid>/cgroup` falls inside a runner or sidecar | Sampled. Unavailable (not zero) when `nvidia-smi` cannot run |

Runners are containers whose Compose service name matches `^(gh-|github-)?runner(-N)?$`, or whose container name does when there is no Compose label. Set `NEOFAND_RUNNER_SERVICE_PATTERN` in the service to change it. The pool is the Compose project.

Without a GitHub API token the collector cannot see jobs that queued on GitHub but never reached this host. The saturation figure is the local proxy for that: while every runner in a pool is busy, new jobs for that pool wait. Jobs recorded before the collector's first sample have timing but no CPU reading, and show a dash.

A recreated or restarted runner closes the job it was running as `Interrupted`. A job start with no finish before the next start is recorded as `Unknown`.

## Runners on other Docker hosts (VMs)

If the runners live in VMs or on other machines, list them in `NEOFAND_RUNNER_SOURCES`, for example in `/etc/default/neofand-runners` (the unit reads it if present):

```sh
NEOFAND_RUNNER_SOURCES=ssh:runner-vm-1,ssh:runner-vm-2
```

`local` is this host's Docker socket and is the default. Each `ssh:<alias>` is a host alias from the service account's `~/.ssh/config`. The collector connects with `BatchMode=yes` and `StrictHostKeyChecking=yes`, so add the host key to `known_hosts` first and use a key without a passphrase that the account can read. On each remote host it runs only `docker ps`, `docker inspect` and `docker logs` (the account there must be allowed to use Docker), plus one fixed read-only shell probe that prints the runners' cgroup counters, the CPU count, the memory size and whether `/dev/nvidia0` exists. Nothing is written remotely.

- CPU and memory capacity on the page become the sum over all sources (for VMs, their vCPUs and RAM).
- GPU readings come only from this host's `nvidia-smi`. Runners on a remote host without an NVIDIA device show GPU access `none`.
- If one host cannot be reached, the others are still collected and the page shows a warning; jobs open on the unreachable host are kept, not marked interrupted. If no source can be read, the previous snapshot is kept and marked stale.
- A runner with the same name in the same pool on two sources (for example while moving runners into a VM) is counted once, preferring the running copy.
- Each remote host gets an equal share of a 55-second SSH budget per run, so one stalled host cannot starve the others.

To limit the collector's network access to the hosts it reads, add a drop-in (`systemctl edit neofand-runners.service`) with your own addresses:

```ini
[Service]
IPAddressDeny=any
IPAddressAllow=localhost 192.0.2.0/24
```

## Install on a Docker host

Install `runner_collect.py` beside the other dashboard collectors, and use `neofand-runners.service` / `.timer` as templates. Adjust `User`, `ExecStart` and `ReadWritePaths` for your installation. As with the Docker inventory, the account must already be allowed to use `/var/run/docker.sock`, and the output directory must be owned by that account and not group- or world-writable.

```sh
sudo install -m 644 dashboard/neofand-runners.service dashboard/neofand-runners.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now neofand-runners.timer
sudo systemctl start neofand-runners.service
```

The Mac Pro companion API serves the snapshot at `/runners`, routed by the dashboard Caddyfile as `/hardware/api/runners`. Install the frontend, API and Caddy route together. The page and its sidebar entry stay hidden until a snapshot exists. The Linux/P620 build leaves the page out.

## Security and data scope

Docker socket access is root-equivalent, so this is trusted host code (see [SECURITY.md](../SECURITY.md)). Unlike the Docker inventory collector, it reads runner container logs. Every log line is matched against three fixed patterns (job start, job result and the `Listening for Jobs` heartbeat), and any line that matches none of them is dropped without being stored. Only the job name (control characters removed, at most 120 characters), the result from a fixed list, and timestamps are kept. Step output, environment variables, commands and secrets that a job prints are never stored or published. Job and pool names are still operational metadata: treat the page as private.

The service runs sandboxed with no capabilities and Unix sockets only. Its only device access is the NVIDIA control nodes, which `nvidia-smi` needs to list compute processes. It writes only its telemetry directory. It reads cgroup files and `/proc/<pid>/cgroup` for GPU processes. It does not start, stop, exec or configure anything.
