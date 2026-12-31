# Contributing

Use Homebrew Python 3.15 for the local virtual environment on macOS.
The `requires-python` floor is 3.14, for the stdlib `compression.zstd`; tests run on 3.15 only.
Use Git 2.31 or later: the pack and its tests call `git ls-files --deduplicate`.

## Setup

```bash
make setup
```

This command creates `.venv`, installs the pinned requirements, and provisions the shared library.
It also copies the two requirements files into `.venv/sd-requirements/`, which records what the environment was provisioned from.
A linked worktree with no `.venv` borrows the main checkout's, and borrows it only while those copies match its own requirements files.
A worktree that moved a pin is refused by name and told to run `make setup VENV=.venv` for an environment of its own.
A `.venv` that is a symlink into another checkout is the same borrow under a local name, so it is compared too, on a proven mismatch only.
A symlinked environment that records nothing is used anyway, and `make` prints one note naming the checkout to re-provision (sd:1349).
`make setup` detaches a symlink at the path it provisions, and says what it detached; the environment the link pointed at is left alone.
It also removes the record before it changes anything and republishes it only after the last step, so a provision that failed leaves no record to match.
Because a missing record would otherwise mean both "provisioned before this was recorded" and "being built right now", `make setup` writes `.venv/sd-provisioning` before its first change and removes it after the record is published.
An environment carrying that file is refused by every path -- the borrow, the symlink and a real local `.venv` alike -- and the refusal names the checkout to run `make setup` in, which rewrites the marker and clears it on success.
`lib/sd_pack/sd_lib.py` and `hooks/pre-commit` read the same file and treat such an environment as absent.
A `.venv` the checkout carries as a real directory is its own environment and is never compared against the record.
The requirements files use `--require-hashes`, in `make setup` and in the local gate.
To update a dependency, change its pin and run the compile command from that file's header:

```bash
uv pip compile --universal --generate-hashes --python-version <floor> <file> -o <file>
```

`<floor>` is the `requires-python` lower bound in `pyproject.toml`; the resolver pins only releases that support it.
`tests/test_requirements_target.py` fails when a file's header names another version (sd:1391).

Remove a conflicting transitive pin before recompiling. Do not edit hashes by hand.

## Local Checks

```bash
make test
make lint
make precheck
make audit
make docs-lint
make check
```

`make check` runs `lint`, `audit`, `docs-lint`, then `test`. It stops at the first failure.
Run the full command before each push.

`make precheck` runs `lint` and then each always-run test module, in about a minute.
That set holds the repository-shape tests: vocabulary, file ceilings, skill shape, hub-only marks, suite shape and help text.
`sd-check` runs it before it waits for a gate slot, and stops there when it fails.
The output names the failing check: make's `lint` error line, or each failing module.

During development, select tests for changed paths:

```bash
make check CHANGED="$(git diff --name-only origin/main) $(git ls-files --others --exclude-standard)"
```

Only a command-line `CHANGED` value selects this mode.
The test runner ignores this mode when `CI` or `GITHUB_ACTIONS` has a non-empty value.
Do not use this mode for paths containing whitespace.
The selector splits the list on whitespace and can miss the intended tests.

The selector runs matching modules and an always-run set of checks.
It cannot detect dependencies that tests do not name.
An empty list, unknown path, or broad change selects the full suite.
In a change inside `dashboard/sd_dashboard/` and the test modules beside it alone, a path the selector cannot narrow runs the dashboard's tests, the modules that name `sd_dashboard`, a command that loads it or that command's verb, the test modules that import one of those, and the always-run set, not the full suite (sd:15860).
On 2026-12-25 that area was 209 of 424 modules, 11 under the half rule; past it a dashboard package change runs the full suite again, and the first number of `changed-files fast path: N of M modules` in the gate's log is the one to watch (sd:15860).
Read `.github/scripts/select-tests.py` for the selection rules.

A narrowed run skips coverage combination and the installer coverage gate, then exits 2.
The other three checks still run over their full scope.
A narrowed run does not replace the full check before a push.

Run one module with `make test SUITE=tests.sd_db.test_build_run`.
The gate's runner splits the modules in its `SPLIT_MODULES` table into parallel shards, and fails when one shard fails.

The lane gate takes the same path (sd:11313).
`sd-check --base` exports the merge base as `SD_CHECK_FORK`; in gate mode the Makefile tests the paths changed since it.
A narrowed gate run exits 0 and says so.
A change to `lib/`, `lib/sd_pack/sd_lib.py`, `bin/sd-check`, the Makefile or `.github/` runs the full suite.
`.github/scripts/nightly-full-run.py` runs the full gate at main each night; a failure names the commit range.
The gate narrows only behind a nightly pass from the last 48 h; otherwise it runs the full suite.

`.github/scripts/run-tests.py` runs the shards at `nice -n 10` locally.
Its local workers are `sd.gate_workers` when set, else five eighths of the CPUs over the gate cap, rounded up (sd:11819).
No cap reads as a cap of two.
While its gate is the only one that holds a slot or waits for one, it runs the free slots' share too, up to five eighths of the CPUs; it asks every few seconds and returns to its own share when a second gate comes (sd:15860).
It uses every CPU when `CI` or `GITHUB_ACTIONS` has a non-empty value.
Set `TEST_WORKERS` to override either default.
Each shard reports its name, elapsed seconds, and exit status.
The log ends with the ten slowest shards and the ten slowest tests.

