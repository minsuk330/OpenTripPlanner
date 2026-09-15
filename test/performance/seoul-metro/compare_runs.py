#!/usr/bin/env python3
"""Paired run-level bootstrap. Never treat individual requests as independent runs.

Pass --pair A_RUN_DIRECTORY D_RUN_DIRECTORY repeatedly for ONE concurrency.
This reports statistical screening only: it does not certify correctness or soak gates.
"""
import argparse
import json
import math
from pathlib import Path
import random
import statistics

from compare_graphql import percentile


def paired_metric(pairs, seed=20260908, repetitions=10000):
    if not pairs or repetitions < 1 or any(
        not isinstance(a, (int, float)) or not isinstance(b, (int, float))
        or not math.isfinite(a) or not math.isfinite(b) or a <= 0 or b <= 0
        for a, b in pairs
    ):
        raise ValueError('nonempty pairs with positive baselines required')
    improvement = [(a-b) / a * 100 for a, b in pairs]
    rng = random.Random(seed)
    bootstrap = [statistics.median(rng.choices(improvement, k=len(improvement)))
                 for _ in range(repetitions)]
    lower = percentile(bootstrap, 2.5)
    upper = percentile(bootstrap, 97.5)
    median = statistics.median(improvement)
    return dict(pairs=len(pairs), improvementPercentByPair=improvement,
                medianImprovementPercent=median, bootstrap95=[lower, upper], seed=seed,
                bootstrapRepetitions=repetitions,
                status='INCONCLUSIVE' if len(pairs) < 5 or lower <= 0 else
                       ('TARGET_MET' if median >= 5 else 'TARGET_NOT_MET'))


def load(directory):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f'run directory does not exist: {directory}')
    values = []
    for name in ('environment.json', 'summary.json', 'metrics.json'):
        path = directory / name
        if not path.is_file():
            raise ValueError(f'missing {name}: {directory}')
        try:
            values.append(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f'invalid {name}: {directory}: {error}') from error
    return tuple(values)


def require(mapping, keys, label):
    missing = [key for key in keys if key not in mapping]
    if missing:
        raise ValueError(f'{label} missing required fields: {", ".join(missing)}')


def numeric_metric(mapping, key, label):
    value = mapping.get(key)
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f'{label} has invalid positive metric {key}: {value!r}')
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', nargs=2, action='append', required=True)
    parser.add_argument('--seed', type=int, default=20260908)
    args = parser.parse_args()
    metrics = {'p50Ms': [], 'p95Ms': [], 'observedPeakRssBytes': []}
    per_case = {}
    concurrency = None
    seen = set()
    seen_run_ids = set()
    jar_hashes = {}
    try:
      for a_dir, d_dir in args.pair:
        for directory in (a_dir, d_dir):
            resolved = str(Path(directory).resolve())
            if resolved in seen:
                raise ValueError('run directories cannot be reused as independent pairs')
            seen.add(resolved)
        a_env, a_summary, a_mem = load(a_dir)
        d_env, d_summary, d_mem = load(d_dir)
        require(a_env, ('graphSha256', 'image', 'jvmOptions', 'concurrency', 'cpu', 'dockerMemory', 'containerInspect', 'runId', 'variant', 'jarSha256'), 'baseline environment')
        require(d_env, ('graphSha256', 'image', 'jvmOptions', 'concurrency', 'cpu', 'dockerMemory', 'containerInspect', 'runId', 'variant', 'jarSha256'), 'candidate environment')
        require(a_summary, ('manifest', 'overall', 'perCase'), 'baseline summary')
        require(d_summary, ('manifest', 'overall', 'perCase'), 'candidate summary')
        require(a_summary['manifest'], ('when', 'seed', 'querySha256', 'queryMode', 'measurementVersion', 'requestsPerCase', 'corpus'), 'baseline workload manifest')
        require(d_summary['manifest'], ('when', 'seed', 'querySha256', 'queryMode', 'measurementVersion', 'requestsPerCase', 'corpus'), 'candidate workload manifest')
        require(a_mem, ('status', 'observedPeakRssBytes'), 'baseline metrics')
        require(d_mem, ('status', 'observedPeakRssBytes'), 'candidate metrics')
        for key in ('graphSha256', 'image', 'jvmOptions', 'concurrency', 'cpu', 'dockerMemory'):
            if a_env.get(key) != d_env.get(key):
                raise ValueError(f'environment mismatch: {key}')
        for env in (a_env, d_env):
            container_id = (env.get('containerInspect') or {}).get('Id')
            if not container_id:
                raise ValueError('environment missing containerInspect.Id')
            if env['runId'] in seen_run_ids or container_id in seen_run_ids:
                raise ValueError('runId/container ID reused as an independent JVM run')
            seen_run_ids.update((env['runId'], container_id))
            previous_jar = jar_hashes.setdefault(env['variant'], env['jarSha256'])
            if previous_jar != env['jarSha256']:
                raise ValueError(f'jarSha256 mismatch within variant: {env["variant"]}')
        current = a_env['concurrency']
        if concurrency is not None and concurrency != current:
            raise ValueError('all pairs must use one concurrency')
        concurrency = current
        for key in ('when', 'seed', 'querySha256', 'queryMode', 'measurementVersion', 'requestsPerCase', 'corpus'):
            if a_summary['manifest'].get(key) != d_summary['manifest'].get(key):
                raise ValueError(f'workload mismatch: {key}')
        for env, summary, mem in ((a_env, a_summary, a_mem), (d_env, d_summary, d_mem)):
            if env.get('benchmarkExitCode') != 0 or mem.get('status') != 'OBSERVED':
                raise ValueError('failed/incomplete run cannot be included')
            if summary['overall'].get('requests') != summary['overall'].get('successful'):
                raise ValueError('request failures cannot be included')
            for metric in ('p50Ms', 'p95Ms'):
                numeric_metric(summary['overall'], metric, 'overall summary')
            numeric_metric(mem, 'observedPeakRssBytes', 'memory summary')
        for metric in ('p50Ms', 'p95Ms'):
            metrics[metric].append((a_summary['overall'][metric], d_summary['overall'][metric]))
            if set(a_summary['perCase']) != set(d_summary['perCase']):
                raise ValueError('baseline/candidate per-case corpus mismatch')
            for case, base in a_summary['perCase'].items():
                if case not in d_summary['perCase']:
                    raise ValueError(f'candidate missing per-case result: {case}')
                per_case.setdefault(f'{case}:{metric}', []).append((numeric_metric(base, metric, f'baseline {case}'), numeric_metric(d_summary['perCase'][case], metric, f'candidate {case}')))
        metrics['observedPeakRssBytes'].append((a_mem['observedPeakRssBytes'], d_mem['observedPeakRssBytes']))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(dict(concurrency=concurrency,
                          metrics={k: paired_metric(v, args.seed) for k, v in metrics.items()},
                          perCase={k: paired_metric(v, args.seed) for k, v in per_case.items()},
                          finalGate='NOT_EVALUATED: correctness/soak and all concurrency gates are separate'), indent=2))


if __name__ == '__main__':
    main()
