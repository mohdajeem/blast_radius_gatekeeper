"""
Context pack and change check: the blast radius as two tools an agent (or a person) calls.

  context pack   for an issue -- or for functions you already know -- one block of text with what a
                 model needs to write the fix: each function's exact source, the lines where callers
                 use it, what it depends on (callee signatures, class chain, where each field it reads
                 is set or declared), other functions repeating its code, and the existing tests that
                 exercise it.
  check change   after an edit: the functions the diff changed, their callers, the existing tests
                 that reach them (call graph, 2 hops; importing test files as a fallback), copies of
                 the changed code left untouched, and -- optionally -- a run of only those tests, on
                 the change and on a clean checkout of HEAD, so a failure that was already there is
                 not blamed on the change.

Languages: Python, JavaScript, TypeScript, Java. Python source is read with `ast`; the others with
the spans the engine's graph already holds (tree-sitter). Tests run with the project's own runner:
pytest; vitest / jest / mocha / node --test (from package.json); Maven / Gradle. MCP_TEST_COMMAND or
test_command overrides it ({files} = test file paths, {classes} = Java test class names).

Measured in the SWE-bench harness this was ported from (mcp-benchmark-harness/swe_bench_verified_v2/
context_pack.py and blast_radius.py; Python): on 30 clean SWE-bench Verified tasks a pipeline built on
these two steps solved 17 vs stock OpenHands' 9 with the same model, at 0.27x the input tokens; the
test selection caught 42 of 54 real breaking patches running a median 2% of the test files.

Without a model: pass the functions (targets) and the pack is pure graph + source. With an issue and
no targets, the engine's locate picks them (api/locate_combined.py, any of the four languages: needs
sentence-transformers and google-genai, with GEMINI_API_KEY or VERTEX_PROJECT_ID). The graph must
index tests: SEMANTIC_INDEX_TESTS=1 (ensure_graph turns it on).

Command line (from src/):
    python api/context_pack.py pack  --repo PATH (--target FILE::FUNC ... | --issue-file F)
    python api/context_pack.py check --repo PATH [--diff-file F] [--run-tests] [--test-command CMD]
"""
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from build_graph import is_bundle_path, is_test_path as _graph_is_test_path  # noqa: E402

_PY_TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$")
_TRIVIAL = re.compile(r"^(return\b.{0,12}|pass|else:|try:|finally:|raise\b.{0,12}|break|continue|\)+:?|\]+|\}+;?|\);?|\{)$")
DEFAULT_TEST_COMMAND = "python -m pytest -q -p no:cacheprovider -rfE {files}"
# Inside the MCP server, stdin is the client's message pipe: a child process that inherits it can
# block on Windows (git diff hung 10 minutes there, 0.1 s outside). Children get an empty stdin.
_NO_STDIN = {"stdin": subprocess.DEVNULL, "timeout": 120}

LANGS = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
         ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript", ".java": "java",
         ".go": "go", ".rs": "rust"}


def lang_of(path):
    return LANGS.get(Path(str(path)).suffix.lower())


def _is_test(rel):
    rel = str(rel).replace("\\", "/")
    return bool(_PY_TEST_PATH.search(rel)) if rel.endswith(".py") else _graph_is_test_path(rel)


def _is_test_module(rel):
    """A file that holds tests, not a helper living next to them (conftest.py, test/helpers.js)."""
    name, rel = Path(rel).name, str(rel).replace("\\", "/")
    lang = lang_of(rel)
    if lang == "python":
        return name.startswith("test") or name.endswith("_test.py")
    if lang in ("javascript", "typescript"):
        return bool(re.search(r"[.\-_](tests?|spec)\.[cm]?[jt]sx?$", name)) or "/__tests__/" in "/" + rel
    if lang == "java":
        return bool(re.search(r"(Test|Tests|IT|TestCase)\.java$", name))
    if lang == "go":
        return name.endswith("_test.go")
    if lang == "rust":
        return name.endswith(".rs")
    return False


# JS/TS files that live under a test folder but are no test suite a runner can run: benchmarks, demo
# sketches, fixtures, helpers, scripts that regenerate specs. SWE-bench marked-1535: the only file the graph
# linked to the change was test/bench.js (it requires lib/marked.js directly) -- the check never ran a test;
# p5.js-5555/5771: manual-test-examples/**/sketch.js took 3 of the 4 slots.
_NOT_A_SUITE_DIRS = {"bench", "benchmark", "benchmarks", "perf", "manual-test-examples", "example", "examples",
                     "demo", "demos", "fixture", "fixtures", "__fixtures__", "__mocks__", "helpers"}
_NOT_A_SUITE_NAME = re.compile(r"^(bench(mark)?s?|perf|update[-_].*|.*[-_.]bench(mark)?)\.[cm]?[jt]sx?$", re.I)


def _not_a_suite(rel):
    rel = str(rel).replace("\\", "/")
    if lang_of(rel) not in ("javascript", "typescript"):
        return False
    parts = rel.lower().split("/")
    return any(p in _NOT_A_SUITE_DIRS for p in parts[:-1]) or bool(_NOT_A_SUITE_NAME.match(parts[-1]))


def _words(text):
    """Name words, 4+ letters, plural s dropped: friendly_errors -> {friendly, error}; RendererGL -> {renderer}."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return {w[:-1] if w.endswith("s") and len(w) > 4 else w
            for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 4}


# ---------------------------------------------------------------- graph access
def _state(srv):
    with srv.SERVER_STATE["lock"]:
        return srv.SERVER_STATE.get("graph") or {}, srv.SERVER_STATE.get("repo_path")


def _has_tests(graph):
    for f, fns in (graph.get("functions") or {}).items():
        if lang_of(f) and any(isinstance(x, dict) and x.get("is_test") for x in fns or []):
            return True
    return False


def ensure_graph(srv, repo):
    """Build or incrementally refresh the graph for repo, with tests indexed in every language.
    Returns a note when it had to switch test indexing on (one full rebuild), else ""."""
    repo = str(Path(repo).resolve())
    if os.environ.get("SEMANTIC_INDEX_TESTS", "js").strip().lower() != "1":
        # the default indexes only JS/TS tests; without Python / Java tests there is nothing to select
        os.environ["SEMANTIC_INDEX_TESTS"] = "1"
        srv.mcp_build_graph(repo, force_rebuild=True, watch=False)
        return "(test indexing was off: switched on and rebuilt the graph once; set SEMANTIC_INDEX_TESTS=1 to skip this)"
    srv.mcp_build_graph(repo, force_rebuild=False, watch=False)
    graph, _ = _state(srv)
    if not _has_tests(graph) and any(lang_of(f) for f in (graph.get("functions") or {})):
        # a cached graph from before test indexing was switched on (caches carry no settings key)
        srv.mcp_build_graph(repo, force_rebuild=True, watch=False)
    return ""


def _entries(graph, f):
    fns = graph.get("functions") or {}
    return fns.get(f) or fns.get(f.replace("/", "\\")) or []


def _label(e):
    return f"{e['class']}.{e['name']}" if e.get("class") else e["name"]


def graph_spans(srv, f, kinds_out=("class", "constant", "value")):
    """[(start, end, label, entry)] the graph holds for one file."""
    graph, _ = _state(srv)
    out = []
    for e in _entries(graph, str(f).replace("\\", "/")):
        if not isinstance(e, dict) or e.get("kind") in kinds_out or not e.get("name"):
            continue
        if e.get("start_line") and e.get("end_line"):
            out.append((e["start_line"], e["end_line"], _label(e), e))
    return out


def _source_functions(srv):
    """{file: [(start, end, label)]} for every non-test function in the graph (supported languages,
    built bundles left out -- lib/marked.esm.js copies src/ and would match everything as a copy; a
    lib/ folder in a repository with no src/ is the source itself, old marked's lib/marked.js)."""
    graph, repo = _state(srv)
    out = {}
    for f, entries in (graph.get("functions") or {}).items():
        rel = str(f).replace("\\", "/")
        if not lang_of(rel) or _is_test(rel) or (not rel.endswith(".py") and is_bundle_path(rel, repo)):
            continue
        spans = []
        for e in entries or []:
            if not isinstance(e, dict) or e.get("kind") in ("class", "constant", "value"):
                continue
            st, en, nm = e.get("start_line"), e.get("end_line"), e.get("name")
            if st and en and nm:
                spans.append((st, en, f"{e['class']}.{nm}" if e.get("class") else nm))
        if spans:
            out[rel] = spans
    return out


def callers(srv, target, limit=8):
    """Direct callers of FUNCTION:<file>:<name>, test code excluded: ['file :: function']."""
    try:
        d = srv.mcp_impact_analysis(target, policy="DEFAULT", direction="UPSTREAM", max_depth=1)
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(d, dict) or d.get("error"):
        return []
    out, seen = [], set()
    for e in d.get("upstream_edges") or []:
        n = e.get("from") or {}
        key = (n.get("file"), n.get("function"))
        if not n.get("function") or key in seen:
            continue
        seen.add(key)
        out.append(f"{n.get('file')} :: {n.get('function')}")
    return out[:limit]


def covering_tests(srv, target, limit=30, hops=2):
    """(test ids, test files) that reach the target -- call chain first, importing test files second.
    2 hops: deeper, nearly every function leads to the program's entry point and the selection turns
    into the whole suite (54 breaking patches: 2 hops caught 42, 6 hops the same 42 at twice the tests)."""
    try:
        d = srv.mcp_tests_for(target=target, hops=hops, limit=limit)
    except Exception:  # noqa: BLE001
        return [], []
    if not isinstance(d, dict) or d.get("error"):
        return [], []
    tests = [f"{t['file']}::{t['function']}" for t in d.get("tests") or []]
    files = [t["file"] for t in d.get("tests") or []] or [t["file"] for t in d.get("test_files") or []]
    return tests, [str(f).replace("\\", "/") for f in dict.fromkeys(files)]


# ---------------------------------------------------------------- reading source
def _read(repo, rel):
    try:
        return (Path(repo) / rel).read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def _git_head(repo, rel):
    try:
        return subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=repo, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=True, **_NO_STDIN).stdout
    except Exception:  # noqa: BLE001
        return None