Ruff checks `bin/` and `tests/`. Mypy checks `bin/`.
The Makefile owns both path inventories.
Missing optional ShellCheck, Bandit, or Zizmor tools produce warnings.
Use `STRICT=1 make check` to make missing tools fail.

Installer coverage requires **100% line and branch coverage** over `bin/sd_install.py`.
The gate also checks file and statement floors.
Lower a floor only in the pull request that reduces the measured implementation.

## Main Branch Policy

Every change to `main` requires a pull request.
Branch protection on `main` requires a pull request, the strict `sd/local-gate` check, and enforce_admins.
It requires no approving review, because the sole maintainer cannot approve their own pull request.
The pack's `status` declaration on its repo row records that accepted `reviews` gap, its reason, and the condition that ends it.
Read it with `sd db repo declare <checkout> status`.
Run `bin/sd-status` to inspect live protection.

Use the pack's ship workflow for publication, review and merge.
`sd-ship merge` checks the protection object, the exact-head checks and the review findings before it merges.
This repository has `repo.ci = local` and carries no GitHub Actions workflow.
`sd-ship merge` runs `sd-check` in a fresh worktree and posts `sd/local-gate` on the head commit.
WORKFLOW.md "No-CI mode" describes that gate.

The gate runs on the maintainer's machine only.
Nothing verifies other Python versions or operating systems.
Treat gate results as evidence from the tested machine only.

## Payload Rules

- `main` is the supported version. Cut a release tag and its GitHub release only when the operator asks; keep no changelog.
- `skills/sd-*/SKILL.md` holds the payload. Edit that source directly.
- `python3 bin/sd_install.py --user` renders the skills during installation. The repository has no generated platform copies.
- `python3 bin/sd_install.py --status` reports the serving checkout's commit; in the serving tree it also counts the commits behind `origin/main`.
  Run `make setup` in your working checkout to move the serving tree; `--pull` refuses a detached tree.

## Repository Conventions

### Command shape

A verb takes a positional id, then a positional value, and flags for the rest; an `item` positional takes `sd_notes.item_id` (sd:3500).

### Documentation and decisions

Use Claude's STE-Concise style for new and revised prose:

- Use active voice and simple tenses.
- Limit each sentence to 20 words and one idea.
- Remove filler. Preserve exact identifiers, paths, commands, and quoted evidence.

Keep one authoritative statement of each current rule or decision. Link to it from other documents.
Governing documents contain current instructions and, when needed, one sentence explaining the reason.
Put dated evidence in the existing work item's history. Preserve original review findings and their dispositions there.
Update the current status in place. Record a history entry only when the decision, scope, or evidence materially changes.
Do not append repeated corrections or copy decision discussions between documents.
Git history preserves earlier wording.

### Citations

Cite code declarations by symbol: `source:bin/sd-docs-lint::check_shape`.
The citation check requires one matching declaration.
For a file without a supported declaration, name the file in prose.
Use `path:line` only for markdown targets. Keep historical citations tied to their original version.

Preview citation repairs before applying them:

```bash
python3 tests/test_doc_citations.py --repoint
python3 tests/test_doc_citations.py --repoint --apply
```

The repair tool matches anchored text. It refuses ambiguous or missing matches.
Do not replace line numbers without checking their targets.

#### Subject and run in the ledger

Every `jev` call names what it judged with `--subject`, so a later outcome can
join the judgment, and inherits one `JEV_RUN` per run (sd:2954).
A subject holds no content: it is an existing id, or the first 16 hex of the
SHA-256 of a stable identifier.

- `sd-docs-lint`: `sd-docs-lint:<16 hex>` over the batch's sorted origins
  (`<item>/<file> `<citation>``), one per line; the weak-reading note names
  each origin, so an outcome recomputes the key from it.
- `sd-fact-check` and the prose scores: the skill pages show the key and
  the run id the agent sets.

### Permissions

Put machine-specific rules in ignored `.claude/settings.local.json`.
Put repository workflow rules in tracked `.claude/settings.json`.
Do not grant arbitrary execution or generic file readers through Bash permissions.
Use scoped commands and the harness's file tools.

`tests/test_permission_allowlist.py` derives the tracked allowlist from three inventories:

- Public Makefile `.PHONY` targets.
- The README installer table.
- GitHub MCP tools named by shipped skills.

Change the relevant inventory instead of editing grants by hand.
The derivation excludes modes with path placeholders and effects that begin with `Remove` or `Delete`.
Only README surfaces marked `Read-only:` receive wildcards. Other grants match exact commands.
Every granted path must exist.
Executable Python entrypoints require both direct and `python3` invocation forms.
An added `./` prefix can change permission matching.

Edit `.gitignore` directly. No generator maintains it.

## Specs To Read First

Read the [current architecture](docs/current-architecture.md) before changing the installer or command set.
That page links the historical design and implementation records.

This repository keeps no `docs/spec/` pages: the retired installer pages
went with sd:13587, and git history keeps them.

Keep `docs/fleet/README.md` as the historical link target.
