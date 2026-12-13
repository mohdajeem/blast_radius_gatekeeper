"""Phase 10 tests: Indirect caller test discovery and unmapped_change_mode (smoke, full_suite, warn_only, block)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.diff_runner import run_differential_tests, select_test_slice
from blast_radius.models import BlastRadiusPolicy
from blast_radius.reporters import render_github_annotations, render_pr_markdown


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_indirect_caller_test_discovery_without_direct_test_file(tmp_path: Path):
    repo = tmp_path / "indirect_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pricing.py").write_text("def discount(x):\n    return x * 0.9\n", encoding="utf-8")
    (repo / "src" / "checkout.py").write_text(
        "from src.pricing import discount\n\ndef total(x):\n    return discount(x)\n",
        encoding="utf-8",
    )
    # Note: NO tests/test_pricing.py exists -- only tests/test_checkout.py
    (repo / "tests" / "test_checkout.py").write_text(
        "from src.checkout import total\n\ndef test_total():\n    assert total(10) == 9.0\n",
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    (repo / "src" / "pricing.py").write_text("def discount(x):\n    return x * 0.8\n", encoding="utf-8")

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert report.untested_symbols == []
    assert any(t.file == "tests/test_checkout.py" for t in report.impacted_tests)


def _make_unmapped_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "unmapped_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "orphan.py").write_text("def orphan_fn(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    (repo / "src" / "orphan.py").write_text("def orphan_fn(x):\n    return x + 2\n", encoding="utf-8")
    return repo


def test_unmapped_change_modes_and_invalidation_precedence(tmp_path: Path):
    repo = _make_unmapped_repo(tmp_path)
    test_cmd = f'"{sys.executable}" -m pytest -q -p no:cacheprovider -rfE {{files}}'

    # 1. smoke (default)
    pol_smoke = BlastRadiusPolicy(unmapped_change_mode="smoke", smoke_test_paths=["tests/test_a.py"])
    an_smoke = BlastRadiusAnalyzer(policy=pol_smoke)
    rep_smoke = run_differential_tests(
        an_smoke.analyze(str(repo), base_ref="HEAD", head_ref="WORKING"),
        analyzer=an_smoke,
        test_command=test_cmd,
    )
    assert rep_smoke.verdict == "WARN"
    assert rep_smoke.metrics["unmapped_fallback_triggered"] is True
    assert any(t.reason == "unmapped_code_smoke_fallback" for t in rep_smoke.impacted_tests)
    md_smoke = render_pr_markdown(rep_smoke)
    assert "Fallback executed" in md_smoke

    # 2. full_suite
    pol_full = BlastRadiusPolicy(unmapped_change_mode="full_suite")
    an_full = BlastRadiusAnalyzer(policy=pol_full)
    rep_full = an_full.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    sel_full = select_test_slice(rep_full, policy=pol_full)
    assert set(sel_full) == {"tests/test_a.py", "tests/test_b.py"}
    assert any(t.reason == "unmapped_code_full_suite" for t in rep_full.impacted_tests)

    # 3. warn_only
    pol_warn = BlastRadiusPolicy(unmapped_change_mode="warn_only")
    an_warn = BlastRadiusAnalyzer(policy=pol_warn)
    rep_warn = run_differential_tests(
        an_warn.analyze(str(repo), base_ref="HEAD", head_ref="WORKING"),
        analyzer=an_warn,
        test_command=test_cmd,
    )
    assert rep_warn.verdict == "WARN"
    assert rep_warn.metrics["targeted_test_files"] == 0
    assert "unmapped_change_mode=warn_only" in rep_warn.metrics["unmapped_test_skip_reason"]
    assert "0 tests executed" in render_pr_markdown(rep_warn)

    # 4. block
    pol_block = BlastRadiusPolicy(unmapped_change_mode="block")
    an_block = BlastRadiusAnalyzer(policy=pol_block)
    rep_block = run_differential_tests(
        an_block.analyze(str(repo), base_ref="HEAD", head_ref="WORKING"),
        analyzer=an_block,
        test_command=test_cmd,
    )
    assert rep_block.verdict == "BLOCK"
    assert rep_block.metrics["targeted_test_files"] == 0
    ann_block = render_github_annotations(rep_block)
    assert "::error file=src/orphan.py" in ann_block

    # 5. invalidation_patterns takes precedence over unmapped_change_mode="warn_only"
    (repo / "requirements.txt").write_text("pytest>=8.0\n", encoding="utf-8")
    _git(repo, "add", "requirements.txt")
    pol_inv = BlastRadiusPolicy(invalidation_mode="full_suite", unmapped_change_mode="warn_only")
    an_inv = BlastRadiusAnalyzer(policy=pol_inv)
    rep_inv = an_inv.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    sel_inv = select_test_slice(rep_inv, policy=pol_inv)
    assert set(sel_inv) == {"tests/test_a.py", "tests/test_b.py"}
    assert rep_inv.metrics["invalidation_triggered"] is True
