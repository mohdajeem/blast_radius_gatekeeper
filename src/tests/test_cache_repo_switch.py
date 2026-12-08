#!/usr/bin/env python3
"""
CACHED LOADS ACROSS REPOS. One process builds graphs for several repos in turn (the MCP
server, a benchmark loop); a later force_rebuild=False load of an earlier repo must return
that repo's full graph -- never an empty one. Seen 2026-10-17 on spring-petclinic: the
previous repo's in-memory graph was taken for the "live" graph of the Java repo, every file
of the other repo looked deleted, the "incremental update" emptied the graph and wrote it
over the Java repo's snapshot, and every later load served "Functions: 0".

Cases: repo switch (Java -> JS -> Python -> Java, cached), the on-disk snapshot survives,
a cold start over an empty snapshot rebuilds instead of serving it, a Java edit is seen as
a change, and a cache built with test indexing off is not served with it on.

Run:  python tests/test_cache_repo_switch.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  -- {str(detail)[:400]}" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def make_repos(base):
    java, js, py = base / "javarepo", base / "jsrepo", base / "pyrepo"
    write(java, "src/main/java/a/Owner.java",
          "package a;\npublic class Owner {\n  public String name() { return helper(); }\n  String helper() { return \"x\"; }\n}\n")
    write(java, "src/main/java/a/OwnerController.java",
          "package a;\npublic class OwnerController {\n  public String show(Owner o) { return o.name(); }\n}\n")
    write(java, "src/test/java/a/OwnerTests.java",
          "package a;\npublic class OwnerTests {\n  void testName() { new Owner().name(); }\n}\n")
    write(js, "lib/a.js", "function f() { return g(); }\nfunction g() { return 1; }\nmodule.exports = { f, g };\n")
    write(py, "pkg/m.py", "def a():\n    return b()\n\n\ndef b():\n    return 1\n")
    write(py, "tests/test_m.py", "from pkg.m import a\n\n\ndef test_a():\n    assert a() == 1\n")
    return java, js, py


def main():
    os.environ["SEMANTIC_INDEX_TESTS"] = "1"
    from api import mcp_server as srv
    from incremental_runtime.snapshot_manager import SnapshotManager

    base = Path(tempfile.mkdtemp(prefix="cache_switch_"))
    java, js, py = make_repos(base)
    q = io.StringIO()

    def build(repo, force=False, **kw):
        with contextlib.redirect_stdout(q), contextlib.redirect_stderr(q):
            return srv.mcp_build_graph(str(repo), force_rebuild=force, watch=False, **kw)

    def nfuncs(g=None):
        g = srv.SERVER_STATE["graph"] if g is None else g
        return sum(len(v) for v in (g or {}).get("functions", {}).values())

    def on_disk(repo):
        SnapshotManager(str(repo / ".semantic_cache")).wait()
        with open(repo / ".semantic_cache" / "graph.json", encoding="utf-8") as fh:
            return nfuncs(json.load(fh))

    def cold():
        SnapshotManager(str(base)).wait()
        for k in ("graph", "builder", "hashes", "repo_path", "cache_dir", "trace_stamp"):
            srv.SERVER_STATE[k] = None

    try:
        # ---- 1. build three repos in turn, then come back to the first without force_rebuild
        full = {}
        for repo in (java, js, py):
            build(repo, force=True)
            full[repo.name] = nfuncs()
        check("fixture graphs are non-empty", all(full.values()), full)
        msg = build(java)
        check("Java repo after switching: full graph, not the previous repo's",
              nfuncs() == full["javarepo"], (nfuncs(), full["javarepo"], msg))
        check("Java repo after switching: served from cache (nothing changed)",
              msg.startswith("Successfully loaded cached graph"), msg[:120])
        check("Java snapshot on disk not overwritten", on_disk(java) == full["javarepo"], on_disk(java))
        msg = build(java)
        check("second cached load of the Java repo still full", nfuncs() == full["javarepo"], msg)
        # and the switch back the other way, to a repo whose graph is not the last one built
        build(js)
        check("JS repo after switching back: full graph", nfuncs() == full["jsrepo"], nfuncs())
        check("Python snapshot untouched by the switches", on_disk(py) == full["pyrepo"], on_disk(py))

        # ---- 2. cache_subdir: same repo, other cache dir -> not the in-memory graph of the default one
        build(java)
        msg = build(java, cache_subdir="v2")
        check("other cache_subdir of the same repo builds its own graph",
              msg.startswith("Successfully compiled") and nfuncs() == full["javarepo"], msg[:120])

        # ---- 3. an empty snapshot (from any cause) is never served for a repo with source files
        cold()
        snap = java / ".semantic_cache" / "graph.json"
        g = json.loads(snap.read_text(encoding="utf-8"))
        g["functions"] = {}
        g["execution_edges"] = []
        snap.write_text(json.dumps(g), encoding="utf-8")
        msg = build(java)
        check("cold start over an empty snapshot rebuilds", nfuncs() == full["javarepo"], msg)
        check("... and does not claim it was loaded from cache",
              not msg.startswith("Successfully loaded cached graph"), msg[:120])
        check("... and the snapshot on disk is repaired", on_disk(java) == full["javarepo"], on_disk(java))
        # the same in a warm process: the in-memory graph itself is empty
        build(java)
        srv.SERVER_STATE["graph"]["functions"] = {}
        msg = build(java)
        check("warm load of an empty in-memory graph rebuilds", nfuncs() == full["javarepo"], msg)

        # ---- 4. a Java edit is a change (the hash walk used to cover only JS/TS/Python)
        cold()
        build(java)
        write(java, "src/main/java/a/Vet.java", "package a;\npublic class Vet {\n  public int id() { return 1; }\n}\n")
        msg = build(java)
        inc = nfuncs()
        build(java, force=True)
        check("added Java file is detected and indexed (== full rebuild)",
              "incrementally" in msg.lower() and inc == nfuncs() > full["javarepo"], (inc, nfuncs(), msg[:160]))
        os.remove(java / "src/main/java/a/Vet.java")
        msg = build(java)
        check("deleted Java file is detected and dropped",
              "incrementally" in msg.lower() and nfuncs() == full["javarepo"], (nfuncs(), msg[:160]))

        # ---- 5. graph settings are part of the cache key: built with Python tests off,
        # a load with them on must not serve the graph without its test partition
        os.environ["SEMANTIC_INDEX_TESTS"] = "0"
        build(py, force=True)
        no_tests = nfuncs()
        cold()
        os.environ["SEMANTIC_INDEX_TESTS"] = "1"
        msg = build(py)
        has_test = any(isinstance(x, dict) and x.get("is_test")
                       for v in srv.SERVER_STATE["graph"]["functions"].values() for x in v)
        check("cache built with test indexing off is rebuilt when it is on",
              has_test and nfuncs() > no_tests, (no_tests, nfuncs(), msg[:120]))
    finally:
        os.environ["SEMANTIC_INDEX_TESTS"] = "1"
        SnapshotManager(str(base)).wait()
        shutil.rmtree(base, ignore_errors=True)

    if fails:
        print(f"{len(fails)} FAILED: {fails}")
        sys.exit(1)
    print("ALL CACHE REPO-SWITCH TESTS PASSED")


if __name__ == "__main__":
    main()
