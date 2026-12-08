"""watch=True through the server's own setup: edits must reach SERVER_STATE["graph"], the graph
every tool reads.

Rewritten 2026-10-28. The old test built its own GraphBuilder, wrote latest.json itself and
checked the watcher's private builder, so it passed while the server's watcher never updated
the live graph (the first change only created latest.json, later ones updated a copy, and
.ts/.java edits were not watched at all). test_watch_stdio.py covers the same over real stdio.
"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

root_path = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(root_path))
sys.path.insert(0, str(root_path / "src"))
sys.path.insert(0, str(root_path / "src" / "api"))

import mcp_server as srv
from incremental_runtime.graph_watcher import GraphWatcher


def _names(rel):
    with srv.SERVER_STATE["lock"]:
        entries = (srv.SERVER_STATE.get("graph") or {}).get("functions", {}).get(rel, [])
        return {e.get("name") if isinstance(e, dict) else e for e in entries}


def _wait_for(rel, name, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if name in _names(rel):
            return True
        time.sleep(0.1)
    return False


class TestServerWatch(unittest.TestCase):

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self._write("app.py", "def original():\n    return 1\n")
        self._write("util.ts", "export function tsOriginal() { return 1; }\n")
        self._write("Main.java", "class Main {\n  int javaOriginal() { return 1; }\n}\n")

    def tearDown(self):
        if srv.SERVER_STATE.get("watcher"):
            srv.SERVER_STATE["watcher"].stop()
            srv.SERVER_STATE["watcher"] = None
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write(self, rel, text, mode="w"):
        with open(os.path.join(self.repo, rel), mode, encoding="utf-8") as f:
            f.write(text)

    def test_edits_reach_the_live_graph(self):
        srv.mcp_build_graph(self.repo, force_rebuild=True, watch=True)
        watcher = srv.SERVER_STATE["watcher"]
        watcher.interval = 0.2
        time.sleep(1.2)  # let a scan pass before the first edit, so it is seen as a change

        # the FIRST change must land too (it used to be spent creating latest.json)
        self._write("app.py", "def added_one():\n    return 2\n", mode="a")
        self.assertTrue(_wait_for("app.py", "added_one"), _names("app.py"))
        self._write("app.py", "def added_two():\n    return 3\n", mode="a")
        self.assertTrue(_wait_for("app.py", "added_two"), _names("app.py"))
        self.assertIn("original", _names("app.py"))

        # every indexed language is watched, not only .py/.js/.jsx
        self._write("util.ts", "export function tsAdded() { return 2; }\n", mode="a")
        self.assertTrue(_wait_for("util.ts", "tsAdded"), _names("util.ts"))
        self._write("Main.java", "class Other {\n  int javaAdded() { return 2; }\n}\n", mode="a")
        self.assertTrue(_wait_for("Main.java", "javaAdded"), _names("Main.java"))

        # a new file, then its deletion
        self._write("extra.py", "def brand_new():\n    return 4\n")
        self.assertTrue(_wait_for("extra.py", "brand_new"))
        os.remove(os.path.join(self.repo, "extra.py"))
        deadline = time.time() + 15
        while time.time() < deadline and _names("extra.py"):
            time.sleep(0.1)
        self.assertEqual(_names("extra.py"), set())

        # the update went to the server's graph, not to a side file
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".semantic_cache", "latest.json")))
        self.assertIs(srv.SERVER_STATE["watcher"], watcher)

    def test_replaced_watcher_leaves_the_graph_alone(self):
        srv.mcp_build_graph(self.repo, force_rebuild=True, watch=True)
        old = srv.SERVER_STATE["watcher"]
        srv.mcp_build_graph(self.repo, watch=False)
        self.assertIsNone(srv.SERVER_STATE["watcher"])
        # a stale watcher that still fires (it was stopped without waiting) must not update
        self._write("app.py", "def from_stale_watcher():\n    return 5\n", mode="a")
        old.on_change(["app.py"])
        self.assertNotIn("from_stale_watcher", _names("app.py"))


class TestGraphWatcherPoll(unittest.TestCase):

    def test_reports_added_changed_and_deleted_files(self):
        repo = tempfile.mkdtemp()
        try:
            for rel in ("a.py", "b.go", "c.txt"):
                Path(repo, rel).write_text("x\n", encoding="utf-8")
            seen = []
            w = GraphWatcher(repo, on_change=seen.append)
            w.file_mtimes = w.scan_files()
            self.assertEqual(sorted(w.file_mtimes), ["a.py", "b.go"])  # .txt is not indexed
            Path(repo, "a.py").write_text("x = 1\n", encoding="utf-8")  # size changes too
            Path(repo, "new.rs").write_text("fn f() {}\n", encoding="utf-8")
            os.remove(os.path.join(repo, "b.go"))
            self.assertEqual(w.poll(), ["a.py", "b.go", "new.rs"])
            self.assertEqual(seen, [["a.py", "b.go", "new.rs"]])
            self.assertEqual(w.poll(), [])
            self.assertEqual(len(seen), 1)
        finally:
            shutil.rmtree(repo, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
