#!/usr/bin/env python3
"""Run a reproducible OTP GraphQL workload and verify itinerary fingerprints.

Every request is retained in JSONL. Summary percentiles use successful requests only, so an
error can never be counted as a deceptively quick result.
"""

import argparse
import math
import hashlib
import json
import random
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

CASES = [
    ("cityhall-gangnam", (37.5663, 126.9779), (37.4979, 127.0276)),
    ("cheonggye-sadang", (37.569147, 126.978647), (37.487272, 126.983399)),
    ("bupyeong-seoul", (37.4894, 126.7246), (37.5547, 126.9707)),
    ("bupyeong-gangnam", (37.4894, 126.7246), (37.4979, 127.0276)),
]


def load_cases(path):
    """Load a fixed case corpus for a reduced graph without changing defaults."""
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("cases file must contain a non-empty JSON array")
    cases = []
    names = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each case must be an object")
        name = row.get("name")
        origin = row.get("origin")
        destination = row.get("destination")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError(f"invalid or duplicate case name: {name!r}")
        if not (
            isinstance(origin, list) and len(origin) == 2
            and isinstance(destination, list) and len(destination) == 2
            and all(isinstance(value, (int, float)) for value in origin + destination)
        ):
            raise ValueError(f"case {name!r} must have numeric [lat, lon] origin/destination")
        names.add(name)
        cases.append((name, tuple(origin), tuple(destination)))
    return cases
PERFORMANCE_QUERY = """
query ($origin: PlanLabeledLocationInput!, $destination: PlanLabeledLocationInput!, $when: OffsetDateTime!) {
  planConnection(
    origin: $origin
    destination: $destination
    dateTime: { earliestDeparture: $when }
    first: 3
  ) {
    edges {
      node {
        duration
        numberOfTransfers
        legs { mode route { shortName } from { name } to { name } }
      }
    }
    routingErrors { code }
  }
}
"""

# Keep the performance query stable.  This expanded query is intentionally opt-in:
# it is a correctness corpus, not a latency comparison workload.
CORRECTNESS_QUERY = """
query ($origin: PlanLabeledLocationInput!, $destination: PlanLabeledLocationInput!, $when: OffsetDateTime!) {
  planConnection(origin: $origin, destination: $destination, dateTime: { earliestDeparture: $when }, first: 3) {
    edges { node {
      start end duration generalizedCost waitingTime walkDistance numberOfTransfers
      legs {
        mode duration distance start { scheduledTime estimated { time delay } }
        end { scheduledTime estimated { time delay } }
        from { name lat lon stop { gtfsId code name platformCode parentStation { gtfsId name } } }
        to { name lat lon stop { gtfsId code name } }
        route { gtfsId shortName longName mode }
        trip { gtfsId tripHeadsign route { gtfsId } }
        legGeometry { points length }
      }
    } }
    routingErrors { code }
  }
}
"""
QUERIES = {"performance": PERFORMANCE_QUERY, "correctness": CORRECTNESS_QUERY}
MEASUREMENT_VERSION = 2


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def itinerary_fingerprint(plan, *, full=False):
    for edge in plan.get("edges") or []:
        node = edge["node"]
        if not isinstance(node.get("legs"), list) or not node["legs"]:
            raise ValueError("missing legs")
        if node.get("duration") is None or node.get("numberOfTransfers") is None:
            raise ValueError("missing itinerary fields")
        if any(not isinstance(leg, dict) or not leg.get("mode") for leg in node["legs"]):
            raise ValueError("missing leg fields")
    if full:
        # Compare every field requested by the correctness query, including coordinates,
        # route/stop IDs, geometry length and times; do not silently drop new query fields.
        return [edge["node"] for edge in plan.get("edges") or []]
    fingerprints = []
    for edge in plan.get("edges") or []:
        itinerary = edge["node"]
        fingerprints.append(
            {
                "duration": itinerary.get("duration"),
                "transfers": itinerary.get("numberOfTransfers"),
                "legs": [
                    {
                        "id": leg.get("id") if full else None,
                        "mode": leg.get("mode"),
                        "route": (leg.get("route") or {}).get("shortName"),
                        "routeId": (leg.get("route") or {}).get("gtfsId") if full else None,
                        "tripId": (leg.get("trip") or {}).get("gtfsId") if full else None,
                        "from": (leg.get("from") or leg.get("fromPlace") or {}).get("name"),
                        "to": (leg.get("to") or leg.get("toPlace") or {}).get("name"),
                        **({
                            "start": leg.get("start"),
                            "end": leg.get("end"),
                            "distance": leg.get("distance"),
                            "fromStopId": ((leg.get("from") or {}).get("stop") or {}).get("gtfsId"),
                            "toStopId": ((leg.get("to") or {}).get("stop") or {}).get("gtfsId"),
                            "geometry": (leg.get("legGeometry") or {}).get("points"),
                        } if full else {}),
                    }
                    for leg in itinerary["legs"]
                ],
                        **({
                    "start": itinerary.get("start"),
                    "end": itinerary.get("end"),
                    "walkDistance": itinerary.get("walkDistance"),
                    "waitingTime": itinerary.get("waitingTime"),
                } if full else {}),
            }
        )
        if not full:
            for leg in fingerprints[-1]["legs"]:
                leg.pop("id", None)
    return fingerprints


