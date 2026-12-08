"""The MCP surface an AGENT sees, made small. Opt in with MCP_SURFACE=lean.

Measured on saved OpenHands runs (SWE-bench Verified, 19 tasks run in both arms): attaching the
engine made the median task cost +4% and the total +125%, and the reasons were in what the
server sends, not in what it knows:

  - 11 tool definitions, 16,600 characters, re-sent with EVERY model call -- the fixed part of
    each request went from 26,300 to 43,600 characters before the agent did anything
  - mcp_skeleton answered with the outline twice (a structured list AND the same as text) and
    pretty-printed JSON: 26,155 characters on average, 42,028 at most
  - mcp_query_context ran the DEFAULT blast radius: 19,367 characters on average, one answer of
    89,339 (40 snippets, 17 files, mostly examples/ and benchmarks/ scripts)
  - a whole-file view from the agent's own editor averaged 5,043

This module replaces, for MCP clients only, the registered tools with six that wrap the same
functions: shorter descriptions, plain-text answers, LOCAL_EDIT by default and a size cap. The
Python functions themselves are untouched -- every in-process caller (the SWE-bench pipeline,
the tests) gets exactly what it got before.
"""
import json
import os
import re
from pathlib import Path

KEEP = ("mcp_locate", "mcp_build_graph", "mcp_find_symbols", "mcp_skeleton", "mcp_query_context",
        "mcp_tests_for", "mcp_impact_analysis")
# Measured on the lean pilot (20 engine runs): mcp_build_graph was the first step of 19 runs,
# one whole model call each -- 7.2% of the arm's prompt tokens. With MCP_REPO_PATH set the
# graph is built on the first tool call and the tool is not offered at all.
# MCP_LEAN_TOOLS (comma list) narrows the set further; mcp_tests_for and mcp_impact_analysis
# were called in 0 of those 20 runs, but whether to hide them is a product choice, so the
# default keeps them.
# MCP_ABS_PATHS=1 (with MCP_REPO_PATH): every path in an answer is absolute, and absolute paths
# are accepted back. Measured on 133 OpenHands runs: ~1 step per run (15-20% of the locate
# arm's steps) was file_editor rejecting a relative path copied from a tool answer.


def _err(d):
    return isinstance(d, dict) and d.get("error")


