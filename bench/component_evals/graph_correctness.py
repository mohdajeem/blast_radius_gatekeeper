"""The engine's own fixture and graph-quality suites, run as-is: every one must pass."""
import os
import subprocess
import sys
import time

from bench.common.engine import ROOT

NAME = "graph_correctness"
SUITES = (
    "src/tests/test_patterns.py",
    "src/tests/test_py_graph_quality.py",
    "src/tests/test_js_graph_quality.py",
    "src/tests/test_ts_graph_quality.py",
    "src/tests/test_java_graph_quality.py",
    "src/tests/test_incremental_equivalence.py",
)


def run_all(timeout=1200):
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONIOENCODING="utf-8")
    # the evals index tests in-process; the suites assert the engine's defaults, so they must
    # not inherit that setting (or any other engine switch)
    for k in [k for k in env if k == "SEMANTIC_INDEX_TESTS" or k.startswith("MCP_")]:
        env.pop(k)
    rows = []
    for suite in SUITES:
        t = time.time()
        # run the suite as __main__, but with the engine's query telemetry silenced: it would
        # otherwise append to the repo's tracked snapshots/vibecoding_metrics.json
        launcher = ("import sys, runpy; from api import mcp_server as s; "
                    "s.log_query_telemetry = lambda *a, **k: None; "
                    f"sys.argv = [{suite!r}]; runpy.run_path({suite!r}, run_name='__main__')")
        try:
            r = subprocess.run([sys.executable, "-c", launcher], cwd=ROOT, env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout)
            ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[-3:]
        except subprocess.TimeoutExpired:
            ok, tail = False, [f"timed out after {timeout}s"]
        rows.append({"suite": suite, "passed": ok, "seconds": round(time.time() - t, 1), "tail": tail})
    return {"suites": rows, "all_passed": all(r["passed"] for r in rows)}
