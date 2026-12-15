"""token 估算与截断测试。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code.core.context_budget import estimate_tokens, truncate_to_tokens


class ContextBudgetTestCase(unittest.TestCase):
    def test_cjk_and_ascii_estimation(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("你好"), 2)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertGreater(estimate_tokens("你好 world"), estimate_tokens("你好"))

    def test_truncate_to_tokens(self):
        text = "中" * 100
        truncated = truncate_to_tokens(text, 10)
        self.assertLessEqual(estimate_tokens(truncated), 12)
        self.assertTrue(truncated.endswith("…"))

        self.assertEqual(truncate_to_tokens("短", 100), "短")
        self.assertEqual(truncate_to_tokens("", 10), "")


if __name__ == "__main__":
    unittest.main()
