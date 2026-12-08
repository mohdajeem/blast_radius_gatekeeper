"""Given the gold target (a T1 task), does the returned context contain the lines the fix edits,
and how much of what comes back is the code being fixed?

  fix_line_recall    fix lines (rewritten lines, and both neighbours of each insertion) that
                     appear in the returned snippets, over all fix lines
  context_precision  returned lines that fall inside a gold symbol's span, over all returned
                     non-blank lines (lines the engine invents, such as pruning markers, count
                     as returned and never as precise)
  chars              characters of snippet text returned (LEAN: the whole tool answer)

Measured per policy: LOCAL_EDIT and DEFAULT on the full surface, LEAN as the lean surface's
mcp_query_context returns it.
"""
from bench.common import align, stats

APPLIES = {"swebench"}
NAME = "context_recall"


def run(ctx, cfg):
    if not ctx.targets:
        return {"skipped": "no existing symbol holds the fix (module-level or new code)"}
    fix = {(p, n) for p, d in ctx.diffs.items() for n in d.fix_lines()
           if ctx.lines(p) and n <= len(ctx.lines(p)) and ctx.lines(p)[n - 1].strip()}
    spans = {}
    for f, e in ctx.gold_syms:
        spans.setdefault(f, []).append((e["start_line"], e["end_line"]))
    out = {"targets": ctx.targets, "fix_lines": len(fix), "policies": {}}
    for policy in cfg.policies:
        snips, chars, errors = ctx.snippets(policy)
        covered, returned, inside = set(), 0, 0
        for s in snips:
            f = (s.get("file") or "").replace("\\", "/")
            code = s.get("code") or ""
            returned += sum(1 for l in code.split("\n") if l.strip())
            fl = ctx.lines(f)
            if fl is None:
                continue
            got = align.covered_lines(code, fl)
            covered |= {(f, n) for n in got}
            inside += sum(1 for n in got if any(a <= n <= b for a, b in spans.get(f, ())))
        out["policies"][policy] = {
            "recall": stats.rate(len(fix & covered), len(fix)),
            "precision": stats.rate(inside, returned),
            "chars": chars,
            "snippets": len(snips),
            "errors": errors,
        }
    return out


def summarize(records):
    rs = [r for r in records if "policies" in r]
    out = {"tasks": len(rs)}
    policies = sorted({p for r in rs for p in r["policies"]})
    for p in policies:
        rows = [r["policies"][p] for r in rs if p in r["policies"]]
        rec = [x["recall"] for x in rows if x["recall"] is not None]
        out[p] = {
            "recall_mean": round(sum(rec) / len(rec), 4) if rec else None,
            "full_recall_rate": stats.rate(sum(1 for x in rec if x >= 1.0), len(rec)),
            "precision": stats.dist([x["precision"] for x in rows]),
            "chars": stats.dist([x["chars"] for x in rows]),
            "tasks_with_errors": sum(1 for x in rows if x["errors"]),
        }
    return out


GATED = ("LOCAL_EDIT.recall_mean", "DEFAULT.recall_mean", "LEAN.recall_mean")
