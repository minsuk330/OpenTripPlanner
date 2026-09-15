#!/usr/bin/env python3
"""Run the correctness-only corpus; never interpret its latency as performance data."""
import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import compare_graphql as bench  # noqa: E402

CASES = bench.CASES + [
    ("walk-short", (37.566300, 126.977900), (37.567100, 126.978900)),
    ("boundary-east", (37.400000, 127.395000), (37.566300, 126.977900)),
    ("outside-graph", (0.0, 0.0), (37.566300, 126.977900)),
]
# Frozen after A-only discovery, before any candidate corpus comparison.
# GTFS schema RoutingErrorCode and a1-corpus raw document these outcomes.
EXPECTED_NO_ROUTE_CODES = {"OUTSIDE_BOUNDS"}


def row(output, value):
    output.write(json.dumps(value, ensure_ascii=False) + "\n")
    output.flush()


def fingerprint_rows(path):
    manifest = None
    by_case = {}
    for line in Path(path).read_text().splitlines():
        value = json.loads(line)
        if value.get("type") == "manifest":
            manifest = value
        if value.get("type") == "request":
            by_case.setdefault(value["case"], []).append(value)
    return manifest, by_case


def expected_result(name, result):
    if name == "outside-graph":
        codes = set(result.get("routingErrors") or [])
        return (result.get("status") == "routing_error" and not result.get("fingerprint")
                and bool(codes) and codes <= EXPECTED_NO_ROUTE_CODES,
                "outside-graph requires routing_error, no itinerary, and a known no-route code")
    if name == "walk-short":
        legs = [leg for itinerary in result.get("fingerprint", []) for leg in itinerary.get("legs", [])]
        ok = (result.get('status') == 'routing_error'
              and result.get('routingErrors') == ['WALKING_BETTER_THAN_TRANSIT']
              and bool(legs) and all(leg.get("mode") == "WALK" for leg in legs))
        ok = ok and all(not leg.get("route") and not leg.get("trip") for leg in legs)
        return ok, "walk-short must return only WALK legs with no transit route/trip"
    if name == "boundary-east":
        return (result.get('status') == 'routing_error' and not result.get('fingerprint')
                and result.get('routingErrors') == ['NO_STOPS_IN_RANGE'],
                'boundary-east must reproduce the baseline NO_STOPS_IN_RANGE without an itinerary')
    return result.get("status") == "success", "existing corpus case must succeed"


def compare_baseline(path, manifest, results):
    base_manifest, base_cases = fingerprint_rows(path)
    if not base_manifest:
        return ["baseline manifest missing"]
    problems = []
    for key in ("queryMode", "querySha256", "when", "seed", "expectationVersion"):
        if base_manifest.get(key) != manifest.get(key):
            problems.append(f"baseline manifest mismatch: {key}")
    if base_manifest.get("corpus") != manifest.get("corpus"):
        problems.append("baseline corpus mismatch")
    names = set(case[0] for case in CASES)
    if set(base_cases) != names:
        problems.append(f"baseline cases mismatch: expected {sorted(names)}, got {sorted(base_cases)}")
    def signature(result):
        return json.dumps({'status': result.get('status'), 'fingerprint': result.get('fingerprint'),
                           'routingErrors': sorted(result.get('routingErrors') or [])},
                          sort_keys=True, ensure_ascii=False)
    actual = {}
    for result in results:
        actual.setdefault(result['case'], set()).add(signature(result))
    for name in names:
        baseline_rows = base_cases.get(name, [])
        if len(baseline_rows) != base_manifest.get('requestsPerCase'):
            problems.append(f'baseline request count mismatch: {name}')
        if any(not expected_result(name, result)[0] for result in baseline_rows):
            problems.append(f'baseline contains unexpected result: {name}')
        expected = {signature(r) for r in baseline_rows}
        if len(expected) != 1:
            problems.append(f"baseline unstable or lacks success for {name}")
        elif actual.get(name) != expected:
            problems.append(f"fingerprint mismatch: {name}")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:18083")
    parser.add_argument("--raw-output", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--compare-to")
    parser.add_argument("--requests-per-case", type=int, default=2)
    args = parser.parse_args()
    if args.requests_per_case < 1:
        parser.error("requests-per-case must be positive")
    corpus = [{"name": n, "origin": list(o), "destination": list(d)} for n, o, d in CASES]
    manifest = {"type": "manifest", "baseUrl": args.base_url, "runId": args.run_id,
                "variant": args.variant, "queryMode": "correctness",
                "querySha256": __import__("hashlib").sha256(bench.CORRECTNESS_QUERY.encode()).hexdigest(),
                "requestsPerCase": args.requests_per_case, "corpus": corpus,
                "when": "2026-09-08T08:00:00+09:00", "seed": None,
                "expectationVersion": 2,
                "startedAt": bench.now_utc()}
    output = Path(args.raw_output).open("x")
    row(output, manifest)
    row(output, {"type": "marker", "phase": "measured", "event": "start", "timestamp": bench.now_utc(), "runId": args.run_id})
    results = []
    for case in CASES:
        for ordinal in range(args.requests_per_case):
            result = bench.request(args.base_url, case, ordinal, "2026-09-08T08:00:00+09:00", 90,
                                   phase="measured", run_id=args.run_id, variant=args.variant,
                                   concurrency=1, request_id=f"{args.run_id}-measured-{case[0]}-{ordinal:03d}",
                                   queued_at=bench.now_utc(), queued_monotonic=time.perf_counter(),
                                   query_mode="correctness")
            results.append(result)
            row(output, result)
    row(output, {"type": "marker", "phase": "measured", "event": "end", "timestamp": bench.now_utc(), "runId": args.run_id})
    output.close()
    problems = []
    for result in results:
        ok, reason = expected_result(result["case"], result)
        if not ok:
            problems.append(f"{result['case']} request {result['requestId']}: {reason}; status={result.get('status')} errors={result.get('routingErrors')}")
    if args.compare_to:
        problems.extend(compare_baseline(args.compare_to, manifest, results))
    summary = {"manifest": manifest, "requests": len(results),
               "statuses": {s: sum(r.get("status") == s for r in results) for s in sorted({r.get("status") for r in results})},
               "validationErrors": problems, "rawOutput": str(Path(args.raw_output).resolve()),
               "latencyInterpretation": "not measured for performance"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