def _find_def(tree, label):
    want = label.split(".")
    scope = tree
    if len(want) > 1:   # Class.method: look inside that class, not the first method of that name
        scope = next((n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == want[0]), tree)
    return next((n for n in ast.walk(scope)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == want[-1]), None)


def function_source(src, label):
    """Python: (start, end, source) of a function (decorators included), or (None, None, "")."""
    try:
        tree = ast.parse(src or "")
    except Exception:  # noqa: BLE001
        return None, None, ""
    node = _find_def(tree, label)
    if not node:
        return None, None, ""
    s = min([node.lineno] + [x.lineno for x in node.decorator_list])
    return s, node.end_lineno, "\n".join(src.split("\n")[s - 1:node.end_lineno])


def class_source(src, cls_name, max_lines=120):
    """Python: (start, end, source) of a class, cut to max_lines."""
    try:
        tree = ast.parse(src or "")
    except Exception:  # noqa: BLE001
        return None, None, ""
    node = next((n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == cls_name), None)
    if not node:
        return None, None, ""
    lines = src.split("\n")[node.lineno - 1:node.end_lineno]
    return node.lineno, node.end_lineno, "\n".join(lines[:max_lines]) + ("\n    ..." if len(lines) > max_lines else "")


def _cut(text, s, e, max_lines=None):
    lines = text.split("\n")[s - 1:e]
    if max_lines and len(lines) > max_lines:
        return "\n".join(lines[:max_lines]) + "\n    ..."
    return "\n".join(lines)


def source_of(srv, repo, f, label, text=None):
    """(start, end, source) of a function in any supported language, as the file is now."""
    text = _read(repo, f) if text is None else text
    if text is None:
        return None, None, ""
    if lang_of(f) == "python":
        return function_source(text, label)
    for s, e, lab, ent in graph_spans(srv, f, kinds_out=("class", "value")):
        if lab == label or (ent.get("is_test") and ent.get("name") == label):
            return s, e, _cut(text, s, e)
    return None, None, ""


def class_of(srv, repo, f, cls_name, max_lines=120, text=None):
    """(start, end, source) of a class, cut to max_lines."""
    text = _read(repo, f) if text is None else text
    if text is None:
        return None, None, ""
    if lang_of(f) == "python":
        return class_source(text, cls_name, max_lines)
    for s, e, lab, ent in graph_spans(srv, f, kinds_out=("value",)):
        if ent.get("kind") == "class" and lab == cls_name:
            return s, e, _cut(text, s, e, max_lines)
    return None, None, ""


# ---------------------------------------------------------------- pack sections
def _is_declaration(line, bare, lang):
    s = line.strip()
    if s.startswith(("def ", "async def ", ">>>", "...", "#", "//", "*", "/*")):
        return True
    if lang == "python":
        return False
    before = line.split(bare, 1)[0]
    if re.search(r"\bfunction\b", before):
        return True
    # `rateFor(member) {` / `public double discount(double amount) {` declare; a call has `(`, `=`,
    # `.`, `return`, `new` before the name, or ends in `;`
    plain = not re.search(r"[(=.,!&|?:+\-*/]|\breturn\b|\bnew\b|\bawait\b|\byield\b|\bthrow\b", before)
    return plain and s.endswith("{")


def call_sites(srv, repo, target_fn, caller_list, limit=6):
    """'file:line (in caller): code' -- the line in each caller that calls the target, not its whole body."""
    bare = target_fn.split(".")[-1]
    pat = re.compile(r"\b" + re.escape(bare) + r"\s*\(")
    spans = _source_functions(srv)
    out = []
    for c in caller_list:
        f, _, label = c.partition(" :: ")
        f = f.replace("\\", "/")
        span = next((s for s in spans.get(f, []) if s[2] == label or s[2].split(".")[-1] == label), None)
        src = _read(repo, f) if span else None
        if not src:
            continue
        lines = src.split("\n")
        for i in range(span[0] - 1, min(span[1], len(lines))):
            # not a call: an override sharing the name (its own `def runtest(`), a docstring example
            # (`>>> req = requests.request('GET', ...)` in requests/api.py), a comment
            if pat.search(lines[i]) and not _is_declaration(lines[i], bare, lang_of(f)):
                out.append(f"{f}:{i + 1} (in {label}): {lines[i].strip()[:160]}")
                break
        if len(out) >= limit:
            break
    return out


def test_sources(srv, repo, tests, limit=2, max_lines=25):
    out = []
    for t in tests[:limit]:
        f, _, fn = t.partition("::")
        _s, _e, code = source_of(srv, repo, f, fn)
        if code:
            lines = code.split("\n")
            out.append(f"{'#' if lang_of(f) == 'python' else '//'} {t}\n" + "\n".join(lines[:max_lines])
                       + ("\n    ..." if len(lines) > max_lines else ""))
    return out


_FILE_CLASS_AST_CACHE = {}
_PATTERN_FILE_CACHE = {}
_MAX_FILE_CACHE = 4000


