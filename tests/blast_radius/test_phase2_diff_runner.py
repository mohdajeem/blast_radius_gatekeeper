"""Phase 2 tests: Differential base-vs-head test runner and dynamic trace fusion."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.diff_runner import record_and_merge_trace, run_differential_tests
from blast_radius.models import BlastRadiusPolicy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _create_diff_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "diff_app"
    (repo / "shop").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "pyproject.toml").write_text("[project]\nname = 'diff_app'\n", encoding="utf-8")
    (repo / "shop" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "shop" / "pricing.py").write_text(
        textwrap.dedent("""\
        def discount(amount, member):
            rate = 0.1 if member else 0.0
            return round(amount - amount * rate, 2)
        """),
        encoding="utf-8",
    )
    (repo / "shop" / "legacy.py").write_text(
        textwrap.dedent("""\
        def old_discount(amount):
            return amount
        """),
        encoding="utf-8",
    )
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_pricing.py").write_text(
        textwrap.dedent("""\
        from shop.pricing import discount

        def test_member_discount():
            assert discount(100, True) == 90.0

        def test_pre_existing_broken():
            assert 1 == 2
        """),
        encoding="utf-8",
    )
    (repo / "tests" / "test_unrelated.py").write_text(
        textwrap.dedent("""\
        from shop.legacy import old_discount

        def test_old():
            assert old_discount(5) == 5
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    # Introduce a regression in shop/pricing.py
    (repo / "shop" / "pricing.py").write_text(
        textwrap.dedent("""\
        def discount(amount, member):
            rate = 0.5 if member else 0.0
            return round(amount - amount * rate, 2)
        """),
        encoding="utf-8",
    )
    return repo


def test_differential_runner_separates_new_regression_from_pre_existing(tmp_path: Path):
    repo = _create_diff_repo(tmp_path)
    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    test_cmd = f'"{sys.executable}" -m pytest -q -p no:cacheprovider -rfE {{files}}'
    report = run_differential_tests(report, analyzer=analyzer, test_command=test_cmd)

    outcomes = {r.test_id.split("::")[-1]: r.outcome for r in report.diff_test_results}
    assert outcomes["test_member_discount"] == "NEW_REGRESSION"
    assert outcomes["test_pre_existing_broken"] == "PRE_EXISTING_FAILURE"
    assert report.verdict == "BLOCK"
    assert report.metrics["targeted_test_files"] == 1
    assert report.metrics["total_suite_test_files"] == 2
    assert report.metrics["test_reduction_pct"] == 50.0


def test_dynamic_trace_recording_and_merge(tmp_path: Path):
    repo = _create_diff_repo(tmp_path)
    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    from api import context_pack

    graph, _ = context_pack._state(analyzer.srv)
    summary = record_and_merge_trace(str(repo), graph, ["tests/test_unrelated.py"])
    assert summary is not None
    assert "_trace" in graph


def test_config_schema_change_triggers_smoke_fallback(tmp_path: Path):
    from blast_radius.diff_runner import select_test_slice
    from blast_radius.models import BlastRadiusReport, TestTarget

    repo = _create_diff_repo(tmp_path)
    policy = BlastRadiusPolicy(smoke_test_paths=["tests/test_unrelated.py"])
    report = BlastRadiusReport(
        repo=str(repo),
        base_ref="HEAD",
        head_ref="WORKING",
        changed_files=["migrations/001_init.sql"],
        impacted_tests=[TestTarget(nodeid="tests/test_pricing.py", file="tests/test_pricing.py")],
    )
    slice_files = select_test_slice(report, policy=policy)
    assert "tests/test_pricing.py" in slice_files
    assert "tests/test_unrelated.py" in slice_files


def test_discover_skips_examples_and_flags_head_run_unusable(tmp_path: Path):
    from blast_radius.diff_runner import _discover_all_test_files

    repo = _create_diff_repo(tmp_path)
    (repo / "examples" / "demo" / "tests").mkdir(parents=True)
    (repo / "examples" / "demo" / "tests" / "test_demo.py").write_text(
        "import nonexistent_pkg_xyz\ndef test_demo():\n    assert True\n",
        encoding="utf-8",
    )
    discovered = _discover_all_test_files(str(repo))
    assert "examples/demo/tests/test_demo.py" not in discovered
    assert "tests/test_pricing.py" in discovered

    # Force a command-level error (exit != 0 with failed == [])
    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    bad_cmd = f'"{sys.executable}" -c "import sys; sys.exit(2)"'
    report = run_differential_tests(report, analyzer=analyzer, test_command=bad_cmd)
    assert report.metrics.get("head_run_unusable") is True
    assert report.verdict in ("WARN", "BLOCK")
    assert any("collection/setup error" in r for r in report.verdict_reasons)
