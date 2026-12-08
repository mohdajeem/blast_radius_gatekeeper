"""mcp_find_symbols reports the function the query NAMED, and keeps it in `why` and `symbols`.

Added 2026-10-28. A hit's `symbol` was the first symbol entry of `why`, which is in graph order,
so a sub-word match of another function stood in for the one the query named (the query
"second_python_addition" reported watched_python_addition). And `why` kept only the first six
reasons, dropping any met after its kind's cap was spent, so an exact match could vanish from
it -- and with it locate's "search hit" credit, which is read from these hits.
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

root_path = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(root_path))
sys.path.insert(0, str(root_path / "src"))
sys.path.insert(0, str(root_path / "src" / "api"))

import mcp_server as srv


class TestFindSymbolsPick(unittest.TestCase):

    def setUp(self):
        self.repo = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _build(self, files):
        for rel, text in files.items():
            Path(self.repo, rel).write_text(text, encoding="utf-8")
        srv.mcp_build_graph(self.repo, force_rebuild=True)

    def _hit(self, query, rel):
        return next(h for h in srv.symbol_search(query, limit=10)["hits"] if h["file"] == rel)

    def test_exact_match_beats_an_earlier_sub_word_match(self):
        self._build({"a.py": "def watched_python_addition(x):\n    return x\n\n"
                             "def second_python_addition(x):\n    return x\n"})
        h = self._hit("second_python_addition", "a.py")
        self.assertEqual(h["symbol"], "second_python_addition")
        self.assertEqual(h["match"], "exact")
        self.assertEqual(h["symbols"][0]["name"], "second_python_addition")
        self.assertEqual([s["match"] for s in h["symbols"]], ["exact", "partial"])
        self.assertEqual(h["why"][0], "symbol second_python_addition")

    def test_only_sub_word_matches_are_labelled_partial(self):
        self._build({"a.py": "def load_user_profile(x):\n    return x\n"})
        h = self._hit("profile loading for a user", "a.py")
        self.assertEqual((h["symbol"], h["match"]), ("load_user_profile", "partial"))

    def test_exact_match_after_the_cap_is_still_reported(self):
        # ten sub-word matches come first in the file and use up its cap and the old six slots
        filler = "".join(f"def render_chart_axis_{i}(x):\n    return x\n\n" for i in range(10))
        self._build({"chart.py": filler + "def render_chart(x):\n    return x\n"})
        h = self._hit("render_chart axis", "chart.py")
        self.assertIn("symbol render_chart", h["why"])
        self.assertEqual(h["symbol"], "render_chart")
        self.assertEqual(h["match"], "exact")
        self.assertLessEqual(len(h["why"]), 6)
        self.assertLessEqual(len(h["symbols"]), srv.SYMBOLS_PER_HIT)

    def test_the_mcp_answer_leaves_symbols_to_locate(self):
        self._build({"a.py": "def second_python_addition(x):\n    return x\n"})
        h = srv.mcp_find_symbols(query="second_python_addition")["hits"][0]
        self.assertNotIn("symbols", h)
        self.assertEqual((h["symbol"], h["match"]), ("second_python_addition", "exact"))

    def test_why_is_strongest_first(self):
        self._build({"a.py": "def make_the_widget(x):\n    return x\n\ndef widget_factory(x):\n    return x\n"})
        h = self._hit("widget_factory make widget", "a.py")
        self.assertEqual(h["why"][0], "symbol widget_factory")


if __name__ == "__main__":
    unittest.main()
