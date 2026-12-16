"""逐项跑测沿用 unittest 的结果。报告只收录名字、状态和时间。"""
import io
import json
import unittest

import run_all


class SuiteReport(unittest.TestCase):
    def test_failures_errors_and_skips_remain_distinct_without_echoing_test_data(self):
        class Sample(unittest.TestCase):
            def test_ok(self):
                pass

            def test_failed_part(self):
                with self.subTest(key="private value"):
                    self.fail("private value")

            def test_error(self):
                raise ValueError("private value")

            def test_skip(self):
                self.skipTest("private value")

            @unittest.expectedFailure
            def test_expected(self):
                self.fail("private value")

            @unittest.expectedFailure
            def test_unexpected(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Sample)
        stream = io.StringIO()
        result = run_all.case_runner(stream=stream).run(suite)
        rows = result.cases
        self.assertEqual(len(rows), result.testsRun)
        self.assertEqual({r["id"].split(".")[-1]: r["status"] for r in rows}, {
            "test_ok": "passed", "test_failed_part": "failed", "test_error": "error",
            "test_skip": "skipped", "test_expected": "expected_failure", "test_unexpected": "unexpected_success"})
        self.assertIn("private value", stream.getvalue())
        self.assertNotIn("private value", json.dumps(rows))
        self.assertTrue(all(r["ms"] >= 0 for r in rows))
        self.assertFalse(result.wasSuccessful())
