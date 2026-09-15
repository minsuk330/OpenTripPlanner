# Seoul metro optimization benchmark

This directory records the reproducible Phase 0 baseline and the result contract for the
Phase 1-3 routing optimizations in this fork. The benchmark is intentionally kept outside the
production graph build: it must prove that an optimization changes allocation/latency without
changing the returned itineraries.

## Fixed input

- OTP fork commit before optimization: `02c0b4b537eb07bb0b284726397821682248fe20`
- Graph: `/private/tmp/otp-seoul-dev-graph/graph.obj`
- Graph SHA-256: `8b597d8bbc1c8588acf0c829735da7ff22ea9d160bd7cb272e23a11ea3002385`
- Region: Seoul metropolitan graph used by the existing OTP 2.9.0 comparison
- Search timestamp: `2026-09-08T08:00:00+09:00`
- API: `POST /otp/routers/default/index/graphql`
- JVM: Java 25, `-Xmx3500m`, `-XX:+UseStringDeduplication`

The four representative origin/destination pairs are:

| Case | Origin | Destination |
| --- | --- | --- |
| cityhall-gangnam | 37.5663, 126.9779 | 37.4979, 127.0276 |
| cheonggye-sadang | 37.569147, 126.978647 | 37.487272, 126.983399 |
| bupyeong-seoul | 37.4894, 126.7246 | 37.5547, 126.9707 |
| bupyeong-gangnam | 37.4894, 126.7246 | 37.4979, 127.0276 |

Run all four cases at concurrency `1`, `2`, and `4`. The current runner defaults to 25 warm-up
requests and 100 measured requests per case. Warm-up and measured rows are both retained in
JSONL. Record median and p95 latency, successful itinerary count, number of transfers, leg
mode/route fingerprint, process RSS, heap used, GC count, and total/max pause.

## Result invariants

The simple performance fingerprint is a smoke check, not the final correctness gate.
Use the separate `--query-mode correctness` query to include route/trip/stop identity,
times and geometry. All requested itineraries must match; HTTP 200 alone is insufficient.
The four existing OD pairs are not yet the expanded walking/boundary/no-route corpus.

## Recorded baseline

The unmodified dev JAR was exercised on the fixed graph with five warm-up rounds and five measured
rounds. The median/p95 wall times were **566/574 ms (concurrency 1), 780/932 ms (concurrency 2),
and 960/1,629 ms (concurrency 4)**. Every request returned HTTP 200 with three itineraries.
These numbers are a comparison anchor, not an SLO: the process was measured in a separate run
from the optimized JAR and host scheduling noise remains.

The baseline top-itinerary fingerprints were:

- cityhall-gangnam: 1,878 s, 2 transfers, bus 472 → bus 741 → bus 640
- cheonggye-sadang: 2,438 s, 1 transfer, bus 1711 → subway line 4
- bupyeong-seoul: 4,121 s, 0 transfers, subway line 1
- bupyeong-gangnam: 4,698 s, 1 transfer, subway line 1 → bus 640

The optimized build must reproduce these fingerprints for the same graph and timestamp before
any latency or allocation claim is made.

Historical exploratory evidence used classes injected into a shaded JAR because the clean Maven
package was then blocked by an unavailable OSGeo artifact. That artifact workaround is not valid
for the final gate. The current source builds produce normal shaded JARs:

- baseline A (`02c0b4b537eb07bb0b284726397821682248fe20`):
  SHA-256 `914d9a58c016d2ff1a697e2d6fb8d9d8dec7d93dada747d8162acd8a3da225b1`
- candidate D (`codex/otp-phase0-3`):
  SHA-256 `4464a88b31c9cf04753295104ce338afe20811f6f2c40c13b3a672109709b379`

The earlier injected-JAR measurements (**784/970 ms (1), 772/1,019 ms (2), and 957/1,337 ms
(4)**) remain exploratory only. They matched the recorded fingerprints, but they do not justify a
latency or memory claim. The normal-JAR A/A and A/D measurements must be rerun with the current
runner before any final conclusion.

