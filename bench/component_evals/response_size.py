"""What each tool costs the agent, in characters it reads back -- on both surfaces.

  schema         the tool list a client receives, re-sent with every model call
  per call       the text of each tool answer, as MCP delivers it (full: pretty-printed JSON)

Characters, not tokens: no model is in the loop here, and a character count is exact. The
agent runs (Phase 1+) count tokens as the provider bills them.
"""
from bench.common import engine, stats
from bench.component_evals.context import lean_mcp, parse_lean_blocks

APPLIES = {"swebench", "local"}
NAME = "response_size"

_schemas = {}


def schemas():
    if not _schemas:
        _schemas["full"] = engine.tool_schema_chars(engine.full_mcp())
        _schemas["lean"] = engine.tool_schema_chars(lean_mcp())
    return _schemas


def _calls(ctx, cfg):
    """(surface, tool, args) for this task: every target through every target-taking tool."""
    targets = ctx.targets[: cfg.max_targets]
    files = sorted({t.split(":")[1] for t in targets})
    query = ctx.issue or " ".join(t.split(":")[-1] for t in targets[:3])
    calls = []
    for t in targets:
        calls += [("full", "mcp_query_context", {"target": t}),
                  ("full", "mcp_tests_for", {"target": t}),
                  ("full", "mcp_impact_analysis", {"target": t}),
                  ("lean", "mcp_query_context", {"target": t}),
                  ("lean", "mcp_tests_for", {"target": t}),
                  ("lean", "mcp_impact_analysis", {"target": t})]
    for f in files:
        calls += [("full", "mcp_skeleton", {"file_path": f}), ("lean", "mcp_skeleton", {"file_path": f})]
    if query.strip():
        calls += [("full", "mcp_find_symbols", {"query": query}), ("lean", "mcp_find_symbols", {"query": query})]
    if ctx.issue:
        calls.append(("lean", "mcp_locate", {"issue": ctx.issue}))
    return calls


def run(ctx, cfg):
    if not ctx.targets:
        return {"skipped": "no targets"}
    rows = []
    for surface, tool, args in _calls(ctx, cfg):
        m = engine.full_mcp() if surface == "full" else lean_mcp()
        try:
            text = engine.call_tool_text(m, tool, args)
            row = {"surface": surface, "tool": tool, "chars": len(text)}
            if surface == "lean" and tool == "mcp_query_context":
                # the asked-for symbol comes first and is never truncated by the cap; the cap
                # governs everything after it
                blocks = parse_lean_blocks(text)
                row["target_chars"] = len(blocks[0]["code"]) if blocks else 0
                row["extra_chars"] = len(text) - row["target_chars"]
            rows.append(row)
        except Exception as e:  # noqa: BLE001
            rows.append({"surface": surface, "tool": tool, "chars": None, "error": str(e)[:200]})
    return {"calls": rows}


def summarize(records):
    sc = schemas()
    out = {"schema": {s: {"tools": len(v), "chars": sum(v.values()), "per_tool": v} for s, v in sc.items()}}
    rows = [c for r in records for c in r.get("calls", [])]
    for surface in ("full", "lean"):
        per = {}
        for c in rows:
            if c["surface"] == surface and c["chars"] is not None:
                per.setdefault(c["tool"], []).append(c["chars"])
        out[surface] = {tool: stats.dist(v) for tool, v in sorted(per.items())}
    lean = [c for c in rows if c["surface"] == "lean" and c["chars"] is not None]
    # what the cap governs: everything except the asked-for symbol's own code (query_context),
    # or the whole answer (every other tool)
    out["lean_max_beyond_target"] = max((c.get("extra_chars", c["chars"]) for c in lean), default=0)
    out["lean_max_target"] = max((c.get("target_chars", 0) for c in lean), default=0)
    out["call_errors"] = sum(1 for c in rows if c.get("error"))
    return out


GATED = ()          # absolute gate in the runner: no lean answer over the cap beyond the target itself
