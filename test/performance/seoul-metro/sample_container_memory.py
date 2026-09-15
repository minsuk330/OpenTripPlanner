#!/usr/bin/env python3
"""Sample Docker container memory while a benchmark is running.

The values are container-level memory metrics, not a replacement for in-process allocation or
post-GC heap measurements. Each raw sample is retained so the observed peak can be recalculated.
"""

import argparse
import csv
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

UNITS = {"b": 1, "kb": 1_000, "mb": 1_000_000, "gb": 1_000_000_000, "kib": 1024, "mib": 1024**2, "gib": 1024**3}


def bytes_from_docker(value):
    match = re.fullmatch(r"([0-9.]+)([a-zA-Z]+)", value.strip())
    if not match or match.group(2).lower() not in UNITS:
        raise ValueError(f"Unexpected Docker memory value: {value!r}")
    return round(float(match.group(1)) * UNITS[match.group(2).lower()])


def sample(container):
    completed = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or f"docker stats exited {completed.returncode}")
    used, limit = (part.strip() for part in completed.stdout.strip().split("/", 1))
    return bytes_from_docker(used), bytes_from_docker(limit)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--container", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--interval-seconds", type=float, default=0.5)
    parser.add_argument("--duration-seconds", type=float, required=True)
    args = parser.parse_args()
    if args.interval_seconds <= 0 or args.duration_seconds <= 0:
        parser.error("interval-seconds and duration-seconds must be positive")

    output = Path(args.output)
    deadline = time.monotonic() + args.duration_seconds
    with output.open("w", newline="") as raw:
        writer = csv.DictWriter(raw, fieldnames=("observedAt", "usedBytes", "limitBytes", "error"))
        writer.writeheader()
        while time.monotonic() < deadline:
            row = {"observedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
            try:
                row["usedBytes"], row["limitBytes"] = sample(args.container)
                row["error"] = ""
            except Exception as error:  # noqa: BLE001 - raw measurement must expose collection failures
                row.update({"usedBytes": "", "limitBytes": "", "error": str(error)})
            writer.writerow(row)
            raw.flush()
            time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