def request(
    base_url,
    case,
    case_ordinal,
    when,
    timeout,
    *,
    phase,
    run_id,
    variant,
    concurrency,
    request_id,
    queued_at,
    queued_monotonic,
    query_mode="performance",
):
    name, origin, destination = case
    body = json.dumps(
        {
            "query": QUERIES[query_mode],
            "variables": {
                "origin": {"location": {"coordinate": {"latitude": origin[0], "longitude": origin[1]}}},
                "destination": {"location": {"coordinate": {"latitude": destination[0], "longitude": destination[1]}}},
                "when": when,
            },
        }
    ).encode()
    started = time.perf_counter()
    response_received = None
    result = {
        "type": "request",
        "measurementVersion": MEASUREMENT_VERSION,
        "runId": run_id,
        "variant": variant,
        "phase": phase,
        "requestId": request_id,
        "concurrency": concurrency,
        "startedAt": now_utc(),
        "queuedAt": queued_at,
        "case": name,
        "caseOrdinal": case_ordinal,
    }
    try:
        with urlopen(
            Request(
                f"{base_url}/otp/routers/default/index/graphql",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            ),
            timeout=timeout,
        ) as response:
            result["http"] = response.status
            raw_body = response.read()
            response_received = time.perf_counter()
            result["responseBody"] = raw_body.decode("utf-8", errors="replace")
            payload = json.loads(raw_body)
            result["responsePayload"] = payload
    except HTTPError as error:
        raw_error_body = error.read()
        response_received = time.perf_counter()
        body = raw_error_body.decode("utf-8", errors="replace")
        result.update({"http": error.code, "status": "http_error", "error": str(error), "responseBody": body})
    except json.JSONDecodeError as error:
        result.update({"http": result.get("http"), "status": "malformed_json", "error": str(error)})
    except (TimeoutError, URLError) as error:
        result.update({"http": None, "status": "timeout" if isinstance(error, TimeoutError) else "transport_error", "error": str(error)})
    except Exception as error:  # noqa: BLE001 - benchmark must report failures
        result.update({"http": None, "status": "transport_error", "error": str(error)})
    else:
        result.update(classify_payload(payload, full=query_mode == "correctness"))
    finished = time.perf_counter()
    result["elapsedMs"] = round(((response_received or finished) - started) * 1000, 3)
    result["clientProcessingMs"] = round((finished - response_received) * 1000, 3) if response_received else None
    result["queueWaitMs"] = round((started - queued_monotonic) * 1000, 3)
    result["finishedAt"] = now_utc()
    return result