def install(mcp, srv):
    """Swap the registered tool set for the lean one. `srv` is the mcp_server module."""
    for name in list(t.name for t in mcp._tool_manager.list_tools()):
        mcp.remove_tool(name)
    repo_env = os.environ.get("MCP_REPO_PATH", "").strip()
    root = repo_env.rstrip("/\\") if repo_env and os.environ.get("MCP_ABS_PATHS") == "1" else ""

    def _abs(f):
        """A repo-relative path as the agent's editor wants it (only with MCP_ABS_PATHS)."""
        return f"{root}/{f}" if root and f and not os.path.isabs(str(f)) else f

    def _rel(s):
        """Accept an absolute path (or a target holding one) where a repo-relative one is meant."""
        return s.replace(root + "/", "").replace(root + "\\", "") if root and s else s

    def ensure_graph():
        with srv.SERVER_STATE["lock"]:
            built = srv.SERVER_STATE.get("graph") is not None
        if not built and repo_env:
            srv.mcp_build_graph(repo_env, force_rebuild=False, watch=False)

    def build_graph(repo_path: str) -> str:
        return srv.mcp_build_graph(repo_path, force_rebuild=False, watch=False)

    def _text_search(query, limit=10):
        """Plain text search over the indexed source files, for words that are not symbol
        names -- a keyword argument (`follow_symlinks`), an attribute, a config key. On the
        pilot, 1 of 26 find_symbols calls asked for exactly that, found nothing, and the agent
        spent a terminal step grepping for it."""
        with srv.SERVER_STATE["lock"]:
            graph = srv.SERVER_STATE.get("graph") or {}
            repo = srv.SERVER_STATE.get("repo_path")
        words = [w for w in srv._WORD_RE.findall(query or "") if len(w) >= 4]
        if not words or not repo:
            return []
        pat = re.compile("|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True)))
        out = []
        for f in sorted((graph.get("functions") or {}).keys()):
            try:
                with open(os.path.join(repo, f), "r", encoding="utf-8", errors="replace") as fh:
                    for i, line in enumerate(fh, 1):
                        if pat.search(line):
                            out.append(f"{_abs(f)}:{i}: {line.strip()[:140]}")
                            if len(out) >= limit:
                                return out
            except Exception:  # noqa: BLE001
                continue
        return out

    def find_symbols(query: str, limit: int = 8) -> str:
        ensure_graph()
        d = srv.mcp_find_symbols(query=query, limit=limit)
        if _err(d):
            return "error: " + d["error"]
        lines = []
        for h in d.get("hits") or []:
            why = "; ".join((h.get("why") or [])[:2])
            # "~name": only a sub-word match, not the function the query named
            sym = (" :: " + ("~" if h.get("match") == "partial" else "") + h["symbol"]) if h.get("symbol") else ""
            lines.append(f"{_abs(h['file'])}{sym}   (score {h.get('score')}; {why})")
        if lines:
            return "\n".join(lines)
        txt = _text_search(query)
        if txt:
            return "no symbol matches; plain text matches:\n" + "\n".join(txt)
        return "no matches (not a symbol, and not in the indexed source files)"

    def skeleton(file_path: str) -> str:
        ensure_graph()
        d = srv.mcp_skeleton(file_path=_rel(file_path))
        if _err(d):
            return "error: " + d["error"]
        return d.get("text") or ""

    def query_context(target: str, max_chars: int = 12000) -> str:
        ensure_graph()
        target = _rel(target)
        d = srv.mcp_query_context(target=target, policy="LOCAL_EDIT")
        if _err(d):
            return "error: " + d["error"]
        snips = d.get("code_snippets") or []
        order = {"editable": 1, "reference": 3}
        want = target.split(":")[-1].strip().split(".")[-1]

        def rank(s):
            # the asked-for function first, then the rest of the editable code, then copies of
            # its pattern, then reference-only context; the cap drops from the end
            fn = str(s.get("function") or "")
            if s.get("kind") == "editable" and fn.split(".")[-1].strip() == want:
                return 0
            if (s.get("relation") or {}).get("direction") == "same_pattern":
                return 2
            return order.get(s.get("kind"), 4)
        out, used, omitted = [], 0, []
        asked = target.split(":")[-1].strip()
        for s in sorted(snips, key=rank):
            fn = s.get("function") or ""
            if fn in ("IMPORT_HEADER", "GLOBAL_SCOPE"):
                label = "imports" if fn == "IMPORT_HEADER" else "module scope"
            elif rank(s) == 0:
                label = asked   # the engine names a method by its bare name; say which one
            else:
                label = fn
            code = (s.get("code") or s.get("content") or "").rstrip()
            kind = s.get("kind") or "reference"
            note = (" -- " + s["why"]) if s.get("why") else ""
            block = f"### {_abs(s.get('file'))} :: {label}  [{kind}{', exact text' if kind == 'editable' else ''}]{note}\n{code}\n"
            if used + len(block) > max_chars and out:
                omitted.append(f"{_abs(s.get('file'))} :: {label} ({len(code)} chars)")
                continue
            out.append(block)
            used += len(block)
        if omitted:
            out.append("omitted to stay under %d chars (ask for one with its own target): %s"
                       % (max_chars, "; ".join(omitted)))
        return "\n".join(out)

    def tests_for(target: str) -> str:
        ensure_graph()
        d = srv.mcp_tests_for(target=_rel(target))
        if _err(d):
            return "error: " + d["error"]
        lines = [f"{_abs(t['file'])} :: {t['function']}   (depth {t.get('depth')})" for t in d.get("tests") or []]
        if not lines and d.get("test_files"):
            lines = ["(no test calls it directly; test files importing its module:)"]
            lines += [f"{_abs(t['file'])}   (import depth {t.get('depth')})" for t in d["test_files"]]
        return "\n".join(lines) or "no tests found"

    def impact_analysis(target: str, direction: str = "BOTH", max_depth: int = 2) -> str:
        ensure_graph()
        d = srv.mcp_impact_analysis(target=_rel(target), direction=direction, max_depth=max_depth)
        if _err(d):
            return "error: " + d["error"]

        def nodes(edges, end):
            seen, rows = set(), []
            for e in edges or []:
                n = e.get(end) or {}
                key = (n.get("file"), n.get("function"))
                if key in seen or not n.get("function"):
                    continue
                seen.add(key)
                rows.append(f"  {_abs(n.get('file'))} :: {n.get('function')}   (depth {e.get('depth')}, {e.get('edge_type')})")
            return rows
        up = nodes(d.get("upstream_edges"), "from")
        down = nodes(d.get("downstream_edges"), "to")
        out = [f"callers / dependents ({len(up)}):"] + (up[:30] or ["  none"])
        out += [f"calls ({len(down)}):"] + (down[:30] or ["  none"])
        comp = d.get("completeness")
        if isinstance(comp, dict) and comp.get("note"):
            out.append("note: " + str(comp["note"]))
        return "\n".join(out)

    combined = os.environ.get("MCP_LOCATE_MODE", "").strip().lower() == "combined"
    issue_file = os.environ.get("MCP_ISSUE_FILE", "").strip()

    def locate_combined(issue: str = "") -> str:
        """Retrieval + a cheap model, merged (api/locate_combined.py): up to 6 functions, best first,
        with their exact source. `issue` may be omitted when the host has loaded the task
        (MCP_ISSUE_FILE) -- copying a long issue into a tool call costs the agent output tokens."""
        ensure_graph()
        if not issue and issue_file:
            try:
                issue = Path(issue_file).read_text(encoding="utf-8", errors="replace")
            except Exception as e:  # noqa: BLE001
                return f"error: could not read the loaded issue: {e}"
        if not issue:
            return "error: pass the issue text"
        try:
            from api import locate_combined as _lc
        except ImportError:
            import locate_combined as _lc
        with srv.SERVER_STATE["lock"]:
            repo = srv.SERVER_STATE.get("repo_path")
        # verify + expand (+ graph hints): strict@6 60% -> 65% on 134 tasks, ~+2.5K picker tokens
        # (harness selftest/locate_eval6.py, 2026-10-09). MCP_LOCATE_UPGRADES=0 = the chain measured before.
        up = os.environ.get("MCP_LOCATE_UPGRADES", "1") != "0"
        # Accurate mode, off by default: MCP_LOCATE_RERANK=<model> (e.g. gemini-3.1-pro-preview, served from
        # MCP_RERANK_LOCATION, default "global") has a strong model read the 30 candidates' code and order them.
        # Measured (harness selftest/locate_eval6.py, 2026-10-10): strict@6 66% -> ~74%, any-right ~86% in the
        # top 10, no task made worse -- at about twice locate's tokens (~25K vs ~12K per task).
        res = _lc.locate_combined(srv, issue, repo, cache_file=os.environ.get("MCP_EMB_CACHE_FILE") or None,
                                  graph_hints=up, verify=up, expand=up,
                                  rerank_model=os.environ.get("MCP_LOCATE_RERANK", "").strip())
        if _err(res):
            return "error: " + res["error"]
        fns = res["functions"]
        if not fns:
            return "no candidates -- try mcp_find_symbols with the key words"
        head = ["most likely functions to change (best first; a fix may need more than one):"]
        for i, (f, q, s, e, _src) in enumerate(fns, 1):
            head.append(f"  {i}. {_abs(f)} :: {q}" + (f"  (lines {s}-{e})" if s else ""))
        out, used, budget = [], 0, 8000
        for f, q, s, e, src in fns:
            if not src:
                continue
            block = f"### {_abs(f)} :: {q}  (lines {s}-{e}) [exact text]\n{src.rstrip()}\n"
            if used + len(block) > budget and out:
                break
            out.append(block)
            used += len(block)
        shown = len(out)
        tail = ("" if shown >= len(fns) else
                f"\n(source shown for the first {shown}; for the rest use "
                f"mcp_query_context(target='FUNCTION:<file>:<name>'))")
        return "\n".join(head) + "\n\n" + "\n".join(out) + tail

    def locate(issue: str) -> str:
        """The 3 functions most likely to need the change, ranked, with the exact source of the
        best one (and anything repeating its code) -- see api/locate.py."""
        ensure_graph()
        try:
            from api import locate as _loc
        except ImportError:
            import locate as _loc
        ranked = _loc.locate(srv, issue, k=3)
        if _err(ranked):
            return "error: " + ranked["error"]
        if not ranked:
            return "no candidates -- try mcp_find_symbols with the key words"
        head = ["most likely places to change (best first):"]
        head += [f"  {i}. {_abs(r['file'])} :: {r['function']}  (lines {r['lines'][0]}-{r['lines'][1]}; {', '.join(r['why'])})"
                 for i, r in enumerate(ranked, 1)]
        best = ranked[0]
        code = query_context(f"FUNCTION:{best['file']}:{best['function']}", max_chars=9000)
        tail = ("\n\nFor the others: mcp_query_context(target='FUNCTION:<file>:<name>')."
                if len(ranked) > 1 else "")
        return "\n".join(head) + "\n\n" + code + tail

    def context_pack(issue: str = "", targets: str = "", max_chars: int = 24000) -> str:
        if not issue and not targets and issue_file:
            try:
                issue = Path(issue_file).read_text(encoding="utf-8", errors="replace")
            except Exception as e:  # noqa: BLE001
                return f"error: could not read the loaded issue: {e}"
        targets = ",".join(_rel(t.strip()) for t in (targets or "").split(",") if t.strip())
        return srv.mcp_context_pack(issue=issue, targets=targets, repo_path=repo_env, max_chars=max_chars)

    def check_change(diff: str = "", run_tests: bool = True, test_command: str = "") -> str:
        return srv.mcp_check_change(diff=diff, run_tests=run_tests, test_command=test_command, repo_path=repo_env)

    if combined:
        loc_entry = (locate_combined, "mcp_locate",
                     "Start here. Returns the functions most likely to need the change for this issue, "
                     "best first, with their exact source, ready to edit."
                     + (" Call it with no arguments: the issue is already loaded." if issue_file else
                        " Pass the issue text."))
    else:
        loc_entry = (locate, "mcp_locate",
                     "Start here: pass the issue text; returns the 3 functions most likely to need the "
                     "change and the exact source of the best one, ready to edit.")
    tools = [
        loc_entry,
        (build_graph, "mcp_build_graph",
         "Index the repository once, before the other mcp_* tools. Cached; fast on repeat."),
        (find_symbols, "mcp_find_symbols",
         "Which files and symbols a description points at. Pass words from the issue or an "
         "error message; returns ranked files with the matching symbol."),
        (skeleton, "mcp_skeleton",
         "Outline of one file: every function/class with its line span and signature, no bodies. "
         "Cheaper than viewing the file."),
        (query_context, "mcp_query_context",
         "The exact source of one function or method, plus any function in the same file that "
         "repeats its code. target='FUNCTION:<file>:<name>' or '...:<Class>.<method>'. Text marked "
         "'exact text' can be copied verbatim into an edit. Use instead of viewing the whole file."),
        (tests_for, "mcp_tests_for",
         "Tests that exercise a function -- the ones a change must keep passing. "
         "target='FUNCTION:<file>:<name>'."),
        (impact_analysis, "mcp_impact_analysis",
         "Who calls a function and what it calls (2 hops by default) -- check this before "
         "changing behaviour other code may rely on. target='FUNCTION:<file>:<name>'."),
        (context_pack, "mcp_context_pack",
         "Everything needed to write a fix in one answer: each function's exact source, where callers "
         "use it, what it depends on, copies of its code elsewhere, and tests that exercise it. Pass "
         "the issue text, or targets='file.py::func, file.py::Class.method' if you know the functions."),
        (check_change, "mcp_check_change",
         "After editing: what your change touches (callers, copies of the changed code you did not "
         "update) and the result of running ONLY the existing tests that cover it. No arguments "
         "needed: it reads the working tree's diff."),
    ]
    want = [t.strip() for t in os.environ.get("MCP_LEAN_TOOLS", "").split(",") if t.strip()]
    keep = []
    for fn, name, desc in tools:
        if name == "mcp_build_graph" and repo_env:
            continue          # built on the first call instead -- one model call less per task
        if want and name not in want:
            continue
        mcp.add_tool(fn, name=name, description=desc, structured_output=False)
        keep.append(name)
    return keep
