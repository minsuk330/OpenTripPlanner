import unittest
from summarize_run import summarize


class SummaryTests(unittest.TestCase):
    def markers(self, start='2026-09-08T00:00:01Z', end='2026-09-08T00:00:03Z'):
        return [dict(type='marker', phase='measured', event=event, timestamp=stamp)
                for event, stamp in [('start', start), ('end', end)]]

    def test_missing_markers(self):
        self.assertEqual('INCOMPLETE', summarize([], [], '')['status'])

    def test_window_excludes_load_peak(self):
        markers = [dict(type='marker', phase='measured', event=event, timestamp=f'2026-09-08T00:00:0{sec}Z')
                   for event, sec in [('start', 1), ('end', 3)]]
        memory = [dict(type='memory', observedAt=f'2026-09-08T00:00:0{sec}Z', rssBytes=rss,
                       containerCurrentBytes=rss*2) for sec, rss in [(0, 999), (1, 100), (2, 200), (4, 300)]]
        gc = '[2026-09-08T00:00:02.000+0000][info][gc] GC(3) Pause Young (Normal) 200M->100M(500M) 2.000ms'
        result = summarize(markers, memory, gc)
        self.assertEqual(200, result['observedPeakRssBytes'])
        self.assertEqual(100, result['idleRssBytes'])
        self.assertEqual(1, result['gcCompletedPauseCount'])
        self.assertEqual(2, result['gcTotalPauseMs'])
        self.assertEqual('INCOMPLETE', result['status'])
        self.assertGreater(result['maxSampleGapSeconds'], 0.5)

    def test_duplicate_or_reversed_markers_are_incomplete(self):
        markers = self.markers() + [dict(type='marker', phase='measured', event='end',
                                         timestamp='2026-09-08T00:00:03Z')]
        self.assertEqual('duplicate_measured_markers', summarize(markers, [], '')['reason'])
        self.assertEqual('invalid_measured_interval', summarize(
            self.markers(start='2026-09-08T00:00:04Z', end='2026-09-08T00:00:03Z'), [], '')['reason'])

    def test_invalid_memory_timestamp_cannot_be_observed(self):
        memory = [dict(type='memory', observedAt='not-a-timestamp', rssBytes=100)]
        result = summarize(self.markers(), memory, '')
        self.assertEqual('INCOMPLETE', result['status'])
        self.assertEqual(1, result['memoryErrors'])

    def test_missing_rss_inside_window_is_not_zero(self):
        memory = [
            dict(type='memory', observedAt='2026-09-08T00:00:00Z', rssBytes=100),
            dict(type='memory', observedAt='2026-09-08T00:00:01Z', rssBytes=None, error='missing_process_rss'),
            dict(type='memory', observedAt='2026-09-08T00:00:02Z', rssBytes=200),
            dict(type='memory', observedAt='2026-09-08T00:00:04Z', rssBytes=300),
        ]
        result = summarize(self.markers(), memory, '')
        self.assertEqual('INCOMPLETE', result['status'])
        self.assertEqual(1, result['memoryErrors'])

    def test_malformed_gc_timestamp_is_incomplete(self):
        memory = [
            dict(type='memory', observedAt='2026-09-08T00:00:00Z', rssBytes=100),
            dict(type='memory', observedAt='2026-09-08T00:00:01Z', rssBytes=110),
            dict(type='memory', observedAt='2026-09-08T00:00:02Z', rssBytes=120),
            dict(type='memory', observedAt='2026-09-08T00:00:04Z', rssBytes=130),
        ]
        result = summarize(self.markers(), memory,
                           '[not-a-time][info][gc] GC(1) Pause Young 10M->5M(20M) 1.0ms')
        self.assertEqual('INCOMPLETE', result['status'])
        self.assertEqual(1, result['gcUnparsedPauseLines'])


if __name__ == '__main__':
    unittest.main()
