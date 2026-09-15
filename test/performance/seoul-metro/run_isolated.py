#!/usr/bin/env python3
"""One fresh OTP JVM per run, with immutable inputs, GC logs and process RSS.

Existing containers are never stopped. Output directory must not already exist.
Any failed correctness/warmup gate is propagated, not converted to a performance pass.
"""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
IMAGE = 'sha256:d67198007bb4441b07d45587320f83154de80ece3608f80408ef14c6ea847753'


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def host_pressure():
    """Cross-platform host memory pressure snapshot. macOS uses vm_stat; Linux reads
    /proc/meminfo (free -m style). Returns a best-effort string; never fails the run."""
    if shutil.which('vm_stat'):
        try:
            return command('vm_stat')
        except Exception as e:  # noqa: BLE001
            return f'vm_stat error: {e}'
    try:
        return Path('/proc/meminfo').read_text()
    except Exception as e:  # noqa: BLE001
        return f'meminfo unavailable: {e}'


def host_swap():
    """Cross-platform swap snapshot. macOS: sysctl vm.swapusage; Linux: /proc/meminfo Swap lines."""
    if shutil.which('sysctl'):
        try:
            out = command('sysctl', 'vm.swapusage')
            if 'swapusage' in out:
                return out
        except Exception:  # noqa: BLE001
            pass
    try:
        return '\n'.join(l for l in Path('/proc/meminfo').read_text().splitlines() if 'Swap' in l)
    except Exception as e:  # noqa: BLE001
        return f'swap unavailable: {e}'


def inspect_state(container):
    """Return a small, stable container state snapshot for failed measurements."""
    try:
        state = json.loads(command('docker', 'inspect', container))[0].get('State', {})
        return {
            key: state.get(key)
            for key in ('Status', 'Running', 'ExitCode', 'OOMKilled', 'Error', 'StartedAt', 'FinishedAt')
        }
    except (OSError, subprocess.CalledProcessError, IndexError, json.JSONDecodeError):
        return None


