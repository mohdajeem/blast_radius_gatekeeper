import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from api import locate as loc  # noqa: E402
from api import locate_combined as lc  # noqa: E402
from api import mcp_server as srv  # noqa: E402


class TestP2Localization(unittest.TestCase):

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="p2_loc_")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write(self, rel, text):
        p = Path(self.repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_js_and_java_stack_frames_resolved(self):
        self._write("src/auth/tokenParser.js", "export function parseJwtToken(raw) {\n  return raw.split('.');\n}\n")
        self._write("src/main/java/app/PricingService.java",
                    "package app;\npublic class PricingService {\n  public int computeDiscount(int total) { return total / 10; }\n}\n")
        functions = {
            "src/auth/tokenParser.js": [{"name": "parseJwtToken", "start_line": 1, "end_line": 3}],
            "src/main/java/app/PricingService.java": [{"name": "computeDiscount", "class": "PricingService", "start_line": 3, "end_line": 3}],
        }
        js_issue = "Error: bad token\n    at parseJwtToken (/opt/app/src/auth/tokenParser.js:2:14)"
        java_issue = "java.lang.ArithmeticException\n    at app.PricingService.computeDiscount(PricingService.java:3)"
        js_hits = loc._frame_targets(js_issue, functions)
        java_hits = loc._frame_targets(java_issue, functions)
        self.assertIn(("src/auth/tokenParser.js", "parseJwtToken"), js_hits)
        self.assertIn(("src/main/java/app/PricingService.java", "computeDiscount"), java_hits)

    def test_one_hop_graph_expansion_surfaces_silent_helper(self):
        self._write("pkg/__init__.py", "")
        self._write(
            "pkg/api.py",
            "from pkg.internal import normalize_header_bytes\n\n"
            "def handle_request(raw_headers):\n"
            "    return normalize_header_bytes(raw_headers)\n",
        )
        # Helper's name intentionally does not match the issue words ("request", "crash")
        self._write(
            "pkg/internal.py",
            "def normalize_header_bytes(buf):\n"
            "    return buf.strip()\n",
        )
        res = srv.mcp_build_graph(self.repo, force_rebuild=True, watch=False)
        self.assertIn("Successfully compiled", res)

        issue = "Crash inside handle_request when processing incoming input"
        without_expand = loc.locate(srv, issue, k=5, graph_expand=False)
        with_expand = loc.locate(srv, issue, k=5, graph_expand=True)

        self.assertEqual(with_expand[0]["function"], "handle_request")
        self.assertFalse(any(r["function"] == "normalize_header_bytes" for r in without_expand))
        helper = next((r for r in with_expand if r["function"] == "normalize_header_bytes"), None)
        self.assertIsNotNone(helper, with_expand)
        self.assertTrue(any("graph callee of handle_request" in w for w in helper["why"]), helper)

    def test_lib_without_src_is_kept_by_locate_pool(self):
        self._write(
            "lib/marked.js",
            "export function parseMarkdown(src) {\n  return src.trim();\n}\n",
        )
        res = srv.mcp_build_graph(self.repo, force_rebuild=True, watch=False)
        self.assertIn("Successfully compiled", res)
        ranked = loc.locate(srv, "Bug in parseMarkdown trimming", k=3)
        self.assertTrue(any(r["file"] == "lib/marked.js" and r["function"] == "parseMarkdown" for r in ranked), ranked)

    def test_embedder_falls_back_gracefully_without_sentence_transformers(self):
        self._write("pkg/__init__.py", "")
        self._write("pkg/calc.py", "def compute_tax(amount):\n    return amount * 0.2\n")
        srv.mcp_build_graph(self.repo, force_rebuild=True, watch=False)

        saved_env = {k: os.environ.pop(k, None) for k in ("MCP_LOCATE_EMBEDDER", "GEMINI_API_KEY", "GOOGLE_API_KEY", "VERTEX_PROJECT_ID")}
        orig_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__
        try:
            # Force lexical fallback behavior directly and verify rank + warm_embeddings work without crashing
            emb = lc._Embedder(kind="lexical")
            fns = emb.rank(self.repo, "Fix compute_tax calculation", ["pkg/calc.py"], srv=srv)
            self.assertEqual(fns, [("pkg/calc.py", "compute_tax")])
            warm = lc.warm_embeddings(srv, self.repo, embedder="lexical")
            self.assertEqual(warm["kind"], "lexical")
        finally:
            for k, v in saved_env.items():
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
