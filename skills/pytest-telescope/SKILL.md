---
name: pytest-telescope
description: Use when configuring or diagnosing pytest-telescope test-reuse caching (low cache hits, wide reruns after a small edit), designing module or test dependency structure in a repository that uses pytest-telescope, or adding and ratcheting [tool.pytest_telescope.hygiene] rules, including replacing custom dependency-graph or Tarjan cycle tests with pytest-telescope check.
---

# pytest-telescope dependency hygiene

A scoped test's cached pass can be reused only while every file in its transitive input
closure is unchanged, so cache hits depend on the shape of the dependency graph.
`pytest-telescope check` and `pytest-telescope deps` read that same definition-level graph,
so what they report is what the cache does.

Run these from the directory that contains `pyproject.toml`, in the environment that runs
the tests (`python -m pytest_telescope` is equivalent to `pytest-telescope`). `check` and
`deps` parse source without importing or running it and print JSON. They need
`[tool.pytest_telescope.dependency_graph]` enabled, which is the default.

## Diagnose wide reruns

Rank the production modules whose edits rerun the most scoped test files:

```sh
pytest-telescope deps --blast-radius --top 10
```

In each `modules` row, `test_file_count` of `scoped_test_file_count` test files include
`file`, and `incoming_edges` names the definitions that pull it in, widest first. Those
edges are what to cut.

Then ask why one test (or one definition) depends on a file:

```sh
pytest-telescope deps tests/test_parser.py
pytest-telescope deps src/pkg/parser.py::parse
```

`inputs` is the closure and `provenance` maps each file to the chain that brought it in.
`--top` needs `--blast-radius` (default 20), which takes no targets. Repeat `--suite NAME`
to narrow either command. To see what actually reran and why, use
`pytest-telescope run --explain`.

## Break dependency cycles

`check` finds cycles among definitions across every `python_roots` entry and manual `edges`,
so a cycle through two packages is caught even when each package is acyclic on its own.

1. Run `pytest-telescope check` and read the `witness` of a cycle violation: a shortest
   cycle of `file.py::symbol` nodes.
2. Find the edge that points the wrong way. Usually a leaf module of contracts or constants
   imports plugin discovery, a registry, an entry point or a concrete plugin.
3. Invert it. Move the protocol, constants and data types into a leaf module that imports
   nothing higher. Plugins and the discovery layer import the leaf, and the entry point wires
   the concrete implementations together.

Moving an import inside a function narrows who inherits it, but a cycle through called
definitions is still a cycle. If static analysis cannot see a link (a computed import or a
child process), declare it under `[tool.pytest_telescope.dependency_graph.edges]` so that
cycles through it are found.

```toml
[tool.pytest_telescope.hygiene]
max_scc_files = 0
max_scc_defs = 0
allow_cross_package_scc = false
forbid_scc_files = ["src/core/**"]
```

`max_scc_files` and `max_scc_defs` cap the largest cycle (strongly connected component)
that spans more than one file; `0` forbids all of them. `allow_cross_package_scc = false`
fails any cycle that crosses top-level packages or `python_roots`. Files matching
`forbid_scc_files` may never take part in a cycle between files.

## Thin conftest.py and __init__.py

- A `conftest.py` applies to every test below it, so what it imports lands in all of those
  closures. Keep the root `conftest.py` to lightweight autouse guards that every test needs.
- Put heavy fixtures in a `conftest.py` in the narrowest directory that needs them, or in a
  plain module that only the test modules using them import explicitly:
  `from tests import fixtures_db`, then `db_session = fixtures_db.db_session`. (Importing
  the fixture name itself also works, but lint reports each parameter as a redefinition.)
- Importing `pkg.sub` runs `pkg/__init__.py` first. Keep package initializers free of eager
  re-export barrels and import from the defining submodule.

```toml
[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 8
```

Keys are `"*"` or configured suite names. A violation lists `top_fan_out`, the conftest
edges that reach the most files.