## Current execution status

- **Phase 0:** normal Maven A/D JAR hashes are recorded above. Full source/build provenance
  and corpus manifest still require completion; this is not a claim of a fresh clean rebuild.
- **Phase 1:** `compare_graphql.py` now records warm-up/measured rows, run/variant/request IDs,
  queue wait, and Git revision. A/A, failure fixtures, and automatic RSS/GC correlation remain.
- **Phase 2:** B lazily filters `TripTimes`/`FrequencyEntry` lists and C builds the per-stop
  pattern index with exact-size primitive arrays in two passes. Unit tests pass. Existing c4
  exploration did not meet the final 5% RSS+p50+p95 gate.
- **Phase 3:** exploratory JFR exists, but recording windows/JVM warmup differed. GC counts
  cannot be directly compared. D adoption/rejection is INCONCLUSIVE, not proven regression.
- **Phase 4:** not started. Any new candidate must be profile-driven and pass the full
  concurrency 1/2/4, five independent JVM, correctness, and soak contract.

The benchmark is not a claim that the optimized code is faster until the same workload has been
measured on both JARs. The search-result invariant is the primary correctness gate; GC/RSS and
latency are secondary measurements.

## Repaired measurement workflow

`run_isolated.py` starts exactly one new JVM per invocation and only removes the container
it created. Supply an unused output directory. It archives JAR/graph hashes, JVM and Docker
environment, exact measurement-script copies/hashes, request JSONL, memory JSONL, and GC logs.
Other services must not create uncontrolled CPU/memory load during a comparison.

The wrapper exposes the child benchmark's warm-up gate directly. For a screening run use a small
`--requests-per-case`; for the final contract use `--warmup-per-case` at least 100,
`--requests-per-case` 100, `--require-warmup-stability`, and the default three 100-request windows
within 600 seconds. The selected values are written to `environment.json` and the benchmark command.

```sh
python3 -B test/performance/seoul-metro/run_isolated.py \
  --jar /private/tmp/otp-baseline/otp-shaded/target/otp-shaded-2.10.0-SNAPSHOT.jar \
  --graph /private/tmp/otp-seoul-dev-graph/graph.obj \
  --output-dir /private/tmp/otp-example-a1 --run-id example-a1 --variant A \
  --concurrency 1 --warmup-per-case 25 --requests-per-case 20 \
  --require-warmup-stability --warmup-stability-window 40
python3 -B test/performance/seoul-metro/summarize_run.py /private/tmp/otp-example-a1
python3 -B -m unittest discover -s test/performance/seoul-metro -p 'test_*.py'
```

`collect_process_memory.py` samples Java PID RSS via `/proc` with a requested 100ms interval.
Actual timestamp gaps are reported. Cgroup current/lifetime peak/anon/file values are separate;
the old `sample_container_memory.py` Docker stats values are not process RSS.
`summarize_run.py` selects the measured interval using markers and reports completed GC pauses,
not lifetime GC totals. An observed RSS peak is not an exact continuous-time maximum.
Missing before/after memory coverage or markers makes the summary INCOMPLETE.

`run_isolated.py` also records `collectorExitBeforeCleanup`, `collectorExitAfterStop`,
`containerStateAfterBenchmark`, and `containerStateAfterStop` in `environment.json`. These fields
distinguish an RSS collector failure from an OTP process/container exit (including `OOMKilled`).

For diagnostic-only allocation profiling, add `--jfr-settings profile --jfr-file allocation.jfr`.
JFR adds overhead and must not be used for latency gates. GC screening can use `--gc zgc` or
`--no-string-deduplication`; these JVM options are reported separately and are not code
optimization evidence.

Start with A/A and correctness validation, not a final five-pair claim. See Nexroute's
`docs/plan/otp-code-optimization/handoffs/MEASUREMENT-REPAIR.md` for this execution's limits.
