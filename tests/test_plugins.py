"""``scripts/check-plugins.py`` and the plugin payload it guards.

Payload drift fails and names the file, agent clients only ever see throwaway homes, and the
skill's commands and configuration examples are accepted by the installed product.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from pytest_telescope import controller

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check-plugins.py"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
SKILL = "skills/pytest-telescope/SKILL.md"
SNIPPET = "AGENTS.snippet.md"
MANIFESTS = (
    "plugin.json",
    ".codex-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    ".antigravity-plugin/plugin.json",
)
CATALOGS = (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json")
PAYLOAD = (*MANIFESTS, *CATALOGS, SKILL, SNIPPET, "pyproject.toml", "README.md", "LICENSE")
REDIRECTED = (
    "HOME",
    "TMPDIR",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)

# Stands in for claude and agy: logs what it was given and answers like a client that loaded
# the skill, or misbehaves as the ``fault`` file beside it says.
FAKE_CLIENT = """\
import json, os, sys
from pathlib import Path

here, name, args = Path(sys.argv[0]).parent, Path(sys.argv[0]).name, sys.argv[1:]
with (here / "calls.jsonl").open("a") as log:
    call = {"client": name, "args": args, "cwd": os.getcwd(), "env": dict(os.environ)}
    log.write(json.dumps(call) + "\\n")
fault = (here / "fault").read_text() if (here / "fault").exists() else ""
if fault == "exit":
    sys.exit(2)
skills = 0 if fault == "no-skill" else 1
if name == "claude":
    loaded = ["pytest-telescope:pytest-telescope"] * skills
    print(json.dumps({"success": True, "provides": {"skills": loaded}}))
else:
    severity = {"error": "error", "warning": "warning"}.get(fault)
    if fault == "checkout-warning" and "--strict" not in args:
        severity = "warning"
    report = {
        "manifest": ".antigravity-plugin/plugin.json",
        "components": {"skills": skills, "hooks": 0},
        "findings": [{"severity": severity}] if severity else [],
    }
    print(json.dumps(report))
