"""Static route and scope preview; actual case enumeration belongs to real collection."""

from .execution import execution_mode, worker_count
from .model import DeclarationError, InfrastructureError, fingerprint, load, render_json, scoping
from .sandbox import BACKEND, POLICY

PlanError = DeclarationError

# A shared set is named by this many leading hex digits of the SHA-256 of its paths.
SHARED_ID_LENGTH = 16
# The plan is printed with two-space indentation, so a list item sits eight spaces in and costs
# its text plus these characters: that indentation, two quotes, a comma and a newline.
ITEM_OVERHEAD = 12
# A list costs this many characters beyond its key text and its items: six spaces of indentation,
# the key's quotes, a colon, a space, the opening bracket and a newline, then six spaces, the
# closing bracket, a comma and a newline.
LIST_OVERHEAD = 21
# A set is shared only when that makes the plan at least this many characters shorter, so a
# small project's plan lists each test file's inputs directly.
MINIMUM_SAVING = 1024


def saving(paths, readers, entries):
    """Characters saved by storing `paths` once and naming them in each of `readers` files.

    `entries` is what the readers that name no other set yet add to `file_shared` by naming
    this one: their entry in that mapping costs the file name and a list.
    """
    copy = sum(len(path) + ITEM_OVERHEAD for path in paths)
    stored = copy + SHARED_ID_LENGTH + LIST_OVERHEAD
    references = readers * (SHARED_ID_LENGTH + ITEM_OVERHEAD)
    return readers * copy - stored - references - entries


def share_inputs(inputs):
    """Split each test file's inputs into the paths it reads alone and the sets it shares.

    `inputs` maps every test file to the sorted project files its scoped cases can read.
    Paths read by exactly the same test files form one block. A block read by several test
    files is stored once in `shared_inputs` under an id derived from its contents, and each
    reader names it in `file_shared`, when that makes the plan at least `MINIMUM_SAVING`
    characters shorter (see `saving`). Every other block is listed in `file_inputs` for each of
    its readers. A plan that shares nothing has neither `file_shared` nor `shared_inputs`.
    """
    names = sorted(inputs)
    readers = {}
    for index, name in enumerate(names):
        for path in inputs[name]:
            readers.setdefault(path, []).append(index)
    blocks = {}
    for path, who in readers.items():
        blocks.setdefault(tuple(who), []).append(path)
    for paths in blocks.values():
        paths.sort()
    own = {name: [] for name in names}
    named = {}
    shared = {}
    # The sets that save the most come first, so the entries they create in `file_shared` are
    # there for the smaller sets that the same test files read.
    for who, paths in sorted(
        blocks.items(), key=lambda block: (-saving(block[1], len(block[0]), 0), block[0])
    ):
        fresh = [names[index] for index in who if names[index] not in named]
        entries = sum(len(name) + LIST_OVERHEAD for name in fresh)
        if saving(paths, len(who), entries) < MINIMUM_SAVING:
            for index in who:
                own[names[index]].extend(paths)
            continue
        key = fingerprint(paths)[:SHARED_ID_LENGTH]
        if key in shared:
            raise InfrastructureError(f"two shared input sets have the same id {key}")
        shared[key] = paths
        for index in who:
            named.setdefault(names[index], []).append(key)
    for paths in own.values():
        paths.sort()
    result = {"file_inputs": own}
    if shared:
        result["file_shared"] = {name: sorted(keys) for name, keys in named.items()}
        result["shared_inputs"] = shared
    return result


def resolved_inputs(plan, filename):
    """The sorted project files a test file's scoped cases can read, from a static plan."""
    graph = plan["dependency_graph"]
    inputs = set(graph["file_inputs"][filename])
    for key in graph.get("file_shared", {}).get(filename, ()):
        inputs.update(graph["shared_inputs"][key])
    return sorted(inputs)


def make_plan(
    root, *, suites=None, structural_files=None, cache_dir=None, dep_graph_cache_dir=None
):
    result, maximum = build_plan(
        root,
        suites=suites,
        structural_files=structural_files,
        cache_dir=cache_dir,
        dep_graph_cache_dir=dep_graph_cache_dir,
    )
    render_plan(result, maximum)
    return result


def render_plan(result, maximum):
    """The plan's complete JSON text, refused when it exceeds the configured output limit."""
    try:
        return render_json(result, maximum)
    except InfrastructureError as exc:
        raise DeclarationError(str(exc)) from exc


def build_plan(
    root, *, suites=None, structural_files=None, cache_dir=None, dep_graph_cache_dir=None
):
    """The static plan and the project's configured output limit, not yet rendered."""
    manifest = load(
        root,
        cache_dir=cache_dir,
        dep_graph_cache_dir=dep_graph_cache_dir,
        suite_names=suites,
        structural_files=structural_files,
    )
    try:
        mode = execution_mode(manifest.execution)
        result = {
            "mode": "plan-only",
            "execution": {
                "mode": mode,
                "profile": mode + "-v2",
                "workers": worker_count(manifest.execution),
            },
            "sandbox": {
                "backend": BACKEND,
                "policy": POLICY,
                "required": manifest.scope_possible,
                "identity": None,
            },
            "case_inventory": "requires pytest collection",
            "inventory": manifest.inventory,
            "suites": [
                {
                    **suite.identity(),
                    **(
                        {"structural_files": suite.structural_files}
                        if suite.structural_files is not None
                        else {}
                    ),
                    "inventory": suite.inventory,
                    "ordinary_files": manifest.ordinary_files[suite.name],
                    "scoped_files": manifest.scoped_files[suite.name],
                }
                for suite in manifest.suites
            ],
            "distributions": sorted(manifest.distributions),
            "tools": {name: tool.registration for name, tool in sorted(manifest.tools.items())},
            "inputs": [] if manifest.pool is None else manifest.pool.inputs,
            **(
                {
                    "dependency_graph": {
                        "enabled": True,
                        "default_scoped": manifest.dep_graph.config.default_scoped,
                        "python_roots": list(manifest.dep_graph.config.python_roots),
                        "include_conftest": manifest.dep_graph.config.include_conftest,
                        "cache": manifest.dep_graph.config.cache,
                        **share_inputs(
                            {
                                filename: manifest.dep_graph.resolve_file_union(filename)[0].inputs
                                for filename in manifest.inventory
                            }
                        ),
                    }
                }
                if manifest.dep_graph is not None
                else {}
            ),
            "declarations": [
                {
                    "file": row["file"],
                    "line": row["position"][0],
                    "scope": row["owner"],
                    "route": "scoped" if scoping(row) else "ordinary",
                    "inputs": manifest.declarations[row["id"]].inputs,
                    "absent": manifest.declarations[row["id"]].absent,
                    "tools": manifest.declarations[row["id"]].tools,
                    "cache": manifest.declarations[row["id"]].cache,
                    "env": sorted(
                        set(manifest.env)
                        | set(manifest.defaults.env)
                        | set(manifest.declarations[row["id"]].env)
                    ),
                }
                for row in manifest.registry
            ],
        }
        return result, manifest.max_output_bytes
    finally:
        if manifest.dep_graph is not None:
            manifest.dep_graph.close_readers()
