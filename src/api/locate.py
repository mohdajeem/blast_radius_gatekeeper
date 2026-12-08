"""Issue text -> the few functions most likely to need the change. One call, no agent loop.

Why: an agent on a blind task (no file or function given) pays for FINDING the code -- every
search step re-sends the whole conversation. On the lean OpenHands pilot the engine saved most
where the baseline wandered (-53% to -78% on those tasks) and least where the agent found the
file on its own. `locate` tries to hand the agent, in its first call, what a guided task would
have given it: the target function and its exact code.

Two stages:
  files      a pool of up to 40 files: mcp_find_symbols' ranking and the keyword file search
             (api/keyword_search.py) interleaved, test and vendored files dropped. Each file gets a
             prior from its rank in BOTH lists, so a file both searches found outranks one that
             only one of them did.
  functions  every function in the pool, scored against the issue's words:
               - its name / class named in the issue            (strong)
               - the symbol find_symbols already credited       (strong)
               - a quoted phrase from the issue in its body     (strong)
               - BM25 of the issue's words against its name, class and body
             times the file's prior;
               - a frame of a traceback in the issue            (strongest, the deepest frame most)
             added after the prior: a frame names the function, whatever the file's rank.
  Every issue word is weighted by WHERE in the issue it stands: the title most, then prose, then
  code, and pasted output (pip freeze, JSON environment reports, test-run banners) least.

Changed 2026-10-27 (bench localization, 28 SWE-bench Verified tasks, see bench/runs/component/locfix_*):
  - the pool was find_symbols' top 5 with a 0.35-per-rank damping, so on 7 of 27 tasks the fix's
    file was never searched (pytest-5631: compat.py ranked 6th)
  - tracebacks were ignored -- pytest-5631's deepest frame IS the fix (compat.py: in num_mock_patch_args)
  - vendored copies (requests/packages/urllib3) took up to 4 of the 5 slots (requests-1766)
Changed 2026-10-28:
  - body scoring summed the idf of every issue word a body contained, damped by length, with all of
    the issue counted alike: requests-6028's `help.py::info` scored 56 on the words of the pasted
    "System Information" JSON, and pytest-6197's fix ranked 26th under test helpers matching its tox
    log. Now BM25, with the issue's sections weighted apart.
  - the file weighting was the file's place in the interleaved pool, so the 8th file was damped to
    0.59 whatever the evidence for it.

The weights are first guesses, not tuned: selftest/locate_accuracy.py measures them against
gold patches before anything relies on them.
"""
import math
import os
import re
from collections import Counter

_QUOTED_RE = re.compile(r"[\"'`]([^\"'`\n]{6,80})[\"'`]")

POOL_FILES = 40

# Traceback frames across Python, JS/TS, and Java:
#   Python   File "/x/site-packages/_pytest/compat.py", line 94, in num_mock_patch_args
#   pytest   /x/site-packages/_pytest/compat.py:94: in num_mock_patch_args
#   JS/TS    at fn (path/file.js:97:26) / at path/file.ts:97:26
#   Java     at com.example.Owner.getPet(Owner.java:42)
_PY_FRAME_RE = re.compile(r'File "([^"\n]+)", line \d+, in ([A-Za-z_][\w]*)')
_PYTEST_FRAME_RE = re.compile(r"^\s*([^\s:\"']+\.py):\d+: in ([A-Za-z_]\w*)", re.MULTILINE)
_JS_FRAME_RE = re.compile(r"\bat\s+(?:(?:async\s+)?(?:new\s+)?([\w$.<>\[\]]+)\s+\()?([^\s()]+?\.(?:js|jsx|ts|tsx|mjs|cjs|mts|cts)):\d+(?::\d+)?")
_JAVA_FRAME_RE = re.compile(r"\bat\s+([\w.$]+)\.([A-Za-z_$][\w$]*)\(([^():\s]+\.java):\d+\)")
FRAME_POINTS = (8.0, 5.0, 3.0)      # the deepest three project frames; the rest score nothing

