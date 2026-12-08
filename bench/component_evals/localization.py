"""Issue text -> does the engine point at the code the fix changes?

  file@k   a gold file among mcp_find_symbols' top k files
  fn@k     a gold symbol among locate's top k functions (the lean surface's mcp_locate ranking)
"""
from bench.common import engine, stats

APPLIES = {"swebench"}
NAME = "localization"


def run(ctx, cfg):
    gold_files = list(ctx.diffs)
    if not gold_files:
        return {"skipped": "gold patch edits no existing source file"}
    hits = engine.srv().mcp_find_symbols(query=ctx.issue, limit=10)
    if hits.get("error"):
        return {"error": hits["error"][:300]}
    ranked_files = [h["file"] for h in hits.get("hits") or []]
    file_rank = next((i + 1 for i, f in enumerate(ranked_files) if f in ctx.diffs), None)

    try:
        from api import locate as _loc
    except ImportError:
        import locate as _loc
    located = _loc.locate(engine.srv(), ctx.issue, k=5)
    if isinstance(located, dict) and located.get("error"):
        return {"error": located["error"][:300]}
    gold_fns = {(f, engine.qualname(e)) for f, e in ctx.gold_syms}
    fn_rank = None
    if gold_fns:
        fn_rank = next((i + 1 for i, r in enumerate(located or [])
                        if (r["file"], r["function"]) in gold_fns), None)
    return {
        "gold_files": gold_files,
        "gold_functions": sorted(f"{f}::{q}" for f, q in gold_fns),
        "file_rank": file_rank,
        "all_gold_files_top5": all(f in ranked_files[:5] for f in gold_files),
        "fn_rank": fn_rank if gold_fns else None,
        "has_gold_fn": bool(gold_fns),
        "top_files": ranked_files[:5],
        "top_functions": [f"{r['file']}::{r['function']}" for r in (located or [])],
    }


def summarize(records):
    rs = [r for r in records if "file_rank" in r]
    fr = [r for r in rs if r["has_gold_fn"]]
    at = lambda xs, key, k: stats.rate(sum(1 for r in xs if r[key] and r[key] <= k), len(xs))
    return {
        "tasks": len(rs),
        "file_top1": at(rs, "file_rank", 1),
        "file_top5": at(rs, "file_rank", 5),
        "all_gold_files_top5": stats.rate(sum(1 for r in rs if r["all_gold_files_top5"]), len(rs)),
        "tasks_with_gold_fn": len(fr),
        "fn_top1": at(fr, "fn_rank", 1),
        "fn_top5": at(fr, "fn_rank", 5),
    }


GATED = ("file_top5", "fn_top5")
