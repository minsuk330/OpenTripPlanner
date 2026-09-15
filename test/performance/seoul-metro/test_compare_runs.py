import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from compare_runs import paired_metric
from compare_graphql import percentile


class PairedTests(unittest.TestCase):
    def test_float_percentile_uses_nearest_rank(self):
        self.assertEqual(percentile([1.0, 2.0, 3.0, 4.0], 2.5), 1.0)
        self.assertEqual(percentile([1.0, 2.0, 3.0, 4.0], 97.5), 4.0)

    def test_single_pair_not_a_pass(self):
        self.assertEqual('INCONCLUSIVE', paired_metric([(100, 80)])['status'])

    def test_positive_five_pairs(self):
        result = paired_metric([(100, 90)] * 5)
        self.assertEqual([10, 10], result['bootstrap95'])
        self.assertEqual('TARGET_MET', result['status'])

    def test_seed_reproducibility(self):
        pairs = [(100, 80), (100, 90), (100, 110), (100, 95), (100, 101)]
        self.assertEqual(paired_metric(pairs), paired_metric(pairs))

    def test_cli_accepts_five_complete_pairs(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            pairs = []
            manifest = {"when": "t", "seed": 1, "querySha256": "q", "queryMode": "performance",
                        "measurementVersion": 2, "requestsPerCase": 20, "corpus": ["case"]}
            for index in range(5):
                a, d = root / f"a{index}", root / f"d{index}"
                for directory, p50, variant, jar, container in ((a, 100.0, "A", "jar-a", f"container-a-{index}"), (d, 90.0, "D", "jar-d", f"container-d-{index}")):
                    directory.mkdir()
                    (directory / "environment.json").write_text(json.dumps({
                        "graphSha256": "g", "image": "i", "jvmOptions": ["j"], "concurrency": 1,
                        "cpu": "4", "dockerMemory": "8", "benchmarkExitCode": 0,
                        "runId": f"run-{variant}-{index}", "variant": variant, "jarSha256": jar,
                        "containerInspect": {"Id": container},
                    }))
                    (directory / "summary.json").write_text(json.dumps({
                        "manifest": manifest, "overall": {"requests": 20, "successful": 20, "p50Ms": p50, "p95Ms": p50},
                        "perCase": {"case": {"p50Ms": p50, "p95Ms": p50}},
                    }))
                    (directory / "metrics.json").write_text(json.dumps({"status": "OBSERVED", "observedPeakRssBytes": 1000}))
                pairs.append((str(a), str(d)))
            command = [sys.executable, str(Path(__file__).with_name("compare_runs.py"))]
            for pair in pairs:
                command += ["--pair", *pair]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"status": "TARGET_MET"', result.stdout)


if __name__ == '__main__':
    unittest.main()
