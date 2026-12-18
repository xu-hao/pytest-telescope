"""Static route and scope preview; actual case enumeration belongs to real collection."""

from .execution import execution_mode, worker_count
from .model import DeclarationError, InfrastructureError, fingerprint, load, render_json, scoping
from .sandbox import BACKEND, POLICY

PlanError = DeclarationError

# A shared set is named by this many leading hex digits of the SHA-256 of its paths.
SHARED_ID_LENGTH = 16
# Characters a rendered string costs beyond its text: quotes, comma and space.
ITEM_OVERHEAD = 4
# A set is shared only when that makes the plan at least this many characters shorter, so a
# small project's plan lists each test file's inputs directly.
MINIMUM_SAVING = 1024


def worth_sharing(paths, readers):
    """Whether naming a set in each reader is much shorter than repeating it in each."""
    copy = sum(len(path) + ITEM_OVERHEAD for path in paths)
    reference = SHARED_ID_LENGTH + ITEM_OVERHEAD
    repeated = readers * copy
    shared = copy + (readers + 1) * reference
    return repeated - shared >= MINIMUM_SAVING


def share_inputs(inputs):
    """Split each test file's inputs into its own `paths` and the sets it shares.

    `inputs` maps every test file to the sorted project files its scoped cases can read.
    Paths read by exactly the same test files form one block. When several test files read
    a block and naming it in each is much shorter than repeating it (see `worth_sharing`),
    the block is stored once in `shared_inputs` under an id derived from its contents, and
    each reader names that id in `shared`. Every other block is listed in the `paths` of
    each of its readers.
    """
    names = sorted(inputs)
    readers = {}
    for index, name in enumerate(names):
        for path in inputs[name]:
            readers.setdefault(path, []).append(index)
    blocks = {}
    for path, who in readers.items():
        blocks.setdefault(tuple(who), []).append(path)
    files = {name: {"paths": [], "shared": []} for name in names}
    shared = {}
    for who, paths in blocks.items():
        paths.sort()
        if not worth_sharing(paths, len(who)):
            for index in who:
                files[names[index]]["paths"].extend(paths)
            continue
        key = fingerprint(paths)[:SHARED_ID_LENGTH]
        if key in shared:
            raise InfrastructureError(f"two shared input sets have the same id {key}")
        shared[key] = paths
        for index in who:
            files[names[index]]["shared"].append(key)
    for entry in files.values():
        entry["paths"].sort()
        entry["shared"].sort()
    return {"file_inputs": files, "shared_inputs": shared}


def resolved_inputs(plan, filename):
    """The sorted project files a test file's scoped cases can read, from a static plan."""
    graph = plan["dependency_graph"]
    entry = graph["file_inputs"][filename]
    inputs = set(entry["paths"])
    for key in entry["shared"]:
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