def _stat_sig(repo, rel):
    try:
        st = os.stat(os.path.join(repo, rel))
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _class_index(srv, repo):
    """Python: {class name: [(file, ast.ClassDef, lines)]} over the graph's non-test files."""
    if len(_FILE_CLASS_AST_CACHE) > _MAX_FILE_CACHE:
        _FILE_CLASS_AST_CACHE.clear()
    idx = {}
    for rel in _source_functions(srv):
        if lang_of(rel) != "python":
            continue
        sig = _stat_sig(repo, rel)
        cache_key = (str(repo), rel)
        cached = _FILE_CLASS_AST_CACHE.get(cache_key)
        if sig is not None and cached is not None and cached[0] == sig:
            classes = cached[1]
        else:
            src = _read(repo, rel)
            if src is None:
                continue
            try:
                tree = ast.parse(src)
            except Exception:  # noqa: BLE001
                continue
            lines = src.split("\n")
            classes = [(n.name, n, lines) for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
            if sig is not None:
                _FILE_CLASS_AST_CACHE[cache_key] = (sig, classes)
        for cname, n, lines in classes:
            idx.setdefault(cname, []).append((rel, n, lines))
    return idx


def _base_names(cls):
    return [b.id if isinstance(b, ast.Name) else b.attr for b in cls.bases if isinstance(b, (ast.Name, ast.Attribute))]


def _attr_origin(idx, cls_name, attr, max_depth=6):
    """Python: where self.<attr> is set or defined, walking the class and its bases."""
    seen, queue = set(), [(cls_name, 0)]
    while queue:
        name, depth = queue.pop(0)
        if name in seen or depth > max_depth or name not in idx:
            continue
        seen.add(name)
        rel, cls, lines = idx[name][0]
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == attr:
                deco = [d.id for d in node.decorator_list if isinstance(d, ast.Name)]
                ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                return f"{'property' if 'property' in deco else 'method'} {name}.{attr}{ret} ({rel}:{node.lineno})"
        for node in ast.walk(cls):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                    if isinstance(t, ast.Attribute) and t.attr == attr and isinstance(t.value, ast.Name) \
                            and t.value.id == "self":
                        return f"set in {name} ({rel}:{node.lineno}): {lines[node.lineno - 1].strip()[:140]}"
        queue += [(b, depth + 1) for b in _base_names(cls)]
    return None


def _graph_class(srv, cls_name, prefer_file=None):
    """(file, entry) of a class in the graph's classes table, the given file first."""
    graph, _ = _state(srv)
    classes = graph.get("classes") or {}
    if prefer_file and cls_name in (classes.get(prefer_file) or {}):
        return prefer_file, classes[prefer_file][cls_name]
    for f, cs in classes.items():
        if cls_name in (cs or {}) and not _is_test(f):
            return str(f).replace("\\", "/"), cs[cls_name]
    return None, None


def _bases(entry):
    bases = list(entry.get("bases") or [])
    if not bases and entry.get("superclass"):
        bases = [b.strip() for b in re.split(r"[,\s]+", str(entry["superclass"]).split("<")[0]) if b.strip()]
    return [b.split(".")[-1] for b in bases]


def _graph_class_facts(srv, repo, f, cls_name, src, max_attrs=8):
    """JS / TS / Java: the class chain from the graph, and where each field the function reads is
    declared or assigned (the graph's field table, class-level declarations, `this.x = ...` lines)."""
    rows, chain, name, cf = [], [], cls_name, f
    seen = set()
    for _ in range(6):
        cf, entry = _graph_class(srv, name, cf)
        if not entry or name in seen:
            break
        seen.add(name)
        bases = _bases(entry)
        chain.append((name, cf, entry, bases))
        name = bases[0] if bases else None
        if not name:
            break
    if chain:
        rows.append("Class chain: " + " -> ".join(f"{n}({', '.join(b)})" if b else n for n, _f, _e, b in chain))
    used = list(dict.fromkeys(re.findall(r"\bthis\.(\w+)", src or "")))
    if lang_of(f) == "java":
        words = set(re.findall(r"\b([a-z_]\w*)\b", src or ""))
        for _n, _f, entry, _b in chain:
            used += [k for k in (entry.get("fields") or {}) if k in words and k not in used]
    facts = []
    for attr in used:
        origin = None
        for n, cfile, entry, _b in chain:
            text = _read(repo, cfile) or ""
            for s, e, lab, ent in graph_spans(srv, cfile, kinds_out=("value",)):
                if ent.get("kind") == "constant" and lab == f"{n}.{attr}":
                    origin = f"declared in {n} ({cfile}:{s}): {text.split(chr(10))[s - 1].strip()[:140]}"
                    break
            if not origin:
                s, e, _src = class_of(srv, repo, cfile, n, max_lines=100000, text=text)
                if s:
                    for i, line in enumerate(text.split("\n")[s - 1:e], s):
                        if re.search(r"\bthis\." + re.escape(attr) + r"\s*=[^=]", line):
                            origin = f"set in {n} ({cfile}:{i}): {line.strip()[:140]}"
                            break
            if not origin and (entry.get("fields") or {}).get(attr):
                origin = f"field of {n}, type {entry['fields'][attr]} ({cfile})"
            if not origin:
                for s, e, lab, ent in graph_spans(srv, cfile):
                    if lab == f"{n}.{attr}":
                        origin = f"method {n}.{attr} ({cfile}:{s}): {text.split(chr(10))[s - 1].strip()[:140]}"
                        break
            if origin:
                break
        if origin:
            facts.append(f"  {'this.' if lang_of(f) != 'java' else ''}{attr}: {origin}")
        if len(facts) >= max_attrs:
            break
    if facts:
        rows.append("What the fields it uses refer to:\n" + "\n".join(facts))
    return rows


def dependencies(srv, repo, f, label, src, idx=None, max_callees=8, max_attrs=8):
    """What the function uses: callees' signatures, its class chain, where each field it reads comes
    from. (On pytest-10081 the fix hinged on "what is self.parent here?"; without this the model
    expanded four whole classes to find out -- ~33K of a 78K-token run.)"""
    rows = []
    try:
        d = srv.mcp_impact_analysis(f"FUNCTION:{f}:{label}", policy="DEFAULT", direction="DOWNSTREAM", max_depth=1)
    except Exception:  # noqa: BLE001
        d = {}
    spans = _source_functions(srv)
    sigs, seen = [], set()
    for e in (d or {}).get("downstream_edges") or []:
        n = e.get("to") or {}
        cf, cfn = n.get("file"), n.get("function")
        if not cf or not cfn:
            continue
        # a method's node names its class separately: look it up as Class.method
        cfn = f"{n['class']}.{cfn}" if n.get("class") and "." not in cfn else cfn
        if (cf, cfn) in seen:
            continue
        seen.add((cf, cfn))
        cf = str(cf).replace("\\", "/")
        span = next((s for s in spans.get(cf, []) if s[2] == cfn), None)
        text = _read(repo, cf)
        if text and not span:
            # a class (its constructor call): the class line
            start, _e, _src = class_of(srv, repo, cf, cfn, max_lines=1, text=text)
            span = (start, None, cfn) if start else None
        if text and span:
            sigs.append(f"  {text.split(chr(10))[span[0] - 1].strip()[:150]}   ({cf})")
        if len(sigs) >= max_callees:
            break
    if sigs:
        rows.append("Calls:\n" + "\n".join(sigs))
    if "." in label:
        cls_name = label.split(".")[0]
        if lang_of(f) != "python":
            rows += _graph_class_facts(srv, repo, f, cls_name, src, max_attrs)
            return "\n".join(rows)
        idx = idx if idx is not None else _class_index(srv, repo)
        if cls_name in idx:
            chain, name = [], cls_name
            for _ in range(6):
                if not name or name not in idx:
                    break
                bases = _base_names(idx[name][0][1])
                chain.append(f"{name}({', '.join(bases)})" if bases else name)
                name = bases[0] if bases else None
            rows.append("Class chain: " + " -> ".join(chain))
            attrs = []
            for a in dict.fromkeys(re.findall(r"\bself\.(\w+)", src or "")):
                origin = _attr_origin(idx, cls_name, a)
                if origin:
                    attrs.append(f"  self.{a}: {origin}")
                if len(attrs) >= max_attrs:
                    break
            if attrs:
                rows.append("What self.<attr> refers to here:\n" + "\n".join(attrs))
    return "\n".join(rows)


# ---------------------------------------------------------------- data a function reads (JS / TS)
# marked keeps its grammar as top-level regex tables (src/rules.js: `inline.gfm = merge({}, inline.normal,
# { del: /.../ })`) that Tokenizer methods read as `this.rules.inline.del`. Three failed blind-run fixes
# (marked-1683, 1821, 1889) needed a change there; the pack showed only functions, so the model never
# saw the regex -- on 1821 its Tokenizer edit matched the real one and the rules.js half was missing.

_DATA_CACHE = {}
_JS_SKIP = {"node_modules", ".git", ".semantic_cache", "dist", "build", "lib", "coverage"}


def _ts_parser(rel):
    try:
        from tree_sitter import Language, Parser
        if rel.endswith((".ts", ".mts", ".cts")):
            import tree_sitter_typescript as tst
            return Parser(Language(tst.language_typescript()))
        if rel.endswith(".tsx"):
            import tree_sitter_typescript as tst
            return Parser(Language(tst.language_tsx()))
        import tree_sitter_javascript as tsjs
        return Parser(Language(tsjs.language()))
    except Exception:  # noqa: BLE001
        return None


def _statement_name(node, src):
    if node.type == "export_statement":
        decl = node.child_by_field_name("declaration")
        if decl is None:
            return None, None
        node = decl
    if node.type in ("lexical_declaration", "variable_declaration"):
        decls = [c for c in node.children if c.type == "variable_declarator"]
        if len(decls) == 1:
            n = decls[0].child_by_field_name("name")
            if n is not None and n.type == "identifier":
                return src[n.start_byte:n.end_byte].decode("utf-8", "replace"), node
    elif node.type == "expression_statement" and node.children and node.children[0].type == "assignment_expression":
        left = node.children[0].child_by_field_name("left")
        if left is not None and left.type in ("identifier", "member_expression"):
            return src[left.start_byte:left.end_byte].decode("utf-8", "replace").strip(), node
    return None, None


def _data_index(repo):
    """[(file, line, statement name, key, text)] for every object property inside a top-level
    statement (no function bodies) in the repo's non-test JS / TS files."""
    repo = str(repo)
    if repo in _DATA_CACHE:
        return _DATA_CACHE[repo]
    out = []
    for dirpath, dirnames, files in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in _JS_SKIP and not d.startswith(".")]
        for fn in files:
            rel = os.path.relpath(os.path.join(dirpath, fn), repo).replace("\\", "/")
            if lang_of(rel) not in ("javascript", "typescript") or _is_test(rel) or rel.endswith(".d.ts"):
                continue
            parser = _ts_parser(rel)
            text = _read(repo, rel)
            if parser is None or text is None or len(text) > 400000:
                continue
            src = text.encode("utf-8")
            tree = parser.parse(src)
            for stmt in tree.root_node.children:
                name, node = _statement_name(stmt, src)
                if not name:
                    continue
                stack = [node]
                while stack:
                    n = stack.pop()
                    if n.type in ("function", "function_expression", "arrow_function", "function_declaration",
                                  "method_definition", "class_body"):
                        continue
                    if n.type == "pair":
                        k = n.child_by_field_name("key")
                        if k is not None:
                            key = src[k.start_byte:k.end_byte].decode("utf-8", "replace").strip("'\"")
                            out.append((rel, n.start_point[0] + 1, name, key,
                                        src[n.start_byte:n.end_byte].decode("utf-8", "replace")))
                    stack.extend(n.children)
    _DATA_CACHE[repo] = out
    return out


