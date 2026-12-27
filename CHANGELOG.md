# Changelog

## 0.6.0

### Added

- **Agent plugin for Codex, Claude Code and Antigravity.** The repository now installs as
  a 3-host plugin (`plugin.json`, `.codex-plugin/plugin.json`, `.claude-plugin/plugin.json`
  and `.antigravity-plugin/plugin.json`, plus marketplace catalogs) that ships
  `skills/pytest-telescope/SKILL.md` for setting up result reuse, diagnosing wide reruns
  and shaping module and test dependencies, and a short standing rule
  (`AGENTS.snippet.md`) that gardenia can add to a repository's or a workstation's agent
  instructions. The plugin provides agent guidance only and does not install the Python
  package; the built wheel holds only `pytest_telescope`, while the source distribution
  carries the plugin files. The full check runs `scripts/check-plugins.py`, which keeps
  the plugin manifests at the package version and checks the skill, snippet and
  distributions. See [agent skill and plugin](docs/skills.md). (#212)

- **Declarative dependency-graph hygiene ratchets and blast-radius diagnostics.**
  Added `[tool.pytest_telescope.hygiene]` configuration, `python -m pytest_telescope check`
  (with `--strict-tighten`), `python -m pytest_telescope deps --blast-radius [--top N]`,
  and Python API helpers `pytest_telescope.hygiene.check_hygiene` and `blast_radius`,
  evaluated directly on `DependencyGraph`. Rules cover whole-repository multi-file
  definition-level Tarjan SCC ceilings (`max_scc_files`, `max_scc_defs`), cross-package
  cycle prohibition (`allow_cross_package_scc = false`) and hub-acyclic exclusions
  (`forbid_scc_files`) with shortest boundary-crossing witness cycles, per-suite
  `conftest_max_files` closure ceilings with outgoing fan-out attribution, declarative
  `[[tool.pytest_telescope.hygiene.layers]]` (`max_files` and `forbid` with exact shortest
  BFS definition-level witness paths), reverse-reachability blast-radius ceilings
  (`max_blast_radius_files`, `max_blast_radius_fraction`, `blast_radius_overrides`), and
  tightenable headroom reporting over static AST imports and configured `edges`. Added the
  first-principles technical report in
  [docs/dependency-hygiene.md](docs/dependency-hygiene.md). (#211)

- **`run` reports live group progress.** `python -m pytest_telescope run` and
  `pytest --telescope` write a line such as `pytest-telescope: [34/87 39%] group executed`
  directly to standard error as each group finishes, whether its result was reused or its
  session ran, without leaving failed writes buffered in `sys.stderr` when standard error
  is unwritable or full. Lines appear immediately in a redirected log so a long run shows
  how far it has got. The JSON result on standard output, its order and the exit statuses
  are unchanged. A script that merges both streams (`2>&1`) before parsing the JSON must
  now read standard output alone. See
  [live group progress](docs/execution-contract.md#live-group-progress). (#208)

### Execution and cache rules

- Sandbox view policy (`bubblewrap-view-v3`), scoped execution semantics, and
  dependency-graph cache schemas (`dep-graph-summary-v3` and `dep-graph-snapshot-v2`) are
  unchanged. Scoped result cache keys include the `pytest-telescope` package version and
  controller digest, so scoped test results cached by 0.5.0 are not reused; the first run
  after upgrading executes every scoped test again while reusing existing dependency-graph
  AST summaries and snapshots.

## 0.5.0

### Breaking changes

- **The static plan stores each shared declared-input set once.**
  `declarations[].inputs` in the output of `python -m pytest_telescope plan`,
  `pytest --telescope-plan` and `plan.make_plan` repeated every declaration's complete
  declared input list, so a plan grew with the number of declarations times the size of the
  bundles or directories they share. Each row in `declarations` now lists the sorted paths
  declared on its own in `own_inputs`. Each set of paths that several declarations share is
  stored once at the top level of the plan under `declaration_shared_inputs`, keyed by the
  same 16-hex-digit content-derived id as `dependency_graph.shared_inputs`, and each
  declaration row that uses such sets names their ids in `shared`; a declaration that uses
  none has no `shared` field. A declaration's inputs are its `own_inputs` list plus the paths
  of every set its `shared` list names, and
  `pytest_telescope.plan.resolved_declaration_inputs(plan, declaration)` returns them as the
  sorted list that `declaration["inputs"]` held. Code that read `declaration["inputs"]` now
  fails with a `KeyError` and must read `own_inputs` (plus `shared` /
  `declaration_shared_inputs`) or call `resolved_declaration_inputs`. A set is shared only
  when that makes the plan at least 1 KiB shorter, counting the `shared` entry and set id each
  declaration adds, so sharing never lengthens a plan; a plan that shares no declaration sets
  omits `declaration_shared_inputs` and every row's `shared` field. Cache keys are computed
  from resolved inputs rather than from the plan, so the new form changes no cache key.
  Untargeted `python -m pytest_telescope deps` stays expanded because each target's
  `provenance` maps every reached file to a target-rooted dependency chain (most of its
  output), so path-set sharing alone cannot remove its repetition without introducing a
  separate provenance format; use `plan` for a compact whole-project map or pass explicit
  targets to `deps`. On a synthetic project of 3,000 declarations across 400 distinct input
  lists (350 files per declaration via overlapping bundles), the plan shrinks from about
  44.0 MB to about 1.52 MB (and from 44.3 MB to 1.76 MB when every declaration also adds one
  private file).

### Fixes

- **Enforce leaf-link and snapshot boundaries against admitted and frozen inputs.**
  `model.load()` now records admitted pool entry kinds/link texts and applicable
  `conftest.py` paths (deferring missing or unstatable frozen-tool locks and links to
  their canonical validators) and validates collection units and non-tool leaf-link
  chains across mixed and scoped pools, including intermediate symlink hops.
  `model.snapshot()` now rejects non-tool leaf symlinks whose kind or link text
  changed after admission, declared tool links replaced by non-symlinks, or frozen
  chains resolving to a directory, non-regular file, cycle, or undeclared path, with
  `InfrastructureError`. After snapshotting, `model.case_unit()` and
  `controller.execute()` validate leaf links, frozen tool-link bindings (preserving
  `DeclarationError` when a case omits a pool-selected tool link), and applicable
  `conftest.py` presence against admitted/frozen snapshot records instead of re-reading
  mutable live paths under `manifest.root`.

### Changed

- **Declare AGCoord overflow toolchain image.** Added `.agcoord/overflow.json`,
  `.agcoord/Dockerfile` (Python 3.12, `git`, `bubblewrap`, `pyproject.toml` runtime and
  `dev` dependencies, and `pytest==9.2.0` installed from `pyproject.toml` alone without
  copying the repository), and `.dockerignore` (restricting the build context to
  `.agcoord/Dockerfile` and `pyproject.toml`). Removed `no_overflow = true` from `[run]`
  in `agcoord.toml` so portable checks can overflow, while keeping `[gate]
  no_overflow = true` for the full gate. Documented portable vs host-bound suites in
  `docs/development.md`.

## 0.4.0

### Breaking changes

- **The static plan stores each set of inputs that several test files share once.**
  `dependency_graph.files` in the output of `python -m pytest_telescope plan`,
  `pytest --telescope-plan` and `plan.make_plan` repeated each test file's complete input list,
  so a plan grew with the number of test files times the size of the dependencies they share.
  `dependency_graph.file_inputs` now lists, for each test file, the sorted paths it reads on
  its own. Each set of paths that several test files read in common is stored once under
  `dependency_graph.shared_inputs`, keyed by an id derived from its contents, and
  `dependency_graph.file_shared` names the sets that each test file reads; a test file that
  reads none has no entry there. A test file's inputs are its `file_inputs` list plus the paths
  of every set it names, and `pytest_telescope.plan.resolved_inputs(plan, filename)` returns
  them as the sorted list that `files[filename]` held. Code that read
  `dependency_graph["files"]` now fails with a `KeyError` and must read `file_inputs` or call
  `resolved_inputs`. A set is shared only when that makes the plan at least 1 KiB shorter, so
  sharing never makes a plan longer, and a plan that shares nothing has neither `file_shared`
  nor `shared_inputs` and differs from before only in the name of `file_inputs`. The inputs of
  every test file are unchanged, and cache keys are computed from them rather than from the
  plan, so the new form changes no cache key. On a synthetic project of 300 test modules in
  four groups, each group importing the same 1,200 modules, the plan shrinks from about 9.9 MB
  to about 0.33 MB.

### Features

- **Configurable structured output limit.** Every structured result (the static plan,
  run results and refusal accounting) is now bounded by `max_output_bytes` in
  `[tool.pytest_telescope]`, an integer from 1 to 2 GiB. The default rises from 64 MiB to
  256 MiB, so a large suite's static plan no longer reaches the limit. Invalid values are
  refused when the configuration loads, and an over-limit result names the configured
  limit and the setting. The Python API's `model.render_json` now takes the limit as an
  argument, and `model.MAX_OUTPUT_BYTES` is replaced by `model.DEFAULT_OUTPUT_BYTES`.

## 0.3.3

### Fixes

- **Index `python_roots` top-level entries to eliminate `O(imports * roots)` absent probes.**
  `DependencyGraph` now scans each configured `python_roots` entry and non-package import
  directory once via `VerifiedDiskReader.list_dir_entries()` (`os.scandir` without following
  symlinks and respecting excluded directories and Python-environment boundaries) and skips
  roots whose top-level entry set contains neither `<top>` nor `<top>.py` with zero `lstat`
  syscalls and zero `_absent_probes` entries. Also skips submodule probing when `from mod import`
  targets a non-package `.py` file, and bumps the whole-repo snapshot manifest schema to
  `dep-graph-snapshot-v2` with `root_listings` verification on disk so adding, removing, or
  renaming shadowing modules/packages or changing `python_roots` directories/symlinks
  invalidates snapshots soundly while keeping manifests well within `MAX_MANIFEST_BYTES`.

## 0.3.2

### Features

- **Shared lock-free repo-level dependency-graph cache and tree-digest snapshots.**
  Decoupled dependency-graph storage from the exclusively locked per-suite result
  `cache_dir` via `--dep-graph-cache-dir` on `run`, `plan`, and `deps`, the
  `dep_graph_cache_dir` Python API parameter (`run`, `make_plan`, `model.load`), and
  `[tool.pytest_telescope.dependency_graph] cache_dir` in `pyproject.toml` (falling back to
  `<cache_dir>/dep_graph` when unset). Replaced thousands of individual per-file JSON
  summary files with a concurrency-safe WAL-mode SQLite AST summary store
  (`summaries.sqlite3`) plus atomic whole-repository/config-digest graph snapshots
  (`snapshots/` and `heads/`) and shared `StaticDiscovery` AST/marker metadata. Concurrent
  readers and writers across suites, shards, and worktrees reuse identical tree states
  while avoiding AST re-parsing and Tarjan SCC recomputation, while preserving sound
  invalidation on file edits, additions, deletions, symlink changes, absent probes, and
  configuration updates as well as corruption recovery.

## 0.3.1

### Fixes

- **Memoize dependency-graph import bindings, static neighbors, and pure-static subgraph closures.**
  `DependencyGraph` now caches per-file top-level import bindings, symlink chains, symbol
  resolutions, ancestor `conftest.py` lookups, fixture indices, per-node static adjacency,
  and file/item resolution results, and memoizes pure-static production subgraphs via
  iterative Tarjan SCC condensation when building scopes. Also honors `from __future__ import
  annotations` (PEP 563) so undecorated function annotations do not create spurious import-time
  edges, avoids binding test fixtures to non-fixture production function parameter names
  (while preserving custom `python_functions` and aliased test functions), and removes unused
  `ast.dump()` per-definition hashing from summary extraction (`dep-graph-summary-v2`),
  cutting planning time on large multi-hundred-file suites by ~65-100x.

## 0.3.0

### Breaking changes

- **Cached module-level definition dependency graph is now enabled by default.**
  `[tool.pytest_telescope.dependency_graph]` now defaults to `enabled = true` and
  `default_scoped = true`, so suite tests automatically discover their transitive Python
  imports and `conftest.py` fixtures and run in Bubblewrap unless opted out.
  - Opt out individual tests or modules with `@pytest.mark.telescope(telescoped=False)`,
    `pytestmark = pytest.mark.telescope(telescoped=False)`, or
    `[tool.pytest_telescope.dependency_graph.overrides."path/to/test.py"] telescoped = false`.
  - To keep automatic discovery active only for explicitly scoped tests, set
    `default_scoped = false`. To restore manual-only declaration mode from `0.2.x`, set
    `[tool.pytest_telescope.dependency_graph] enabled = false`.

### Features

- **Cached module-level definition dependency graph.** Added built-in static dependency
  discovery under `[tool.pytest_telescope.dependency_graph]` (`enabled`, `default_scoped`,
  `python_roots`, `include_conftest`, `cache`, `edges`, and `overrides`), literal
  `pytest.mark.telescope(telescoped=...)` opt-out/opt-in support, and the
  `pytest-telescope deps` inspection command. Nodes represent `(file, <module>)`,
  top-level definitions, and class methods; module resolution is performed on demand
  without walking unrelated trees, per-file AST summaries are cached by content SHA-256
  under `<cache_dir>/dep_graph/` on cache publication, and transitive closures project to
  minimal per-test Bubblewrap views with full fail-closed verification.

### Fixes

- **Eliminate `O(N^2)` sandboxed collection and redundant per-item frozen registry verification.**
  Sandboxed collection now passes minimal ancestor directories to pytest instead of every
  declared test file path, while the worker enforces exact declared file membership via
  `pytest_ignore_collect` and per-item scope checks, avoiding `O(N^2)` directory rescans
  on large suites. Scoped planning also reuses `FrozenRegistry.for_view()` and environment
  values per unique scope/view instead of recomputing them for every collected case, and
  pre-groups collected inventory entries by file in `O(N)`.

## 0.2.2

### Fixes

- Interrupts during write-behind uploads promptly stop new uploads, even when an upload
  is blocked. Every started worker drains before the run reports its results, including
  workers interrupted while starting. Further `SIGINT` and `SIGTERM` signals are ignored
  during draining.
- An interrupted result-store upload now reports each freshly published record exactly
  once, including records queued as the interrupt arrived.
- **Accept harmless `uv venv` metadata keys in frozen native `pyvenv.cfg` validation.**
  Closed native startup validation for frozen virtual environments now accepts the
  informational metadata keys written by `uv venv` (`implementation` matching `cpython`
  case-insensitively, `uv`, `version_info`, `seed` as `true` or `false`, `relocatable`
  as `true` or `false`, and `gourgeist`) alongside the standard stdlib `venv` keys, and
  binds the normalized `pyvenv.cfg` mapping into startup view identity. Unknown and
  startup-altering keys (such as `applocal`, `venvlauncher`, and `virtualenv`
  `base-prefix` rewrites) continue to refuse with `tool:layout`.

## 0.2.0

Unpacked container rootfs views, isolated `editable-v1` project distributions,
location-blind guarded fixture commitments, concurrent cache and scratch handling,
continuous PID 1 orphan reaping, and stricter suite and environment preflight contracts.

### Breaking changes

- **Outside-project editable installs are refused in scoped runs.** Scoped preflight now
  refuses any editable distribution in the invoking environment whose source directory
  lies outside the project (excluding `pytest-telescope` itself), whether installed via a
  `.pth` file or a setuptools finder. The refusal reports capability `sandbox:environment`,
  names the distribution and source path, and advises installing external dependencies as
  regular, non-editable distributions. Regular packages in `site-packages`, editable
  installs rooted inside the project (rewritten to `/project`), and ordinary unscoped
  sessions are unaffected.
- **Suite `test_roots` must lie within the suite's `root`.** Every `test_roots` entry of
  a suite must now lie canonically within that suite's `root` (at `root` itself or below
  it, with no symlink or symlink-ancestor escape). Entries outside `root` refuse before
  any session starts with `DeclarationError` (`declaration_error`, CLI exit status 4),
  naming the suite, `root`, and offending entry. To cover tests across sibling
  directories in one suite, set `root` to a common ancestor such as `"."` with an
  independent `cwd` if needed, or declare separate suites.

### Unpacked rootfs views, isolated distributions, and location-blind guards

- **Unpacked container rootfs views.** Set `rootfs` and `rootfs_python` under
  `[tool.pytest_telescope.execution]`, pass `run --rootfs PATH --rootfs-python PATH`, or
  call `controller.run(..., rootfs=..., rootfs_python=...)`; arguments and flags override
  configuration. Leaving `rootfs` unset preserves host behavior; `rootfs = "/"` uses `/`
  with `rootfs_python` (or the invoking interpreter if omitted). An unpacked `rootfs`
  directory other than `/` requires a canonical absolute `rootfs_python` path inside that
  view, and `rootfs_python` requires `rootfs`.
  - Bubblewrap mounts `<rootfs>/usr`, `<rootfs>/etc`, `<rootfs>`'s `/bin`, `/sbin`, and
    `/lib*`, and the interpreter's environment prefixes from `<rootfs>`, probes the
    interpreter inside that view, and resolves declared frozen tools against `<rootfs>`.
  - Neither `rootfs_python` nor its prefixes may overlap `/project`, `/metadata`, `/env`,
    `/telescope`, `/tools`, `/proc`, `/dev`, or `/tmp`, and `<rootfs>` cannot overlap the
    project directory (`sandbox:environment`).
  - Running on a host with `--rootfs <dir> --rootfs-python <interp>` computes the same
    `sandbox.identity`, local cache keys, and remote result store keys as running inside
    a container whose `/` holds that tree with `--rootfs / --rootfs-python <interp>`. See
    [unpacked container rootfs views](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#unpacked-container-rootfs-views).
- **Isolated `editable-v1` project distributions.**
  `[tool.pytest_telescope.distributions.<alias>]` now supports `format = "editable-v1"`
  alongside `format = "pep621-static-v1"`, taking `metadata = "<dir>/pyproject.toml"`
  (static `[project]` `name` and `version`, no `backend-path`) and optional
  `build_inputs = [...]`.
  - For each combination of `sandbox.identity` and the frozen SHA-256 digests of the
    selected distributions' `metadata` and `build_inputs`, the controller builds and
    caches a read-only virtual environment under `<cache_dir>/environments` (or private
    invocation scratch under `--no-cache`) inside Bubblewrap using
    `venv --system-site-packages --without-pip /env` and
    `pip --python /env/bin/python install --no-index --no-deps --no-build-isolation --no-compile -e /project/<dir> ...`
    with only those frozen build inputs mounted. When the base interpreter is a virtual
    environment, `/env` bridges only its site directories and preserves its
    `include-system-site-packages` setting.
  - Mounted read-only at `/env` across scoped collection, fixture-guard capture and
    inspection, and case, batch, and guarded-batch execution, the worker starts as
    `/env/bin/python -I -B /telescope/worker.py` with `/env/bin` ahead of the base
    interpreter directory on `PATH`. `importlib.metadata`, `entry_points()`, and isolated
    `[sys.executable, "-I", "-m", ...]` child processes see only the base environment
    plus declared distributions and declared `/project` files, and `editable-v1` coexists
    with `pep621-static-v1` on the same unit.
  - Collisions with base-installed distributions refuse with
    `project-metadata:runtime-conflict`, invalid metadata or install failures refuse with
    `metadata:editable-v1`, and combining `editable-v1` with closed native tool startup
    refuses with `tool:layout`. See
    [isolated `editable-v1` project distributions](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#isolated-editable-v1-project-distributions).
- **Location-blind guarded fixture commitments.** Under `fixture_guard="available-v1"`,
  fixture definition and plugin module paths in guarded inspection and registry
  commitments are now normalized relative to resolved `/project`, `/metadata`, `/env`, or
  Python environment and standard-library roots (`purelib`, `platlib`, `stdlib`,
  `platstdlib`, and interpreter prefixes, matching the most-specific resolved directory
  first) alongside SHA-256 file-content digests, failing closed for paths outside
  admitted roots. Identical checkouts and identical virtual environments at different
  host paths now compute identical guarded `registry_id` and cache keys locally and with
  a remote result store, while source changes still invalidate them.

### Concurrency, process teardown, and failure evidence

- **Narrowed cache lock for concurrent invocations.** Invocations sharing a cache
  directory now stage new records in private owner-locked directories below `staging`
  inside the cache, holding the cache `.lock` only briefly to create staging and recover
  abandoned staging, and to publish (scan, move staged records into place, trim to bounds,
  and sync). Snapshotting, ordinary sessions, sandboxed collection, fixture-guard
  inspection, and test sessions run without the cache lock, and reading published records
  requires no lock (records are synced and renamed into place; a record evicted mid-read
  is treated as a miss). Recovery removes only staging whose owner lock is free, so live
  staging is untouched and killed invocations publish nothing. See
  [invocations sharing a cache](https://pytest-telescope.readthedocs.io/en/latest/execution-contract/#invocations-sharing-a-cache).
- **Same-checkout scratch ownership and recovery concurrency.** Overlapping runs in one
  checkout keep separate owner-locked scratch directories; live owners no longer share a
  64-directory ceiling. The 64-directory safety bound applies only to abandoned copies
  (allocation refuses at 64 pending abandoned copies; recovery refuses above 64 without
  removing copies, with a 60-second scan deadline). Cleanup holds each directory's owner
  lock until final unlink and removal under the allocation lock so concurrent scans never
  observe a half-removed directory; malformed directories still refuse recovery.
- **Continuous orphan reaping via Bubblewrap PID 1 and `SIGKILL` teardown.** Bubblewrap
  now runs without `--as-pid-1`, so its minimal PID 1 init continuously adopts and reaps
  exited orphaned descendants throughout a session instead of letting zombies accumulate.
  Setup options pass over an argument descriptor (`--args`) so `/proc/1/cmdline` does not
  expose host bind source paths. After pytest teardown, the worker still reaps unwaited
  exited direct children (bounded to 4,096 calls and 50 ms) and checks `/proc` for any
  process besides PID 1 and itself (allowing at most 50 ms only while PID 1 finishes
  reaping an already-exited orphan zombie); live descendants or remaining zombies still
  make the result ineligible. With `--die-with-parent`, an abrupt controller exit
  (including `SIGKILL`) stops outer `bwrap` and its PID 1 init so the kernel terminates
  the worker and all sandbox descendants promptly, leaving abandoned scratch and staging
  with released owner locks for recovery on the next run.
- **Pool cleanup failure precedence and repeated-signal drain.** A terminal cleanup
  failure in any scoped execution or fixture-guard inspection unit now supersedes a typed
  refusal (or ordinary outage in guard inspection) from another unit in the same phase,
  reporting an infrastructure failure and blocking publication, matching outer invocation
  cleanup. Further `SIGINT` and `SIGTERM` signals are ignored in the main thread while
  active worker pools drain and staging, tool, and invocation cleanup finishes.
- **Failure location evidence.** Phase failures whose innermost traceback frame has a
  non-project or relative `co_filename` (such as generated `<string>` code or relative
  code filenames) now report `<runtime>` instead of joining the relative filename to the
  project root or resolving it against `cwd`. Phase failures without an exception (such
  as strict unexpected passes or reports failed by another plugin hook) now consistently
  name the module that collected the test, including when the test function was imported
  from another module. See
  [failure entries](https://pytest-telescope.readthedocs.io/en/latest/result-schema/#failure-entries).
- Results cached by 0.1.5 are not reused, because the package version is part of every
  scoped cache key. The first run after the upgrade executes every scoped test again.

## 0.1.5

Parallel fixture-guard inspection, and an optional remote result store that shares
scoped results between machines.

- With `fixture_guard="available-v1"`, each candidate file's capture and inspection now
  run as one unit in the bounded worker pool, so `workers` bounds inspection sandboxes as
  well as test sessions. Candidates are submitted in order; the first failure in
  candidate order is reported for every worker count, and the controller waits for
  active sandboxes before reporting. Group identities, cache keys, record formats and
  result order are unchanged.
- A remote result store layers an object store over the local result cache. Set
  `result_store = "gs://bucket/prefix"` under `[tool.pytest_telescope.execution]`, pass
  `run --result-store URL`, or call `controller.run(..., result_store=...)`; the argument
  or flag overrides the key. Without one, no remote request is sent and results are
  unchanged.
  - Install the Google Cloud Storage client with `pytest-telescope[gcs]`. Credentials
    come from application default credentials and no project is needed. Readers need
    `storage.objects.get` and `storage.objects.list`; writers also need
    `storage.objects.create`. A `gs://` store without the client refuses with capability
    `result-store:gcs`.
  - On a local miss, a group's record is fetched before its sandbox starts. It is reused
    only if it passes the local record validation and is byte for byte the record this
    cache writes; it then enters the local cache like a fresh result. Anything else is a
    miss, and the store never turns a miss into a pass.
  - New successful records are uploaded after local publication, validated again just
    before upload, and created only if absent; existing objects are never replaced.
  - Every request is bounded (10-second timeout, at most three attempts for transient
    failures). A failing or interrupted store degrades to local-only for the rest of the
    invocation; the run's status and exit code never depend on it.
  - Runs with a configured store report `result_store`: state and reason, reused groups
    from the local cache and from the store, and lookup, upload and retry counts.
  - Anyone who can create objects in the store can cause reuse; read the trust model in
    the remote result store guide before granting write access.
- Results cached by 0.1.4 are not reused, because the package version is part of every
  scoped cache key. The first run after the upgrade executes every scoped test again.

## 0.1.4

Per-file synthesized suite configuration, inventory-scoped `structural_files`, and
body-free collection preflight.

- Suites without explicit raw config declarations receive a deduplicated minimal pytest
  configuration at `/project/<suite.config>`, rather than auto-injecting root
  `pyproject.toml` into every scoped unit. Collection registers all suite markers;
  per-file execution and fixture-guard runs include only the markers used by that file,
  so unrelated edits or unused marker declarations keep cache hits. Explicitly declared
  config inputs continue to mount and hash raw file bytes.
- `structural_files` overrides remain part of the collection `inventory_key` and are no
  longer hashed into per-case or batch execution `Suite.identity()` records, preserving
  cache hits on unchanged files when other structural selections change.
- `controller.run(..., collect_only=True)` and `pytest-telescope run --collect-only`
  validate configuration, capture frozen tools, run sandboxed and ordinary collection,
  select cases, evaluate `fixture_guard="available-v1"` without running test bodies, and
  publish validated `inventory_key` records on clean exit for subsequent run reuse.
- Results cached by 0.1.3 are not reused, because the package version is part of every
  scoped cache key. The first run after the upgrade executes every scoped test again.

## 0.1.3

Glob discovery starts at a pattern's literal directory prefix, so declarations such as
`pkg/sub/**/*.py` skip unrelated project trees.

- Each distinct input pattern or path is expanded once per invocation, even when it
  appears in different declarations. Distinct globs sharing a directory prefix reuse
  its scanned entries. Each pattern's candidate evaluations still count toward the
  discovery limit.
- Directory self-matches such as `pkg/sub/**`, hidden entries, empty matches for missing
  prefixes, and metadata, cache, environment and symlink boundaries are preserved.
- The visited-entry default remains 200,000. Set `max_visits` in
  `[tool.pytest_telescope]` to an integer from 1 to 100,000,000 to tighten or raise it.
- Results cached by 0.1.2 are not reused, because the package version is part of every
  scoped cache key. The first run after the upgrade executes every scoped test again.

## 0.1.2

Failure evidence now names the right file when a suite's `root` is a subdirectory of the
project.

- Every failure entry's `file` is relative to the project directory. Before, a
  collection failure in a suite with `root = "subproject"` reported the module
  `subproject/tests/test_example.py` as `tests/test_example.py`, which could name an
  unrelated file at the top of the project. This applied to `collection.failures` on both
  the ordinary and scoped routes and to the collection failures in the `failures` of a
  group and, in the case profile, of its case row.
- The same correction covers a test that another plugin marks failed without an
  exception.
- Suites rooted at the project directory were not affected, and their results do not
  change. The result schema, worker protocols and cache record format are unchanged.
- Results cached by 0.1.1 are not reused, because the package version is part of every
  scoped cache key. The first run after the upgrade executes every scoped test again.
- The [result reference](https://pytest-telescope.readthedocs.io/en/latest/result-schema/#failure-entries) now lists the fields of
  a failure entry.

## 0.1.1

Version 0.1.0 was tagged but never published to PyPI, because its release build's
functional stage exceeded its deadline. 0.1.1 is therefore the first official release on
PyPI after 0.1.0a7. It includes every change listed under 0.1.0 below.

### Summary

Three terms are used below. A *scoped* test declares the project files it needs. It runs
in a Bubblewrap sandbox, and its successful result can be reused. An *ordinary* test has
no such declaration and runs every time as plain pytest. The *frozen view* is the
read-only copy of its declared project files that a scoped test sees in its sandbox.

- Larger projects fit. The totals for statically parsed Python source rise from 64 MiB to
  2 GiB, and from 2,000,000 to 268,435,456 AST nodes.
- `plan` now refuses the same oversized or unparsable declared sources as `run`.
- A scoped test sees its project at one path, `/project`, wherever the checkout lives.
  Editable installs and an environment inside the project work there. A scoped test can no
  longer tell where its checkout lives, with the three exceptions under
  "Known limitations".
- Results cached by earlier versions are not reused, because the sandbox view policy
  changed. The first run after the upgrade executes every scoped test again.
- Most projects need no change. One kind of test does: a test that reads the source
  directories in the mount table, the raw `.pyc` bytes of an environment inside the
  project, or the real path of an environment inside the project that is a link to a
  directory outside it, should stay ordinary or use `cache=False`.
- A conda or pixi environment inside the project is now refused; move it outside the
  project.
- In an interleaved benchmark of fresh execution against 0.1.0, no series had a slower
  median. See "Performance".

### Static parse bounds

- Static discovery parses test files and declared Python sources without importing them.
  Its totals are now 2 GiB of Python source (was 64 MiB) and 268,435,456 AST nodes (was
  2,000,000). The source total equals the existing 2 GiB bound on a project's frozen
  bytes, and the node total allows one AST node per eight bytes of it. The per-file limits
  of 4 MiB, 200,000 nodes and depth 128 are unchanged. So is the total of 100,000 literal
  marker calls.
- Each distinct file is read and parsed once per invocation, and its bytes and nodes count
  once. A symlink alias of a file is not parsed again: its marker records are relabeled
  from that one parse. Marker calls count once per import origin, so the marker total also
  bounds the records that aliases add.
- Parsing is single-threaded. Measured with Python 3.12 at the node total, installed
  library source took 404 s at 0.66 million nodes per second, with a peak resident set of
  110 MB. Syntax at the per-file node bound took 570 s at 0.47 million nodes per second,
  with a peak of 159 MB. A project near the totals therefore spends several minutes in
  static discovery for each `plan` or `run`. Memory is bounded per file. See
  [bounds and performance](https://pytest-telescope.readthedocs.io/en/latest/execution-contract/#bounds-and-performance).

### `plan` and `run` apply the same bounds

- `plan` and `run` enforce the parse bounds in the same static pass, before any sandbox is
  prepared and before any case runs. A project over a total refuses with a declaration
  error that names the exceeded total. A test file or declared source with a syntax
  error, a per-file size, node or depth violation, or an unsupported literal marker call
  refuses with a declaration error that names the cause and the file. Previously `plan`
  accepted such a declared source and only `run` refused it.
- A run then freezes the project. Freezing refuses a declared source that changed after
  it was parsed.
- A run verifies the content of each distinct frozen declared Python file once per
  invocation. It reads and hashes the file when the first scoped view selects it. The
  file is the run's own private frozen copy, not the checkout.
- Each later view checks only that the file still has the same inode, mode, size and
  modification time, and reads each selected link's text again. A file or link that is
  changed or replaced afterwards so that any of these differs refuses. An ordinary write
  or replacement does that.
- A process of the same user that deliberately rewrites the private frozen copy during a
  run and leaves all four unchanged is not detected. Earlier versions hashed each file
  again for every view; this release trades that for speed on large declared trees.
  Measured with Python 3.12, one 4 MiB module with 800 symlink aliases took 17 ms for
  its first view and about 11 ms for each later view.

### One project path: `/project`

- The sandbox shows the frozen view at one path, `/project`. Nothing is mounted at the
  checkout's host path, and the live checkout is never mounted. The working directory,
  pytest's `-c` and `--rootdir`, the test files, `Path.cwd()`, `__file__` and tracebacks
  all name `/project`. Version 0.1.0 also showed the frozen view at the checkout's host
  path.
- Environment files that name the checkout are shown as read-only rewritten copies, in
  which the checkout's directory reads `/project`. These files are:
  - the `.pth` files of the interpreter's site directories;
  - the modules those files load at startup, such as an editable install's finder;
  - the installed metadata of a distribution installed from a location: every file of a
    `*.dist-info` directory that has a `direct_url.json`, and `.egg-link` files;
  - for an environment inside the project, its `pyvenv.cfg` and the text files of its
    scripts directory.

  The host files are never modified. The copies live in the invocation's private scratch
  and are bound over the originals for that sandbox only.
- Stale bytecode of a rewritten module is not loaded. Each cache file that exists when
  the run identifies the environment is shown as an empty file, and the rewritten source
  carries a different modification time from the original, so the interpreter compiles
  the rewritten source. One case is not covered: an unchecked hash-based cache file
  written after that point would be loaded.
- Editable-installed modules and test modules share the `/project` root. A test that
  checks that an imported package module lies below its own project root passes, as it
  does in ordinary pytest. A child started with `python -I` imports declared source
  through the rewritten install.
- A scoped test cannot observe where its checkout lives, apart from the exceptions under
  "Known limitations". The sandbox environment is cleared: `PWD` is the working directory
  below `/project`, and `OLDPWD`, `VIRTUAL_ENV` and `PYTHONPATH` are unset unless
  declared. `/proc/self/mounts`, and the mount points and options in
  `/proc/self/mountinfo`, name only sandbox paths. See
  [a scoped test cannot tell where its checkout lives](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#a-scoped-test-cannot-tell-where-its-checkout-lives).
- Identical checkouts at different paths share results. No cache key or record contains
  the project's path, and fixture-guard identities name project files by their `/project`
  paths.
- An environment inside the project, such as `.venv`, runs at the same relative path
  below `/project`, for example `/project/.venv`. The session starts
  `/project/.venv/bin/python`, and `sys.prefix`, `sys.executable`, `sys.path` and the
  first `PATH` entry name that path. A console script whose first line names the
  environment's interpreter starts it there. Version 0.1.0 kept such an environment at
  its host path. See
  [an environment inside the project](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#an-environment-inside-the-project).
- The sandbox view policy is `bubblewrap-view-v3`. Version 0.1.0 used
  `bubblewrap-view-v2`. The policy is part of every scoped cache key, so results recorded
  by earlier versions are not reused.
- Refusals removed: the project may now live anywhere outside the system directories that
  the sandbox shares with the host. Version 0.1.0 refused a project that was exactly
  `/tmp` or `/dev/shm`, a subdirectory of `/project`, and a project inside `/metadata`,
  `/telescope`, `/proc` or `/dev`. A project below `/tmp` or `/dev/shm`, such as
  `/tmp/app`, was already accepted, and so was a project at `/project` itself.
- Refusals added: an environment file that names the project directory and is too large
  to show rewritten refuses with `sandbox:environment`. The rewritten copies of one
  environment may total at most 1 MiB. A frozen-tool source or original-path alias inside
  `/project` refuses with `tool:layout`.
- Refusals kept: a project that is `/` or lies inside `/usr` or `/etc` still refuses with
  `sandbox:environment`, because the sandbox would show its live files. So does an
  environment that contains the project, and an environment directory outside the project
  that overlaps `/project`, `/metadata`, `/telescope`, `/proc` or `/dev`, or contains
  `/tmp`. Relative link text of a frozen tool's project link must still reach its declared
  target both from the checkout and from `/project`.
- Refusal added: an environment inside the project that depends on its host location
  refuses with `sandbox:environment` before any session starts. The message names the
  environment relative to the project and says to place it outside the project
  directory. Such an environment cannot run at `/project`: a conda environment writes
  its absolute location into compiled libraries and text files such as Python's build
  configuration, and in the sandbox these still point at a host path that does not
  exist there. Its default SSL context, for example, trusts 0 certificates, without an
  error. Version 0.1.0 ran such an environment because it also showed the checkout's
  host path.
- Detection reads the environment's `conda-meta/*.json` install records once, while the
  environment is identified. Any file they list with its location written in, binary or
  text, that the sandbox does not show rewritten refuses, so every conda environment
  with Python inside the project refuses. At most 4096 records, 64 MiB in total, are
  read; more, or an unreadable record, also refuses. A plain virtual environment is not
  affected. An environment without `conda-meta` that has absolute paths compiled into
  its files cannot be detected.
- A scoped session mounts every file at exactly one path, and a layout that would need a
  second path is refused rather than given another mount. An environment reached
  through a host symbolic link is mounted once, at its real path, and the link is shown
  as a link. Version 0.1.0a7 also mounted it at the link's path. A frozen tool that
  keeps its original path (`preserve_source`) is mounted once, there. For a complete
  tree, `/tools/NAME/ROOT` is a symlink to it; for a files-mode root it is a directory
  of the pinned entries whose files are symlinks to their original paths. 0.1.0a7
  mounted such a tool at both paths. A conda environment, or a link to any environment,
  declared as an input refuses as a host environment, and discovery skips a directory
  with a `conda-meta` directory. See
  [one path for every file](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#one-path-for-every-file).
- A native files-mode frozen tool now uses three owned paths per entry instead of two:
  the link directory of its `/tools` path adds one. The largest such tool is 66,665
  entries (was 99,997, just under the 100,000-entry limit of one tool); a larger tool is
  refused with `tool:bounds`. The 200,000-path bound itself is unchanged.
- A link inside the project to a conda or pixi environment outside the project, such
  as `.env -> ../shared-env`, is refused with `sandbox:environment` when that
  environment depends on its host location. Start the environment's interpreter by its
  real path outside the project, or remove the link.
- pytest-telescope identifies an environment by starting its interpreter once on the
  host. That start is isolated and never writes bytecode, so identifying an environment
  never writes into it, whatever the calling job's own bytecode setting.
- Failure evidence names a frame in a project module by its project-relative file however
  the module was imported, including through an editable install. Such a frame was
  labeled `<runtime>` before.

### Known limitations

Three things a scoped test can read still name its checkout's location. See
[what a scoped test can still see](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#what-a-scoped-test-can-still-see).

- A test that reads the source directories in the mount table (field 4 of
  `/proc/*/mountinfo`) can observe its checkout's location, which its cache key does not
  contain. Leave such a test ordinary, or add `cache=False` to its scope.

  Why: the frozen view lives below the checkout's `.pytest-telescope/scratch` directory,
  so the source directory of each bind mount names the checkout. The mount points
  (field 5), the mount options and every line of `/proc/self/mounts` name only sandbox
  paths.
- A test that reads the raw bytes of cached bytecode files (`__pycache__/*.pyc`) of an
  environment inside the project can observe its checkout's location, which its cache key
  does not contain. Leave such a test ordinary, or add `cache=False` to its scope.

  Why: each cache file records the path its source had when it was compiled, which lies
  below the checkout. A test that scans the environment's files for absolute paths, or
  reads a cache file's bytes itself instead of importing the module, sees that path.
  Imported modules, `__file__`, `co_filename` and tracebacks report sandbox paths. An
  environment outside the project is not affected. See
  [an environment inside the project](https://pytest-telescope.readthedocs.io/en/latest/bubblewrap/#an-environment-inside-the-project).
- A test that reads the real path of an environment inside the project that is a
  symbolic link to a directory outside it, such as `.venv -> ../shared-venv`, can
  observe that directory's host path, which its cache key does not contain. Leave such
  a test ordinary, or add `cache=False` to its scope.

  Why: the sandbox mounts the environment once, at its real path, and shows the link
  as a link that leads there. The link's text, `os.path.realpath(sys.prefix)` and the
  environment's mount point name that path; `sys.prefix` names `/project/.venv`.

In each case a result cached in one checkout could be reused in another checkout, where
the test would have seen a different value.

### Performance

Both benchmarks below ran on one workstation under the same outer limits as the
2026-10-21 campaign: 4 CPUs, 8 GiB and five interleaved repetitions. Every measurement
runs the 16-case workload fresh, so the numbers show execution overhead, not the benefit
of reuse. The campaign measured 0.1.1 with pytest 9.2.0 and pluggy 1.7.0. All 50
measurements were valid (`benchmarks/results/2026-11-11-bubblewrap.json`). Against
2026-10-21, plain pytest was slower: its median wall time rose from 0.854 to 0.889 s, a
factor of 1.04. Every pytest-telescope series was faster. By median wall time, the
ordinary route fell from 1.07, 1.07 and 1.08 s to 0.98 s (factors of 0.90 to 0.92).
Scoped cases on 1, 2 and 4 workers fell from 3.92, 2.22 and 1.36 s to 3.80, 2.16 and
1.32 s (0.97). Scoped batches fell from 1.62, 1.26 and 1.28 s to 1.59, 1.23 and 1.23 s
(0.96 to 0.98). Median CPU time changed by similar factors: 1.04 for plain pytest and
0.90 to 0.98 for the others. Relative to plain pytest, scoped cases took 4.27, 2.43 and
1.49 times its wall time (was 4.59, 2.60 and 1.59). Scoped batches took 1.79, 1.39 and
1.38 times (was 1.90, 1.48 and 1.49). The ordinary route took 1.10 to 1.11 times (was
1.25 to 1.26). The two campaigns differ in more than this release: the earlier one
measured 0.1.0a4 with pytest 8.3.5 and pluggy 1.5.0.

A second, interleaved benchmark therefore isolates this release. It measured 0.1.0 and
0.1.1 on pytest 9.2.0 with otherwise identical packages. The two versions alternated
measurement by measurement, for seven configurations. All 70 measurements were valid.
Its record is not checked in. No series had a slower median in 0.1.1. By median wall
time, scoped cases fell from 4.43 to 3.86 s on 1 worker (0.87) and from 1.70 to 1.38 s
on 4 workers (0.81). Scoped batches on 1 and 4 workers fell from 1.92 to 1.74 s (0.91)
and from 1.45 to 1.37 s (0.95). The ordinary route fell from 1.10 to 1.05 s (0.95) and
from 1.08 to 1.02 s (0.94). Median CPU time fell by factors of 0.77 to 0.95. This
comparison was noisier than the campaign. Plain pytest, which runs no pytest-telescope
code, measured 0.923 and 0.901 s (0.98) beside the two versions. The sample ranges of
the two versions overlapped in every series. Of the 30 paired pytest-telescope
measurements, 0.1.1 was faster in 28 and slower in two. Read the smaller differences,
for the ordinary route and scoped batches, with that noise in mind.

### Qualification

- `scripts/check.py --functional-workers N` runs the functional stage on `N` pytest-xdist
  worker processes. The default stays one serial process. With more than one worker, the
  gate first records the functional membership from one serial collection. Every worker
  must reproduce that one membership record exactly; otherwise the gate refuses before it
  schedules any test. A crashed worker is not replaced.
- The `dev` extra pins the worker runner exactly: `pytest-xdist==3.8.0` with its transport
  `execnet==2.1.2`.
- The CI and release workflows use four workers. In local runs limited to 4 CPUs, the
  serial functional stage took 13 to 16 minutes, close to its twenty-minute deadline, and
  four workers took 4 to 5 minutes.
- The CI and release workflows try the Bubblewrap installation at most 3 times, 30
  seconds apart, and then fail the job with an error.

## 0.1.0 (2026-11-10)

- Add per-scope environment declarations that distinguish absent, empty and valued
  inputs and affect only their consumers.
- Add explicit frozen-tool manifests, selected runtime/configuration files and closed
  native startup views without installing a tool or widening undeclared inputs.
- Authenticate declared imported helpers separately from a case's actual module,
  class/callable and selected literal-parameter ownership.
- Add the opt-in `available-v1` batch fixture guard, preserving precise scopes and
  conservatively refusing possible shared fixture or package lifetimes split across groups.
- Retain observed phases, reason digests and actual attempts after late refusals.
  Default results use schema 4/accounting 1; guarded results use schema 5/accounting 2.
  Strict worker protocols and cache envelope 8 reject incompatible older evidence.
- Bind the installed-candidate gate to exact source, wheel, interpreter and import bytes
  with schema 2. Default checks require no Node selection or program-profile preparation.
  Move five Node/program and nine installed-distribution qualification nodes intact to
  explicit compatibility benchmarks; their new compatibility execution remains unrun.
- Keep `all` as the default and sole full/release qualification profile. Explicit `core`
  compatibility checks retain ordinary behavior and unsupported-adapter refusals while
  recording the exact real fixture-guard positives excluded from that profile.
  Verify final membership after collection callbacks finish and refuse late changes
  before test bodies or a success receipt.
  Preserve the complete core partition across exclusion callbacks and reject additional
  callback deselections before bodies.
- Preserve qualification bytecode suppression through isolated pytest fixtures and
  their ordinary-session children; keep installed-package verification strict.
  Allow twenty minutes for the functional stage while retaining five-minute limits
  for other stages and the existing bounded process cleanup.

New performance is unmeasured. Frozen-checkout/history capture and its proposed
selector are deferred and are not implemented by this release.
Prior 0.1.0a6 guarantees and historical qualification remain unchanged.

## 0.1.0a6

- Moving a checkout with pytest assertion-rewrite bytecode no longer refuses valid
  literal telescope declarations. Declaration validation uses the module's current
  project location while preserving source-position, literal-argument and provenance
  checks.
