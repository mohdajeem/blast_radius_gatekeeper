import os
from utils.logger import (
    set_debug
)

from tree_sitter import Query, QueryCursor

# from semantic.graph_builder import (
#     GraphBuilder
# )
from semantic_core.graph_builder import (GraphBuilder)

from language_config import (
    LANG_CONFIG,
    LanguageManager,
    IGNORE_DIRS,
    ignore_dirs
)

# from semantic.capture_event import CaptureEvent
from semantic_core.capture_event import CaptureEvent

# from config.debug_flags import *
from config.settings import *

# from semantic.semantic_graph import SemanticGraph
from semantic_core.semantic_graph import SemanticGraph

# from semantic.capture_processor import CaptureProcessor
from semantic_core.capture_processor import CaptureProcessor

from config.settings import (
    AI_PROVIDER
)

from utils.logger import (
    set_debug
)

# from semantic.security.taint_traversal_engine import (
#     TaintTraversalEngine
# )
from impact_engine.taint_traversal_engine import (TaintTraversalEngine)

import os
import re
import json
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))


if DEBUG_GRAPH_BUILD:

    set_debug()



GLOBAL_BUILDER = None

# ==========================================================
# INIT
# ==========================================================

langmanager = LanguageManager()


# ==========================================================
# HELPER
# ==========================================================

def parse_content(content, ext):

    parser = langmanager.get_parser(ext)

    return parser.parse(
        content.encode("utf-8")
    )


# ==========================================================
# GET FUNCTION CONTEXT
# ==========================================================

def get_context(line_number, tree, ext):

    node_on_line = tree.root_node.descendant_for_point_range(
        (line_number, 0),
        (line_number, 100)
    )

    current = node_on_line

    valid_function_types = (
        langmanager.get_functional_node(ext)
    )

    while current is not None:

        if current.type in valid_function_types:

            name_node = current.child_by_field_name(
                "name"
            )

            if name_node:
                return name_node.text.decode("utf-8")

        current = current.parent

    return "GLOBAL_SCOPE"


# ==========================================================
# BUILD GRAPH
# ==========================================================

def print_tree(node, indent=0):

    print(
        "  " * indent +
        f"{node.type}"
    )

    for child in node.children:
        print_tree(child, indent + 1)


TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "e2e", "cypress", "testing"}
_TEST_FILE_RE = re.compile(r"(\.|_|-)(test|spec)\.[A-Za-z]+$|^test_.*\.py$|_test\.py$")

_FRAMEWORK_KEYS = {
    "express": "express", "koa": "koa", "fastify": "fastify", "hapi": "@hapi/hapi",
    "mongoose": "mongoose", "sequelize": "sequelize", "prisma": "@prisma/client", "typeorm": "typeorm",
    "knex": "knex", "pg": "pg", "mysql": "mysql", "sqlite": "sqlite3", "mongodb": "mongodb",
}

_LITERAL_NODE_TYPES = {"string", "template_string", "jsx_text"}
LITERALS_PER_FILE = 200


_JS_LIKE = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}


def index_tests_for(ext: str) -> bool:
    """Whether test files of this language join the graph (as the flagged test partition).
    SEMANTIC_INDEX_TESTS: "1" all languages, "0" none, default "js" -- JavaScript/TypeScript
    only, where a failing test id is the best pointer to the symbol to change and tests are
    the callers index for library code. Python keeps the historical behaviour (tests skipped)
    until build time on sympy/sphinx-sized test trees has been measured."""
    mode = os.environ.get("SEMANTIC_INDEX_TESTS", "js").strip().lower()
    if mode in ("1", "true", "all", "yes"):
        return True
    if mode in ("0", "false", "none", "no"):
        return False
    return ext.lower() in _JS_LIKE


_BUNDLE_PATH_RE = re.compile(r"(^|/)(lib|dist|build|bundle|umd|esm|cjs|min)(/|$)|[.](min|esm|umd|cjs|bundle)[.][cm]?js$")


_BUNDLE_FILE_RE = re.compile(r"[.](min|esm|umd|cjs|bundle)[.][cm]?js$")
_HAS_SRC = {}


def is_bundle_path(rel_path: str, repo_root=None) -> bool:
    """Built output that copies the source (lib/marked.esm.js next to src/); bundlers rename
    classes (Tokenizer$1), so bundles must not vote on repo-wide facts like defaults.

    repo_root given: a lib/ / dist/ / build/ folder counts as a copy only when the repository also has
    a src/ folder. Old marked (2015-2019) has no src/: its whole source IS lib/marked.js, and treating
    it as a copy left locate with no candidate at all (4 of 20 blind JS tasks, 2026-10-18). A bundle
    file name (*.min.js, *.esm.js, ...) is a copy either way. Without repo_root: the old rule."""
    rel = rel_path.replace("\\", "/")
    if _BUNDLE_FILE_RE.search(rel):
        return True
    if not _BUNDLE_PATH_RE.search(rel):
        return False
    if repo_root is None:
        return True
    key = str(repo_root)
    if key not in _HAS_SRC:
        _HAS_SRC[key] = os.path.isdir(os.path.join(key, "src"))
    return _HAS_SRC[key]


