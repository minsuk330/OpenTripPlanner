import json
import unittest

from soak_compose import collector_covered, deploy_identity, measured_end
from summarize_run import epoch


class DeployIdentityTests(unittest.TestCase):
    def test_records_cgroup_limits_and_handoff_shas(self):
        inspect = {
            'Image': 'sha256:imageid',
            'Created': '2026-09-15T00:00:00Z',
            'Config': {'Image': 'ghcr.io/x/nextroute-otp@sha256:digest', 'Env': ['TZ=Asia/Seoul']},
            'HostConfig': {'Memory': 3145728000, 'MemorySwap': 3145728000},
        }
        identity = deploy_identity(inspect, 'jarsha', 'graphsha')
        self.assertEqual('ghcr.io/x/nextroute-otp@sha256:digest', identity['image'])
        self.assertEqual('sha256:imageid', identity['imageId'])
        self.assertEqual(3145728000, identity['cgroupMemoryLimitBytes'])
        self.assertEqual(3145728000, identity['cgroupMemorySwapLimitBytes'])
        self.assertEqual('jarsha', identity['jarSha256'])
        self.assertEqual('graphsha', identity['graphSha256'])


class MeasuredEndTests(unittest.TestCase):
    def test_returns_last_measured_end_marker(self):
        lines = [
            json.dumps({'type': 'marker', 'phase': 'measured', 'event': 'start', 'timestamp': '2026-09-15T00:00:00Z'}),
            json.dumps({'type': 'request'}),
            json.dumps({'type': 'marker', 'phase': 'measured', 'event': 'end', 'timestamp': '2026-09-15T00:30:00Z'}),
        ]
        self.assertEqual('2026-09-15T00:30:00Z', measured_end(lines))

    def test_no_marker_returns_none(self):
        self.assertIsNone(measured_end([json.dumps({'type': 'request'})]))


class CollectorCoveredTests(unittest.TestCase):
    def setUp(self):
        self.end = epoch('2026-09-15T00:30:00Z')

    def test_sample_at_or_after_end_is_covered(self):
        lines = [json.dumps({'observedAt': '2026-09-15T00:30:01Z', 'rssBytes': 100})]
        self.assertTrue(collector_covered(lines, self.end))

    def test_last_valid_sample_before_end_is_blind_spot(self):
        lines = [json.dumps({'observedAt': '2026-09-15T00:29:00Z', 'rssBytes': 100})]
        self.assertFalse(collector_covered(lines, self.end))

    def test_trailing_missing_rss_does_not_count_as_coverage(self):
        lines = [
            json.dumps({'observedAt': '2026-09-15T00:30:01Z', 'rssBytes': 100}),
            json.dumps({'observedAt': '2026-09-15T00:30:02Z', 'rssBytes': None, 'error': 'missing_process_rss'}),
        ]
        # The valid sample past the end still proves coverage even if a later sample is null.
        self.assertTrue(collector_covered(lines, self.end))

    def test_no_measured_end_is_never_covered(self):
        lines = [json.dumps({'observedAt': '2026-09-15T00:30:01Z', 'rssBytes': 100})]
        self.assertFalse(collector_covered(lines, None))


if __name__ == '__main__':
    unittest.main()
