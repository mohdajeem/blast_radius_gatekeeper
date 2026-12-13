import os
import sys
import json
import contextlib
import functools
import logging
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional, Literal

# Add the project src directory to python path
current_file = Path(__file__).resolve()
sys.path.insert(0, str(current_file.parent.parent))

from mcp.server.fastmcp import FastMCP
from build_graph import build_graph
from impact_engine import GraphTraversal, TraversalPolicy, PolicyTraversalEngine
from impact_engine.graph_traversal import CONFIDENCE_RANK, edge_confidence
from context_engine import ContextExtractor
from main import resolve_target_node, TargetSpecError
import re
from incremental_runtime.snapshot_manager import SnapshotManager
from telemetry.live_telemetry import live_telemetry_manager
from telemetry.task_window_analyzer import TaskWindowAnalyzer
from incremental_runtime.graph_watcher import GraphWatcher

log = logging.getLogger(__name__)

# ==========================================================
# STDOUT REDIRECTION TO PREVENT STREAM CORRUPTION
# ==========================================================

@contextlib.contextmanager
def redirect_stdout_to_stderr():
    """Context manager to redirect sys.stdout to sys.stderr to prevent debug print pollution on JSON-RPC stdio."""
    old_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        yield
    finally:
        sys.stdout = old_stdout

# ==========================================================
# INITIALIZE MCP SERVER & STATE
# ==========================================================

mcp = FastMCP("Semantic Context Engine")

SERVER_STATE = {
    "repo_path": None,
    "graph": None,
    # the GraphBuilder that built `graph` (symbol table, function index, option defaults):
    # incremental updates need it to resolve cross-file exactly like the original build
    "builder": None,
    # file hashes describing `graph` (the on-disk hash file may lag a background write)
    "hashes": None,
    # the cache directory `graph` was loaded from / saved to (cache_subdir isolates versions)
    "cache_dir": None,
    # every MCP tool call holds it start to end (see _hold_lock), and so does each watcher
    # update, which changes the graph in place. Re-entrant: tools call each other.
    "lock": threading.RLock(),
    "watcher": None
}


# ==========================================================
# CACHE VERSIONING
# ==========================================================
_ENGINE_FINGERPRINT = None


def engine_fingerprint():
    """sha1 of the engine sources that decide what a graph CONTAINS.

    A cached graph is only valid for the builder that produced it. Without this, a fix to
    graph_builder.py or to a .scm query left every existing .semantic_cache silently serving
    pre-fix edges, and the only defence was remembering to pass force_rebuild.
    """
    global _ENGINE_FINGERPRINT
    if _ENGINE_FINGERPRINT is not None:
        return _ENGINE_FINGERPRINT
    import hashlib
    src = Path(__file__).resolve().parent.parent
    parts = []
    for pattern in ("semantic_core/**/*.py", "queries/*.scm", "build_graph.py",
                    "language_config.py", "incremental_runtime/*.py"):
        for f in sorted(src.glob(pattern)):
            try:
                parts.append(f.relative_to(src).as_posix().encode())
                parts.append(f.read_bytes())
            except OSError:
                # unreadable input must not silently produce a STABLE fingerprint, or a
                # half-read tree would validate every cache it touches
                parts.append(b"<unreadable>")
    h = hashlib.sha1()
    for p in parts:
        h.update(len(p).to_bytes(8, "big"))
        h.update(p)
    _ENGINE_FINGERPRINT = h.hexdigest()
    return _ENGINE_FINGERPRINT


def _stamp_path(cache_dir):
    return os.path.join(cache_dir, "engine_version.txt")


def _graph_settings():
    """The environment switches that change what a graph CONTAINS. A cache built with test
    indexing off is missing the whole test partition, so it is as stale for a run with it on
    as a cache from different engine code."""
    tests = os.environ.get("SEMANTIC_INDEX_TESTS", "js").strip().lower()
    tests = "all" if tests in ("1", "true", "all", "yes") else "none" if tests in ("0", "false", "none", "no") else "js"
    sidecar = os.environ.get("SEMANTIC_TYPE_SIDECAR", "").strip().lower()
    sidecar = "off" if sidecar in ("", "0", "false", "no", "off") else "all" if sidecar in ("1", "true", "yes", "all", "on") else sidecar
    from language_config import index_docs
    return f"tests={tests} sidecar={sidecar}" + (" docs=on" if index_docs() else "")


def _cache_key():
    return f"{engine_fingerprint()} {_graph_settings()}"


def cache_is_current(cache_dir):
    """False when the cache was written by different engine code or under different graph
    settings -- or by a version of the engine that predates this check, which is why a
    MISSING stamp is also stale."""
    try:
        with open(_stamp_path(cache_dir), encoding="utf-8") as fh:
            return fh.read().strip() == _cache_key()
    except OSError:
        return False


def stamp_cache(cache_dir):
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(_stamp_path(cache_dir), "w", encoding="utf-8") as fh:
            fh.write(_cache_key())
    except OSError as ex:
        print(f"Could not stamp cache version: {ex}", file=sys.stderr)


def _has_indexable_source(repo_path):
    """True when the build would index at least one file of repo_path (same walk and file
    filter as build_graph). A graph with no functions for such a repo is broken, not empty."""
    import build_graph as _bg
    from language_config import ignore_dirs
    skip_dirs = ignore_dirs()
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for file in files:
            ext = os.path.splitext(file)[1]
            if not _bg.langmanager.is_supported(ext) or file.endswith((".min.js", ".min.mjs", ".min.cjs")):
                continue
            rel = os.path.relpath(os.path.join(root, file), repo_path).replace("\\", "/")
            if not _bg.is_test_path(rel) or _bg.index_tests_for(ext):
                return True
    return False


def _function_count(graph):
    return sum(len(v) for v in (graph or {}).get("functions", {}).values())