def is_test_path(rel_path: str) -> bool:
    """Test partition: a test directory anywhere in the path, or a test-suffixed file name."""
    parts = rel_path.replace("\\", "/").split("/")
    if any(part.lower() in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    return bool(_TEST_FILE_RE.search(parts[-1]))


def detect_frameworks(directory) -> set:
    """Frameworks named in the repo's manifests. Express/Mongoose/SQL heuristics in the
    builder only run when the repo actually uses them."""
    found = set()
    for manifest in ("package.json", "requirements.txt", "pyproject.toml", "Pipfile"):
        path = os.path.join(directory, manifest)
        if not os.path.isfile(path):
            continue
        try:
            text = open(path, "r", encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        if manifest == "package.json":
            try:
                data = json.loads(text)
                deps = {}
                for key in ("dependencies", "devDependencies", "peerDependencies"):
                    deps.update(data.get(key, {}) or {})
                for fw, pkg in _FRAMEWORK_KEYS.items():
                    if pkg in deps:
                        found.add(fw)
            except Exception:
                pass
        else:
            low = text.lower()
            for fw in ("flask", "django", "fastapi", "sqlalchemy", "express"):
                if fw in low:
                    found.add(fw)
    return found


def extract_literals(tree, source: bytes, limit: int = LITERALS_PER_FILE) -> list:
    """User-facing strings in a file (string / template literals, JSX text), deduplicated,
    4..120 chars, skipping import-like paths. Issues describe bugs in these words far more
    often than in identifiers ("Store address is required"); this is what lets
    mcp_find_symbols map an issue sentence to a file."""
    out, seen = [], set()
    stack = [tree.root_node]
    while stack and len(out) < limit:
        node = stack.pop()
        if node.type in _LITERAL_NODE_TYPES:
            raw = source[node.start_byte:node.end_byte].decode("utf-8", "ignore")
            txt = raw.strip().strip("'\"`").strip()
            path_like = txt.startswith(("./", "../", "/", "http", "@")) or "/" in txt
            if 4 <= len(txt) <= 120 and not path_like and (" " in txt or not txt.isidentifier()):
                if txt not in seen:
                    seen.add(txt)
                    out.append(txt)
            continue
        stack.extend(reversed(node.children))
    return out


_QUERY_CACHE = {}


def _compiled_query(ext):
    """Compiled tree-sitter master query per extension. Compiling per FILE was 90% of the
    build time (Chart.js: 48 of 53 s across 665 files); the query text never changes."""
    q = _QUERY_CACHE.get(ext)
    if q is None:
        query_string = langmanager.get_master_query(ext).replace("\r\n", "\n")
        q = Query(LANG_CONFIG[ext]["LANGUAGE"], query_string)
        _QUERY_CACHE[ext] = q
    return q


def _first_new_ctor(node, source: bytes, depth: int = 0):
    """Constructor name of the first `new X()` in a shallow expression subtree (`a || new X()`)."""
    if node is None or depth > 4:
        return None
    if node.type == "new_expression":
        ctor = node.child_by_field_name("constructor")
        return source[ctor.start_byte:ctor.end_byte].decode("utf-8", "ignore").split(".")[-1] if ctor is not None else None
    if node.type in ("arrow_function", "function_expression", "call_expression", "object", "array"):
        return None
    for ch in node.named_children:
        r = _first_new_ctor(ch, source, depth + 1)
        if r:
            return r
    return None


def extract_option_defaults(tree, source: bytes) -> dict:
    """{key: ClassName} for `key: new Class()` in object literals and `.key = new Class()`
    assignments -- the defaults that later flow into `this.key = options.key`."""
    out = {}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "pair":
            key = node.child_by_field_name("key"); val = node.child_by_field_name("value")
            if key is not None and val is not None and val.type == "new_expression":
                ctor = val.child_by_field_name("constructor")
                if ctor is not None:
                    out.setdefault(source[key.start_byte:key.end_byte].decode("utf-8", "ignore").strip("'\""),
                                   source[ctor.start_byte:ctor.end_byte].decode("utf-8", "ignore").split(".")[-1])
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left"); right = node.child_by_field_name("right")
            if left is not None and right is not None and left.type == "member_expression":
                prop = left.child_by_field_name("property")
                objtxt = source[left.start_byte:left.end_byte].decode("utf-8", "ignore")
                # `defaults.tokenizer = new Tokenizer()` and `this.options.tokenizer = x || new
                # Tokenizer()` are defaults; a plain `this.field = new X()` is a field, not one
                is_plain_field = objtxt.startswith("this.") and objtxt.count(".") == 1
                ctor = _first_new_ctor(right, source)
                if prop is not None and ctor and not is_plain_field:
                    out.setdefault(source[prop.start_byte:prop.end_byte].decode("utf-8", "ignore"), ctor)
        stack.extend(node.children)
    return out


def index_file(directory, rel_path):
    """
    Everything the graph needs from one file: semantic matches (is_test set), string literals,
    option defaults and the frameworks its imports reveal. Shared by the full build and the
    incremental update so both produce the same graph for the same file.
    Returns (matches, literals, option_defaults, frameworks) or None if the file is skipped.
    """
    from semantic_core.match_extractor_fixed import safe_extract_semantic_matches
    file = os.path.basename(rel_path)
    _, ext = os.path.splitext(file)
    if not langmanager.is_supported(ext):
        return None
    if file.endswith((".min.js", ".min.mjs", ".min.cjs")):
        return None
    if is_test_path(rel_path) and not index_tests_for(ext):
        return None
    abs_path = os.path.join(directory, rel_path)
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    tree = parse_content(content, ext)
    matches = QueryCursor(_compiled_query(ext)).matches(tree.root_node)
    semantic_matches = safe_extract_semantic_matches(matches, rel_path, tree)
    frameworks = set()
    for sm in semantic_matches:
        if sm.match_type == "IMPORT":
            src_pkg = (sm.get("import.source") or "").split("/")[0]
            for fw, pkg in _FRAMEWORK_KEYS.items():
                if src_pkg == pkg or src_pkg == fw:
                    frameworks.add(fw)
    if is_test_path(rel_path):
        for sm in semantic_matches:
            sm.is_test = True
    src_bytes = bytes(content, "utf-8")
    lits = extract_literals(tree, src_bytes)
    defaults = {} if (is_test_path(rel_path) or is_bundle_path(rel_path)) else extract_option_defaults(tree, src_bytes)
    return semantic_matches, lits, defaults, frameworks


def build_symbol_index(graph):
    """Reverse index name -> [files] (bare names, dotted names, Class.method); recomputed
    after every incremental update -- a stale index answers FUNCTION:name wrongly."""
    symbol_index = {}
    for file_path, fns in (graph.get("functions") or {}).items():
        norm_file = file_path.replace("\\", "/")
        for fn in fns:
            name = fn.get("name") if isinstance(fn, dict) else fn
            if not name:
                continue
            short_name = name.split(".")[-1]
            if norm_file not in symbol_index.setdefault(short_name, []):
                symbol_index[short_name].append(norm_file)
            if name != short_name and norm_file not in symbol_index.setdefault(name, []):
                symbol_index[name].append(norm_file)
            if isinstance(fn, dict) and fn.get("class"):
                key = f"{fn['class']}.{name}"
                if norm_file not in symbol_index.setdefault(key, []):
                    symbol_index[key].append(norm_file)
    for file_path, cls_list in (graph.get("classes") or {}).items():
        norm_file = file_path.replace("\\", "/")
        names = cls_list.keys() if isinstance(cls_list, dict) else [c.get("name") if isinstance(c, dict) else c for c in cls_list]
        for name in names:
            if name and norm_file not in symbol_index.setdefault(name, []):
                symbol_index[name].append(norm_file)
    graph["symbol_index"] = symbol_index
    return symbol_index


def builder_state(builder, directory):
    """The small part of the builder that is not derivable from the graph, persisted with the
    snapshot so an incremental update after a cold start resolves cross-file exactly like the
    original build did."""
    return {
        "symbol_table": builder.symbol_table.to_state(),
        "option_defaults": builder.option_defaults,
        "frameworks": sorted(builder.frameworks),
        "param_candidates": {"|".join(k): v for k, v in builder.param_candidates.items()},
        "project_root": os.path.abspath(directory),
    }


def restore_builder(graph, directory):
    """A GraphBuilder positioned on `graph` as if it had just built it. Returns None when the
    snapshot predates builder-state persistence (caller must rebuild)."""
    state = graph.get("_builder")
    if not state:
        return None
    b = GraphBuilder()
    b.graph = graph
    b.project_root = directory
    b.symbol_table.project_root = directory
    b.symbol_table.load_state(state.get("symbol_table") or {})
    b.option_defaults = dict(state.get("option_defaults") or {})
    b.frameworks = set(state.get("frameworks") or [])
    b.param_candidates = {tuple(k.split("|")): v for k, v in (state.get("param_candidates") or {}).items()}
    b.function_index.rebuild_from_graph(graph)
    return b


def _index_workers(n_files):
    """Process count for parsing. Opt-in via SEMANTIC_BUILD_WORKERS=N: on a 4-thread laptop
    the spawn cost (~2-3 s on Windows, tree-sitter + queries re-imported per worker) ate the
    gain on Chart.js (4.6 s serial vs 6.9 s with 4 workers); it pays on many-core machines
    with astropy/django-sized trees. Serial by default so nothing gets slower silently."""
    env = os.environ.get("SEMANTIC_BUILD_WORKERS", "").strip()
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            return 1
    return 1


def _index_files(directory, rel_paths):
    """Yield (rel_path, index_file result) in walk order. Parsing is per-file and pure, so
    files are indexed in a process pool when the repo is large; the builder passes stay
    serial, so the graph is identical either way. Falls back to serial on any pool error
    (a caller without a __main__ guard on Windows, a sandbox without process spawning)."""
    workers = _index_workers(len(rel_paths))
    if workers > 1:
        try:
            import concurrent.futures as _cf
            import multiprocessing as _mp
            with _cf.ProcessPoolExecutor(max_workers=workers, mp_context=_mp.get_context("spawn")) as pool:
                results = list(pool.map(_index_one, ((directory, r) for r in rel_paths), chunksize=8))
            for rel, res in zip(rel_paths, results):
                yield rel, res
            return
        except Exception as e:  # noqa: BLE001
            print(f"[WARNING] parallel indexing unavailable ({type(e).__name__}: {e}); indexing serially", file=sys.stderr)
    for rel in rel_paths:
        try:
            yield rel, index_file(directory, rel)
        except Exception as e:  # noqa: BLE001
            print(f"[WARNING] Skipped indexing {rel} due to error: {e}")


def _index_one(args):
    directory, rel = args
    try:
        return index_file(directory, rel)
    except Exception as e:  # noqa: BLE001
        print(f"[WARNING] Skipped indexing {rel} due to error: {e}")
        return None


def build_graph(directory):
    global GLOBAL_BUILDER
    # first check SemanticGraph
    semantic_graph = SemanticGraph()
    processor = CaptureProcessor(semantic_graph)
    from semantic_core.semantic_registry import (SemanticRegistry)

    registry = SemanticRegistry()
    frameworks = detect_frameworks(directory)
    literals = {}
    option_defaults = {}
    option_conflicts = set()


    rel_paths = []
    skip_dirs = ignore_dirs()
    for root, dirs, files in os.walk(directory):

        # Ignore node_modules etc
        dirs[:] = [
            d for d in dirs
            if d not in skip_dirs
        ]

        for file in files:
            rel_paths.append(os.path.relpath(os.path.join(root, file), directory).replace("\\", "/"))

    for rel_path, indexed in _index_files(directory, rel_paths):
            if DEBUG_GRAPH_BUILD:
                print(f"📄 Parsing: {rel_path}")

            try:
                if indexed is None:
                    continue
                semantic_matches, lits, defaults, fws = indexed
                frameworks |= fws
                registry.add_matches(semantic_matches)
                if lits:
                    literals[rel_path] = lits
                for k, t in defaults.items():
                    if k in option_defaults and option_defaults[k] != t:
                        option_conflicts.add(k)
                    option_defaults.setdefault(k, t)
            except Exception as e:
                print(f"[WARNING] Skipped indexing {rel_path} due to error: {e}")
                continue

    builder = GraphBuilder()
    builder.project_root = directory
    builder.frameworks = frameworks
    builder.symbol_table.project_root = directory
    # a key given different classes in different places is not a usable default
    builder.option_defaults = {k: t for k, t in option_defaults.items() if k not in option_conflicts}

    GLOBAL_BUILDER = builder

    graph = builder.build(registry.all_matches)

    # Opt-in type-checker sidecar (SEMANTIC_TYPE_SIDECAR=1|py|js): jedi / tsc resolve the
    # receiver-typed calls the builder could not. Never overwrites the builder's own edges.
    from semantic_core import type_sidecar
    sidecar_report = {}
    if type_sidecar.enabled(".py"):
        sidecar_report["python"] = type_sidecar.run_python(builder, directory, is_test_path)
    if type_sidecar.enabled(".js"):
        sidecar_report["javascript"] = type_sidecar.run_javascript(builder, directory, is_test_path)
    if sidecar_report:
        graph["type_sidecar"] = sidecar_report

    graph["literals"] = literals
    graph["frameworks"] = sorted(frameworks)
    build_symbol_index(graph)
    graph["_builder"] = builder_state(builder, directory)
    return graph


# ==========================================================
# FINAL MAIN
# ==========================================================

if __name__ == "__main__":

    # TARGET_DIR = (
    #     r"C:\Users\ajeem\Downloads\Application"
    #     r"\CodeReviewAgent\project_with_semantic"
    #     r"\trying3\test_microservice"
    # )
    # TARGET_DIR = Path(__file__).parent.parent.parent / "test_microservice"
    TARGET_DIR = r"C:\Users\ajeem\Downloads\downloads\CoderReviewAgent2\token_reducer_system\test_microservice"
    # TARGET_DIR = r"C:\Users\ajeem\Downloads\Application\CodeReviewAgent\test_microservice"
    print("target_dir", TARGET_DIR)

    # ======================================================
    # BUILD GRAPH
    # ======================================================

    from incremental_runtime.incremental_graph_manager import (
        IncrementalGraphManager
    )
    # import semantic.match_extractor as match_extractor


    # ======================================================
    # INCREMENTAL GRAPH MANAGER
    # ======================================================

    # ======================================================
    # INITIAL FULL BUILD
    # ======================================================
    import json
    graph = build_graph(TARGET_DIR)

    print("graph: ", graph)
    print("*"*30)
    for key in graph:
        print(key," : ", graph.get(key))
    print("*"*30)

    
    print(
        "🔥 TAINT TRAVERSAL ENGINE"
    )

    print(
        "=" * 80
    )

    taint_engine = (
        TaintTraversalEngine(graph)
    )

    findings = (
        taint_engine.analyze()
    )

    print(findings)

    # # ======================================================
    # # MATCH EXTRACTOR
    # # ======================================================

    # incremental_manager = (
    #     IncrementalGraphManager(

    #         graph_builder=
    #             GLOBAL_BUILDER,

    #         match_extractor=
    #             match_extractor,
                
    #         project_root=TARGET_DIR
    #     )
    # )

    # # ======================================================
    # # RUN INCREMENTAL UPDATE
    # # ======================================================

    # graph = (

    #     incremental_manager
    #     .run_incremental_update(

    #         changed_files=[
    #             "services/userService.js"
    #         ]
    #     )
    # )

    # print("\nEXECUTION EDGES AFTER UPDATE:")
    # print(graph.get("execution_edges", [])) 

    # # ======================================================
    # # RUN REVIEW PIPELINE
    # # ======================================================

    # from pipelines.review_pipeline import (
    #     run_review_pipeline
    # )

    # print("\nEXECUTION EDGES BEFORE REVIEW:")
    # print(graph.get("execution_edges", []))

    # run_review_pipeline(

    #     graph=graph,

    #     project_root=TARGET_DIR,

    #     function_index=
    #         GLOBAL_BUILDER.function_index,

    #     provider=AI_PROVIDER
    # )

    # ======================================================
    # FUNCTION QUERY TEST
    # ======================================================

    # from semantic.query.function_query import (
    #     FunctionQuery
    # )

    # print("\n")
    # print("=" * 80)
    # print("🔥 FUNCTION QUERY")
    # print("=" * 80)

    # query = FunctionQuery(
    #     graph
    # )

    # print("\nFUNCTION CALLS:")
    # # either change here or change it to the functions 
    # fun_abs_path = os.path.join(TARGET_DIR, r"controllers/userController.js")
    # print(
    #     query.get_function_calls(
    #         fun_abs_path,
    #         "getAllUsers"
    #     )
    # )

    # print("\nROUTES:")
    # print(
    #     query.get_function_routes(
    #         fun_abs_path,
    #         "getAllUsers"
    #     )
    # )

    # print("\nTAINTED VARIABLES:")
    # print(
    #     query.get_tainted_variables(
    #         fun_abs_path,

    #         "getAllUsers"
    #     )
    # )

    # print("\nSANITIZED VARIABLES:")
    # print(

    #     query.get_sanitized_variables(

    #         fun_abs_path,

    #         "getAllUsers"
    #     )
    # )

    # print("\nDOWNSTREAM:")
    # print(
    #     query.get_downstream_calls(

    #         fun_abs_path,

    #         "getAllUsers"
    #     )
    # )

    # # ======================================================
    # # PATCH SEMANTIC EXTRACTION TEST
    # # ======================================================

    # from semantic.patch_semantic_extractor import (
    #     PatchSemanticExtractor
    # )

    # print("\n")
    # print("=" * 80)
    # print("🔥 PATCH SEMANTIC EXTRACTION")
    # print("=" * 80)

    # extractor = PatchSemanticExtractor()

    # sample_patch = """
    # + const hashedPassword = hashAndSalt(req.body.password);
    # + userService.fetchUsers(req.body.email, hashedPassword)
    # + // secure password handling
    # """

    # result = extractor.extract(
    #     sample_patch
    # )

    # print(result)

    # ======================================================
    # GOVERNANCE TEST SUITE
    # ======================================================

    # from tests.governance.test_governance_pipeline import (
    #     run_governance_test
    # )

    # run_governance_test(
    #     graph
    # )

    # from tests.incremental.test_graph_invalidator import (
    #     run_graph_invalidator_test
    # )

    # # ==========================================================
    # # GRAPH INVALIDATOR TEST
    # # ==========================================================

    # run_graph_invalidator_test()





# ==========================================================
# FINAL MAIN
# ==========================================================

# if __name__ == "__main__":

#     TARGET_DIR = (
#         r"C:\Users\ajeem\Downloads\Application"
#         r"\CodeReviewAgent\project_with_semantic"
#         r"\trying3\test_microservice"
#     )

#     # ======================================================
#     # BUILD GRAPH
#     # ======================================================

#     graph = build_graph(
#         TARGET_DIR
#     )

#     # import json
#     # print("Graph: \n",json.dumps(graph, indent=4))

#     # import json
#     # import os

#     # graph = build_graph(TARGET_DIR)

#     # # Get the exact path of the current working directory
#     # current_dir = os.getcwd()
#     # file_path = os.path.join(current_dir, "graph_json.json")

#     # # Write to the file
#     # with open(file_path, "w", encoding="utf-8") as file:
#     #     json.dump(graph, file, indent=4)

#     # print(f"Graph successfully saved to: {file_path}")


#     # ======================================================
#     # RUN REVIEW PIPELINE
#     # ======================================================

#     from pipelines.review_pipeline import (
#         run_review_pipeline
#     )

#     run_review_pipeline(

#         graph=graph,

#         project_root=TARGET_DIR,

#         function_index=
#             GLOBAL_BUILDER.function_index,

#         provider=AI_PROVIDER
#         # provider="groq"
#     )

#     from semantic.query.function_query import (
#         FunctionQuery
#     )

#     # ==========================================================
#     # FUNCTION QUERY TEST
#     # ==========================================================

#     print("\n")
#     print("=" * 80)
#     print("🔥 FUNCTION QUERY")
#     print("=" * 80)

#     query = FunctionQuery(
#         graph
#     )

#     print("\nFUNCTION CALLS:")
#     print(

#         query.get_function_calls(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print("\nROUTES:")
#     print(

#         query.get_function_routes(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print("\nTAINTED VARIABLES:")
#     print(

#         query.get_tainted_variables(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print("\nSANITIZED VARIABLES:")
#     print(

#         query.get_sanitized_variables(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print("\nDOWNSTREAM:")
#     print(

#         query.get_downstream_calls(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     from semantic.patch_semantic_extractor import (
#         PatchSemanticExtractor
#     )

#     # ==========================================================
#     # PATCH SEMANTIC EXTRACTION TEST
#     # ==========================================================

#     print("\n")
#     print("=" * 80)
#     print("🔥 PATCH SEMANTIC EXTRACTION")
#     print("=" * 80)

#     extractor = PatchSemanticExtractor()

#     sample_patch = """
#     + const hashedPassword = hashAndSalt(req.body.password);
#     + userService.fetchUsers(req.body.email, hashedPassword)
#     + // secure password handling
#     """

#     result = extractor.extract(
#         sample_patch
#     )

#     print(result)

#     # from ai_reviewer.fixes.patch_trust_analyzer import (
#     #     PatchTrustAnalyzer
#     # )


#     # # ==========================================================
#     # # PATCH TRUST ANALYZER TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 PATCH TRUST ANALYZER")
#     # print("=" * 80)

#     # trust_analyzer = PatchTrustAnalyzer(
#     #     graph
#     # )

#     # sample_patch = {

#     #     "file":
#     #         "controllers/userController.js",

#     #     "function":
#     #         "getAllUsers",

#     #     "patch":
#     #         """
#     # + const hashedPassword = hashPassword(req.body.password)
#     # + return bcrypt.hash(hashedPassword)
#     #         """
#     # }

#     # trust_result = trust_analyzer.analyze(
#     #     sample_patch
#     # )

#     # print(trust_result)


#     # from ai_reviewer.fixes.confidence_engine import (
#     #     ConfidenceEngine
#     # )

#     # # ==========================================================
#     # # CONFIDENCE ENGINE TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 CONFIDENCE ENGINE")
#     # print("=" * 80)

#     # engine = ConfidenceEngine()

#     # # trust_result = {

#     # # "findings": [

#     # #     {
#     # #         "type":
#     # #             "UNKNOWN_FUNCTION",

#     # #         "message":
#     # #             "hashPassword not found"
#     # #     }
#     # # ]
#     # # }

#     # semantic_validation = {

#     # "valid": True
#     # }

#     # confidence = engine.calculate(

#     # trust_result,

#     # semantic_validation
#     # )

#     # print(confidence)


#     # from ai_reviewer.fixes.policy_engine import (
#     #     PolicyEngine
#     # )# ==========================================================
#     # # POLICY ENGINE TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 POLICY ENGINE")
#     # print("=" * 80)

#     # policy_engine = PolicyEngine()

#     # policy_result = policy_engine.evaluate(

#     #     confidence,

#     #     trust_result
#     # )

#     # print(policy_result)

#     # from ai_reviewer.fixes.patch_intent_classifier import (
#     #     PatchIntentClassifier
#     # )

#     # # ==========================================================
#     # # PATCH INTENT CLASSIFIER TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 PATCH INTENT CLASSIFIER")
#     # print("=" * 80)

#     # classifier = PatchIntentClassifier()

#     # sample_patch = {

#     #     "patch":
#     #         "// review manually"
#     # }

#     # intent_result = classifier.classify(
#     #     sample_patch
#     # )

#     # print(intent_result)


#     # from ai_reviewer.fixes.patch_simulator import (
#     #     PatchSimulator
#     # )

#     # # ==========================================================
#     # # PATCH SIMULATOR TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 PATCH SIMULATOR")
#     # print("=" * 80)

#     # simulator = PatchSimulator(
#     #     graph
#     # )

#     # sample_patch = {

#     #     "file":
#     #         "services/userService.js",

#     #     "function":
#     #         "fetchUsers",

#     #     "patch":
#     #         """
#     # + const hashedPassword = hashPassword(password)
#     # + return bcrypt.hash(hashedPassword)
#     #         """
#     # }

#     # simulation_result = simulator.simulate(
#     #     sample_patch
#     # )

#     # print(simulation_result)


#     # from ai_reviewer.fixes.governance_aggregator import (
#     #     GovernanceAggregator
#     # )

#     # # ==========================================================
#     # # GOVERNANCE AGGREGATOR TEST
#     # # ==========================================================

#     # print("\n")
#     # print("=" * 80)
#     # print("🔥 GOVERNANCE AGGREGATOR")
#     # print("=" * 80)
#     # print("Trust result:",trust_result)

#     # aggregator = GovernanceAggregator()


#     # governance_result = aggregator.aggregate(

#     #     semantic_validation={

#     #         "valid": True
#     #     },

#     #     trust_analysis=trust_result,

#     #     confidence_result=confidence,

#     #     intent_result=intent_result,

#     #     simulation_result=simulation_result,

#     #     policy_result=policy_result
#     # )

#     # print(governance_result)



# ==========================================================
# TEST
# ==========================================================

# if __name__ == "__main__":

#     # TARGET_DIR = r"C:\Users\ajeem\Downloads\Application\CodeReviewAgent\test_microservice\routes"
#     # TARGET_DIR = r"C:\Users\ajeem\Downloads\Application\CodeReviewAgent\test_microservice"
#     TARGET_DIR = r"C:\Users\ajeem\Downloads\Application\CodeReviewAgent\project_with_semantic\trying2\test_microservice"

#     graph = build_graph(TARGET_DIR)

#     # make a snapshot
#     from semantic.snapshot_manager import (
#         SnapshotManager
#     )

#     snapshot = SnapshotManager()


#     import json
#     from semantic.graph_diff import (
#         GraphDiff
#     )

#     # ==========================================================
#     # LOAD OLD SNAPSHOT
#     # ==========================================================

#     old_graph = snapshot.load_snapshot()

#     # ==========================================================
#     # GENERATE DIFF
#     # ==========================================================

#     diff_engine = GraphDiff(

#         old_graph=old_graph,

#         new_graph=graph
#     )

#     diff = diff_engine.generate_diff()

#     print("\n")
#     print("=" * 80)
#     print("🔥 SEMANTIC DIFF")
#     print("=" * 80)

#     print(json.dumps(
#         diff,
#         indent=2
#     ))

#     # ==========================================================
#     # SAVE NEW SNAPSHOT
#     # ==========================================================
#     snapshot.save_snapshot(
#         graph
#     )

#     print("\n✅ Snapshot saved.")

#     # snapshot.save_snapshot(graph)

    
#     import json

#     print("\n")
#     print("=" * 80)
#     print("🔥 SEMANTIC GRAPH")
#     print("=" * 80)

#     print(
#         json.dumps(
#             graph,
#             indent=2
#         )
#     )

#     from semantic.impact_analysis import (
#         ImpactAnalysis
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 IMPACT ANALYSIS")
#     print("=" * 80)

#     analysis = ImpactAnalysis(graph)

#     # ==========================================================
#     # IMPACTED ROUTES BY DB MODEL
#     # ==========================================================

#     routes = (
#         analysis.find_impacted_routes_by_db(
#             "User"
#         )
#     )

#     print("\n🚦 ROUTES IMPACTED BY User MODEL:\n")

#     print(json.dumps(
#         routes,
#         indent=2
#     ))

#     # ==========================================================
#     # DOWNSTREAM EXECUTION
#     # ==========================================================

#     downstream = (
#         analysis.find_downstream_calls(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print("\n📉 DOWNSTREAM EXECUTION:\n")

#     print(json.dumps(
#         downstream,
#         indent=2
#     ))

#     from semantic.change_detector import (
#         ChangeDetector
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 CHANGE DETECTOR")
#     print("=" * 80)

#     detector = ChangeDetector()

#     diff_text = detector.get_git_diff()

#     changes = detector.extract_changes(
#         diff_text
#     )

#     print(json.dumps(
#         changes,
#         indent=2
#     ))
#     from semantic.change_classifier import (
#         ChangeClassifier
#     )

#     classifier = ChangeClassifier(
#         diff
#     )

#     classified_changes = (
#         classifier.classify()
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 CHANGE CLASSIFICATION")
#     print("=" * 80)

#     print(json.dumps(
#         classified_changes,
#         indent=2
#     ))

#     from semantic.review_generator import (
#         ReviewGenerator
#     )

#     review_generator = ReviewGenerator(

#         classified_changes,

#         graph
#     )

#     reviews = (
#         review_generator.generate_reviews()
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 AI REVIEW")
#     print("=" * 80)

#     print(json.dumps(
#         reviews,
#         indent=2
#     ))
#     from ai.review_workflow import (
#         build_review_graph
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 LANGGRAPH AI REVIEW")
#     print("=" * 80)

#     workflow = build_review_graph()

#     result = workflow.invoke({

#         "graph": graph,

#         "semantic_diff": diff,

#         "classified_changes": [],

#         "impact_analysis": {},

#         "reviews": []
#     })

#     print(json.dumps(
#         result,
#         indent=2
#     ))


# NEW FEATURE TESTING 

# if __name__ == "__main__":

#     import json

#     TARGET_DIR = (
#         r"C:\Users\ajeem\Downloads\Application"
#         r"\CodeReviewAgent\project_with_semantic"
#         r"\trying3\test_microservice"
#     )

#     # ======================================================
#     # BUILD GRAPH
#     # ======================================================

#     graph = build_graph(
#         TARGET_DIR
#     )

#     # ======================================================
#     # PRINT GRAPH
#     # ======================================================

#     print("\n")
#     print("=" * 80)
#     print("🔥 SEMANTIC GRAPH")
#     print("=" * 80)

#     print(json.dumps(

#         graph,

#         indent=2
#     ))

#     # ======================================================
#     # PRINT SYMBOL TABLE
#     # ======================================================

#     print("\n")
#     print("=" * 80)
#     print("🔥 SYMBOL TABLE")
#     print("=" * 80)

#     # builder = GraphBuilder()


#     # print(json.dumps(

#     #     builder.symbol_table.aliases,

#     #     indent=2
#     # ))

#     # print(json.dumps(
#     #     GLOBAL_BUILDER.symbol_table.aliases,
#     #     indent=2
#     # ))
#     print(json.dumps({
#         "aliases":
#             GLOBAL_BUILDER.symbol_table.aliases,

#         "destructured":
#             GLOBAL_BUILDER.symbol_table.destructured

#     }, indent=2))

#     # ==========================================================
#     # IMPACT RADIUS TEST
#     # ==========================================================

#     from ai_reviewer.impact.impact_radius import (
#         ImpactRadius
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 IMPACT RADIUS ENGINE")
#     print("=" * 80)

#     impact_engine = ImpactRadius(
#         graph
#     )

#     impact = (
#         impact_engine.find_affected_by_function(

#             "controllers/userController.js",

#             "getAllUsers"
#         )
#     )

#     print(
#         json.dumps(
#             impact,
#             indent=2
#         )
#     )

#     # ==========================================================
#     # CONTEXT EXTRACTOR TEST
#     # ==========================================================

#     from ai_reviewer.context.context_extractor import (
#         ContextExtractor
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 CONTEXT EXTRACTOR")
#     print("=" * 80)

#     extractor = ContextExtractor(

#         graph=graph,

#         project_root=TARGET_DIR
#     )

#     context = extractor.extract_context(
#         impact
#     )

#     print(
#         json.dumps(
#             context,
#             indent=2
#         )
#     )

#     # ==========================================================
#     # REVIEW PROMPT TEST
#     # ==========================================================

#     from ai_reviewer.prompts.review_prompt_builder import (
#         ReviewPromptBuilder
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 REVIEW PROMPT")
#     print("=" * 80)

#     prompt_builder = ReviewPromptBuilder()

#     prompt = prompt_builder.build_prompt(

#         impact_result=impact,

#         context_result=context
#     )

#     print(prompt)

#     # ==========================================================
#     # AI REVIEW TEST
#     # ==========================================================

#     from ai_reviewer.reviewers.reviewer_factory import (
#         ReviewerFactory
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 AI REVIEW")
#     print("=" * 80)

#     reviewer = ReviewerFactory.create(
#         "groq"
#     )

#     review = reviewer.generate_review(
#         prompt
#     )

#     # ==========================================================
#     # PARSE REVIEW
#     # ==========================================================

#     from ai_reviewer.reviewers.review_parser import (
#         ReviewParser
#     )

#     parser = ReviewParser()

#     parsed_review = parser.parse(
#         review
#     )

#     print(

#         json.dumps(

#             parsed_review,

#             indent=2
#         )
#     )

#     # ==========================================================
#     # CHANGE ANALYZER TEST
#     # ==========================================================

#     from ai_reviewer.impact.change_analyzer import (
#         ChangeAnalyzer
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 CHANGE ANALYZER")
#     print("=" * 80)

#     change_analyzer = ChangeAnalyzer(
#         graph=graph,
#         repo_path=TARGET_DIR,
#         function_index=GLOBAL_BUILDER.function_index
#     )

#     diff_text = (
#         change_analyzer.get_git_diff()
#     )

#     changes = (
#         change_analyzer.analyze_changes(
#             diff_text
#         )
#     )

#     print(

#         json.dumps(

#             changes,

#             indent=2
#         )
#     )

#     # ==========================================================
#     # AUTONOMOUS REVIEW ORCHESTRATOR
#     # ==========================================================

#     from ai_reviewer.orchestrator.review_orchestrator import (
#         ReviewOrchestrator
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 AUTONOMOUS REVIEW PIPELINE")
#     print("=" * 80)

#     orchestrator = ReviewOrchestrator(

#         graph=graph,

#         project_root=TARGET_DIR,

#         function_index=GLOBAL_BUILDER.function_index,

#         provider="groq"
#     )

#     results = orchestrator.run()

#     print("\n")
#     print("=" * 80)
#     print("🔥 FINAL REVIEW RESULTS")
#     print("=" * 80)

#     print(
#         json.dumps(
#             results,
#             indent=2
#         )
#     )

#     # ==========================================================
#     # FIX GENERATION TEST
#     # ==========================================================

#     from ai_reviewer.fixes.fix_generator import (
#         FixGenerator
#     )

#     print("\n")
#     print("=" * 80)
#     print("🔥 FIX GENERATION")
#     print("=" * 80)

#     reviewer = ReviewerFactory.create(
#         "groq"
#     )

#     fix_generator = FixGenerator(
#         reviewer
#     )

#     latest_review = (
#         results[0]["reviews"]
#     )

#     # latest_context = context

#     latest_context = (
#         results[0]["context"]
#     )

#     fixes = (
#         fix_generator.generate_fixes(

#             review_results=latest_review,

#             context_result=latest_context,

#             changes=changes
#         )
#     )

#     print(

#         json.dumps(

#             fixes,

#             indent=2
#         )
#     )