# Where in the issue a word stands, and how much that says about the code to change.
W_TITLE, W_PROSE, W_CODE, W_LOG = 2.0, 1.0, 0.7, 0.15
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)          # issue-template prompts
_LOG_LINE_RE = re.compile(
    r"[\w.\-]+==[\w.\-]+"                                     # pinned versions: pip freeze, tox "installed:"
    r"|^\s*[\w.\-]+\s+v?\d+(\.\d+)+\S*\s*$"                   # pip list rows
    r"|^\s*\"[^\"\n]+\":"                                     # JSON keys: a pasted environment report
    r"|^\s*(platform|rootdir|cachedir|plugins|collected|configfile|cwd)\b"
    r"|={4,}|-{4,}|_{4,}|\[\s*\d+%\]"                         # test-run banners and progress
    r"|^\s*(\$|%|\u276f|#\s)",                                # shell prompts
    re.IGNORECASE)

BM25_K1, BM25_B = 1.2, 0.75
LEX_MAX = 10.0          # the best BM25 in the pool scores this; the other evidence is on the same scale
PRIOR_K = 10            # file prior: sum of 1 / (PRIOR_K + rank) over the two file rankings
PRIOR_FLOOR = 0.5       # the weakest file in the pool keeps half its functions' score
# "search hit" credit for a function find_symbols matched only by sub-words, not by name. It got
# the credit by accident before 2026-10-28 (read from `why`, whose "~ sub/words" was cut off).
# Off, with the credit read from find_symbols' `symbols` (28 tasks, bench/runs/component/locsym_*):
# fn@1 6 -> 8, fn@10 17 -> 19, MRR 0.383 -> 0.419; with it on, fn@1 7, fn@10 16, MRR 0.391.
CREDIT_PARTIAL = False

# A vendored copy of another project inside this one: never where this project's fix goes.
_VENDOR_DIRS = {"_vendor", "vendor", "vendored", "third_party", "thirdparty", "_vendored", "extern"}
_NON_PROD_DIRS = _VENDOR_DIRS | {"doc", "docs", "example", "examples"}
_FILE_TOKEN_RE = re.compile(r"[\w./\\-]+\.(?:py|js|jsx|ts|tsx|mjs|cjs|mts|cts|java)\b")


def is_vendored(rel):
    """requests/packages/urllib3/..., pip/_vendor/..., third_party/... A top-level `packages/` is
    a JS monorepo's own code, so `packages` counts only below the top level, in a Python file."""
    parts = str(rel).replace("\\", "/").lower().split("/")[:-1]
    if any(p in _VENDOR_DIRS for p in parts):
        return True
    return str(rel).endswith(".py") and "packages" in parts[1:]


def _is_doc_or_example(rel):
    parts = str(rel).replace("\\", "/").lower().split("/")[:-1]
    return any(p in {"doc", "docs", "example", "examples"} for p in parts)


def _explicit_files(query, functions):
    """Repository files explicitly named in the issue text (even without a traceback line number)."""
    files = {f for f in functions if not is_vendored(f) and not _is_doc_or_example(f)}
    by_base = {}
    for f in files:
        by_base.setdefault(f.rsplit("/", 1)[-1], []).append(f)
    seen, out = set(), []
    for m in _FILE_TOKEN_RE.finditer(query or ""):
        rf = _repo_file(m.group(0).replace("\\", "/"), files, by_base)
        if rf and rf not in seen:
            seen.add(rf)
            out.append(rf)
    return out


def _frames(text):
    """[(path, function)] in the order they appear; within one traceback the deepest is last."""
    found = [(m.start(), m.group(1), m.group(2)) for m in _PY_FRAME_RE.finditer(text or "")]
    found += [(m.start(), m.group(1), m.group(2)) for m in _PYTEST_FRAME_RE.finditer(text or "")]
    for m in _JS_FRAME_RE.finditer(text or ""):
        fn_raw, path = m.group(1) or "", m.group(2)
        fn = fn_raw.split(".")[-1] if fn_raw else ""
        if fn and fn not in ("<anonymous>", "Object", "Module"):
            found.append((m.start(), path, fn))
    for m in _JAVA_FRAME_RE.finditer(text or ""):
        cls_path, fn, fname = m.group(1), m.group(2), m.group(3)
        pkg_path = cls_path.replace(".", "/")
        pkg_dir = pkg_path.rsplit("/", 1)[0] if "/" in pkg_path else ""
        rel_hint = f"{pkg_dir}/{fname}" if pkg_dir else fname
        found.append((m.start(), rel_hint, fn))
    return [(p.replace("\\", "/"), fn) for _, p, fn in sorted(found)]