def _load_or_update(repo_path, cache_dir, force_rebuild=False):
    """Bring SERVER_STATE["graph"] for repo_path up to date with the files on disk: the live
    graph when nothing changed, an incremental update of it when something did, else the
    snapshot, else a full build. Returns (mode, changed_files) with mode "updated", "cached"
    or "built" -- or ("error", message). The caller holds SERVER_STATE["lock"] and
    writers_paused(), and has already pointed SERVER_STATE at repo_path / cache_dir.

    mcp_build_graph and the watch=True watcher both come through here, so a change either one
    sees lands in the one graph the tools read. (Changed 2026-10-28: the watcher ran its own
    update -- a stateless GraphBuilder against a separate latest.json. The first change only
    created that file, later ones updated a copy, and the live graph never changed.)"""
    snapshot_mgr = SnapshotManager(snapshot_dir=cache_dir)

    # Check cache first
    from incremental_runtime.change_detector import ChangeDetector
    change_detector = ChangeDetector()

    graph = None
    loaded_from_cache = False
    rebuild_incrementally = False
    changed_files = []

    # A cache written by different engine code describes a graph this build would not
    # produce. Treat it as absent rather than trusting it; a missing stamp means it predates
    # this check and is equally untrustworthy.
    if not force_rebuild and not cache_is_current(cache_dir):
        print(f"Cache was built by different engine code; rebuilding {repo_path} in full.",
              file=sys.stderr)
        force_rebuild = True

    if not force_rebuild:
        try:
            # the graph already in memory for THIS repo is the snapshot's content (or
            # newer): don't re-read 27 MB of JSON on every tool call just to get it back
            live = SERVER_STATE.get("repo_path") == repo_path and SERVER_STATE.get("graph") is not None                     and SERVER_STATE.get("builder") is not None and snapshot_mgr.has_snapshot("graph")
            cached_graph = None
            if live:
                cached_graph = SERVER_STATE["graph"]
            else:
                with redirect_stdout_to_stderr():
                    cached_graph = snapshot_mgr.load_snapshot("graph")
            if cached_graph:
                # live: compare against the hashes of the graph in memory (the on-disk
                # hash file may lag behind a background snapshot write). The file is
                # committed only once the snapshot it describes is on disk.
                baseline = SERVER_STATE.get("hashes") if live else None
                changed_files = change_detector.get_changed_files(repo_path, cache_dir=cache_dir, commit=False, baseline=baseline)
                SERVER_STATE["hashes"] = change_detector.last_hashes
                if changed_files:
                    # a live builder for THIS repo, else one restored from the snapshot;
                    # a snapshot without builder state cannot be updated correctly -> rebuild
                    builder = SERVER_STATE.get("builder") if live else None
                    if builder is None:
                        from build_graph import restore_builder
                        builder = restore_builder(cached_graph, repo_path)
                    if builder is not None:
                        rebuild_incrementally = True
                        print(f"Incrementally updating {len(changed_files)} changed files for: {repo_path}...", file=sys.stderr)
                        # a background write may still be reading this graph: abort it,
                        # the update below writes a newer one
                        snapshot_mgr.wait("graph", cancel=True)
                        with redirect_stdout_to_stderr():
                            from incremental_runtime.incremental_update import apply_update
                            apply_update(builder, cached_graph, repo_path, changed_files)
                        graph = cached_graph
                        SERVER_STATE["builder"] = builder
                        # the 27 MB astropy snapshot takes ~0.4 s to serialize + write:
                        # do it while the model thinks, not inside this call
                        snapshot_mgr.save_snapshot(graph, "graph", background=True, on_done=change_detector.committer())
                        stamp_cache(cache_dir)
                    else:
                        print(f"Snapshot has no builder state; rebuilding {repo_path} in full.", file=sys.stderr)
                else:
                    graph = cached_graph
                    loaded_from_cache = True
                    if not snapshot_mgr.writing("graph"):
                        change_detector.committer()()  # nothing changed: only mtime stamps refreshed
                    if not live:
                        from build_graph import restore_builder
                        SERVER_STATE["builder"] = restore_builder(graph, repo_path)
        except Exception as e:
            print(f"Failed to load cached graph: {e}", file=sys.stderr)
            graph = None

    # Never serve an empty graph for a repo that has source files: every tool would
    # answer "no callers / no tests" as if that were true. Whatever produced it (a
    # corrupt snapshot, an update that dropped every file), a full build is the answer.
    if graph is not None and _function_count(graph) == 0 and _has_indexable_source(repo_path):
        print(f"Cached graph for {repo_path} has no functions although the repo has source files; "
              f"rebuilding in full.", file=sys.stderr)
        graph = None
        loaded_from_cache = rebuild_incrementally = False

    if graph is None:
        # Compile graph
        try:
            print(f"Building semantic graph for: {repo_path}...", file=sys.stderr)
            with redirect_stdout_to_stderr():
                graph = build_graph(repo_path)
                import build_graph as _bg
                SERVER_STATE["builder"] = _bg.GLOBAL_BUILDER
                # Save cache and initial hashes (snapshot written in the background; the
                # hashes land only after it)
                change_detector.get_changed_files(repo_path, cache_dir=cache_dir, commit=False)
                SERVER_STATE["hashes"] = change_detector.last_hashes
                snapshot_mgr.save_snapshot(graph, "graph", background=True, on_done=change_detector.committer())
                stamp_cache(cache_dir)
        except Exception as e:
            return "error", f"Error building graph: {e}"

    SERVER_STATE["graph"] = graph

    # Dynamic-trace layer: <cache_dir>/trace.json (recorded by dynamic_trace.trace_pytest)
    # adds observed call edges on top of the static graph. Idempotent, so it runs after a
    # (re)build, an incremental update, or whenever the trace file itself changed.
    try:
        from dynamic_trace.merge import load_trace, merge_trace, trace_path_for
        tpath = trace_path_for(cache_dir)
        if os.path.isfile(tpath):
            stamp = (tpath, os.stat(tpath).st_mtime_ns)
            if not loaded_from_cache or SERVER_STATE.get("trace_stamp") != stamp or "_trace" not in graph:
                with redirect_stdout_to_stderr():
                    summary = merge_trace(graph, load_trace(tpath), repo_path)
                SERVER_STATE["trace_stamp"] = stamp
                print(f"Trace layer: +{summary['edges_added']} observed edges, {summary['static_edges_observed']} static edges confirmed, "
                      f"{len(summary['stale_files'])} traced files changed since {summary.get('recorded_at')}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - a bad trace must never break the graph
        print(f"Trace layer skipped: {e}", file=sys.stderr)

    return ("updated" if rebuild_incrementally else "cached" if loaded_from_cache else "built"), changed_files


def _start_watcher(repo_path, cache_dir):
    """watch=True: poll repo_path and send every change through _load_or_update, under the
    same lock the tools hold. The caller holds that lock, so the first change cannot be
    handled before SERVER_STATE["watcher"] names this watcher."""
    from incremental_runtime.snapshot_manager import writers_paused

    def on_change(seen):
        with SERVER_STATE["lock"], writers_paused():
            # replaced by a later mcp_build_graph (which does not wait for a watcher blocked
            # on this lock), or the server has moved to another repo / cache: not ours
            if (SERVER_STATE.get("watcher") is not watcher or SERVER_STATE.get("repo_path") != repo_path
                    or SERVER_STATE.get("cache_dir") != cache_dir):
                return
            mode, detail = _load_or_update(repo_path, cache_dir)
            funcs = _function_count(SERVER_STATE.get("graph"))
        if mode == "error":
            log.warning("[Watcher] update failed after changes in %s: %s", seen, detail)
        else:
            log.info("[Watcher] changes in %s: graph %s (%d functions)", seen, mode, funcs)

    watcher = GraphWatcher(project_root=repo_path, on_change=on_change, interval=1.0)
    watcher.start()
    SERVER_STATE["watcher"] = watcher
    print(f"[MCP Server] Started real-time background watcher for {repo_path}", file=sys.stderr)


# ==========================================================
# MCP TOOLS
# ==========================================================
@mcp.tool()
def mcp_build_graph(repo_path: str, force_rebuild: bool = False, watch: bool = False, cache_subdir: str = "") -> str:
    """
    Builds or updates the semantic context graph for a repository.
    Loads cached index if available to optimize start latency.

    Args:
        repo_path: Absolute path to the repository root directory.
        force_rebuild: If True, forces a full rebuild and bypasses the cache.
        watch: If True, starts a background filesystem watcher to track changes in real-time (off by default; batch/agent use builds once per checkout).
        cache_subdir: Subdirectory under .semantic_cache to isolate different versions of the graph.
    """
    repo_path = os.path.abspath(repo_path)
    if not os.path.isdir(repo_path):
        return f"Error: Repository path '{repo_path}' is not a valid directory."

    from incremental_runtime.snapshot_manager import writers_paused
    with SERVER_STATE["lock"], writers_paused():
        # Stop existing watcher if active. Not waiting for its thread: it may be blocked on
        # the lock this call holds, and once it gets it, it sees it was replaced and returns.
        if SERVER_STATE.get("watcher"):
            try:
                SERVER_STATE["watcher"].stop(wait=False)
            except Exception as ex:
                print(f"Failed to stop watcher: {ex}", file=sys.stderr)
            SERVER_STATE["watcher"] = None

        # Build isolated cache directory if requested
        if cache_subdir:
            cache_dir = os.path.join(repo_path, ".semantic_cache", cache_subdir)
        else:
            cache_dir = os.path.join(repo_path, ".semantic_cache")

        # The in-memory graph, builder and hashes describe the repo (and cache) of the
        # PREVIOUS call. Switching repos must drop them: kept, they passed as this repo's
        # live graph, the other repo's files all looked deleted, and the "incremental
        # update" emptied the graph and wrote it over this repo's snapshot.
        if SERVER_STATE.get("repo_path") != repo_path or SERVER_STATE.get("cache_dir") != cache_dir:
            for key in ("graph", "builder", "hashes", "trace_stamp"):
                SERVER_STATE[key] = None
        SERVER_STATE["repo_path"] = repo_path
        SERVER_STATE["cache_dir"] = cache_dir

        mode, changed_files = _load_or_update(repo_path, cache_dir, force_rebuild)
        if mode == "error":
            return changed_files
        graph = SERVER_STATE["graph"]

        # Start the background watcher if requested
        if watch:
            try:
                _start_watcher(repo_path, cache_dir)
            except Exception as e:
                print(f"[MCP Server Warning] Failed to start background watcher: {e}", file=sys.stderr)

        funcs = sum(len(v) for v in graph.get("functions", {}).values())
        routes = sum(len(v) for v in graph.get("routes", {}).values())
        edges = len(graph.get("execution_edges", []))

        if mode == "updated":
            return (
                f"Successfully incrementally updated {len(changed_files)} file(s) in semantic graph!\n"
                f"Updated files: {', '.join(changed_files[:5])}{'...' if len(changed_files) > 5 else ''}\n"
                f"Metrics:\n"
                f"  - Functions: {funcs}\n"
                f"  - Routes: {routes}\n"
                f"  - Execution Edges: {edges}"
            )
        elif mode == "cached":
            return (
                f"Successfully loaded cached graph from .semantic_cache/graph.json!\n"
                f"Metrics:\n"
                f"  - Functions: {funcs}\n"
                f"  - Routes: {routes}\n"
                f"  - Execution Edges: {edges}"
            )
        else:
            warning = ""
            if funcs == 0 and _has_indexable_source(repo_path):
                warning = ("\nWarning: the repository has source files but the graph has no functions; "
                           "answers such as 'no callers' or 'no tests' are not meaningful for it.")
                print(warning.strip(), file=sys.stderr)
            return (
                f"Successfully compiled semantic graph!\n"
                f"Metrics:\n"
                f"  - Functions: {funcs}\n"
                f"  - Routes: {routes}\n"
                f"  - Execution Edges: {edges}"
                f"{warning}"
            )

# repo_path -> (file_count, char_count). A checkout does not change size during a run, and
# recomputing it per query read the entire repository every time.
_REPO_SIZE_CACHE = {}


def _append_metric(path, record):
    """Splice one record in before the array's closing bracket. True when it worked.

    log_query_telemetry used to load the whole metrics array, append, and dump it back, so
    recording a query cost more the more queries had ever been recorded: 0.03s at 757 KB,
    0.14s at 3 MB, and the file only grows. Over a few hundred tasks that is minutes spent
    re-serialising history.

    Three analysers read this file with json.load, so the format has to stay a JSON array
    indented by two -- and it does. A JSON array ends with "]", so the record is spliced in
    just before it and the bytes written are what json.dump(metrics, f, indent=2) would have
    produced, in constant time.

    Two processes appending at once can still interleave. The old read-modify-write had the
    same race and a worse consequence: it could drop whole records rather than produce one
    malformed line. Nothing in the benchmark writes telemetry concurrently.
    """
    try:
        if not os.path.exists(path) or os.path.getsize(path) < 2:
            return False
        block = "\n".join("  " + ln for ln in json.dumps(record, indent=2).split("\n"))
        with open(path, "r+b") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            ch = b""
            # walk back to the last non-whitespace byte; it has to be the closing bracket
            while pos > 0:
                pos -= 1
                fh.seek(pos)
                ch = fh.read(1)
                if ch not in (b" ", b"\t", b"\r", b"\n"):
                    break
            if ch != b"]":
                return False
            # and the one before it says whether the array already has entries
            before, prev = pos, b""
            while before > 0:
                before -= 1
                fh.seek(before)
                prev = fh.read(1)
                if prev not in (b" ", b"\t", b"\r", b"\n"):
                    break
            if prev == b"[":
                tail = "\n" + block + "\n]"
            elif prev == b"}":
                tail = ",\n" + block + "\n]"
            else:
                return False  # not a list of objects; leave it alone
            # truncate right after that byte, not at the bracket: cutting at the bracket
            # leaves the newline that followed the last record and writes "}\n,\n" where
            # json.dump would have written "},\n" -- valid JSON, but no longer byte-identical
            fh.seek(before + 1)
            fh.truncate()
            fh.write(tail.encode("utf-8"))
        return True
    except Exception:  # noqa: BLE001
        return False


def log_query_telemetry(repo_path: str, target: str, policy: str, context: dict):
    """
    Shadow logs context query metrics to snapshots/vibecoding_metrics.json when
    MCP_LOG_TELEMETRY=1 is set. Off by default so normal agent use does not write
    to the engine repository's tracked snapshots/ directory. Excludes errors.
    """
    if os.environ.get("MCP_LOG_TELEMETRY", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    if "error" in context:
        return
        
    import datetime
    try:
        # 1. Repo size calculations -- measured once per checkout.
        # This walked the whole repo and read every source file on EVERY query, for a number
        # that cannot change during a run: 0.3s here, and on xarray 40 MB of reads per query.
        _cached = _REPO_SIZE_CACHE.get(repo_path)
        if _cached is not None:
            file_count, char_count = _cached
        else:
            file_count = 0
            char_count = 0
            for root, dirs, files in os.walk(repo_path):
                dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "dist", "build", ".venv", "venv", ".sandbox", ".semantic_cache")]
                for file in files:
                    if file.endswith((".js", ".ts", ".py", ".json", ".scm", ".md")):
                        file_count += 1
                        try:
                            with open(os.path.join(root, file), "r", encoding="utf-8") as f:
                                char_count += len(f.read())
                        except:
                            pass
                        
            _REPO_SIZE_CACHE[repo_path] = (file_count, char_count)
        repo_tokens = char_count // 4
        
        # 2. Semantic Context calculations
        snippets = context.get("code_snippets", [])
        selected_files = list({s.get("file") for s in snippets if s.get("file")})
        context_payload = json.dumps(snippets)
        context_chars = len(context_payload)
        context_tokens = context_chars // 4
        
        saved_tokens = max(0, repo_tokens - context_tokens)
        reduction_pct = round((1.0 - (context_chars / char_count)) * 100.0, 2) if char_count > 0 else 0.0
        reduction_pct = max(0.0, min(100.0, reduction_pct))
        
        # 3. Assemble record
        record = {
            "timestamp": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "repository_path": repo_path.replace("\\", "/"),
            "target": target,
            "policy": policy,
            "repository_character_count": char_count,
            "repository_token_estimate": repo_tokens,
            "repository_file_count": file_count,
            "context_character_count": context_chars,
            "context_token_estimate": context_tokens,
            "selected_files": selected_files,
            "selected_file_count": len(selected_files),
            "saved_tokens_vs_repo": saved_tokens,
            "reduction_percent_vs_repo": reduction_pct,
            
            # Agent Investigation Mode placeholders
            "files_opened_by_agent": None,
            "files_modified_by_agent": None,
            "investigation_character_count": None,
            "investigation_token_estimate": None,
            
            "agent_metadata": {
                "agent_name": "Antigravity",
                "session_id": os.environ.get("CONVERSATION_ID", "default_session")
            }
        }
        
        # 4. Save to snapshots/vibecoding_metrics.json
        project_root = Path(__file__).resolve().parent.parent.parent
        snapshots_dir = os.path.join(project_root, "snapshots")
        os.makedirs(snapshots_dir, exist_ok=True)
        metrics_file = os.path.join(snapshots_dir, "vibecoding_metrics.json")
        
        if _append_metric(metrics_file, record):
            return

        # missing, empty, damaged, or not an array: rebuild it the slow way, which repairs it
        metrics = []
        if os.path.exists(metrics_file):
            try:
                with open(metrics_file, "r", encoding="utf-8") as f:
                    metrics = json.load(f)
                    if not isinstance(metrics, list):
                        metrics = []
            except:
                pass
                
        metrics.append(record)
        
        with open(metrics_file, "w", encoding="utf-8") as f:
            json.dump(metrics, f, indent=2)
            
    except Exception as e:
        print(f"[TELEMETRY WARNING] Failed to log query telemetry: {e}", file=sys.stderr)


