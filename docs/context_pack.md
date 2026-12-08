# Context pack and change check

Two MCP tools that give a coding agent the blast radius of a change: what it needs to read before
editing, and what to verify after.

| Tool | When | What it returns |
|---|---|---|
| `mcp_context_pack` | before editing | For each function to change: its exact source, the lines where callers use it, what it depends on (callee signatures, class chain, where each `self.<attr>` is set), other functions repeating its code, and the source of tests that exercise it. |
| `mcp_check_change` | after editing | The functions the change touched, their callers, copies of the changed code you did not update, the existing tests that reach the change, and the result of running **only those tests**. A test that fails is re-run on a clean checkout of `HEAD`, so failures that were already there are not blamed on the change. |

Measured on SWE-bench Verified: a pipeline built on these two steps solved 17 of 30 clean tasks
against stock OpenHands' 9 with the same model, at 27% of the input tokens; the test selection caught
42 of 54 real breaking patches while running a median 2% of the test files.

Languages: Python, JavaScript, TypeScript and Java. Two modes:

- **Graph only (no model, no key), every language:** you name the functions (`targets`), or the
  change is already made (`mcp_check_change`).
- **From an issue, every language:** `mcp_context_pack(issue=...)` lets the engine find the
  functions first. This needs the extra packages in `requirements-locate.txt` and a Gemini key.

How often the issue mode finds the right code (a right function among its top 6 / every function
the real fix changed in its top 6):

| Language | Tasks | At least one right | All of them |
|---|---|---|---|
| Python (SWE-bench Verified) | 134 | 79% | 66% |
| JavaScript (SWE-bench Multimodal: Chart.js, marked, p5.js, react-pdf) | 57 | 67% | 32% |
| TypeScript, Java | -- | not measured (no task set yet); works end to end | |

JavaScript is lower mostly on Chart.js and react-pdf, where the issues are screenshots of a visual
bug: the picks land next to the right code (`BarController.draw` for `BarElement.draw`). When you
know where the change goes, `targets` skips this step entirely.

Targets look like `file::function` or `file::Class.method` in every language:
`src/pricing.py::discount`, `src/Instance.ts::Marked.use`,
`src/main/java/shop/Pricing.java::Pricing.discount`.

`mcp_check_change` runs the selected tests with the project's own runner:

| Project | Command it runs |
|---|---|
| Python | `python -m pytest -q -p no:cacheprovider -rfE <files>` |
| JS / TS with vitest | `npx vitest run <files>` |
| JS / TS with jest | `npx jest --ci <files>` |
| JS / TS with mocha | `npx mocha <files>` |
| JS / TS, none of those | `node --test --test-reporter=tap <files>` (Node 22.18+ runs `.ts` directly) |
| Java with `pom.xml` | `mvn -q test -Dtest=<TestClasses>` (or `mvnw`) |
| Java with `build.gradle` | `gradle test --tests <TestClass> ...` (or `gradlew`) |

The runner is read from `package.json`, `pom.xml` or `build.gradle`. Set `MCP_TEST_COMMAND` to
override it: `{files}` is replaced by the test file paths, `{classes}` by Java test class names.

## 1. Install

You need Python 3.10+ and git.

```bash
git clone <this repository> blast-radius
cd blast-radius
python -m venv .venv
```

Activate it: `.venv\Scripts\activate` on Windows, `source .venv/bin/activate` on macOS/Linux.

```bash
pip install -r requirements.txt
```

For the issue mode as well (about 2 GB, CPU is enough):

```bash
pip install -r requirements-locate.txt
```

## 2. Check it works

From `src/`:

```bash
python tests/test_context_pack.py
```

It should end with `ALL 66 CONTEXT PACK TESTS PASSED`. It needs `pytest` available to the `python`
on your PATH (or `TEST_PYTHON` set to a Python that has it), and Node 22.18+ for the JS/TS runs.

## 3. Try it from the command line

From `src/`, against any Python, JavaScript, TypeScript or Java project in git:

```bash
python api/context_pack.py pack --repo /path/to/project --target "pkg/module.py::Class.method"
```

```bash
python api/context_pack.py check --repo /path/to/project --run-tests
```

`check` reads the project's uncommitted change (`git diff HEAD`). Pass `--diff-file` to check a
patch file instead. The first call indexes the project; later calls only re-read changed files.

## 4. Connect it to your agent

Use absolute paths. Use the Python from the virtual environment you created in step 1.

### Claude Code

Run this inside your project folder:

```bash
claude mcp add blast-radius --scope project -e MCP_SURFACE=lean -e MCP_REPO_PATH=/path/to/project -e SEMANTIC_INDEX_TESTS=1 -- /path/to/blast-radius/.venv/bin/python /path/to/blast-radius/src/api/mcp_server.py
```

On Windows the Python is at `.venv\Scripts\python.exe`.

### Claude Desktop, Cursor, Windsurf and other MCP clients

Add this to the client's MCP configuration file (`claude_desktop_config.json`, `.cursor/mcp.json`, ...):

