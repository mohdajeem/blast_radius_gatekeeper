"""Incremental cache manager and noise/false-positive controls for CI runners."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from api import mcp_server as default_srv
from blast_radius.models import CallerImpact, CloneAlert


def _resolve_git_sha(repo: str, ref: str = "HEAD") -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--short=12", ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "nogit"


def compute_cache_key(
    repo: str,
    base_ref: str = "HEAD",
    runner_os: Optional[str] = None,
    version: str = "v1",
    default_branch: str = "main",
) -> Tuple[str, List[str]]:
    """Return (primary_key, restore_keys) compatible with actions/cache, with default-branch fallback for forks."""
    os_name = (runner_os or platform.system()).strip().lower()
    sha = _resolve_git_sha(repo, base_ref)
    prefix = f"{os_name}-runner-graph-{version}-"
    branch_prefix = f"{prefix}{default_branch}-"
    return f"{prefix}{sha}", [branch_prefix, prefix]


def warm_cache(
    repo: str,
    base_ref: str = "HEAD",
    force_rebuild: bool = False,
    srv: Any = None,
) -> Dict[str, Any]:
    """Build or incrementally update .semantic_cache for `repo` and write CI cache metadata."""
    t0 = time.perf_counter()
    server = srv or default_srv
    repo_abs = str(Path(repo).resolve())
    res = server.mcp_build_graph(repo_path=repo_abs, force_rebuild=force_rebuild)
    key, restore_keys = compute_cache_key(repo_abs, base_ref=base_ref)
    meta_path = Path(repo_abs) / ".semantic_cache" / "ci_cache_meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "cache_key": key,
        "restore_keys": restore_keys,
        "base_ref": base_ref,
        "base_sha": _resolve_git_sha(repo_abs, base_ref),
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
        "build_result": res if isinstance(res, dict) else {"status": str(res)},
    }
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    return meta


def incremental_update_for_diff(
    repo: str,
    base_ref: str = "HEAD",
    head_ref: str = "WORKING",
    srv: Any = None,
) -> Dict[str, Any]:
    """Incrementally update .semantic_cache for files touched in base..head."""
    from api import context_pack

    t0 = time.perf_counter()
    server = srv or default_srv
    repo_abs = str(Path(repo).resolve())
    note = context_pack.ensure_graph(server, repo_abs)
    graph, _ = context_pack._state(server)
    return {
        "repo": repo_abs,
        "mode": note or "incremental",
        "base_ref": base_ref,
        "head_ref": head_ref,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
        "functions_indexed": sum(len(v) for v in ((graph or {}).get("functions") or {}).values()),
    }


def deduplicate_and_filter_clones(
    clones: List[CloneAlert],
    min_confidence: float = 0.45,
    max_alerts: int = 15,
) -> List[CloneAlert]:
    """Filter low-confidence boilerplate clones and deduplicate by (file, symbol)."""
    best: Dict[tuple[str, str], CloneAlert] = {}
    for c in clones:
        if c.confidence_score < min_confidence:
            continue
        k = (c.file, c.symbol)
        if k not in best or c.confidence_score > best[k].confidence_score:
            best[k] = c
    return sorted(best.values(), key=lambda x: x.sort_key())[:max_alerts]


def collapse_transitive_callers(
    callers: List[CallerImpact],
    max_callers: int = 50,
) -> List[CallerImpact]:
    """Collapse redundant caller paths keeping shortest hop depth and observed edges."""
    best: Dict[tuple[str, str], CallerImpact] = {}
    for c in callers:
        k = (c.file, c.symbol)
        prev = best.get(k)
        if prev is None:
            best[k] = c
        elif c.hop_depth < prev.hop_depth or (c.hop_depth == prev.hop_depth and c.observed and not prev.observed):
            best[k] = c
    return sorted(best.values(), key=lambda x: x.sort_key())[:max_callers]
