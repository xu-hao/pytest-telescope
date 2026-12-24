"""Optional pytest adapter; the dedicated CLI avoids host plugin startup."""

import os
import sys
from contextlib import nullcontext

import pytest

from pytest_telescope.model import InfrastructureError
from pytest_telescope.plan import PlanError, build_plan, render_plan


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("telescope")
    group.addoption(
        "--telescope",
        action="store_true",
        default=False,
        help="Run individual pytest cases through the isolated cache-first controller.",
    )
    group.addoption(
        "--telescope-plan",
        action="store_true",
        default=False,
        help="Validate declarations and print a static plan without importing tests.",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "telescope(inputs=(), bundles=(), distributions=(), absent=(), env=(), tools=(), cache=True, telescoped=None): declared case inputs and reuse policy",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    options = early_config.known_args_namespace
    if options.telescope and options.telescope_plan:
        raise pytest.UsageError("choose execution or plan-only mode, not both")
    if options.telescope or options.telescope_plan:
        requested = "--telescope" if options.telescope else "--telescope-plan"
        if requested not in early_config.invocation_params.args or os.environ.get("PYTEST_ADDOPTS"):
            raise pytest.UsageError(
                "use an explicit command-line telescope flag without PYTEST_ADDOPTS; dedicated CLI supports declared pytest addopts"
            )
    if options.telescope:
        from pytest_telescope.controller import main

        forwarded = [arg for arg in early_config.invocation_params.args if arg != "--telescope"]
        # Pytest already captures output here and would hold live progress until exit.
        capture = early_config.pluginmanager.getplugin("capturemanager")
        with capture.global_and_fixture_disabled() if capture else nullcontext():
            status = main(["run", "--", *forwarded])
        raise SystemExit(status)
    if options.telescope_plan:
        try:
            text = render_plan(*build_plan(early_config.invocation_params.dir))
        except PlanError as exc:
            raise pytest.UsageError(f"pytest-telescope: {exc}") from exc
        except InfrastructureError as exc:
            # The CLI reports this as an infrastructure failure, exit status 3.
            print(f"ERROR: pytest-telescope: {exc}", file=sys.stderr)
            raise SystemExit(3) from exc
        print(text)
        raise SystemExit(0)
