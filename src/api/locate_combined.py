"""Issue text -> the functions most likely to need the change: retrieval + a cheap model, merged.

This is the chain measured offline on 134 SWE-bench Verified tasks (harness scripts
selftest/locate_eval2.py .. locate_eval5.py, scored by selftest/locate_combined.py). Every step
below is copied from those scripts so the engine reproduces the measured behaviour:

  pool       keyword file search (api/keyword_search.py, verbatim copy) top 30 + mcp_find_symbols
             top 30, test files dropped, first 40 files
  retrieve   CodeRankEmbed (nomic-ai/CodeRankEmbed, 137M, MIT) over every function / method in the
             pool, embedded as "path / class / name / body" cut to 600 chars, 128 tokens; top 30
  stage 1    the model re-ranks those 30 from signatures + first docstring lines
  stage 2    the 5 best FILES (stage-1 order, then embedding order); EVERY function in them listed
             as signatures; the model picks again
  merged     stage-1 #1, stage-2 #1, stage-1 #2, ... de-duplicated, up to 6

Measured, strict (every gold function in the list), all 134 tasks: keyword search 13% in its
top 3, embeddings 34%, stage 1 51%, merged 3 slots 58%, merged 6 slots 63%; at least one gold
function in the 6: 75%. Cost: ~9,750 model tokens per call (gemini-2.5-flash, thinking off).

Needs: sentence-transformers + torch (CPU is enough), google-genai with Vertex AI credentials
(VERTEX_PROJECT_ID, VERTEX_LOCATION) or a Gemini API key (GEMINI_API_KEY). Python repositories use `ast`
(the measured path above); JavaScript, TypeScript and Java read functions from the engine graph (see
"other languages" below).
Embedding is CPU-bound (~7 functions/s on 8 vCPUs), so vectors are cached by content hash in
MCP_EMB_CACHE_FILE; a repo's functions should be embedded when it is indexed, not on first call.
"""
import ast
import hashlib
import json
import os
import pickle
import re
import threading
import time
from pathlib import Path

from api import keyword_search as kw
try:
    from api import locate as _lex_locate
except ImportError:
    import locate as _lex_locate

POOL_FILES = 40
N_CANDIDATES = 30
N_FILES = 5
MAX_LISTED = 300
MAX_CHARS_PER_CHUNK = 600
QUERY_PREFIX = "Represent this query for searching relevant code: "
MODEL = os.environ.get("MCP_LOCATE_MODEL", "gemini-2.5-flash")

STAGE1_PROMPT = """You are localizing a bug fix in a Python repository.

GitHub issue:
<issue>
{issue}
</issue>

Candidate functions (found by a code search; the one to change is probably, but not certainly, among them):
{candidates}

Which functions must be edited to resolve this issue? Answer with ONLY a JSON object:
{{"ranked": [<candidate numbers, most likely first, at most 10>]}}"""

STAGE2_PROMPT = """You are localizing a bug fix in a Python repository.

GitHub issue:
<issue>
{issue}
</issue>

These are the most likely files. Every function and method in them is listed (signature and the
first docstring line, no bodies):
{listing}

Which of these functions must be edited to resolve this issue? A fix may need several. Answer with
ONLY a JSON object: {{"ranked": [<numbers, most likely first, at most 10>]}}"""


# ----------------------------------------------------------------------------- shared helpers
def is_test_path(p):
    """The test filter the measurements used (harness selftest/locate_accuracy.py)."""
    p = "/" + p.replace("\\", "/").lower()
    name = p.rsplit("/", 1)[-1]
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or "/tests/" in p or "/testing/" in p or "/test/" in p)