_CHAIN = re.compile(r"(?<![\w$.])((?:this\.)?[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*){1,6})(?![\w$]|\s*\()")


def data_reads(repo, f, src, limit=6, max_lines=8):
    """Where the properties a JS / TS function reads (`this.rules.inline.del`) are defined: object
    properties inside top-level statements anywhere in the repo, matched on the property name and on a
    statement name that shares a segment with the chain (`inline.gfm` for `...inline.del`)."""
    if lang_of(f) not in ("javascript", "typescript"):
        return ""
    chains = []
    for m in _CHAIN.finditer(src or ""):
        parts = [x for x in m.group(1).split(".") if x != "this"]
        if len(parts) >= 2 and parts not in chains:
            chains.append(parts)
    if not chains:
        return ""
    rows, seen = [], set()
    index = _data_index(repo)
    for parts in chains:
        key, heads = parts[-1], set(parts[:-1])
        for rel, line, name, k, text in index:
            if k != key or not (heads & set(name.split("."))) or (rel, line) in seen:
                continue
            seen.add((rel, line))
            lines = text.split("\n")
            body = text if len(lines) <= max_lines else "\n".join(lines[:max_lines]) + "\n    ..."
            rows.append(f"  {rel}:{line}  {name}.{key}:\n    " + body.replace("\n", "\n    "))
            if len(rows) >= limit:
                break
        if len(rows) >= limit:
            break
    if not rows:
        return ""
    return ("Data it reads, defined elsewhere (a fix may need to change it; edit one property with "
            "symbol_name '<statement>.<key>', e.g. 'inline.gfm.del', and new_code '<key>: <value>'):\n"
            + "\n".join(rows))


# ---------------------------------------------------------------- same pattern, repo-wide
def _key_line(s):
    s = s.strip()
    return (len(s) >= 20 and any(c.isalnum() for c in s) and not _TRIVIAL.match(s)
            and not s.startswith(("#", '"""', "'''", "def ", "async def ", "class ", "@", "//", "/*", "*",
                                  "import ", "export ", "function ", "public ", "private ", "protected ")))


def similar_places(srv, repo, refs, exclude=(), old_lines=(), limit=5):
    """Functions anywhere in the repo that repeat a reference function's code: 2+ shared meaningful
    line pairs (the engine's measure), or a line the change removed still present (a copy left as it was)."""
    if len(_PATTERN_FILE_CACHE) > _MAX_FILE_CACHE:
        _PATTERN_FILE_CACHE.clear()
    ref_pairs = [(f, lab, srv._pattern_pairs(code)) for f, lab, code in refs]
    keys = {s.strip() for s in old_lines if _key_line(s)}
    exclude = set(exclude)
    all_spans = _source_functions(srv)
    # a function nested in the changed one, or the one it is nested in, shares its lines by
    # containment, not by copying (marked: the walkTokens closure inside Marked.use)
    ex_spans = [(f, st, en) for f, lab in exclude for st, en, l2 in all_spans.get(f, []) if l2 == lab]
    found = []
    repo_key = str(repo)
    for rel, spans in all_spans.items():
        sig = _stat_sig(repo, rel)
        span_key = tuple(spans)
        cache_key = (repo_key, rel)
        cached = _PATTERN_FILE_CACHE.get(cache_key)
        lines = None
        if sig is not None and cached is not None and cached[0] == sig and cached[1] == span_key:
            span_pairs, stripped_set = cached[2], cached[3]
        else:
            src = _read(repo, rel)
            if src is None:
                continue
            lines = src.split("\n")
            span_pairs = []
            for st, en, label in spans:
                pairs = frozenset(srv._pattern_pairs("\n".join(lines[st - 1:en])))
                span_pairs.append((st, en, label, pairs))
            stripped_set = frozenset(ln.strip() for ln in lines)
            if sig is not None:
                _PATTERN_FILE_CACHE[cache_key] = (sig, span_key, span_pairs, stripped_set)

        need_lines = bool(keys and (keys & stripped_set))
        if need_lines and lines is None:
            src = _read(repo, rel)
            lines = src.split("\n") if src is not None else []

        for st, en, label, pairs in span_pairs:
            if (rel, label) in exclude or any(f == rel and (st <= a <= b <= en or a <= st <= en <= b)
                                              for f, a, b in ex_spans):
                continue
            shared, of = 0, None
            for f, lab, rp in ref_pairs:
                n = len(rp & pairs)
                if n > shared:
                    shared, of = n, f"{f} :: {lab}"
            exact = [ln.strip() for ln in lines[st - 1:en] if ln.strip() in keys] if need_lines else []
            if shared >= 2 or exact:
                found.append({"file": rel, "function": label, "line": st, "shared_pairs": shared,
                              "of": of, "unchanged_copies": exact[:3]})
    found.sort(key=lambda x: (-(len(x["unchanged_copies"]) * 3 + x["shared_pairs"]), x["file"]))
    return found[:limit]


# ---------------------------------------------------------------- the pack
def parse_target(t):
    """'FUNCTION:file:Class.m', 'file::Class.m' or 'file:Class.m' -> (file, 'Class.m')."""
    t = t.strip()
    if t.startswith("FUNCTION:"):
        t = t[len("FUNCTION:"):]
        f, _, q = t.rpartition(":")
    elif "::" in t:
        f, _, q = t.partition("::")
    else:
        f, _, q = t.rpartition(":")
    return f.strip().replace("\\", "/"), q.strip()


