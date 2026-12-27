# Marker and project reference

This reference lists every marker field and `pyproject.toml` setting. Declare inputs
beside tests, then use *defaults* (settings added to every scoped case) and *bundles*
(named, reusable sets of declarations) in `pyproject.toml` to share declarations. If
you're setting up pytest-telescope for the first time, start with the
[quickstart](index.md). [Ordinary and Bubblewrap execution](bubblewrap.md) describes the
sandbox, and [declarations, inventory and reuse](execution-contract.md) explains how
results are cached.

## Markers beside cases

```python
import pytest


@pytest.mark.telescope(inputs=["data/red.json"], bundles=["pricing"])
def test_red(): ...
```

| Marker field | Meaning |
| --- | --- |
| `inputs=["path", "data/*.json"]` | Explicit project paths, directories, and globs for files the [dependency graph](#dependency-graph) cannot discover, such as data files. Makes the case scoped, including when empty. |
| `bundles=["pricing"]` | Reusable project declarations. Also makes the case scoped, including when empty. |
| `distributions=["core"]` | Select configured `pep621-static-v1` or `editable-v1` project distributions. Also makes the case scoped, including when empty. |
| `env=["OPTIONAL_FEATURE"]` | Forward and key named environment variables for this scope. Also makes the case scoped, including when empty. |
| `tools=["frontend"]` | Select registered frozen tool/runtime closures. Also makes the case scoped, including when empty. |
| `absent=["app/local_override.json"]` | Assert explicit paths are absent in the source project; does not make a case scoped. |
| `cache=False` | Never reuse or record success for this case; does not make a case scoped. |
| `telescoped=False` / `telescoped=True` | Opt out to ordinary execution, or opt in when `default_scoped = false` or inside an opted-out scope. `telescoped=False` cannot be combined with `inputs`, `bundles`, `distributions`, `env`, `tools` or `absent` (`cache` is allowed) in the same call. |

There is no `git` field: frozen Git history is not supported.

By default every case in a configured suite is scoped, and the
[dependency graph](#dependency-graph) supplies its Python imports and `conftest.py`
fixtures. A case opted out with `telescoped=False` is ordinary: it runs in an ordinary
pytest session every time, with no sandbox and no cache. With `default_scoped = false` or
`enabled = false`, a case without `telescoped=True` or an `inputs`, `bundles`,
`distributions`, `env` or `tools` field on or above it is ordinary; project defaults alone
do not make it scoped. A scoped case sees exactly the union of its discovered files,
inherited declarations, defaults, containing test source and configuration, read-only, in
a [Bubblewrap view](bubblewrap.md). Each actual parametrized item is a separate unit.

Use direct `pytest.mark.telescope(...)` calls with literal lists of strings and booleans.
Supported locations are function/class decorators, module/class `pytestmark`, and
`pytest.param(..., marks=...)` inside literal parametrization declarations. Do not use
marker aliases, generated telescope markers, computed arguments, or factory functions.
Ordinary parameter values and item identities still come from real pytest collection.

## Additive inheritance

```python
import pytest

pytestmark = pytest.mark.telescope(bundles=["application"])


@pytest.mark.telescope(inputs=["data/common.json"])
class TestParsing:
    @pytest.mark.telescope(inputs=["data/valid.json"])
    def test_valid(self): ...
```

`test_valid` can read the application bundle, `data/common.json`, `data/valid.json`,
project defaults, its containing test file and configuration. Module, class, function
and parameter markers add together; a marker cannot remove inherited files or environment names. Any inherited
`cache=False` disables caching. A module-level `bundles` field scopes all its cases, even
functions with no individual marker (relevant when `default_scoped = false`), and keeps
the module's import off the host.

Environment names compose in the same places. For example:

```python
pytestmark = pytest.mark.telescope(env=["MODULE_FEATURE"])


@pytest.mark.telescope(env=["CLASS_FEATURE"])
class TestVariants:
    @pytest.mark.telescope(env=["FUNCTION_FEATURE"])
    @pytest.mark.parametrize(
        "value", [pytest.param("a", marks=pytest.mark.telescope(env=["PARAM_FEATURE"]))]
    )
    def test_variant(self, value): ...
```

The parameter receives all four names plus its defaults, bundles and global names.
Another case does not receive `PARAM_FEATURE` unless it declares or inherits it.

Inheritance follows the actual collected case's module, applicable class ancestry and
defining test function. A normally inherited method can therefore inherit declarations
from its defining base class and other applicable classes in the method resolution
order; its source owner need not be a prefix of the collected subclass's name.
These declarations must still belong to the case's containing test source.

A marker inside a literal `pytest.param` belongs only to that alternative in its
enclosing parametrization dimension. Class-level and function-level dimensions compose,
including stacked dimensions and dimensions with several argument names. Equal values,
duplicate or explicit parameter IDs, and the enclosing class/function name do not make
two alternatives interchangeable. A marks list does not change which alternative owns
its Telescope declaration. An unmarked alternative receives no declaration from its
marked sibling.

Authenticating a literal call does not authorize moving its resulting Mark to another
case. For example, if `test_left` declares `left.txt` and sibling `test_right` declares
`right.txt`, appending `test_left.pytestmark` to `test_right.pytestmark` is unsupported,
even when the Mark is unchanged and both functions occupy the same source file.
Put shared declarations on their legitimate module/class ancestor or repeat a direct
literal declaration on each consumer instead. Such an unrelated declaration is refused
before it can change the consumer's route, inputs, metadata, environment, absence
assertions or cache policy.

Every applicable declaration remains required, including explicit empty scope lists
and inherited `cache=False`. Missing required declarations and invalid extra
declarations both refuse; ignoring the extra marker is not a supported recovery.
The [collection agreement](execution-contract.md#static-discovery-and-real-pytest-agreement)
defines ownership validation and collection-profile limits.

Keep shared import-time and parametrization dependencies in each consumer's scope.
Collection of wholly scoped modules runs with the union of their potential scopes; an
individual execution never borrows another case's inputs. Each execution must collect
the same containing-file case inventory as discovery before running its selected case.

## Imported helpers with declarations

An imported Python helper may contain its own supported literal Telescope markers.
The [dependency graph](#dependency-graph) adds the helper module, its package
initializers, and the Python modules they import; data files the helper reads remain
explicit declarations. For example, a helper can declare an input for its own tests:

```python
# helpers/support.py
from pathlib import Path

import pytest

pytestmark = pytest.mark.telescope(inputs=["data/helper-only.txt"], env=["HELPER_OPTION"])


def answer():
    return Path("data/answer.txt").read_text().strip()
```

Its consumer declares only the data file that the imported helper reads; `helpers/__init__.py`
and `helpers/support.py` are discovered from the import:

```python
# tests/test_consumer.py
import pytest

pytestmark = pytest.mark.telescope(inputs=["data/answer.txt"])

from helpers.support import answer


def test_answer():
    assert answer() == "42"
```

The helper's marker call is authenticated against its exact frozen Python source.
Importing it neither collects the helper's tests nor grants `data/helper-only.txt` or
`HELPER_OPTION` from that marker to the consumer. The helper's own environment values
are not forwarded or keyed merely by import. Only declarations inherited by the actual
consumer case add to its scope and policy. A consumer that reads `HELPER_OPTION` declares
or inherits it independently. A foreign helper marker cannot be attached to that case
as another grant.

Resources read during import remain explicit dependencies; imports that the static graph
cannot resolve need [dependency-graph edges](#dependency-graph). The
same [literal syntax](execution-contract.md#static-discovery-and-real-pytest-agreement)
and [parse budget](execution-contract.md#static-parse-budget) apply to readable helpers,
which `plan` checks as `run` does; computed, dynamically created and modified inherited
markers remain unsupported. Relative leaf links retain the existing requirement to
declare their exact destination.

## Project configuration

Use `pyproject.toml` and run from its directory:

```toml
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]
env = ["FEATURE_VARIANT"]

[tool.pytest_telescope.defaults]
inputs = ["tests/data/shared.json"]
env = ["SHARED_FEATURE"]

[tool.pytest_telescope.bundles.application]
inputs = ["app/templates"]
absent = ["app/local_override.json"]
env = ["PARSER_FEATURE"]
```

| Table or field | Meaning |
| --- | --- |
| `test_roots` | Static test-source discovery roots; default `["."]`. Real pytest inventory includes new files and cases before accepting hits. |
| `env` | Explicit host environment names to forward into scoped sandboxes and key, including presence/absence. Reserved runtime/protocol names are rejected. Ordinary sessions inherit the whole environment. |
| `defaults` | Shared `inputs`, `bundles`, `distributions`, `env`, `tools`, `absent`, and `cache` policy. Adds support to scoped cases without making unmarked cases scoped. |
| `bundles.NAME` | Reusable `inputs`, nested `bundles`, `distributions`, `env`, `tools`, and `absent` lists. Cycles and unknown names are errors. |
| `tools.NAME` | Exactly `format="frozen-tool-v1"` and a project-relative `manifest` JSON path. Registration alone does not scope a case. |
| `dependency_graph` | Static Python import and fixture discovery, enabled by default. See [Dependency graph](#dependency-graph). |
| `hygiene` | Optional declarative dependency-graph hygiene ratchets enforced by `python -m pytest_telescope check`. See [Dependency-graph hygiene](#dependency-graph-hygiene). |

Containing test source and configuration are automatic inputs. With the dependency graph
enabled (the default), application modules, package initializers, `conftest.py` files,
and imported helpers are discovered; scoped cases explicitly declare non-Python resources
and anything the graph cannot resolve.

## Dependency graph

pytest-telescope parses project Python source with `ast`, without importing it, and adds
to each scoped case every project file it reaches:

- the test file's transitive imports, including ancestor package `__init__.py` files and
  literal `importlib.import_module("pkg.mod")` and `__import__("pkg.mod")` calls;
- applicable `conftest.py` files and the fixtures the test requests through parameters,
  `@pytest.mark.usefixtures`, `autouse=True`, or literal `pytest_plugins`;
- for each referenced function, class, or fixture, the definitions it in turn references,
  so a lazy import inside an uncalled function is not included.

Imports are resolved under `python_roots`; imports that resolve outside the project, such
as installed packages, add nothing. Run
`python -m pytest_telescope deps [target ...]` (each target `path/test.py` or
`path/test.py::name`) to print the resolved inputs and why each was included, and
`python -m pytest_telescope plan` to list the inputs of every test file
([format](#inputs-in-the-static-plan)). The
[execution contract](execution-contract.md#cached-definition-dependency-graph) describes
graph nodes, caching, and snapshots in detail.

Declare manually what static analysis cannot see:

| Dependency | Declaration |
| --- | --- |
| Data or other non-Python files read by the test, fixtures, or imported code | `inputs` or `bundles` on the marker, `defaults`, or a bundle; or an `edges` entry on the code that reads it |
| Module names computed at runtime, or Python files run by a child process | `edges` from the calling definition to the target file or definition |
| A test, class, or file that must run as ordinary pytest | `@pytest.mark.telescope(telescoped=False)` or an `overrides` entry with `telescoped = false` |

```toml
[tool.pytest_telescope.dependency_graph]
enabled = true
default_scoped = true
python_roots = ["src", "."]
cache_dir = ".pytest-telescope/dep_graph"

[tool.pytest_telescope.dependency_graph.edges]
"pkg/runner.py::spawn" = ["pkg/worker.py::main", "data/template.txt"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_network.py"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_render.py::test_page"]
inputs = ["data/page.html"]
```

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | `false` disables static discovery; only cases with explicit scope fields are scoped, and they declare all their project files, including Python source. `telescoped=True` then requires explicit scope fields. |
| `default_scoped` | `true` | Every test in a configured suite is scoped unless opted out. `false` keeps discovery for cases scoped by `telescoped=True` or explicit scope fields, and leaves the rest ordinary. |
| `python_roots` | inferred | Project directories used to resolve absolute imports. Entries must be existing, non-symlinked, non-excluded project directories. When omitted: each suite's `pythonpath` entries, non-root suite roots, `src` if it exists, and `"."`. |
| `include_conftest` | `true` | Include applicable `conftest.py` files and their closure. |
| `cache` | `true` | `false` bypasses reading and writing the dependency-graph cache, as `--no-cache` does. |
| `cache_dir` | `<cache_dir>/dep_graph` | Shared cache location, relative to the project root or absolute. `--dep-graph-cache-dir` and the `dep_graph_cache_dir` Python keyword take precedence. Cannot be the project root. |
| `edges` | `{}` | Maps a source node (`path.py::<module>`, `path.py::name`, or `path.py::Class.method`) to direct targets: Python nodes or non-Python paths and globs. Every case that reaches the source inherits the targets and their closure. |
| `overrides` | `{}` | Keyed by `path.py` or `path.py::name`. Accepts `telescoped`, `discover` (`false` disables discovery for the target), `inputs`, `edges`, `bundles`, `distributions`, `env`, `tools`, `absent`, and `cache`. `telescoped = false` cannot be combined with non-empty `inputs`, `edges`, `bundles`, `distributions`, `env`, `tools` or `absent` (`discover` and `cache` are allowed). |

Discovered files remain subject to the
[one-path rule](bubblewrap.md#one-path-for-every-file) like declared inputs.
A configuration change invalidates all scoped cases; a bundle input change invalidates
its consumers. Ordinary cases always run, so nothing invalidates them.

Inputs are project-relative. A declared input that is missing or points outside the
project is an error. `absent` checks that a path does not exist in the source checkout.
Creating that file is a validation error even when a cached result exists.
A leaf symlink must use relative target text, with its destination in the effective
scope. Directory symlinks fail unless an explicitly selected frozen tool binds the
exact link and pinned target as described below. Special files and unsupported paths
still fail explicitly.

Declarations cannot name version-control metadata (`.git`, `.hg`, `.svn`), telescope
state (`.pytest-telescope` and an explicit in-project cache directory), pytest/bytecode
caches (`.pytest_cache`, `__pycache__`), or host Python environments (`.venv`, `venv`, a
directory with a validated `pyvenv.cfg`, a conda-style directory with a `conda-meta`
directory, or a link to either). Discovery skips such directories too. Hidden and Git-ignored files can be declared.
pytest-telescope never walks or hashes undeclared project files for the current input
contract.

The default suite keeps pytest settings in `[tool.pytest.ini_options]`.
[Independent suites](scoped-execution.md) may declare other supported configuration formats. Forwarding environment names is not a secret-distribution mechanism.
Only named user variables are forwarded; runtime-controlled variables remain reserved.
Each `env` is a literal list of at most 4,096 nonempty identifiers of at most 4,096
characters each. `PYTHONPATH`, `PYTHONHOME`, `PYTEST_ADDOPTS`, `PYTEST_PLUGINS`,
`PYTEST_DISABLE_PLUGIN_AUTOLOAD`, `PATH`, `HOME`, `TMPDIR`,
`PYTHONDONTWRITEBYTECODE`, and names beginning `TELESCOPE_` are reserved.
Every declaration route rejects these names before any session starts, whether the
invoking variable is absent, empty or populated: top-level `env`, defaults, every
bundle (including unused and nested bundles), and module, class, function and parameter
markers. The Python API raises `DeclarationError`; the CLI reports
`declaration_error` with exit status 4. A declaration cannot replace a fixed setting.
The invoking environment is captured once. Absence, an empty value and a nonempty value
are distinct; a change invalidates only consumers of that name, except that top-level
`env` names apply to every scoped case. Defaults add names to scoped cases but do not
scope an ordinary case. List any import, parametrization and collection dependency in
every consumer's shared declarations. The scoped discovery union is never an execution
environment. No raw values are recorded in summaries, worker requests, cache records or
normal diagnostic logs. Ordinary sessions retain the inherited environment.

### Inputs in the static plan

`python -m pytest_telescope plan` lists both the project files that each test file's scoped
cases can read through the dependency graph and the inputs declared by each literal marker,
without importing project code.

In `dependency_graph`, `file_inputs` maps every test file to a sorted list of paths. Test
files that read many of the same files would each repeat them, so a set of paths that several
test files read in common is stored once in `dependency_graph.shared_inputs`, under an id
derived from its contents. `dependency_graph.file_shared` maps each test file that reads such
sets to their ids, and that test file's `file_inputs` list holds only the paths it reads on
its own.

This excerpt of a real plan for three test files is abbreviated: `...` stands for the rest of
the shared set, and the printed plan puts every path on its own line.

```text
"dependency_graph": {
  "file_inputs": {
    "tests/test_export.py": ["tests/test_export.py"],
    "tests/test_parse.py": ["tests/test_parse.py"],
    "tests/test_render.py": ["pkg/render.py", "tests/test_render.py"]
  },
  "file_shared": {
    "tests/test_export.py": ["4ac45f17c835232c"],
    "tests/test_parse.py": ["4ac45f17c835232c"],
    "tests/test_render.py": ["4ac45f17c835232c"]
  },
  "shared_inputs": {
    "4ac45f17c835232c": ["pkg/__init__.py", "pkg/core.py", "pkg/parts/__init__.py", ..., "tests/conftest.py"]
  }
}
```

`declarations` uses the same shared-set form for declared inputs (such as expanded directories
and bundles). Each declaration row lists the paths declared on its own in `own_inputs`. A set
of paths that several declarations share is stored once at the top level of the plan in
`declaration_shared_inputs`, under an id derived from its contents, and each declaration row
that uses such sets names their ids in `shared` (omitted from rows that use none).

This abbreviated excerpt shows two declarations that share one large bundle (`...` stands for
the rest of the shared set, and the printed plan puts every path on its own line):

```text
"declaration_shared_inputs": {
  "7568839f90b66368": ["data/bundle/item_000.json", "data/bundle/item_001.json", ..., "data/bundle/item_043.json"]
},
"declarations": [
  {
    "absent": [],
    "cache": true,
    "env": [],
    "file": "tests/test_export.py",
    "line": 4,
    "own_inputs": ["data/export.json"],
    "route": "scoped",
    "scope": ["test_export"],
    "shared": ["7568839f90b66368"],
    "tools": []
  },
  {
    "absent": [],
    "cache": true,
    "env": [],
    "file": "tests/test_render.py",
    "line": 4,
    "own_inputs": [],
    "route": "scoped",
    "scope": ["test_render"],
    "shared": ["7568839f90b66368"],
    "tools": []
  }
]
```

A test file's discovered inputs are its `file_inputs` list together with the paths of every
set that `file_shared` names for it. A declaration's inputs are its `own_inputs` list together
with the paths of every set that its `shared` list names in `declaration_shared_inputs`. Each
set's id is 16 hexadecimal digits derived from its sorted paths, so a set that does not change
keeps its id from one plan to the next. If two different sets in either table ever had the
same id, the plan is refused as an infrastructure failure (exit status 3) instead of merging
them.

A set is shared only when that makes the plan at least 1 KiB shorter, counting the id and the
`file_shared` or `shared` entry that each reader adds. A real shared set therefore holds
dozens of paths or more (each example above holds 44), and sharing never makes a plan longer.
When test files share too little for that, `dependency_graph` has neither `file_shared` nor
`shared_inputs`, and `file_inputs` lists every test file's inputs in full. Likewise, when
declarations share too little for that, the plan has neither `declaration_shared_inputs` nor
`shared` on any declaration row, and `own_inputs` lists every declaration's inputs in full.

From Python, `pytest_telescope.plan.resolved_inputs(plan, "tests/test_parse.py")` returns the
sorted discovered inputs of one test file, and
`pytest_telescope.plan.resolved_declaration_inputs(plan, declaration)` returns the sorted
declared inputs of one row from `plan["declarations"]`, from either the dictionary `make_plan`
returns or the parsed output of `plan`.

`python -m pytest_telescope deps` keeps each target's `inputs` and `provenance` expanded even
when invoked without explicit targets. Because `provenance` maps every reached file to a
dependency chain starting at that target (accounting for most of the untargeted output),
sharing only `inputs` would leave `deps` growing with targets times closure size while
breaking its schema, and deduplicating target-rooted provenance chains would require a
separate format. Use `plan` for a compact whole-project input map, pass explicit targets to
`deps` when inspecting why specific files or tests include their inputs, or pass
`deps --blast-radius [--top N]` to rank production Python modules by reverse reachability
across scoped test files.

### Dependency-graph hygiene

Optional `[tool.pytest_telescope.hygiene]` settings enforce architectural ratchets directly
on the static definition-level dependency graph via `python -m pytest_telescope check`.
Invalid keys, types, negative integers, fractions outside `(0.0, 1.0]`, empty layer names
or `sources`, unknown suite names in `conftest_max_files`, and malformed `file.py::symbol`
references fail configuration loading with `DeclarationError` (CLI exit status 4). The
[dependency-graph hygiene report](dependency-hygiene.md) derives the invalidation cost
model and worked ratcheting scenarios.

```toml
[tool.pytest_telescope.hygiene]
max_scc_files = 0
max_scc_defs = 0
allow_cross_package_scc = false
forbid_scc_files = ["src/core/**"]
max_blast_radius_files = 20
max_blast_radius_fraction = 0.25

[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 8
integration = 15

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/core/types.py" = 80
"src/core/errors.py" = 0.9
"src/core/config.py" = { max_files = 50, max_fraction = 0.6 }

[[tool.pytest_telescope.hygiene.layers]]
name = "core"
sources = ["src/core", "src/shared/contracts.py::Validator"]
max_files = 6
forbid = ["src/plugins", "src/cli/**"]
```

| Key | Default | Meaning |
| --- | --- | --- |
| `max_scc_files` | unset | Non-negative integer ceiling on distinct files in any multi-file definition-level strongly connected component (SCC) across all `python_roots` and manual `edges` (`0` forbids all multi-file cycles). |
| `max_scc_defs` | unset | Non-negative integer ceiling on definitions in any multi-file definition-level SCC (`0` forbids all multi-file cycles). |
| `allow_cross_package_scc` | `true` | When `false`, fails if any multi-file SCC spans more than one configured `python_roots` directory or top-level package under a root, reporting a shortest boundary-crossing witness cycle. |
| `forbid_scc_files` | `[]` | Project-relative file paths or globs that must never participate in a multi-file SCC; violations report SCC file/definition counts and a shortest witness cycle through the matched file. |
| `conftest_max_files` | `{}` | Maps a configured suite name or `"*"` fallback to a non-negative integer ceiling on the static definition-level file closure of that suite's applicable `conftest.py` files, reporting top outgoing fan-out edges when exceeded. |
| `layers` | `[]` | List of `[[tool.pytest_telescope.hygiene.layers]]` tables, each with unique non-empty `name`, non-empty `sources` (project-relative file/directory paths, globs, or `file.py::symbol` references), optional non-negative `max_files`, and optional `forbid` (paths, directory prefixes, globs, or `file.py::symbol` nodes). Violations report exact shortest definition-level witness paths (`a.py::fn -> b.py::cls -> c.py::target`) or top fan-out contributors. |
| `max_blast_radius_files` | unset | Non-negative integer ceiling on how many scoped test files may include any non-overridden production Python module in their effective closure. |
| `max_blast_radius_fraction` | unset | Number in `(0.0, 1.0]` bounding the fraction of scoped test files invalidated by any non-overridden production Python module. |
| `blast_radius_overrides` | `{}` | Maps an exact file path or glob (exact path wins over globs; longest literal prefix breaks glob ties) to a non-negative `int` file ceiling, a `float` fraction ceiling in `(0.0, 1.0]`, or `{ max_files = ..., max_fraction = ... }`, replacing the global blast-radius ceiling(s) for matched production modules. |

`python -m pytest_telescope check [--suite NAME]... [--no-cache] [--dep-graph-cache-dir PATH] [--strict-tighten]`
evaluates all configured rules, records tightenable headroom whenever a measured value lies
strictly below its configured ceiling, and exits `0` when green, `1` on a rule violation
(or un-tightened slack under `--strict-tighten`), `3` on infrastructure failure, and `4` on
invalid configuration or arguments. When `[tool.pytest_telescope.hygiene]` is omitted,
`check` reports `configured: false` and `ok: true` with baseline repository summary
metrics and exits `0`.

## Frozen tools

A *frozen tool* is an existing installation outside the project, such as a Node runtime
or an installed package, whose exact files are pinned in a manifest. Register a
manifest, then select it beside its consumers:

```toml
[tool.pytest_telescope.tools.frontend]
format = "frozen-tool-v1"
manifest = "tool-locks/frontend.json"

[tool.pytest_telescope.bundles.frontend]
tools = ["frontend"]
```

```python
@pytest.mark.telescope(tools=["frontend"])
def test_frontend(): ...
```

`tools` is a literal list of registered names. Module, class, function and parameter
lists add together with defaults and bundles; repeated names deduplicate and normalize
lexically. `tools=[]` still scopes a case and cannot remove inherited tools. Defaults
and registration alone leave ordinary cases ordinary. Unknown names, fields, unsupported
versions and mutated declarations refuse. There is no new run argument or environment
forwarding channel.

Before this opt-in, a project link such as `node_modules -> /opt/frontend-install`
cannot be declared as an external directory input. With `tools=["frontend"]`, a manifest
may pin that exact link text, a complete installation tree at `/opt/frontend-install`
and its lock-file correspondence. The scoped view then retains the actual `node_modules`
symlink at its place below `/project`, exposes only its pinned target read-only, and also
shows the tree at `/tools/frontend/install` for a root named `install`. The link is
automatically included; an input at or below it requires the selected binding. Omitting
the tool retains the existing refusal. This does not make other external links readable.

Use the [exact manifest reference](bubblewrap-api.md#frozen-tool-manifest)
and its [complete data example](bubblewrap-api.md#a-complete-data-only-example).
Manifests describe existing bytes and explicit runtime dependencies. They do not install
tools, run a package manager, infer arbitrary imports or rewrite a caller's script.
An unchanged `#!/usr/bin/env node` command needs the actual pinned env, Node, command map
and native runtime. A browser additionally needs its complete declared executable,
subprocess and resource closure; support is not inferred from a browser name or version.

The [selected tool view](bubblewrap.md#frozen-tools-and-runtime-files)
can narrow native library search directories and control command lookup. Effective `env`
names that conflict with its PATH, scratch or loader/Python controls refuse even when
their values are absent or empty. The same declaration with no selected tools follows
the existing environment rules above. Installed Python packages retain their real
import paths, including in isolated children; see the
[installed-package contract](scoped-execution.md#frozen-installed-python-tools).

## Select and control execution

```sh
python -m pytest_telescope run -- tests/test_prices.py::test_red
python -m pytest_telescope run -- -k red
python -m pytest_telescope run --force -- -q
python -m pytest_telescope run --no-cache -- -q
```

Pytest applies selectors after collecting the configured files. Other cases are reported
as unselected. The cache key includes the full options and selectors, so a different
selection needs results saved for that selection, even if the files are unchanged.
`--force` refreshes inventory and executes scoped successes again; `--no-cache` also
prevents recording them.
`--workers N` runs up to N independent scoped sandboxes at once. `plan` reads declarations
and previews routes and files without running pytest collection.

Python callers can narrow a suite's files before marker parsing or collection imports:

```python
from pathlib import Path
from pytest_telescope.controller import run
from pytest_telescope.plan import make_plan

files = {"core": ["tests/core/test_prices.py"]}
preview = make_plan(Path("."), suites=["core"], structural_files=files)
result = run(Path("."), suites=["core"], structural_files=files)
```

Unlike a node selector in `arguments`, this exact list excludes other test modules from
the invocation's inventory. `collection.suites` reports the effective files, and
`inventory_complete` covers only that boundary. Omitted files have no unselected rows.
This API does not change routing or any case's input scope. It also preserves suite cwd,
root and capabilities.

Unspecified suites keep their configured membership; `{}` changes nothing and `[]`
makes one suite empty. Lists contain at most 4,096 canonical existing regular Python
test files within configured roots and patterns; duplicates, symlinks and foreign or
excluded paths are refused. List order is normalized. An explicit list has its own
cache identity even if it matches automatic discovery; changing it refreshes that
suite's context while unchanged suites retain theirs. New files enter an exact-list
invocation only when added to the list. See the
[structural narrowing contract](scoped-execution.md#invocation-only-structural-file-narrowing)
for validation and coverage rules. This override is available through the Python API.

Each scoped case gets a new sandbox and pytest session. Fixtures with broader pytest
scopes are recreated for each scoped case in default `case` mode. Optional
[batch mode](batching.md) shares ordinary pytest fixture lifetime only inside equal-scope
suite/module groups. Ordinary cases share one ordinary session per suite. See the
[declaration contract](execution-contract.md) for supported options, bounded failures,
exact cache identity, and outcome accounting.


## Metadata and independent suites

A literal `distributions=["core"]` marker selects configured project distributions and
makes the case scoped, including an empty list. Distribution names also compose through
defaults and bundles. Each `[tool.pytest_telescope.distributions.<alias>]` entry uses
either `format = "pep621-static-v1"` (backend-free static metadata mounted at `/metadata`)
or `format = "editable-v1"` (an isolated read-only virtual environment materialized inside
Bubblewrap and mounted at `/env`, with `metadata = "<dir>/pyproject.toml"` and optional
`build_inputs = [...]`). Neither format grants application source by itself: modules the test
imports come from the [dependency graph](#dependency-graph), while data files and modules
the graph cannot resolve still need `inputs` or `dependency_graph.edges`. Ordinary cases see the checkout
and installed environment as they are.

The [metadata and suite guide](scoped-execution.md) covers static metadata, isolated
editable distributions, and independent suite configuration. A suite's `root`, `config`,
`test_roots`, `include` and `exclude` paths are all outer-project-relative, and every
`test_roots` entry must lie within that suite's `root` (use a common-ancestor `root` such
as `"."`, with an independent `cwd` when needed, to cover sibling directories; entries
outside `root` raise `DeclarationError`). Exclusions
remove files before parsing or importing them. `args` preserve argument order; `plugins`
name installed explicit plugins with autoload disabled. A project using explicit suites
cannot also set top-level `test_roots`.

Configured `addopts` are resolved before scheduler validation. For a suite configuration
containing `addopts = -n auto`, an explicit `-o addopts=` removes that option; the run
then uses telescope's `workers` setting. Without that override, nested scheduler options
return an explicit unsupported capability. This does not enable xdist workers.


## Choose execution and fixture lifetime

`[tool.pytest_telescope.execution] mode = "case"` is the default. Set `mode = "batch"`
to share one fresh sandbox and pytest session among selected scoped cases with exactly
equal effective scope, metadata and cache policy in one suite/module. Module/class/session
fixtures and scratch share only inside that group; function `tmp_path` remains per test.

`run --execution-mode case|batch` and `controller.run(root, execution_mode="case"|"batch")`
override the configuration without editing it. `plan` reports the configured mode/profile,
not dynamically collected group membership. Each group occupies one worker slot. Group
records are atomic: failures, partial runs or corrupted records cause the whole selected
group to rerun. See [batching](batching.md) for ordering, 4,096-member limits and
lifecycle rules, and [result schema 4](result-schema.md) for member/group outcomes,
partial pytest stops and timing for shared workers.

## Host tools and child interpreters

Scoped tests run the host's own tools from the read-only system directories, for example
`git` from `/usr/bin`, with `HOME` and `TMPDIR` set to private `/tmp`. Create
repositories and other writable state in `/tmp` or `tmp_path`, copying declared inputs
there when needed; project source stays read-only. Except for explicitly requested
frozen tool/runtime files described above, host tools and system libraries are not part of the
cache key, so mark a scoped test `cache=False` when its result depends on
their version. The same applies to a test that reads any of the three things that
still name its checkout's location: the source directories in the mount table (field 4
of `/proc/*/mountinfo`), the raw bytes of cached bytecode files (`__pycache__/*.pyc`)
of an environment inside the project, or the real path of an environment inside the
project that is a symbolic link to a directory outside it. See
[what a scoped test can still see](bubblewrap.md#what-a-scoped-test-can-still-see).

`subprocess.run([sys.executable, ...])` starts the same host interpreter with the same
installed packages. When the project is installed into that environment in editable
form, for example with `pip install -e .`, a child imports declared source through the
install, including an isolated child started with `-I`. The install points at the
project's host path; the sandbox shows the install's files rewritten to `/project`, where
the frozen declared files are:

```python
import subprocess
import sys

import pytest


@pytest.mark.telescope(inputs=["src/example_core/__init__.py", "src/example_core/worker.py"])
def test_isolated_child_imports_declared_source():
    completed = subprocess.run(
        [sys.executable, "-I", "-m", "example_core.worker"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
```

The setuptools finder module and `.pth` path entries are both supported, because both
name the project's host path literally and are shown rewritten. The child's
`example_core.__file__` is below `/project`, like the test module's own. Alternatively,
to avoid installing project packages into the base environment at all, declare an
[isolated `editable-v1` distribution](bubblewrap.md#isolated-editable-v1-project-distributions)
in `[tool.pytest_telescope.distributions.core]` with `format = "editable-v1"` and select
`distributions=["core"]`: the worker runs as `/env/bin/python`, so
`[sys.executable, "-I", "-m", "example_core.worker"]` resolves declared `/project`
modules while keeping unselected sibling distributions out of `importlib.metadata` and
`sys.path`. Without either an editable install in the base environment or an
`editable-v1` distribution, a child started with `-I`
ignores `PYTHONPATH` and the working directory, so it cannot import declared project
source. Start it without `-I` and pass the source location explicitly:

```python
import os
import subprocess
import sys

import pytest


@pytest.mark.telescope(inputs=["src/example_core.py"])
def test_child_imports_declared_source():
    environment = {**os.environ, "PYTHONPATH": os.path.abspath("src")}
    completed = subprocess.run(
        [sys.executable, "-c", "import example_core; assert example_core.value == 7"],
        env=environment,
        timeout=10,
    )
    assert completed.returncode == 0
```

Either way the child sees the same view as its test: undeclared neighbouring modules stay
absent, and the live checkout is never visible.

## Fixture guard and conditions

The opt-in [fixture guard](batching.md#fixture-guard) preserves possible shared user
fixture lifetimes across selected batches, which hold cases with exactly equal scope, or
refuses before their bodies; it does not broaden inputs. The optional Python-only condition
checks refer to actually selected case IDs and effective declared environment names.
They compare the one invocation capture without exposing expected values. See the
[API contract](bubblewrap-api.md#fixture-guard-api) for exact shapes
and the [schema](result-schema.md#guarded-result-schema-5) for the
limits of the evidence.