def _repo_file(path, files, by_base):
    """The repository file a frame's path points at: the longest shared path suffix, at least two
    components (site-packages/_pytest/compat.py -> src/_pytest/compat.py), or a basename found in
    exactly one file. None for the interpreter, other libraries and <stdin>."""
    parts = [p for p in path.split("/") if p and p != "."]
    if not parts:
        return None
    best, best_n = None, 0
    for f in by_base.get(parts[-1], ()):
        fp = f.split("/")
        n = 0
        while n < min(len(fp), len(parts)) and fp[-1 - n] == parts[-1 - n]:
            n += 1
        if n > best_n:
            best, best_n = f, n
    if best_n >= 2:
        return best
    cands = by_base.get(parts[-1], ())
    if len(cands) == 1 and parts[-1] not in ("__init__.py", "index.js", "index.ts", "main.py"):
        return cands[0]
    return None


def _frame_targets(query, functions):
    """{(file, function name): points} for the traceback frames that land in project code."""
    _exts = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".java")
    files = [f for f in functions if f.endswith(_exts) and not is_vendored(f)]
    by_base = {}
    for f in files:
        by_base.setdefault(f.rsplit("/", 1)[-1], []).append(f)
    hits = []
    for path, fn in _frames(query):
        f = _repo_file(path, files, by_base)
        if f and fn != "<module>" and (f, fn) not in hits:
            hits.append((f, fn))
    # only the deepest few: a long traceback is mostly plumbing (pytest-7205 has 10 project
    # frames, and a point for each would push the real fix out of the top 5)
    return dict(zip(reversed(hits), FRAME_POINTS))


def _sections(text):
    """[(line, weight)]: the issue's title, prose, code and pasted output, weighted apart. The first
    line is the title (SWE-bench and GitHub issues both start with it)."""
    out, fenced = [], False
    for i, line in enumerate(_COMMENT_RE.sub(" ", text or "").split("\n")):
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        if i == 0:
            w = W_TITLE
        elif _LOG_LINE_RE.search(line):
            w = W_LOG
        elif fenced or line.startswith(("    ", "\t")):
            w = W_CODE
        else:
            w = W_PROSE
        out.append((line, w))
    return out


def _query_terms(srv, text, stop):
    """({term: weight}, {whole word: weight}): each word at the weight of the best section it stands
    in; the parts of an identifier (merge_setting -> merge, setting) as terms at half its weight."""
    terms, exact = {}, {}

    def put(d, w, wt):
        if len(w) >= 3 and w not in stop and d.get(w, 0.0) < wt:
            d[w] = wt
    for line, wt in _sections(text):
        for tok in srv._WORD_RE.findall(line):
            low = tok.lower()
            put(terms, low, wt)
            put(exact, low, wt)
            for sub in srv._subwords(tok):
                if sub != low:
                    put(terms, sub, wt * 0.5)
    return terms, exact


def _doc_terms(srv, name, cls, body):
    """Term counts of one function: its name, class and body, identifiers split into their parts."""
    tf = Counter()
    for tok in srv._WORD_RE.findall("%s %s\n%s" % (cls, name, body)):
        low = tok.lower()
        if len(low) >= 3:
            tf[low] += 1
        for sub in srv._subwords(tok):
            if sub != low:
                tf[sub] += 1
    return tf


def _bm25(docs, terms):
    """BM25 of the weighted query against every doc (Counter), scaled so the best is LEX_MAX."""
    n = len(docs)
    if not n:
        return []
    avgdl = sum(sum(d.values()) for d in docs) / n or 1.0
    df = Counter(t for d in docs for t in terms if t in d)
    idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
    raw = []
    for d in docs:
        dl = sum(d.values())
        norm = BM25_K1 * (1 - BM25_B + BM25_B * dl / avgdl)
        raw.append(sum(terms[t] * idf[t] * d[t] * (BM25_K1 + 1) / (d[t] + norm) for t in idf if t in d))
    top = max(raw) or 1.0
    return [LEX_MAX * r / top for r in raw]


def _file_prior(pool, rankings):
    """{file: PRIOR_FLOOR..1}: reciprocal-rank fusion of the file rankings, scaled to the best file."""
    fused = {f: sum(1.0 / (PRIOR_K + lst.index(f) + 1) for lst in rankings if f in lst) for f in pool}
    top = max(fused.values(), default=0.0) or 1.0
    return {f: PRIOR_FLOOR + (1 - PRIOR_FLOOR) * v / top for f, v in fused.items()}