_TRIVIAL_LINES = {"else:", "try:", "finally:", "pass", "break", "continue", "return",
                  "return None", "return self", "return True", "return False", "}", "};", ")",
                  "]", "});", "})", "else {", "} else {", "default:", "end"}


def _pattern_lines(code):
    """Non-blank lines of a body, stripped, with the ones too common to mean anything blanked
    (None), so a pair across them never counts as shared code.

    Docstrings and block comments are blanked too. Measured on scikit-learn's optics_.py:
    without that, numpy-style "Parameters / ----------" headers made three unrelated functions
    look like copies of the target, ahead of the one that really repeated its code."""
    out = []
    in_doc = None      # the triple quote that opened the docstring we are inside
    in_block = False   # inside /* ... */
    for raw in str(code or "").split("\n"):
        s = raw.strip()
        if not s:
            continue
        if in_block:
            out.append(None)
            if "*/" in s:
                in_block = False
            continue
        if in_doc:
            out.append(None)
            if s.count(in_doc) % 2 == 1:
                in_doc = None
            continue
        q = next((t for t in ('"""', "'''") if t in s), None)
        if q and s.count(q) % 2 == 1:
            in_doc = q          # opens here, closes on a later line
            out.append(None)
            continue
        if s.startswith("/*") and "*/" not in s:
            in_block = True
            out.append(None)
            continue
        if (len(s) < 10 or s in _TRIVIAL_LINES or q
                or s.startswith(("#", "//", "/*", "*", "def ", "async def ", "function ", "class "))
                or not any(c.isalnum() for c in s)):
            out.append(None)
        else:
            out.append(s)
    return out


def _pattern_pairs(code):
    ls = _pattern_lines(code)
    return {(a, b) for a, b in zip(ls, ls[1:]) if a and b}


