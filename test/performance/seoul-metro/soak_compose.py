#!/usr/bin/env python3
"""Soak an already-running compose-managed OTP container. Never starts or stops it.

This is the deployment-soak counterpart to run_isolated.py. run_isolated launches a
fresh throwaway OTP JVM; on the shared VPS that is forbidden (a second 2GB JVM on a
7.7GB host). Here the container under test is the real compose `otp` service, reached
by its published host port for load and by `docker exec` on PID 1 for RSS. The load
generator and the RSS collector are the same scripts run_isolated uses; the only new
job is the lifecycle: the container outlives the run, so after the benchmark ends the
collector will not stop on its own (PID 1 never exits) and must be terminated, drained
and its JSONL bundled, then correlated by summarize_run.

The run records the exact deployment identity it measured: image digest, cgroup memory
and swap limits, resolved container config, plus the handed-off JAR and graph SHAs, so
a soak result can never be mistaken for one taken against a different image or graph.
"""
import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Scripts reused verbatim; hashed into the run so the measurement code is pinned.
BUNDLED_SCRIPTS = ('compare_graphql.py', 'collect_process_memory.py', 'summarize_run.py',
                   'soak_compose.py')


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def sha(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def host_pressure():
    """Best-effort host memory snapshot; never fails the run. Linux = /proc/meminfo (free -m)."""
    if shutil.which('vm_stat'):
        try:
            return command('vm_stat')
        except Exception as error:  # noqa: BLE001
            return f'vm_stat error: {error}'
    try:
        return Path('/proc/meminfo').read_text()
    except Exception as error:  # noqa: BLE001
        return f'meminfo unavailable: {error}'


def host_swap():
    if shutil.which('sysctl'):
        try:
            out = command('sysctl', 'vm.swapusage')
            if 'swapusage' in out:
                return out
        except Exception:  # noqa: BLE001
            pass
    try:
        return '\n'.join(l for l in Path('/proc/meminfo').read_text().splitlines() if 'Swap' in l)
    except Exception as error:  # noqa: BLE001
        return f'swap unavailable: {error}'


def deploy_identity(inspect, jar_sha256, graph_sha256):
    """Pure: pull the deployment fingerprint out of one `docker inspect` object.

    cgroup limits come straight from the running container's HostConfig so the recorded
    limit is what the kernel actually enforced, not what the compose file intended.
    """
    host_config = inspect.get('HostConfig', {})
    config = inspect.get('Config', {})
    return dict(
        image=config.get('Image'),
        imageId=inspect.get('Image'),
        cgroupMemoryLimitBytes=host_config.get('Memory'),
        cgroupMemorySwapLimitBytes=host_config.get('MemorySwap'),
        containerEnv=config.get('Env'),
        containerCreated=inspect.get('Created'),
        jarSha256=jar_sha256,
        graphSha256=graph_sha256,
    )


def collector_covered(memory_lines, measured_end_epoch):
    """Pure: did the RSS collector still hold a valid sample at/after the measured end?

    A soak whose last usable RSS sample predates the measured window's end has a blind
    spot over exactly the interval the peak is claimed from, so it must not pass.
    """
    if measured_end_epoch is None:
        return False
    from summarize_run import epoch
    for line in reversed(memory_lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('rssBytes') is None:
            continue
        try:
            if epoch(row['observedAt']) >= measured_end_epoch:
                return True
        except (KeyError, ValueError, TypeError):
            continue
    return False


def measured_end(requests_lines):
    for line in reversed(requests_lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (row.get('type') == 'marker' and row.get('phase') == 'measured'
                and row.get('event') == 'end'):
            return row.get('timestamp')
    return None


def await_ready(url, deadline_seconds):
    from urllib.request import Request, urlopen
    deadline = time.monotonic() + deadline_seconds
    probe = Request(url + '/otp/routers/default/index/graphql',
                    data=b'{"query":"{ __typename }"}',
                    headers={'Content-Type': 'application/json'})
    while True:
        try:
            with urlopen(probe, timeout=2) as response:
                if json.load(response).get('data'):
                    return
        except Exception:  # noqa: BLE001
            if time.monotonic() >= deadline:
                raise RuntimeError(f'OTP at {url} not ready within {deadline_seconds}s')
            time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--container', required=True,
                        help='Running compose OTP container name, e.g. nextroute-otp-1. '
                             'Never started or stopped by this script.')
    parser.add_argument('--base-url', default='http://127.0.0.1:18080',
                        help='Published host port of the compose otp service.')
    parser.add_argument('--output-dir', required=True, help='Must not already exist.')
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--variant', required=True)
    parser.add_argument('--concurrency', type=int, choices=[1, 2, 4], default=4)
    parser.add_argument('--warmup-per-case', type=int, default=25)
    parser.add_argument('--requests-per-case', type=int, default=100,
                        help='Raise this to lengthen a soak (count-driven; compare_graphql '
                             'has no duration flag). 30-min soak = tune to ~30 min at c4.')
    parser.add_argument('--when', help='Fixed search timestamp inside the service window.')
    parser.add_argument('--query-mode', choices=('performance', 'correctness'), default='performance')
    parser.add_argument('--pid', type=int, default=1, help='Java PID inside the container (PID 1).')
    parser.add_argument('--interval-seconds', type=float, default=0.1)
    parser.add_argument('--ready-timeout-seconds', type=int, default=180)
    parser.add_argument('--jar-sha256', help='Handed off from S1 (PR-0); recorded, not verified here.')
    parser.add_argument('--graph-sha256', help='Handed off from S2 (PR-2); recorded here.')
    parser.add_argument('--gc-log',
                        help='Optional path to a gc.log the compose otp produced (needs -Xlog:gc '
                             'and a mount). Copied in so summarize_run can reach OBSERVED; absent '
                             'is fine for a memory-only soak (status stays INCOMPLETE/gcLogMissing).')
    args, extra = parser.parse_known_args()

    output = Path(args.output_dir).resolve()
    output.mkdir(parents=True, exist_ok=False)
    scripts = output / 'scripts'
    scripts.mkdir()
    script_hashes = {}
    for name in BUNDLED_SCRIPTS:
        shutil.copy2(HERE / name, scripts / name)
        script_hashes[name] = sha(scripts / name)
    if args.gc_log:
        shutil.copy2(args.gc_log, output / 'gc.log')

    inspect = json.loads(command('docker', 'inspect', args.container))[0]
    env = dict(runId=args.run_id, variant=args.variant, container=args.container,
               baseUrl=args.base_url, concurrency=args.concurrency,
               warmupPerCase=args.warmup_per_case, requestsPerCase=args.requests_per_case,
               when=args.when, queryMode=args.query_mode, pid=args.pid,
               requestedRssIntervalSeconds=args.interval_seconds,
               deployIdentity=deploy_identity(inspect, args.jar_sha256, args.graph_sha256),
               containerInspect=inspect,
               java=subprocess.run(['docker', 'exec', args.container, 'java', '-version'],
                                   capture_output=True, text=True).stderr,
               host=command('uname', '-a'),
               hostPressureBefore=host_pressure(), hostSwapBefore=host_swap(),
               measurementScriptsSha256=script_hashes,
               note='Container is compose-managed and outlives this run; never started/stopped here.')
    (output / 'environment.json').write_text(json.dumps(env, indent=2))

    await_ready(args.base_url, args.ready_timeout_seconds)

    collector_errors = open(output / 'collector.stderr.log', 'w')
    collector = subprocess.Popen(
        [sys.executable, '-B', str(scripts / 'collect_process_memory.py'),
         '--container', args.container, '--pid', str(args.pid),
         '--interval-seconds', str(args.interval_seconds),
         '--run-id', args.run_id, '--output', str(output / 'memory.jsonl')],
        stderr=collector_errors)
    memory_path = output / 'memory.jsonl'
    first_sample_deadline = time.monotonic() + 10
    while not memory_path.exists() or memory_path.stat().st_size == 0:
        if collector.poll() is not None or time.monotonic() >= first_sample_deadline:
            collector_errors.close()
            raise RuntimeError('RSS collector produced no first sample (wrong container/PID?)')
        time.sleep(0.05)

    exit_code = 2
    try:
        bench = [sys.executable, '-B', str(scripts / 'compare_graphql.py'),
                 '--base-url', args.base_url, '--run-id', args.run_id, '--variant', args.variant,
                 '--concurrency', str(args.concurrency),
                 '--warmup-per-case', str(args.warmup_per_case),
                 '--requests-per-case', str(args.requests_per_case),
                 '--query-mode', args.query_mode, '--raw-output', str(output / 'requests.jsonl')]
        if args.when:
            bench += ['--when', args.when]
        bench += extra
        env['benchmarkCommand'] = bench
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
        with open(output / 'summary.json', 'w') as summary:
            result = subprocess.run(bench, stdout=summary)

        end_marker = measured_end((output / 'requests.jsonl').read_text().splitlines())
        from summarize_run import epoch
        end_epoch = epoch(end_marker) if end_marker else None
        coverage_deadline = time.monotonic() + 5
        covered = False
        while collector.poll() is None:
            covered = collector_covered(memory_path.read_text().splitlines(), end_epoch)
            if covered or time.monotonic() >= coverage_deadline:
                break
            time.sleep(0.05)

        env['benchmarkExitCode'] = result.returncode
        env['collectorCoveredEnd'] = covered
        env['hostPressureAfter'] = host_pressure()
        env['hostSwapAfter'] = host_swap()
        exit_code = result.returncode if covered else 2
    finally:
        # The container keeps running, so PID 1 never exits: stop the collector ourselves.
        if collector.poll() is None:
            collector.terminate()
        try:
            collector.wait(timeout=15)
        except subprocess.TimeoutExpired:
            collector.kill()
            collector.wait(timeout=5)
            env['collectorKilled'] = True
            exit_code = 2
        env['collectorExitCode'] = collector.returncode
        collector_errors.close()

        with open(output / 'startup.log', 'w') as log:
            subprocess.run(['docker', 'logs', '--tail', '500', args.container],
                           stdout=log, stderr=subprocess.STDOUT)
        if (output / 'requests.jsonl').exists() and memory_path.exists():
            with open(output / 'metrics.json', 'w') as metrics:
                summarized = subprocess.run([sys.executable, '-B', str(scripts / 'summarize_run.py'),
                                             str(output)], stdout=metrics)
            if summarized.returncode:
                env['metricsStatus'] = 'FAILED'
                exit_code = 2
            else:
                env['metricsStatus'] = json.loads((output / 'metrics.json').read_text())['status']
        env['exitCode'] = exit_code
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