"""


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    for entry in PAYLOAD:
        (root / entry).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / entry, root / entry)
    return root


def check(root, *arguments, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *arguments],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def edit_json(root, path, change):
    data = json.loads((root / path).read_text())
    change(data)
    (root / path).write_text(json.dumps(data))


def edit_text(root, path, old, new):
    text = (root / path).read_text()
    assert old in text, (path, old)
    (root / path).write_text(text.replace(old, new, 1))


def assert_fails(root, message, *arguments):
    result = check(root, "--no-native", *arguments)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAIL {message}" in result.stdout, result.stdout


def test_repository_payloads_agree():
    result = check(ROOT, "--no-native")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("manifest", MANIFESTS)
def test_version_mismatch_names_the_manifest(checkout, manifest):
    edit_json(checkout, manifest, lambda data: data.update(version="9.9.9"))
    assert_fails(checkout, f"{manifest}: version must be '{VERSION}', not '9.9.9'")


def test_package_version_bump_flags_every_manifest(checkout):
    edit_text(checkout, "pyproject.toml", f'version = "{VERSION}"', 'version = "99.0.0"')
    result = check(checkout, "--no-native")
    assert result.returncode == 1
    assert result.stdout.count("version must be '99.0.0'") == len(MANIFESTS)


@pytest.mark.parametrize("path", [*MANIFESTS, *CATALOGS, SKILL, SNIPPET])
def test_a_missing_payload_file_is_named(checkout, path):
    (checkout / path).unlink()
    assert_fails(checkout, f"{path}: missing")


@pytest.mark.parametrize("path", [*MANIFESTS, *CATALOGS])
@pytest.mark.parametrize(("text", "message"), [("{", "invalid JSON"), ("[]", "must be")])
def test_unreadable_json_is_refused(checkout, path, text, message):
    (checkout / path).write_text(text)
    assert_fails(checkout, f"{path}: {message}")


JSON_DRIFT = {
    "name": ("plugin.json", lambda data: data.update(name="telescope"), "name"),
    "description": (
        ".claude-plugin/plugin.json",
        lambda data: data.update(description="Something else."),
        "description",
    ),
    "author": (
        ".codex-plugin/plugin.json",
        lambda data: data.update(author={"name": "someone"}),
        "author",
    ),
    "repository": (
        ".antigravity-plugin/plugin.json",
        lambda data: data.pop("repository"),
        "repository",
    ),
    "license": ("plugin.json", lambda data: data.update(license="Apache-2.0"), "license"),
    "portable-schema": ("plugin.json", lambda data: data.pop("$schema"), "$schema"),
    "display-name": (
        ".antigravity-plugin/plugin.json",
        lambda data: data.update(displayName="Telescope"),
        "displayName",
    ),
    "codex-skills-path": (
        ".codex-plugin/plugin.json",
        lambda data: data.update(skills="./skill/"),
        "skills",
    ),
    "claude-catalog-owner": (
        ".claude-plugin/marketplace.json",
        lambda data: data.pop("owner"),
        "owner",
    ),
    "claude-catalog-source": (
        ".claude-plugin/marketplace.json",
        lambda data: data["plugins"][0].update(source="./plugin"),
        "plugins",
    ),
    "codex-catalog-name": (
        ".agents/plugins/marketplace.json",
        lambda data: data.update(name="telescope"),
        "name",
    ),
    "codex-catalog-source": (
        ".agents/plugins/marketplace.json",
        lambda data: data["plugins"][0]["source"].update(path="./plugin"),
        "plugins",
    ),
}


@pytest.mark.parametrize("case", JSON_DRIFT)
def test_manifest_and_catalog_drift_names_the_field(checkout, case):
    path, change, field = JSON_DRIFT[case]
    edit_json(checkout, path, change)
    assert_fails(checkout, f"{path}: {field} must be")


SKILL_DRIFT = {
    "unclosed": ("\n---\n\n# ", "\n\n# ", "front matter"),
    "not-key-value": (
        "name: pytest-telescope\n",
        "name: pytest-telescope\n  - x\n",
        "front matter",
    ),
    "name": ("name: pytest-telescope", "name: telescope", "name must be 'pytest-telescope'"),
    "no-description": ("description: Use", "summary: Use", "description must be"),
    "yaml-colon": ("description: Use when", "description: Use when: ", "description must be"),
    "yaml-comment": ("description: Use when", "description: Use # when", "description must be"),
    "yaml-block": ("description: Use when", "description: > Use when", "description must be"),
    "too-long": ("description: Use", "description: Use " + "x" * 1024, "description must be"),
    "section": ("## When not to split", "## Splitting", "missing section '## When not to split'"),
    "broken-link": (
        "# pytest-telescope dependency hygiene",
        "[more](absent.md)",
        "does not name a file",
    ),
    "escaping-link": (
        "# pytest-telescope dependency hygiene",
        "[r](../../README.md)",
        "does not name a file",
    ),
}


@pytest.mark.parametrize("case", SKILL_DRIFT)
def test_malformed_skill_is_refused(checkout, case):
    old, new, message = SKILL_DRIFT[case]
    edit_text(checkout, SKILL, old, new)
    result = check(checkout, "--no-native")
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAIL {SKILL}: " in result.stdout and message in result.stdout, result.stdout


def test_a_link_to_a_file_inside_the_skill_is_allowed(checkout):
    (checkout / SKILL).parent.joinpath("notes.md").write_text("notes\n")
    edit_text(checkout, SKILL, "## Limits", "[notes](notes.md)\n\n## Limits")
    result = check(checkout, "--no-native")
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_second_skill_directory_is_refused(checkout):
    (checkout / "skills" / "extra").mkdir()
    assert_fails(checkout, "skills/: entries must be ['pytest-telescope']")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "must have 3 to 5 lines"),
        ("one\ntwo\n", "must have 3 to 5 lines"),
        ("line\n" * 6, "must have 3 to 5 lines"),
        ("word " * 130 + "\ntwo\nthree\n", "at most 600 characters"),
        ("a\n<!-- gardenia:begin -->\nb\n", "only one outer pytest-telescope marker pair"),
        ("a\nb\n<!-- pytest-telescope:end -->\n", "only one outer pytest-telescope marker pair"),
        ("Run {{profile}}.\ntwo\nthree\n", "has a placeholder"),
    ],
)
def test_snippet_gardenia_could_not_stamp_is_refused(checkout, text, message):
    (checkout / SNIPPET).write_text(text)
    result = check(checkout, "--no-native")
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAIL {SNIPPET}: " in result.stdout and message in result.stdout, result.stdout


def test_snippet_may_carry_its_own_outer_markers(checkout):
    body = (checkout / SNIPPET).read_text()
    (checkout / SNIPPET).write_text(
        f"<!-- pytest-telescope:begin -->\n{body}<!-- pytest-telescope:end -->\n"
    )
    result = check(checkout, "--no-native")
    assert result.returncode == 0, result.stdout + result.stderr


SDIST_FILES = (*MANIFESTS, *CATALOGS, SKILL, SNIPPET, "scripts/check-plugins.py")


def distributions(directory, *, wheel_extra=(), sdist_omits=()):
    directory.mkdir()
    stem = f"pytest_telescope-{VERSION}"
    with zipfile.ZipFile(directory / f"{stem}-py3-none-any.whl", "w") as archive:
        for name in ("pytest_telescope/__init__.py", f"{stem}.dist-info/METADATA", *wheel_extra):
            archive.writestr(name, "content")
    with tarfile.open(directory / f"{stem}.tar.gz", "w:gz") as archive:
        for path in SDIST_FILES:
            if path not in sdist_omits:
                archive.add(ROOT / path, arcname=f"{stem}/{path}")
    return directory


def test_clean_distributions_pass(tmp_path):
    result = check(ROOT, "--no-native", "--dist", str(distributions(tmp_path / "dist")))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("stray", [SKILL, "plugin.json", "pytest_telescope_extra/__init__.py"])
def test_a_wheel_holding_more_than_the_package_is_refused(tmp_path, stray):
    dist = distributions(tmp_path / "dist", wheel_extra=[stray])
    result = check(ROOT, "--no-native", "--dist", str(dist))
    assert result.returncode == 1 and "must hold only the Python package" in result.stdout
    assert stray in result.stdout


@pytest.mark.parametrize("path", SDIST_FILES)
def test_an_sdist_missing_a_plugin_file_is_refused(tmp_path, path):
    dist = distributions(tmp_path / "dist", sdist_omits=[path])
    result = check(ROOT, "--no-native", "--dist", str(dist))
    assert result.returncode == 1 and f"missing plugin files ['{path}']" in result.stdout


def test_a_dist_directory_without_both_distributions_is_refused(tmp_path):
    (tmp_path / "dist").mkdir()
    result = check(ROOT, "--no-native", "--dist", str(tmp_path / "dist"))
    assert result.returncode == 1 and "expected exactly one wheel" in result.stdout


def fake_clients(tmp_path, *names, fault=""):
    """A PATH holding only the named fake clients, and the caller environment to run with."""

    bin_dir, scratch = tmp_path / "bin", tmp_path / "scratch"
    bin_dir.mkdir()
    scratch.mkdir()
    for name in names:
        script = bin_dir / name
        script.write_text(f"#!{sys.executable}\n{FAKE_CLIENT}")
        script.chmod(0o755)
    if fault:
        (bin_dir / "fault").write_text(fault)
    caller = {name: str(tmp_path / "caller" / name) for name in REDIRECTED}
    return {**caller, "PATH": str(bin_dir), "TMPDIR": str(scratch), "API_KEY": "caller-secret"}


def client_calls(env):
    log = Path(env["PATH"]) / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_native_checks_run_only_in_throwaway_homes(tmp_path):
    env = fake_clients(tmp_path, "claude", "agy")
    result = check(ROOT, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "native validation: claude, agy; not on PATH: none" in result.stdout
    calls = client_calls(env)
    assert [call["client"] for call in calls] == ["claude", "claude", "agy", "agy"]
    assert ["--strict" in call["args"] for call in calls] == [True, True, False, True]
    scratch = env["TMPDIR"] + os.sep
    for call in calls:
        assert all(call["env"][name].startswith(scratch) for name in REDIRECTED), call
        assert call["cwd"].startswith(scratch)
        assert "API_KEY" not in call["env"]
    assert not (tmp_path / "caller").exists()
    assert list(Path(env["TMPDIR"]).iterdir()) == []


@pytest.mark.parametrize(
    ("installed", "report"),
    [
        ((), "native validation: none; not on PATH: claude, agy"),
        (("claude",), "native validation: claude; not on PATH: agy"),
        (("agy",), "native validation: agy; not on PATH: claude"),
    ],
)
def test_a_client_missing_from_path_is_reported_as_skipped(tmp_path, installed, report):
    result = check(ROOT, env=fake_clients(tmp_path, *installed))
    assert result.returncode == 0, result.stdout + result.stderr
    assert report in result.stdout


@pytest.mark.parametrize(
    ("client", "fault"),
    [
        ("claude", "exit"),
        ("claude", "no-skill"),
        ("agy", "exit"),
        ("agy", "no-skill"),
        ("agy", "error"),
        ("agy", "warning"),
    ],
)
def test_an_installed_client_that_rejects_the_payload_fails(tmp_path, client, fault):
    result = check(ROOT, env=fake_clients(tmp_path, client, fault=fault))
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAIL {client}: " in result.stdout


def test_antigravity_warnings_on_the_whole_checkout_are_tolerated(tmp_path):
    result = check(ROOT, env=fake_clients(tmp_path, "agy", fault="checkout-warning"))
    assert result.returncode == 0, result.stdout + result.stderr


def skill_blocks(language):
    text = (ROOT / SKILL).read_text()
    return re.findall(rf"^```{language}\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)


def write_files(root, files):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)


@pytest.fixture
def skill_project(tmp_path):
    """A project holding every path the skill's examples name."""

    modules = ("pkg", "core", "shared", "plugins", "cli")
    write_files(
        tmp_path,
        {
            "pyproject.toml": (
                '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
                '[tool.pytest_telescope]\ntest_roots = ["tests"]\n'
            ),
            **{f"src/{name}/__init__.py": "" for name in modules},
            "src/pkg/parser.py": "def parse(text):\n    return text.split()\n",
            "src/core/types.py": "class Money:\n    pass\n",
            "src/shared/contracts.py": "class Validator:\n    pass\n",
            "tests/test_parser.py": (
                "from pkg.parser import parse\n\n\ndef test_parse():\n    assert parse('a b')\n"
            ),
        },
    )
    return tmp_path


