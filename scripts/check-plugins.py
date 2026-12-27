"""Validate the pytest-telescope plugin payloads for Codex, Claude Code and Antigravity.

Structural checks always run and need only the standard library:

* the four plugin manifests and two marketplace catalogs agree with each other and with
  ``pyproject.toml`` (name, version, description, author, repository and license);
* ``skills/`` holds exactly one skill, with plain front matter, its sections and links
  that stay inside the payload;
* ``AGENTS.snippet.md`` is a short block that ``gardenia`` can stamp as it is.

``--dist DIR`` also checks the built distributions: the wheel holds only the Python
package, and the source distribution carries every plugin file.

Native checks run for each of ``claude`` and ``agy`` found on PATH, and a rejection by
either fails the check. A client that is not on PATH is reported and skipped, so hosted CI
needs no agent clients. Every native call gets throwaway home, config, cache and temporary
directories and, of the caller's environment, only PATH, so real client configuration is
neither read nor changed. Codex has no validate command: its manifest and catalog are
checked structurally.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

NAME = "pytest-telescope"
PORTABLE = "plugin.json"
CODEX = ".codex-plugin/plugin.json"
CLAUDE = ".claude-plugin/plugin.json"
ANTIGRAVITY = ".antigravity-plugin/plugin.json"
PLUGIN_MANIFESTS = (PORTABLE, CODEX, CLAUDE, ANTIGRAVITY)
CLAUDE_CATALOG = ".claude-plugin/marketplace.json"
CODEX_CATALOG = ".agents/plugins/marketplace.json"
SKILL = f"skills/{NAME}/SKILL.md"
SNIPPET = "AGENTS.snippet.md"
SDIST_FILES = (
    *PLUGIN_MANIFESTS,
    CLAUDE_CATALOG,
    CODEX_CATALOG,
    SKILL,
    SNIPPET,
    "scripts/check-plugins.py",
)
SCHEMAS = {
    PORTABLE: "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    ANTIGRAVITY: "https://antigravity.google/schemas/v1/plugin.json",
}
SKILL_SECTIONS = (
    "## Diagnose wide reruns",
    "## Break dependency cycles",
    "## Thin conftest.py and __init__.py",
    "## Write and ratchet layers and blast radius",
    "## Replace custom graph tests",
    "## When not to split",
    "## Limits",
)
MAX_SKILL_DESCRIPTION = 1024  # Longer skill descriptions are rejected or truncated by hosts.
SNIPPET_LINES = (3, 5)
MAX_SNIPPET_CHARS = 600
MARKER = re.compile(r"<!--\s*[\w.-]+:(?:begin|end)\s*-->")
LINK = re.compile(r"\]\(([^)\s]+)\)")
NATIVE_TIMEOUT_SECONDS = 120
HOME_VARIABLES = {
    "HOME": "home",
    "TMPDIR": "tmp",
    "CODEX_HOME": "codex",
    "CLAUDE_CONFIG_DIR": "claude",
    "XDG_CONFIG_HOME": "config",
    "XDG_CACHE_HOME": "cache",
    "XDG_DATA_HOME": "data",
    "XDG_STATE_HOME": "state",
}


class PluginError(Exception):
    """A client rejected a payload or did not load its skill."""


def expect(problems, path, field, actual, wanted):
    if actual != wanted:
        problems.append(f"{path}: {field} must be {wanted!r}, not {actual!r}")


def read_text(root, path, problems):
    try:
        return (root / path).read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"{path}: missing")
    except (OSError, UnicodeError) as error:
        problems.append(f"{path}: cannot read: {error}")
    return None


def read_json(root, path, problems):
    text = read_text(root, path, problems)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError as error:
        problems.append(f"{path}: invalid JSON: {error}")
        return None
    if not isinstance(value, dict):
        problems.append(f"{path}: must be a JSON object")
        return None
    return value


def project_identity(root, problems):
    """The manifest fields that ``pyproject.toml`` owns."""

    try:
        with (root / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream)["project"]
        identity = {
            "name": project["name"],
            "version": project["version"],
            "description": project["description"],
            "author": {"name": project["authors"][0]["name"]},
            "repository": project["urls"]["Repository"],
            "license": project["license"],
        }
    except (OSError, ValueError, LookupError, TypeError) as error:
        problems.append(f"pyproject.toml: cannot read the project identity: {error!r}")
        return None
    expect(problems, "pyproject.toml", "project.name", identity["name"], NAME)
    return identity


def check_manifests(root, identity, problems):
    for path in PLUGIN_MANIFESTS:
        manifest = read_json(root, path, problems)
        if manifest is None:
            continue
        for field, wanted in identity.items():
            expect(problems, path, field, manifest.get(field), wanted)
        if path in SCHEMAS:
            expect(problems, path, "$schema", manifest.get("$schema"), SCHEMAS[path])
        if path == CODEX:
            expect(problems, path, "skills", manifest.get("skills"), "./skills/")
        if path == ANTIGRAVITY:
            expect(problems, path, "displayName", manifest.get("displayName"), NAME)


def check_catalogs(root, identity, problems):
    claude = read_json(root, CLAUDE_CATALOG, problems)
    if claude is not None:
        description = identity["description"]
        entry = {"name": NAME, "source": "./", "description": description}
        expect(problems, CLAUDE_CATALOG, "name", claude.get("name"), NAME)
        expect(problems, CLAUDE_CATALOG, "description", claude.get("description"), description)
        expect(problems, CLAUDE_CATALOG, "owner", claude.get("owner"), identity["author"])
        expect(problems, CLAUDE_CATALOG, "plugins", claude.get("plugins"), [entry])
    codex = read_json(root, CODEX_CATALOG, problems)
    if codex is not None:
        entry = {
            "name": NAME,
            "source": {"source": "local", "path": "./"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
            "category": "Developer Tools",
        }
        expect(problems, CODEX_CATALOG, "name", codex.get("name"), NAME)
        expect(problems, CODEX_CATALOG, "plugins", codex.get("plugins"), [entry])


def front_matter(text):
    """Return the ``key: value`` front matter and body lines, or None when it is malformed."""

    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        return None
    end = lines.index("---", 1)
    fields = {}
    for line in lines[1:end]:
        key, separator, value = line.partition(": ")
        if not separator or not re.fullmatch(r"[A-Za-z][\w-]*", key) or key in fields:
            return None
        fields[key] = value.strip()
    return fields, lines[end + 1 :]


def plain_scalar(value):
    """Whether YAML reads an unquoted one-line ``value`` exactly as written."""

    return (
        bool(value)
        and value[0] not in "-?:,[]{}#&*!|>'\"%@`"
        and ": " not in value
        and " #" not in value
        and not value.endswith(":")
    )


def check_skill(root, problems):
    skills = root / "skills"
    found = sorted(path.name for path in skills.iterdir()) if skills.is_dir() else []
    expect(problems, "skills/", "entries", found, [NAME])
    text = read_text(root, SKILL, problems)
    if text is None:
        return
    parsed = front_matter(text)
    if parsed is None:
        problems.append(f"{SKILL}: front matter must be `key: value` lines between `---` lines")
        return
    fields, lines = parsed
    expect(problems, SKILL, "name", fields.get("name"), NAME)
    description = fields.get("description", "")
    if not plain_scalar(description) or len(description) > MAX_SKILL_DESCRIPTION:
        problems.append(
            f"{SKILL}: description must be a one-line plain YAML scalar of at most "
            f"{MAX_SKILL_DESCRIPTION} characters"
        )
    for section in SKILL_SECTIONS:
        if section not in lines:
            problems.append(f"{SKILL}: missing section {section!r}")
    base = (root / SKILL).parent.resolve()
    for target in LINK.findall("\n".join(lines)):
        if target.startswith(("https://", "#")):
            continue
        linked = (base / target.split("#", 1)[0]).resolve()
        if not linked.is_relative_to(base) or not linked.is_file():
            problems.append(f"{SKILL}: link {target!r} does not name a file inside the skill")


def check_snippet(root, problems):
    text = read_text(root, SNIPPET, problems)
    if text is None:
        return
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines[:1] == [f"<!-- {NAME}:begin -->"] and lines[-1:] == [f"<!-- {NAME}:end -->"]:
        lines = lines[1:-1]
    body = "\n".join(lines)
    low, high = SNIPPET_LINES
    if not low <= len(lines) <= high or len(body) > MAX_SNIPPET_CHARS:
        problems.append(
            f"{SNIPPET}: must have {low} to {high} lines and at most {MAX_SNIPPET_CHARS} "
            f"characters, not {len(lines)} lines and {len(body)} characters"
        )
    if MARKER.search(body):
        problems.append(f"{SNIPPET}: only one outer {NAME} marker pair is allowed")
    if "{{" in body:
        problems.append(f"{SNIPPET}: has a placeholder, but the plugin declares no parameters")


def structural_problems(root):
    """Every manifest, catalog, skill and snippet problem that needs no client to detect."""

    problems = []
    identity = project_identity(root, problems)
    if identity is not None:
        check_manifests(root, identity, problems)
        check_catalogs(root, identity, problems)
    check_skill(root, problems)
    check_snippet(root, problems)
    return problems


def distribution_problems(dist):
    """The wheel is only the Python package; the sdist carries the whole plugin."""

    wheels, sdists = sorted(dist.glob("*.whl")), sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        return [f"{dist}: expected exactly one wheel and one source distribution"]
    problems = []
    with zipfile.ZipFile(wheels[0]) as archive:
        stray = sorted(
            name
            for name in archive.namelist()
            if not re.match(r"pytest_telescope(/|-[^/]+\.dist-info/)", name)
        )
    if stray:
        problems.append(f"{wheels[0].name}: must hold only the Python package, found {stray}")
    with tarfile.open(sdists[0]) as archive:
        names = set(archive.getnames())
    prefix = sdists[0].name.removesuffix(".tar.gz")
    missing = [path for path in SDIST_FILES if f"{prefix}/{path}" not in names]
    if missing:
        problems.append(f"{sdists[0].name}: missing plugin files {missing}")
    return problems


def client_environment(base):
    """Redirect every client home below ``base``; pass on nothing else but PATH."""

    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    for variable, leaf in HOME_VARIABLES.items():
        (base / leaf).mkdir(parents=True)
        environment[variable] = str(base / leaf)
    return environment


def run_client(environment, *command):
    """Run one client validator, keep its complete output and return its JSON report."""

    print("$ " + " ".join(command), flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=environment["HOME"],  # empty, so no project instructions reach the client
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=NATIVE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PluginError(f"{command[0]}: {error}") from error
    print(result.stdout + result.stderr, end="", flush=True)
    if result.returncode:
        raise PluginError(f"{command[0]}: exit {result.returncode}: {' '.join(command)}")
    try:
        report = json.loads(result.stdout)
    except ValueError as error:
        raise PluginError(f"{command[0]}: expected a JSON report") from error
    if not isinstance(report, dict):
        raise PluginError(f"{command[0]}: expected a JSON object report")
    return report


def validate_claude(root, work):
    environment = client_environment(work / "claude")
    # The checkout root is validated as a marketplace, so validate the plugin manifest too.
    for target in (root, root / CLAUDE):
        report = run_client(
            environment, "claude", "plugin", "validate", str(target), "--strict", "--json"
        )
        skills = (report.get("provides") or {}).get("skills")
        if report.get("success") is not True or skills != [f"{NAME}:{NAME}"]:
            raise PluginError(f"claude: {target} must load exactly the {NAME} skill")


def validate_agy(root, work):
    environment = client_environment(work / "agy")
    # The checkout also holds files Antigravity ignores with a warning (contributor
    # AGENTS.md, the portable plugin.json), so only the exact payload is checked strictly.
    payload = work / "antigravity-payload"
    for entry in (".antigravity-plugin", "skills"):
        shutil.copytree(root / entry, payload / entry)
    for entry in (SNIPPET, "README.md", "LICENSE"):
        shutil.copy2(root / entry, payload / entry)
    for target, flags, rejected in (
        (root, (), {"error"}),
        (payload, ("--strict",), {"error", "warning"}),
    ):
        report = run_client(environment, "agy", "plugin", "validate", str(target), *flags, "--json")
        findings = [
            finding
            for finding in report.get("findings") or []
            if finding.get("severity") in rejected
        ]
        components = report.get("components") or {}
        if (
            report.get("manifest") != ANTIGRAVITY
            or findings
            or components.get("skills") != 1
            or components.get("hooks") != 0
        ):
            raise PluginError(f"agy: {target} must load one skill and no hooks without findings")


def run_native(root):
    validated, skipped = [], []
    with tempfile.TemporaryDirectory(prefix="pytest-telescope-plugins-") as directory:
        for client, validate in (("claude", validate_claude), ("agy", validate_agy)):
            if shutil.which(client) is None:
                skipped.append(client)
                continue
            try:
                validate(root, Path(directory))
            except PluginError as error:
                print(f"FAIL {error}")
                return 1
            validated.append(client)
    print(
        f"check-plugins: OK; native validation: {', '.join(validated) or 'none'}; "
        f"not on PATH: {', '.join(skipped) or 'none'}"
    )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="checkout to validate (default: this repository)",
    )
    parser.add_argument(
        "--dist", type=Path, help="also check the built wheel and sdist in this directory"
    )
    parser.add_argument(
        "--no-native", action="store_true", help="run only the structural checks; call no client"
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    problems = structural_problems(root)
    if args.dist is not None:
        problems += distribution_problems(args.dist.resolve())
    for problem in problems:
        print(f"FAIL {problem}")
    if problems:
        return 1
    print("check-plugins: manifests, catalogs, skill and snippet agree with pyproject.toml")
    if args.no_native:
        print("check-plugins: OK; native validation skipped (--no-native)")
        return 0
    return run_native(root)


if __name__ == "__main__":
    sys.exit(main())
