"""Ground truth from a gold patch: which lines the fix touches and which symbols hold them.

Line numbers are in the ORIGINAL file (the base commit), because that is the file the engine
indexed and the file an agent has to edit.
"""
import re
from dataclasses import dataclass, field

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_TEST_PARTS = {"test", "tests", "testing", "__tests__", "spec", "specs"}


@dataclass
class FileDiff:
    path: str
    removed: set = field(default_factory=set)       # original lines deleted or rewritten
    inserts: set = field(default_factory=set)       # original line k: new lines go after k
    new_file: bool = False

    def fix_lines(self):
        """Lines a model must see to make this edit: what it rewrites, and both neighbours of
        every pure insertion (it has to quote one of them to place the new code)."""
        out = set(self.removed)
        for k in self.inserts:
            out.add(k)
            out.add(k + 1)
        return {n for n in out if n >= 1}


def parse_patch(patch):
    """Unified diff -> {path: FileDiff}. Deleted and renamed-from files are kept by old path."""
    files, cur, old_no = {}, None, 0
    src, pending_new = "", False
    for line in (patch or "").splitlines():
        if line.startswith("diff --git "):
            cur = None
            continue
        if line.startswith("--- "):
            src = line[4:].strip()
            pending_new = src == "/dev/null"
            continue
        if line.startswith("+++ "):
            dst = line[4:].strip()
            path = dst[2:] if dst.startswith("b/") else dst
            if path == "/dev/null":           # file deletion: keep the old name
                path = src[2:] if src.startswith("a/") else src
            cur = files.setdefault(path, FileDiff(path))
            cur.new_file = pending_new
            continue
        m = _HUNK_RE.match(line)
        if m:
            old_no = int(m.group(1))
            continue
        if cur is None or not line:
            if cur is not None and not line:   # a blank context line written without its space
                old_no += 1
            continue
        tag = line[0]
        if tag == " ":
            old_no += 1
        elif tag == "-":
            cur.removed.add(old_no)
            old_no += 1
        elif tag == "+":
            if (old_no - 1) not in cur.removed:     # not the replacement of a removed line
                cur.inserts.add(old_no - 1)
        # "\ No newline at end of file" and anything else: no line advance
    return files


def is_test_path(path):
    parts = path.replace("\\", "/").lower().split("/")
    name = parts[-1]
    return (bool(_TEST_PARTS & set(parts[:-1])) or name.startswith("test_")
            or name.endswith(("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts", "test.java")))


def source_diffs(patch):
    """The non-test files a gold patch edits (new files have no symbols to find yet)."""
    return {p: d for p, d in parse_patch(patch).items() if not is_test_path(p)}


def innermost_symbol(entries, line):
    """The smallest indexed span holding `line`: a method over its class, an attribute over both."""
    best = None
    for e in entries:
        st, en = e.get("start_line"), e.get("end_line")
        if not st or not en or not (st <= line <= en):
            continue
        if best is None or (en - st) < (best["end_line"] - best["start_line"]):
            best = e
    return best


def gold_symbols(graph, diffs):
    """[(file, entry)] that contain a rewritten line or a pure insertion's position.

    An insertion after line k belongs to a symbol only when the symbol spans both k and k+1;
    otherwise it is new module-level code (a new function), which no existing symbol owns.
    """
    funcs = graph.get("functions") or {}
    out, seen = [], set()
    for path, d in diffs.items():
        entries = [e for e in funcs.get(path) or [] if isinstance(e, dict) and not e.get("is_test")]
        hits = [innermost_symbol(entries, n) for n in sorted(d.removed)]
        for k in sorted(d.inserts):
            a, b = innermost_symbol(entries, k), innermost_symbol(entries, k + 1)
            hits.append(a if a is not None and a is b else None)
        for e in hits:
            if e is None:
                continue
            key = (path, e.get("class"), e["name"], e["start_line"])
            if key not in seen:
                seen.add(key)
                out.append((path, e))
    return out


# ----------------------------------------------------------------------------- test ids

_DJANGO_RE = re.compile(r"^(\w+) \(([\w.]+)\)")


def parse_test_id(test_id):
    """SWE-bench test id -> (file hint or None, function name).

    pytest:  'tests/test_x.py::TestC::test_y[param]' -> ('tests/test_x.py', 'test_y')
    django:  'test_y (validators.tests.TestValidators)' -> ('validators/tests', 'test_y')
    sympy:   'test_y'                                   -> (None, 'test_y')
    """
    tid = (test_id or "").strip()
    if "::" in tid:
        parts = tid.split("::")
        fn = re.sub(r"\[.*$", "", parts[-1]).strip()
        return parts[0], fn
    m = _DJANGO_RE.match(tid)
    if m:
        mod = m.group(2).split(".")
        # the last dotted part is usually the TestCase class; the module path is what is left
        mod_path = "/".join(mod[:-1]) if len(mod) > 1 else mod[0]
        return mod_path, m.group(1)
    fn = re.sub(r"\[.*$", "", tid.split()[0]) if tid else ""
    return None, fn


def test_matches(selected, test_id):
    """Is a SWE-bench test id among the selected (file, function) pairs?"""
    hint, fn = parse_test_id(test_id)
    for f, name in selected:
        bare = (name or "").split(".")[-1]
        if bare != fn:
            continue
        if hint is None or hint.rstrip("/") in f.replace("\\", "/"):
            return True
    return False