def _same_pattern_siblings(graph, repo_path, snippets, target_list, max_add=3):
    """Functions in the target's own file that repeat 2+ consecutive meaningful lines of it.

    A fix to repeated code usually has to be repeated -- the gold patch for scikit-learn-14496
    edits the same two lines in two functions -- and a model shown only one copy fixes only
    one, or writes a search block that matches twice and is rejected. Only the queried
    target's snippets are compared (not its callers or callees), only within its file, and at
    most `max_add` functions are added, most shared lines first. Each is copied verbatim from
    the file, so it is editable, and labelled so the model knows why it is there.
    """
    names = set()
    qual_by_bare = {}
    for t in target_list:
        tail = str(t).split(":")[-1].strip()
        if tail:
            bare = tail.split(".")[-1]
            names.add(bare)
            if "." in tail:
                qual_by_bare.setdefault(bare, set()).add(tail)
    have_labels = set()
    have_bare = set()
    for s in snippets:
        sf = (s.get("file") or "").replace("\\", "/")
        sfn = str(s.get("function") or "").replace("CONSTRUCTOR ", "")
        if "." not in sfn and sfn in qual_by_bare and s.get("kind") == "editable":
            for qname in qual_by_bare[sfn]:
                have_labels.add((sf, qname))
        else:
            have_labels.add((sf, sfn))
            have_bare.add((sf, sfn.split(".")[-1]))
    found = {}
    for s in snippets:
        fn = str(s.get("function") or "").replace("CONSTRUCTOR ", "")
        if s.get("kind") != "editable" or fn.split(".")[-1].strip() not in names:
            continue
        pairs = _pattern_pairs(s.get("code"))
        if not pairs:
            continue
        rel = (s.get("file") or "").replace("\\", "/")
        entries = None
        for f, fe in (graph.get("functions") or {}).items():
            fn_ = f.replace("\\", "/")
            if fn_ == rel or fn_.endswith("/" + rel) or rel.endswith("/" + fn_):
                entries = fe
                break
        if not entries:
            continue
        try:
            with open(os.path.join(repo_path, rel), "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().split("\n")
        except Exception:  # noqa: BLE001
            continue
        for e in entries:
            if not isinstance(e, dict) or e.get("kind") in ("class", "constant", "value"):
                continue
            st, en, nm = e.get("start_line"), e.get("end_line"), e.get("name")
            if not st or not en or not nm:
                continue
            label = "%s.%s" % (e["class"], nm) if e.get("class") else nm
            if (rel, label) in have_labels or (rel, nm) in have_bare:
                continue
            body = "\n".join(lines[st - 1:en])
            shared = len(pairs & _pattern_pairs(body))
            if shared:
                key = (rel, label)
                if key not in found or found[key][0] < shared:
                    found[key] = (shared, body, fn)
    out = []
    for (rel, label), (shared, body, of) in sorted(found.items(), key=lambda kv: -kv[1][0])[:max_add]:
        out.append({
            "file": rel, "function": label, "code": body, "kind": "editable",
            "relation": {"direction": "same_pattern", "shared_line_pairs": shared, "of": of},
            "why": (f"REPEATS CODE from {of} ({shared} matching line pair(s)). If your fix "
                    f"changes that code, the same change is probably needed here too, and a "
                    f"search block over the shared lines will match both places."),
        })
    return out


@mcp.tool()
def mcp_query_context(
    target: Optional[str] = None,
    targets: Optional[List[str]] = None,
    policy: str = "DEFAULT"
) -> dict:
    """
    Extracts pruned code snippets, execution chains, and route context matching single or batch target changes.
    
    Args:
        target: Single target spec string or comma-separated targets, e.g. 'FUNCTION:app.init' or 'FUNCTION:init, FUNCTION:handle'.
        targets: Optional list of target spec strings for batch querying, e.g. ['FUNCTION:app.init', 'FUNCTION:app.handle'].
        policy: Blast radius pruning policy: 'DEFAULT', 'LOCAL_EDIT', 'SIGNATURE_CHANGE', 'NEW_FEATURE', 'TAINT_FLOW', or 'DEPENDENCY_ONLY'.
    """
    target_list = []
    if targets and isinstance(targets, list):
        target_list.extend(targets)
    if target:
        if "," in target:
            target_list.extend([t.strip() for t in target.split(",") if t.strip()])
        elif target not in target_list:
            target_list.append(target)

    if not target_list:
        return {"error": "No target specified. Please provide target or targets."}

    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        repo_path = SERVER_STATE.get("repo_path")
        
        if not graph or not repo_path:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
            
        try:
            combined_snippets = []
            seen_snippet_keys = set()
            _relations = {}          # (file, function) -> how it relates to the target
            combined_chains = []
            combined_files = []

            for single_target in target_list:
                try:
                    with redirect_stdout_to_stderr():
                        target_node = resolve_target_node(graph, single_target, repo_root=repo_path)
                except TargetSpecError as e:
                    return {"error": str(e)}
                if not target_node:
                    continue

                policy_enum = TraversalPolicy[policy.upper()]
                
                with redirect_stdout_to_stderr():
                    traversal = GraphTraversal(graph)
                    policy_engine = PolicyTraversalEngine(traversal)
                    extractor = ContextExtractor(graph, repo_path)
                    
                    impact = policy_engine.resolve_impact(target_node, policy_enum)
                    context = extractor.extract_context(impact)

                # The traversal result was computed and then dropped: extract_context returns
                # byte-identical snippets whether upstream/downstream hold 0 edges or 31, so
                # the relationship never reached the caller. Keep it here and attach it below.
                for _dir, _key in (("caller", "upstream"), ("callee", "downstream")):
                    for _e in (impact.get(_key) or []):
                        if not isinstance(_e, dict):
                            continue
                        # the far end of the edge is the related symbol; the near end is us
                        _other = _e.get("from") if _dir == "caller" else _e.get("to")
                        if not isinstance(_other, dict):
                            continue
                        _f = str(_other.get("file") or "").replace("\\", "/")
                        _fn = str(_other.get("function") or "")
                        if not _f or not _fn:
                            continue
                        _rk = (_f, _fn)
                        if _rk not in _relations:
                            _relations[_rk] = {
                                "direction": _dir,
                                "depth": _e.get("depth"),
                                "edge_type": _e.get("edge_type"),
                                "via": _e.get("via"),
                            }

                for snippet in context.get("code_snippets", []):
                    if snippet.get("file"):
                        rel_p = os.path.relpath(
                            os.path.join(repo_path, snippet["file"]),
                            repo_path
                        ).replace("\\", "/")
                        snippet["file"] = rel_p

                    key = (snippet.get("file"), snippet.get("function") or snippet.get("function_name"), snippet.get("code"))
                    if key not in seen_snippet_keys:
                        seen_snippet_keys.add(key)
                        combined_snippets.append(snippet)

                for chain in context.get("execution_chain") or context.get("execution_chains") or []:
                    if chain not in combined_chains:
                        combined_chains.append(chain)
                for fpath in context.get("relevant_files", []):
                    rel_f = str(fpath).replace("\\", "/")
                    if rel_f not in combined_files:
                        combined_files.append(rel_f)

                log_query_telemetry(repo_path, single_target, policy, context)

            # --- EXPERIMENTAL, env-gated: cap the blast radius for edit-shaped queries ---
            # Measured: FUNCTION:Session.request returns 57,123 chars from 8 files, 188% of the
            # 30,373-char file it lives in, because the traversal takes a transitive closure.
            # For an edit the model needs the target symbol and its immediate surroundings, not
            # the dependency graph. This trims the RESULT; it does not change the traversal, and
            # with neither variable set the output is unchanged.
            # EXPERIMENTAL: drop slices the model cannot quote. The extractor can emit the
            # same symbol twice, once with its signature de-indented, and can leave a
            # "[Body pruned...]" marker inside a slice. Either makes a SEARCH block unmatchable,
            # which is how a task with the right file and the right symbol still failed.
            if os.environ.get("MCP_EDIT_VERBATIM", "").strip() not in ("", "0", "false"):
                _src_cache = {}
                _keep = []
                for _sn in combined_snippets:
                    _f = (_sn.get("file") or "").replace("\\", "/")
                    if not _f:
                        continue
                    if _f not in _src_cache:
                        try:
                            with open(os.path.join(repo_path, _f), "r",
                                      encoding="utf-8", errors="replace") as _fh:
                                _src_cache[_f] = set(_fh.read().split("\n"))
                        except Exception:  # noqa: BLE001
                            _src_cache[_f] = None
                    _lines_in_file = _src_cache[_f]
                    if _lines_in_file is None:
                        _keep.append(_sn)
                        continue
                    _code = str(_sn.get("code") or _sn.get("content") or "")
                    _ls = [l for l in _code.split("\n") if l.strip()]
                    if _ls and all(l in _lines_in_file for l in _ls):
                        _keep.append(_sn)
                if _keep:
                    combined_snippets = _keep

            # Attach the relationship. Without it a caller and an unrelated helper look
            # identical to the model -- both are just code -- so the blast radius cannot
            # influence the edit even when it is present.
            for _sn in combined_snippets:
                _f = (_sn.get("file") or "").replace("\\", "/")
                _fn = str(_sn.get("function") or "")
                _bare = _fn.replace("CONSTRUCTOR ", "").split(".")[-1].strip()
                _rel = _relations.get((_f, _fn)) or _relations.get((_f, _bare))
                if not _rel and _bare:
                    for (_rf, _rfn), _cand in _relations.items():
                        if _rf == _f and _rfn.split(".")[-1] == _bare:
                            _rel = _cand
                            break
                if _rel:
                    _sn["relation"] = _rel
                    # Plain-English too. Any consumer sees the raw JSON -- an agent reading
                    # {"direction": "caller", "depth": 1} has to infer what that implies,
                    # which is exactly the inference that was not happening.
                    _d = _rel.get("depth")
                    if _rel.get("direction") == "caller":
                        _sn["why"] = (f"CALLS the code you are editing (depth {_d}). If you "
                                      f"change its signature, its behaviour, or WHEN it runs, "
                                      f"this caller is affected and may break.")
                    else:
                        _sn["why"] = (f"IS CALLED BY the code you are editing (depth {_d}). "
                                      f"Shown so you can see what it does. It has other "
                                      f"callers, so changing it affects them too.")

            # Mark what the model may quote. An edit has to reproduce existing lines exactly,
            # and most of what comes back here is deliberately NOT exact -- pruned signatures,
            # reconstructed import headers, cross-file context. Useful to read, impossible to
            # quote. Without this distinction a model builds a SEARCH block out of a pruned
            # signature and the patch silently fails to apply.
            _src_lines = {}
            for _sn in combined_snippets:
                _f = (_sn.get("file") or "").replace("\\", "/")
                if _f and _f not in _src_lines:
                    try:
                        with open(os.path.join(repo_path, _f), "r",
                                  encoding="utf-8", errors="replace") as _fh:
                            _src_lines[_f] = set(_fh.read().split("\n"))
                    except Exception:  # noqa: BLE001
                        _src_lines[_f] = None
                _known = _src_lines.get(_f)
                _code = str(_sn.get("code") or _sn.get("content") or "")
                _body = [l for l in _code.split("\n") if l.strip()]
                if _known is None or not _body:
                    _sn["kind"] = "reference"
                else:
                    _sn["kind"] = ("editable" if all(l in _known for l in _body)
                                   else "reference")

            # Same-pattern siblings: other functions in the target's file that repeat its code.
            # Measured on scikit-learn-14496: the buggy two lines sit in compute_optics_graph AND
            # cluster_optics_xi, the fix changes both, and only the first was returned -- the
            # model's patch for those lines was rejected as matching twice, and the task took
            # three turns where a whole-file context took one. MCP_SAME_PATTERN=0 turns it off.
            if os.environ.get("MCP_SAME_PATTERN", "1").strip().lower() not in ("0", "false"):
                combined_snippets.extend(
                    _same_pattern_siblings(graph, repo_path, combined_snippets, target_list))

            # kind-aware trimming. Reference snippets are why retrieval is worth doing, but
            # measured against the same 6 tasks they cost 21,000 tokens and changed no outcome,
            # so keep the ones nearest the edit and drop the far ones. Discarding ALL of them
            # was tried and starved the multi-file arm down to 3/6.
            if os.environ.get("MCP_KIND_TRIM", "").strip() not in ("", "0", "false"):
                # `kind` must already be set. When this ran before the labelling, every snippet
                # had kind=None, nothing counted as editable, and the trim quietly behaved like
                # the same-file filter -- producing byte-identical output and looking like the
                # change had been applied. Say so instead of guessing.
                if any("kind" not in _s for _s in combined_snippets):
                    raise RuntimeError("MCP_KIND_TRIM ran before snippets were labelled")
                _keep_far = int(os.environ.get("MCP_REF_KEEP", "0") or 0)
                _tfile = ""
                for _t in target_list:
                    _p = str(_t).split(":")
                    if len(_p) >= 2 and _p[1].strip():
                        _tfile = _p[1].strip().replace("\\", "/")
                        break
                _editable, _near, _far = [], [], []
                for _sn in combined_snippets:
                    _f = (_sn.get("file") or "").replace("\\", "/")
                    if _sn.get("kind") == "editable":
                        _editable.append(_sn)
                    elif _tfile and _f.endswith(_tfile.split("/")[-1]):
                        _near.append(_sn)
                    else:
                        _far.append(_sn)
                _trimmed = _editable + _near + _far[:max(0, _keep_far)]
                if _trimmed:
                    combined_snippets = _trimmed

            _cap = os.environ.get("MCP_EDIT_CAP", "").strip()
            _same = os.environ.get("MCP_EDIT_SAME_FILE", "").strip() not in ("", "0", "false")
            if (_cap or _same) and combined_snippets:
                _tf = ""
                for _t in target_list:
                    _parts = str(_t).split(":")
                    if len(_parts) >= 2 and _parts[1].strip():
                        _tf = _parts[1].strip().replace("\\", "/")
                        break
                if _tf:
                    _own = [x for x in combined_snippets
                            if (x.get("file") or "").replace("\\", "/").endswith(_tf)]
                    _other = [x for x in combined_snippets if x not in _own]
                else:
                    _own, _other = combined_snippets, []
                _kept = _own if _same else (_own + _other)
                if _cap:
                    try:
                        _kept = _kept[:max(1, int(_cap))]
                    except ValueError:
                        pass
                if _kept:
                    combined_snippets = _kept

            if not combined_snippets:
                return {"error": f"Failed to resolve any target nodes from: {target_list}"}

            return {
                "target_count": len(target_list),
                # how many snippets the model may quote in a SEARCH block. When this is 0 the
                # caller has context but nothing it can safely edit, which is worth knowing
                # BEFORE a model call rather than after a failed patch.
                "editable_count": sum(1 for x in combined_snippets
                                      if x.get("kind") == "editable"),
                # How many snippets the blast radius actually explains. 0 means the policy
                # produced no edges -- LOCAL_EDIT never does -- so the caller can see that
                # rather than assume a blast radius was delivered.
                "related_count": sum(1 for x in combined_snippets if x.get("relation")),
                "code_snippets": combined_snippets,
                "execution_chains": combined_chains,
                "relevant_files": combined_files,
            }
        except Exception as e:
            return {"error": f"Failed to query context: {e}"}


@mcp.tool()
def mcp_impact_analysis(
    target: str,
    policy: str = "DEFAULT",
    max_depth: Optional[int] = None,
    direction: str = "BOTH",
    include_types: Optional[List[str]] = None,
    include_tests: bool = False,
    min_confidence: Optional[str] = None,
) -> dict:
    """
    Resolves the blast radius of a change using precision policies, depth limits, and edge filters.
    
    Args:
        target: Target spec string, e.g. 'FUNCTION:src/services/auth.service.js:loginUser'.
        policy: Traversal policy ('DEFAULT', 'LOCAL_EDIT', 'SIGNATURE_CHANGE', 'NEW_FEATURE', 'TAINT_FLOW', 'DEPENDENCY_ONLY').
        max_depth: Optional maximum depth limit (number of hops).
        direction: Traversal direction ('UPSTREAM', 'DOWNSTREAM', or 'BOTH').
        include_types: Optional list of edge types to include (e.g. ['FUNCTION_CALL', 'DB_ACCESS']).
        include_tests: Also follow edges that originate in test files (hidden by default).
        min_confidence: Only follow edges at least this certain: 'observed' (seen in a dynamic
            trace), 'resolved' (static resolution), 'dispatch' (static guesses too), or
            None (everything, including guesses a trace contradicted, marked 'unobserved').
            Ask for 'resolved' first and widen if the answer is empty.
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}

        try:
            if min_confidence and min_confidence not in CONFIDENCE_RANK:
                return {"error": f"min_confidence must be one of {sorted(CONFIDENCE_RANK, key=CONFIDENCE_RANK.get, reverse=True)}"}
            try:
                with redirect_stdout_to_stderr():
                    target_node = resolve_target_node(graph, target, repo_root=SERVER_STATE.get("repo_path"))
            except TargetSpecError as e:
                return {"error": str(e)}
            if not target_node:
                return {"error": f"Failed to resolve target node: {target}"}

            policy_enum = TraversalPolicy[policy.upper()] if policy.upper() in TraversalPolicy.__members__ else TraversalPolicy.DEFAULT

            with redirect_stdout_to_stderr():
                traversal = GraphTraversal(graph)
                policy_engine = PolicyTraversalEngine(traversal)
                impact = policy_engine.resolve_impact(
                    target_node=target_node,
                    policy=policy_enum,
                    max_depth=max_depth,
                    direction=direction.upper(),
                    include_types=include_types,
                    include_tests=include_tests,
                    min_confidence=min_confidence,
                )

            upstream = impact.get("upstream", [])
            downstream = impact.get("downstream", [])
            
            return {
                "target": target_node,
                "policy_applied": policy_enum.name,
                "max_depth_applied": max_depth,
                "direction": direction,
                "min_confidence_applied": min_confidence,
                "upstream_edges_count": len(upstream),
                "downstream_edges_count": len(downstream),
                "upstream_nodes": [edge["from"] for edge in upstream],
                "downstream_nodes": [edge["to"] for edge in downstream],
                "upstream_edges": upstream,
                "downstream_edges": downstream,
                "completeness": impact_completeness(graph, target_node, upstream, downstream, include_tests),
            }
        except Exception as e:
            return {"error": f"Failed to analyze impact: {e}"}



@mcp.tool()
def mcp_show_routes() -> dict:
    """
    Returns the flat HTTP routing table registered in the repository.
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
            
        return {
            "routes": graph.get("routes", {})
        }


@mcp.tool()
def mcp_show_graph_metrics() -> dict:
    """
    Returns diagnostic metrics of the compiled semantic graph.
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
            
        functions_count = sum(len(v) for v in graph.get("functions", {}).values())
        imports_count = sum(len(v) for v in graph.get("imports", {}).values())
        calls_count = sum(len(v) for v in graph.get("calls", {}).values())
        routes_count = sum(len(v) for v in graph.get("routes", {}).values())
        edges_count = len(graph.get("execution_edges", []))
        taints_count = len(graph.get("taint_sources", []))
        
        return {
            "metrics": {
                "functions": functions_count,
                "imports": imports_count,
                "calls": calls_count,
                "routes": routes_count,
                "execution_edges": edges_count,
                "taint_sources": taints_count
            }
        }



def telemetry_start(task_name: str, mode: str) -> str:
    """
    Starts a live telemetry run.
    
    Args:
        task_name: Name of the task.
        mode: Mode of execution ('baseline' or 'token_reducer').
    """
    task_slug = task_name.lower().replace(" ", "_").replace("-", "_")
    mode_str = "baseline" if mode == "baseline" else "tokenreducer"
    run_id = f"{mode_str}_{task_slug}"
    
    live_telemetry_manager.start_run(run_id=run_id, task_name=task_name, mode=mode)
    return f"Run '{run_id}' started for task '{task_name}' in mode '{mode}'."


def telemetry_snapshot() -> dict:
    """
    Takes a snapshot of the current active run.
    """
    try:
        snap = live_telemetry_manager.snapshot()
        return {
            "total_tokens": snap["total_tokens"],
            "files_opened": snap["files_opened"],
            "files_modified": snap["files_modified"],
            "category_breakdown": snap["categories"]
        }
    except Exception as e:
        return {"error": str(e)}


def telemetry_end() -> dict:
    """
    Ends the current active run and returns final metrics.
    """
    try:
        res = live_telemetry_manager.end_run()
        return {
            "total_tokens": res["total_tokens"],
            "files_opened": res["files_opened"],
            "files_modified": res["files_modified"],
            "execution_time": res["execution_time_seconds"],
            "category_breakdown": res["categories"]
        }
    except Exception as e:
        return {"error": str(e)}


def compare_runs(baseline_run_id: str, experiment_run_id: str) -> dict:
    """
    Compares baseline and experimental runs and produces a report.
    """
    try:
        res = live_telemetry_manager.compare_runs(baseline_run_id, experiment_run_id)
        return {
            "baseline_tokens": res["baseline_tokens"],
            "experiment_tokens": res["experiment_tokens"],
            "baseline_files": res["baseline_files"],
            "experiment_files": res["experiment_files"],
            "reduction_percent": res["reduction_percent"],
            "execution_time_baseline": res["execution_time_baseline"],
            "execution_time_experiment": res["execution_time_experiment"],
            "report_markdown": res["report_markdown"]
        }
    except Exception as e:
        return {"error": str(e)}


def get_current_session_id() -> str:
    # 1. Try environment variable CONVERSATION_ID
    sess_id = os.environ.get("CONVERSATION_ID")
    if sess_id and sess_id != "default_session":
        return sess_id
    
    # 2. Fallback: find the most recently modified transcript.jsonl under brain_dir
    brain_dir = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-ide", "brain")
    if os.path.exists(brain_dir):
        newest_sess = None
        newest_time = 0
        for entry in os.listdir(brain_dir):
            sess_path = os.path.join(brain_dir, entry)
            if os.path.isdir(sess_path):
                log_file = os.path.join(sess_path, ".system_generated", "logs", "transcript.jsonl")
                if os.path.exists(log_file):
                    mtime = os.path.getmtime(log_file)
                    if mtime > newest_time:
                        newest_time = mtime
                        newest_sess = entry
        if newest_sess:
            return newest_sess
            
    return "default_session"


def aggregate_v9_session_metrics(session_id: str, provider: str) -> dict:
    brain_dir = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-ide", "brain")
    analyzer = TaskWindowAnalyzer(brain_dir=brain_dir)
    
    # Resolve absolute paths relative to project root
    project_root = Path(__file__).resolve().parent.parent.parent
    vibecoding_path = os.path.join(project_root, "snapshots", "vibecoding_metrics.json")
    output_metrics_path = os.path.join(project_root, "snapshots", "task_window_metrics_v9.json")
    
    # Run the existing window analysis
    results = analyzer.run_window_analysis(
        [session_id],
        provider=provider,
        vibecoding_path=vibecoding_path,
        output_metrics_path=output_metrics_path
    )
    
    windows = results.get(session_id)
    if not windows:
        return {"error": f"No V9 metrics calculated for session {session_id}."}
        
    total_conversation_tokens = 0
    breakdown = {
        "user_tokens": 0,
        "planner_tokens": 0,
        "file_view_tokens": 0,
        "search_tokens": 0,
        "mcp_tokens": 0,
        "command_tokens": 0,
        "diagnostic_tokens": 0,
        "tool_output_tokens": 0
    }
    validation_status = "PASS"
    
    for w in windows:
        total_conversation_tokens += w.get("total_conversation_tokens", 0)
        bd = w.get("conversation_breakdown", {})
        for k in breakdown:
            breakdown[k] += bd.get(k, 0)
        if w.get("validation_status") == "FAIL":
            validation_status = "FAIL"
            
    return {
        "session_id": session_id,
        "total_conversation_tokens": total_conversation_tokens,
        "breakdown": breakdown,
        "validation_status": validation_status,
        "provider": provider
    }


def v9_analyze_current_session(provider: Literal["gemini", "groq"] = "gemini") -> dict:
    """
    Automatically resolves the current Antigravity session and returns conversation V9 telemetry metrics.
    
    Args:
        provider: Tokenizer provider ('gemini' or 'groq').
    """
    try:
        session_id = get_current_session_id()
        if session_id == "default_session":
            return {"error": "Could not determine current active Antigravity session."}
        return aggregate_v9_session_metrics(session_id, provider)
    except Exception as e:
        return {"error": str(e)}


def v9_analyze_session(session_id: str, provider: Literal["gemini", "groq"] = "gemini") -> dict:
    """
    Runs V9 conversation analysis on any specified session ID.
    
    Args:
        session_id: The UUID of the session to analyze.
        provider: Tokenizer provider ('gemini' or 'groq').
    """
    try:
        return aggregate_v9_session_metrics(session_id, provider)
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def mcp_expand_signature(file_path: str, function_name: str) -> str:
    """
    Given a file path and a function name, returns the full implementation body of that function.
    Useful when a previous query returned only the signature due to budget/traversal limits,
    but the LLM decides it needs the full implementation context.
    """
    with SERVER_STATE["lock"]:
        repo_path = SERVER_STATE.get("repo_path")
        if not repo_path:
            return "Error: Graph is not built yet. Please call mcp_build_graph(repo_path) first."
            
        try:
            extractor = ContextExtractor(graph={}, project_root=repo_path)
            full_code = extractor.extract_function_code(file_path, function_name)
            if not full_code:
                return f"Error: Could not locate function '{function_name}' in '{file_path}'."
            return full_code
        except Exception as e:
            return f"Error: {e}"


# ==========================================================
# COMPLETENESS -- every impact answer says how much of it is known
# ==========================================================
def _edge_confidence(edge):
    return edge_confidence(edge)


def impact_completeness(graph, target_node, upstream, downstream, include_tests=False):
    """
    The graph is a LOWER BOUND on real dependencies: a call the builder could not resolve is a
    caller it cannot report. This block makes that visible on every impact answer:
      unresolved_calls_to_name -- call sites of the target's NAME that resolved to nothing (each
                                  may be a missed caller); listed with file / caller / receiver
      external_calls_to_name   -- same-named calls that are library / builtin (not missed)
      low_confidence_edges     -- reported edges that came from a name-unique or multi-candidate
                                  resolution rather than a typed / imported one
      verdict                  -- "complete" (no unresolved same-name calls), "partial" (some),
                                  "unknown" (target not in graph)
    """
    name = (target_node or {}).get("function")
    if not name:
        return {"verdict": "unknown"}
    unresolved, external = [], []
    for file, calls in (graph.get("calls") or {}).items():
        if not include_tests and any(part in {"test", "tests", "__tests__", "spec", "testing"} for part in file.split("/")[:-1]):
            continue
        for c in calls:
            if c.get("function") != name or c.get("resolved_function"):
                continue
            entry = {"file": file, "caller": c.get("caller_function") or "GLOBAL_SCOPE", "receiver": c.get("receiver")}
            if c.get("external"):
                entry["package"] = c["external"]
                external.append(entry)
            else:
                unresolved.append(entry)
    low = [{"from": e.get("from"), "to": e.get("to"), "confidence": _edge_confidence(e)}
           for e in list(upstream) + list(downstream) if _edge_confidence(e) not in ("resolved", "observed")]
    by_conf = {}
    for e in list(upstream) + list(downstream):
        by_conf[_edge_confidence(e)] = by_conf.get(_edge_confidence(e), 0) + 1
    traced = [e for e in list(upstream) + list(downstream) if e.get("source") == "trace" or e.get("observed")]
    out = {
        "verdict": "complete" if not unresolved else "partial",
        "unresolved_calls_to_name": len(unresolved),
        "unresolved_examples": unresolved[:10],
        "external_calls_to_name": len(external),
        "low_confidence_edges": len(low),
        "low_confidence_examples": low[:10],
        # certain -> guessed -> contradicted: observed / resolved / dispatch, dynamic,
        # name-unique, candidates / unobserved
        "edges_by_confidence": dict(sorted(by_conf.items(), key=lambda kv: -CONFIDENCE_RANK.get(kv[0], 2))),
    }
    tinfo = graph.get("_trace")
    if tinfo:
        # how much of this answer rests on observed (dynamic) evidence, and how fresh it is
        stale = {f for f in tinfo.get("stale_files") or []}
        touched = {e.get("from", {}).get("file") for e in traced} | {e.get("to", {}).get("file") for e in traced}
        out["trace"] = {"recorded_at": tinfo.get("recorded_at"), "edges_from_trace": len(traced),
                        "stale": bool(touched & stale), "stale_files": sorted(touched & stale)[:10]}
        if touched & stale:
            out["trace"]["warning"] = "some traced files changed after the trace was recorded; observed edges through them may be outdated"
    if unresolved:
        out["note"] = (f"{len(unresolved)} call(s) named '{name}' could not be attributed to a definition; "
                       f"any of them may be a caller of this target. Confirm with mcp_find_symbols / search "
                       f"before treating the blast radius as complete.")
    return out

# ==========================================================
# SKELETON VIEW -- signatures + docs first, bodies on demand
# ==========================================================
_DOC_START_RE = re.compile(r"^\s*(/\*\*|\"\"\"|'''|#|//|\*)")


def _first_doc_line(lines, start_idx, python: bool):
    """One-line summary from the doc attached to a definition: the first sentence of the
    `/** ... */` (or `//`) block directly above it, or of a Python docstring directly below."""
    if python:
        j = start_idx + 1
        while j < len(lines) and j < start_idx + 4:
            t = lines[j].strip()
            if t.startswith(("\"\"\"", "'''")):
                inner = t.strip("\"'").strip()
                if not inner and j + 1 < len(lines):
                    inner = lines[j + 1].strip().strip("\"'").strip()
                return inner[:140]
            if t and not t.startswith(("@", "#")) and not t.endswith(":"):
                return ""
            j += 1
        return ""
    j = start_idx - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    if j < 0:
        return ""
    t = lines[j].strip()
    if t.endswith("*/"):
        # walk up to the start of the comment block, then take its first text line
        k = j
        while k >= 0 and "/*" not in lines[k]:
            k -= 1
        for m in range(max(k, 0), j + 1):
            txt = lines[m].strip().lstrip("/*").strip(" *").strip()
            if txt.endswith("*/"):
                txt = txt[:-2].rstrip(" *").strip()
            if txt and not txt.startswith("@"):
                return txt[:140]
        return ""
    if t.startswith("//"):
        return t.lstrip("/ ").strip()[:140]
    return ""


def _signature_lines(lines, start_idx, python: bool, max_lines: int = 3, end_idx=None):
    """
    The definition header: from the start line to the line that opens the body.

    `end_idx` (0-based, inclusive) is the symbol's own last line and hard-bounds the
    window. Without it a symbol whose header has no body-opening token -- any module
    constant, since `X = 1` ends in neither ':' nor '{' -- kept reading and absorbed the
    following statements, reporting them as part of its own definition.
    """
    stop = min(len(lines), start_idx + max_lines)
    if end_idx is not None:
        stop = min(stop, end_idx + 1)
    out = []
    for j in range(start_idx, max(stop, start_idx + 1)):
        if j >= len(lines):
            break
        t = lines[j].rstrip()
        out.append(t)
        if (python and t.endswith(":")) or (not python and ("{" in t or t.endswith("=>") or t.endswith(";"))):
            break
    sig = " ".join(x.strip() for x in out)
    return sig[:200]


@mcp.tool()
def mcp_skeleton(file_path: str, max_symbols: int = 120, keywords: Optional[List[str]] = None) -> dict:
    """
    A compressed view of one file: EVERY function / method / class / constant with its
    line span, in source order. Read this first; then mcp_expand_signature / expand_symbol
    only the bodies you need.

    `max_symbols` caps how many entries carry a signature and doc summary -- it never
    removes a symbol from the listing. Past the cap an entry is name + line span only
    (~10 tokens instead of ~50), so a large file stays completely mapped and nothing the
    caller might need is hidden. `keywords` marks symbols whose span contains a keyword,
    and those symbols keep their detail first.

    Args:
        file_path: Repo-relative path.
        max_symbols: Cap on listed symbols (largest files first get truncated, with a note).
        keywords: Optional words to flag inside symbol bodies.
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        repo_path = SERVER_STATE.get("repo_path")
    if not graph or not repo_path:
        return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
    rel = file_path.replace("\\", "/")
    fns = None
    for f, entries in (graph.get("functions") or {}).items():
        if f == rel or f.endswith("/" + rel) or rel.endswith("/" + f):
            fns, rel = entries, f
            break
    full = os.path.join(repo_path, rel)
    if fns is None or not os.path.isfile(full):
        return {"error": f"{file_path!r} is not an indexed source file."}
    try:
        lines = open(full, encoding="utf-8", errors="replace").read().split("\n")
    except Exception as e:
        return {"error": str(e)}
    python = rel.endswith(".py")
    kws = list(dict.fromkeys(k.lower() for k in (keywords or []) if k))
    items = []
    for fn in sorted((x for x in fns if isinstance(x, dict) and x.get("start_line")), key=lambda x: x["start_line"]):
        i = fn["start_line"] - 1
        if i >= len(lines):
            continue
        body = "\n".join(lines[i:fn.get("end_line") or i + 1]).lower() if kws else ""
        items.append({
            "symbol": (fn["class"] + "." if fn.get("class") else "") + fn["name"],
            "kind": fn.get("kind") or ("method" if fn.get("class") else "function"),
            "lines": [fn["start_line"], fn.get("end_line") or fn["start_line"]],
            "signature": _signature_lines(lines, i, python,
                                          end_idx=(fn.get("end_line") or fn["start_line"]) - 1),
            "doc": _first_doc_line(lines, i, python),
            **({"static": True} if fn.get("static") else {}),
            **({"is_test": True} if fn.get("is_test") else {}),
            **({"keyword_hits": [k for k in kws if k in body]} if kws else {}),
        })
    # Which entries keep their full detail. Dropping the overflow entirely is what made
    # the second half of a large file invisible (see this function's note above), so the
    # cap now decides DETAIL, never EXISTENCE.
    detailed = len(items) <= max_symbols
    if not detailed:
        # Keyword hits first (the caller asked about those words), then source order, so a
        # relevant symbol late in the file outranks an irrelevant one at the top.
        ranked = sorted(range(len(items)),
                        key=lambda idx: (0 if items[idx].get("keyword_hits") else 1,
                                         items[idx]["lines"][0]))
        keep = set(ranked[:max_symbols])
        for idx, it in enumerate(items):
            if idx not in keep:
                it.pop("signature", None)
                it.pop("doc", None)
                it["brief"] = True

    n_brief = sum(1 for it in items if it.get("brief"))
    head = f"# {rel}  ({len(lines)} lines, {len(items)} symbols"
    if n_brief:
        head += f"; {n_brief} listed by name only -- call mcp_skeleton with a larger "
        head += "max_symbols, or mcp_query_context/expand_symbol, for their code"
    head += ")"
    text_lines = [head]
    for it in items:
        flag = ""
        if it.get("keyword_hits"):
            flag = "  <-- " + ", ".join(it["keyword_hits"])
        if it.get("brief"):
            text_lines.append(f"L{it['lines'][0]}-{it['lines'][1]}  {it['symbol']}{flag}")
            continue
        doc = f"  // {it['doc']}" if it["doc"] else ""
        text_lines.append(f"L{it['lines'][0]}-{it['lines'][1]}  {it['signature']}{doc}{flag}")
    # `truncated` kept for callers that check it, but it now means "some entries are
    # name-only", not "some symbols are missing".
    return {"file": rel, "symbols": items, "truncated": bool(n_brief),
            "brief_count": n_brief, "text": "\n".join(text_lines)}

