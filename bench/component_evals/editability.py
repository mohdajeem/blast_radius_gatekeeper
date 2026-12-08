"""Does "editable" mean an edit can quote it?

mcp_query_context labels a snippet `editable` when each of its non-blank lines exists somewhere
in the file. A SEARCH/REPLACE edit needs more: the snippet as one contiguous, verbatim block.
This eval holds every editable-labelled snippet to that standard.

  truth          editable-labelled snippets found verbatim and contiguous, over all of them
  missed         reference-labelled snippets that ARE verbatim (quotable, but not offered as such)

Targets: the gold symbols on SWE-bench tasks; on fixtures and local repos, every target or a
seeded sample of the repo's functions.
"""
from bench.common import align, stats

APPLIES = {"swebench", "fixtures", "local"}
NAME = "editability"


def shape(function):
    """What kind of snippet: a symbol's own code, or a block the extractor assembles."""
    f = (function or "").strip()
    if f in ("IMPORT_HEADER", "imports"):
        return "imports"
    if f in ("GLOBAL_SCOPE", "module scope"):
        return "module_scope"
    return "symbol"


def run(ctx, cfg):
    if not ctx.targets:
        return {"skipped": "no targets"}
    checked = []
    for policy in cfg.policies:
        snips, _, _ = ctx.snippets(policy)
        for s in snips:
            fl = ctx.lines(s.get("file"))
            if fl is None:
                continue
            code = s.get("code") or ""
            if not code.strip():
                continue
            pos = align.exact_position(code, fl)
            checked.append({
                "policy": policy,
                "file": s.get("file"),
                "function": s.get("function"),
                "shape": shape(s.get("function")),
                "kind": s.get("kind"),
                "verbatim": pos is not None,
            })
    labelled = [c for c in checked if c["kind"] == "editable"]
    bad = [c for c in labelled if not c["verbatim"]]
    by_shape = {}
    for c in labelled:
        b = by_shape.setdefault(c["shape"], [0, 0])
        b[0] += 1
        b[1] += c["verbatim"]
    return {
        "by_shape": by_shape,
        "editable": len(labelled),
        "editable_verbatim": len(labelled) - len(bad),
        "reference": sum(1 for c in checked if c["kind"] != "editable"),
        "reference_verbatim": sum(1 for c in checked if c["kind"] != "editable" and c["verbatim"]),
        "violations": [f"{c['policy']} {c['file']} :: {c['function']}" for c in bad][:20],
    }


def summarize(records):
    rs = [r for r in records if "editable" in r]
    ed = sum(r["editable"] for r in rs)
    ok = sum(r["editable_verbatim"] for r in rs)
    ref = sum(r["reference"] for r in rs)
    shapes = {}
    for r in rs:
        for k, (n, v) in r.get("by_shape", {}).items():
            agg = shapes.setdefault(k, [0, 0])
            agg[0] += n
            agg[1] += v
    return {
        "tasks": len(rs),
        "truth_by_shape": {k: f"{v}/{n} ({v / n:.1%})" for k, (n, v) in sorted(shapes.items())},
        "editable_snippets": ed,
        "truth": stats.rate(ok, ed),
        "violations": ed - ok,
        "reference_snippets": ref,
        "missed": stats.rate(sum(r["reference_verbatim"] for r in rs), ref),
        "examples": [v for r in rs for v in r["violations"]][:15],
    }


GATED = ()          # absolute gate in the runner: truth must be 1.0
