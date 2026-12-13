"""Phase 1 tests: Blast-radius domain models, policy loading, and diff-to-impact analyzer."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.models import BlastRadiusPolicy, load_policy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _create_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_app"
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pricing.py").write_text(
        textwrap.dedent("""\
        def discount(amount, member):
            rate = 0.1 if member else 0.0
            reduced = amount - amount * rate
            reduced = max(reduced, 0.0)
            return round(reduced, 2)
        """),
        encoding="utf-8",
    )
    (repo / "src" / "legacy.py").write_text(
        textwrap.dedent("""\
        def old_discount(amount, member):
            rate = 0.1 if member else 0.0
            reduced = amount - amount * rate
            reduced = max(reduced, 0.0)
            return round(reduced, 2)
        """),
        encoding="utf-8",
    )
    (repo / "src" / "checkout.py").write_text(
        textwrap.dedent("""\
        from src.pricing import discount

        def total(items, member=False):
            subtotal = sum(items)
            return discount(subtotal, member)
        """),
        encoding="utf-8",
    )
    (repo / "src" / "api" / "orders.py").write_text(
        textwrap.dedent("""\
        from src.checkout import total

        def create_order(items):
            return total(items, member=True)
        """),
        encoding="utf-8",
    )
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_checkout.py").write_text(
        textwrap.dedent("""\
        from src.checkout import total

        def test_total_member():
            assert total([50, 50], member=True) == 90.0
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")

    # Modify pricing.discount in working tree
    (repo / "src" / "pricing.py").write_text(
        textwrap.dedent("""\
        def discount(amount, member):
            rate = 0.2 if member else 0.0
            reduced = amount - amount * rate
            reduced = max(reduced, 0.0)
            return round(reduced, 2)
        """),
        encoding="utf-8",
    )
    return repo


def test_load_policy_from_repo_yaml():
    root = Path(__file__).resolve().parents[2]
    policy = load_policy(root / "blast_radius_policy.yaml")
    assert policy.max_caller_depth == 3
    assert "src/api/" in policy.critical_paths
    assert policy.thresholds["block_on_new_regression"] is True


def test_analyzer_detects_callers_clones_and_tests(tmp_path: Path):
    repo = _create_sample_repo(tmp_path)
    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy(max_caller_depth=3))
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")

    assert "src/pricing.py" in report.changed_files
    assert any(s.name == "discount" for s in report.changed_symbols)

    caller_names = {c.symbol for c in report.upstream_callers}
    assert "total" in caller_names
    assert "create_order" in caller_names

    hop_by_sym = {c.symbol: c.hop_depth for c in report.upstream_callers}
    assert hop_by_sym["total"] == 1
    assert hop_by_sym["create_order"] == 2

    clone_syms = {c.symbol for c in report.untouched_clones}
    assert "old_discount" in clone_syms

    test_files = {t.file for t in report.impacted_tests}
    assert "tests/test_checkout.py" in test_files

    assert report.verdict in ("WARN", "BLOCK")
    assert len(report.fingerprint) == 64

    # Determinism check: running again produces identical fingerprint
    report2 = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert report.fingerprint == report2.fingerprint
