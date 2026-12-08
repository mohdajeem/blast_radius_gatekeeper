"""Per-task state shared by the evals: the built graph's targets, and engine answers cached so
the same query_context call is never made twice for one task."""
import re
from pathlib import Path

from bench.common import align, engine, gold

POLICIES = ("LOCAL_EDIT", "DEFAULT", "LEAN")
_LEAN_HEAD = re.compile(r"^### (.+?) :: (.*?)  \[(editable|reference)[^\]]*\]")

_lean = None


def lean_mcp():
    global _lean
    if _lean is None:
        _lean = engine.lean_mcp()
    return _lean


def parse_lean_blocks(text):
    """Lean query_context text -> snippets shaped like the full surface's {file, function, kind, code}."""
    out, cur, body = [], None, []
    for line in (text or "").split("\n"):
        m = _LEAN_HEAD.match(line)
        if m or line.startswith("omitted to stay under "):
            if cur:
                cur["code"] = "\n".join(body).rstrip("\n")
                out.append(cur)
            cur, body = None, []
            if m:
                cur = {"file": m.group(1), "function": m.group(2), "kind": m.group(3)}
            continue
        if cur is not None:
            body.append(line)
    if cur:
        cur["code"] = "\n".join(body).rstrip("\n")
        out.append(cur)
    return out


class TaskContext:
    def __init__(self, task, root, targets, issue=None, diffs=None, gold_syms=None):
        self.task = task
        self.root = Path(root)
        self.targets = targets              # FUNCTION:<file>:<qualname> specs
        self.issue = issue
        self.diffs = diffs or {}            # gold source diffs (SWE-bench only)
        self.gold_syms = gold_syms or []    # [(file, entry)] holding the fix
        self._files = {}
        self._snips = {}

    @classmethod
    def for_swebench(cls, task, root):
        diffs = {p: d for p, d in gold.source_diffs(task["gold_patch"]).items() if not d.new_file}
        syms = gold.gold_symbols(engine.graph(), diffs)
        return cls(task, root, [engine.target_spec(f, e) for f, e in syms],
                   issue=task["issue"], diffs=diffs, gold_syms=syms)

    def lines(self, rel):
        """The file as the engine indexed it, or None when it cannot be read."""
        rel = (rel or "").replace("\\", "/")
        if rel not in self._files:
            try:
                self._files[rel] = align.file_lines((self.root / rel).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                self._files[rel] = None
        return self._files[rel]

    def snippets(self, policy):
        """Snippets returned for ALL targets under one policy. LEAN is the lean surface's text,
        one call per target as an agent would make them, parsed back into snippets."""
        if policy in self._snips:
            return self._snips[policy]
        if not self.targets:
            self._snips[policy] = ([], 0, [])
            return self._snips[policy]
        # one call per target, as an agent makes them: a batch call fails whole when any one
        # target does not resolve, which would hide what the other targets return
        snips, chars, errors, seen = [], 0, [], set()
        for t in self.targets:
            if policy == "LEAN":
                text = engine.call_tool_text(lean_mcp(), "mcp_query_context", {"target": t})
                if text.startswith("error:"):
                    errors.append(f"{t}: {text[:200]}")
                    continue
                chars += len(text)
                got = parse_lean_blocks(text)
            else:
                d = engine.srv().mcp_query_context(target=t, policy=policy)
                if d.get("error"):
                    errors.append(f"{t}: {d['error'][:200]}")
                    continue
                got = d.get("code_snippets") or []
                chars += sum(len(s.get("code") or "") for s in got)
            for s in got:
                key = (s.get("file"), s.get("function"), s.get("code"))
                if key not in seen:
                    seen.add(key)
                    snips.append(s)
        self._snips[policy] = (snips, chars, errors)
        return self._snips[policy]
