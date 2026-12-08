"""Keyword file search, copied VERBATIM from the SWE-bench harness (swe_bench_verified_v2/discovery.py,
lines 11-148: constants, is_test_path, _weighted_keywords, find_candidate_files).

`locate_combined` builds its candidate pool from this plus mcp_find_symbols, exactly as the offline
measurements did (selftest/locate_eval4.py / locate_eval5.py); keeping the code identical keeps
the pool -- and so the measured accuracy -- identical. Do not "improve" it here without
re-measuring: changes belong in a measured experiment first.

JS/TS additions (2026-10-24, only when exts are not (".py",), so the Python path is unchanged): stack-frame
keywords (_js_frame_keywords) and a JS "defines this name" bonus (_js_def_re). Measured on the JS/TS locate
benchmark (harness selftest/locjs/), not on the Python study.
"""
import os
import re
from pathlib import Path
from typing import List, Tuple

CODE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")

STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of", "in", "on",
    "for", "with", "this", "that", "it", "its", "and", "or", "not", "if", "as", "by",
    "at", "from", "when", "which", "does", "do", "doing", "should", "would", "could",
    "raise", "raised", "raising", "currently", "instead", "there", "here", "how", "what",
    "will", "can", "cannot", "have", "has", "had", "but", "than", "then", "also", "into",
    "you", "your", "we", "our", "they", "their", "example", "e.g", "eg", "case", "issue",
    "problem", "error", "bug", "code", "python",
}

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "build", "dist", "__pycache__",
    ".semantic_cache", ".sandbox", "docs", "doc", "examples", "example", ".tox",
    ".mypy_cache", ".pytest_cache", "site-packages",
}

# Any path component named one of these means the file is test code. Checked against
# every component, not just the immediate parent: `tests/functional/c/consider/x.py`
# has basename "consider", so a parent-only check let whole test trees through.
TEST_DIR_NAMES = {"tests", "test", "testing", "regrtest_data", "functional"}

# A traceback in an issue body contributes its interpreter path as "identifiers"
# (usr, lib, python3, home, venv, site, packages...). Measured on pylint-8898: 11 of
# the 20 keyword slots were path debris, and the real fix's file never ranked.
TRACEBACK_LINE_RE = re.compile(r'^\s*File "[^"]+", line \d+.*$', re.MULTILINE)
PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}|[A-Za-z]:\\[\w.\\\-]+")

PATH_NOISE = {
    "usr", "lib", "lib64", "python2", "python3", "home", "venv", "virtualenv", "site",
    "packages", "site_packages", "dist", "local", "bin", "opt", "root", "users",
    "appdata", "programs", "anaconda", "conda", "envs", "srv", "var", "tmp",
    "file", "line", "self", "cls", "traceback", "most", "recent", "call", "last",
    "stdin", "stdout", "stderr", "none", "true", "false", "return", "returns",
    "def", "class", "import", "from", "print", "args", "kwargs",
}


JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")

# JS/TS only (a repo searched with exts other than (".py",)); the Python path above stays verbatim.
# A JS stack frame -- `at fn (path/file.js:97:26)` or `at path/file.js:97:26` -- names the file the error came
# from, and PATH_RE drops that path as noise: serverless-2576's `at sdk.request.then.catch
# (.../lib/plugins/aws/lib/monitorStack.js:97:26)` is the file with the bug, yet `monitorStack` never became a
# keyword (locate benchmark dev baseline, 2026-10-24).
JS_FRAME_RE = re.compile(r"\bat\s+(?:(?:async\s+)?([\w$.<>\[\]]+)\s+\()?[^\s()]*?([\w$-]+)\.(?:js|jsx|ts|tsx|mjs|cjs):\d+")
JS_FRAME_NOISE = {"object", "anonymous", "new", "then", "catch", "promise", "module", "function", "process",
                  "processticksandrejections", "trycatcher", "runmicrotasks", "node", "internal"}


def _js_frame_keywords(problem_statement: str, max_frames: int = 5) -> dict:
    """{token: weight} from the first frames of JS stack traces: the file name (3) and the function's name parts (2).
    The first frames are nearest the throw; deeper ones are mostly promise-library plumbing."""
    out: dict = {}
    for fn, stem in JS_FRAME_RE.findall(problem_statement or "")[:max_frames]:
        for tok, w in [(stem, 3)] + [(p, 2) for p in (fn or "").split(".")]:
            low = tok.lower()
            if len(tok) >= 3 and low not in STOPWORDS and low not in PATH_NOISE and low not in JS_FRAME_NOISE:
                out[tok] = max(out.get(tok, 0), w)
    return out


def _js_def_re(kw: str):
    """A JS/TS line that DEFINES `kw` (the Python def/class bonus never fired on JS): `function kw`, `class kw`,
    `const kw =`, `interface/type kw`, a method `kw(args) {`, or `x.kw = function / (...) =>` / `kw: function`."""
    k = re.escape(kw)
    return re.compile(
        r"^[ \t]*(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
        r"(?:function\s*\*?\s*" + k + r"\b|class\s+" + k + r"\b|(?:const|let|var)\s+" + k + r"\s*=|"
        r"interface\s+" + k + r"\b|type\s+" + k + r"\b)"
        r"|^[ \t]*(?:(?:public|private|protected|static|async|get|set|readonly)\s+)*" + k
        + r"\s*(?:<[^>\n]*>)?\s*\([^)\n]*\)\s*(?::[^{\n]*)?\{"
        r"|^[ \t]*[\w$.]*\b" + k + r"\s*[:=]\s*(?:async\s+)?(?:function\b|\([^)\n]*\)\s*=>|[\w$]+\s*=>)",
        re.MULTILINE)