def _modules():
    try:
        from api import keyword_search as kw, locate_combined as lc
    except ImportError:
        import keyword_search as kw
        import locate_combined as lc
    return kw, lc


def _pool(srv, query, repo, n_files):
    """(files, find_symbols hits by file, {file: prior}): find_symbols' ranking and the keyword file
    search, interleaved, test and vendored files dropped."""
    hits = srv.symbol_search(query, limit=30)
    if isinstance(hits, dict) and hits.get("error"):
        return None, hits, None
    by_file = {h["file"]: h for h in (hits or {}).get("hits") or []}
    kw, lc = _modules()
    lc.set_repo_root(repo)
    try:
        kw_files, _ = kw.find_candidate_files(repo, query, max_files=30, exts=lc.repo_exts(srv))
    except Exception:  # noqa: BLE001 -- the keyword list only widens the pool
        kw_files = []
    eng = list(by_file)
    pool = []
    for i in range(max(len(eng), len(kw_files))):
        for lst in (eng, kw_files):
            if i < len(lst):
                f = lst[i]
                if f not in pool and not is_vendored(f) and not _is_doc_or_example(f) and not lc.is_test_any(f):
                    pool.append(f)
    pool = pool[:n_files]
    return pool, by_file, _file_prior(pool, (eng, list(kw_files)))


def _resolve_fn_entry(functions, file_path, func_name, cls_name=None):
    """Find the (qualname, entry) in graph['functions'] for a call-graph neighbor node."""
    for e in functions.get(file_path) or []:
        if not isinstance(e, dict) or e.get("kind") in ("class", "constant", "value") or e.get("is_test"):
            continue
        if e.get("name") != func_name:
            continue
        if cls_name and e.get("class") and e.get("class") != cls_name:
            continue
        if e.get("start_line") and e.get("end_line"):
            qual = f"{e['class']}.{func_name}" if e.get("class") else func_name
            return qual, e
    return None, None


def _graph_neighbor_boost(graph, functions, scored, lc, max_seeds=3):
    """1-hop call-graph expansion from the top direct hits so helpers/callers whose own names
    do not appear verbatim in the issue can surface alongside the entrypoints."""
    if not scored or not graph.get("execution_edges"):
        return scored
    from impact_engine.graph_traversal import GraphTraversal
    traversal = GraphTraversal(graph)
    traversal.include_tests = False

    by_key = {(r["file"], r["function"]): r for r in scored}
    seeds = sorted(scored, key=lambda x: -x["score"])[:max_seeds]
    for seed in seeds:
        if seed["score"] <= 0:
            continue
        f, qual = seed["file"], seed["function"]
        cls, fn = (qual.split(".", 1) if "." in qual else (None, qual))
        node = {"type": "FUNCTION", "file": f, "function": fn}
        if cls:
            node["class"] = cls
        boost = round(0.45 * seed["score"], 2)
        if boost <= 0.5:
            continue

        edges = traversal.find_downstream_nodes(node, max_depth=1, include_types=["FUNCTION_CALL"])
        edges += traversal.find_upstream_nodes(node, max_depth=1, include_types=["FUNCTION_CALL"])
        seen_neighbors = set()
        for e in edges:
            direction = "callee" if traversal.node_equals(e.get("from") or {}, node) else "caller"
            other = e.get("to") if direction == "callee" else e.get("from")
            if not isinstance(other, dict) or other.get("type") != "FUNCTION":
                continue
            nf = str(other.get("file") or "").replace("\\", "/")
            nfn = other.get("function") or ""
            if not nf or not nfn or is_vendored(nf) or _is_doc_or_example(nf) or lc.is_test_any(nf):
                continue
            nqual, entry = _resolve_fn_entry(functions, nf, nfn, other.get("class"))
            if not nqual or (nf, nqual) == (f, qual) or (nf, nqual) in seen_neighbors:
                continue
            seen_neighbors.add((nf, nqual))
            nb_boost = round((0.65 if (nf == f and direction == "callee") else 0.45) * seed["score"], 2)
            existing = by_key.get((nf, nqual))
            if existing is not None:
                if not any(w.startswith("graph ") for w in existing["why"]):
                    existing["score"] = round(existing["score"] + min(nb_boost, 5.0), 2)
                    existing["why"].append(f"graph {direction} of {qual}")
            else:
                item = {
                    "file": nf,
                    "function": nqual,
                    "score": nb_boost,
                    "why": [f"graph {direction} of {qual}"],
                    "lines": [entry["start_line"], entry["end_line"]],
                }
                by_key[(nf, nqual)] = item
                scored.append(item)
    return scored


