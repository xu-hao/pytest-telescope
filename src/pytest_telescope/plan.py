"""Static route and scope preview; actual case enumeration belongs to real collection."""

from .execution import execution_mode, worker_count
from .model import DeclarationError, InfrastructureError, load, render_json, scoping
from .sandbox import BACKEND, POLICY

PlanError = DeclarationError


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
                        "files": {
                            filename: list(
                                manifest.dep_graph.resolve_file_union(filename)[0].inputs
                            )
                            for filename in manifest.inventory
                        },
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