def units(source):
    """[(start, end, qualname)] for top-level functions and class methods; a def inside a def
    is part of the function around it."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out = []

    def walk(body, prefix):
        for n in body:
            if isinstance(n, ast.ClassDef):
                walk(n.body, prefix + n.name + ".")
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([n.lineno] + [d.lineno for d in n.decorator_list])
                out.append((start, n.end_lineno, prefix + n.name))
    walk(tree.body, "")
    return out


def _nodes(tree):
    found = []

    def walk(body, prefix):
        for n in body:
            if isinstance(n, ast.ClassDef):
                walk(n.body, prefix + n.name + ".")
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((prefix + n.name, n))
    walk(tree.body, "")
    return found


def _signature(q, n, src_lines):
    body_start = n.body[0].lineno if n.body else n.lineno
    head = " ".join(l.strip() for l in src_lines[n.lineno - 1:max(n.lineno, body_start - 1)])
    head = re.sub(r"^(async\s+)?def\s+", "", head).rstrip(":").strip()
    return (q.rsplit(".", 1)[0] + "." if "." in q else "") + head


def files_from_functions(ranked):
    seen, out = set(), []
    for f, _q in ranked:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def merge(a, b):
    out = []
    for i in range(max(len(a), len(b))):
        for lst in (a, b):
            if i < len(lst) and tuple(lst[i]) not in out:
                out.append(tuple(lst[i]))
    return out


# ----------------------------------------------------------------------------- other languages
# JavaScript, TypeScript and Java: the same chain, with functions read from the engine graph's
# spans (tree-sitter) instead of `ast`. A Python repository goes through exactly the code measured
# above: every helper below falls back to the Python path when `lsrv` (the server, passed only for
# a non-Python repository) is None.
NON_PY = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".java")
_LANG_NAMES = {".java": "Java", ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript"}


_REPO_ROOT = None


def set_repo_root(repo):
    """The repository being located in: decides whether its lib/ folder is a built copy (see
    build_graph.is_bundle_path). locate_combined sets it; evaluation scripts call it before mapping gold."""
    global _REPO_ROOT
    _REPO_ROOT = str(repo) if repo else None


def _graph_is_test(rel):
    try:
        from build_graph import is_test_path as _t, is_bundle_path as _b
    except ImportError:   # run outside src/
        return False
    return _t(rel) or _b(rel, _REPO_ROOT)


def is_test_any(rel):
    """Not a place a fix goes. Python: the measured filter. Other languages: the engine's test/bundle
    rule (foo.test.js, __tests__/, src/test/java/, lib/marked.esm.js), and TypeScript declaration
    files (types/*.d.ts: signatures only, no code -- on Chart.js they filled the picks with interface
    members like ICoreChartOptions.onResize)."""
    if str(rel).endswith(".py"):
        return is_test_path(rel)
    return is_test_path(rel) or _graph_is_test(rel) or str(rel).endswith((".d.ts", ".d.mts", ".d.cts"))


def graph_units(srv, f):
    """[(start, end, qualname)] for one JS / TS / Java file, from the engine graph."""
    with srv.SERVER_STATE["lock"]:
        fns = (srv.SERVER_STATE.get("graph") or {}).get("functions") or {}
    out = []
    for e in fns.get(f) or fns.get(f.replace("/", "\\")) or []:
        if not isinstance(e, dict) or e.get("kind") in ("class", "constant", "value") or e.get("is_test"):
            continue
        st, en, nm = e.get("start_line"), e.get("end_line"), e.get("name")
        if st and en and nm and " " not in nm:
            out.append((st, en, "%s.%s" % (e["class"], nm) if e.get("class") else nm))
    return out


def units_of(lsrv, f, src):
    return units(src) if lsrv is None or str(f).endswith(".py") else graph_units(lsrv, f)


def _first_line(src_lines, start, q):
    """A non-Python signature: the declaration line, `{` dropped, its class named."""
    line = src_lines[start - 1].strip() if 0 < start <= len(src_lines) else q
    line = line.rstrip("{").strip()
    cls = q.rsplit(".", 1)[0] + "." if "." in q else ""
    return (cls + line) if cls and not line.startswith(cls) else line


def repo_exts(srv):
    """(".py",) for a Python repository (the measured path); else the JS / TS / Java extensions it
    holds -- decided by which language has most non-test functions in the graph."""
    with srv.SERVER_STATE["lock"]:
        fns = (srv.SERVER_STATE.get("graph") or {}).get("functions") or {}
    count = {}
    for f, entries in fns.items():
        ext = Path(str(f)).suffix.lower()
        if ext == ".py" or ext in NON_PY:
            if not is_test_any(str(f).replace("\\", "/")):
                count[ext] = count.get(ext, 0) + len(entries or [])
    py = count.get(".py", 0)
    other = sum(v for k, v in count.items() if k != ".py")
    if py >= other:
        return (".py",)
    return tuple(sorted(k for k in count if k != ".py"))


def language_name(exts):
    if exts == (".py",):
        return "Python"
    names = sorted({_LANG_NAMES.get(e, "JavaScript") for e in exts})
    return "/".join(names)


# ----------------------------------------------------------------------------- embeddings
class _Embedder:
    """Ranks functions against the issue by embedding similarity. Two models:

      coderank  nomic-ai/CodeRankEmbed, local CPU (the default; the chain measured above)
      gemini    gemini-embedding-001 (Vertex AI or the Gemini API): MCP_LOCATE_EMBEDDER=gemini. Measured
                (harness selftest/locate_retrievers.py, 2026-10-17, same tasks, pools and chunks): every gold
                function among the candidates on 79% of 132 Python tasks vs 67% (+17 / -2), 56% vs 42% on 57
                JavaScript tasks. Vectors are cached per repo like CodeRankEmbed's, in their own file.
    """
    _lock = threading.Lock()
    _model = None

    def __init__(self, cache_file=None, kind=None):
        explicit = (kind or os.environ.get("MCP_LOCATE_EMBEDDER") or "").strip().lower()
        if explicit:
            self.kind = explicit
        else:
            try:
                import sentence_transformers  # noqa: F401
                self.kind = "coderank"
            except ImportError:
                has_gemini = bool(os.environ.get("VERTEX_PROJECT_ID") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
                self.kind = "gemini" if has_gemini else "lexical"
        if self.kind == "gemini" and cache_file:
            # never mix two models' vectors in one cache file
            cache_file = (cache_file.replace("__seq128_chars600", "__gemini_chars600")
                          if "__seq128_chars600" in cache_file else re.sub(r"(\.pkl)?$", "__gemini.pkl", cache_file, count=1))
        self.cache_file = cache_file
        self.cache = {}
        if cache_file and os.path.exists(cache_file):
            try:
                with open(cache_file, "rb") as fh:
                    self.cache = pickle.load(fh)
            except Exception:  # noqa: BLE001
                self.cache = {}
        self.new = 0

    @classmethod
    def model(cls):
        with cls._lock:
            if cls._model is None:
                import torch
                from sentence_transformers import SentenceTransformer
                torch.set_num_threads(int(os.environ.get("MCP_EMB_THREADS", "4")))
                m = SentenceTransformer("nomic-ai/CodeRankEmbed", trust_remote_code=True, device="cpu")
                m.max_seq_length = 128
                cls._model = m
            return cls._model

    def chunks(self, repo, files, lsrv=None):
        out = []
        for rel in files:
            p = Path(repo) / rel
            if not p.exists() or (p.suffix != ".py" and (lsrv is None or p.suffix.lower() not in NON_PY)):
                continue
            if is_test_any(rel) or "/." in "/" + rel or rel.startswith(("build/", "dist/")):
                continue
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            lines = src.split("\n")
            for s, e, q in units_of(lsrv, rel, src):
                body = "\n".join(lines[s - 1:e])
                cls = q.rsplit(".", 1)[0] if "." in q else ""
                head = "%s\n%s%s\n" % (rel, ("class " + cls + "\n") if cls else "", q)
                out.append((rel, q, (head + body)[:MAX_CHARS_PER_CHUNK]))
        return out

    def rank(self, repo, query, files, top=200, lsrv=None, srv=None):
        if self.kind == "lexical" and srv is not None:
            ranked = _lex_locate.locate(srv, query, k=top, n_files=max(POOL_FILES, len(files)))
            if isinstance(ranked, list):
                return [(r["file"], r["function"]) for r in ranked]
            return []
        import numpy as np
        ch = self.chunks(repo, files, lsrv)
        if not ch:
            return []
        keys = [hashlib.sha1(c[2].encode("utf-8", "replace")).hexdigest() for c in ch]
        todo = [i for i, k in enumerate(keys) if k not in self.cache]
        if todo:
            if self.kind == "gemini":
                self._gemini_docs([ch[i][2] for i in todo], [keys[i] for i in todo])
            else:
                vecs = self.model().encode([ch[i][2] for i in todo], batch_size=32, normalize_embeddings=True,
                                           show_progress_bar=False, convert_to_numpy=True)
                for i, v in zip(todo, vecs):
                    self.cache[keys[i]] = v
            self.new += len(todo)
            self.save()
        mat = np.stack([np.asarray(self.cache[k], dtype=np.float32) for k in keys])
        if self.kind == "gemini":
            qv = _gemini_embed([query[:8000]], "CODE_RETRIEVAL_QUERY")[0]
        else:
            qv = self.model().encode([QUERY_PREFIX + query[:4000]], normalize_embeddings=True, convert_to_numpy=True)[0]
        order = np.argsort(-(mat @ qv))[:top]
        return [(ch[i][0], ch[i][1]) for i in order]

    def _gemini_docs(self, texts, keys, batch=40):
        """Embed code chunks in batches, saving as it goes: a large repo can run into Vertex's per-minute
        embedding quota, and what was already paid for must not be lost."""
        import numpy as np
        for n, start in enumerate(range(0, len(texts), batch)):
            vecs = _gemini_embed(texts[start:start + batch], "RETRIEVAL_DOCUMENT")
            for k, v in zip(keys[start:start + batch], vecs):
                self.cache[k] = v.astype(np.float16)
            if n % 25 == 24:
                self.save()

    def save(self):
        if not self.cache_file:
            return
        tmp = self.cache_file + ".tmp"
        with open(tmp, "wb") as fh:
            pickle.dump(self.cache, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, self.cache_file)


# ----------------------------------------------------------------------------- the model
_CLIENT = None


def _make_client(location, timeout_ms):
    """Vertex AI when VERTEX_PROJECT_ID is set (how every measurement here ran); otherwise the Gemini
    API with GEMINI_API_KEY / GOOGLE_API_KEY, so the tools work without a Google Cloud project."""
    from google import genai
    from google.genai import types
    opts = types.HttpOptions(timeout=timeout_ms)
    if os.environ.get("VERTEX_PROJECT_ID"):
        return genai.Client(vertexai=True, project=os.environ["VERTEX_PROJECT_ID"], location=location, http_options=opts)
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("no model credentials: set GEMINI_API_KEY, or VERTEX_PROJECT_ID (+ VERTEX_LOCATION)")
    return genai.Client(api_key=key, http_options=opts)


_EMBED_CLIENT = None


def _gemini_embed(texts, task_type):
    """L2-normalised gemini-embedding-001 vectors. Waits out the per-minute quota (429) instead of failing."""
    import numpy as np
    from google.genai import types
    global _EMBED_CLIENT
    if _EMBED_CLIENT is None:
        _EMBED_CLIENT = _make_client(os.environ.get("MCP_EMBED_LOCATION", "us-central1"), 120000.0)
    last = None
    for attempt in range(8):
        try:
            r = _EMBED_CLIENT.models.embed_content(model=os.environ.get("MCP_EMBED_MODEL", "gemini-embedding-001"),
                                                   contents=list(texts), config=types.EmbedContentConfig(task_type=task_type))
            out = []
            for e in r.embeddings:
                v = np.asarray(e.values, dtype=np.float32)
                out.append(v / (np.linalg.norm(v) or 1.0))
            return out
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(min(60, 3 * 2 ** attempt))
    raise last


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _make_client(os.environ.get("VERTEX_LOCATION", "us-east4"), 120000.0)
    return _CLIENT


def _ask(prompt):
    from google.genai import types
    cfg = types.GenerateContentConfig(temperature=0.0, max_output_tokens=512,
                                      thinking_config=types.ThinkingConfig(thinking_budget=0),
                                      response_mime_type="application/json")
    t0, last = time.time(), None
    for attempt in range(4):
        try:
            res = _client().models.generate_content(model=MODEL, contents=prompt, config=cfg)
            break
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (attempt + 1))
    else:
        return None, {"error": "%s: %s" % (type(last).__name__, str(last)[:200])}
    um = getattr(res, "usage_metadata", None)
    usage = {"input": getattr(um, "prompt_token_count", 0) or 0,
             "output": getattr(um, "candidates_token_count", 0) or 0,
             "thinking": getattr(um, "thoughts_token_count", 0) or 0,
             "seconds": round(time.time() - t0, 1)}
    try:
        ranked = [int(x) for x in json.loads(res.text or "{}").get("ranked", [])]
    except Exception:  # noqa: BLE001
        ranked = [int(x) for x in re.findall(r"\d+", res.text or "")]
    return ranked, usage


def _describe(repo, fn_list, srv=None, lsrv=None):
    lines, cache = [], {}
    for i, (f, q) in enumerate(fn_list, 1):
        if lsrv is not None and not f.endswith(".py"):
            try:
                src_lines = (Path(repo) / f).read_text(encoding="utf-8", errors="replace").split("\n")
            except Exception:  # noqa: BLE001
                src_lines = []
            span = {u[2]: u[0] for u in graph_units(lsrv, f)}.get(q)
            sig = _first_line(src_lines, span, q) if span else q + "(...)"
            hint = _graph_hint(srv, f, q) if srv is not None else ""
            lines.append("%d. %s :: %s%s" % (i, f, sig[:200], ("   [" + hint + "]") if hint else ""))
            continue
        if f not in cache:
            try:
                src = (Path(repo) / f).read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src)
                cache[f] = (src.split("\n"), dict(_nodes(tree)))
            except Exception:  # noqa: BLE001
                cache[f] = ([], {})
        src_lines, nodes = cache[f]
        n = nodes.get(q)
        sig, doc = q + "(...)", ""
        if n is not None:
            sig = _signature(q, n, src_lines)
            doc = (ast.get_docstring(n) or "").strip().split("\n")[0][:120]
        hint = _graph_hint(srv, f, q) if srv is not None else ""
        lines.append("%d. %s :: %s%s%s" % (i, f, sig[:200], ("  -- " + doc) if doc else "",
                                           ("   [" + hint + "]") if hint else ""))
    return "\n".join(lines)


def _listing(repo, files, lsrv=None):
    lines, listed = [], []
    for f in files:
        if lsrv is not None and not f.endswith(".py"):
            try:
                src_lines = (Path(repo) / f).read_text(encoding="utf-8", errors="replace").split("\n")
            except Exception:  # noqa: BLE001
                continue
            lines.append("\n# %s" % f)
            for st, _en, q in graph_units(lsrv, f):
                if len(listed) >= MAX_LISTED:
                    break
                listed.append((f, q))
                lines.append("%d. %s" % (len(listed), _first_line(src_lines, st, q)[:180]))
            continue
        try:
            src = (Path(repo) / f).read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src)
        except Exception:  # noqa: BLE001
            continue
        src_lines = src.split("\n")
        lines.append("\n# %s" % f)
        for q, n in _nodes(tree):
            if len(listed) >= MAX_LISTED:
                break
            doc = (ast.get_docstring(n) or "").strip().split("\n")[0][:100]
            listed.append((f, q))
            lines.append("%d. %s%s" % (len(listed), _signature(q, n, src_lines)[:180], ("  -- " + doc) if doc else ""))
    return "\n".join(lines), listed


# ----------------------------------------------------------------------------- graph hints + verify
# Opt-in (locate_combined(..., graph_hints=True, verify=True)); the defaults reproduce the chain
# measured above. graph_hints: each stage-1 candidate carries one line from the code graph -- who
# calls it, which existing tests reach it. verify: a third call shows the leading candidates WITH
# their code and where they are used, and the model re-ranks them. Both feed the picker what the
# blast radius knows; neither was in the measured chain.

VERIFY_PROMPT = """You are localizing a bug fix in a Python repository.

GitHub issue:
<issue>
{issue}
</issue>

The leading candidate functions, with their code and where they are used:
{blocks}

Which of these functions must be edited to resolve this issue? A fix may need several. Answer with
ONLY a JSON object: {{"ranked": [<candidate numbers, most likely first, at most 8>]}}"""


RERANK_PROMPT = """You are localizing a bug fix in a Python repository.

GitHub issue:
<issue>
{issue}
</issue>

Candidate functions, with their code and where they are used:
{blocks}

Which of these functions must be edited to resolve this issue? A fix often needs more than one --
list every one that must change, most likely first, and only those (at most 10). Answer with ONLY a
JSON object: {{"ranked": [<candidate numbers>]}}"""


def _rerank(srv, repo, issue, items, model, max_chars=1200, lsrv=None, lang="Python"):
    """Listwise rerank by a strong model that READS the candidates' code (rerank_model=...). The
    published 80-90% function-level localizers all end this way -- retrieve, then a strong model sorts
    the list with code in view (SweRank: GPT-4.1 zero-shot 82% function Acc@5, 88% Acc@10 on Lite);
    our picker was Flash reading one-line signatures. Returns (chosen, usage)."""
    from google.genai import types
    client = _make_client(os.environ.get("MCP_RERANK_LOCATION", "global"), 300000.0)
    prompt = RERANK_PROMPT.replace("a Python repository", "a %s repository" % lang).format(
        issue=issue[:8000], blocks=_verify_blocks(srv, repo, items, max_chars=max_chars, lsrv=lsrv))
    t0, last = time.time(), None
    for attempt in range(4):
        try:
            res = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=8192,
                                                   response_mime_type="application/json"))
            break
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (attempt + 1))
    else:
        return [], {"error": "%s: %s" % (type(last).__name__, str(last)[:200])}
    um = getattr(res, "usage_metadata", None)
    usage = {"input": getattr(um, "prompt_token_count", 0) or 0,
             "output": getattr(um, "candidates_token_count", 0) or 0,
             "thinking": getattr(um, "thoughts_token_count", 0) or 0,
             "seconds": round(time.time() - t0, 1), "model": model}
    try:
        ranked = [int(x) for x in json.loads(res.text or "{}").get("ranked", [])]
    except Exception:  # noqa: BLE001
        ranked = [int(x) for x in re.findall(r"\d+", res.text or "")]
    return _apply(ranked, items)[:10], usage


def _graph_hint(srv, f, q):
    """'called by a, b; tests: t1, t2' for one function, from the engine graph ('' if nothing)."""
    target = "FUNCTION:%s:%s" % (f, q)
    parts = []
    try:
        d = srv.mcp_impact_analysis(target, policy="DEFAULT", direction="UPSTREAM", max_depth=1)
        names = []
        for e in (d or {}).get("upstream_edges") or []:
            n = (e.get("from") or {}).get("function")
            if n and n not in names:
                names.append(n)
        if names:
            parts.append("called by " + ", ".join(names[:3]) + (" +%d" % (len(names) - 3) if len(names) > 3 else ""))
    except Exception:  # noqa: BLE001
        pass
    try:
        t = srv.mcp_tests_for(target=target, hops=2, limit=5) or {}
        tests = [x.get("function") for x in t.get("tests") or [] if x.get("function")]
        if tests:
            parts.append("tests: " + ", ".join(tests[:2]))
    except Exception:  # noqa: BLE001
        pass
    return "; ".join(parts)


def _verify_blocks(srv, repo, items, max_chars=1400, lsrv=None):
    out = []
    for i, (f, q) in enumerate(items, 1):
        try:
            src = (Path(repo) / f).read_text(encoding="utf-8", errors="replace")
            span = {u[2]: (u[0], u[1]) for u in units_of(lsrv, f, src)}.get(q)
            body = "\n".join(src.split("\n")[span[0] - 1:span[1]]) if span else ""
        except Exception:  # noqa: BLE001
            body = ""
        if len(body) > max_chars:
            body = body[:max_chars] + "\n    ..."
        hint = _graph_hint(srv, f, q)
        fence = "python" if f.endswith(".py") else language_name((Path(f).suffix.lower(),)).lower()
        out.append("%d. %s :: %s%s\n```%s\n%s\n```" % (i, f, q, ("   (" + hint + ")") if hint else "", fence, body))
    return "\n\n".join(out)


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def _issue_identifiers(issue):
    """Words in the issue that look like code names: snake_case, camelCase, or 6+ letters."""
    return {w for w in _IDENT.findall(issue or "")
            if "_" in w or any(ch.isupper() for ch in w[1:]) or len(w) >= 6}


def _candidates_v3(srv, repo, issue, all_fns, total=N_CANDIDATES, lsrv=None):
    """Candidate list ranked by more than text similarity (rerank=True). Measured before this
    (selftest/locate_diag.py, 134 tasks): the gold file was searched 96% of the time, but a third of
    gold functions ranked below 30 by embedding -- small helpers (IndexVariable.name, getmodpath)
    whose code does not read like the issue. Slots, filled in this order, 30 in all:
      15  best by embedding
      <=6 functions whose own name appears in the issue as a code-like word
      <=5 methods of the classes the top-5 methods belong to
      the rest: graph neighbours (callers / callees) of the top 10, then embedding order."""
    out = []

    def add(x):
        x = tuple(x)
        if x not in out and len(out) < total:
            out.append(x)
            return True
        return False
    for c in all_fns[:15]:
        add(c)
    ids = _issue_identifiers(issue)
    n = 0
    for c in all_fns:
        if n >= 6:
            break
        if c[1].split(".")[-1] in ids and add(c):
            n += 1
    classes = []
    for f, q in all_fns[:5]:
        if "." in q and (f, q.rsplit(".", 1)[0]) not in classes:
            classes.append((f, q.rsplit(".", 1)[0]))
    n = 0
    for c in all_fns:
        if n >= 5:
            break
        if "." in c[1] and (c[0], c[1].rsplit(".", 1)[0]) in classes and add(c):
            n += 1
    for c in _neighbours(srv, repo, all_fns, top=10, exclude=set(out), lsrv=lsrv):
        add(c)
    for c in all_fns:
        add(c)
    return out


def _neighbours(srv, repo, fns, top=10, exclude=(), lsrv=None):
    """Callers and callees (one hop) of the `top` functions, most-connected first."""
    quals = {}

    def qualify(f, name):
        if f not in quals:
            try:
                quals[f] = [u[2] for u in units_of(lsrv, f, (Path(repo) / f).read_text(encoding="utf-8", errors="replace"))]
            except Exception:  # noqa: BLE001
                quals[f] = []
        qs = quals[f]
        if name in qs:
            return name
        hits = [q for q in qs if q.split(".")[-1] == name.split(".")[-1]]
        return hits[0] if len(hits) == 1 else None

    exclude = {tuple(x) for x in exclude}
    count, order = {}, []
    for f, q in fns[:top]:
        for direction, end in (("UPSTREAM", "from"), ("DOWNSTREAM", "to")):
            try:
                d = srv.mcp_impact_analysis("FUNCTION:%s:%s" % (f, q), policy="DEFAULT", direction=direction,
                                            max_depth=1)
            except Exception:  # noqa: BLE001
                continue
            for e in (d or {}).get("%s_edges" % direction.lower()) or []:
                n = e.get(end) or {}
                nf, nn = str(n.get("file") or "").replace("\\", "/"), str(n.get("function") or "")
                if not (nf.endswith(".py") if lsrv is None else nf.endswith(NON_PY)) or is_test_any(nf) or not nn or " " in nn:
                    continue
                q2 = qualify(nf, nn)
                if not q2 or (nf, q2) in exclude:
                    continue
                key = (nf, q2)
                if key not in count:
                    order.append(key)
                count[key] = count.get(key, 0) + 1
    return sorted(order, key=lambda k: -count[k])


def _expand(srv, repo, emb_fns, top=10, keep=20, total=N_CANDIDATES, lsrv=None):
    """Candidate list: the `keep` best by embedding, then graph neighbours (callers and callees,
    one hop) of the `top` best, most-connected first, to `total` -- the same size as the plain list,
    so the picker's prompt does not grow. Measured before this: the gold function was among the 30
    embedding candidates on only 63% of tasks, and no re-ranking can pick what it is never shown."""
    quals = {}

    def qualify(f, name):
        # the graph names a method by its bare name; the candidate list needs Class.method
        if f not in quals:
            try:
                quals[f] = [u[2] for u in units_of(lsrv, f, (Path(repo) / f).read_text(encoding="utf-8", errors="replace"))]
            except Exception:  # noqa: BLE001
                quals[f] = []
        qs = quals[f]
        if name in qs:
            return name
        hits = [q for q in qs if q.split(".")[-1] == name.split(".")[-1]]
        return hits[0] if len(hits) == 1 else None

    seen = {tuple(c) for c in emb_fns[:keep]}
    count, order = {}, []
    for f, q in emb_fns[:top]:
        for direction, end in (("UPSTREAM", "from"), ("DOWNSTREAM", "to")):
            try:
                d = srv.mcp_impact_analysis("FUNCTION:%s:%s" % (f, q), policy="DEFAULT", direction=direction,
                                            max_depth=1)
            except Exception:  # noqa: BLE001
                continue
            for e in (d or {}).get("%s_edges" % direction.lower()) or []:
                n = e.get(end) or {}
                nf, nn = str(n.get("file") or "").replace("\\", "/"), str(n.get("function") or "")
                if not (nf.endswith(".py") if lsrv is None else nf.endswith(NON_PY)) or is_test_any(nf) or not nn or " " in nn:
                    continue
                q2 = qualify(nf, nn)
                if not q2 or (nf, q2) in seen:
                    continue
                key = (nf, q2)
                if key not in count:
                    order.append(key)
                count[key] = count.get(key, 0) + 1
    neigh = sorted(order, key=lambda k: -count[k])          # stable: first-seen among ties
    out = [tuple(c) for c in emb_fns[:keep]] + neigh[:max(0, total - keep)]
    for c in emb_fns[keep:]:
        if len(out) >= total:
            break
        if tuple(c) not in out:
            out.append(tuple(c))
    return out


def _apply(ranked, items):
    out = []
    for i in ranked or []:
        if 1 <= i <= len(items) and tuple(items[i - 1]) not in out:
            out.append(tuple(items[i - 1]))
    return out


def warm_embeddings(srv, repo, cache_file=None, embedder=None):
    """Pre-compute and cache function embeddings for all non-test indexed files in `repo`.
    Only new/modified functions (by SHA-1 content hash) are encoded."""
    import hashlib as _hl
    repo = str(Path(repo).resolve())
    set_repo_root(repo)
    exts = repo_exts(srv)
    lsrv = None if exts == (".py",) else srv
    with srv.SERVER_STATE["lock"]:
        fns = (srv.SERVER_STATE.get("graph") or {}).get("functions") or {}
    files = sorted(f for f in fns if not _lex_locate.is_vendored(f)
                   and not (is_test_path(f) if lsrv is None else is_test_any(f))
                   and (lsrv is None or f.endswith(exts)))
    cache = cache_file or os.environ.get("MCP_EMB_CACHE_FILE") or str(Path(repo) / ".semantic_cache" / "locate_embeddings.pkl")
    Path(cache).parent.mkdir(parents=True, exist_ok=True)
    emb = _Embedder(cache, embedder or None)
    if emb.kind == "lexical":
        return {"kind": "lexical", "embedded": 0, "total_chunks": 0}
    ch = emb.chunks(repo, files, lsrv=lsrv)
    keys = [_hl.sha1(c[2].encode("utf-8", "replace")).hexdigest() for c in ch]
    todo = [i for i, k in enumerate(keys) if k not in emb.cache]
    if todo:
        if emb.kind == "gemini":
            emb._gemini_docs([ch[i][2] for i in todo], [keys[i] for i in todo])
        else:
            vecs = emb.model().encode([ch[i][2] for i in todo], batch_size=32, normalize_embeddings=True,
                                      show_progress_bar=False, convert_to_numpy=True)
            for i, v in zip(todo, vecs):
                emb.cache[keys[i]] = v
        emb.new += len(todo)
        emb.save()
    return {"kind": emb.kind, "embedded": len(todo), "total_chunks": len(ch)}


def _compact_issue(issue: str, max_chars: int = 8000) -> str:
    """Strip HTML comments and pasted environment/pip-freeze/banner noise to save prompt tokens."""
    cleaned = _lex_locate._COMMENT_RE.sub("", issue or "")
    kept = [ln for ln in cleaned.splitlines() if not _lex_locate._LOG_LINE_RE.search(ln)]
    text = "\n".join(kept).strip() or cleaned.strip()
    return text[:max_chars]


# ----------------------------------------------------------------------------- entry point
def locate_combined(srv, issue, repo, cache_file=None, k=6, graph_hints=False, verify=False, expand=False,
                    rerank=False, wide=False, rerank_model="", embedder=""):
    """{"functions": [(file, qualname, start, end, source)], "usage": {...}, ...} or {"error"}.
    graph_hints / verify / expand: see the sections above the entry point (all off = the measured chain).
    embedder: "coderank" or "gemini" (default: MCP_LOCATE_EMBEDDER, else coderank) -- see _Embedder."""
    t0 = time.time()
    if not issue or not repo:
        return {"error": "issue text and repository are both needed"}
    set_repo_root(repo)
    exts = repo_exts(srv)
    lsrv = None if exts == (".py",) else srv          # None: the measured Python path, unchanged
    lang = language_name(exts)
    ask = (lambda prompt: _ask(prompt)) if lsrv is None else \
        (lambda prompt: _ask(prompt.replace("a Python repository", "a %s repository" % lang, 1)))
    compact_issue = _compact_issue(issue)
    with srv.SERVER_STATE["lock"]:
        functions = (srv.SERVER_STATE.get("graph") or {}).get("functions") or {}
    frame_pts = _lex_locate._frame_targets(issue, functions)
    explicit_files = _lex_locate._explicit_files(issue, functions)
    kw_files, _ = kw.find_candidate_files(repo, compact_issue, max_files=30, exts=exts)
    fs = srv.mcp_find_symbols(query=compact_issue, limit=30) or {}
    eng_files = [h["file"] for h in fs.get("hits") or []] if isinstance(fs, dict) else []
    pool = []
    priority_files = [f for f, _fn in frame_pts] + explicit_files
    for f in priority_files + list(kw_files) + eng_files:
        if (f not in pool and not _lex_locate.is_vendored(f)
                and not _lex_locate._is_doc_or_example(f)
                and not (is_test_path(f) if lsrv is None else is_test_any(f))
                and (lsrv is None or f.endswith(exts))):
            pool.append(f)
    pool = pool[:POOL_FILES]
    emb = _Embedder(cache_file, embedder or None)
    t_emb = time.time()
    emb_fns = emb.rank(repo, compact_issue, pool, lsrv=lsrv, srv=srv)
    emb_seconds = round(time.time() - t_emb, 1)
    if wide:
        # 60 by embedding + 10 graph neighbours. selftest/locate_diag.py: every gold function in the
        # candidates on 75% of tasks vs 68% for 20 + 10; the rerank builder (same 30 slots) gained 1.
        cands = _expand(srv, repo, emb_fns, keep=60, total=70, lsrv=lsrv)
    elif rerank:
        cands = _candidates_v3(srv, repo, compact_issue, emb.rank(repo, compact_issue, pool, top=100000, lsrv=lsrv, srv=srv), lsrv=lsrv)
    else:
        cands = _expand(srv, repo, emb_fns, lsrv=lsrv) if expand else emb_fns[:N_CANDIDATES]
    if not cands:
        return {"error": "no candidate functions found"}
    r1, u1 = ask(STAGE1_PROMPT.format(issue=compact_issue,
                                      candidates=_describe(repo, cands, srv if graph_hints else None, lsrv=lsrv)))
    one = _apply(r1, cands)
    one += [tuple(c) for c in cands if tuple(c) not in one]
    top1_in_frame = bool(one and any(one[0][0] == f and one[0][1].split(".")[-1] == fn for f, fn in frame_pts))
    if top1_in_frame:
        two, listed, u2 = [], [], {"skipped": "stage1_top1_matches_traceback_frame"}
        picks = one[:k]
    else:
        files = []
        for f in files_from_functions(one) + files_from_functions(emb_fns):
            if f not in files:
                files.append(f)
        text, listed = _listing(repo, files[:N_FILES], lsrv=lsrv)
        r2, u2 = ask(STAGE2_PROMPT.format(issue=compact_issue, listing=text))
        two = _apply(r2, listed)
        picks = merge(one[:3], two[:3])[:k]
    usage = {"stage1": u1, "stage2": u2}
    if verify:
        lead = merge(one[:4], two[:4])[:8]
        r3, u3 = ask(VERIFY_PROMPT.format(issue=compact_issue, blocks=_verify_blocks(srv, repo, lead, lsrv=lsrv)))
        usage["verify"] = u3
        if r3:
            three = _apply(r3, lead)
            picks = (three + [p for p in lead if p not in three])[:k]
    chosen = None
    if rerank_model:
        # the 30 the reranker reads: the current picks first, then both stages' order, then the rest
        pool30 = []
        for p in list(picks) + list(one) + list(two) + [tuple(c) for c in cands]:
            if tuple(p) not in pool30:
                pool30.append(tuple(p))
        chosen, u4 = _rerank(srv, repo, issue, pool30[:30], rerank_model, lsrv=lsrv, lang=lang)
        usage["rerank"] = u4
        if chosen:
            picks = (chosen + [p for p in pool30 if p not in chosen])[:k]
    out, spans = [], {}
    for f, q in picks:
        if f not in spans:
            try:
                src = (Path(repo) / f).read_text(encoding="utf-8", errors="replace")
                spans[f] = (src.split("\n"), {u[2]: (u[0], u[1]) for u in units_of(lsrv, f, src)})
            except Exception:  # noqa: BLE001
                spans[f] = ([], {})
        lines, us = spans[f]
        s, e = us.get(q, (None, None))
        out.append((f, q, s, e, "\n".join(lines[s - 1:e]) if s else ""))
    return {"functions": out, "usage": usage, "candidates_list": [tuple(c) for c in cands],
            "chosen": [tuple(c) for c in chosen] if chosen else None,
            "pool_files": len(pool), "candidates": len(cands), "listed": len(listed), "language": lang,
            "embedded_new": emb.new, "embed_seconds": emb_seconds, "seconds": round(time.time() - t0, 1)}
