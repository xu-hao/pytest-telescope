# pytest-telescope contributor instructions

Keep this file limited to repository-wide guardrails. Follow the canonical contracts and
procedures in [docs/index.md](docs/index.md) and [CONTRIBUTING.md](CONTRIBUTING.md)
(including [docs/development.md](docs/development.md) for local verification,
[docs/execution-contract.md](docs/execution-contract.md) for declarations, inventory, and
reuse, [docs/bubblewrap.md](docs/bubblewrap.md) for sandbox routing and the one-path rule,
and [docs/publishing.md](docs/publishing.md) for documentation and package releases).

## Repository verification and sandbox rules

- Full qualification runs `python scripts/check.py --functional-workers 4 --artifacts <new-dir>`
  (default `--functional-profile all`, with `--functional-workers N` matching the
  available CPU count) from a clean checkout (`git status --porcelain --untracked-files=all`
  must be empty) inside an active dedicated Python 3.11+ virtual environment with
  `pip install -e '.[dev]'` and a supported pytest 9 adapter (`pytest==9.2.0`), an
  existing absolute caller-owned `TMPDIR` outside `/tmp` and `/dev/shm` (or the
  coordinator-provided `TMPDIR`), and a fresh non-existent `--artifacts` directory outside
  the checkout.
- The verification gate runs `ruff check .`, `ruff format --check .`, sdist and wheel
  build (`python -m build`) + `twine check --strict`, strict Sphinx `dirhtml`
  documentation (`sphinx -n -W --keep-going -b dirhtml docs <site>`), isolated wheel
  installation and candidate verification, the behavioral and real Bubblewrap (`bwrap`)
  functional suites, and benchmark-harness unit checks. Actual host-dependent and browser
  compatibility benchmarks run separately when explicitly selected
  ([docs/benchmark.md](docs/benchmark.md)).
- Sandbox tests must run real Bubblewrap and verify which files a test can see; skipped or
  expected-failure tests do not count as passing, and `--functional-profile core` is only
  compatibility evidence, never a full qualification or landing verdict. Sandbox changes
  must preserve the one-path rule (`docs/bubblewrap.md#one-path-for-every-file`).

<!-- gardenia:begin -->
- File an issue (`#N — one sentence describing the work`) for each code, test, docs, or packaging
  change; work in an issue-named `/var/tmp` worktree from `origin/main`, keep the primary checkout
  read-only, and keep check logs complete (never truncated).
- Verify behavior at public boundaries with focused tests (bug fixes start with a failing one) and
  add canonical docs plus a `CHANGELOG.md` entry for user-facing changes. Tests stop and remove all
  they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`.
- Docs-only changes (every path `README.md`, `CHANGELOG.md`, `AGENTS.md`, Markdown in `docs/`, or
  a `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the
  gate; verify the PR file list and diff, then merge via the forge.
- Gate and land only through `agc run` / `agc land <pr>`.
- Never put private project names, machine-local paths, or other repositories' issue links in
  tracked files, commits, or pull requests.
- PyPI uploads and live host or production changes need explicit owner approval per operation.
<!-- gardenia:end -->

<!-- agrein:begin -->
Use the installed agrein skills: ticket-delivery before changing code, docs, config,
infrastructure, or live state; epic-queue for multi-ticket work or subagent
coordination; bug-investigation before fixing defects or failing checks;
owner-escalation for unsettled product/policy rulings, live approvals, and decision
handoffs; and handoff to hand off or wrap up unfinished work. Where subagents exist,
top-level sessions delegate non-trivial implementation, bug-fix, and review tickets
(single, cross-repo, or epic) to dedicated workers, keeping read-only questions,
ticket upkeep, owner escalations, and explicit single-session/no-subagent fallback
inline. A leaf worker executes its ticket directly without recursive delegation; an
epic/interior subagent sub-coordinates via epic-queue.
<!-- agrein:end -->

<!-- agroute:begin -->
Before delegating an authorized task to a worker, invoke the installed `agroute` and `howhard` skills to inspect live
quota, select an eligible route, and honor `needs_review` and the native or cross-agent execution plan; report
unavailable routing or exhausted quota instead of bypassing them. Afterward, record the truthful outcome and measured
usage in `howhard` memory. Assigned leaf workers execute their task directly, without recursive delegation.
<!-- agroute:end -->

<!-- agcoord:begin -->
When running checks or landing pull requests, follow the installed `agcoord` skill: pass a
short plain-English `--label` and integer byte resource claims with `agc run`, and keep
heavy checks portable for overflow unless they are host-bound. Where `agc repo-config` reports
repository defaults (`agcoord.toml` or `[tool.agcoord]`), let them supply claims and the
`full` or `land` gate command, and pass only what you need to change. Use one `agc land` request
for gate and publication. Never run `agc` recursively inside an admitted job or merge a
pull request directly.
<!-- agcoord:end -->