def locate(srv, query, k=3, n_files=POOL_FILES, graph_expand=True):
    """Ranked [{file, function, score, why}] -- `srv` is the mcp_server module."""
    with srv.SERVER_STATE["lock"]:
        graph = srv.SERVER_STATE.get("graph")
        repo = srv.SERVER_STATE.get("repo_path")
    pool, by_file, prior = _pool(srv, query, repo, n_files)
    if pool is None:
        return {"error": by_file["error"]}
    q = query or ""
    q_low = q.lower()
    functions = graph.get("functions") or {}
    kw, lc = _modules()
    frame_pts = _frame_targets(q, functions)
    # a file a frame or explicit path lands in is searched even when neither ranking found it, at full weight
    for f, _fn in frame_pts:
        if f not in pool:
            pool.append(f)
            prior[f] = 1.0
    for f in _explicit_files(q, functions):
        if f not in pool and not lc.is_test_any(f):
            pool.append(f)
            prior[f] = 1.0
    terms, exact = _query_terms(srv, q, srv._STOP | kw.STOPWORDS)
    quoted = [m.group(1).strip().lower() for m in _QUOTED_RE.finditer(q) if m.group(1).strip()]

    cands = []   # (file, entry, body_text, credited_symbols)
    for f in pool:
        entries = functions.get(f) or []
        try:
            with open(os.path.join(repo, f), "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().split("\n")
        except Exception:  # noqa: BLE001
            continue
        h = by_file.get(f) or {}
        credited = {s["name"] for s in h.get("symbols") or [] if CREDIT_PARTIAL or s["match"] != "partial"}
        for e in entries:
            if not isinstance(e, dict) or e.get("kind") in ("class", "constant", "value") or e.get("is_test"):
                continue
            st, en = e.get("start_line"), e.get("end_line")
            if not st or not en:
                continue
            cands.append((f, e, "\n".join(lines[st - 1:en]), credited))
    if not cands:
        return []
    lex = _bm25([_doc_terms(srv, e.get("name") or "", e.get("class") or "", body) for _f, e, body, _c in cands],
                terms)

    scored = []
    for (f, e, body, credited), lx in zip(cands, lex):
        name, cls = e.get("name") or "", e.get("class") or ""
        qual = f"{cls}.{name}" if cls else name
        why, s = [], 0.0
        # a name met only in pasted output (a pip freeze line, a log) counts for that much less
        nw = exact.get(name.lower())
        if cls and qual.lower() in q_low:
            s += 8.0
            why.append("Class.method in issue")
        elif nw:
            s += 6.0 * min(1.0, nw)
            why.append("name in issue")
        else:
            ov = {w for w in srv._subwords(name) if w in terms}
            if ov:
                s += sum(1.5 * min(1.0, terms[w]) for w in ov)
                why.append("name ~ " + "/".join(sorted(ov)))
        cw = exact.get(cls.lower()) if cls else None
        if cw:
            s += 2.0 * min(1.0, cw)
            why.append("class in issue")
            if name == "__init__":
                s += 1.5 * min(1.0, cw)
                why.append("constructor of named class")
        if qual in credited or name in credited:
            s += 4.0
            why.append("search hit")
        if any(p in body.lower() for p in quoted):
            s += 6.0
            why.append("quoted phrase in body")
        if lx > 0:
            s += lx
            why.append("bm25 %.1f" % lx)
        s *= prior.get(f, PRIOR_FLOOR)
        fp = frame_pts.get((f, name))
        if fp:
            s += fp
            why.append("traceback frame")
        if s > 0:
            scored.append({"file": f, "function": qual, "score": round(s, 2), "why": why,
                           "lines": [e["start_line"], e["end_line"]]})
    if graph_expand and scored:
        scored = _graph_neighbor_boost(graph, functions, scored, lc)
    scored.sort(key=lambda x: -x["score"])
    return scored[:k]
