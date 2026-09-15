#!/usr/bin/env python3
"""Correlate measured markers with process RSS and completed GC pauses.

Observed peak only; cgroup lifetime peak is never treated as the run's peak RSS.
GC pauses crossing the start boundary are excluded and counted explicitly.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import statistics


def epoch(value):
    value = re.sub(r'([+-]\d{2})(\d{2})$', r'\1:\2', value.replace('Z', '+00:00'))
    value = re.sub(r'(\.\d{6})\d+', r'\1', value)
    return datetime.fromisoformat(value).timestamp()


def summarize(requests, memory, gc_text):
    marker_values = {}
    for row in requests:
        if row.get('type') != 'marker' or row.get('phase') != 'measured':
            continue
        event = row.get('event')
        timestamp = row.get('timestamp')
        if event not in ('start', 'end') or not timestamp:
            continue
        try:
            marker_values.setdefault(event, []).append(epoch(timestamp))
        except (AttributeError, TypeError, ValueError):
            return {'status': 'INCOMPLETE', 'reason': 'invalid_measured_marker_timestamp'}
    if set(marker_values) != {'start', 'end'}:
        return {'status': 'INCOMPLETE', 'reason': 'missing_measured_markers'}
    if any(len(values) != 1 for values in marker_values.values()):
        return {'status': 'INCOMPLETE', 'reason': 'duplicate_measured_markers'}
    start, end = marker_values['start'][0], marker_values['end'][0]
    if start >= end:
        return {'status': 'INCOMPLETE', 'reason': 'invalid_measured_interval'}
    samples = [row for row in memory if row.get('type') == 'memory']
    timestamped = []
    invalid_samples = 0
    for row in samples:
        try:
            timestamped.append((row, epoch(row['observedAt'])))
        except (KeyError, AttributeError, TypeError, ValueError):
            invalid_samples += 1
    timed = [row for row, stamp in timestamped if start <= stamp <= end]
    rss = [row['rssBytes'] for row in timed if row.get('rssBytes') is not None and not row.get('error')]
    before = [row for row, stamp in timestamped if stamp <= start and row.get('rssBytes') is not None]
    after = [row for row, stamp in timestamped if stamp >= end and row.get('rssBytes') is not None]
    stamps = [stamp for row, stamp in timestamped if start <= stamp <= end]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    # Collection-quality gate, not a new performance target. Allow scheduling jitter
    # up to 500ms but reject longer blind spots instead of presenting a credible peak.
    boundary_gaps = ([stamps[0] - start, end - stamps[-1]] if stamps else [end-start])
    max_gap = max(gaps + boundary_gaps)
    enough_samples = len(rss) >= max(1, int((end-start) / 0.5))
    idle = before[-1]['rssBytes'] if before else None
    pauses, heaps, boundary, unparsed = [], [], 0, 0
    for line in gc_text.splitlines():
        stamp = re.match(r'\[([^]]+)\]', line)
        pause = re.search(r'GC\(\d+\).*Pause .* ([\d.]+)ms$', line)
        if not stamp or not pause:
            if 'Pause ' in line and re.search(r'\[gc\s*\]', line):
                unparsed += 1
            continue
        try:
            finish = epoch(stamp[1])
        except (AttributeError, TypeError, ValueError):
            unparsed += 1
            continue
        duration = float(pause[1])
        if start <= finish <= end:
            if finish - duration / 1000 < start:
                boundary += 1
                continue
            pauses.append(duration)
            heap = re.search(r'->([\d.]+)([KMG])\(', line)
            if heap:
                heaps.append(float(heap[1]) * {'K': 1024, 'M': 1024**2, 'G': 1024**3}[heap[2]])
    errors = invalid_samples + sum(bool(row.get('error')) or row.get('rssBytes') is None for row in timed)
    return dict(status='OBSERVED' if rss and before and after and not errors and enough_samples
                and max_gap <= 0.5 and not unparsed else 'INCOMPLETE',
                measuredStart=start, measuredEnd=end, durationSeconds=end-start,
                memorySamples=len(timed), memoryErrors=errors,
                coverageBefore=bool(before), coverageAfter=bool(after),
                medianSampleIntervalSeconds=statistics.median(gaps) if gaps else None,
                maxSampleGapSeconds=max_gap, enoughSamples=enough_samples,
                collectionMaxAllowedGapSeconds=0.5, gcUnparsedPauseLines=unparsed,
                idleRssBytes=idle, observedPeakRssBytes=max(rss) if rss else None,
                deltaRssBytes=max(rss)-idle if rss and idle is not None else None,
                observedPeakContainerBytes=max((row['containerCurrentBytes'] for row in timed
                                               if row.get('containerCurrentBytes') is not None), default=None),
                gcCompletedPauseCount=len(pauses), gcTotalPauseMs=sum(pauses),
                gcMaxPauseMs=max(pauses, default=None), gcBoundaryPauseCount=boundary,
                lastAfterPauseHeapBytes=heaps[-1] if heaps else None,
                note='GC pause count is not total GC cycles; heap sizes are rounded JVM log values. '
                     'RSS is sampled, not an exact peak. Missing GC log is not zero GC.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_dir', type=Path)
    args = parser.parse_args()
    def rows(name):
        return [json.loads(line) for line in (args.run_dir / name).read_text().splitlines()]
    gc = args.run_dir / 'gc.log'
    result = summarize(rows('requests.jsonl'), rows('memory.jsonl'), gc.read_text() if gc.exists() else '')
    if not gc.exists():
        result.update(status='INCOMPLETE', gcCompletedPauseCount=None, gcTotalPauseMs=None, gcLogMissing=True)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
