"""Phase 8 tests: .coverage SQLite fusion, dependency invalidation, zero-test risk signals, GitLab CI, and export-contracts."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.cli import main as cli_main
from blast_radius.cochange import find_missing_cochange_partners
from blast_radius.coverage_fusion import map_coverage_to_tests
from blast_radius.diff_runner import select_test_slice
from blast_radius.models import BlastRadiusPolicy, BlastRadiusReport


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_coverage_fusion_line_bits_and_arc_and_missing_noop(tmp_path: Path):
    repo = tmp_path / "cov_repo"
    repo.mkdir()
    # O(1) no-op when .coverage is absent
    assert map_coverage_to_tests(str(repo), {"src/app.py": [10]}) == []

    cov_db = repo / ".coverage"
    conn = sqlite3.connect(cov_db)
    conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
    conn.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
    conn.execute("CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)")
    conn.execute("CREATE TABLE arc (file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER)")

    abs_app = str((repo / "src" / "app.py").resolve())
    abs_util = str((repo / "src" / "util.py").resolve())
    conn.execute("INSERT INTO file VALUES (1, ?)", (abs_app,))
    conn.execute("INSERT INTO file VALUES (2, ?)", (abs_util,))
    conn.execute("INSERT INTO context VALUES (1, 'tests/test_app.py::test_line_hit|run')")
    conn.execute("INSERT INTO context VALUES (2, 'tests/test_util.py::test_arc_hit|run')")

    # Line 10 => byte 1, bit 2 (0b00000100 = 4)
    numbits = bytes([0, 1 << (10 - 8)])
    conn.execute("INSERT INTO line_bits VALUES (1, 1, ?)", (numbits,))
    conn.execute("INSERT INTO arc VALUES (2, 2, 20, 21)")
    conn.commit()
    conn.close()

    targets = map_coverage_to_tests(str(repo), {"src/app.py": [10], "src/util.py": [21]})
    nodeids = {t.nodeid for t in targets}
    assert "tests/test_app.py::test_line_hit" in nodeids
    assert "tests/test_util.py::test_arc_hit" in nodeids
    assert all(t.observed and t.reason == "coverage_sqlite" for t in targets)


def test_dependency_invalidation_smoke_and_full_suite(tmp_path: Path):
    repo = tmp_path / "inv_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_smoke.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "test_extra.py").write_text("def test_ok2():\n    assert True\n", encoding="utf-8")

    rep_smoke = BlastRadiusReport(
        repo=str(repo),
        base_ref="HEAD",
        head_ref="WORKING",
        changed_files=["requirements.txt"],
    )
    pol_smoke = BlastRadiusPolicy(invalidation_mode="smoke", smoke_test_paths=["tests/test_smoke.py"])
    sel_smoke = select_test_slice(rep_smoke, policy=pol_smoke)
    assert sel_smoke == ["tests/test_smoke.py"]
    assert rep_smoke.metrics["invalidation_triggered"] is True

    rep_full = BlastRadiusReport(
        repo=str(repo),
        base_ref="HEAD",
        head_ref="WORKING",
        changed_files=["Dockerfile"],
    )
    pol_full = BlastRadiusPolicy(invalidation_mode="full_suite")
    sel_full = select_test_slice(rep_full, policy=pol_full)
    assert set(sel_full) == {"tests/test_smoke.py", "tests/test_extra.py"}


def test_zero_test_signals_untested_cochange_and_signature_break(tmp_path: Path):
    repo = tmp_path / "sig_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "models.py").write_text("MODEL_VER = 1\n", encoding="utf-8")
    (repo / "src" / "serializers.py").write_text("SER_VER = 1\n", encoding="utf-8")
    (repo / "src" / "pricing.py").write_text("def discount(amount, member):\n    return amount\n", encoding="utf-8")
    (repo / "src" / "checkout.py").write_text(
        "from src.pricing import discount\n\ndef total(x):\n    return discount(x, True)\n",
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    # 3 co-change commits between models.py and serializers.py
    for i in range(2, 5):
        (repo / "src" / "models.py").write_text(f"MODEL_VER = {i}\n", encoding="utf-8")
        (repo / "src" / "serializers.py").write_text(f"SER_VER = {i}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"sync {i}")

    # 1 bulk commit touching >20 files (must be skipped by cochange.py)
    for j in range(25):
        (repo / f"bulk_{j}.txt").write_text("bulk\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "bulk formatting")

    # Modify models.py WITHOUT serializers.py AND break discount signature without updating checkout.py
    (repo / "src" / "models.py").write_text("MODEL_VER = 99\n", encoding="utf-8")
    (repo / "src" / "pricing.py").write_text(
        "def discount(amount, member, coupon):\n    return amount\n",
        encoding="utf-8",
    )

    co_alerts = find_missing_cochange_partners(str(repo), ["src/models.py"])
    assert any(a.partner_file == "src/serializers.py" for a in co_alerts)

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    assert report.verdict in ("WARN", "BLOCK")
    assert report.risk_score >= 70.0
    assert any("discount" in sb.function for sb in report.signature_breaks)
    assert any("discount" in sym for sym in report.untested_symbols)
    assert any(a.partner_file == "src/serializers.py" for a in report.cochange_alerts)


def test_gitlab_ci_and_export_contracts(tmp_path: Path):
    root = Path(__file__).resolve().parents[2]
    gitlab_yml = (root / ".gitlab-ci.yml").read_text(encoding="utf-8")
    assert "${CI_MERGE_REQUEST_DIFF_BASE_SHA:-$CI_COMMIT_BEFORE_SHA}" in gitlab_yml
    assert "junit: blast-radius-junit.xml" in gitlab_yml

    repo = tmp_path / "contract_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "pub.py").write_text(
        textwrap.dedent("""\
        def public_api(user_id, active=True):
            return user_id

        def _private_helper():
            return 1
        """),
        encoding="utf-8",
    )
    out_json = tmp_path / "contracts.json"
    rc = cli_main(["export-contracts", "--repo", str(repo), "--out", str(out_json)])
    assert rc == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    syms = {c["symbol"] for c in data["contracts"]}
    assert "public_api" in syms
    assert "_private_helper" not in syms
    assert len(data["contract_fingerprint"]) == 64
