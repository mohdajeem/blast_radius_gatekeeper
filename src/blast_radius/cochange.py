"""Deterministic git co-change partner detector (cached per HEAD SHA in .semantic_cache)."""

from __future__ import annotations

import json
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Set

from blast_radius.models import CoChangeAlert


def _head_sha(repo: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "HEAD"],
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


def _build_cochange_index(repo: str, max_commits: int = 200, max_files_per_commit: int = 20) -> Dict[str, object]:
    """Scan recent non-merge commits, skipping bulk commits (>20 files)."""
    file_counts: Counter[str] = Counter()
    pair_counts: Dict[str, Counter[str]] = defaultdict(Counter)

    try:
        proc = subprocess.run(
            ["git", "-C", repo, "log", "--no-merges", f"-n{max_commits}", "--name-only", "--pretty=format:---"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        if proc.returncode != 0:
            return {"head_sha": _head_sha(repo), "file_counts": {}, "pair_counts": {}}
    except (OSError, subprocess.SubprocessError):
        return {"head_sha": _head_sha(repo), "file_counts": {}, "pair_counts": {}}

    commits: List[List[str]] = []
    cur: List[str] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip().replace("\\", "/")
        if line == "---":
            if cur:
                commits.append(sorted(set(cur)))
                cur = []
        elif line:
            cur.append(line)
    if cur:
        commits.append(sorted(set(cur)))

    for files in commits:
        if len(files) < 2 or len(files) > max_files_per_commit:
            continue
        for f in files:
            file_counts[f] += 1
        for i, f1 in enumerate(files):
            for f2 in files[i + 1 :]:
                pair_counts[f1][f2] += 1
                pair_counts[f2][f1] += 1

    return {
        "head_sha": _head_sha(repo),
        "file_counts": dict(file_counts),
        "pair_counts": {k: dict(v) for k, v in pair_counts.items()},
    }


def load_or_build_cochange_index(repo: str, max_commits: int = 200) -> Dict[str, object]:
    cache_path = Path(repo) / ".semantic_cache" / "cochange_index.json"
    cur_sha = _head_sha(repo)
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("head_sha") == cur_sha:
                return cached
        except (OSError, ValueError):
            pass
    idx = _build_cochange_index(repo, max_commits=max_commits)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(idx, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    except OSError:
        pass
    return idx


def find_missing_cochange_partners(
    repo: str,
    changed_files: List[str],
    min_count: int = 3,
    min_confidence: float = 0.6,
    max_commits: int = 200,
) -> List[CoChangeAlert]:
    """Warn when a changed file has a frequent co-change partner not modified in this diff."""
    if not changed_files:
        return []
    idx = load_or_build_cochange_index(repo, max_commits=max_commits)
    file_counts = idx.get("file_counts") or {}
    pair_counts = idx.get("pair_counts") or {}
    changed_set: Set[str] = set(changed_files)

    alerts: List[CoChangeAlert] = []
    for f in changed_files:
        total = int(file_counts.get(f, 0))
        if total < min_count:
            continue
        partners = pair_counts.get(f) or {}
        for partner, cnt in partners.items():
            if partner in changed_set or int(cnt) < min_count:
                continue
            conf = round(int(cnt) / total, 2)
            if conf >= min_confidence:
                alerts.append(
                    CoChangeAlert(
                        file=f,
                        partner_file=partner,
                        co_change_count=int(cnt),
                        confidence=conf,
                    )
                )
    return sorted(alerts, key=lambda x: x.sort_key())
