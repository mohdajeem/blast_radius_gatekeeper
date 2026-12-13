"""Phase 6 improvements tests: PR comment upsert, packaging, AST module/class diffs, timeout, and JS node --test."""

from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from blast_radius.analyzer import BlastRadiusAnalyzer
from blast_radius.cli import main as cli_main
from blast_radius.diff_runner import run_differential_tests
from blast_radius.models import BlastRadiusPolicy


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_packaging_workflow_and_action_wiring():
    root = Path(__file__).resolve().parents[2]

    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'blast-radius = "blast_radius.cli:main"' in pyproject

    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "pip install --no-cache-dir" in dockerfile
    assert 'ENTRYPOINT ["blast-radius"]' in dockerfile

    workflow = (root / ".github" / "workflows" / "blast-radius-gate.yml").read_text(encoding="utf-8")
    assert "actions/github-script@v9" in workflow
    assert "if: always() && github.event_name == 'pull_request'" in workflow
    assert "github.paginate(github.rest.issues.listComments" in workflow
    assert "comment.user?.login === 'github-actions[bot]'" in workflow

    action = (root / "action.yml").read_text(encoding="utf-8")
    assert "test-command:" in action
    assert "timeout:" in action
    assert "policy:" in action


def test_module_constant_and_class_attribute_ast_extraction(tmp_path: Path):
    repo = tmp_path / "mod_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "config.py").write_text(
        textwrap.dedent("""\
        TAX_RATE = 0.05

        class Settings:
            MAX_RETRIES: int = 3
        """),
        encoding="utf-8",
    )
    (repo / "tests" / "test_config.py").write_text(
        "from src.config import TAX_RATE\n\ndef test_tax():\n    assert TAX_RATE > 0\n",
        encoding="utf-8",
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    (repo / "src" / "config.py").write_text(
        textwrap.dedent("""\
        TAX_RATE = 0.08

        class Settings:
            MAX_RETRIES: int = 5
        """),
        encoding="utf-8",
    )

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    sym_names = {s.name for s in report.changed_symbols}
    assert "TAX_RATE" in sym_names
    assert "Settings.MAX_RETRIES" in sym_names


def test_cli_accepts_timeout_flag(tmp_path: Path):
    repo = tmp_path / "cli_to"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    (repo / "src" / "a.py").write_text("X = 2\n", encoding="utf-8")

    rc = cli_main(["check", "--repo", str(repo), "--timeout", "60", "--format", "json"])
    assert rc == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_differential_runner_with_node_test(tmp_path: Path):
    repo = tmp_path / "js_app"
    (repo / "src").mkdir(parents=True)
    (repo / "test").mkdir(parents=True)
    (repo / "package.json").write_text(
        '{"name": "js_app", "type": "module", "scripts": {"test": "node --test"}}\n',
        encoding="utf-8",
    )
    (repo / "src" / "pricing.js").write_text(
        textwrap.dedent("""\
        export function discount(amount, member) {
          const rate = member ? 0.1 : 0.0;
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )
    (repo / "test" / "pricing.test.js").write_text(
        textwrap.dedent("""\
        import { test } from 'node:test';
        import assert from 'node:assert';
        import { discount } from '../src/pricing.js';

        test('member discount', () => {
          assert.strictEqual(discount(100, true), 90);
        });
        """),
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")

    # Break discount in working tree
    (repo / "src" / "pricing.js").write_text(
        textwrap.dedent("""\
        export function discount(amount, member) {
          const rate = member ? 0.5 : 0.0;
          return Math.round((amount - amount * rate) * 100) / 100;
        }
        """),
        encoding="utf-8",
    )

    analyzer = BlastRadiusAnalyzer(policy=BlastRadiusPolicy())
    report = analyzer.analyze(str(repo), base_ref="HEAD", head_ref="WORKING")
    report = run_differential_tests(report, analyzer=analyzer, timeout=30)
    assert any(r.outcome == "NEW_REGRESSION" for r in report.diff_test_results)
    assert report.verdict == "BLOCK"
