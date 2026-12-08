"""watch=True over real stdio, as an agent runs the server: every line the server writes to
stdout must be a JSON-RPC message, and functions added after the build must be found.

Added 2026-10-28. The watcher printed to stdout (a change banner, the whole graph), which
corrupted the session on a ~400-function repo: a later tool call never got a parseable answer
and timed out. The server runs unbuffered here so a stray print shows up at once; under a real
client it sits in the buffer until a large one pushes it into the middle of a response.
PYTHONIOENCODING / PYTHONUTF8 are cleared so stdout has the encoding a plain client gives it
(cp1252 on Windows, where the old banner's emoji raised inside the watcher on every tick).
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SERVER = ROOT / "src" / "api" / "mcp_server.py"


class StdioServer:
    def __init__(self, cwd):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONIOENCODING", "PYTHONUTF8", "MCP_SURFACE", "MCP_REPO_PATH")}
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen([sys.executable, str(SERVER)], cwd=cwd, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        self.lines = queue.Queue()
        self.bad = []          # stdout lines that are not JSON-RPC messages
        self.stderr = []
        self._id = 0
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                    raise ValueError
            except ValueError:
                self.bad.append(line[:200])
                continue
            self.lines.put(msg)

    def _read_stderr(self):
        for raw in self.proc.stderr:   # drained, or a full pipe would block the server
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def _send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(self, method, params, timeout=60):
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = self.lines.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == self._id:
                return msg
        raise AssertionError(f"no answer to {method} in {timeout}s; stray stdout: {self.bad[:5]}; "
                             f"stderr tail: {self.stderr[-10:]}")

    def call(self, tool, **args):
        msg = self.request("tools/call", {"name": tool, "arguments": args})
        assert "result" in msg, msg
        return "".join(c.get("text", "") for c in msg["result"].get("content", []))

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.proc.stderr.close()


def _make_repo(root, n_files=50, per_file=8):
    """~400 functions in Python and TypeScript, the size where the old watcher broke stdio."""
    for i in range(n_files):
        if i % 2:
            body = "".join(f"def mod{i}_fn{j}(x):\n    return mod{i}_fn{(j + 1) % per_file}(x) if x else {j}\n\n"
                           for j in range(per_file))
            Path(root, f"pkg/mod{i}.py").write_text(body, encoding="utf-8")
        else:
            body = "".join(f"export function mod{i}Fn{j}(x: number): number {{ return x ? mod{i}Fn{(j + 1) % per_file}(x - 1) : {j}; }}\n"
                           for j in range(per_file))
            Path(root, f"web/mod{i}.ts").write_text(body, encoding="utf-8")


class TestWatchOverStdio(unittest.TestCase):

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.repo, "pkg"))
        os.makedirs(os.path.join(self.repo, "web"))
        _make_repo(self.repo)
        self.server = StdioServer(cwd=str(ROOT))

    def tearDown(self):
        self.server.close()
        shutil.rmtree(self.repo, ignore_errors=True)

    def _found(self, name, timeout=20):
        """mcp_find_symbols names `name` as a hit's symbol, matched exactly (the answer echoes
        the query, so the text alone proves nothing). Polled: the watcher ticks once a second."""
        deadline = time.time() + timeout
        while True:
            hits = json.loads(self.server.call("mcp_find_symbols", query=name, limit=5)).get("hits") or []
            if any(h.get("symbol") == name and h.get("match") == "exact" for h in hits):
                return True
            if time.time() > deadline:
                return False
            time.sleep(0.5)

    def test_watch_keeps_stdout_clean_and_finds_new_functions(self):
        s = self.server
        init = s.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "watch-test", "version": "0"}})
        self.assertIn("result", init)
        s._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        out = s.call("mcp_build_graph", repo_path=self.repo, force_rebuild=True, watch=True)
        self.assertIn("Functions: 400", out)
        time.sleep(2.5)  # past the watcher's first scan

        with open(os.path.join(self.repo, "pkg", "mod1.py"), "a", encoding="utf-8") as f:
            f.write("def watched_python_addition(x):\n    return mod1_fn0(x)\n")
        self.assertTrue(self._found("watched_python_addition"))

        with open(os.path.join(self.repo, "web", "mod0.ts"), "a", encoding="utf-8") as f:
            f.write("export function watchedTsAddition(x: number): number { return mod0Fn0(x); }\n")
        self.assertTrue(self._found("watchedTsAddition"))

        # a second edit to the same file, and a call while the watcher may be mid-update
        with open(os.path.join(self.repo, "pkg", "mod1.py"), "a", encoding="utf-8") as f:
            f.write("def second_python_addition(x):\n    return watched_python_addition(x)\n")
        self.assertTrue(self._found("second_python_addition"))

        time.sleep(1.5)  # let any late watcher output arrive before checking
        self.assertEqual(s.bad, [], "non-JSON-RPC lines on stdout")
        self.assertIsNone(s.proc.poll(), "server exited")
        self.assertFalse(any("Traceback" in l for l in s.stderr), "\n".join(s.stderr[-30:]))


if __name__ == "__main__":
    unittest.main()
