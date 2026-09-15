import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import validate_corpus as target  # noqa: E402


class ValidateCorpusTest(unittest.TestCase):
    def test_walk_short_rejects_transit(self):
        result = {"case": "walk-short", "status": "success", "fingerprint": [{"legs": [{"mode": "BUS"}]}]}
        self.assertFalse(target.expected_result("walk-short", result)[0])

    def test_outside_requires_known_code_and_empty_itinerary(self):
        good = {"case": "outside-graph", "status": "routing_error", "fingerprint": [], "routingErrors": ["OUTSIDE_BOUNDS"]}
        bad = {**good, "routingErrors": ["OTHER"]}
        self.assertTrue(target.expected_result("outside-graph", good)[0])
        self.assertFalse(target.expected_result("outside-graph", bad)[0])

    def test_walk_warning_with_geometry_result_is_expected(self):
        good = {'status': 'routing_error', 'routingErrors': ['WALKING_BETTER_THAN_TRANSIT'],
                'fingerprint': [{'legs': [{'mode': 'WALK', 'route': None, 'trip': None}]}]}
        self.assertTrue(target.expected_result('walk-short', good)[0])
        self.assertFalse(target.expected_result('walk-short', {**good, 'status': 'http_error'})[0])

    def test_no_route_repeated_baseline_can_match(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'base.jsonl'
            manifest = {'type': 'manifest', 'requestsPerCase': 1, 'corpus': []}
            rows = []
            for name, *_ in target.CASES:
                result = {'type': 'request', 'case': name, 'status': 'success',
                          'fingerprint': [{'legs': [{'mode': 'BUS'}]}], 'routingErrors': []}
                if name == 'outside-graph':
                    result.update(status='routing_error', fingerprint=[], routingErrors=['OUTSIDE_BOUNDS'])
                elif name == 'boundary-east':
                    result.update(status='routing_error', fingerprint=[], routingErrors=['NO_STOPS_IN_RANGE'])
                elif name == 'walk-short':
                    result.update(status='routing_error', fingerprint=[{'legs': [{'mode': 'WALK'}]}],
                                  routingErrors=['WALKING_BETTER_THAN_TRANSIT'])
                rows.append(result)
            path.write_text('\n'.join(json.dumps(r) for r in [manifest] + rows))
            self.assertEqual([], target.compare_baseline(path, manifest, rows))

    def test_baseline_requires_manifest_and_all_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "base.jsonl"
            path.write_text(json.dumps({"type": "manifest"}) + "\n")
            manifest = {"queryMode": "correctness", "querySha256": "x", "when": "w", "seed": 1,
                        "corpus": []}
            self.assertTrue(target.compare_baseline(path, manifest, []))


if __name__ == "__main__":
    unittest.main()
