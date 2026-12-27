# Agent skill and plugin

This repository is also a plugin for three coding agents: Codex, Claude Code and
Antigravity. Installing it gives the agent the `pytest-telescope` *skill*, a set of
instructions that the agent loads when a task calls for them. The plugin does not install
the Python package: pytest-telescope is a dependency of each project that uses it, and
the skill runs the `pytest-telescope` command from that project's environment.

## What the plugin ships

- The skill,
  [`skills/pytest-telescope/SKILL.md`](https://github.com/xu-hao/pytest-telescope/blob/main/skills/pytest-telescope/SKILL.md).
  An agent loads it to set up result reuse, find out why one edit reruns many tests,
  break dependency cycles, thin `conftest.py` and `__init__.py` files, and write
  [dependency-graph hygiene](dependency-hygiene.md) rules.
- A standing rule,
  [`AGENTS.snippet.md`](https://github.com/xu-hao/pytest-telescope/blob/main/AGENTS.snippet.md):
  a few lines that stay in the agent's instructions. They say when to load the skill and
  name four design principles:
  - no dependency cycles anywhere in the repository (the Acyclic Dependencies Principle,
    ADP);
  - leaf modules of shared types and constants do not import plugin discovery or entry
    points (the Dependency Inversion Principle, DIP);
  - `conftest.py` files stay thin, and no `__init__.py` eagerly re-exports its package
    (the Interface Segregation Principle, ISP);
  - each module has a bounded *blast radius*: the number of test files that depend on
    it, and so may rerun when it changes.

Installing the plugin adds the skill. It does not add the standing rule to your
instructions; gardenia does that when you ask it to.

## Install with gardenia

[gardenia](https://github.com/xu-hao/gardenia) installs agent tools and plugins on a
workstation and keeps their standing rules current in repositories. Add the plugin to
`~/.config/gardenia/config.toml`:

```toml
[[plugins]]
name = "pytest-telescope"
source = "xu-hao/pytest-telescope"
```

Then install it and check the result:

```sh
gardenia host setup
gardenia host check
```

Give the entry no `cli` key and add no `[[tools]]` entry for it. The package belongs in
each project's environment, not on the workstation, and it has no `--version` option for
gardenia to check.

Two optional keys change what host setup does:

| Add to the entry | Effect |
| --- | --- |
| `host_snippet = true` | Also keeps the standing rule in each client's user-level instructions, so it applies to every repository on this workstation. |
| `channel = "release"` | Installs the newest release tag instead of the default branch. Releases up to and including 0.5.0 do not contain the plugin. |

To pick up a newer version of the plugin later, run `gardenia host setup --upgrade`.

### Add the rule to one repository

To give every contributor of a repository the standing rule, select the plugin in the
repository's gardenia profile:

```sh
gardenia repo init --tool pytest-telescope --save-config
gardenia repo check
```

`--tool` adds `pytest-telescope` to the profile's list of tools and keeps the others.
`repo init` copies the rule from the installed plugin into `AGENTS.md`, between
`<!-- pytest-telescope:begin -->` and `<!-- pytest-telescope:end -->`, so run
`gardenia host setup` first. On a machine without the plugin, `repo init` warns and
leaves that block as it is.

In a repository that does not use gardenia yet, `repo init` also adds gardenia's own
rules and its default tools. Use `--tools pytest-telescope` in place of `--tool` to
select only this plugin.

## Install with each client's own commands

Without gardenia, install the plugin in each client you use.

Claude Code:

```sh
claude plugin marketplace add xu-hao/pytest-telescope
claude plugin install pytest-telescope@pytest-telescope
```

Codex:

```sh
codex plugin marketplace add xu-hao/pytest-telescope
codex plugin add pytest-telescope@pytest-telescope
```

Antigravity:

```sh
agy plugin install https://github.com/xu-hao/pytest-telescope
```

These commands install the skill. For the standing rule as well, copy the text of
`AGENTS.snippet.md` into your repository's `AGENTS.md` or `CLAUDE.md`.

## Limits

- The skill and the rule are guidance to an agent. To enforce a dependency rule, run
  `pytest-telescope check` in the repository's gate or CI.
- A client copies the whole repository into its plugin cache, but loads only the skill.
  The repository's own contributor `AGENTS.md` is not read as instructions.
- Every plugin manifest carries the package version. `scripts/check-plugins.py`, part of
  the [full check](development.md), fails when one differs.
