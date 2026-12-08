import logging
import os
import time
import threading
from pathlib import Path
from incremental_runtime.change_detector import source_files

log = logging.getLogger(__name__)


class GraphWatcher:
    """
    Background poller for watch=True: when files the graph indexes are added, changed or
    deleted, it calls on_change(changed_files) from its own thread. Taking the server lock and
    updating the live graph is the callback's job (mcp_server routes it through the same
    incremental update mcp_build_graph uses).

    Changed 2026-10-28: it used to run its own update through IncrementalGraphManager, which
    printed to stdout (the MCP channel -- a large graph dump there corrupted the agent's
    session), updated a copy instead of the graph the tools read, and watched only
    .py/.js/.jsx. Logs now go through `logging` (stderr under the MCP server).
    """
    def __init__(self, project_root, on_change, interval=1.0):
        self.project_root = Path(project_root).resolve()
        self.on_change = on_change
        self.interval = interval
        self.running = False
        self.thread = None
        self.file_mtimes = {}

    def scan_files(self):
        """Maps each indexable file's relative path to (mtime_ns, size)."""
        current = {}
        for rel_path, abs_path in source_files(str(self.project_root)):
            try:
                st = os.stat(abs_path)
            except OSError:
                continue
            current[rel_path] = (st.st_mtime_ns, st.st_size)
        return current

    def start(self):
        """Starts the background watcher thread."""
        if self.running:
            return
        self.running = True
        self.file_mtimes = self.scan_files()
        self.thread = threading.Thread(target=self._watch_loop, daemon=True, name="graph-watcher")
        self.thread.start()

    def stop(self, wait=True):
        """Stops the background watcher thread. wait=False when the caller holds a lock the
        callback may be waiting for: the thread then ends after its current iteration."""
        self.running = False
        if wait and self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2.0)

    def poll(self):
        """One scan; calls on_change when anything changed. Returns the changed paths."""
        current = self.scan_files()
        changed = sorted(p for p in current.keys() | self.file_mtimes.keys()
                         if current.get(p) != self.file_mtimes.get(p))
        # Recorded before the callback runs, and kept even if it fails: the update compares
        # file hashes against the graph in memory, so a change a failed update missed is
        # picked up by the next one -- while retrying here would repeat a failure every tick.
        self.file_mtimes = current
        if changed:
            self.on_change(changed)
        return changed

    def _watch_loop(self):
        while self.running:
            time.sleep(self.interval)
            if not self.running:
                break
            try:
                self.poll()
            except Exception:
                log.exception("[Watcher] error during scan or update")
