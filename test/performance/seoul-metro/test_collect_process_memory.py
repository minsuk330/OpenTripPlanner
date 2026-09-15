import unittest
from collect_process_memory import parse_sample


class MemoryTests(unittest.TestCase):
    def test_separates_rss_and_container(self):
        row = parse_sample('2026-09-08T00:00:00Z\t100\t200000\t300000\t120000\t80000\n', 'a')
        self.assertEqual(102400, row['rssBytes'])
        self.assertEqual(200000, row['containerCurrentBytes'])
        self.assertEqual(300000, row['containerLifetimePeakBytes'])
        self.assertIsNone(row['error'])

    def test_missing_is_not_zero(self):
        row = parse_sample('2026-09-08T00:00:00Z\tNA\tNA\tNA\tNA\tNA', 'a')
        self.assertIsNone(row['rssBytes'])
        self.assertIsNone(row['containerCurrentBytes'])
        self.assertEqual('missing_process_rss', row['error'])

    def test_invalid_sample(self):
        with self.assertRaises(ValueError):
            parse_sample('broken', 'a')


if __name__ == '__main__':
    unittest.main()
