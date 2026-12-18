"""The configured structured output limit bounds plans, run results and refusals."""

import json

import pytest

from pytest_telescope import controller
from pytest_telescope.model import DeclarationError, load
from pytest_telescope.plan import make_plan

MIB = 1024 * 1024


def configure(root, setting):
    pyproject = root / "pyproject.toml"
    text = pyproject.read_text()
    assert "[tool.pytest_telescope]\n" in text
    pyproject.write_text(
        text.replace("[tool.pytest_telescope]\n", f"[tool.pytest_telescope]\n{setting}\n", 1)
    )


def plan_project(tmp_path, setting=None):
    (tmp_path / "pyproject.toml").write_text('[tool.pytest_telescope]\ntest_roots = ["tests"]\n')
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_example.py").write_text("def test_example():\n    pass\n")
    if setting is not None:
        configure(tmp_path, setting)
    return tmp_path


def test_default_limit_is_256_mib(tmp_path):
    assert load(plan_project(tmp_path)).max_output_bytes == 256 * MIB


@pytest.mark.parametrize("value", [1, 1024, 512 * MIB, 2048 * MIB])
def test_configured_limit_is_loaded(tmp_path, value):
    root = plan_project(tmp_path, f"max_output_bytes = {value}")
    assert load(root).max_output_bytes == value


@pytest.mark.parametrize(
    "value",
    ['"1024"', "true", "false", "0", "-1", "1024.0", "[1024]", str(2048 * MIB + 1)],
)
def test_invalid_limit_is_refused_at_load(tmp_path, value):
    root = plan_project(tmp_path, f"max_output_bytes = {value}")
    with pytest.raises(DeclarationError, match="max_output_bytes must be an integer"):
        load(root)
    with pytest.raises(DeclarationError, match="max_output_bytes"):
        make_plan(root)


def test_plan_honours_configured_limit(tmp_path):
    root = plan_project(tmp_path, "max_output_bytes = 256")
    with pytest.raises(DeclarationError) as caught:
        make_plan(root)
    assert "256-byte output limit" in str(caught.value)
    assert "max_output_bytes" in str(caught.value)
    pyproject = root / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace("= 256\n", f"= {MIB}\n"))
    assert make_plan(root)["inventory"] == ["tests/test_example.py"]


def test_plan_cli_refuses_over_limit_without_partial_output(tmp_path, monkeypatch, capsys):
    root = plan_project(tmp_path, "max_output_bytes = 256")
    monkeypatch.chdir(root)
    assert controller.main(["plan"]) == 4
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "declaration_error"
    assert "256-byte output limit" in output["error"]
    assert "max_output_bytes" in output["error"]


def test_run_result_honours_configured_limit(machines, monkeypatch, capsys):
    root = machines("small", count=2)
    monkeypatch.chdir(root)
    assert controller.main(["run"]) == 0
    report = capsys.readouterr().out
    assert json.loads(report)["counts"]["executed"] == 2
    configure(root, f"max_output_bytes = {len(report.encode()) // 2}")
    assert controller.main(["run", "--no-cache"]) == 3
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "infrastructure_error"
    assert f"{len(report.encode()) // 2}-byte output limit" in output["error"]
    assert "max_output_bytes" in output["error"]
