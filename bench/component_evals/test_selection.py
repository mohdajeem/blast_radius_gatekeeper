"""Which tests must re-run after changing the gold symbols, and are the right ones among them?

SWE-bench (graph built with the task's test_patch applied, so new tests exist):
  f2p_recall     FAIL_TO_PASS tests selected at function level, over all FAIL_TO_PASS tests
  suite_share    test functions selected, over all test functions in the repo
  zero           no test selected at all, function or file level
  file_fallback  no function-level test, only test files that import the module

Fixtures (test_patterns.py): each expectation's test reached within its hop budget.
"""
from bench.common import engine, gold, stats

APPLIES = {"swebench", "fixtures"}
NAME = "test_selection"


def run(ctx, cfg):
    srv = engine.srv()
    if ctx.task.get("source") == "fixture":
        rows = []
        for ex in ctx.task["expectations"]:
            res = srv.mcp_tests_for(target=ex["target"], hops=ex["hops"])
            reached = any(t.get("function") == ex["test"] for t in res.get("tests") or [])
            rows.append({"target": ex["target"], "test": ex["test"], "reached": reached,
                         "error": res.get("error")})
        return {"fixture": rows}
    if not ctx.targets:
        return {"skipped": "no existing symbol holds the fix"}
    selected, files, errors = set(), set(), []
    for t in ctx.targets:
        res = srv.mcp_tests_for(target=t, hops=cfg.hops, limit=100000)
        if res.get("error"):
            errors.append(f"{t}: {res['error'][:200]}")
            continue
        selected |= {(x["file"], x.get("function") or "") for x in res.get("tests") or []}
        files |= {x["file"] for x in res.get("test_files") or []}
    f2p = ctx.task.get("fail_to_pass") or []
    total = engine.test_function_count()
    return {
        "selected": len(selected),
        "suite_tests": total,
        "suite_share": stats.rate(len(selected), total),
        "f2p": len(f2p),
        "f2p_hit": sum(1 for tid in f2p if gold.test_matches(selected, tid)),
        "zero": not selected and not files,
        "file_fallback": not selected and bool(files),
        "test_patch_applied": ctx.task.get("_test_patch_applied"),
        "errors": errors,
    }


def summarize(records):
    out = {}
    fx = [row for r in records if "fixture" in r for row in r["fixture"]]
    if fx:
        out["fixture_expectations"] = len(fx)
        out["fixture_reached"] = stats.rate(sum(1 for x in fx if x["reached"]), len(fx))
        out["fixture_misses"] = [f"{x['target']} -> {x['test']}" for x in fx if not x["reached"]][:15]
    rs = [r for r in records if "suite_share" in r]
    if rs:
        f2p_total = sum(r["f2p"] for r in rs)
        out.update({
            "tasks": len(rs),
            "f2p_recall": stats.rate(sum(r["f2p_hit"] for r in rs), f2p_total),
            "suite_share": stats.dist([r["suite_share"] for r in rs]),
            "zero_rate": stats.rate(sum(1 for r in rs if r["zero"]), len(rs)),
            "file_fallback_rate": stats.rate(sum(1 for r in rs if r["file_fallback"]), len(rs)),
            "tasks_with_errors": sum(1 for r in rs if r["errors"]),
        })
    return out


GATED = ("f2p_recall", "fixture_reached")