def sha(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jar', required=True)
    parser.add_argument('--graph', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--variant', required=True)
    parser.add_argument('--concurrency', type=int, choices=[1, 2, 4], default=1)
    parser.add_argument('--warmup-per-case', type=int, default=25)
    parser.add_argument('--requests-per-case', type=int, default=20)
    parser.add_argument('--require-warmup-stability', action='store_true')
    parser.add_argument('--warmup-stability-window', type=int, default=100)
    parser.add_argument('--warmup-stability-tolerance', type=float, default=0.05)
    parser.add_argument('--warmup-stability-timeout-seconds', type=int, default=600)
    parser.add_argument('--port', type=int, default=18083)
    parser.add_argument('--compare-to')
    parser.add_argument('--query-mode', default='performance')
    parser.add_argument('--corpus-check', action='store_true')
    parser.add_argument('--gc', choices=('g1', 'zgc'), default='g1')
    parser.add_argument(
        '--xmx',
        default='3500m',
        help='JVM max heap passed as -Xmx (e.g. 3500m or 8g). Default 3500m preserves the '
        'original baseline. Recorded in jvmOptions; changing it is a JVM setting, not a code '
        'optimization result.',
    )
    parser.add_argument(
        '--image',
        default=IMAGE,
        help='Container image (name:tag or sha256 digest) for the OTP JVM. Default is the '
        'pinned ARM64 digest used by the local baseline. On a different architecture (e.g. an '
        'x86 VPS) pass the digest of maven:3.9-eclipse-temurin-25 for that host; Java 25 must match.',
    )
    parser.add_argument(
        '--container-memory',
        default=None,
        help='Cap the OTP container memory (e.g. 4500m) via docker --memory/--memory-swap. Unset '
        'means no cap (original behavior). Set it on a shared host so an oversized JVM is killed '
        'inside its own container instead of triggering the host OOM killer on neighbors.',
    )
    parser.add_argument('--no-string-deduplication', action='store_true')
    parser.add_argument(
        '--jfr-settings',
        choices=('default', 'profile'),
        help='Start a diagnostic JFR recording for this run; never use for final latency gates.',
    )
    parser.add_argument(
        '--jfr-file',
        default='run.jfr',
        help='Filename under the run output directory when --jfr-settings is used.',
    )
    args, extra = parser.parse_known_args()
    output = Path(args.output_dir).resolve()
    output.mkdir(parents=True, exist_ok=False)
    jar, graph = Path(args.jar).resolve(strict=True), Path(args.graph).resolve(strict=True)
    scripts = output / 'scripts'
    scripts.mkdir()
    script_hashes = {}
    for name in ('compare_graphql.py', 'collect_process_memory.py', 'summarize_run.py', 'run_isolated.py'):
        shutil.copy2(HERE / name, scripts / name)
        script_hashes[name] = sha(scripts / name)
    if args.corpus_check:
        shutil.copy2(HERE / 'validate_corpus.py', scripts / 'validate_corpus.py')
        script_hashes['validate_corpus.py'] = sha(scripts / 'validate_corpus.py')
    container = f'otp-harness-{os.getpid()}'
    java_args = [f'-Xmx{args.xmx}']
    if not args.no_string_deduplication:
        java_args.append('-XX:+UseStringDeduplication')
    if args.gc == 'zgc':
        java_args.extend(['-XX:+UseZGC', '-XX:+ZGenerational'])
    java_args.append(
        '-Xlog:gc*,safepoint:file=/results/gc.log:utctime,uptimemillis,level,tags:filecount=0'
    )
    if args.jfr_settings:
        jfr_file = Path(args.jfr_file).name
        java_args.append(
            '-XX:StartFlightRecording='
            f'settings={args.jfr_settings},filename=/results/{jfr_file},dumponexit=true'
        )
    env = dict(runId=args.run_id, variant=args.variant, jarPath=str(jar), jarSha256=sha(jar),
               graphPath=str(graph), graphSha256=sha(graph), image=args.image,
               containerMemory=args.container_memory, jvmOptions=java_args,
               concurrency=args.concurrency, requestedRssIntervalSeconds=0.1,
               warmupPerCase=args.warmup_per_case,
               requestsPerCase=args.requests_per_case,
               requireWarmupStability=args.require_warmup_stability,
               warmupStabilityWindow=args.warmup_stability_window,
               warmupStabilityTolerance=args.warmup_stability_tolerance,
               warmupStabilityTimeoutSeconds=args.warmup_stability_timeout_seconds,
               configs='Only graph.obj mounted; embedded/default OTP settings; check startup.log',
               cpu=command('docker', 'info', '--format', '{{.NCPU}}'),
               dockerMemory=command('docker', 'info', '--format', '{{.MemTotal}}'),
               host=command('uname', '-a'),
               hostPressureBefore=host_pressure(),
               hostSwapBefore=host_swap(),
               sourceIdentity='JAR hashes verified against PHASE-0; unchanged existing binaries',
               measurementScriptsSha256=script_hashes)
    (output / 'environment.json').write_text(json.dumps(env, indent=2))
    collector = None
    collector_errors = None
    started = False
    exit_code = 2
    try:
        mem_args = []
        if args.container_memory:
            mem_args = ['--memory', args.container_memory, '--memory-swap', args.container_memory]
        command('docker', 'run', '-d', '--name', container, '-p', f'127.0.0.1:{args.port}:8080',
                *mem_args,
                '-v', f'{jar}:/app/otp.jar:ro', '-v', f'{graph}:/app/graph.obj:ro',
                '-v', f'{output}:/results', args.image, 'java', *java_args,
                '-jar', '/app/otp.jar', '--load', '/app')
        started = True
        env['java'] = subprocess.run(['docker', 'exec', container, 'java', '-version'],
                                    capture_output=True, text=True, check=True).stderr
        env['containerInspect'] = json.loads(command('docker', 'inspect', container))[0]
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
        url = f'http://127.0.0.1:{args.port}'
        deadline = time.monotonic() + 180
        while True:
            try:
                req = Request(url + '/otp/routers/default/index/graphql',
                              data=b'{"query":"{ __typename }"}',
                              headers={'Content-Type': 'application/json'})
                with urlopen(req, timeout=2) as response:
                    if json.load(response).get('data'):
                        break
            except Exception:
                if time.monotonic() >= deadline:
                    raise RuntimeError('OTP did not become ready within 180 seconds')
                time.sleep(1)
        collector_errors = open(output / 'collector.stderr.log', 'w')
        collector = subprocess.Popen([sys.executable, '-B', str(scripts / 'collect_process_memory.py'),
                                      '--container', container, '--run-id', args.run_id,
                                      '--output', str(output / 'memory.jsonl')], stderr=collector_errors)
        collector_deadline = time.monotonic() + 10
        while not (output / 'memory.jsonl').exists() or (output / 'memory.jsonl').stat().st_size == 0:
            if collector.poll() is not None or time.monotonic() >= collector_deadline:
                raise RuntimeError('RSS collector did not produce its first sample')
            time.sleep(0.05)
        bench = [sys.executable, '-B', str(scripts / 'compare_graphql.py'), '--base-url', url,
                 '--run-id', args.run_id, '--variant', args.variant,
                 '--concurrency', str(args.concurrency),
                 '--warmup-per-case', str(args.warmup_per_case),
                 '--requests-per-case', str(args.requests_per_case),
                 '--query-mode', args.query_mode, '--raw-output', str(output / 'requests.jsonl')]
        if args.require_warmup_stability:
            bench += [
                '--require-warmup-stability',
                '--warmup-stability-window', str(args.warmup_stability_window),
                '--warmup-stability-tolerance', str(args.warmup_stability_tolerance),
                '--warmup-stability-timeout-seconds', str(args.warmup_stability_timeout_seconds),
            ]
        if args.corpus_check:
            if args.concurrency != 1:
                raise ValueError('corpus-check is sequential, not a concurrent latency workload')
            bench = [sys.executable, '-B', str(scripts / 'validate_corpus.py'), '--base-url', url,
                     '--run-id', args.run_id, '--variant', args.variant,
                     '--raw-output', str(output / 'requests.jsonl')]
        if args.compare_to:
            bench += ['--compare-to', str(Path(args.compare_to).resolve())]
        bench += extra
        env['benchmarkCommand'] = bench
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
        with open(output / 'summary.json', 'w') as summary:
            result = subprocess.run(bench, stdout=summary)
        markers = [json.loads(line) for line in (output / 'requests.jsonl').read_text().splitlines()]
        measured_end = next((row['timestamp'] for row in reversed(markers)
                             if row.get('type') == 'marker' and row.get('phase') == 'measured'
                             and row.get('event') == 'end'), None)
        from summarize_run import epoch
        coverage_deadline = time.monotonic() + 5
        env['collectorCoveredEnd'] = False
        while measured_end and collector.poll() is None:
            lines = (output / 'memory.jsonl').read_text().splitlines()
            try:
                last = json.loads(lines[-1])
                if last.get('rssBytes') is not None and epoch(last['observedAt']) >= epoch(measured_end):
                    env['collectorCoveredEnd'] = True
                    break
            except (ValueError, IndexError):
                pass
            if time.monotonic() >= coverage_deadline:
                break
            time.sleep(0.05)
        env['benchmarkExitCode'] = result.returncode
        env['collectorAliveAtEnd'] = collector.poll() is None
        env['collectorExitBeforeCleanup'] = collector.poll()
        env['containerStateAfterBenchmark'] = inspect_state(container)
        env['hostPressureAfter'] = host_pressure()
        env['hostSwapAfter'] = host_swap()
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
        exit_code = result.returncode if env['collectorAliveAtEnd'] and env['collectorCoveredEnd'] else 2
    except Exception as error:
        env['executionError'] = repr(error)
        raise
    finally:
        cleanup_errors = []
        if started:
            with open(output / 'startup.log', 'w') as log:
                logged = subprocess.run(['docker', 'logs', container], stdout=log, stderr=subprocess.STDOUT)
                if logged.returncode:
                    cleanup_errors.append('docker logs failed')
            stopped = subprocess.run(['docker', 'stop', '--time', '10', container], capture_output=True, text=True)
            if stopped.returncode:
                cleanup_errors.append('docker stop: ' + stopped.stderr)
            if collector is not None:
                try:
                    collector.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    collector.terminate()
                    collector.wait(timeout=5)
                    cleanup_errors.append('collector did not exit after container stop')
                env['collectorExitAfterStop'] = collector.returncode
            env['containerStateAfterStop'] = inspect_state(container)
            removed = subprocess.run(['docker', 'rm', container], capture_output=True, text=True)
            if removed.returncode:
                cleanup_errors.append('docker rm: ' + removed.stderr)
        if collector_errors:
            collector_errors.close()
        env['cleanupErrors'] = cleanup_errors
        if cleanup_errors:
            exit_code = 2
        if (output / 'requests.jsonl').exists() and (output / 'memory.jsonl').exists():
            with open(output / 'metrics.json', 'w') as metrics:
                summarized = subprocess.run([sys.executable, '-B', str(scripts / 'summarize_run.py'),
                                             str(output)], stdout=metrics)
            if summarized.returncode:
                env['metricsStatus'] = 'FAILED'
                exit_code = 2
            else:
                env['metricsStatus'] = json.loads((output / 'metrics.json').read_text())['status']
                if env['metricsStatus'] != 'OBSERVED':
                    exit_code = 2
        env['exitCode'] = exit_code
        (output / 'environment.json').write_text(json.dumps(env, indent=2))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