def locate(srv, repo, issue, k=6):
    """The engine's locate (embeddings + a cheap model). {"functions": [...]} or {"error": ...}."""
    try:
        try:
            from api import locate_combined as LC
        except ImportError:
            import locate_combined as LC
    except Exception as e:  # noqa: BLE001
        return {"error": f"locate is not installed ({type(e).__name__}: {e}); pip install -r requirements-locate.txt, "
                         "or pass the functions as targets"}
    if not (os.environ.get("VERTEX_PROJECT_ID") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        return {"error": "locate needs a model: set GEMINI_API_KEY (or VERTEX_PROJECT_ID), or pass the functions as targets"}
    cache = os.environ.get("MCP_EMB_CACHE_FILE") or str(Path(repo) / ".semantic_cache" / "locate_embeddings.pkl")
    Path(cache).parent.mkdir(parents=True, exist_ok=True)
    up = os.environ.get("MCP_LOCATE_UPGRADES", "1") != "0"
    try:
        return LC.locate_combined(srv, issue, str(repo), cache_file=cache, k=k, graph_hints=up, verify=up, expand=up,
                                  rerank_model=os.environ.get("MCP_LOCATE_RERANK", "").strip())
    except Exception as e:  # noqa: BLE001
        return {"error": f"locate failed: {type(e).__name__}: {e}"}


def build_pack(srv, repo, issue="", targets=None, k=3, budget_chars=24000):
    """(pack text, info). targets: ['file::Class.method', ...] to start from; else locate on the issue."""
    repo = str(Path(repo).resolve())
    note = ensure_graph(srv, repo)
    if targets:
        fns = []
        for t in targets:
            f, q = parse_target(t)
            text = _read(repo, f)
            if text is None or not lang_of(f):
                continue
            s, e, src = source_of(srv, repo, f, q, text=text)
            if not src and "." in q:
                # a method the fix will ADD (pytest-5262: EncodedFile.mode): start from its class
                q = q.split(".")[0]
                s, e, src = class_of(srv, repo, f, q, text=text)
            elif not src:
                s, e, src = class_of(srv, repo, f, q, text=text)
            if src and (f, q) not in [(x[0], x[1]) for x in fns]:
                fns.append((f, q, s, e, src))
        if not fns:
            return "", {"error": "none of the targets was found (use file::function or file::Class.method, "
                                 "paths relative to the repository; Python, JavaScript, TypeScript or Java)"}
        k = max(k, len(fns))
        usage = None
    else:
        if not issue:
            return "", {"error": "pass the issue text, or the functions to start from (targets)"}
        res = locate(srv, repo, issue)
        if not isinstance(res, dict) or res.get("error") or not res.get("functions"):
            return "", {"error": (res or {}).get("error") or "locate found nothing"}
        fns, usage = res["functions"], res.get("usage")
    head = [("The functions to change" if targets else
             "The code graph's pick of the functions most likely to need the change (best first)")
            + ", with their blast radius: where callers use them, what they depend on, other places "
              "repeating their code, and existing tests that exercise them (read the tests for the "
              "expected behaviour). Paths are relative to " + repo + "."]
    if note:
        head.append(note)
    idx = _class_index(srv, repo) if any(lang_of(x[0]) == "python" for x in fns) else {}
    blocks, used = [], 0
    # "File: x / Function: y" labels on purpose: with "### file :: Class.method" a model copied the
    # whole label into its edit as the symbol name, and the edit did not apply (SWE-bench requests-1724)
    for i, (f, q, s, e, src) in enumerate(fns):
        if i >= k:
            head.append(f"  also possible: function {q} in file {f}")
            continue
        target = f"FUNCTION:{f}:{q}"
        cl = callers(srv, target)
        sites = call_sites(srv, repo, q, cl)
        tests, _files = covering_tests(srv, target)
        same = similar_places(srv, repo, [(f, q, src)], exclude=[(f, q)], limit=4) if src else []
        fence = lang_of(f) or ""
        part = [f"File: {f}\nFunction: {q}" + (f"\nLines: {s}-{e}" if s else ""),
                f"```{fence}\n{(src or '').rstrip()}\n```"]
        if sites:
            part.append("Used by callers at:\n" + "\n".join("  " + x for x in sites))
        elif cl:
            part.append("Called from: " + "; ".join(c.replace(" :: ", " function ") for c in cl[:6]))
        else:
            part.append("No callers found in the graph.")
        deps = dependencies(srv, repo, f, q, src, idx=idx)
        if deps:
            part.append(deps)
        data = data_reads(repo, f, src)
        if data:
            part.append(data)
        if same:
            part.append("Same code also in (a fix may be needed there too): "
                        + "; ".join(f"function {p['function']} in file {p['file']}" for p in same))
        ts = test_sources(srv, repo, tests)
        if ts:
            tfence = lang_of(tests[0].partition("::")[0]) or ""
            part.append(f"Existing tests exercising it ({len(tests)} found), first {len(ts)}:\n```{tfence}\n"
                        + "\n\n".join(ts) + "\n```")
        elif tests:
            part.append("Existing tests exercising it: " + ", ".join(tests[:6]))
        block = "\n".join(part)
        if used + len(block) > budget_chars and blocks:
            head.append(f"  (left out for size: function {q} in file {f} -- ask for it as a target)")
            continue
        blocks.append(block)
        used += len(block)
    text = "\n".join(head) + "\n\n" + "\n\n".join(blocks)
    return text, {"picks": [(f, q) for f, q, *_ in fns], "usage": usage, "chars": len(text)}


# ---------------------------------------------------------------- after the edit
def changed_lines(diff_text):
    """{file: set of new-side line numbers the diff added or deleted at}."""
    out, cur, new = {}, None, 0
    for line in (diff_text or "").splitlines():
        m = re.match(r"^\+\+\+ (?:b/)?(\S+)", line)
        if m:
            cur = None if m.group(1) == "/dev/null" else m.group(1)
            continue
        if line.startswith("--- "):
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            new = int(m.group(1))
            continue
        if cur is None:
            continue
        if line.startswith("+"):
            out.setdefault(cur, set()).add(new)
            new += 1
        elif line.startswith("-"):
            out.setdefault(cur, set()).add(new)
        elif line.startswith(" "):
            new += 1
    return out


def _python_spans(text):
    try:
        tree = ast.parse(text or "")
    except Exception:  # noqa: BLE001
        return None
    spans = []

    def walk(node, cls):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.ClassDef):
                walk(ch, cls or ch.name)
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                spans.append((start, ch.end_lineno, f"{cls}.{ch.name}" if cls else ch.name))
                walk(ch, cls)
    walk(tree, None)
    return spans


def changed_functions(srv, repo, diff_text):
    """[(file, 'Class.method' or 'func')] the diff touches, read from the files as they are now
    (Python with ast; JS / TS / Java with the refreshed graph's spans, a changed field included)."""
    found = []
    for f, lines in changed_lines(diff_text).items():
        if not lang_of(f) or _is_test(f):
            continue
        if lang_of(f) == "python":
            spans = _python_spans(_read(repo, f))
            if spans is None:
                continue
            fields = []
        else:
            spans = [(s, e, lab) for s, e, lab, _ent in graph_spans(srv, f)]
            fields = [(s, e, lab) for s, e, lab, ent in graph_spans(srv, f, kinds_out=("class", "value"))
                      if ent.get("kind") == "constant" and ent.get("class")]
        for ln in sorted(lines):
            inside = [s for s in spans if s[0] <= ln <= s[1]] or [s for s in fields if s[0] <= ln <= s[1]]
            if inside:
                name = max(inside, key=lambda s: s[0])[2]
                if (f, name) not in found:
                    found.append((f, name))
    return found


def removed_lines(diff_text):
    """Lines the diff really changed: removed and not re-added as-is (a re-indent is no change)."""
    minus = [l[1:] for l in (diff_text or "").splitlines() if l.startswith("-") and not l.startswith("---")]
    plus = {l[1:].strip() for l in (diff_text or "").splitlines() if l.startswith("+") and not l.startswith("+++")}
    return [l for l in minus if l.strip() not in plus]


