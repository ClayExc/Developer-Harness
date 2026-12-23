import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from harness.budget import Budget, CapacityError, Limits, capacity, record_tokens, retry_after, timeout
from harness.providers import Provider
from harness.runner import read


class BudgetTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stage = SimpleNamespace(path=self.root / "01-workers.json", backend=None)
        self.backup = Mock(return_value={"ok": True})
        self.backup.name = "backup"
        self.primary = Mock(side_effect=CapacityError("timeout", 2))
        self.primary.name = "primary"
        self.primary.model = self.backup.model = None

    def invoke(self, budget, model=None):
        return budget.invoke("tester", "private prompt", model or self.primary, self.stage)

    def test_atomic_parallel_call_limit_and_resume(self):
        budget = Budget(self.root, Limits(calls=3))
        with ThreadPoolExecutor(max_workers=6) as pool:
            tasks = [pool.submit(self.invoke, budget, self.backup) for _ in range(6)]
        self.assertEqual(sum(j.exception() is None for j in tasks), 3)
        self.assertEqual(self.backup.call_count, 3)
        new = self.root / "resume"
        new.mkdir()
        with self.assertRaisesRegex(ValueError, "调用预算"):
            self.invoke(Budget(new, Limits(), resume=self.root), self.backup)
        self.invoke(Budget(new, Limits(calls=4), resume=self.root), self.backup)
        self.assertEqual(read(new / "usage.json")["cumulative"]["calls"], 4)

    @patch("harness.budget.sleep")
    def test_shared_wait_and_explicit_fallback(self, sleep):
        budget = Budget(self.root, Limits(wait=3), self.backup)
        for _ in range(2):
            self.assertTrue(self.invoke(budget)["ok"])
        sleep.assert_called_once_with(2)
        self.assertEqual(self.primary.call_count, 3)
        self.assertEqual(self.backup.call_count, 2)
        self.assertNotIn("private prompt", budget.path.read_text())
        self.assertEqual(read(budget.path)["totals"]["calls"], 5)

    def test_no_implicit_fallback(self):
        with self.assertRaises(CapacityError):
            self.invoke(Budget(self.root, Limits()))
        self.primary.side_effect = ValueError("malformed response")
        with self.assertRaisesRegex(ValueError, "malformed"):
            self.invoke(Budget(self.root, Limits(), self.backup))
        self.backup.assert_not_called()
        with self.assertRaisesRegex(ValueError, "额度"):
            capacity(429, "insufficient_quota")
        self.assertEqual(retry_after({"Retry-After-Ms": "1750"}), 1.75)
        self.assertIsNone(retry_after({"Retry-After": "oops"}))

    @patch("harness.providers.os.environ", {"DEEPSEEK_API_KEY": "test-placeholder"})
    @patch("harness.providers.urlopen")
    def test_deepseek_token_accounting(self, post):
        post.return_value = io.BytesIO(json.dumps(dict(
            choices=[dict(message={"content": "{}"}, finish_reason="stop")],
            usage=dict(prompt_tokens=40, prompt_cache_hit_tokens=15, completion_tokens=5))).encode())
        budget = Budget(self.root, Limits(tokens=40))
        self.invoke(budget, Provider("deepseek"))
        data = read(budget.path)
        self.assertEqual(data["totals"]["tokens"], 45)
        self.assertEqual(data["attempts"][0]["usage"]["uncached_input"], 25)
        with self.assertRaisesRegex(ValueError, "Token"):
            self.invoke(budget, Provider("deepseek"))
        post.assert_called_once()

    @patch("harness.providers.os.environ", {"DEEPSEEK_API_KEY": "test-placeholder"})
    @patch("harness.providers.urlopen")
    def test_retryable_http_only(self, post):
        post.side_effect = HTTPError("https://api.deepseek.com", 429, "busy", {}, io.BytesIO(b"busy"))
        budget = Budget(self.root, Limits(), self.backup)
        self.assertTrue(self.invoke(budget, Provider("deepseek"))["ok"])
        post.side_effect = HTTPError("https://api.deepseek.com", 401, "auth", {}, io.BytesIO(b"invalid"))
        with self.assertRaisesRegex(ValueError, "401"):
            self.invoke(budget, Provider("deepseek"))
        self.backup.assert_called_once()

    def test_deadline_and_missing_usage(self):
        with self.assertRaisesRegex(ValueError, "未返回用量"):
            self.invoke(Budget(self.root, Limits(tokens=50)), self.backup)
        budget = Budget(self.root, Limits(seconds=4))
        def model(role, prompt):
            self.assertLessEqual(timeout(50), 4)
            record_tokens(dict(input_tokens=100, cached_input_tokens=70, output_tokens=2))
            return {}
        model.name = "sample"
        self.invoke(budget, model)
        self.assertEqual(read(budget.path)["totals"]["tokens"], 102)
        budget.start -= 10
        with self.assertRaisesRegex(ValueError, "时间预算"):
            self.invoke(budget, model)
        self.assertEqual(timeout(50), 50)
