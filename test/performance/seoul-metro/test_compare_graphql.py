import io
import json
import sys
import unittest
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import compare_graphql as target  # noqa: E402


CASE = target.CASES[0]


class Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return b'{"data": {"planConnection": {"edges": [{"node": {"duration": 10, "numberOfTransfers": 0, "legs": [{"mode": "WALK", "from": {"name": "a"}, "to": {"name": "b"}}]}}], "routingErrors": []}}}'


class CompareGraphqlTest(unittest.TestCase):
    def test_correctness_compares_all_requested_fields(self):
        plan = json.loads(Response().read())["data"]["planConnection"]
        before = json.dumps(target.itinerary_fingerprint(plan, full=True), sort_keys=True)
        plan["edges"][0]["node"]["legs"][0]["legGeometry"] = {"points": "changed", "length": 2}
        after = json.dumps(target.itinerary_fingerprint(plan, full=True), sort_keys=True)
        self.assertNotEqual(before, after)

    def test_missing_manifest_and_cases_fail_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'baseline.jsonl'
            raw.write_text('')
            result = target.compare_to_baseline([], raw, {"queryMode": "performance"})
        self.assertTrue(result['manifestMismatch'])
        self.assertEqual(4, len(result['missingBaselineCases']))

    def test_manifest_corpus_roundtrips_json_coordinates(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'baseline.jsonl'
            corpus = [{"name": name, "origin": list(origin), "destination": list(destination)}
                      for name, origin, destination in target.CASES]
            raw.write_text(json.dumps({"type": "manifest", "queryMode": "performance", "corpus": corpus}) + "\n")
            result = target.compare_to_baseline([], raw, {"queryMode": "performance", "corpus": corpus})
        self.assertNotIn("corpus", result["manifestMismatch"])

    def test_partial_nodes_and_legs_are_not_success(self):
        for node in (None, {}, {"duration": 10, "numberOfTransfers": 0, "legs": None},
                     {"duration": 10, "numberOfTransfers": 0, "legs": [None]},
                     {"duration": 10, "numberOfTransfers": 0, "legs": [{}]}):
            with self.subTest(node=node):
                payload = {"data": {"planConnection": {"edges": [{"node": node}]}}}
                self.assertEqual('partial_response', target.classify_payload(payload)['status'])

    def test_workload_equal_od_count(self):
        from collections import Counter
        counts = Counter(case[0] for case, _ in target.workload(20, 123))
        self.assertEqual({case[0]: 20 for case in target.CASES}, dict(counts))

    def test_warmup_errors_cannot_disappear_from_stability(self):
        rows = [{"status": "success", "elapsedMs": 100.0}] * 300
        rows.append({"status": "timeout", "elapsedMs": 1.0})
        self.assertFalse(target.warmup_is_stable(rows))

    def test_nearest_rank_percentiles(self):
        self.assertEqual(target.percentile([1, 2, 3, 4], 50), 2)
        self.assertEqual(target.percentile([1, 2, 3, 4], 95), 4)

    def test_full_response_is_retained_and_correctness_fingerprint_expands(self):
        with patch.object(target, "urlopen", return_value=Response()):
            row = target.request(
                "http://otp", CASE, 0, "2026-09-08T08:00:00+09:00", 1,
                phase="measured", run_id="r", variant="A", concurrency=1,
                request_id="q", queued_at=target.now_utc(), queued_monotonic=0,
                query_mode="correctness",
            )
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["measurementVersion"], 2)
        self.assertIsNotNone(row["clientProcessingMs"])
        self.assertIn("responsePayload", row)
        self.assertIn("mode", row["fingerprint"][0]["legs"][0])

    def test_malformed_json_is_an_explicit_raw_error(self):
        bad = Response()
        bad.read = lambda *_: b"not-json"
        with patch.object(target, "urlopen", return_value=bad):
            row = target.request(
                "http://otp", CASE, 0, "2026-09-08T08:00:00+09:00", 1,
                phase="measured", run_id="r", variant="A", concurrency=1,
                request_id="q", queued_at=target.now_utc(), queued_monotonic=0,
            )
        self.assertEqual(row["status"], "malformed_json")
        self.assertIn("error", row)

    def test_null_partial_and_graphql_payloads_are_classified(self):
        self.assertEqual(target.classify_payload(None)["status"], "malformed_payload")
        self.assertEqual(target.classify_payload({"data": None})["status"], "null_data")
        self.assertEqual(target.classify_payload({"data": {"planConnection": {}}})["status"], "partial_response")
        self.assertEqual(target.classify_payload({"errors": [{"message": "bad"}]})["status"], "graphql_error")

    def test_http_and_timeout_errors_remain_raw(self):
        error = HTTPError("http://otp", 503, "unavailable", {}, io.BytesIO(b"service-down"))
        with patch.object(target, "urlopen", side_effect=error):
            http_row = target.request("http://otp", CASE, 0, "when", 1, phase="measured", run_id="r", variant="A", concurrency=1, request_id="q", queued_at=target.now_utc(), queued_monotonic=0)
        self.assertEqual(http_row["status"], "http_error")
        self.assertEqual(http_row["responseBody"], "service-down")
        with patch.object(target, "urlopen", side_effect=TimeoutError("slow")):
            timeout_row = target.request("http://otp", CASE, 0, "when", 1, phase="measured", run_id="r", variant="A", concurrency=1, request_id="q", queued_at=target.now_utc(), queued_monotonic=0)
        self.assertEqual(timeout_row["status"], "timeout")

    def test_warmup_requires_three_stable_windows(self):
        rows = [{"status": "success", "elapsedMs": 100.0}] * 300
        self.assertTrue(target.warmup_is_stable(rows))
        rows[-100:] = [{"status": "success", "elapsedMs": 140.0}] * 100
        self.assertFalse(target.warmup_is_stable(rows))

    def test_warmup_five_percent_is_max_to_min_not_center_relative(self):
        rows = ([{"status": "success", "elapsedMs": 95.0}] * 100
                + [{"status": "success", "elapsedMs": 100.0}] * 100
                + [{"status": "success", "elapsedMs": 105.0}] * 100)
        self.assertFalse(target.warmup_is_stable(rows))

    def test_marker_and_manifest_are_json_serializable(self):
        stream = io.StringIO()
        target.write_row(stream, {"type": "marker", "phase": "measured", "event": "start", "timestamp": target.now_utc()})
        self.assertEqual(json.loads(stream.getvalue())["type"], "marker")


if __name__ == "__main__":
    unittest.main()