def git_diff(repo):
    """The working tree's change against HEAD (staged and unstaged), or None outside git."""
    try:
        return subprocess.run(["git", "diff", "HEAD"], cwd=repo, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", check=True, **_NO_STDIN).stdout
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- running tests
def _package_json(repo):
    try:
        return json.loads((Path(repo) / "package.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


_BUILD_FILES = {"javascript": ("package.json",), "typescript": ("package.json",),
                "java": ("pom.xml", "build.gradle", "build.gradle.kts")}


def project_dir(repo, rel, lang):
    """The package or module a test file belongs to: the nearest folder above it holding its build
    file (package.json, pom.xml, build.gradle), relative to the repo; "" for the repo root. In a
    monorepo each package has its own runner and its own node_modules (or each Maven / Gradle
    module its own build), so its tests run from there."""
    names = _BUILD_FILES.get(lang)
    if not names:
        return ""
    parts = Path(str(rel).replace("\\", "/")).parent.parts
    for i in range(len(parts), 0, -1):
        d = Path(*parts[:i])
        if any((Path(repo) / d / n).exists() for n in names):
            return d.as_posix()
    return ""


def default_command(repo, lang, module=""):
    """The project's own test command for one language, with {files} / {classes}; None if unknown.
    repo: the folder the command runs in. module: a Maven / Gradle sub-module (relative path) whose
    tests to run from the root build."""
    if lang == "python":
        return DEFAULT_TEST_COMMAND
    if lang in ("javascript", "typescript"):
        pkg = _package_json(repo)
        deps = set(pkg.get("dependencies") or {}) | set(pkg.get("devDependencies") or {})
        script = str((pkg.get("scripts") or {}).get("test") or "")
        if "vitest" in deps or "vitest" in script:
            return "npx vitest run {files}"
        if "jest" in deps or "jest" in script:
            return "npx jest --ci {files}"
        if "mocha" in deps or "mocha" in script:
            return "npx mocha {files}"
        # Node's built-in runner (Node 22.18+ / 23.6+ also runs .ts by stripping the types)
        return "node --test --test-reporter=tap {files}"
    if lang == "java":
        win = os.name == "nt"
        if (Path(repo) / "pom.xml").exists():
            mvn = ("mvnw.cmd" if win else "./mvnw") if (Path(repo) / ("mvnw.cmd" if win else "mvnw")).exists() else "mvn"
            # a sub-module is built from the root with the modules it depends on (-pl ... -am)
            pl = f" -pl {module} -am" if module else ""
            return mvn + " -q test" + pl + " -Dtest={classes} -Dsurefire.failIfNoSpecifiedTests=false -DfailIfNoTests=false"
        if (Path(repo) / "build.gradle").exists() or (Path(repo) / "build.gradle.kts").exists() \
                or (Path(repo) / "settings.gradle").exists() or (Path(repo) / "settings.gradle.kts").exists():
            gw = ("gradlew.bat" if win else "./gradlew") if (Path(repo) / ("gradlew.bat" if win else "gradlew")).exists() else "gradle"
            task = (":" + module.replace("/", ":") + ":test") if module else "test"
            return gw + " " + task + " {gradle_tests}"
    if lang == "go":
        return "go test -v ./..."
    if lang == "rust":
        return "cargo test"
    return None


def _fill(command, files):
    classes = [Path(f).stem for f in files]
    return (command.replace("{files}", " ".join(shlex.quote(f) for f in files))
                   .replace("{classes}", ",".join(classes))
                   .replace("{gradle_tests}", " ".join(f"--tests {c}" for c in classes)))


_FAIL_PATTERNS = [
    re.compile(r"^(?:FAILED|ERROR) (\S+)"),                                       # pytest -rfE
    re.compile(r"^\s*not ok \d+ - (.+?)(?:\s+#\s.*)?$"),                          # TAP (node --test)
    re.compile(r"^\s*●\s+(.+?)\s*$"),                                             # jest
    re.compile(r"^\s*FAIL\s+(\S+\s+>\s+.+?)(?:\s+\d+ms)?\s*$"),                   # vitest
    re.compile(r"^\[ERROR\]\s{2,}([A-Za-z_$][\w$]*\.[A-Za-z_$][\w$]*)(?::\d+)?"),  # Maven surefire
    re.compile(r"^(\S+ > .+?) FAILED$"),                                          # Gradle
    re.compile(r"^--- FAIL:\s+(\S+)"),                                             # go test
    re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED$"),                               # cargo test
]


def parse_results(out):
    """(failed test ids, counts) from pytest, TAP (node --test), jest, vitest, Maven or Gradle output."""
    failed = []
    for line in (out or "").splitlines():
        for rx in _FAIL_PATTERNS:
            m = rx.match(line.rstrip())
            if m:
                tid = m.group(1).strip()
                if tid and not tid.startswith("Test suite failed") and tid not in failed:
                    failed.append(tid)
                break
    counts = {}
    for n, kind in re.findall(r"(\d+) (passed|failed|errors?)\b", out or ""):
        counts["error" if kind.startswith("error") else kind] = int(n)
    for kind, n in re.findall(r"^# (pass|fail) (\d+)\s*$", out or "", re.M):        # TAP summary
        counts["passed" if kind == "pass" else "failed"] = int(n)
    mv = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", out or "")  # Maven summary
    if mv:
        run, fl, er = (int(x) for x in mv[-1])
        counts.update({"passed": run - fl - er, "failed": fl, "error": er})
    gr = re.findall(r"(\d+) tests? completed, (\d+) failed", out or "")                # Gradle summary
    if gr:
        done, fl = (int(x) for x in gr[-1])
        counts.update({"passed": done - fl, "failed": fl})
    rs_sum = re.findall(r"test result: (?:ok|FAILED)\.\s+(\d+) passed;\s+(\d+) failed;", out or "")  # cargo test
    if rs_sum:
        ps, fl = (int(x) for x in rs_sum[-1])
        counts.update({"passed": ps, "failed": fl})
    go_pass = len(re.findall(r"^--- PASS:\s+\S+", out or "", re.M))
    go_fail = len(re.findall(r"^--- FAIL:\s+\S+", out or "", re.M))
    if go_pass or go_fail:
        counts.update({"passed": go_pass, "failed": go_fail})
    return failed, counts


def _plan(cwd, files, explicit):
    """[(folder to run in, command)]: an explicit command runs once from the repo root with repo paths;
    otherwise one command per language and package / module, with paths relative to where it runs."""
    if explicit:
        return [(cwd, _fill(explicit, files), None)]
    groups = {}
    for f in files:
        lang = lang_of(f)
        groups.setdefault((lang, project_dir(cwd, f, lang)), []).append(f)
    plan = []
    for (lang, pdir), group in groups.items():
        if lang == "java":
            # Maven / Gradle sub-modules build from the root build, when there is one
            root_build = default_command(cwd, lang)
            if pdir and root_build:
                plan.append((cwd, _fill(default_command(cwd, lang, module=pdir), group), None))
                continue
            run_in = os.path.join(cwd, pdir) if pdir else cwd
            template = default_command(run_in, lang)
        else:
            run_in = os.path.join(cwd, pdir) if pdir else cwd
            template = default_command(run_in, lang)
        if not template:
            plan.append((run_in, None, f"no test command for {lang} here (no Maven/Gradle build found): set MCP_TEST_COMMAND"))
            continue
        rel = [os.path.relpath(os.path.join(cwd, f), run_in).replace("\\", "/") for f in group]
        plan.append((run_in, _fill(template, rel), None))
    return plan


def run_tests(cwd, files, command=None, timeout=600, extra_pythonpath=None):
    """Run test files with the project's runner, one command per language and package. {"failed", "counts", ...}."""
    explicit = command or os.environ.get("MCP_TEST_COMMAND")
    env = dict(os.environ)
    if extra_pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(extra_pythonpath + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    res = {"status": "ran", "commands": [], "failed": [], "counts": {}, "exit": 0, "tail": "", "seconds": 0.0}
    t0 = time.time()
    for run_in, cmd, err in _plan(cwd, files, explicit):
        if not cmd:
            res["status"] = "unavailable"
            res["error"] = err
            continue
        where = os.path.relpath(run_in, cwd).replace("\\", "/")
        res["commands"].append(cmd if where == "." else f"(in {where}) {cmd}")
        try:
            p = subprocess.run(cmd, cwd=run_in, shell=True, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            res["status"] = "timeout"
            break
        out = (p.stdout or "") + (p.stderr or "")
        failed, counts = parse_results(out)
        res["failed"] += [t for t in failed if t not in res["failed"]]
        for k, v in counts.items():
            res["counts"][k] = res["counts"].get(k, 0) + v
        res["exit"] = res["exit"] or p.returncode
        res["tail"] = (res["tail"] + "\n" + out[-2500:])[-2500:]
    res["command"] = " && ".join(res["commands"])
    res["seconds"] = round(time.time() - t0, 1)
    return res


def _link_dir(src, dst):
    """A directory link the clean checkout can use (node_modules): a junction on Windows (no admin
    rights needed), a symlink elsewhere. True when made."""
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(src), str(dst))
        else:
            os.symlink(str(src), str(dst), target_is_directory=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def _unlink_dir(path):
    """Remove the link itself, never what it points to. True when it is gone."""
    try:
        if os.name == "nt":
            os.rmdir(path)      # removes a junction without touching its target
        else:
            os.unlink(path)
        return not os.path.lexists(path)
    except Exception:  # noqa: BLE001
        return False


_SKIP_DIRS = {".git", ".semantic_cache", ".venv", "venv", "__pycache__", "dist", "build", "target", ".gradle"}


def node_modules_dirs(repo, limit=500):
    """Every installed-packages folder in the repo (repo-relative), monorepo packages included."""
    out = []
    for dirpath, dirnames, _files in os.walk(repo):
        if "node_modules" in dirnames:
            out.append(os.path.relpath(os.path.join(dirpath, "node_modules"), repo))
        dirnames[:] = [d for d in dirnames if d != "node_modules" and d not in _SKIP_DIRS]
        if len(out) >= limit:
            break
    return out


def _run_on_head(repo, files, command, timeout):
    """The same tests on a clean checkout of HEAD in a temporary git worktree (the repo is not touched).
    JS/TS: every node_modules folder of the repo is linked in at the same place (a fresh checkout has
    no installed packages; a monorepo has one folder per package)."""
    tmp = tempfile.mkdtemp(prefix="blast_base_")
    wt = os.path.join(tmp, "head")
    links = []
    safe_to_delete = True
    try:
        r = subprocess.run(["git", "worktree", "add", "--detach", wt, "HEAD"], cwd=repo, capture_output=True, text=True,
                           **_NO_STDIN)
        if r.returncode != 0:
            return {"status": "unavailable", "error": (r.stderr or "")[-300:]}
        if any(lang_of(f) in ("javascript", "typescript") for f in files):
            for rel in node_modules_dirs(repo):
                dst = os.path.join(wt, rel)
                if os.path.isdir(os.path.dirname(dst)) and not os.path.lexists(dst) and _link_dir(os.path.join(repo, rel), dst):
                    links.append(dst)
        # the clean copy first on the import path, so an editable install of the repo does not win
        return run_tests(wt, files, command, timeout, extra_pythonpath=[wt, os.path.join(wt, "src")])
    finally:
        for link in links:
            if not _unlink_dir(link):
                # never let a recursive delete reach the real node_modules through the link
                safe_to_delete = False
        if safe_to_delete:
            subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo, capture_output=True, **_NO_STDIN)
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True, **_NO_STDIN)


# ---------------------------------------------------------------- change propagation
# Large fixes are often one change plus mechanical follow-up: p5.js-3769 changed how enableAttrib is
# called and then updated every caller across five files. The graph knows every caller, so when a changed
# function's parameters differ from HEAD -- or a function was removed or renamed -- the check lists the call
# sites that still use the old form, for the next turn to update.

def _declared_params(text, label, lang):
    """The parameter list of `label` in this source text, normalised; None if not found."""
    name = label.split(".")[-1]
    if lang == "python":
        try:
            tree = ast.parse(text or "")
        except Exception:  # noqa: BLE001
            return None
        node = _find_def(tree, label)
        if node is None:
            return None
        a = node.args
        names = [x.arg for x in getattr(a, "posonlyargs", [])] + [x.arg for x in a.args]
        names += ["*" + a.vararg.arg] if a.vararg else []
        names += [x.arg for x in a.kwonlyargs] + (["**" + a.kwarg.arg] if a.kwarg else [])
        return tuple(names)
    body = text or ""
    if "." in label:
        # a method: look inside its class first
        m = re.search(r"\bclass\s+" + re.escape(label.split(".")[0]) + r"\b", body)
        if m:
            body = body[m.start():]
    n = re.escape(name)
    for rx in (r"\bfunction\s*\*?\s+" + n + r"\s*\(([^)]*)\)",
               r"(?:^|[\s.])" + n + r"\s*=\s*(?:async\s+)?function\b[^(]*\(([^)]*)\)",
               r"(?:^|[\s.])" + n + r"\s*=\s*(?:async\s*)?\(([^)]*)\)\s*=>",
               r"(?m)^[ \t]*(?:(?:static|async|public|private|protected|final|abstract|synchronized|override|readonly|get|set)\s+)*"
               r"(?:[\w<>\[\],.?]+\s+)?" + n + r"\s*\(([^)]*)\)\s*(?::[^{;]*)?(?:\{|throws\b)"):
        m = re.search(rx, body)
        if m:
            return tuple(" ".join(x.split()) for x in m.group(1).split(",") if x.strip())
    return None


def _defined_names(text, lang):
    """Function / method names defined in a source text (for spotting a removed or renamed one)."""
    if lang == "python":
        try:
            return {n.name for n in ast.walk(ast.parse(text or "")) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        except Exception:  # noqa: BLE001
            return set()
    names = set(re.findall(r"\bfunction\s*\*?\s+([A-Za-z_$][\w$]*)\s*\(", text or ""))
    names |= set(re.findall(r"[\s.]([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b", text or ""))
    names |= set(re.findall(r"(?m)^[ \t]+(?:(?:static|async|public|private|protected|final|get|set)\s+)*(?:[\w<>\[\],.?]+\s+)?"
                            r"([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^{;]*)?\{", text or ""))
    return {x for x in names if x not in ("if", "for", "while", "switch", "catch", "return", "function", "constructor")}


def _text_call_sites(srv, repo, name, skip_file, limit=10):
    """'file:line: code' wherever `name(` is still called (non-test files), for a removed or renamed function."""
    pat = re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*\(")
    out = []
    for rel in _source_functions(srv):
        text = _read(repo, rel)
        if not text or name not in text:
            continue
        for i, line in enumerate(text.split("\n"), 1):
            if pat.search(line) and not _is_declaration(line, name, lang_of(rel)):
                out.append(f"{rel}:{i}: {line.strip()[:150]}")
                if len(out) >= limit:
                    return out
    return out


def propagation(srv, repo, diff_text, fns, limit=20):
    """[{function, before, after, call_sites}] for changed functions whose parameters differ from HEAD, and
    [{function, removed: True, call_sites}] for functions that existed at HEAD and are gone now."""
    out = []
    for f, label in fns:
        lang = lang_of(f)
        before, after = _declared_params(_git_head(repo, f) or "", label, lang), _declared_params(_read(repo, f) or "", label, lang)
        if before is None or after is None or before == after:
            continue
        cl = callers(srv, f"FUNCTION:{f}:{label}", limit=50)
        sites = call_sites(srv, repo, label, cl, limit=limit)
        out.append({"function": f"{f} :: {label}", "before": list(before), "after": list(after),
                    "callers": len(cl), "call_sites": sites})
    for f in changed_lines(diff_text):
        lang = lang_of(f)
        if not lang or _is_test(f):
            continue
        gone = _defined_names(_git_head(repo, f) or "", lang) - _defined_names(_read(repo, f) or "", lang)
        for name in sorted(gone)[:5]:
            sites = _text_call_sites(srv, repo, name, f)
            if sites:
                out.append({"function": f"{f} :: {name}", "removed": True, "call_sites": sites})
    return out


def compare_runs(after, base):
    """Which failures the change caused. When the clean HEAD's run failed with nothing passing while tests
    pass with the change, HEAD could not really run them (packages missing in the clean copy, a build
    that needs setup): say so instead of guessing -- the failures may or may not be the change's.
    A run that exits 0 is a clean run even with no counts: `mvn -q` prints nothing when all pass."""
    if base.get("status") != "ran":
        return {}
    if base.get("exit") not in (0, None) and (base.get("counts") or {}).get("passed", 0) == 0             and (after.get("counts") or {}).get("passed", 0) > 0:
        return {"head_inconclusive": True}
    before = set(base.get("failed") or [])
    return {"new_failures": [t for t in after["failed"] if t not in before],
            "already_failing": [t for t in after["failed"] if t in before]}


def area_tests(srv, changed, limit=4):
    """No test reaches the change through the graph (p5.js tests load the built bundle, not src/): the
    test files of the same area -- named after the changed file first (RendererGL), then its folder
    (webgl). p5.js-3680: a fix that passed its own tests broke 11 others no check had run."""
    graph, _ = _state(srv)
    tests = sorted({str(f).replace("\\", "/") for f, fns in (graph.get("functions") or {}).items()
                    if lang_of(f) and any(isinstance(x, dict) and x.get("is_test") for x in fns or [])})
    tests = [t for t in tests if (_is_test_module(t) or lang_of(t) in ("javascript", "typescript"))
             and not _not_a_suite(t)]
    picked = []
    for f in changed:
        stem = re.sub(r"^p5\.", "", Path(f).stem).split(".")[0].lower()
        folder = Path(f).parent.name.lower()
        by_name = [t for t in tests if stem and len(stem) >= 4 and stem in Path(t).name.lower()]
        by_folder = [t for t in tests if folder and folder in [p.lower() for p in Path(t).parent.parts]]
        # then a shared word: p5.js-5305 changed friendly_errors/fes_core.js, its tests are core/error_helpers.js
        words = _words(Path(f).stem) | _words(Path(f).parent.name)
        by_word = [t for t in tests if words & _words(Path(t).stem)]
        for t in by_name + by_folder + by_word:
            if t not in picked:
                picked.append(t)
    return picked[:limit]


def check_change(srv, repo, diff_text=None, run=False, test_command=None, compare_head=True,
                 max_fns=5, max_files=6, timeout=600):
    """Blast radius of a change: changed functions, their callers, covering tests, copies of the changed
    code left untouched, and (run=True) the result of running only those tests."""
    repo = str(Path(repo).resolve())
    if diff_text is None or not diff_text.strip():
        diff_text = git_diff(repo)
        if diff_text is None:
            return {"error": "not a git repository: pass the diff"}
        if not diff_text.strip():
            return {"error": "no change: the working tree matches HEAD"}
    note = ensure_graph(srv, repo)
    fns = changed_functions(srv, repo, diff_text)
    res = {"repo": repo, "note": note, "changed": [], "test_files": [], "same_pattern": []}
    files = []
    for f, name in fns[:max_fns]:
        target = f"FUNCTION:{f}:{name}"
        tests, tfiles = covering_tests(srv, target)
        res["changed"].append({"function": f"{f} :: {name}", "callers": callers(srv, target), "tests": tests[:10]})
        files += [x for x in tfiles if x not in files]
    if not fns:
        # a module-level change (a constant, an import): test files that import the changed modules
        graph, _ = _state(srv)
        for f in changed_lines(diff_text):
            if lang_of(f) and not _is_test(f):
                try:
                    deps = srv.file_dependents(graph, f, hops=2)
                except Exception:  # noqa: BLE001
                    deps = {}
                files += [x for x in deps if _is_test(str(x)) and x not in files]
    files = [f for f in files if not _not_a_suite(f)]
    if not files:
        files = area_tests(srv, [f for f in changed_lines(diff_text) if lang_of(f) and not _is_test(f)])
        res["tests_by_area"] = bool(files)
    # helpers living next to tests (conftest.py, test/helpers.js) are not test modules: run real ones first
    real = [f for f in files if _is_test_module(f)]
    res["test_files"] = (real or files)[:max_files]
    res["more_test_files"] = max(0, len(real or files) - max_files)
    refs = []
    for f, name in fns[:3]:
        if lang_of(f) == "python":
            _s, _e, code = function_source(_git_head(repo, f) or "", name)
        else:
            # the graph holds spans for the file as it is now: compare against the changed function
            _s, _e, code = source_of(srv, repo, f, name)
        if code:
            refs.append((f, name, code))
    head_code = set()
    for f in changed_lines(diff_text):
        head_code |= {x for x in srv._pattern_lines(_git_head(repo, f) or "") if x}
    old = [l for l in removed_lines(diff_text) if l.strip() in head_code]
    if refs or old:
        res["same_pattern"] = similar_places(srv, repo, refs, exclude=fns, old_lines=old)
    res["propagate"] = propagation(srv, repo, diff_text, fns[:max_fns])
    if run and res["test_files"]:
        after = run_tests(repo, res["test_files"], test_command, timeout)
        res["run"] = after
        if after.get("status") == "ran" and after.get("exit") not in (0, None) and not after.get("failed"):
            # the command failed and named no failing test: the tests did not run (a build or setup
            # error) -- there is nothing to compare, and "no test newly fails" would be false
            res["run_unusable"] = True
        elif after.get("status") == "ran" and after.get("failed") and compare_head:
            base = _run_on_head(repo, res["test_files"], test_command, timeout)
            res["run_head"] = base
            res.update(compare_runs(after, base))
        elif after.get("status") == "ran":
            res["new_failures"] = list(after.get("failed") or [])
    return res


def format_check(res):
    if res.get("error"):
        return "error: " + res["error"]
    out = []
    if res.get("note"):
        out.append(res["note"])
    if not res["changed"]:
        out.append("No function changed (a module-level change, or a file type these tools do not read).")
    for c in res["changed"]:
        out.append(f"Changed: {c['function']}")
        out.append("  called from: " + ("; ".join(c["callers"][:6]) if c["callers"] else "no callers found in the graph"))
        if c["tests"]:
            out.append(f"  tests reaching it ({len(c['tests'])} shown): " + ", ".join(c["tests"][:5]))
    if res["test_files"]:
        if res.get("tests_by_area"):
            out.append("(no test reaches the change through the code graph; these are the test files of the same area)")
        out.append("Test files to run: " + " ".join(res["test_files"])
                   + (f"  (+{res['more_test_files']} more)" if res.get("more_test_files") else ""))
    else:
        out.append("No existing test reaches the changed code (2 call hops, or by import).")
    for p in res.get("propagate") or []:
        if p.get("removed"):
            out.append(f"{p['function']} no longer exists, but is still called here (update these too):")
        else:
            out.append(f"{p['function']} now takes ({', '.join(p['after'])}) instead of ({', '.join(p['before'])}); "
                       f"its {p['callers']} caller(s) still use the old form (update these too):")
        out += [f"  {x}" for x in p["call_sites"]] or ["  (no call site found in the graph)"]
    if res["same_pattern"]:
        out.append("The same code also appears in places this change did not touch (a fix may be needed there too):")
        for p in res["same_pattern"]:
            why = []
            if p["unchanged_copies"]:
                why.append("still contains a line you changed: " + " | ".join(p["unchanged_copies"][:2]))
            if p["shared_pairs"] >= 2:
                why.append(f"repeats {p['shared_pairs']} line pairs of {p['of']}")
            out.append(f"  {p['file']} :: {p['function']} (line {p['line']}): " + "; ".join(why))
    r = res.get("run")
    if r:
        if r.get("status") == "timeout":
            out.append(f"Tests timed out after {r['seconds']}s: {r['command']}")
        elif r.get("status") == "unavailable":
            out.append("Tests not run: " + str(r.get("error")))
        else:
            counts = ", ".join(f"{v} {k}" for k, v in (r.get("counts") or {}).items()) or f"exit code {r.get('exit')}"
            out.append(f"Ran: {r['command']}  ->  {counts} ({r['seconds']}s)")
            if res.get("run_unusable"):
                out.append("The tests did NOT run: the test command failed before reporting any test (a build or "
                           "setup problem). Its output:")
                out.append((r.get("tail") or "")[-1500:].strip())
                return "\n".join(out)
            if "new_failures" in res:
                if res["new_failures"]:
                    out.append("BROKEN by this change (pass on HEAD, fail now):" if res.get("run_head") else "FAILING:")
                    out += [f"  {t}" for t in res["new_failures"][:15]]
                else:
                    out.append("No test newly fails.")
                if res.get("already_failing"):
                    out.append("Already failing on HEAD (not caused by this change): " + ", ".join(res["already_failing"][:10]))
            elif r.get("failed"):
                out.append("Failing: " + ", ".join(r["failed"][:15]))
                if res.get("head_inconclusive"):
                    out.append("(could not compare with a clean HEAD: nothing passed there, so it could not really "
                               "run these tests -- check whether these failures are yours)")
                elif res.get("run_head", {}).get("status") not in (None, "ran"):
                    out.append("(could not run them on a clean HEAD to compare: " + str(res["run_head"].get("error", ""))[:200] + ")")
            if r.get("exit") not in (0, None) and not r.get("failed"):
                out.append("The test command failed without test results:\n" + (r.get("tail") or "")[-1200:])
    return "\n".join(out)


# ---------------------------------------------------------------- command line
def _main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Blast-radius context pack and change check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack", help="context for an issue or for given functions")
    p.add_argument("--repo", required=True)
    p.add_argument("--target", action="append", default=[], help="file::function or file::Class.method (repeatable)")
    p.add_argument("--issue-file", default="")
    p.add_argument("--max-chars", type=int, default=24000)
    c = sub.add_parser("check", help="blast radius of the working tree's change (or a diff file)")
    c.add_argument("--repo", required=True)
    c.add_argument("--diff-file", default="")
    c.add_argument("--run-tests", action="store_true")
    c.add_argument("--test-command", default="", help="{files} / {classes}; default: the project's own runner")
    a = ap.parse_args(argv)
    import contextlib
    import io
    from api import mcp_server as srv
    log = io.StringIO()
    if a.cmd == "pack":
        issue = Path(a.issue_file).read_text(encoding="utf-8", errors="replace") if a.issue_file else ""
        with contextlib.redirect_stdout(log):
            text, info = build_pack(srv, a.repo, issue=issue, targets=a.target or None, budget_chars=a.max_chars)
        print(text if text else "error: " + str(info.get("error")))
    else:
        diff = Path(a.diff_file).read_text(encoding="utf-8", errors="replace") if a.diff_file else None
        with contextlib.redirect_stdout(log):
            res = check_change(srv, a.repo, diff, run=a.run_tests, test_command=a.test_command or None)
        print(format_check(res))


if __name__ == "__main__":
    _main()
