# Declarations, inventory and reuse

This page is the canonical contract for how pytest-telescope reads declarations,
discovers cases and decides whether to reuse their results. Read it when you need the
exact rules; the [quickstart](index.md) covers everyday use, and
[ordinary and Bubblewrap execution](bubblewrap.md) describes which tests run in a
sandbox and which files they can see. Every scoped sandbox shows each file at
[one path](bubblewrap.md#one-path-for-every-file): the project only below `/project`.

A *declaration* is a literal `pytest.mark.telescope(...)` marker or a project setting
that names a test's inputs. A *case* is one collected pytest test, including each
variant of a parametrized test. A *bundle* is a named, reusable set of declarations in
`pyproject.toml`. An *inventory* is the complete list of cases that pytest collects from
the configured test files.

## User interface and scope

In the default `case` mode, each scoped pytest case runs and caches its result separately.
That includes each variant of a parametrized test. Declarations stay beside the tests;
there is no separate list of cases to maintain. Discovery includes new test files and
generated cases before accepting cached results.

Use literal declarations beside tests:

```python
import pytest

pytestmark = pytest.mark.telescope(bundles=["application"])


@pytest.mark.telescope(inputs=["data/valid.json"])
def test_valid(): ...


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("a", marks=pytest.mark.telescope(inputs=["data/a.json"]), id="a"),
        pytest.param("b", marks=pytest.mark.telescope(inputs=["data/b.json"]), id="b"),
    ],
)
def test_variant(value): ...
```

Module/class/function/parameter declarations are additive. A literal `inputs`,
`bundles`, `distributions`, `env` or `tools` field makes a case scoped, including an empty list,
even when `default_scoped = false`; an explicit `telescoped=False` on a deeper owner
(class, function or parameter) or a per-definition `telescoped = false` override still
takes priority over an outer scope field. Its effective scope is the union of the files the
dependency graph discovers, those inherited declarations, project defaults, containing
test source and configuration source. A policy-only `cache=False` marker or
absence assertion does not make a case scoped. Any inherited `cache=False` disables
successful-result reuse for that item.

A case without a scope field is scoped by default through the
[cached definition dependency graph](#cached-definition-dependency-graph) (unless opted out
with `telescoped=False`, `default_scoped = false`, or `enabled = false`). An ordinary case
runs in an ordinary pytest session on every invocation and is never cached;
pytest-telescope does not snapshot, walk or hash undeclared project files for it.

Scoped sessions use the invoking environment's installed distributions read-only. An
editable distribution whose source directory lies outside the project is unsupported in
scoped mode, whether its import path comes from a `.pth` file or a setuptools finder;
preflight refuses before starting a scoped session and identifies the distribution and
source path. Install external dependencies as regular, non-editable distributions. An
editable install rooted inside the project continues to resolve through the rewritten
`/project` snapshot, and ordinary, unscoped pytest sessions are not subject to this check.

Declarations cannot name version-control metadata (`.git`, `.hg`, `.svn`), telescope
state (`.pytest-telescope` and an explicitly selected in-project cache directory),
pytest/bytecode caches (`.pytest_cache`, `__pycache__`), or host Python environments
(`.venv`, `venv`, a directory with a validated `pyvenv.cfg`, a conda-style
directory with a `conda-meta` directory, or a link to either). Discovery skips such
directories too. Directory symlinks
require an exact selected frozen-tool binding; all other directory symlinks, special
files and unsupported paths are rejected.

Put test roots and environment settings in `[tool.pytest_telescope]`, shared settings in
`[tool.pytest_telescope.defaults]`, and reusable declarations in
`[tool.pytest_telescope.bundles.NAME]`. Defaults add inputs to scoped cases but do not
make unmarked cases scoped. Include any conftest files, application modules, package
initializers, helpers and resources that collection or the test needs.

The default `case` mode starts a fresh sandbox and pytest session for each scoped case
that needs to run. Module, class and session fixtures are recreated for each case.
Optional [batch mode](batching.md) lets tests share fixtures and scratch within the same
suite and module, provided their expanded scopes are exactly equal. Each batch starts
a fresh sandbox, and its results are reused together. Cases with different inputs stay
in separate groups. Project files are read-only in both modes.

## Static discovery and real pytest agreement

The controller discovers case declarations from structurally selected test source
without importing or evaluating project Python, within the
[parsing limits below](#bounds-and-performance). Use `pytest.mark.telescope(...)`
directly in function or class decorators, module or class `pytestmark`, or
`pytest.param(..., marks=...)` inside literal parametrization declarations. Values must
be literal string lists or booleans. Use bundles to share declarations.

Expressions, computed keyword arguments, marker factories, aliases and generated
telescope markers are unsupported. Pytest collection still supplies ordinary parameter
values and the actual case identities.

A guard installed before project imports checks each marker call against its position
and literal arguments in the frozen source. Collected marks must come from those calls
and have unchanged values. The comparison uses an independent, immutable encoding of
the declaration, so mutating a list passed to pytest cannot change the expected value.
If dynamically constructed markers evade static checks, they fail the session.
They cannot widen a scope or change a route. Source-call authentication and case
ownership are separate checks; authenticating an unchanged call alone does not prove
that its declaration belongs to a particular collected case.

pytest-telescope requires the complete observed declaration set to agree with
the case's legitimate owners before constructing its route or effective grants.
Module and class scopes and function decorators follow the actual module, applicable
class method resolution order and defining callable in the containing test source.
A base class's normally inherited method can have a different lexical owner from the
collected subclass. Same-file membership or a collected-name prefix alone is not
ownership evidence. Reusing an unchanged sibling function/class Mark remains an invalid
extra declaration. Losing any applicable declaration, including an empty scope or
policy-only marker, is also invalid.

For each inline literal `pytest.param` declaration, ownership additionally binds its
enclosing applicable parametrization dimension and selected literal alternative.
Class and function dimensions, independent stacked dimensions and multi-name dimensions
must preserve their actual choices. Every argument in a multi-name dimension must agree
on the same alternative. Parameter values, display IDs, selector aliases and the
function/class owner cannot substitute for that evidence. Only the selected
alternative contributes its Telescope marks; unmarked alternatives remain independent.

Ownership binding uses bounded, verified collection provenance. Implementation-specific
metadata must be checked against its concrete construction and lifecycle in the
supported Python 3.11/3.13 and Pytest 8/9 qualification profiles; it is not assumed
stable across versions. In particular, a collected item's parameter indices need not
retain dimension-alternative indices after Pytest constructs the Cartesian product.
Unknown, malformed, stale or inconsistent ownership evidence must refuse explicitly,
without guessing a shape or choosing an alternative from equal values or node labels.
Ordinary `pytest.Function` collection is the supported boundary; custom item kinds or
collection changes that cannot establish this ownership agreement are unsupported.

An ownership disagreement is a declaration error: the Python API raises
`DeclarationError`, and the CLI reports `declaration_error` with exit status 4.
The runner must neither discard invalid extra origins nor widen a scope, change a route
or retry in ordinary mode to accommodate them. A refusal still does not prove that no
earlier ordinary case executed.

For a scoped view, this source guard also authenticates literal calls in explicitly
readable frozen Python helpers, including package initializers and nested imports.
Declare every required helper, initializer and import-time resource in the consumer's
scope; the controller does not resolve imports or search undeclared source. A helper
outside structural test membership can be imported without collecting its tests.

Authentication and inheritance serve different purposes. A helper's literal marker
can be valid at its own exact source position without becoming a declaration inherited
by the consumer. Importing that helper does not grant its own inputs, bundles, local
metadata, environment names, absence assertions or cache policy to the importing case.
Its own `env` declaration does not forward or key host values for that consumer; the
consumer must declare or inherit those names independently. Attaching a foreign
helper marker to a selected case is unsupported; effective case declarations belong to
that case's containing test source.

The guard identifies a declaration by the calling module's current `__file__` within the
project. Cached assertion-rewrite bytecode can keep an old checkout filename; the guard
refuses missing, invalid or outside-project module origins instead of falling back to
that embedded filename. Helper origins use the same exact project-relative identity;
matching a basename or a marker's arguments is insufficient.

Files scoped by module-level `pytestmark` are collected in a sandbox. Its view combines
those files' potential declarations with the suite's project defaults and configuration,
including the union of their declared environment names. Collection
checks that every case inherited its module's scope. If a case did not, collection fails
without retrying with more files. No case body runs in this combined collection view.

The suite's ordinary session collects the other files, including files that mix ordinary
and scoped cases. Pytest discovers dynamic and parametrized cases and associates their
inherited markers with the source declarations. Hooks cannot add, remove or change cases
after collection has been validated. Duplicate or invalid node identities are errors.

Each scoped execution begins a new sandbox with only that case's effective scope, before conftest/test imports. It collects its containing file, verifies the actual item/declaration inventory against discovery, and executes exactly the selected item in case mode. Batch execution instead validates the complete containing-module inventory and the requested ordered subset before executing that equal-scope group. A scoped execution missing a shared collection dependency fails with bounded collection evidence; it does not borrow another case's inputs. Common import/parametrization dependencies belong in shared declarations. In a mixed file, the whole file, including its ordinary cases, must collect identically inside each scoped case's view.

## Inventory, selection and reuse

Inventory and execution have distinct strict result schemas. A successful sandboxed collection reports collected nodes and declaration assignments, never executed passes. It becomes reusable only after the sandbox exits cleanly with validated bounded records. Ordinary session inventories are never reused.

The strict worker `declaration_error` boolean distinguishes a validated failed pytest
session from an actual declaration refusal. A plugin setting exit 4 after a passing body
fails the group and run while preserving its observed reports; it does not trigger a
declaration refusal or cancellation of unrelated work. A true declaration error requires
exit 4 and incomplete evidence. The controller retains available evidence before the
typed refusal, drains owned work and publishes no pending successes. Missing or invalid
flags are refused without inference from exit codes. See the
[protocol and cache versions](result-schema.md#internal-protocol-and-cache-versions).

The scoped inventory key covers the exact frozen collection view, current test-file membership, static declaration registry and readable helper guard registry, pytest configuration, relevant environment, full effective arguments/selectors, the sandbox identity (policy, interpreter, installed distributions and the environment's references into the project) and runner implementation/version. Every invocation re-freezes current declared inputs before accepting an inventory hit. File addition/deletion, declared-resource changes or changed dynamic-collection inputs invalidate it. `--force` and `--no-cache` refresh inventory. Any statically present scoped cache=False policy conservatively disables inventory reuse; unrelated cacheable case results may still be reused after fresh collection.

Result keys cover each scoped case's actual node identity, effective literal declarations, exact executed snapshot, validated containing-file inventory/declaration digest, full options/selectors and the sandbox, environment and runner identities. They do not include an unrelated case's resource bytes or environment values merely because collection saw them. Thus changing one declared resource refreshes collection but preserves unrelated case result hits. Failures, interrupted/invalid records and incomplete cleanup never become hits.

The validated declaration inventory must include bounded structural ownership and selected
alternative evidence. That agreement must bind inventory, case and group contexts, so stale
ownership cannot reuse an earlier inventory or success. Raw parameter values, display
IDs and environment values remain outside persistent ownership records and normal
diagnostics.

An optional [remote result store](result-store.md) supplies case and batch records that
the local cache lacks. A fetched record passes the same validation as a local record
before it is written into the local cache and reused; an invalid or unreadable one is a
miss, and a store failure never fails the run. Inventory records are never fetched or
uploaded.

The guard registry is bound to the same exact readable view. Changing a declared
helper's bytes invalidates its consumers; a helper available only to another case does
not join this case's registry or result identity. Stale or malformed registry evidence
cannot make an inventory, case or batch record reusable.

A selected frozen-tool project link is a verified data binding, including when its
project name ends in `.py`. Its external target is not an authenticated project helper
origin. Each readable view must select the exact binding and retain its captured link
text; helper authentication does not follow that link into external source.

Full current inventory is accounted for before selectors: selected cases are executed/reused/failed; other cases are explicitly unselected. `-k`, `-m` and node selectors use actual pytest semantics. Summaries report collection separately, actual case counts by route, fresh versus cached pass/skip outcomes, and no invented file-target granularity. Cache hit acceptance cannot hide new files/cases. Plan remains a nonexecuting static preview and explicitly does not claim real collected-case enumeration.

Implicit structural files are collection boundaries, not explicit requests for a case.
A validated collection establishes file coverage independently of collected-case aliases.
An explicit file target can therefore yield zero cases, including when collection skips
the file; retain actual collection skip evidence without inventing a selected case. An
explicit `file::node` selector must match a genuinely collected alias: coverage of its file
alone does not satisfy it. This applies to ordinary and scoped collection and to reused
scoped inventory.

## Frozen tool capture and reuse

Literal `tools` names compose through the same inheritance, default and bundle rules as
other scope inputs. Registration/defaults alone do not change an ordinary route. Only
tools needed by structurally possible consumers have their manifests and external
closure prepared. The [versioned manifest](bubblewrap-api.md#frozen-tool-manifest)
lists exact supported bytes, types, source modes, link text and runtime relations.

Scoped discovery may receive the union of potential tools for its files, including a
compatible union of command maps, closed library trees and declared configuration.
If any selected runtime requires the native profile, discovery receives its closed
`/etc` view. No case body executes there.
Each case or identical-scope batch receives only its complete effective closure, before
imports and recollection. Missing execution dependencies cannot be borrowed from another
case. Tool names and identities participate in [batch equality](batching.md#exact-scope-and-deterministic-membership).
Conflicting aliases, configuration entries, loader mappings or command names refuse
the union; there is no arbitrary winner or relaxed execution view.

Consumer identity includes selected manifest bytes, automatically included lock files
and project-link relations, coverage mode, source/logical mappings, normalized entry
records, actual content/modes/link texts, executable and Python runtime relations,
loader/cache/search trees, closed configuration selection and command lookup. Exact
configuration bytes, modes, links, mappings and the fixed empty `0444` preload control
are consumer inputs; undeclared ambient `/etc` membership and metadata are not.
The collection identity uses its required union; case/group keys do not inherit unrelated
external bytes from that union. Updating
a valid manifest and its matching installation refreshes the affected consumer. A stale
pin refuses. An unrelated narrow case remains reusable when only another tool's external
contents or manifest changes; editing project configuration retains its existing broader
invalidation. A source mutation during an invocation is never accepted as a new context.

For example, structurally included files contain separate consumers of tools A and B.
Updating B's installation and matching manifest leaves A's case record reusable, while
refreshing collection and B's context. Changing B's bytes without updating its pins
instead refuses the required collection union, even with `-k` or a node selector that
selects only A. Those selectors do not remove B's file from structural discovery.
Previously valid A records survive that refusal; no new result is published. An API
`structural_files` boundary excluding B's separate file removes B from the required
union and permits A alone. Record reusability and admission of an invocation are
distinct: a mid-invocation source change also prevents pending publication.

Capture runs in the invocation's owned staging, without the cache lock. It performs
bounded no-follow entry reads, before/after source checks, a complete final source-record
pass and independent staged-content verification. It never hard-links mutable source
files. Immutable owned material may be shared between its views. Recheck relevant source,
manifest, lock and frozen records before accepting inventory/result hits, before execution,
and before new record publication. Corrupt or partial owned material is infrastructure
failure, not a valid snapshot. Old valid cache records survive unsuccessful new work.

| Frozen-tool bound | Maximum |
| --- | --- |
| Registered/referenced tools | 64 |
| Source anchors per tool | 32 |
| Entries / traversal visits across selected tools | 100,000 / 200,000 |
| Aggregate materialized owned paths, including every view | 200,000 |
| Normal owned-tool cleanup / abandoned recovery | 60 seconds each |
| Path components / UTF-8 path or link bytes / link hops | 64 / 4,096 / 32 |
| Individual file / bytes per tool / aggregate tool bytes | 512 MiB / 2 GiB / 4 GiB |
| Manifest encoding per tool / aggregate manifest bytes | 16 MiB / 32 MiB |
| Executable, library, resource and subprocess relations per tool | 4,096 |
| Declared installed Python distributions | 64 |
| Command names per tool / selected scope | 256 / 1,024 |
| Native loader search-directory declarations per tool | 64 |
| Retained native ordering proof state | 65,536 context/object/dependency/name/alias tuples |
| Native invoking-interpreter observed search paths / site paths | 64 / 64 |
| Selected native invoking-interpreter `pyvenv.cfg` | 64 KiB |

These tool-file bounds are separate from the project snapshot's source-file bound.
Native lookup also follows the [bounded process-context proof](bubblewrap-api.md#verified-native-library-ordering).
Its expansions and comparisons share the existing traversal, deadline and cancellation
budgets. Resource associations, search-tag order, effective targets and context name
mappings bind identity. Collection unions reprove these identities, including combined
resources of the same executable; shadowed files cannot change the winning dependency.
Hash/copy uses bounded chunks; a large admitted executable is not read into one buffer.
Declared system configuration counts toward these same entry, byte, path and traversal
bounds. Its owned readonly projection contains only selected pinned entries and the
fixed loader controls; no separate ambient-configuration inventory is captured. Source
descriptors remain controller-local and are not passed to mount setup or children.
Native view identity also includes the supported invoking-interpreter path description,
aliases, closed prefix destinations and startup flags. These
[startup closures](bubblewrap-api.md#invoking-python-startup-closure) can narrow `/usr`
and the actual virtual-environment prefix to selected entries; no host siblings remain
under those projections. Uncovered environment bind destinations refuse before reuse
or launch, rather than reopening the declared view.
Each capture attempt has the lesser of the configured session timeout and 120 seconds,
with cancellation checks during traversal and hashing. There are at most two attempts,
each with fresh exclusive staging. Bounds refuse explicitly without truncating entries
or installing a smaller/different executable.

Missing declared inputs or malformed declarations are declaration errors. Unsupported
versions/layouts, exceeded bounds and incompatible declared pins use `tool:frozen-v1`,
`tool:layout`, `tool:bounds` and `tool:identity` respectively. Observed source mutation,
I/O failure or corrupt owned capture gets bounded infrastructure recovery. Cleanup
uncertainty is terminal: stop new work, drain owned children, preserve existing records
and publish none of the invocation's pending successes. Remove only owned staging/views;
restore directory traversal/write permissions only on verified owned material after
views finish, never on source paths or symlink targets. A refusal does not authorize an
ordinary replay or prove earlier ordinary cases never ran.

Verification of restrictive owned directories uses read handles acquired before their
final frozen modes are applied; verification does not widen a live view's permissions.
These controller-only handles refer to owned copies and projections, never source
directories, and are not transported to children. Verification checks that each held
inode still corresponds to its declared owned path. Cleanup restores only the verified
owned inode and closes retained handles on every exit and before retry. Descriptor
exhaustion follows the bounded infrastructure-failure path, without changing caller limits.

Materialization reserves a complete bounded set of new owned paths before creating it.
The aggregate includes capture copies, tool and projection roots, empty ancestors,
closed-view members, the link directory of each files-mode root that keeps its original
path (one owned path per entry), command directories/symlinks and fixed loader controls.
A files-mode tool that keeps its original paths therefore uses up to three owned paths per
entry: its capture copy, its closed-view member and its link. With the fixed controls of
the native profile, a single native files-mode tool of N entries whose entries all lie in
closed views uses 3N + 5 paths, so the largest such tool has 66,665 entries; larger ones
refuse with `tool:bounds`. A files-mode root outside closed views uses two paths per entry.
Count each
directory-entry path once; separate hardlink destinations count separately even when
they share an already-owned inode. Reusing an existing view adds no paths. A reservation
that would exceed 200,000 refuses with `tool:bounds` before accepting the view or
publishing results, without truncation or leaving new view members behind.

After a partial failure, retain the reservation until verified owned cleanup removes
its paths. A fresh capture attempt resets accounting only after complete cleanup.
Normal removal and abandoned recovery use the same capacity and a 60-second deadline,
counting each owned path once rather than counting a directory again when traversing
its children. Neither follows symlink targets nor changes source permissions. Cleanup
uncertainty is terminal and preserves previously valid records. These bounds govern
owned tool material, not caller CPU, memory, process or filesystem resource policy.

A late typed declaration/capability refusal preserves its type and capability while
retaining available session observations in the strict versioned
[refusal accounting](result-schema.md#retained-observations-after-a-late-refusal)
object, unless a terminal cleanup failure occurs in another unit of the same phase or
during outer invocation cleanup, in which case the cleanup failure supersedes the
refusal and the invocation reports an infrastructure failure. Otherwise it is still a
refusal, with no nested overall success verdict and no pending publication. An early
refusal has no accounting object; bounded unavailability is explicit.

Public evidence identifies tool names and failure categories, never external source
paths, file contents, secret values or raw tool stderr. The cache and worker protocol
retain opaque context identities, not raw tool-source inventories. The invoking runtime,
normal phase/lifecycle validation and output/session/cardinality limits remain in force.

## Bounds and performance

Directory and glob discovery share a default budget of 200,000 visited entries,
including test-root discovery. Set optional `max_visits` in `[tool.pytest_telescope]`
to an integer from 1 to 100,000,000 to tighten or raise this limit. Booleans and other
non-integer values are invalid. Discovery refuses when it exceeds the configured
budget.

Glob expansion starts at the longest leading directory prefix without glob syntax.
For example, `pkg/sub/**/*.py` walks only `pkg/sub`, after checking each literal prefix
component against the same metadata, cache, environment and symlink boundaries as a
directory walk. A missing or non-directory prefix gives an empty match. `pkg/sub/**`
also matches `pkg/sub` itself. Hidden components keep their existing matching behavior.
Each distinct pattern or path is expanded once per invocation across declarations.
Distinct globs sharing an anchor reuse its scanned subtree, but each pattern still
charges its candidate evaluations to the discovery budget.

Bounded defaults: 100,000 actual cases; 100,000 declared paths; 200,000 visited entries while expanding declared directories and globs; 64 MiB per source file; 2 GiB total frozen project bytes; 4,096 bytes per node ID/path; 64 path components; 64 MiB inventory encoding; 256 MiB structured output (static plan, run result or refusal), configurable with [`max_output_bytes`](#structured-output-limit); 1 MiB individual case execution response; 64 MiB batch execution response/cache record; 4,096 selected members per batch. An oversized group refuses the entire plan before fresh group execution instead of splitting silently. Static parsing accepts at most 4 MiB, 200,000 AST nodes and depth 128 per Python source file, and in total 2 GiB of Python source, 268,435,456 (2^28) AST nodes and 100,000 literal marker calls, as described [below](#static-parse-budget). Bounded traversal counts nodes without first constructing an unbounded list; parser-depth and allocation failures become declaration errors. Reusable bundle count/depth limits remain separate from case cardinality.

Retain up to 100,000 successful execution records (singleton cases or atomic batches) within a 256 MiB total cache budget, plus inventory records within a 64 MiB aggregate inventory budget. The inventory record-count bound is `max(8, selected_suite_count)`, at most 64 records. Enforce both count and byte limits under the cache lock when publishing: each publication scans the cache once, then accounts its new records incrementally. New records remain ineligible pending files in the invocation's private staging directory until the complete invocation has cleaned successfully. A cleanup failure discards those pending records and preserves previously valid hits. Each invocation's pending storage has separate bounded budgets of 100,000 records and 256 MiB for cases and of the inventory record-count bound and 64 MiB for inventory. Eviction changes performance only. Bounded output and record parsing apply during I/O, not after unbounded capture. Limits produce explicit errors and never silently truncate inventory.

The controller freezes each distinct declared file once per invocation and reuses its
file record when computing case keys. It prepares a sandbox view only for cases that
need to run, using hard links to the frozen files without exposing the other frozen
inputs. It also reads and hashes each distinct frozen Python source once per invocation
to verify it, as described [below](#static-parse-budget). This avoids copying and hashing
the project for every case.

Each cache miss still starts a sandboxed pytest session: one per case by default, or
one per group in batch mode. Repeated collection of a large parametrized module can
therefore be expensive. Reusing an inventory or result starts no sandbox. Ordinary
sessions always run.

### Invocations sharing a cache

Invocations that use the same cache directory run at the same time. The cache lock
(`.lock` in the cache directory) is held only for short critical sections: when an
invocation starts, to create its private staging directory and recover abandoned ones,
and when it publishes, to scan the cache, move its staged records into place, trim the
cache to its bounds and sync the directories. Snapshotting, ordinary sessions,
sandboxed collection, fixture-guard inspection and test sessions run without it, so an
invocation never waits for another's tests.

Each invocation stages new records in its own directory below `staging` in the cache
directory, which it holds with an owner lock until it removes the directory. Recovery
removes only staging whose owner lock is free: that of an invocation which ended without
cleanup, such as one that was killed. Its staged records never become eligible. Staging
whose owner still runs is never touched, by recovery or by another invocation's
publication.

Reading a record needs no lock. Every record is written to a temporary file, synced and
renamed into place, so a reader sees a complete record or none; a record that another
invocation evicts while it is read is a miss. Two invocations that miss the same key
may therefore both execute it, and each publishes the same complete success only after
its own cleanup; later invocations reuse it. An invocation that is interrupted, killed or
refused, or whose cleanup fails, publishes none of its staged records.

### Static parse budget

One parse budget covers every structurally selected test file and every declared Python
source that a scoped view could authenticate. A declared source is each `.py` input of the
union of scoped views that is not a frozen tool link, followed through leaf symlinks within
that union, at most 64 links, to a regular file. A link to a declared expected-absent path
has no source, and tool links are never followed. A chain that cycles, exceeds 64 links or
leaves the union is never parsed; a scoped view that selects it refuses the link.
Validating a helper never expands its own declarations into additional inputs.

The totals scale with the frozen project rather than with test files alone. The 2 GiB
source total equals the frozen project byte bound, and the node total allows one AST node
per eight bytes of that source. Installed library source measures about 0.108 nodes per
byte, so the source total binds first for ordinary code, at about 232 million nodes, and
the node total only for unusually dense syntax. The per-file, depth and marker-call limits
are unchanged.

Static discovery reads and parses each distinct regular file once per invocation, and
its bytes and nodes count once. A run then reads and hashes that file's frozen copy once
per invocation to verify it; `plan` freezes nothing. Literal marker calls count once per
import origin: a leaf-symlink alias authenticates its own records, with its own `file` and
identity, so the marker total also bounds the records that aliases multiply. An alias's
records relabel the single parse of its file and equal the records of parsing the same
bytes under the alias name. An alias therefore costs relabeling only: it adds no read,
hash or parse of its file. Relabeling costs nothing for a file without markers and about a
tenth of a reparse for a file with 2,000 marker calls, so counting an alias's bytes and
nodes again would refuse projects without bounding any additional read, hash or parse.

`plan` and `run` apply the same budget in the same static pass, before any sandbox is
prepared or any case runs. An over-budget project refuses with a declaration error that
names the exceeded total. A syntax error, a per-file size, node or depth violation, or an
unsupported literal marker call in a test file or declared source refuses with a
declaration error that names the cause and the file. The run then freezes the project and
verifies each declared source's frozen bytes against the hash that static discovery
parsed; a source changed in between refuses as an infrastructure error. Authentication of
the frozen source relabels those parses per import origin and never parses again.

That verification reads and hashes each distinct frozen file once per invocation, when
the first scoped view selects it, and compares its content hash and mode with its frozen
record and with the static scan. The file it reads is the run's own frozen copy, in a
private scratch directory below the project's `.pytest-telescope/scratch` that only the
invoking user can enter. It is not the checkout.

The controller asks for a view's records several times per case: for collection, for the
case key and before each fresh worker. Every later request checks, without reading the
file, that it is still a regular file with the same inode, mode, size and modification
time as when it was verified, and reads each selected link's text again. A frozen file or
link that is changed or replaced afterwards so that any of these differs refuses as an
infrastructure error. An ordinary write or replacement does that.

The later check does not hash content. A process of the same user that deliberately
rewrites the private frozen copy during a run and leaves all four unchanged is not
detected: a filesystem may reuse a freed inode, and freezing sets every modification
time to 0.
Edits to the checkout are handled separately: freezing refuses a declared source that
changed after it was parsed, and every run freezes again. Earlier versions hashed each
file again for every view; this release trades that for speed on large declared trees. A
file that failed verification is not remembered: every later view reads it again and
refuses.

Parsing is single-threaded. Measured with Python 3.12 at the node total, installed library
source repeated to 268 million nodes (about 199,000 files and 2.48 GB, beyond the source
total) took 404 s at 0.66 million nodes per second with a 110 MB peak resident set. Syntax
at the per-file node bound (1,343 files of 199,986 nodes in 200 KB each, 268 million nodes)
took 570 s at 0.47 million nodes per second with a 159 MB peak. Memory is bounded per
file: each parse tree is released before the next file and only literal marker rows are
retained. A project near the totals therefore spends several minutes in static discovery
for each plan or run; that cost scales with declared Python source, not with the number of
cases. A run adds one read and hash of each distinct frozen source, which also does not
grow with the number of cases. Each case then adds only work proportional to its own
view: one metadata check per distinct Python file, and one link read and one set of
relabeled records per import origin. Measured with Python 3.12, one 4 MiB module with 800
leaf-symlink aliases took 17 ms for its first view, which read and hashed 4 MiB once, and
about 11 ms for each later view, which read nothing.

## Project configuration

Run from the directory containing `pyproject.toml`. The dedicated CLI does not import
project Python before its sessions start:

```sh
python -m pytest_telescope plan
python -m pytest_telescope run --explain -- -q
```

```toml
[tool.pytest.ini_options]
pythonpath = ["."]

[tool.pytest_telescope]
test_roots = ["tests"]
env = ["FEATURE_VARIANT"]
max_visits = 200000
max_output_bytes = 268435456

[tool.pytest_telescope.defaults]
inputs = ["tests/data/shared.json"]

[tool.pytest_telescope.bundles.application]
inputs = ["app/templates"]
absent = ["app/local_override.json"]

[tool.pytest_telescope.execution]
mode = "case"
workers = 2
```

Paths are project-relative. Inputs accept explicit files, directories and globs.
The optional `max_visits` setting controls the shared directory and glob discovery
budget; it defaults to 200,000 and accepts integers from 1 to 100,000,000.
The optional `max_output_bytes` setting bounds every structured result, as described
[below](#structured-output-limit).
Missing declared inputs, unknown fields/bundles, cyclic bundle references, malformed
values and paths escaping the project are errors. Expected-absent paths must be
absent in the source project and participate in identity. Relative leaf symlinks
require their destination in the effective scope; other links require the exact
selected frozen-tool binding described above. During snapshotting, each non-tool leaf
symlink must remain unchanged from initial admission and resolve within the snapshot
to a regular file or an explicitly absent declared path (never a directory or other
unsupported file type); any mismatch refuses with `InfrastructureError`. Once the pool
is frozen, per-case composition validates leaf links and applicable `conftest.py`
presence against admitted and frozen snapshot records rather than re-reading the live
checkout. Explicit hidden glob components are supported.

### Structured output limit

Every structured result pytest-telescope writes (the static plan, the run result, and a
refusal with its accounting) is limited to `max_output_bytes` bytes of encoded JSON.
The limit defaults to 268,435,456 bytes (256 MiB). Set `max_output_bytes` in
`[tool.pytest_telescope]` to an integer from 1 to 2,147,483,648 (2 GiB) to tighten or
raise it; booleans, other non-integer values, zero, negative values and values above
2 GiB are refused when the configuration loads. A result is encoded completely before any
byte is written, so an over-limit result writes no partial JSON. An over-limit plan is a
declaration error and an over-limit run result is an infrastructure error; both name the
configured limit in bytes and the `max_output_bytes` setting. Late refusal accounting
reserves room within the same limit. Refusals raised before the configuration loads use
the default limit.

The default suite keeps pytest configuration in this pyproject's `[tool.pytest.ini_options]`.
[Independent suite declarations](scoped-execution.md) also support explicit
pytest.ini, .pytest.ini, tox.ini and setup.cfg files. Discovery honors configured `python_files`
and `test_roots` (default `[suite.root]`, `["."]` for the default suite). Every suite
`test_roots` entry must lie within that suite's `root`; an entry outside `root` refuses
with `DeclarationError` (set `root` to a common ancestor such as `"."`, with an
independent `cwd` if needed, to cover sibling directories). Bounds fail explicitly; discovery never silently
truncates matching files. For scoped collection, a synthesized minimal configuration
at `/project/<suite.config>` carries all pytest ini options and marker registrations.
For scoped execution, the synthesized file carries all non-marker options and only
registrations observed on collected items in the containing test file. Its path keeps
pytest's relative ini path resolution intact. The exact raw configuration enters a
scope only when declared via `inputs` or `distributions`; unrelated project metadata,
comments and unused markers otherwise leave case results reusable. Collection keys
include the full synthesized configuration digest and exact structural membership,
while case and batch keys include their per-file digest without structural membership.
Only effective `env` names are forwarded into each scoped execution and keyed. Global
names apply to all scoped cases; literal module, class, function and parameter names add
to defaults and bundles for their consumers. `env=[]` scopes a case; defaults alone do
not. Capture declared names once before sessions, distinguishing absent, present-empty
and present-valued states. Discovery keys and receives the potential collection union;
execution recollects in the narrower actual scope and checks the complete file inventory,
origins and order. Put collection dependencies in every consumer's shared declarations.
An unrelated case can reuse its result after a collection refresh. Controlled
Python/pytest variables, fixed sandbox settings and `TELESCOPE_*` protocol names are
reserved across all declaration routes, regardless of their invoking values; see the
[reserved-name rules](specification.md#project-configuration). Raw environment
values occur transiently in controller memory and actual Bubblewrap arguments/environment,
not worker request JSON, cache envelopes, public summaries or ordinary diagnostic logs.
Plan may display names, not values. Ordinary sessions inherit the process environment.

## Outcome accounting

The [result schema](result-schema.md) defines versioned complete/incomplete inventory
accounting, routes, opaque case identities and explicit unsupported-capability refusals.

The controller reports current collected cases, selection, independent execution units,
and collection work separately. Each selected case has one outcome: executed success,
reused success, test failure, or infrastructure failure. Other current cases are
unselected. Fresh/cached passed and skipped counts remain distinct. A cached case is
not described as a newly executed test. Exit statuses remain 0 for success, 1 for test
failure, 3 for infrastructure failure, 4 for invalid declarations/arguments, and 5
when no cases are selected.

`run --collect-only` and `controller.run(..., collect_only=True)` run static validation,
frozen capture, sandboxed collection, ordinary pytest with `--collect-only`, selector
validation, and enabled fixture guard admission. They run no test bodies and publish
successful scoped collection cache records. Selected rows have `outcome: "not-run"`,
`groups` is empty, and the status is `passed` for any nonempty complete inventory or
`no_tests` for an empty one. Collection failure and infrastructure/refusal statuses
retain their usual exit codes. See [collection-only accounting](result-schema.md#collection-only-accounting).

### Live group progress

While groups run, `run` and `pytest --telescope` write one line to standard error as each
[group](result-schema.md#complete-and-incomplete-run-inventories) finishes, whether its
result was reused or its session ran:

```text
pytest-telescope: [34/87 39%] group reused
pytest-telescope: [35/87 40%] group executed
```

The line gives the number of finished groups, the total number of groups, the percentage
rounded down, and the group's `outcome` from the result. The total counts one group per
ordinary suite session and one per scoped case or, in batch mode, per batch. Each line is
flushed at once, so it is visible immediately when standard error is a file or a pipe.

- The total is known only after every suite has been collected. When the run may contain
  scoped cases, the groups of ordinary sessions, which run before that point, are
  therefore reported together as soon as the total is known. If such a run stops before
  then, for example because a later collection fails, its finished ordinary groups get no
  progress line; the JSON result still accounts for them. A wholly ordinary run reports
  each suite's session as it ends.
- Local cache hits are reported before the remaining groups start. Those then appear in
  the order they finish, which can vary between runs when `workers` is above 1.
- Groups that a stopped run cancelled or never started get no line, so such a run ends
  below 100%. `--collect-only` runs no groups and prints no progress.

Progress is informational: use the JSON result for decisions. Standard output still holds
only that result, so redirect the two streams separately
(`run > result.json 2> progress.log`) if a program reads it. Progress changes no result
field, row order, cache key or exit status, and a closed or unwritable standard error
only ends the progress lines. `controller.run` prints none.

### Selection and options

Use discovered test-file paths with optional `::node` selectors, `-k EXPRESSION`, or `-m
EXPRESSION` to select cases. The accepted pytest options are:

- With a value: `-k`, `-m`, `-o`, `--override-ini`, `-p`, `--maxfail`, `--tb`,
  `--capture`, and `--color`. Long options also accept `--option=value`.
- Switches: `-x`/`--exitfirst`, `-q`/`--quiet`, `-v`/`--verbose`, `-s`,
  `--disable-warnings`, `--strict-markers`, `--strict-config`, `--runxfail`,
  `--showlocals`, `--no-header`, and `--no-summary`. Repeated short verbosity
  switches such as `-vv` are accepted.

Unknown flags and directory selectors are declaration errors. Overrides to
`python_files`, `testpaths`, and `addopts` belong in the manifest instead of
command-line overrides, so static inventory and execution use one configuration source.
Pytest display options affect its sessions; the controller emits its structured summary
and bounded failure evidence, not arbitrary pytest output.

- `run --force`: execute scoped cases despite an eligible successful record.
- `run --no-cache`: execute without reading or writing successful result records.
- `run --explain`: explain each case's route and execution or reuse decision.
- `run --cache-dir PATH`: select the result-record directory.
- `run --dep-graph-cache-dir PATH` (also accepted by `plan` and `deps`): select the shared
  dependency-graph cache directory independently of `--cache-dir` (overriding
  `[tool.pytest_telescope.dependency_graph] cache_dir`; falling back to
  `<cache_dir>/dep_graph` when neither is set).
- `run --result-store URL`: also read missing records from, and upload new records to,
  a [remote result store](result-store.md). Without it, or its configuration key, no
  remote request is sent.
- `run --timeout SECONDS`: bound the wall time of each sandboxed session (scoped
  collection, case or batch); default 60 seconds, allowed range 0.1 through 3,600
  seconds. Ordinary suite sessions have no pytest-telescope deadline, like normal
  pytest; the job that runs pytest bounds them.
- `run --workers N`: run up to N independent scoped sandboxes at once; default 1. The
  bound covers fixture guard capture and inspection as well as execution.
- Marker `cache=False`: always execute the case and never record a reusable
  success, regardless of other cases' cache settings.

Declaring files is not enough for a test that also depends on the clock, uncontrolled
randomness, native global state, network services or host tools. Make those dependencies
reproducible, set `cache=False`, or leave the test ordinary. Scoped tests share the host
network, and the cache cannot detect changes to external state.

**Exceptions to cache reuse — not location-blind.** Identical checkouts at different
paths share scoped results, so a scoped test sees its project at `/project`, wherever the
checkout lives.
Three things a scoped test can read still name its checkout's location, which its cache
key does not contain:

- the source directories in the mount table (field 4 of `/proc/*/mountinfo`);
- the raw bytes of cached bytecode files (`__pycache__/*.pyc`) of an environment inside
  the project;
- the real path of an environment inside the project that is a symbolic link to a
  directory outside it, such as `.venv -> ../shared-venv`.

Leave a test that reads any of them ordinary, or add `cache=False` to its scope.
See [what a scoped test can still see](bubblewrap.md#what-a-scoped-test-can-still-see).

## Failures and troubleshooting

A declared file that is missing or a declared-absent path that exists fails validation.
Fix the declaration or the source state, then rerun. For a collection or import failure
in a scoped case, inspect the reported project file and its imports, then add the actual
missing dependency as a narrow file, directory, or bundle. For a `FileNotFoundError`,
inspect the reported file/line and its resource dependencies. Verify shared conftest and
package `__init__.py` files as well as the obvious application module.

Helper source must agree with its frozen file record before its literal calls can be
authenticated. Missing, unreadable, changed or corrupt frozen source and unsupported
record shapes refuse; the controller does not substitute live checkout bytes. Source
and parsing failures use the same bounded refusal, retry and cleanup rules as other
scoped work. Declaration errors never trigger an ordinary replay, and cleanup failure
cannot publish new successful records.

New test files and cases are included in the refreshed real inventory. A collection
mismatch or unsupported declaration cannot be resolved by accepting an old record.
A changed selector has a different identity and cannot reuse the unselected run's result.

A failed test remains a failed execution and never becomes a reusable success. The
interpreter probe and Bubblewrap preflight get at most two attempts for transient
failures; a missing `bwrap` or a namespace denial refuses immediately. A scoped collection,
case or batch gets at most two execution attempts for infrastructure failures; an
ordinary session gets one and has no pytest-telescope deadline. Each cache lock acquisition
is bounded by twice the configured timeout plus 30 seconds. The lock is held only to
create staging and to publish, never during a session, so an invocation does not wait
behind another's tests ([invocations sharing a cache](#invocations-sharing-a-cache)). Startup, deadline, output, storage, invalid-result, or cleanup
failure that exhausts recovery ends with an infrastructure outcome. Use `--force` to
rerun a case when you suspect its cached result. Removing a damaged record causes a
rerun; the case must pass again before its result can be reused.

Each unit can report up to 64 failure entries containing a project-relative file, line
number, phase (`collect`, `setup`, `call`, or `teardown`), exception type, and hashed
case identity. Collection failures use `CollectionError` and may have line zero; phase
failures without an exception use `UnexpectedPass` and name the module that collected the
test.
Locations outside the project or without a project file path (such as generated code or
a relative code filename) are labeled `<runtime>`. A location in a project file is
project-relative however the file was imported, including a project module loaded
through an editable install. Exception messages, source
snippets, parameter values, stdout/stderr contents, and environment values are not
included in this evidence. Frozen project copies live in a per-invocation directory
under `.pytest-telescope/scratch`, locked while its owner runs; a later invocation
removes directories whose owner has exited. The pytest adapter may load other host
plugins before routing to the controller; use `python -m pytest_telescope` to avoid host
pytest/plugin startup entirely.

Bubblewrap's own PID 1 init continuously adopts and reaps exited orphaned descendants
during a sandboxed session. After all pytest teardown, the worker reaps any unwaited
completed direct children with nonblocking `waitpid`, bounded to 4096 calls and 50 ms,
and checks `/proc` for any process besides itself and PID 1 (allowing at most 50 ms only
while PID 1 finishes reaping an already-exited orphan zombie). Every process still present
afterward, including any live descendant or unconsumed zombie after the bound, makes the
result ineligible; the remaining processes end with the sandbox (including when the
controller itself is killed abruptly with `SIGKILL`, because Bubblewrap's `--die-with-parent`
stops its PID 1 init and ends the entire sandbox PID namespace). The engine never waits for
ongoing child work to turn an incomplete run into a reusable success.

## Fixture guard

The optional [fixture guard](batching.md#fixture-guard) validates all available user
fixture definitions and actual package-collector xunit lifetimes in each exact group view
before selected bodies and conservatively refuses shared lifetimes split across groups
without broadening declared inputs. Mutable
framework fixtures retain their documented per-group lifetime. The discovery union is
not an execution view, and collection hooks can have side effects. Execution-side drift
preserves actual prior attempts and prevents new cache publication. Unguarded behavior
and schema 4 remain unchanged; unguarded records use cache envelope 9. A body-free
fixture capture binds provisional context and membership; its registry and
context-independent content commitments enter
the final group and cache identity before context-bound inspection and execution
revalidation. Each group's capture and inspection run in that order in one of the
`workers` slots; admission compares all groups after every inspection has finished and
does not depend on the worker count. A guarded run with incomplete pre-admission
observations can report guard state `unavailable` without inferring whether any bodies
ran.

## Cached definition dependency graph

By default (`[tool.pytest_telescope.dependency_graph]` with `enabled = true` and
`default_scoped = true`), pytest-telescope builds a bounded, cached **module-level
definition dependency graph** over project Python source so tests only need to declare
direct non-import dependencies (if any) and pytest-telescope computes the transitive
closure automatically. Set `enabled = false` to disable static discovery and use manual
declarations only, or `default_scoped = false` to keep static discovery active only for
explicitly scoped tests.

Nodes in the graph are `(file_path, def_name)` pairs, where `def_name` is:

- `<module>` — top-level code executed when a module is imported (top-level imports,
  module constants, decorators, default argument expressions, class bases and class-body
  statements, excluding `if TYPE_CHECKING:` and `if __name__ == "__main__":`).
- A top-level `def`, `async def`, `class`, or assignment name (e.g. `pkg/core.py::helper`).
- A class method `ClassName.method_name` (e.g. `tests/test_api.py::TestAPI.test_auth`).

Importing a module always adds an edge to its `<module>` node (and every ancestor package
`__init__.py::<module>`), without pulling in the bodies or local imports of uncalled
functions. Referencing a function, class, or fixture follows its own references, local
imports, and transitive callees, so lazy local imports stay scoped to the definitions that
actually call them rather than collapsing mutually importing files into a single cycle.
Fixture parameters, `@pytest.mark.usefixtures`, `autouse=True` fixtures, and literal
`pytest_plugins` across applicable `conftest.py` files are matched at definition
granularity.

Per-file AST summaries are pure functions of file bytes and schema version, stored in a
shared lock-free WAL-mode SQLite store (`summaries.sqlite3`) alongside atomic
tree/config-digest graph snapshots (`snapshots/` and `heads/`) under
`dep_graph_cache_dir`. Cache directory resolution follows:

1. Explicit `--dep-graph-cache-dir` CLI flag (`run`, `plan`, `deps`) or
   `dep_graph_cache_dir` Python API keyword (`run`, `make_plan`, `model.load`).
2. `[tool.pytest_telescope.dependency_graph] cache_dir` in `pyproject.toml` (relative paths
   resolve against the project root; absolute paths are also supported).
3. Backward-compatible default `<cache_dir>/dep_graph`.

Unlike the per-suite result `cache_dir` (whose short critical-section lock guards result
staging and publication), `dep_graph_cache_dir` supports safe lock-free concurrent readers
(including read-only directories) and concurrent atomic writers across suites, shards, and
worktrees. If `dep_graph_cache_dir` lies inside the project root it is automatically
excluded from discovery and sandbox views, and setting it to the project root itself is
refused with `DeclarationError`. Both `--no-cache` and `dependency_graph.cache = false`
bypass reading and writing the dependency-graph store, and `plan` / failed / refused /
ordinary-only runs never write to it.

A whole-repository snapshot is keyed by the deterministic digest of the sorted scanned Python
file entries `(rel_path, content_sha256, symlink_target)`, `absent_probes` (candidate missing
`conftest.py`, in-package submodule, and symlink paths), `root_listings` (sorted top-level
non-excluded Python module/package entry names for each `python_roots` and scanned sibling
import directory), `[tool.pytest_telescope.dependency_graph]` configuration digest, and schema
version (`dep-graph-snapshot-v2`). When another suite, shard, or worktree sees an
unchanged repository tree matching a recorded snapshot, it restores the cached summaries,
marker metadata, and Tarjan SCC static closures directly without re-parsing ASTs or
recomputing Tarjan closures (while still re-expanding live non-Python edge globs). Any edit,
addition, deletion, symlink target change, new shadowing/conftest file, or
`dependency_graph` configuration change misses cleanly, re-parses only modified files via
the content-addressed summary store, and writes a new atomic snapshot; corrupt or truncated
database/snapshot files recover by rebuilding cleanly.

Module lookup resolves imports on demand under `python_roots` without walking unrelated
directories. Cross-module edges, transitive closure, and configuration overrides are
projected to canonical project inputs that remain subject to Bubblewrap's
[one-path rule](bubblewrap.md#one-path-for-every-file) and fail-closed verification.

```toml
[tool.pytest_telescope.dependency_graph]
enabled = true              # default; set false for manual-only declarations
default_scoped = true       # default; every suite test is scoped unless opted out
python_roots = ["src", "."] # optional; auto-inferred from pythonpath, suite roots, src/, and "."
include_conftest = true     # default; include ancestor conftest.py files and their closure
cache = true                # default; cache AST summaries and whole-repo snapshots
cache_dir = ".pytest-telescope/dep_graph" # optional shared location (relative to project root or absolute)

[tool.pytest_telescope.dependency_graph.edges]
"pkg/runner.py::spawn" = ["pkg/worker.py::main", "data/template.txt"]

[tool.pytest_telescope.dependency_graph.overrides."tests/test_host_only.py"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_mixed.py::test_live"]
telescoped = false

[tool.pytest_telescope.dependency_graph.overrides."tests/test_extra.py"]
inputs = ["data/fixture.json"]
edges = ["pkg/cli.py::entry"]
bundles = ["shared"]
env = ["MY_FLAG"]
```

- **Direct non-import edges (`edges`)**: Attach direct Python node targets
  (`path.py::<module>`, `path.py::def_name`, `path.py::Class.method`) or non-Python
  paths/globs to the owning module or definition; every test that transitively reaches
  that definition inherits the edge and its transitive closure.
- **Per-file and per-definition overrides (`overrides`)**: Add `inputs`, `edges`,
  `bundles`, `distributions`, `env`, `tools`, `absent`, or `cache`, disable static
  discovery for a target with `discover = false`, or opt a file, class, or single test
  out of scoping with `telescoped = false` (or back in with `telescoped = true`).
- **Literal marker opt-out/opt-in**: `@pytest.mark.telescope(telescoped=False)` (or
  module-level `pytestmark = pytest.mark.telescope(telescoped=False)`) opts a test or
  module out to ordinary host execution; `@pytest.mark.telescope(telescoped=True)` opts
  in when `default_scoped = false` or inside an opted-out module. `telescoped=False`
  cannot be combined with scope fields on the same marker call or override table.
- **Inspection CLI**: Run `pytest-telescope deps [--dep-graph-cache-dir PATH] [target ...]`
  (where each target is `path/to/test.py` or `path/to/test.py::def_name`) to print the
  resolved inputs, shortest-path provenance, `snapshot_hit` status, and `tree_digest` for
  each file.

