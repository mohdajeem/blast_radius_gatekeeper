"""SEMANTIC_INDEX_DOCS (2026-10-26): docs/ stays out of the graph by default, joins it when the switch is on, and the
switch is part of the cache stamp (a graph built without docs/ is stale for a run that wants them)."""
import contextlib
import io
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "button.js").write_text("export function Button(props) { return props.label; }\n")
    (tmp_path / "docs" / "pages").mkdir(parents=True)
    (tmp_path / "docs" / "pages" / "ButtonDemo.js").write_text("export default function ButtonDemo() { return 1; }\n")
    return tmp_path


def _files(root):
    from build_graph import build_graph
    with contextlib.redirect_stdout(io.StringIO()):
        graph = build_graph(str(root))
    return {str(f).replace("\\", "/") for f, entries in graph["functions"].items() if entries}


def test_docs_skipped_by_default(repo, monkeypatch):
    monkeypatch.delenv("SEMANTIC_INDEX_DOCS", raising=False)
    files = _files(repo)
    assert any(f.endswith("src/button.js") for f in files)
    assert not any("docs/" in f for f in files)


def test_docs_indexed_when_on(repo, monkeypatch):
    monkeypatch.setenv("SEMANTIC_INDEX_DOCS", "1")
    files = _files(repo)
    assert any(f.endswith("docs/pages/ButtonDemo.js") for f in files)
    assert any(f.endswith("src/button.js") for f in files)


def test_switch_is_in_the_cache_stamp(monkeypatch):
    from api import mcp_server as srv
    monkeypatch.delenv("SEMANTIC_INDEX_DOCS", raising=False)
    off = srv._graph_settings()
    monkeypatch.setenv("SEMANTIC_INDEX_DOCS", "1")
    on = srv._graph_settings()
    assert off != on and "docs=on" in on and "docs" not in off


def test_change_detector_walk_agrees(repo, monkeypatch):
    """The change detector walks the same folders as the build, or an incremental update would drop docs/ files."""
    from language_config import ignore_dirs, IGNORE_DIRS
    monkeypatch.delenv("SEMANTIC_INDEX_DOCS", raising=False)
    assert ignore_dirs() == IGNORE_DIRS
    monkeypatch.setenv("SEMANTIC_INDEX_DOCS", "1")
    assert "docs" not in ignore_dirs() and "node_modules" in ignore_dirs()
