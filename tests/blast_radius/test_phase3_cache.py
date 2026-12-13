"""Phase 3 tests: CI cache keys, incremental cache warming, and noise/false-positive controls."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.cache_manager import (
    collapse_transitive_callers,
    compute_cache_key,
    deduplicate_and_filter_clones,
    incremental_update_for_diff,
    warm_cache,
)
from blast_radius.models import CallerImpact, CloneAlert


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_cache_key_and_warm_incremental(tmp_path: Path):
    repo = tmp_path / "cached_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    key, restore = compute_cache_key(str(repo), base_ref="HEAD", runner_os="Linux")
    assert key.startswith("linux-runner-graph-v1-")
    assert restore == ["linux-runner-graph-v1-main-", "linux-runner-graph-v1-"]

    meta = warm_cache(str(repo), base_ref="HEAD")
    assert (repo / ".semantic_cache" / "ci_cache_meta.json").is_file()
    assert meta["cache_key"]

    # Modify file and run incremental update
    (repo / "src" / "app.py").write_text("def hello():\n    return 2\n", encoding="utf-8")
    inc = incremental_update_for_diff(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert inc["elapsed_seconds"] < 5.0
    assert inc["functions_indexed"] >= 1


def test_noise_controls_deduplicate_clones_and_callers():
    clones = [
        CloneAlert(file="a.py", symbol="f1", line=10, of_symbol="x", confidence_score=0.2),
        CloneAlert(file="b.py", symbol="f2", line=20, of_symbol="x", confidence_score=0.6),
        CloneAlert(file="b.py", symbol="f2", line=20, of_symbol="x", confidence_score=0.8),
    ]
    filtered = deduplicate_and_filter_clones(clones, min_confidence=0.45)
    assert len(filtered) == 1
    assert filtered[0].confidence_score == 0.8

    callers = [
        CallerImpact(file="c.py", symbol="caller", hop_depth=2, observed=False),
        CallerImpact(file="c.py", symbol="caller", hop_depth=1, observed=True),
    ]
    collapsed = collapse_transitive_callers(callers)
    assert len(collapsed) == 1
    assert collapsed[0].hop_depth == 1
    assert collapsed[0].observed is True