# ==========================================================
# DISCOVERY TOOLS -- symbol / literal search and neighbourhoods
# ==========================================================
_CAMEL_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_WORD_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
# `Class.member` in a query -- `Session.__init__` names ONE method, and _WORD_RE alone splits it
# into two unrelated words, after which every `__init__` in the repo matched it
_QUAL_RE = re.compile(r"([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)")
_STOP = {"the", "and", "for", "with", "that", "this", "from", "when", "should", "not", "are", "was",
         "have", "has", "but", "you", "can", "does", "into", "out", "all", "any", "use", "used", "using"}


def _subwords(name: str) -> set:
    return {w.lower() for w in _CAMEL_RE.findall(name or "") if len(w) >= 3}


# functions listed per find_symbols hit (`symbols`): what locate credits as "search hit"
SYMBOLS_PER_HIT = 5


@mcp.tool()
def mcp_find_symbols(query: str, limit: int = 10, include_tests: bool = False) -> dict:
    """
    Ranks files (and the symbols in them) against free text: identifier names, their
    camelCase sub-words, class names, and user-facing string literals / JSX text. Meant for
    turning an issue description into starting files: an exact quoted phrase that appears
    as a string literal is the strongest signal ("Store address is required"), then exact
    symbol names, then sub-word overlap.

    Args:
        query: Free text -- an issue sentence, an error message, or a symbol name.
        limit: Maximum number of files to return.
        include_tests: Rank test files too (off by default).
    """
    res = symbol_search(query, limit=limit, include_tests=include_tests)
    # `symbols` is locate's input: in the answer an agent reads it added 49% (3 SWE-bench
    # issues, limit 10) to repeat what `symbol`, `match` and `why` already say
    for h in res.get("hits") or []:
        h.pop("symbols", None)
    return res


