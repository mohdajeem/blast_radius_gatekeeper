import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from api import context_pack as cp  # noqa: E402
from api import mcp_server as srv  # noqa: E402
from api.server import SemanticAPIHandler  # noqa: E402
from impact_engine.graph_traversal import GraphTraversal  # noqa: E402
from impact_engine.traversal_policy import PolicyTraversalEngine, TraversalPolicy  # noqa: E402


class TestP0McpServerFixes(unittest.TestCase):

    def test_default_surface_excludes_internal_telemetry_tools(self):
        names = {t.name for t in srv.mcp._tool_manager.list_tools()}
        for hidden in (
            "telemetry_start",
            "telemetry_snapshot",
            "telemetry_end",
            "compare_runs",
            "v9_analyze_current_session",
            "v9_analyze_session",
        ):
            self.assertNotIn(hidden, names)
        for core in (
            "mcp_build_graph",
            "mcp_query_context",
            "mcp_impact_analysis",
            "mcp_context_pack",
            "mcp_check_change",
        ):
            self.assertIn(core, names)

    def test_query_context_preserves_execution_chain_and_same_pattern_methods(self):
        repo = tempfile.mkdtemp(prefix="p0_ctx_")
        try:
            (Path(repo) / "pkg").mkdir()
            (Path(repo) / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            filler = "".join(f"        step_{i} = x + {i}\n" for i in range(25))
            code = (
                "class Alpha:\n"
                "    def process(self, x):\n"
                "        val = x * 2\n"
                "        if val > 10:\n"
                "            val = val - 1\n"
                + filler +
                "        return val\n\n"
                "class Beta:\n"
                "    def process(self, x):\n"
                "        val = x * 2\n"
                "        if val > 10:\n"
                "            val = val - 1\n"
                + filler +
                "        return val\n\n"
                "def caller(a):\n"
                "    return a.process(5)\n"
            )
            (Path(repo) / "pkg" / "mod.py").write_text(code, encoding="utf-8")
            # Force caller -> Alpha.process edge for execution_chain check
            res = srv.mcp_build_graph(repo, force_rebuild=True, watch=False)
            self.assertIn("Successfully compiled", res)

            # Inject a deterministic edge so execution_chain is non-empty
            with srv.SERVER_STATE["lock"]:
                srv.SERVER_STATE["graph"]["execution_edges"].append({
                    "type": "FUNCTION_CALL",
                    "from": {"type": "FUNCTION", "file": "pkg/mod.py", "function": "caller"},
                    "to": {"type": "FUNCTION", "file": "pkg/mod.py", "function": "process", "class": "Alpha"},
                })

            out = srv.mcp_query_context("FUNCTION:pkg/mod.py:Alpha.process", policy="DEFAULT")
            self.assertNotIn("error", out, out)
            self.assertTrue(out["execution_chains"], f"execution_chains was empty: {out}")
            self.assertEqual(out["execution_chains"][0]["caller_function"], "caller")

            # Same-pattern sibling Beta.process must not be skipped due to bare-name collision
            out_local = srv.mcp_query_context("FUNCTION:pkg/mod.py:Alpha.process", policy="LOCAL_EDIT")
            sibs = [s for s in out_local["code_snippets"] if (s.get("relation") or {}).get("direction") == "same_pattern"]
            self.assertTrue(any(s["function"] == "Beta.process" for s in sibs), out_local["code_snippets"])
        finally:
            shutil.rmtree(repo, ignore_errors=True)

    def test_legacy_server_handler_methods(self):
        repo = tempfile.mkdtemp(prefix="p0_srv_")
        try:
            (Path(repo) / "app.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
            graph = {
                "functions": {"app.py": [{"name": "greet", "start_line": 1, "end_line": 2}]},
                "execution_edges": [
                    {
                        "type": "FUNCTION_CALL",
                        "from": {"type": "FUNCTION", "file": "main.py", "function": "run"},
                        "to": {"type": "FUNCTION", "file": "app.py", "function": "greet"},
                    }
                ],
                "taint_sources": [],
                "imports": {},
            }
            handler = SemanticAPIHandler(graph=graph, project_root=repo)
            ctx = handler.handle_context({"file": "app.py", "line": 1, "function": "greet"})
            self.assertNotIn("error", ctx, ctx)
            self.assertTrue(any(fn["function"] == "run" for fn in ctx["impacted_functions"]), ctx)

            val = handler.handle_validate({
                "file": "app.py",
                "patch": "@@ -1,2 +1,2 @@\n def greet(name):\n+    x = 1\n     return f'hi {name}'\n",
            })
            self.assertNotIn("error", val, val)
            self.assertIn("valid", val)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


class TestP1TraversalAndCaching(unittest.TestCase):

    def test_indexed_traversal_and_edge_mutation(self):
        edges = [
            {
                "type": "ROUTE_CALL",
                "from": {"type": "ROUTE", "route": "/items", "method": "get", "file": "routes.py"},
                "to": {"type": "FUNCTION", "file": "ctrl.py", "function": "list_items"},
            },
            {
                "type": "FUNCTION_CALL",
                "from": {"type": "FUNCTION", "file": "ctrl.py", "function": "list_items"},
                "to": {"type": "FUNCTION", "file": "svc.py", "function": "get_items"},
            },
            {
                "type": "DB_ACCESS",
                "from": {"type": "FUNCTION", "file": "svc.py", "function": "get_items"},
                "to": {"type": "DATABASE", "model": "Item"},
            },
        ]
        graph = {"execution_edges": edges}
        trav = GraphTraversal(graph)
        target = {"type": "FUNCTION", "file": "svc.py", "function": "get_items"}

        up = trav.find_upstream_nodes(target)
        self.assertEqual(len(up), 2)
        down = trav.find_downstream_nodes(target)
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0]["to"]["model"], "Item")

        # Mutate edges after first query -> index must invalidate automatically
        edges.append({
            "type": "FUNCTION_CALL",
            "from": {"type": "FUNCTION", "file": "extra.py", "function": "cron_job"},
            "to": {"type": "FUNCTION", "file": "svc.py", "function": "get_items"},
        })
        up2 = trav.find_upstream_nodes(target)
        self.assertEqual(len(up2), 3)

        policy_eng = PolicyTraversalEngine(trav)
        nf = policy_eng.resolve_impact(target, TraversalPolicy.NEW_FEATURE)
        self.assertEqual(len(nf["downstream"]), 3)

    def test_large_graph_traversal_speed(self):
        edges = []
        for i in range(4000):
            edges.append({
                "type": "FUNCTION_CALL",
                "from": {"type": "FUNCTION", "file": f"m{i}.py", "function": f"fn_{i}"},
                "to": {"type": "FUNCTION", "file": f"m{i+1}.py", "function": f"fn_{i+1}"},
            })
        trav = GraphTraversal({"execution_edges": edges})
        t0 = time.perf_counter()
        res = trav.find_upstream_nodes({"type": "FUNCTION", "file": "m4000.py", "function": "fn_4000"}, max_depth=20)
        elapsed = time.perf_counter() - t0
        self.assertEqual(len(res), 20)
        self.assertLess(elapsed, 0.5)

    def test_context_pack_cache_invalidation(self):
        repo = tempfile.mkdtemp(prefix="p1_cache_")
        try:
            p = Path(repo) / "mod.py"
            p.write_text(
                "class Box:\n"
                "    def __init__(self):\n"
                "        self.size = 1\n"
                "    def calc(self, x):\n"
                "        first_step = x + 10\n"
                "        second_step = first_step * 20\n"
                "        third_step = second_step - 5\n"
                "        return third_step + self.size\n\n"
                "def twin(x):\n"
                "    first_step = x + 10\n"
                "    second_step = first_step * 20\n"
                "    third_step = second_step - 5\n"
                "    return third_step + 1\n",
                encoding="utf-8",
            )
            text1, _ = cp.build_pack(srv, repo, targets=["mod.py::Box.calc"])
            self.assertIn("self.size: set in Box (mod.py:3)", text1)
            self.assertIn("twin in file mod.py", text1)

            # Second call hits cache (strip one-time test-indexing rebuild note from text1)
            text2, _ = cp.build_pack(srv, repo, targets=["mod.py::Box.calc"])
            self.assertEqual(text1.split("File: mod.py", 1)[1], text2.split("File: mod.py", 1)[1])

            time.sleep(0.02)
            p.write_text(
                "class Box:\n"
                "    def __init__(self):\n"
                "        self.size = 999\n"
                "    def calc(self, x):\n"
                "        a = x + 10\n"
                "        b = a * 20\n"
                "        return b + self.size\n\n"
                "def unrelated(x):\n"
                "    return x\n",
                encoding="utf-8",
            )
            text3, _ = cp.build_pack(srv, repo, targets=["mod.py::Box.calc"])
            self.assertIn("self.size = 999", text3)
            self.assertNotIn("twin in file mod.py", text3)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
