#!/usr/bin/env python3
"""Stream Linux OTP PID RSS and cgroup v2 accounting over one docker exec.

Start before warmup; select the measured interval using request-log markers later.
100ms is the requested cadence, not a guarantee: observed timestamps are retained.
Never substitute container memory for missing RSS. PID must be the Java process.
"""
import argparse
import json
import subprocess
from datetime import datetime, timezone

SCRIPT = r'''
pid="$1"
interval="$2"
while test -r "/proc/$pid/status"; do
  stamp=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
  rss=$(awk '$1 == "VmRSS:" {print $2}' "/proc/$pid/status")
  current=NA; peak=NA; anon=NA; file=NA
  if test -r /sys/fs/cgroup/memory.current; then read -r current < /sys/fs/cgroup/memory.current; fi
  if test -r /sys/fs/cgroup/memory.peak; then read -r peak < /sys/fs/cgroup/memory.peak; fi
  if test -r /sys/fs/cgroup/memory.stat; then
    while read -r key value; do
      case "$key" in anon) anon=$value;; file) file=$value;; esac
    done < /sys/fs/cgroup/memory.stat
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$stamp" "${rss:-NA}" "$current" "$peak" "$anon" "$file"
  sleep "$interval"
done
'''


def parse_sample(line, run_id):
    stamp, rss, current, peak, anon, file_bytes = line.rstrip('\n').split('\t')
    def number(value, scale=1):
        return None if value == 'NA' else int(value) * scale
    row = dict(type='memory', runId=run_id, observedAt=stamp,
               rssBytes=number(rss, 1024), containerCurrentBytes=number(current),
               containerLifetimePeakBytes=number(peak), containerAnonBytes=number(anon),
               containerFileBytes=number(file_bytes))
    row['error'] = 'missing_process_rss' if row['rssBytes'] is None else None
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container', required=True)
    parser.add_argument('--pid', type=int, default=1)
    parser.add_argument('--interval-seconds', type=float, default=0.1)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    if args.pid < 1 or args.interval_seconds <= 0:
        parser.error('pid and interval must be positive')
    # With docker run ... java ..., Java is PID 1. Fail for an accidental shell PID.
    process_name = subprocess.check_output(
        ['docker', 'exec', args.container, 'cat', f'/proc/{args.pid}/comm'], text=True).strip()
    if process_name != 'java':
        parser.error(f'PID {args.pid} is {process_name!r}, not java')
    child = subprocess.Popen(['docker', 'exec', args.container, 'sh', '-c', SCRIPT,
                              'collector', str(args.pid), str(args.interval_seconds)],
                             stdout=subprocess.PIPE, text=True)
    try:
        with open(args.output, 'x') as output:
            for line in child.stdout:
                try:
                    row = parse_sample(line, args.run_id)
                except (ValueError, TypeError) as error:
                    row = dict(type='memory', runId=args.run_id,
                               observedAt=datetime.now(timezone.utc).isoformat(),
                               rssBytes=None, error=str(error), raw=line)
                output.write(json.dumps(row) + '\n')
                output.flush()
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait()
    return child.returncode


if __name__ == '__main__':
    raise SystemExit(main())