def classify_payload(payload, *, full=False):
    """Classify every malformed/partial GraphQL shape without losing the raw payload."""
    if not isinstance(payload, dict):
        return {"status": "malformed_payload", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    graphql_errors = payload.get("errors") or []
    if graphql_errors:
        return {"status": "graphql_error", "graphqlErrors": graphql_errors, "routingErrors": [], "fingerprint": []}
    data = payload.get("data")
    plan = data.get("planConnection") if isinstance(data, dict) else None
    if plan is None:
        return {"status": "null_data" if data is None else "missing_plan", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    if not isinstance(plan, dict) or not isinstance(plan.get("edges"), list):
        return {"status": "partial_response", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    edges = plan["edges"]
    if any(not isinstance(edge, dict) or not isinstance(edge.get("node"), dict) for edge in edges):
        return {"status": "partial_response", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    routing_errors = plan.get("routingErrors") or []
    if not isinstance(routing_errors, list):
        return {"status": "partial_response", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    try:
        fingerprint = itinerary_fingerprint(plan, full=full)
    except (KeyError, TypeError, AttributeError, ValueError):
        return {"status": "partial_response", "graphqlErrors": [], "routingErrors": [], "fingerprint": []}
    if routing_errors:
        status = "routing_error"
    elif not fingerprint:
        status = "empty_itinerary"
    else:
        status = "success"
    return {
        "status": status,
        "graphqlErrors": [],
        "routingErrors": [error.get("code") if isinstance(error, dict) else str(error) for error in routing_errors],
        "fingerprint": fingerprint,
    }


def workload(requests_per_case, seed, cases=CASES):
    work = []
    for case in cases:
        for ordinal in range(requests_per_case):
            work.append((case, ordinal))
    random.Random(seed).shuffle(work)
    return work


def run_workload(base_url, concurrency, requests_per_case, seed, when, timeout, *, phase, run_id, variant, query_mode="performance", on_result=None, cases=CASES):
    work = workload(requests_per_case, seed, cases)
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = []
        for request_ordinal, (case, case_ordinal) in enumerate(work):
            queued_at = now_utc()
            queued_monotonic = time.perf_counter()
            futures.append(
                executor.submit(
                    request,
                    base_url,
                    case,
                    case_ordinal,
                    when,
                    timeout,
                    phase=phase,
                    run_id=run_id,
                    variant=variant,
                    concurrency=concurrency,
                    request_id=f"{run_id}-{phase}-{request_ordinal:05d}",
                    queued_at=queued_at,
                    queued_monotonic=queued_monotonic,
                    query_mode=query_mode,
                )
            )
        results = []
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if on_result:
                on_result(result)
        return results


def percentile(values, percentile_value):
    """Empirical nearest-rank percentile; never extrapolates beyond an observed sample."""
    values = sorted(values)
    if not values:
        return None
    if not 0 <= percentile_value <= 100:
        raise ValueError("percentile must be between 0 and 100")
    rank = max(1, math.ceil(len(values) * percentile_value / 100))
    return values[rank - 1]


def latency_summary(results):
    successful = [row["elapsedMs"] for row in results if row["status"] == "success"]
    statuses = Counter(row["status"] for row in results)
    return {
        "requests": len(results),
        "successful": len(successful),
        "statusCounts": dict(sorted(statuses.items())),
        "p50Ms": round(percentile(successful, 50), 3) if successful else None,
        "p95Ms": round(percentile(successful, 95), 3) if successful else None,
    }


def per_case_summary(results, cases=CASES):
    grouped = defaultdict(list)
    for result in results:
        grouped[result["case"]].append(result)
    return {case: latency_summary(grouped[case]) for case, *_ in cases}


def baseline_fingerprints(path):
    by_case = defaultdict(set)
    manifest = None
    for line in Path(path).read_text().splitlines():
        row = json.loads(line)
        if row.get("type") == "manifest":
            manifest = row
        if row.get("type") == "request" and row.get("status") == "success":
            by_case[row["case"]].add(json.dumps(row["fingerprint"], sort_keys=True))
    return manifest, by_case


def compare_to_baseline(results, path, manifest=None, cases=CASES):
    baseline_manifest, expected = baseline_fingerprints(path)
    mismatches = []
    unstable = {case: len(values) for case, values in expected.items() if len(values) != 1}
    for result in results:
        if result["status"] != "success":
            continue
        actual = json.dumps(result["fingerprint"], sort_keys=True)
        if actual not in expected.get(result["case"], set()):
            mismatches.append(
                {
                    "case": result["case"],
                    "caseOrdinal": result["caseOrdinal"],
                    "actual": result["fingerprint"],
                }
            )
    compatibility = {}
    if manifest and baseline_manifest:
        for key in ("seed", "when", "concurrency", "queryMode", "querySha256", "measurementVersion", "corpus"):
            if baseline_manifest.get(key) != manifest.get(key):
                compatibility[key] = {"baseline": baseline_manifest.get(key), "actual": manifest.get(key)}
    if manifest and baseline_manifest is None:
        compatibility["manifest"] = {"baseline": None, "actual": "present"}
    missing_cases = sorted(set(case for case, *_ in cases) - set(expected))
    return {
        "baselineUnstableCases": unstable,
        "mismatchCount": len(mismatches),
        "mismatches": mismatches[:10],
        "missingBaselineCases": missing_cases,
        "manifestMismatch": compatibility,
        "baselineManifest": baseline_manifest,
    }


def warmup_is_stable(results, window_size=100, tolerance=0.05):
    """Return whether the last three full windows have p50 within tolerance."""
    if any(row.get("status") != "success" for row in results):
        return False
    successful = [row["elapsedMs"] for row in results]
    if len(successful) < window_size * 3:
        return False
    windows = [successful[-window_size * i : -window_size * (i - 1) if i > 1 else None] for i in (3, 2, 1)]
    p50s = [percentile(window, 50) for window in windows]
    center = statistics.median(p50s)
    return min(p50s) > 0 and max(p50s) / min(p50s) - 1 <= tolerance


def write_row(output, row):
    output.write(json.dumps(row, ensure_ascii=False) + "\n")
    output.flush()


def git_revision():
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"], text=True, capture_output=True, check=False
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:18081")
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 4), default=1)
    parser.add_argument("--warmup-per-case", type=int, default=25)
    parser.add_argument("--requests-per-case", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20260908)
    parser.add_argument("--when", default="2026-09-08T08:00:00+09:00")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--raw-output", required=True)
    parser.add_argument("--compare-to")
    parser.add_argument("--cases-file", help="JSON array of {name, origin:[lat,lon], destination:[lat,lon]} objects")
    parser.add_argument("--run-id", default=f"run-{int(time.time())}")
    parser.add_argument("--variant", default="unknown")
    parser.add_argument("--query-mode", choices=tuple(QUERIES), default="performance")
    parser.add_argument("--require-warmup-stability", action="store_true")
    parser.add_argument("--warmup-stability-window", type=int, default=100)
    parser.add_argument("--warmup-stability-tolerance", type=float, default=0.05)
    parser.add_argument("--warmup-stability-timeout-seconds", type=int, default=600)
    args = parser.parse_args()
    cases = load_cases(args.cases_file) if args.cases_file else CASES

    if args.warmup_per_case < 0 or args.requests_per_case < 1 or args.warmup_stability_window < 1:
        parser.error("warmup-per-case must be >= 0 and requests-per-case must be >= 1")

    manifest = {
        "baseUrl": args.base_url, "concurrency": args.concurrency, "when": args.when,
        "seed": args.seed, "warmupPerCase": args.warmup_per_case,
        "requestsPerCase": args.requests_per_case, "runId": args.run_id,
        "variant": args.variant, "queryMode": args.query_mode, "measurementVersion": MEASUREMENT_VERSION,
        "corpus": [{"name": name, "origin": list(origin), "destination": list(destination)} for name, origin, destination in cases],
        "casesFile": str(Path(args.cases_file).resolve()) if args.cases_file else None,
        "gitRevision": git_revision(),
        "querySha256": hashlib.sha256(QUERIES[args.query_mode].encode()).hexdigest(),
        "startedAt": now_utc(),
    }
    output = Path(args.raw_output).open("w")
    write_row(output, {"type": "manifest", **manifest})
    started_wall = time.monotonic()
    write_row(output, {"type": "marker", "phase": "warmup", "event": "start", "timestamp": now_utc(), "runId": args.run_id})

    warmup = run_workload(
        args.base_url,
        args.concurrency,
        args.warmup_per_case,
        args.seed,
        args.when,
        args.timeout,
        phase="warmup",
        run_id=args.run_id,
        variant=args.variant,
        query_mode=args.query_mode,
        cases=cases,
        on_result=lambda row: write_row(output, row),
    )
    stable = warmup_is_stable(warmup, args.warmup_stability_window, args.warmup_stability_tolerance)
    write_row(output, {"type": "marker", "phase": "warmup", "event": "end", "timestamp": now_utc(), "runId": args.run_id, "stable": stable})
    if any(row.get("status") != "success" for row in warmup):
        output.close()
        parser.error("warmup contained request errors")
    window = 0
    while args.require_warmup_stability and (len(warmup) < 100 or not stable):
        if time.monotonic() - started_wall >= args.warmup_stability_timeout_seconds:
            output.close()
            parser.error("warmup did not stabilize before timeout")
        window += 1
        phase = f"warmup-window-{window}"
        write_row(output, {"type": "marker", "phase": phase, "event": "start", "timestamp": now_utc(), "runId": args.run_id})
        extra = run_workload(
            args.base_url, args.concurrency,
            max(1, -(-args.warmup_stability_window // len(cases))),
            args.seed + window, args.when, args.timeout,
            phase=phase, run_id=args.run_id, variant=args.variant,
            query_mode=args.query_mode, on_result=lambda row: write_row(output, row),
            cases=cases,
        )
        warmup.extend(extra)
        if any(row.get("status") != "success" for row in extra):
            output.close()
            parser.error("warmup contained request errors")
        stable = warmup_is_stable(warmup, args.warmup_stability_window, args.warmup_stability_tolerance)
        write_row(output, {"type": "marker", "phase": phase, "event": "end", "timestamp": now_utc(), "runId": args.run_id, "stable": stable})
    if args.require_warmup_stability and time.monotonic() - started_wall >= args.warmup_stability_timeout_seconds:
        output.close()
        parser.error("warmup stabilization exceeded timeout")

    write_row(output, {"type": "marker", "phase": "measured", "event": "start", "timestamp": now_utc(), "runId": args.run_id})
    measured = run_workload(
        args.base_url,
        args.concurrency,
        args.requests_per_case,
        args.seed,
        args.when,
        args.timeout,
        phase="measured",
        run_id=args.run_id,
        variant=args.variant,
        query_mode=args.query_mode,
        cases=cases,
        on_result=lambda row: write_row(output, row),
    )
    write_row(output, {"type": "marker", "phase": "measured", "event": "end", "timestamp": now_utc(), "runId": args.run_id})
    manifest["finishedAt"] = now_utc()
    output.close()
    comparison = compare_to_baseline(measured, args.compare_to, manifest, cases) if args.compare_to else None
    summary = {
        "manifest": manifest,
        "warmup": latency_summary(warmup),
        "overall": latency_summary(measured),
        "perCase": per_case_summary(measured, cases),
        "comparison": comparison,
        "rawOutput": str(Path(args.raw_output).resolve()),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    failures = summary["overall"]["requests"] != summary["overall"]["successful"]
    mismatches = comparison and (
        comparison["mismatchCount"]
        or comparison["baselineUnstableCases"]
        or comparison["missingBaselineCases"]
        or comparison["manifestMismatch"]
    )
    return 1 if failures or mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