## Write and ratchet layers and blast radius

```toml
[[tool.pytest_telescope.hygiene.layers]]
name = "core"
sources = ["src/core", "src/shared/contracts.py::Validator"]
max_files = 6
forbid = ["src/plugins", "src/cli/**"]
```

`sources` are files, directories, globs or `file.py::symbol`. `max_files` caps the files
they reach, themselves included. `forbid` lists files, directories, globs or symbols that
must not be reachable, directly or transitively; the violation's `witness` is a shortest
definition path to one.

```toml
[tool.pytest_telescope.hygiene]
max_blast_radius_files = 20
max_blast_radius_fraction = 0.25

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/core/types.py" = 80
"src/core/errors.py" = 0.9
"src/core/config.py" = { max_files = 50, max_fraction = 0.6 }
```

The ceilings bound how many, or what fraction of, scoped test files may include each
production module. In an override an integer is a file count and a float is a fraction (`1`
is one file, `1.0` is every test), and the override replaces both global ceilings for its
modules.

Adopt without a rewrite:

1. Without a `[tool.pytest_telescope.hygiene]` table, `check` exits 0 with
   `configured: false` and `rules_checked: 0`. That is a baseline report, not a pass.
2. Copy `max_scc_files`, `max_scc_defs` and `max_blast_radius_files` from its `summary` into
   the table to freeze the current debt. Leave `allow_cross_package_scc` unset until the
   cycles it would reject are gone.
3. Add overrides only for intentional shared foundations, then lower the global ceiling.
4. Fix one cycle or barrel at a time and lower its ceiling in the same change.

```sh
pytest-telescope check
pytest-telescope check --strict-tighten
```

`check` exits 0 when green, 1 on a violation, 3 on an infrastructure failure and 4 on a bad
configuration or argument. `--strict-tighten` also exits 1 while any ceiling has headroom;
apply the `suggested` values from `tightenable`. Gate with the same `--suite` selection used
to measure the ceilings.

## Replace custom graph tests

If a test or script builds its own import graph, or runs Tarjan's algorithm, to forbid
cycles or layering, express its rules in `[tool.pytest_telescope.hygiene]`, check that
`pytest-telescope check` fails on a temporary violation the script used to catch, and delete
the script.

| Custom rule | Hygiene setting |
| --- | --- |
| No import cycles | `max_scc_files = 0`, `max_scc_defs = 0` |
| No cycles between packages | `allow_cross_package_scc = false` |
| These files stay out of cycles | `forbid_scc_files` |
| Layer X must not reach Y | a `layers` entry with `sources` and `forbid` |
| Size limit on a layer or on fixtures | `layers.max_files`, `conftest_max_files` |
| Limit on tests rerun by one edit | `max_blast_radius_files`, `max_blast_radius_fraction` |

`check` works on definitions, not file-to-file imports: a lazy import that never closes a
cycle of calls passes, and `forbid` follows transitive reachability.

## When not to split

- Mutual recursion inside one file is not counted. Splitting it creates a cycle between files.
- If the same tests exercise both halves of a module, or the halves almost always change in
  the same commit, splitting saves few or no reruns.
- A small, rarely edited foundation module that every test reaches is fine. Give it an
  override and keep it small with a layer and `forbid_scc_files` instead of duplicating it.

## Limits

Computed imports, reflection and child processes are invisible to the graph unless declared
as `edges`. In a scoped test an undeclared file is absent from the sandbox, so the test
fails instead of reusing a stale result. `deps --blast-radius` ranks Python modules only; use
`pytest-telescope plan` to inspect shared data inputs.

The [hygiene report](https://pytest-telescope.readthedocs.io/en/latest/dependency-hygiene/)
derives the cost model with worked examples, and the
[configuration reference](https://pytest-telescope.readthedocs.io/en/latest/specification/#dependency-graph-hygiene)
lists every setting.
