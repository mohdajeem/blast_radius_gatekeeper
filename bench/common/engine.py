"""The engine as the component evals see it: one in-process import of src/api/mcp_server.

Every eval talks to the engine through here, so a change to how the server is imported, how a
graph is built or how a tool answer is measured happens in one place.
"""
import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # token_reducer_system/
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_srv = None


def srv():
    """The mcp_server module, imported once. Tests are indexed so tests_for has something to find."""
    global _srv
    if _srv is None:
        os.environ.setdefault("SEMANTIC_INDEX_TESTS", "1")
        with contextlib.redirect_stdout(io.StringIO()):
            from api import mcp_server
        # every query_context call appends a record to the repo's tracked
        # snapshots/vibecoding_metrics.json; a measurement must not write into the repo it measures
        mcp_server.log_query_telemetry = lambda *a, **k: None
        _srv = mcp_server
    return _srv


def build(repo, cache_subdir="bench", force=True):
    """Build (or load) the graph for `repo` and make it the server's current graph."""
    s = srv()
    with contextlib.redirect_stdout(io.StringIO()):
        msg = s.mcp_build_graph(str(repo), force_rebuild=force, cache_subdir=cache_subdir)
    # the snapshot is written by a background thread; let it finish before the caller
    # deletes or re-checks-out the directory under it
    from incremental_runtime.snapshot_manager import SnapshotManager
    SnapshotManager(str(Path(repo) / ".semantic_cache" / cache_subdir)).wait()
    if not s.SERVER_STATE.get("graph"):
        raise RuntimeError(f"graph build failed for {repo}: {str(msg)[:300]}")
    return s.SERVER_STATE["graph"]


def graph():
    return srv().SERVER_STATE.get("graph") or {}


def function_entries(include_tests=False):
    """(file, entry) for every symbol the graph indexed, test functions optional."""
    for f, entries in (graph().get("functions") or {}).items():
        for e in entries:
            if not isinstance(e, dict) or not e.get("name"):
                continue
            if e.get("is_test") and not include_tests:
                continue
            yield f, e


def qualname(entry):
    return f"{entry['class']}.{entry['name']}" if entry.get("class") else entry["name"]


def target_spec(file, entry):
    return f"FUNCTION:{file}:{qualname(entry)}"


def test_function_count():
    return sum(1 for _, e in function_entries(include_tests=True) if e.get("is_test"))


# ----------------------------------------------------------------------------- MCP surfaces

def full_mcp():
    """The server's own FastMCP instance: the surface a client gets without MCP_SURFACE=lean."""
    return srv().mcp


def lean_mcp():
    """A separate FastMCP carrying the lean tools, bound to the same graph. Built fresh so the
    full surface on srv().mcp is left intact for the next measurement."""
    from mcp.server.fastmcp import FastMCP
    try:
        from api import lean_surface
    except ImportError:
        import lean_surface
    m = FastMCP("bench-lean")
    lean_surface.install(m, srv())
    return m


def tool_schema_chars(mcp):
    """Characters of the tool list as a client receives it: re-sent with every model call."""
    tools = asyncio.run(mcp.list_tools())
    per_tool = {}
    for t in tools:
        d = t.model_dump(by_alias=True, exclude_none=True)
        per_tool[t.name] = len(json.dumps(d, separators=(",", ":"), ensure_ascii=False))
    return per_tool


def call_tool_text(mcp, name, args):
    """What the agent reads back from one tool call: the text content blocks, concatenated."""
    with contextlib.redirect_stdout(io.StringIO()):
        res = asyncio.run(mcp.call_tool(name, args))
    if isinstance(res, tuple):          # newer FastMCP: (content blocks, structured output)
        res = res[0]
    parts = []
    for block in res or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
    return "\n".join(parts)


# ----------------------------------------------------------------------------- fingerprint

def fingerprint():
    """What produced a result: engine commit, uncommitted changes, every MCP_* setting."""
    def git(*args):
        try:
            return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                                  timeout=30).stdout.strip()
        except Exception:  # noqa: BLE001
            return ""
    status = git("status", "--porcelain", "--untracked-files=no", "--", "src")
    fp = {
        "git_sha": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "src_dirty": bool(status),
        "env": {k: v for k, v in sorted(os.environ.items()) if k.startswith("MCP_")},
    }
    try:
        fp["engine_fingerprint"] = srv().engine_fingerprint()
    except Exception:  # noqa: BLE001
        pass
    return fp
