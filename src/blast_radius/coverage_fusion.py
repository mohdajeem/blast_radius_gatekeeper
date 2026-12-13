"""Multi-language coverage fusion and unified .semantic_cache/dynamic_edges.json store (stdlib only)."""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from blast_radius.models import TestTarget


def _norm_rel(path_str: str, repo_root: str) -> str:
    norm_p = os.path.normpath(str(path_str)).replace("\\", "/")
    norm_root = os.path.normpath(os.path.abspath(repo_root)).replace("\\", "/").rstrip("/")
    low_p = norm_p.lower() if os.name == "nt" else norm_p
    low_root = norm_root.lower() if os.name == "nt" else norm_root
    if low_p.startswith(low_root + "/"):
        return norm_p[len(norm_root) + 1 :]
    return norm_p.lstrip("./")


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _lang_from_ext(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext in (".js", ".jsx", ".mjs", ".cjs"):
        return "javascript"
    if ext in (".ts", ".tsx", ".mts", ".cts"):
        return "typescript"
    if ext == ".py":
        return "python"
    if ext == ".go":
        return "go"
    if ext == ".java":
        return "java"
    return "unknown"


# ==============================================================================
# 1. PYTHON SQLITE .coverage ADAPTER
# ==============================================================================


def _decode_numbits(blob: bytes) -> Set[int]:
    """Decode coverage.py numbits little-endian bitset into line numbers."""
    lines: Set[int] = set()
    for byte_idx, byte_val in enumerate(blob):
        if not byte_val:
            continue
        base = byte_idx * 8
        for bit in range(8):
            if byte_val & (1 << bit):
                lines.add(base + bit)
    return lines


def _extract_test_nodeid(ctx: str) -> str:
    if not ctx:
        return ""
    return ctx.split("|", 1)[0].strip()


def map_coverage_to_tests(
    repo: str,
    changed_lines_map: Dict[str, List[int]],
    coverage_file: str | Path | None = None,
) -> List[TestTarget]:
    """Map changed file:line numbers to test nodeIDs using a coverage.py SQLite .coverage file."""
    cov_path = Path(coverage_file) if coverage_file else (Path(repo) / ".coverage")
    if not cov_path.is_file() or not changed_lines_map:
        return []

    target_lines: Dict[str, Set[int]] = {}
    for raw_f, lines in changed_lines_map.items():
        rel_f = _norm_rel(raw_f, repo)
        target_lines.setdefault(rel_f, set()).update(int(x) for x in lines)

    targets: Dict[tuple[str, str], TestTarget] = {}
    try:
        conn = sqlite3.connect(f"file:{cov_path.resolve()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []

    try:
        cur = conn.cursor()
        tables = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "file" not in tables or "context" not in tables:
            return []

        file_id_to_rel: Dict[int, str] = {}
        for fid, fpath in cur.execute("SELECT id, path FROM file").fetchall():
            rel = _norm_rel(fpath, repo)
            if rel in target_lines:
                file_id_to_rel[int(fid)] = rel

        if not file_id_to_rel:
            return []

        ctx_map: Dict[int, str] = {}
        for cid, cname in cur.execute("SELECT id, context FROM context").fetchall():
            nodeid = _extract_test_nodeid(str(cname or ""))
            if nodeid:
                ctx_map[int(cid)] = nodeid

        placeholders = ",".join("?" for _ in file_id_to_rel)
        fids = list(file_id_to_rel.keys())

        if "line_bits" in tables:
            query = f"SELECT file_id, context_id, numbits FROM line_bits WHERE file_id IN ({placeholders})"
            for fid, cid, numbits in cur.execute(query, fids).fetchall():
                nodeid = ctx_map.get(int(cid), "")
                if not nodeid:
                    continue
                rel = file_id_to_rel[int(fid)]
                covered = _decode_numbits(bytes(numbits or b""))
                if covered & target_lines[rel]:
                    tfile = nodeid.split("::", 1)[0] if "::" in nodeid else nodeid
                    targets[(tfile, nodeid)] = TestTarget(
                        nodeid=nodeid,
                        file=tfile,
                        reason="coverage_sqlite",
                        observed=True,
                    )

        if "arc" in tables:
            query = f"SELECT file_id, context_id, fromno, tono FROM arc WHERE file_id IN ({placeholders})"
            for fid, cid, fromno, tono in cur.execute(query, fids).fetchall():
                nodeid = ctx_map.get(int(cid), "")
                if not nodeid:
                    continue
                rel = file_id_to_rel[int(fid)]
                wanted = target_lines[rel]
                if int(fromno) in wanted or int(tono) in wanted:
                    tfile = nodeid.split("::", 1)[0] if "::" in nodeid else nodeid
                    targets[(tfile, nodeid)] = TestTarget(
                        nodeid=nodeid,
                        file=tfile,
                        reason="coverage_sqlite",
                        observed=True,
                    )
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    return sorted(targets.values(), key=lambda x: x.sort_key())


# ==============================================================================
# 2. NATIVE MULTI-LANGUAGE COVERAGE ADAPTERS (V8, LCOV, GO, JACOCO)
# ==============================================================================


def _line_starts(file_bytes: bytes) -> List[int]:
    starts = [0]
    idx = 0
    while True:
        nl = file_bytes.find(b"\n", idx)
        if nl == -1:
            break
        starts.append(nl + 1)
        idx = nl + 1
    return starts


def _offset_to_line(starts: List[int], offset: int) -> int:
    return max(1, bisect.bisect_right(starts, max(0, offset)))


def parse_v8_coverage_dir(
    repo: str,
    cov_dir: str | Path,
    test_label: str = "node --test",
) -> List[Dict[str, Any]]:
    """Parse NODE_V8_COVERAGE JSON files into normalized dynamic edge records."""
    cdir = Path(cov_dir)
    if not cdir.is_dir():
        return []

    repo_abs = os.path.normpath(os.path.abspath(repo)).replace("\\", "/").rstrip("/")
    repo_low = repo_abs.lower() if os.name == "nt" else repo_abs

    by_file_lines: Dict[str, Set[int]] = {}
    by_file_syms: Dict[str, Set[str]] = {}

    for json_file in sorted(cdir.glob("*.json")):
        try:
            payload = json.loads(json_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for entry in payload.get("result") or []:
            url = str(entry.get("url") or "")
            if not url.startswith("file://"):
                continue
            local_path = urllib.request.url2pathname(urllib.parse.urlparse(url).path)
            norm_path = os.path.normpath(local_path).replace("\\", "/")
            low_path = norm_path.lower() if os.name == "nt" else norm_path
            if not low_path.startswith(repo_low + "/"):
                continue
            rel = norm_path[len(repo_abs) + 1 :]
            if "/node_modules/" in f"/{rel}/" or rel.startswith("node_modules/"):
                continue

            src_path = Path(repo) / rel
            if not src_path.is_file():
                continue
            try:
                starts = _line_starts(src_path.read_bytes())
            except OSError:
                continue

            for fn in entry.get("functions") or []:
                fn_name = str(fn.get("functionName") or "").strip()
                for rg in fn.get("ranges") or []:
                    if int(rg.get("count") or 0) <= 0:
                        continue
                    s_line = _offset_to_line(starts, int(rg.get("startOffset") or 0))
                    e_line = _offset_to_line(starts, max(0, int(rg.get("endOffset") or 1) - 1))
                    # Skip top-level module wrapper spanning the whole file if it's anonymous
                    if fn_name == "" and s_line == 1 and e_line >= len(starts):
                        continue
                    by_file_lines.setdefault(rel, set()).update(range(s_line, e_line + 1))
                    if fn_name:
                        by_file_syms.setdefault(rel, set()).add(fn_name)

    edges: List[Dict[str, Any]] = []
    for rel in sorted(by_file_lines):
        fhash = _file_sha256(Path(repo) / rel)
        edges.append(
            {
                "source_file": rel,
                "lines": sorted(by_file_lines[rel]),
                "symbols": sorted(by_file_syms.get(rel) or []),
                "test": test_label,
                "lang": _lang_from_ext(rel),
                "file_hash": fhash,
            }
        )
    return edges


def parse_lcov(
    repo: str,
    lcov_path: str | Path,
    test_label: str = "lcov",
) -> List[Dict[str, Any]]:
    """Parse standard lcov.info coverage files into normalized dynamic edge records."""
    lp = Path(lcov_path)
    if not lp.is_file():
        return []
    by_file: Dict[str, Set[int]] = {}
    cur_file = ""
    for raw in lp.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            cur_file = _norm_rel(line[3:], repo)
        elif line.startswith("DA:") and cur_file:
            parts = line[3:].split(",")
            if len(parts) >= 2:
                try:
                    ln = int(parts[0])
                    hits = int(parts[1])
                except ValueError:
                    continue
                if hits > 0:
                    by_file.setdefault(cur_file, set()).add(ln)
        elif line == "end_of_record":
            cur_file = ""

    return [
        {
            "source_file": rel,
            "lines": sorted(lns),
            "symbols": [],
            "test": test_label,
            "lang": _lang_from_ext(rel),
            "file_hash": _file_sha256(Path(repo) / rel),
        }
        for rel, lns in sorted(by_file.items())
    ]


def _go_module_prefix(repo: str) -> str:
    gomod = Path(repo) / "go.mod"
    if not gomod.is_file():
        return ""
    for line in gomod.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*module\s+(\S+)", line)
        if m:
            return m.group(1).strip().rstrip("/")
    return ""


def parse_go_coverprofile(
    repo: str,
    profile_path: str | Path,
    test_label: str = "go test",
) -> List[Dict[str, Any]]:
    """Parse `go test -coverprofile` output, stripping `go.mod` module prefix if present."""
    pp = Path(profile_path)
    if not pp.is_file():
        return []
    mod_prefix = _go_module_prefix(repo)
    by_file: Dict[str, Set[int]] = {}
    rx = re.compile(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+\s+\d+\s+(\d+)$")
    for raw in pp.read_text(encoding="utf-8", errors="replace").splitlines():
        m = rx.match(raw.strip())
        if not m:
            continue
        fpath, s_str, e_str, cnt_str = m.groups()
        if int(cnt_str) <= 0:
            continue
        rel = fpath.replace("\\", "/")
        if mod_prefix and rel.startswith(mod_prefix + "/"):
            rel = rel[len(mod_prefix) + 1 :]
        else:
            rel = _norm_rel(rel, repo)
        s_ln, e_ln = int(s_str), int(e_str)
        by_file.setdefault(rel, set()).update(range(s_ln, max(s_ln, e_ln) + 1))

    return [
        {
            "source_file": rel,
            "lines": sorted(lns),
            "symbols": [],
            "test": test_label,
            "lang": "go",
            "file_hash": _file_sha256(Path(repo) / rel),
        }
        for rel, lns in sorted(by_file.items())
    ]


def parse_jacoco_xml(
    repo: str,
    xml_path: str | Path,
    test_label: str = "jacoco",
) -> List[Dict[str, Any]]:
    """Parse JaCoCo XML report (<package>/<sourcefile>/<line ci='>0'>) via stdlib ElementTree."""
    xp = Path(xml_path)
    if not xp.is_file():
        return []
    try:
        root = ET.fromstring(xp.read_text(encoding="utf-8", errors="replace"))
    except ET.ParseError:
        return []

    by_file: Dict[str, Set[int]] = {}
    for pkg in root.findall(".//package"):
        pkg_name = str(pkg.attrib.get("name") or "").strip("/")
        for sf in pkg.findall("sourcefile"):
            sf_name = str(sf.attrib.get("name") or "")
            if not sf_name:
                continue
            suffix = f"{pkg_name}/{sf_name}" if pkg_name else sf_name
            # Match standard Maven/Gradle src/main/java/<pkg>/<file> or direct path
            candidates = list(Path(repo).rglob(sf_name))
            matched_rel = ""
            for c in candidates:
                rel_c = os.path.relpath(c, repo).replace("\\", "/")
                if rel_c.endswith(suffix):
                    matched_rel = rel_c
                    break
            if not matched_rel:
                matched_rel = suffix

            for ln_el in sf.findall("line"):
                try:
                    nr = int(ln_el.attrib.get("nr") or 0)
                    ci = int(ln_el.attrib.get("ci") or 0)
                except ValueError:
                    continue
                if nr > 0 and ci > 0:
                    by_file.setdefault(matched_rel, set()).add(nr)

    return [
        {
            "source_file": rel,
            "lines": sorted(lns),
            "symbols": [],
            "test": test_label,
            "lang": "java",
            "file_hash": _file_sha256(Path(repo) / rel),
        }
        for rel, lns in sorted(by_file.items())
    ]


# ==============================================================================
# 3. UNIFIED DYNAMIC EDGE STORE (.semantic_cache/dynamic_edges.json)
# ==============================================================================


def _dynamic_store_path(repo: str) -> Path:
    return Path(repo) / ".semantic_cache" / "dynamic_edges.json"


def upsert_dynamic_edges(repo: str, new_edges: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Prune stale file_hash entries, upsert fresh edges, and write .semantic_cache/dynamic_edges.json atomically."""
    store_path = _dynamic_store_path(repo)
    existing_edges: List[Dict[str, Any]] = []
    if store_path.is_file():
        try:
            loaded = json.loads(store_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_edges = list(loaded.get("edges") or [])
        except (OSError, ValueError):
            existing_edges = []

    merged: Dict[tuple[str, str], Dict[str, Any]] = {}
    # Keep existing edges ONLY if the file still exists and its disk hash hasn't gone stale
    for edge in existing_edges:
        src = str(edge.get("source_file") or "")
        test = str(edge.get("test") or "")
        if not src or not test:
            continue
        cur_hash = _file_sha256(Path(repo) / src)
        if not cur_hash or edge.get("file_hash") != cur_hash:
            continue
        merged[(src, test)] = edge

    for edge in new_edges:
        src = str(edge.get("source_file") or "")
        test = str(edge.get("test") or "")
        if not src or not test:
            continue
        cur_hash = str(edge.get("file_hash") or _file_sha256(Path(repo) / src))
        prev = merged.get((src, test))
        if prev and prev.get("file_hash") == cur_hash:
            lines = sorted(set(prev.get("lines") or []) | set(edge.get("lines") or []))
            syms = sorted(set(prev.get("symbols") or []) | set(edge.get("symbols") or []))
            merged[(src, test)] = {
                "source_file": src,
                "lines": lines,
                "symbols": syms,
                "test": test,
                "lang": edge.get("lang") or prev.get("lang") or _lang_from_ext(src),
                "file_hash": cur_hash,
            }
        else:
            merged[(src, test)] = {
                "source_file": src,
                "lines": sorted(set(int(x) for x in (edge.get("lines") or []))),
                "symbols": sorted(set(str(x) for x in (edge.get("symbols") or []))),
                "test": test,
                "lang": edge.get("lang") or _lang_from_ext(src),
                "file_hash": cur_hash,
            }

    sorted_edges = sorted(merged.values(), key=lambda e: (e["source_file"], e["test"]))
    payload = {"version": 1, "edges": sorted_edges}
    store_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = store_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, store_path)
    return payload


def map_dynamic_edges_to_tests(
    repo: str,
    changed_lines_map: Dict[str, List[int]],
) -> List[TestTarget]:
    """Map changed lines using .semantic_cache/dynamic_edges.json (O(1) no-op if absent).

    Does NOT skip cached edges when file_hash differs from disk (modified PR files
    need their cached base edges to select tests); only skips deleted files.
    """
    store_path = _dynamic_store_path(repo)
    if not store_path.is_file() or not changed_lines_map:
        return []
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    target_lines: Dict[str, Set[int]] = {}
    for raw_f, lines in changed_lines_map.items():
        rel_f = _norm_rel(raw_f, repo)
        target_lines.setdefault(rel_f, set()).update(int(x) for x in lines)

    targets: Dict[tuple[str, str], TestTarget] = {}
    for edge in data.get("edges") or []:
        src = str(edge.get("source_file") or "")
        if src not in target_lines:
            continue
        if not (Path(repo) / src).is_file():
            continue
        edge_lines = set(int(x) for x in (edge.get("lines") or []))
        if edge_lines & target_lines[src]:
            test_id = str(edge.get("test") or "")
            if not test_id:
                continue
            tfile = test_id.split("::", 1)[0] if "::" in test_id else test_id
            targets[(tfile, test_id)] = TestTarget(
                nodeid=test_id,
                file=tfile,
                reason="dynamic_edge_store",
                observed=True,
            )
    return sorted(targets.values(), key=lambda x: x.sort_key())


def map_all_coverage_to_tests(
    repo: str,
    changed_lines_map: Dict[str, List[int]],
) -> List[TestTarget]:
    """Fuse Python .coverage, .semantic_cache/dynamic_edges.json, and optional lcov/go/jacoco artifacts."""
    merged: Dict[tuple[str, str], TestTarget] = {}
    for t in map_coverage_to_tests(repo, changed_lines_map):
        merged[(t.file, t.nodeid)] = t
    for t in map_dynamic_edges_to_tests(repo, changed_lines_map):
        merged[(t.file, t.nodeid)] = t

    if changed_lines_map:
        target_files = {_norm_rel(f, repo): set(int(x) for x in lns) for f, lns in changed_lines_map.items()}
        repo_p = Path(repo)
        optional_edges: List[Dict[str, Any]] = []
        for lcov_cand in (repo_p / "lcov.info", repo_p / "coverage" / "lcov.info"):
            if lcov_cand.is_file():
                optional_edges.extend(parse_lcov(repo, lcov_cand))
        for go_cand in (repo_p / "coverage.out",):
            if go_cand.is_file():
                optional_edges.extend(parse_go_coverprofile(repo, go_cand))
        for jac_cand in (repo_p / "target" / "site" / "jacoco" / "jacoco.xml", repo_p / "jacoco.xml"):
            if jac_cand.is_file():
                optional_edges.extend(parse_jacoco_xml(repo, jac_cand))
        for edge in optional_edges:
            src = edge["source_file"]
            if src in target_files and (set(edge["lines"]) & target_files[src]):
                tid = edge["test"]
                merged[(tid, tid)] = TestTarget(nodeid=tid, file=tid, reason="coverage_adapter", observed=True)

    return sorted(merged.values(), key=lambda x: x.sort_key())