```json
{
  "mcpServers": {
    "blast-radius": {
      "command": "/path/to/blast-radius/.venv/bin/python",
      "args": ["/path/to/blast-radius/src/api/mcp_server.py"],
      "env": {
        "MCP_SURFACE": "lean",
        "MCP_REPO_PATH": "/path/to/project",
        "SEMANTIC_INDEX_TESTS": "1",
        "MCP_TEST_COMMAND": "/path/to/project/.venv/bin/python -m pytest -q -p no:cacheprovider -rfE {files}"
      }
    }
  }
}
```

Restart the client. The tools appear as `mcp_context_pack`, `mcp_check_change`, `mcp_locate`,
`mcp_find_symbols`, `mcp_skeleton`, `mcp_query_context`, `mcp_tests_for` and `mcp_impact_analysis`.

### Settings

| Variable | Needed | What it does |
|---|---|---|
| `MCP_REPO_PATH` | yes | The project to work on. It is indexed on the first tool call. |
| `MCP_SURFACE=lean` | recommended | The short tool set with plain-text answers, made for agents. |
| `SEMANTIC_INDEX_TESTS=1` | recommended | Indexes tests in every language, which the tools need. If it is missing, the tools switch it on and rebuild once. |
| `MCP_TEST_COMMAND` | optional | Overrides the runner picked from the project (table above), with `{files}` where the file list goes. Useful for Python when the project's dependencies live in its own virtual environment: point it at that Python. |
| `GEMINI_API_KEY` | issue mode only | Gemini API key for locate. `VERTEX_PROJECT_ID` with `VERTEX_LOCATION` uses Vertex AI instead. |
| `MCP_LOCATE_RERANK` | optional | Accurate mode for locate, for example `gemini-3.1-pro-preview`: about twice the tokens, and the right functions found more often (66% to about 74% on 134 tasks). |

## 5. Use it

Tell the agent how to work, for example in `CLAUDE.md` or your first message:

> Before changing code, call `mcp_context_pack` with the issue (or with
> `targets="file.py::function"` if you know where the change goes) and work from what it returns
> instead of opening whole files. After editing, call `mcp_check_change`. Fix anything it reports as
> broken, and look at every place it says repeats the code you changed.

What the answers look like, on the `requests` library:

```text
> mcp_context_pack(targets="src/requests/sessions.py::Session.request")

File: src/requests/sessions.py
Function: Session.request
Lines: 557-653
    (the exact source)
Used by callers at:
  src/requests/api.py:71 (in request): return session.request(method=method, url=url, **kwargs)
  src/requests/sessions.py:671 (in get): return self.request("GET", url, params=params, **kwargs)
Calls:
  def prepare_request(self, request: Request) -> PreparedRequest:   (src/requests/sessions.py)
  def send(self, request: PreparedRequest, **kwargs: Any) -> Response:   (src/requests/sessions.py)
Class chain: Session(SessionRedirectMixin) -> SessionRedirectMixin
Existing tests exercising it (30 found), first 2:
    (their source)
```

```text
> mcp_check_change()        # after changing method.upper() to method.lower() in prepare_request

Changed: src/requests/sessions.py :: Session.prepare_request
  called from: src/requests/sessions.py :: request
Test files to run: tests/test_requests.py
The same code also appears in places this change did not touch (a fix may be needed there too):
  src/requests/sessions.py :: Session.request (line 557): still contains a line you changed: method=method.upper(),
```

## Limits

- Finding the functions from the issue text alone is measured on Python and JavaScript only (table
  above). TypeScript and Java work the same way but have no task set to measure them on yet.
- Tested on real projects: requests and SWE-bench tasks (Python), Chart.js (JavaScript), marked
  (TypeScript), spring-petclinic (Java). JS and TS test runs were checked with Node's built-in
  runner; Maven and Gradle with live builds of spring-petclinic (a breaking edit to `Owner.addPet`:
  both ran only the 5 selected test classes and reported the same 36 broken tests).
- If a test command fails before any test runs (a build or setup problem, such as a Gradle
  toolchain asking for a Java version you do not have), the answer says the tests did not run and
  shows the error, instead of a verdict.
- Tests are selected within 2 calls of the changed function, or by import. A test reached only
  through a long chain is missed: on the 54 breaking patches, 12 were missed this way, 8 of them one
  pylint test 9 calls away.
- Tests run in your environment with your command. Failures are read from the output of pytest,
  node --test, jest, vitest, Maven or Gradle; with another runner you get the exit code and the
  output's last lines. Django's own runner takes module labels instead of file paths, so on Django
  use `run_tests=false` and run the listed files yourself.
- Monorepos: each package's tests run from its own folder with the runner in its own
  `package.json`; Maven and Gradle sub-modules run from the root build (`-pl <module> -am`,
  `:<module>:test`). The clean-`HEAD` comparison links every `node_modules` folder into the
  temporary checkout. If the clean copy still cannot run the tests, the answer says it could not
  compare, instead of guessing which failures are yours.
- The clean-`HEAD` comparison uses a temporary `git worktree`. Your working tree is never modified.