def symbol_search(query, limit=10, include_tests=False):
    """mcp_find_symbols' ranking, each hit with `symbols`: up to SYMBOLS_PER_HIT functions the
    query matched, [{name, match: exact|partial, points}], strongest first."""
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
    q = (query or "").strip()
    if not q:
        return {"error": "Empty query."}
    q_low = q.lower()
    tokens = [t for t in _WORD_RE.findall(q) if len(t) >= 2]
    tok_low = {t.lower() for t in tokens} - _STOP
    tok_sub = set()
    for t in tokens:
        tok_sub |= _subwords(t)
    tok_sub -= _STOP

    import math
    scores = {}
    # per-file caps per evidence kind: a charting library has hundreds of `chart*` symbols in
    # one file; without a cap that file wins every query containing the word "chart"
    caps = {"symbol": 30.0, "sub": 8.0, "lit": 24.0, "litpart": 6.0, "name": 3.0, "path": 16.0}
    spent = {}
    # Evidence is recorded at full points BEFORE the cap check: the caps limit a file's score,
    # not what the hit reports. `why` used to be the first six reasons in graph order, and a
    # reason met after its kind's cap was spent was dropped -- an exact match then went
    # missing from `why` (18% of hits with one, 28 SWE-bench tasks, 2026-10-28), and with it
    # locate's "search hit" credit, which is read from these hits.
    evidence = {}   # file -> {reason: points}
    # file -> {qualname: (rank, points)} for every function the query matched, rank 2 = the
    # query named it (Class.member or exact name), 0 = sub-word overlap
    sym_ev = {}
    def bump(file, pts, reason, kind, sym=None, rank=0):
        ev = evidence.setdefault(file, {})
        ev[reason] = max(ev.get(reason, 0.0), pts)
        if sym:
            cur = sym_ev.setdefault(file, {}).get(sym)
            if cur is None or (rank, pts) > cur:
                sym_ev[file][sym] = (rank, pts)
        used = spent.setdefault(file, {}).get(kind, 0.0)
        room = caps[kind] - used
        if room <= 0:
            return
        pts = min(pts, room)
        spent[file][kind] = used + pts
        scores[file] = scores.get(file, 0.0) + pts

    _NON_PROD_DIRS = {
        "test", "tests", "testing", "__tests__", "spec",
        "_vendor", "vendor", "vendored", "third_party", "thirdparty", "_vendored", "extern",
        "doc", "docs", "example", "examples",
    }

    def _skip_non_prod(rel_path):
        if include_tests:
            return False
        parts = str(rel_path).replace("\\", "/").lower().split("/")[:-1]
        if any(p in _NON_PROD_DIRS for p in parts):
            return True
        return str(rel_path).endswith(".py") and "packages" in parts[1:]

    # document frequency of sub-words over all symbols -> rare words carry the weight
    fn_entries = [(file, fn) for file, fns in (graph.get("functions") or {}).items()
                  if not _skip_non_prod(file)
                  for fn in fns
                  if isinstance(fn, dict) and fn.get("name") and (include_tests or not fn.get("is_test"))]
    df = {}
    for _, fn in fn_entries:
        for w in _subwords(fn["name"]) | (_subwords(fn["class"]) if fn.get("class") else set()):
            df[w] = df.get(w, 0) + 1
    n_sym = max(1, len(fn_entries))
    idf = lambda w: max(0.15, 1.0 - math.log1p(df.get(w, 0)) / math.log1p(n_sym))

    # Honour `Class.member`. The query "Session.__init__" names one method, but _WORD_RE split
    # it into "session" and "__init__", and "__init__" then matched every class's constructor:
    # on requests, "Initialize self.timeout in Session.__init__" ranked models.py (five
    # unrelated __init__s) above sessions.py. Pairs are taken only when the class is real AND
    # defines that member, so `self.timeout` (self is not a class), `os.path` (not a class
    # here) and `Child.validate` (validate inherited from a base, not defined on Child) keep the
    # old behaviour. A consumed pair keeps its class name as a plain token -- the class is
    # still evidence -- and drops the member, so the member can only match through its class.
    #
    # Measured on 170 blinded tasks (requests, express, redux_toolkit), top-1 file correct:
    # 134 -> 159, 25 fixed and 0 broken.
    qual_pairs = set()
    members = {}
    for _, fn in fn_entries:
        if fn.get("class"):
            members.setdefault(fn["class"].lower(), set()).add(fn["name"].lower())
    spans = []
    for m in _QUAL_RE.finditer(q):
        cl, ml = m.group(1).lower(), m.group(2).lower()
        if cl in ("self", "cls", "this", "super") or ml not in members.get(cl, ()):
            continue
        qual_pairs.add((cl, ml))
        spans.append((m.start(), m.end(), m.group(1)))
    if spans:
        out, last = [], 0
        for s, e, keep in spans:
            out.append(q[last:s])
            out.append(keep)
            last = e
        out.append(q[last:])
        tokens = [t for t in _WORD_RE.findall("".join(out)) if len(t) >= 2]
        tok_low = {t.lower() for t in tokens} - _STOP
        tok_sub = set()
        for t in tokens:
            tok_sub |= _subwords(t)
        tok_sub -= _STOP

    class_hits = set()
    for file, fn in fn_entries:
        name = fn["name"]
        qual = f"{fn['class']}.{name}" if fn.get("class") else name
        nl = name.lower()
        if fn.get("class") and (fn["class"].lower(), nl) in qual_pairs:
            # the query named exactly this Class.member -- the strongest evidence there is
            bump(file, 10.0, f"symbol {qual}", "symbol", sym=qual, rank=2)
        elif nl in tok_low:
            # Exact name match. NOTE the damping here mostly does NOT fire: `df` is keyed by
            # sub-words, so idf("__init__") looks up a key that only exists as "init" and comes
            # back 1.0. Keying it on the whole name, so common names really are damped, was
            # measured on the same 170 tasks and made ranking WORSE -- 10 fixed, 4 broken on its
            # own, and 6 tasks lost when added on top of the Class.member fix above. Left as is
            # deliberately; do not "correct" it without re-running selftest/search_localisation.py.
            bump(file, 10.0 * max(0.25, idf(nl)), f"symbol {qual}", "symbol", sym=qual, rank=2)
        elif fn.get("class") and fn["class"].lower() in tok_low:
            # a class-name match is one piece of evidence per file, not one per method
            # (class Chart has ~100 methods; the query word "chart" must not score 100x)
            if (file, fn["class"]) not in class_hits:
                class_hits.add((file, fn["class"]))
                bump(file, 6.0 * max(0.25, idf(fn["class"].lower())), f"class {fn['class']}", "symbol")
        else:
            sw = _subwords(name) | (_subwords(fn["class"]) if fn.get("class") else set())
            ov = sw & tok_sub
            if ov and (len(ov) >= 2 or (len(sw) == 1 and idf(next(iter(ov))) > 0.6)):
                pts = sum(2.0 * idf(w) for w in ov)
                bump(file, pts, f"symbol {qual} ~ {'/'.join(sorted(ov))}", "sub", sym=qual, rank=0)
    for file, lits in (graph.get("literals") or {}).items():
        if _skip_non_prod(file):
            continue
        for lit in lits:
            ll = lit.lower()
            if len(ll) >= 6 and ll in q_low:
                bump(file, 8.0 + min(len(ll), 40) / 8.0, f"literal {lit!r}", "lit")
            elif len(q_low) >= 8 and q_low in ll:
                bump(file, 6.0, f"literal {lit!r}", "lit")
            else:
                words = {w for w in _WORD_RE.findall(ll) if len(w) >= 3} - _STOP
                ov = words & tok_low
                if len(ov) >= 2 and len(ov) >= len(words) * 0.5:
                    bump(file, 1.5 * len(ov), f"literal {lit!r} ~ {'/'.join(sorted(ov))}", "litpart")
    # a file whose NAME or explicit path/traceback suffix appears in the query
    all_prod_files = [f for f in (graph.get("functions") or {}) if not _skip_non_prod(f)]
    base_counts = {}
    for f in all_prod_files:
        b = f.rsplit("/", 1)[-1].lower()
        base_counts[b] = base_counts.get(b, 0) + 1
    for file in all_prod_files:
        fl = file.replace("\\", "/").lower()
        base = fl.rsplit("/", 1)[-1]
        for t in tok_low:
            if len(t) >= 4 and t in base:
                bump(file, 3.0, f"filename ~ {t}", "name")
        # Explicit path or 2-component suffix (e.g. "_pytest/compat.py", "requests/sessions.py")
        parts = fl.split("/")
        suffix2 = "/".join(parts[-2:]) if len(parts) >= 2 else fl
        if len(fl) >= 6 and fl in q_low:
            bump(file, 14.0, f"path {file}", "path")
        elif len(suffix2) >= 6 and suffix2 in q_low:
            bump(file, 11.0, f"path ~ {suffix2}", "path")
        elif base_counts.get(base) == 1 and len(base) >= 6 and base in q_low and base != "__init__.py":
            bump(file, 7.0, f"file {base}", "path")
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:max(1, limit)]

    def top_symbols(f):
        # Strongest first: named by the query before sub-word matches, then by points. `symbol`
        # was the first `why` entry, in graph order, so a sub-word match of another function
        # could stand in for the function the query named (35% of hits with an exact match,
        # 28 SWE-bench tasks, 2026-10-28). sorted() is stable: ties keep graph order.
        ranked_syms = sorted((sym_ev.get(f) or {}).items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
        return [{"name": qual, "match": "exact" if rank else "partial", "points": round(pts, 1)}
                for qual, (rank, pts) in ranked_syms[:SYMBOLS_PER_HIT]]

    hits = []
    for f, sc in ranked:
        ev = evidence[f]
        syms = top_symbols(f)
        hits.append({"file": f, "score": round(sc, 1),
                     "why": sorted(ev, key=lambda r: -ev[r])[:6],   # strongest six, ties in order found
                     "symbol": syms[0]["name"] if syms else "", "match": syms[0]["match"] if syms else "",
                     "symbols": syms})
    return {"query": q, "hits": hits}


@mcp.tool()
def mcp_neighbors(target: str, hops: int = 1, include_tests: bool = False, limit: int = 40) -> dict:
    """
    Functions within `hops` call-edges of the target, both directions (callers and callees),
    with the file each lives in. The one-hop neighbourhood is where a fix usually lands when
    the matched file is a UI component and the real logic sits in a helper it calls.

    Args:
        target: FUNCTION:file:name (or FUNCTION:file:Class.method).
        hops: Number of call-edges to follow (1-3).
        include_tests: Include test functions.
        limit: Maximum neighbours returned.
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
        try:
            with redirect_stdout_to_stderr():
                node = resolve_target_node(graph, target, repo_root=SERVER_STATE.get("repo_path"))
        except TargetSpecError as e:
            return {"error": str(e)}
        traversal = GraphTraversal(graph)
        traversal.include_tests = include_tests
        depth = max(1, min(int(hops or 1), 3))
        with redirect_stdout_to_stderr():
            up = traversal.find_upstream_nodes(node, max_depth=depth, include_types=["FUNCTION_CALL"])
            down = traversal.find_downstream_nodes(node, max_depth=depth, include_types=["FUNCTION_CALL"])
        out, seen = [], set()
        for direction, edges, key in (("caller", up, "from"), ("callee", down, "to")):
            for e in edges:
                n = e[key]
                if n.get("type") != "FUNCTION" or not n.get("file"):
                    continue
                k = (n["file"], n.get("function"), n.get("class"))
                if k in seen:
                    continue
                seen.add(k)
                out.append({"file": n["file"], "function": n.get("function"), "class": n.get("class"),
                            "relation": direction, "depth": e.get("depth")})
        out.sort(key=lambda x: (x["depth"] or 0, x["relation"], x["file"]))
        return {"target": node, "hops": depth, "neighbors": out[:limit]}


def file_dependents(graph, rel, hops=2):
    """Files that import `rel`, directly or through re-exporting packages / barrels, up to
    `hops` import steps. -> {file: depth}."""
    rel = rel.replace("\\", "/")
    importers = {}
    for f, imps in (graph.get("imports") or {}).items():
        for imp in imps:
            if imp.get("file"):
                importers.setdefault(imp["file"], set()).add(f)
    # a package __init__ / barrel that re-exports names from rel also "imports" it
    for f, entry in (graph.get("reexports") or {}).items():
        for src in (entry.get("star") or []):
            if isinstance(src, str):
                importers.setdefault(src, set()).add(f)
        for _, v in (entry.get("names") or {}).items():
            if isinstance(v, (list, tuple)) and v and isinstance(v[0], str):
                importers.setdefault(v[0], set()).add(f)
    out, frontier = {}, {rel}
    for depth in range(1, max(1, hops) + 1):
        nxt = set()
        for f in frontier:
            for g in importers.get(f, ()):
                if g != rel and g not in out:
                    out[g] = depth
                    nxt.add(g)
        frontier = nxt
        if not frontier:
            break
    return out


@mcp.tool()
def mcp_file_dependents(file_path: str, hops: int = 2, limit: int = 50) -> dict:
    """
    Who depends on a FILE: the files that import it (directly, or through a package
    __init__ / barrel that re-exports it), split into production and test files. The
    blast radius for a change that is not inside any function -- a module-level
    constant, a regex, a table, a default -- where call edges have nothing to say.

    Args:
        file_path: Repo-relative path of the changed file.
        hops: Import steps to follow (1 = direct importers; 2 also their importers).
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
        rel = file_path.replace("\\", "/")
        known = any(rel in (graph.get(sec) or {}) for sec in ("functions", "imports", "calls", "literals")) or             any(imp.get("file") == rel for imps in (graph.get("imports") or {}).values() for imp in imps)
        if not known:
            return {"error": f"{rel} is not in the graph (unknown file, or not an indexed source file)."}
        deps = file_dependents(graph, rel, hops=max(1, min(int(hops or 2), 4)))
        test_files = {f for f, fns in (graph.get("functions") or {}).items() if any(isinstance(x, dict) and x.get("is_test") for x in fns)}
        prod = sorted((f for f in deps if f not in test_files), key=lambda f: (deps[f], f))
        tests = sorted((f for f in deps if f in test_files), key=lambda f: (deps[f], f))
        return {"file": rel, "hops": hops,
                "dependents": [{"file": f, "depth": deps[f]} for f in prod[:limit]],
                "tests": [{"file": f, "depth": deps[f]} for f in tests[:limit]],
                "total_dependents": len(prod), "total_tests": len(tests)}


@mcp.tool()
def mcp_tests_for(target: str, hops: int = 2, limit: int = 30) -> dict:
    """
    Test functions that (transitively, up to `hops`) call the target -- the tests a change
    to it must keep passing, and the place to read the expected behaviour from.

    Args:
        target: FUNCTION:file:name (or FUNCTION:file:Class.method).
        hops: Call-edges to follow upstream (1-6).
    """
    with SERVER_STATE["lock"]:
        graph = SERVER_STATE.get("graph")
        if not graph:
            return {"error": "Graph is not built yet. Please call mcp_build_graph(repo_path) first."}
        try:
            with redirect_stdout_to_stderr():
                node = resolve_target_node(graph, target, repo_root=SERVER_STATE.get("repo_path"))
        except TargetSpecError as e:
            return {"error": str(e)}
        traversal = GraphTraversal(graph)
        traversal.include_tests = True
        with redirect_stdout_to_stderr():
            # up to 6: a test reaching the code through a custom matcher / helper closure sits
            # 5 hops away (test -> matcher -> compare -> marked -> Lexer.lex -> inlineTokens)
            up = traversal.find_upstream_nodes(node, max_depth=max(1, min(int(hops or 2), 6)), include_types=["FUNCTION_CALL"])
        test_files = {f for f, fns in (graph.get("functions") or {}).items() if any(isinstance(x, dict) and x.get("is_test") for x in fns)}
        out, seen = [], set()
        for e in up:
            n = e["from"]
            if n.get("file") in test_files and (n.get("file"), n.get("function")) not in seen:
                seen.add((n.get("file"), n.get("function")))
                out.append({"file": n["file"], "function": n.get("function"), "depth": e.get("depth")})
        result = {"target": node, "tests": out[:limit], "level": "function"}
        if not out and node.get("file"):
            # no call chain reaches a test function (dynamic dispatch, fixtures the graph
            # cannot type, ...): fall back to the test FILES that import the target's file,
            # directly or through re-exporting packages. Labelled so consumers know it is
            # coarser than a call chain.
            deps = file_dependents(graph, node["file"], hops=2)
            files = sorted((f for f in deps if f in test_files), key=lambda f: (deps[f], f))
            result["level"] = "file"
            result["test_files"] = [{"file": f, "depth": deps[f], "via": "import"} for f in files[:limit]]
            result["note"] = ("No test function reaches this symbol through resolved call edges; "
                              "test_files lists test files that import its module (file-level, coarser).")
        return result


def _repo_for_tool(repo_path=""):
    if repo_path:
        return repo_path
    with SERVER_STATE["lock"]:
        repo = SERVER_STATE.get("repo_path")
    return repo or os.environ.get("MCP_REPO_PATH", "").strip()


@mcp.tool()
def mcp_context_pack(issue: str = "", targets: str = "", repo_path: str = "", max_chars: int = 24000) -> str:
    """
    Everything needed to write a fix, in one answer: for each function that needs the change, its
    exact source, the lines where callers use it, what it depends on (callee signatures, class chain,
    where each self.<attr> is set), other functions repeating its code, and existing tests that
    exercise it. Python, JavaScript, TypeScript and Java.

    Args:
        issue: the bug report / task. The engine's locate picks the functions (needs a model key).
        targets: OR the functions to start from, comma-separated: "file.py::func, pkg/mod.py::Class.method"
                 (no model needed).
        repo_path: the repository (default: the one already indexed, or MCP_REPO_PATH).
        max_chars: size cap of the answer.
    """
    try:
        from api import context_pack as _cp
    except ImportError:  # run as a script from src/api
        import context_pack as _cp
    repo = _repo_for_tool(repo_path)
    if not repo:
        return "error: pass repo_path (or set MCP_REPO_PATH)"
    with redirect_stdout_to_stderr():
        text, info = _cp.build_pack(sys.modules[__name__], repo, issue=issue,
                                    targets=[t for t in (targets or "").split(",") if t.strip()] or None,
                                    budget_chars=max_chars)
    return text or "error: " + str(info.get("error"))


@mcp.tool()
def mcp_check_change(diff: str = "", run_tests: bool = True, test_command: str = "", repo_path: str = "") -> str:
    """
    Blast radius of a change, after editing: the functions it changed, who calls them, the existing
    tests that reach them, copies of the changed code left untouched -- and the result of running
    ONLY those tests (and, if any fail, the same tests on a clean checkout of HEAD, so failures that
    were already there are not blamed on the change). Python, JavaScript, TypeScript and Java.

    Args:
        diff: a unified diff; default = the working tree's change against HEAD (git diff HEAD).
        run_tests: run the selected test files (default true).
        test_command: how to run tests, with {files} for the test file paths ({classes} for Java
                      class names); default: the project's own runner -- pytest, vitest / jest / mocha /
                      node --test (from package.json), Maven / Gradle -- or MCP_TEST_COMMAND.
        repo_path: the repository (default: the one already indexed, or MCP_REPO_PATH).
    """
    try:
        from api import context_pack as _cp
    except ImportError:  # run as a script from src/api
        import context_pack as _cp
    repo = _repo_for_tool(repo_path)
    if not repo:
        return "error: pass repo_path (or set MCP_REPO_PATH)"
    with redirect_stdout_to_stderr():
        res = _cp.check_change(sys.modules[__name__], repo, diff or None, run=run_tests,
                               test_command=test_command or None)
    return _cp.format_check(res)


@mcp.tool()
def get_pr_blast_radius(
    repo_path: str = "",
    base_ref: str = "HEAD",
    head_ref: str = "WORKING",
    run_tests: bool = False,
    max_depth: int = 3,
) -> dict:
    """
    Structured CI PR blast-radius report: changed symbols, multi-hop upstream callers,
    untouched same_pattern clones, taint/impact flows, impacted tests/routes, and verdict.

    Args:
        repo_path: Repository path (defaults to indexed repo or MCP_REPO_PATH).
        base_ref: Base git ref or SHA (default: HEAD).
        head_ref: Head git ref, SHA, or WORKING (default: WORKING).
        run_tests: Whether to execute differential base-vs-head targeted tests.
        max_depth: Maximum upstream caller hop depth (default: 3).
    """
    repo = _repo_for_tool(repo_path)
    if not repo:
        return {"error": "pass repo_path (or set MCP_REPO_PATH)"}
    from blast_radius.analyzer import BlastRadiusAnalyzer
    from blast_radius.diff_runner import run_differential_tests
    from blast_radius.models import load_policy

    policy = load_policy(Path(repo) / "blast_radius_policy.yaml")
    policy.max_caller_depth = max_depth
    analyzer = BlastRadiusAnalyzer(policy=policy, srv=sys.modules[__name__])
    with redirect_stdout_to_stderr():
        report = analyzer.analyze(repo=repo, base_ref=base_ref, head_ref=head_ref)
        if run_tests:
            report = run_differential_tests(report, analyzer=analyzer)
    return report.to_dict()


# Internal benchmark/session telemetry tools stay off the MCP surface unless opted in
# with MCP_TELEMETRY_TOOLS=1 (the Python functions remain importable directly).
if os.environ.get("MCP_TELEMETRY_TOOLS", "").strip().lower() in ("1", "true", "yes", "on"):
    for _t_fn in (telemetry_start, telemetry_snapshot, telemetry_end, compare_runs,
                  v9_analyze_current_session, v9_analyze_session):
        mcp.add_tool(_t_fn)


# MCP_SURFACE=lean: six tools with short descriptions and plain-text, size-capped answers for
# agents (see api/lean_surface.py for the measurements). Only what MCP clients see changes; the
# functions above are untouched for in-process callers.
if os.environ.get("MCP_SURFACE", "").strip().lower() == "lean":
    try:
        from api import lean_surface as _lean_surface
    except ImportError:  # run as a script from src/api
        import lean_surface as _lean_surface
    _lean_surface.install(mcp, sys.modules[__name__])


def _hold_lock(fn):
    @functools.wraps(fn)
    def call(*args, **kwargs):
        with SERVER_STATE["lock"]:
            return fn(*args, **kwargs)
    return call


# Each MCP tool call runs under SERVER_STATE["lock"]. Many tools took the graph under the lock
# and read it after letting go; that was safe only while nothing changed the live graph. The
# watch=True watcher now updates it in place, so a reader must keep the lock for the whole call
# or it can see half an update. In-process callers (bench, tests) are not wrapped and never
# run a watcher.
for _tool in mcp._tool_manager.list_tools():
    _tool.fn = _hold_lock(_tool.fn)

if __name__ == "__main__":
    # Start the FastMCP server (default stdio transport)
    import sys
    print("mcp server started...", file=sys.stderr)
    mcp.run()
