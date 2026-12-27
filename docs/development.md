# Local development

This page is for contributors to pytest-telescope. It covers the development
environment, the full check that every change must pass, and how tests are classified.
You do not need it to use pytest-telescope in your own project.

The *functional gate* is the behavioral test stage of the full check below. Checks that
depend on a particular host installation, such as a real browser, Node runtime or
installed package, are *compatibility benchmarks* instead: they run only when selected
explicitly and are described in the [benchmark guide](benchmark.md).

Use a dedicated Python 3.11+ virtual environment. From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install '.[dev]' 'pytest==9.2.0'
mkdir -m 700 /var/tmp/telescope-check-scratch
export TMPDIR=/var/tmp/telescope-check-scratch
python scripts/check.py --artifacts /tmp/telescope-check
```

Choose a `TMPDIR` outside `/tmp` and `/dev/shm`: each sandbox mounts its own private
scratch over both, which hides the stand-in system directories that some functional tests
create below `TMPDIR`.

The check command runs Ruff lint and formatting checks, builds the sdist and a wheel
from it, validates package metadata, checks the [agent plugin](skills.md), builds
documentation with warnings as errors, installs the built wheel without dependencies,
verifies that installed candidate, and runs the behavioral tests and benchmark-harness
unit checks. It requires a virtual environment and uses its interpreter throughout. The
artifact directory must not already exist; use a new directory for another run. Build
dependencies may need network access. No package is uploaded by this command. Each stage
has a five-minute deadline, except the behavioral suite, which has twenty minutes.
A timeout fails the gate.

The plugin check is `python scripts/check-plugins.py`, which you can also run alone. It
checks that the plugin manifests parse and carry the package's name, version and
description, that the skill and `AGENTS.snippet.md` are well formed, and, in the full
check, that the sdist contains the plugin files and the wheel does not. When the `claude`
or `agy` command is on `PATH`, that client's own `plugin validate` runs as well, with a
temporary home directory; a machine without the command, such as a hosted runner, skips
it. `--no-native` skips both.

## Functional test workers

Most functional tests start real Bubblewrap sessions, interpreter probes or pytest
subprocesses and wait for them, so one serial process leaves most of a multi-CPU job idle.
`check.py --functional-workers N` runs the behavioral suite on `N` worker processes; the
default is one, the serial run. A larger count is an explicit resource request: each worker
starts its own sandboxes, so give the outer job at least `N` CPUs and memory for `N`
concurrent sessions. The hosted workflows pass `--functional-workers 4` on their 4-vCPU
runners. In local runs limited to 4 CPUs, the serial suite has taken 13 to 16 minutes,
close to its deadline, and four workers have taken 4 to 5 minutes.

With more than one worker, the gate first records the functional membership from one
ordinary serial collection, with the same profile selection and refusals as a serial run,
before any test body. [pytest-xdist](https://pytest-xdist.readthedocs.io/) then runs
whole test files on the workers, each started isolated and without bytecode writes, like
the gate process. Every worker repeats the profile selection on its own collection and
must reproduce the recorded membership exactly. The gate refuses before scheduling any
test when a worker reports a different collection, and a worker refuses before its first
body when its collection changes after it was reported. A crashed worker is not
replaced. A successful run also requires every worker's confirmation that it ran the
recorded membership. The membership file is the same for every worker count.

The gate verifies the installed candidate's import origin once, in its own process,
and passes that origin to every worker. A worker compares its own `pytest_telescope`
import with it at configuration, as the gate process does after its first import, and
refuses before collecting when it has no verified origin or imports the package from
anywhere else.

The development extra pins the worker runner exactly, `pytest-xdist==3.8.0` with its
transport `execnet==2.1.2`, as it pins the documentation toolchain. Every qualification
therefore starts and binds its workers through the same runner version; change both
pins together, with a full qualification on the new versions.

## Full qualification and core compatibility

`check.py --functional-profile all` is the default and the only full qualification,
release or guarded-landing verdict. It runs every functional test, including the real
fixture-guard positives. Those positives require an actual supported adapter: pytest
9.1.1 or 9.2.0. An unsupported actual version refuses this profile before test bodies;
the gate does not silently choose a smaller suite.

`check.py --functional-profile core` is an explicit compatibility or diagnostic run.
It retains all core tests, version-independent guard checks and actual unsupported-adapter
refusal controls. It deselects only real positive cases marked `requires_fixture_guard`.
It never skips or marks those cases as expected failures, and its result cannot stand
in for a full verdict. The CI matrix selects `core` for pytest 8 and pins pytest 9.2.0
with `all`; the publishing workflow also requires `all`.

Apply that marker to the smallest case or parameter that actually needs a supported
invoking adapter. This includes real capture/inspection refusal controls and accounting
checks whose fixture first runs an admitted guarded project. Keep pure protocol,
converter and callback controls, invalid declarations rejected before adapter admission,
ordinary/default behavior and unsupported-version refusal tests in `core`. A combined
tool-link test marks only its guarded parameter; its ordinary parameters remain core.
Collection receipts, rather than a static function count, establish the exact partition.

Both `functional_gate.py` modes require the same explicit `--functional-profile`
argument. The `tests` mode additionally requires `--membership` naming a new owned
artifact file and accepts `--workers` with a positive count; `harness` mode accepts
neither argument. Before any test body, the actual pytest collection records a bounded,
exclusively created schema 1 membership object with exactly `schema`, `profile`,
`pytest_version`, `selected` and `deselected`. The last two fields contain complete
node-ID lists, not only counts. The `all` profile admits no deselections. The `core`
profile admits exactly its marked positive cases as deselected; an ambient selector or
other unexplained deselection refuses before execution rather than being credited to the
profile.

This boundary includes late collection callbacks and collection-hook wrapper teardown.
All collection callbacks must return before final membership is verified and its receipt
is written. Removing, adding or deselecting cases after the earlier selection check
refuses before any test body, even when the earlier snapshot still matches the requested
profile. A post-run mismatch cannot repair a body that already executed under false
membership evidence.

For `core`, fix the intended selected and excluded cases before notifying exclusion
callbacks. Those callbacks still run. Only the gate's exact exclusion notification is
owned by the profile; additional notifications inside a callback remain external.
Neither a recursive notification nor a silent callback removal may erase a case from
the complete partition or allow a body to run before refusal.

The final gate result records `functional_profile` and `verdict_kind`: `full` for
`all`, `compatibility` for `core`. A successful `core` result remains compatibility
evidence. The candidate binding remains schema 2 with its existing exact fields;
profile selection is invocation and stage evidence, not a new product or binding field.

Use new, owned scratch and artifact paths for each attempt. The example above creates
the scratch directory before the gate starts; remove that directory after the gate has
terminated and its owned children have been cleaned. The outer job must still enforce
its explicit CPU, memory, scratch-byte and inode limits. When a resource coordinator
already provides an existing absolute `TMPDIR`, retain that claimed directory instead
of assigning a different location.

## Installed candidate and functional prerequisites

The default gate requires the
ordinary Python/pytest/Bubblewrap runner and build/documentation dependencies. It does
not accept `--node`, select a program installation, prepare the `node` or `installed`
profiles, or dispatch compatibility benchmarks. Those actual program-qualification
cases are selected and prepared explicitly through the
[benchmark path](benchmark.md#program-and-installed-distribution-migration-ledger).

The outer job must provide an existing absolute `TMPDIR` and explicit resource limits.
All subprocess scratch and temporary test inputs stay below
that actual caller-provided directory. The new artifact directory holds the complete
logs, final result and candidate evidence; it is not a substitute scratch location.
Automated callers must provide these same prerequisites explicitly. A hosted runner's
temporary directory can supply `TMPDIR` when it exists and belongs to that job.
Missing runner prerequisites must stop
before any build, installer or qualification stage. Workflow-entry unit controls load
the actual workflow invocation and exercise gate preflight with owned interpreter,
and stage doubles. They do not qualify hosted actions or run an installed gate.

After building and installing the exact candidate wheel with the gate interpreter,
a standard-library-only guard verifies the candidate before importing it. The guard
compares the complete package file membership and bytes against both bounded wheel
members and the current checkout's `src/pytest_telescope`. The installed package must
resolve under that interpreter's actual site-packages, with the distribution version
matching the wheel and source project. Missing, extra, changed or unverifiable package
members refuse. An editable install, checkout import or unrelated installed copy cannot
stand in for the candidate wheel.

The guard bounds wheel/package membership at 4,096 entries, each file at 16 MiB and
total package or wheel content at 64 MiB. Gate evidence is bounded at 4 MiB. Duplicate
or noncanonical wheel paths, links and special files refuse. Owned package/ZIP controls
exercise these guards with explicitly identified source, distribution and origin
doubles; separate controls use real short child processes for deadlines and cleanup.
Those unit controls do not establish that the candidate wheel was installed. Only the
actual installed-candidate gate can provide that evidence.

Install with `--no-compile`, disable bytecode writes during qualification, and reject
residual `.pyc` files in the installed producer package. Otherwise cached bytecode could
bypass verification of its Python source bytes. This guard is specific to the candidate
`pytest_telescope` package. The explicit installed-plugin benchmark still supports its normal
explicitly pinned bytecode, including its thirteen selected `.pyc` files, and verifies
those actual bytes under the [installed-Python contract](bubblewrap-api.md#installed-python-distribution-records).
Isolated Python child commands that can import the candidate must pass `-B` explicitly:
`-I` ignores the inherited `PYTHONDONTWRITEBYTECODE` environment setting. These controls
preserve strict installed-package verification; deleting or ignoring generated producer
bytecode after a test is not a successful qualification.
When a test replaces a child environment, retain `PYTHONDONTWRITEBYTECODE=1` as well.
The invoking interpreter's `-B` flag is not inherited by a later Python process.
This matters for an isolated pytest caller that starts an ordinary Telescope session:
the ordinary session correctly inherits the caller's environment. Its fixture must
preserve the qualification policy through that boundary without changing ordinary
execution semantics or disabling the installed plugin being tested.

The new candidate binding uses schema 2 with exactly `schema`, `root`, `source`,
`wheel_path`, `wheel` and `interpreter`. It binds source HEAD/tree, complete wheel
identity and the exact invoking interpreter. There is no Node field. Old schema 1,
missing fields and extra fields refuse; there is no compatibility fallback.
After building and installing the candidate, the gate writes a fresh binding and passes
its exact SHA-256 and owned scratch to `functional_gate.py` in `tests` and `harness`
modes. There is no default `prepare` mode, prerequisite receipt or admission argument.

Validate source, wheel, installed membership/version/import origin and interpreter
before importing the producer and again after each stage. A changed source or substituted
installation invalidates the gate even when the test process exits successfully.
Explicit benchmark preparation retains its existing named profiles and exact hashed
receipts; those are separate evidence and cannot stand in for the candidate guard.

Functional pytest has a 1,200-second deadline. Other stages retain their 300-second
deadlines. Capture each stage's
complete output once, with an 8 MiB bound; overflow fails rather than silently truncating
successful evidence. On timeout or failure, stop dependent stages, terminate owned
processes with a ten-second TERM grace followed by a ten-second KILL/reap bound, and
clean up only owned scratch. Record one exclusive complete log and result per attempt;
cleanup failure also prevents a successful verdict. Retrying requires a new artifact
directory and a fresh candidate binding. There is no silent fallback, prerequisite skip or
installer called from a test.

Actual [browser execution](benchmark.md#browser-execution-benchmarks) remains outside
this functional gate. The separate benchmark-harness unit checks
remain required; they do not dispatch the real-browser benchmark. A functional gate
does not establish browser navigation, clicking, layout or rendering coverage.

The behavioral suite needs Linux and a `bwrap` executable that can create user, mount and
PID namespaces. Tests that launch Bubblewrap are required controls: they are never
skipped or marked as expected failures. On a host whose security policy denies those
namespaces, they fail with the `sandbox:namespaces` refusal, and the gate fails. Do not
weaken the host policy to work around that; run the gate on a host that permits
Bubblewrap. Ordinary routing, declarations, planning, the interpreter probe and refusal
classification are tested without launching Bubblewrap and pass on any Linux host.

Behavioral tests cover what a scoped test can observe: declared files present at
`/project` and nowhere else, undeclared project files absent, nothing mounted at the
project's host path, test modules and editable installs naming the one `/project` root,
the host interpreter and installed packages usable but read-only, isolated child
interpreters importing declared source through rewritten editable installs (including an
environment inside the project, without modifying the frozen copy or any environment
file), stale bytecode of a rewritten module never loaded, writes outside private scratch
refused, fresh scratch per sandbox, and descendants. Location-blindness tests search
what a scoped session and its isolated children can read for the checkout's host path:
environment variables, interpreter state, tracebacks, installed metadata and the process
and mount tables. A channel that is still open is stated by a test of its own, never
left out silently. They also cover ordinary routing staying fresh
and unsandboxed, case and batch modes, parallel workers, exact cache invalidation
(declared inputs, interpreter, installed distributions and the environment's references
into the project), reuse across identical checkouts at different paths (including
fixture-guard identities and case identities built from the checkout's name), new test
inventory,
corrupt/concurrent records, deadlines, retry exhaustion and cleanup. Every test owns and cleans up its projects. A test that
simulates a host refusal with a stand-in `bwrap` says so in its name. Avoid tests that
assert source code or documentation text instead of observable behavior.

[Remote result store](result-store.md) tests never reach a network. Controller behavior
is tested against an in-memory object store installed where a `gs://` URL resolves to its
client. The `gs://` backend itself is tested through the real Google Cloud Storage
client, which the development extra pins: a transport adapter mounted on the client's
HTTP session answers its requests from memory, so the tests observe the actual requests,
including the range, the creation precondition and the absence of client-side retries.

