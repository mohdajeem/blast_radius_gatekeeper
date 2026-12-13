"""Phase 7 tests: Flaky-test retry (FLAKY_WARN), merge_group, shallow-clone recovery, and Marketplace hygiene."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.diff_runner import ensure_base_ref_available, run_differential_tests
from blast_radius.models import BlastRadiusPolicy
from blast_radius.reporters import render_github_annotations, render_junit_xml, render_pr_markdown


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_flaky_retry_downgrades_new_regression_to_flaky_warn(tmp_path: Path):
    repo = tmp_path / "flaky_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    marker = tmp_path / "flaky_marker.txt"

    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "calc.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        textwrap.dedent(f"""\
        from pathlib import Path
        from src.calc import double

        def test_flaky_once():
            assert double(3) == 6
            m = Path(r"{marker}")
            # Fail only on first run after marker is armed by WORKING edit
            if m.exists() and m.read_text(encoding="utf-8") == "armed":
                m.write_text("retried", encoding="utf-8")
                assert False, "transient flake"
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    # Arm the flaky failure on WORKING and make a benign edit to src/calc.py
    marker.write_text("armed", encoding="utf-8")
    (repo / "src" / "calc.py").write_text("def double(x):\n    return x + x\n", encoding="utf-8")

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    test_cmd = f'"{sys.executable}" -m pytest -q -p no:cacheprovider -rfE {{files}}'
    report = run_differential_tests(
        report,
        analyzer=analyzer,
        test_command=test_cmd,
        timeout=60,
        retry_regressions=1,
    )

    outcomes = {r.test_id.split("::")[-1]: r.outcome for r in report.diff_test_results}
    assert outcomes["test_flaky_once"] == "FLAKY_WARN"
    assert report.verdict == "WARN"
    assert report.metrics["flaky_warnings"] == 1
    assert report.metrics["new_regressions"] == 0

    md = render_pr_markdown(report, pr_id=99)
    assert "Flaky Warnings" in md
    assert "FLAKY_WARN" in md or "passed on retry" in md

    xml_root = ET.fromstring(render_junit_xml(report))
    assert xml_root.attrib["failures"] == "0"
    assert xml_root.attrib["skipped"] == "1"

    ann = render_github_annotations(report)
    assert "::warning file=tests/test_calc.py,line=1::FLAKY_WARN" in ann


def test_committed_head_retry_keeps_real_regression_as_new_regression(tmp_path: Path):
    repo = tmp_path / "wt_retry_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "calc.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "from src.calc import double\n\ndef test_double():\n    assert double(3) == 6\n",
        encoding="utf-8",
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "calc.py").write_text("def double(x):\n    return x * 99\n", encoding="utf-8")
    _git(repo, "add", "src/calc.py")
    _git(repo, "commit", "-m", "break")
    head_sha = _git(repo, "rev-parse", "HEAD")

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref=base_sha, head_ref=head_sha)
    test_cmd = f'"{sys.executable}" -m pytest -q -p no:cacheprovider -rfE {{files}}'
    report = run_differential_tests(
        report,
        analyzer=analyzer,
        test_command=test_cmd,
        timeout=60,
        retry_regressions=1,
    )
    outcomes = {r.test_id.split("::")[-1]: r.outcome for r in report.diff_test_results}
    assert outcomes["test_double"] == "NEW_REGRESSION"
    assert report.verdict == "BLOCK"


def test_shallow_clone_recovery_and_actionable_error(tmp_path: Path):
    origin = tmp_path / "origin_repo"
    origin.mkdir()
    (origin / "app.py").write_text("V = 1\n", encoding="utf-8")
    _git(origin, "init")
    _git(origin, "config", "user.email", "ci@example.com")
    _git(origin, "config", "user.name", "CI Bot")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "c1")
    base_sha = _git(origin, "rev-parse", "HEAD")

    (origin / "app.py").write_text("V = 2\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "c2")

    shallow = tmp_path / "shallow_clone"
    subprocess.run(
        ["git", "clone", "--depth=1", origin.as_uri(), str(shallow)],
        check=True,
        capture_output=True,
        text=True,
    )

    # Confirm base_sha is initially missing in shallow clone, then recovered
    ok, err = ensure_base_ref_available(str(shallow), base_sha, head_ref="HEAD")
    assert ok is True, err
    assert err == ""

    # Confirm offline / nonexistent ref gives actionable fetch-depth: 0 error
    ok_bad, err_bad = ensure_base_ref_available(str(shallow), "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef", head_ref="HEAD")
    assert ok_bad is False
    assert "fetch-depth: 0" in err_bad


def test_merge_group_and_marketplace_hygiene():
    root = Path(__file__).resolve().parents[2]

    wf = (root / ".github" / "workflows" / "blast-radius-gate.yml").read_text(encoding="utf-8")
    assert "merge_group:" in wf
    assert "github.event.merge_group.base_sha" in wf
    assert "github.event.merge_group.head_sha" in wf
    assert "if: always() && github.event_name == 'pull_request'" in wf

    action = (root / "action.yml").read_text(encoding="utf-8")
    assert "branding:" in action
    assert "icon:" in action
    assert "color:" in action
    assert "retry-regressions:" in action

    assert (root / "LICENSE").is_file()
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "pallets/flask" in readme
    assert "92.6%" in readme
    assert "merge_group" in readme
