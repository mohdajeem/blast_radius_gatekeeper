"""Phase 6: CI performance, incremental cache latency, memory, and test-reduction benchmarks."""

from __future__ import annotations

import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.cache_manager import incremental_update_for_diff, warm_cache
from blast_radius.diff_runner import select_test_slice
from blast_radius.models import BlastRadiusPolicy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _create_multi_module_repo(tmp_path: Path, num_modules: int = 40) -> Path:
    repo = tmp_path / "perf_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")

    for i in range(num_modules):
        if i == 0:
            code = "def fn_0(x):\n    return x + 1\n"
        else:
            code = f"from src.mod_{i - 1} import fn_{i - 1}\n\ndef fn_{i}(x):\n    return fn_{i - 1}(x) + 1\n"
        (repo / "src" / f"mod_{i}.py").write_text(code, encoding="utf-8")
        tcode = f"from src.mod_{i} import fn_{i}\n\ndef test_mod_{i}():\n    assert fn_{i}(1) >= 1\n"
        (repo / "tests" / f"test_mod_{i}.py").write_text(tcode, encoding="utf-8")

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def test_ci_cold_vs_incremental_latency_memory_and_test_reduction(tmp_path: Path):
    repo = _create_multi_module_repo(tmp_path, num_modules=40)

    tracemalloc.start()
    t0 = time.perf_counter()
    warm_meta = warm_cache(str(repo), base_ref="HEAD", force_rebuild=True)
    cold_s = time.perf_counter() - t0

    # Modify a leaf module (mod_38 -> mod_39) so only a small slice of tests is impacted
    (repo / "src" / "mod_38.py").write_text(
        "from src.mod_37 import fn_37\n\ndef fn_38(x):\n    return fn_37(x) + 2\n",
        encoding="utf-8",
    )

    t1 = time.perf_counter()
    inc_meta = incremental_update_for_diff(str(repo), base_ref="HEAD", head_ref="WORKING")
    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy(max_caller_depth=3))
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    inc_s = time.perf_counter() - t1

    _cur, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    selected = select_test_slice(report, max_files=12)
    assert warm_meta["elapsed_seconds"] >= 0
    assert inc_meta["functions_indexed"] >= 40
    # Incremental PR update + blast-radius analysis must stay well under 5 seconds
    assert inc_s < 5.0, f"Incremental PR scan took {inc_s:.2f}s (cold={cold_s:.2f}s)"
    # Targeted slice must be much smaller than the 40-file suite
    assert 1 <= len(selected) <= 10
    assert peak_bytes < 256 * 1024 * 1024