Functional tests use portable controlled inputs. Their ordinary Python, pytest and
Bubblewrap runner dependencies remain normal test infrastructure; using those programs
does not itself make a test a compatibility benchmark. Classify a case by its purpose
and inputs. A case whose purpose is to qualify a selected host compiler/toolchain,
native loader/ABI, derived preload, installed command or actual checkout/install layout
belongs to a separately selected
[compatibility benchmark](benchmark.md#portable-inputs-and-host-qualification).
Naming, copying or pinning that installation does not establish portability. Such
qualification is not a functional prerequisite. Actual browser execution is always a
separately invoked [benchmark](benchmark.md#browser-execution-benchmarks), including an
owned page with explicit runtime inputs. It is not required by the functional gate.
Pinning whatever a developer happens to have installed does not make that installation
a portable fixture.
Host-dependent runtime compatibility checks run separately under
[`benchmarks/frozen_runtime`](benchmark.md#installed-runtime-compatibility-benchmarks),
outside the default functional gate. Portable frozen-input declarations, data views,
identity, transport, error handling and cleanup remain functional controls. An ordinary
program dependency is not a blanket exemption or a blanket ban: assess the actual
case's purpose and whether its asserted behavior has portable owned inputs. Deterministic
doubles must be identified as such; they do
not establish browser navigation, clicking, layout or rendering coverage.

The earlier unlanded ambient-configuration preservation controls are superseded by the
[declared configuration contract](bubblewrap-api.md#declared-native-system-configuration).
Their recorded failures remain historical evidence; removing the superseded mechanism
does not turn those failures or unexecuted proofs into passes.

Replacement functional coverage must exercise actual runtime validation, capture,
projection and Bubblewrap execution with owned configuration fixtures. It must show
exact frozen bytes and modes, readonly access, undeclared and unselected sibling
absence, pinned loader-cache bytes and the fixed empty `0444` preload file. Required
controls also cover static and dynamic profile selection, consumer-only invalidation,
source/copy mutation, safe links and conflicting mappings, unchanged nonconsumer views,
bounded retry/cancellation, and cleanup before publication. Source/configuration
descriptors must not enter mount setup or children. Startup must use the closed view
before interpreter, site or project imports. Do not inventory real `/etc` or use host
credentials as fixture inputs. Data-mode injection alone does not qualify a native
runtime, nor does a source-snapshot check qualify an installed wheel or ambient runtime.

Static trigger coverage is separate from full worker compatibility. A tiny owned static
ELF can exercise actual runtime classification and a direct-program filesystem view.
A synthetic standard prefix description used by such a test qualifies the startup path
model only; it does not establish that CPython starts. A claim about startup of a selected
native worker requires its actual invoking interpreter description and explicitly pinned
runtime, loader cache and pytest dependencies. That qualification claim cannot be
replaced by a double. Adding a dynamic worker runtime to a static-tool test
cannot prove that the static tool alone caused the native profile to activate.

### Derived native witnesses

A tiny owned C source does not make a selected host compiler toolchain portable.
Compiling it against explicit GCC subtools and runtime libraries, then observing an
owned scratch library in a finite-environment child, is an explicit benchmark witness.
Keep its exact source, command flags, tool/runtime closure, symbol/value assertion,
output bounds and cleanup plan together. The child may explicitly name its own derived
scratch output after startup; captured ambient `LD_*` declarations remain invalid and
the fixed empty readonly `/etc/ld.so.preload` rule is unchanged. Such a witness measures
only the actual exercised path, not ABI compatibility or a static proof for future bytes.

An inventory or dry run is planning evidence. An unexecuted compile/load cell remains
unrun and does not block functional qualification. Preserve historical failures and
receipts when reclassifying work; do not relabel them as benchmark passes. A benchmark
campaign requires its own explicit selection and is not started by the default gate.

## Controlled program qualification

Program qualification uses explicit runtime prerequisites for separately selected Node
and installed-plugin benchmarks. The
[installed gate](#installed-candidate-and-functional-prerequisites) verifies the exact
candidate wheel without preparing those program profiles. Full-browser execution is a
separately invoked benchmark. Keeping actual browser execution in separately invoked
[benchmarks](benchmark.md#browser-execution-benchmarks), outside the functional gate,
does not change the filesystem contract or permit broader access.

The explicitly selected Node and installed-plugin benchmarks use the actual invoking worker runtime
alongside explicitly selected program files. Preparation records every selected
file's hash, type and mode in a bounded private receipt. A check compares its initial
declarations against that exact receipt before starting the controller. A missing or
changed prerequisite fails preparation or the check; it does not skip the control,
download a replacement, or widen the filesystem view.
The two-profile preparation path selects Node and installed-plugin profiles. It does not
select a browser executable or browser resources. Browser preparation is requested
explicitly for a separate benchmark and has its own receipt and verdict. A profile's
name and a matching receipt do not classify its cases as functional. All five Node/program
nodes and nine installed-distribution nodes listed in the
[migration ledger](benchmark.md#program-and-installed-distribution-migration-ledger)
remain explicit compatibility benchmarks. Preserve their real assertions and dependencies
when selecting them separately; their execution is not required by the default gate.

The Node driver keeps its `#!/usr/bin/env node` shebang. Its checks exercise the pinned
command directory, argument boundaries, exit status and signal propagation through an
isolated Python CLI child. The installed-plugin controls copy the normally installed
`pluggy` package and dist-info trees into owned fixture storage, including actual RECORD
and usable pyc files. Their source-routing fixture retains the real import locations;
only the owned copies are mutated. The child runs a real plugin hook and reads actual
metadata and resources without a `.pth` file or `PYTHONPATH` override.
An explicitly named Furo metadata tree supplies the unselected sibling control: a
baseline child sees its actual version, while the native consumer cannot discover it.
Only that metadata is used; the control does not execute Furo.

The separately invoked browser benchmark retains full Chromium, the unchanged Node CLI
driver and its real CDP pipe. Its oracle requires navigation to an owned data-URL page and
mouse input that changes the DOM. It needs no external page, DNS lookup or shared browser
service. Browser resources,
the named font configuration and fonts, Node, native dependencies and the worker runtime
are explicit inputs. The browser fixture permits at most 768 MiB of selected program
bytes, 512 MiB per file and 10,000 entries; the worker fixture retains its separate
256 MiB bound. Owned projections hard-link already frozen copies and grant no live
source siblings. The caller still provides aggregate memory, scratch and time limits.
The independent fixture ELF reader permits at most 16 MiB of dynamic string-table
metadata, matching the producer's existing metadata bound. Unique address/size and
in-file mapping, complete reads, string offsets, termination and length checks still
apply; this does not raise the program file or aggregate byte limits.
Each dynamic tool declaration contains its invoking worker runtime, even when the case
also selects a separate worker tool. The frontend fixture must retain Node's actual
bundled dependencies alongside the worker's system libraries, selecting dependencies
per requesting object under the [bounded ordering proof](bubblewrap-api.md#verified-native-library-ordering).
A common system-library override can be ABI-incompatible and is not a valid substitute.
The invoking Python executable explicitly associates every retained native stdlib
extension through its resources. These declarations still need actual program checks;
metadata preparation and graph admission do not establish ABI compatibility. Its sparse
Node prefix preserves relative `bin`/`lib` lookup paths without exposing live siblings.
The empty local-font search directory is not selected. It contributes no page resource
and stays absent in the closed prefix; its source permissions are never rewritten.

Preparation and the individual controls have separate verdicts. Authoring these tests,
or passing a smaller worker or static-program control, does not qualify the Node,
installed-plugin or browser path. Reclassifying an actual browser case does not turn a
previous failure or an unrun case into a pass. Preserve its program, flags, assertions,
bounded cleanup and historical result when moving it out of functional collection.
See the [browser migration ledger](benchmark.md#browser-case-migration-ledger) for exact
case paths. Browser startup permission failures do not authorize sandbox-policy changes.

For documentation alone:

```sh
python -m pip install -r docs/requirements.txt
python -m sphinx -n -W --keep-going -b dirhtml docs /tmp/telescope-docs
```

The documentation uses [Sphinx](https://www.sphinx-doc.org/),
[Furo](https://pradyunsg.me/furo/), and [MyST Markdown](https://myst-parser.readthedocs.io/).
The pinned versions in `docs/requirements.txt` also appear in the development extra.
Sphinx 8.2 supports the project's Python 3.11 development baseline. `-n -W` makes
unresolved references and other warnings fail the build. The directory-HTML builder
preserves page URLs such as `/benchmark/`. Serve the generated directory to inspect it:

```sh
python -m http.server --directory /tmp/telescope-docs 8000
```

Check the quickstart, sidebar links, search, source links, and mobile navigation in a
real browser after layout changes. Stop the local server when finished. Edit navigation
in the hidden MyST toctree at the end of `docs/index.md`; keep runnable examples first.

The CI matrix covers core compatibility on pytest 8 and complete functional
qualification on the pinned supported pytest 9 adapter, with Python 3.11/3.13 Linux
runners and Bubblewrap installed. Every hosted gate runs four functional workers. Core
compatibility is labelled separately and cannot be reused as the full release or
guarded-landing verdict. Keep build and documentation tools in development dependencies.
Use the [benchmark](benchmark.md) to compare fresh execution with plain pytest and
Bubblewrap on the same workload.

Run the gate again for each candidate change.

## Portable overflow checks

`.agcoord/overflow.json`, `.agcoord/Dockerfile`, and `.dockerignore` declare the container
toolchain for overflow execution: Python 3.12 (`python:3.12-slim`) with `git`,
`bubblewrap`, the `pyproject.toml` runtime and `dev` dependencies, and `pytest==9.2.0`
installed in `/opt/venv`. `.dockerignore` restricts the build context to
`.agcoord/Dockerfile` and `pyproject.toml` so non-BuildKit Docker and Podman never send
`.git/`, `.venv/`, build outputs, or local files.

`agcoord.toml` leaves `[run]` eligible for overflow while keeping `[gate]
no_overflow = true`.

- **Portable in a non-privileged overflow container** (no `--no-overflow` needed):
  `ruff check .`, `ruff format --check .`, `python -m build --no-isolation`,
  `twine check --strict`, strict Sphinx `dirhtml` builds
  (`python -m sphinx -n -W --keep-going -b dirhtml docs <site>`),
  `python -m unittest discover -s benchmarks -p 'test_*.py'`, and the 46 pure
  unit/protocol `tests/test_*.py` modules that do not launch real `bwrap` (run
  `pip install --no-deps --no-build-isolation -e .` first, since tests query package
  metadata via `importlib.metadata`).
- **Require `exec` `/tmp` (or `--no-overflow`)**: `tests/test_workflow_gate_preflight.py`,
  `tests/test_cache_contract.py::test_unavailable_sandbox_reports_unknown_inventory_after_bounded_retry`,
  and `tests/test_routing.py::test_scoped_cases_refuse_before_any_test_runs_without_usable_bubblewrap[False]`
  execute stub scripts inside `tmp_path`, so they fail when the container mounts `/tmp`
  with `noexec`.
- **Host-bound — strictly `--no-overflow`**: the full gate (`scripts/check.py`) calls
  `gate.source_identity()`, which reads `.git` (omitted from overflow source layers), so
  it requires `--no-overflow` even on a `userns`-capable pool.
- **Host-bound — require `--no-overflow` or a `userns`-capable pool**: functional suites
  that launch real `bwrap` (roughly 79 of the 127 `tests/test_*.py` modules in an
  unprivileged container with `exec` `/tmp`, including `test_fixture_guard_*.py`,
  `test_frozen_tool_*.py` other than `test_frozen_tool_startup_request.py`,
  `test_helper_*.py`, and `test_routing.py::test_configured_workers_appear_in_plan_and_report`).
  `tests/test_frozen_tool_worker_configuration.py` also expects Tcl/Tk shared libraries
  (`libtk8.6.so`/`libtcl8.6.so`) for CPython's `_tkinter` extension, which are not
  installed in `python:3.12-slim`.

## Unimplemented designs

The [frozen Git checkout design](design-frozen-git.md) records the rules for a feature
that pytest-telescope does not implement. Keep it consistent with the rest of the
documentation, and present it to users only as unsupported.