def test_skill_commands_are_accepted_by_the_installed_cli(skill_project, monkeypatch, capsys):
    commands = [
        shlex.split(line)[1:]
        for block in skill_blocks("sh")
        for line in block.splitlines()
        if line.startswith("pytest-telescope ")
    ]
    assert {command[0] for command in commands} == {"check", "deps"}
    monkeypatch.chdir(skill_project)
    for command in commands:
        assert controller.main(command) == 0, (command, capsys.readouterr().out)


def test_skill_configuration_examples_load(skill_project, monkeypatch, capsys):
    base = (skill_project / "pyproject.toml").read_text()
    blocks = skill_blocks("toml")
    assert blocks
    monkeypatch.chdir(skill_project)
    for block in blocks:
        (skill_project / "pyproject.toml").write_text(base + block)
        code = controller.main(["check"])
        report = json.loads(capsys.readouterr().out)
        # 4 would be a configuration refusal; a violation of an example ceiling is fine.
        assert code in (0, 1), (block, report)
        assert report["configured"] and report["summary"]["rules_checked"], block


def test_the_skill_fixture_pattern_keeps_other_tests_unaffected(tmp_path, monkeypatch, capsys):
    write_files(
        tmp_path,
        {
            "pyproject.toml": (
                '[tool.pytest.ini_options]\npythonpath = ["."]\n'
                '[tool.pytest_telescope]\ntest_roots = ["tests"]\n'
            ),
            "database.py": "def connect():\n    return 'session'\n",
            "tests/__init__.py": "",
            "tests/fixtures_db.py": (
                "import pytest\nfrom database import connect\n\n\n"
                "@pytest.fixture\ndef db_session():\n    return connect()\n"
            ),
            "tests/test_db.py": (
                "from tests import fixtures_db\n\ndb_session = fixtures_db.db_session\n\n\n"
                "def test_db(db_session):\n    assert db_session\n"
            ),
            "tests/test_light.py": "def test_light():\n    pass\n",
        },
    )
    monkeypatch.chdir(tmp_path)
    assert controller.main(["deps", "tests/test_db.py", "tests/test_light.py"]) == 0
    heavy, light = (set(row["inputs"]) for row in json.loads(capsys.readouterr().out)["targets"])
    assert {"database.py", "tests/fixtures_db.py"} <= heavy
    assert not {"database.py", "tests/fixtures_db.py"} & light