_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec|e2e|stories)\.[cm]?[jt]sx?$|\.d\.[cm]?ts$")
_JS_TEST_DIRS = {"__tests__", "__mocks__", "__fixtures__", "fixtures", "spec", "e2e"}


def _js_not_source(rel: str) -> bool:
    """JS/TS test, story and declaration files: is_test_path knows only Python names (test_x.py), so
    `Serverless.test.js` & co. took 8 of the top 10 keyword slots on serverless-2576 -- dropped from the pool
    later, but by then the slots were spent (2026-10-24)."""
    parts = rel.lower().split("/")
    return bool(_JS_TEST_FILE_RE.search(parts[-1])) or any(p in _JS_TEST_DIRS for p in parts[:-1])


def is_test_path(rel: str) -> bool:
    parts = rel.lower().split("/")
    if any(p in TEST_DIR_NAMES for p in parts[:-1]):
        return True
    base = parts[-1]
    return base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"


def _weighted_keywords(problem_statement: str, max_keywords: int = 20) -> dict:
    # Strip traceback frames and filesystem paths before tokenizing.
    text = TRACEBACK_LINE_RE.sub(" ", problem_statement)
    text = PATH_RE.sub(" ", text)

    weighted: dict = {}

    def add(tok: str, weight: int):
        low = tok.lower()
        if len(tok) < 3 or low in STOPWORDS or low in PATH_NOISE:
            return
        weighted[tok] = weighted.get(tok, 0) + weight

    # Backticked / code-quoted spans are the strongest signal (usually literal
    # identifiers, e.g. `Blueprint`, `separability_matrix`).
    for span in re.findall(r"`([^`]+)`", text):
        for tok in CODE_TOKEN_RE.findall(span):
            add(tok, 3)

    # CamelCase / snake_case identifiers anywhere in the text are next-strongest.
    for tok in CODE_TOKEN_RE.findall(text):
        looks_like_identifier = "_" in tok or (tok != tok.lower() and tok != tok.upper())
        add(tok, 2 if looks_like_identifier else 1)

    ranked = sorted(weighted.items(), key=lambda kv: -kv[1])
    return dict(ranked[:max_keywords])


def find_candidate_files(
    repo_root, problem_statement: str, max_files: int = 3, exts: Tuple[str, ...] = (".py",)
) -> Tuple[List[str], List[str]]:
    """
    Returns (candidate_relative_paths, keywords_used). Excludes test files/dirs so the
    held-out gold test is never handed back as "context" -- a real developer wouldn't
    see it either.
    """
    repo_root = Path(repo_root)
    keywords = _weighted_keywords(problem_statement)
    js_mode = any(e != ".py" for e in exts)
    if js_mode:
        for tok, w in _js_frame_keywords(problem_statement).items():
            keywords[tok] = max(keywords.get(tok, 0), w)
    if not keywords:
        return [], []

    # Word-boundary matching: plain substring let "line" match lineno/inline/deadline,
    # so any large file matched nearly every keyword and size alone decided the ranking.
    kw_res = {kw: re.compile(r"\b" + re.escape(kw) + r"\b") for kw in keywords}
    def_res = {kw: re.compile(r"^[ \t]*(?:async\s+)?(?:def|class)\s+" + re.escape(kw) + r"\b",
                              re.MULTILINE) for kw in keywords}
    js_def_res = {kw: _js_def_re(kw) for kw in keywords} if js_mode else {}

    scores: dict = {}
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for file in files:
            if not file.endswith(exts):
                continue
            fl = file.lower()
            full = Path(root) / file
            rel = full.relative_to(repo_root).as_posix()
            if is_test_path(rel) or (js_mode and _js_not_source(rel)):
                continue
            try:
                content = full.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            score = 0.0
            for kw, w in keywords.items():
                if not kw_res[kw].search(content):
                    continue
                score += w
                # Bonus: keyword also appears in the filename itself.
                if kw.lower() in fl:
                    score += w * 2
                # Defining a name the issue talks about is far stronger evidence than
                # merely mentioning it -- this is what pulls the file that owns the
                # symbol above the many files that only call it.
                if (js_def_res[kw] if js_mode and file.endswith(JS_EXTS) else def_res[kw]).search(content):
                    score += w * 3
            if score > 0:
                # Dampen raw size: a 5k-line module trivially contains more distinct
                # keywords than the small module that actually owns the bug. Divisor is
                # deliberately gentle -- measured on 34 real instances, /5000 gave
                # 27/34 while a harsher /2000 fell back to the unnormalized 24/34.
                nlines = content.count("\n") + 1
                scores[rel] = score / (1.0 + nlines / 5000.0)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return [rel for rel, _ in ranked[:max_files]], list(keywords.keys())

