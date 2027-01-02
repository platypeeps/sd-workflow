---
title: Configuration
nav_order: 7
---

# Configuration

Local models, security, settings, modes and standing permission.
[Providers](providers.md) holds the reviewer registry.

## Local models

- A local model is a server on this machine that speaks the OpenAI API. Three work: Ollama, oMLX and llama.cpp. machine-setup installs oMLX and llama.cpp, not Ollama.
- Ollama: `brew install ollama`, then `ollama serve` (port 11434) and `ollama pull <model>`. Its base URL is http://127.0.0.1:11434/v1.
- oMLX, an MLX server for Apple silicon: `omlx serve --model-dir DIR`. Its base URL is http://127.0.0.1:8000/v1. It serves the mlx-community models.
- llama.cpp: `llama-server -m MODEL.gguf --port 8080`. Its base URL is http://127.0.0.1:8080/v1. Name the port: the default differs between builds.
- Downloaded models sit in `~/.cache/huggingface/hub`. On a machine with a bulk storage root, that folder links there.
- To use one, add a `url` entry to the providers section of the installed registry, then its name to the reviewer list, the fallback list (Scoring's Suggest labels), or both. A reader refuses the whole file, not the one entry, so check each rule:
  the entry needs `vendor` (the model's maker, lower case), `bill`, `url` and `model`;
  its `roles` names each list it is on, and a list may hold only entries that declare it;
  its `bill` names a line of the bills section. The `local` bill costs nothing: `local: { cost: local }`. If the file lacks it, add that line to the bills section.
- A loopback example, with a zero price so a bad answer retries once: `local-qwen: { url: "http://127.0.0.1:8080/v1", model: qwen3-coder, vendor: qwen, bill: local, roles: [reviewer, fallback], price: { in: 0, out: 0 }, env: [] }`. `sd providers list` then shows the order in force, or names the line that does not read. Change the order later with `sd providers configure`.
- A loopback entry needs no key. A remote OpenAI-compatible endpoint needs `https` and a key: the entry's `env` names the variable, and the value comes from your environment, filled from your secret store. The registry never holds the key. Give it a bill of its own in the bills section, such as `example: { cost: subscription }`, then: `remote-llm: { url: "https://llm.example.test/v1", model: example-model, vendor: example, bill: example, roles: [reviewer, fallback], price: { in: 0, out: 0 }, env: [EXAMPLE_LLM_KEY] }`.
- What the workflow can use: a local model reviews a branch and suggests labels. What it cannot: author a build. A build's author edits the worktree through a CLI (`start` entry); a `url` entry only answers text.
- Before each review, `sd-review` asks the server for its models. A server that does not answer is unavailable, and a model it does not list is refused by name; neither blocks another ready reviewer.

## Security

One rule covers every secret: it lives in 1Password, a tool reads it from an environment variable, and no value goes on a command line, in a file or in a log. The `system` repository's `local-secrets` holds the tools named here; the config repository holds the names, the account ids and the addresses, so this page names none.

Where a secret lives, and what each place exposes:

- 1Password is the one store. The registry, `secrets/secrets.list` in the config repository, maps each secret's name to its item; it holds names, never a value. `secrets doctor` checks every name, and `secrets get NAME` prints one value, to stdout only.
- A scheduled job has no terminal to unlock 1Password. It reads through a read-only 1Password service account, scoped to the one vault; that account's token is a macOS Keychain item. Any process that runs as you can read that token, and with it every secret in that vault.
- Every shell loads its keys from an encrypted cache, not from 1Password: `secrets cache` writes it, mode 0600, a daily job refills it, and its key is a Keychain item. It keeps plaintext out of files and backups; it hides no key from a process that runs as you.

How a tool reads a secret:

- A tool's `.env` in the config repository holds a reference, `VAR=@secret:NAME`, never the value. `st_secret`, the one reader, resolves it; an exported value wins.
- The dashboard reads each reference once at its start, bounded, so a stalled read cannot hold it up. One that misses stays unset while the dashboard reads it again a few times in the background, with backoff; it is set once it resolves, with no restart. A `keychain:` reference needs no `op` call, which can hang under launchd. Health names each one still unset beside the dashboard's own row.
- A script reads the environment variable first. Without it, a script on a terminal asks with a hidden prompt; one with no terminal stops, and names the variable and the item. It never falls back to a stand-in value or a stronger key.
- A key the cache lacks stays unset: never empty, never a placeholder.

Names:

- An item is `<system>-<target>-<purpose>[-<access>]`, such as `example-alpha-dev-service-key-ro`. `secrets import` gives each plaintext secret it finds that name, and `secrets doctor` marks an older name `LEGACY`.
- A variable's name is generic, such as `EXAMPLE_SERVICE_KEY_RO`: it says the purpose, and the target selector decides whose key it holds. The shell's `env.sh` exports the names a shared repository reads, so that repository needs only the variable or the hidden prompt, and no 1Password.

Targets:

- Each system has one selector: a `<SYSTEM>_TARGET` variable for a product's environments, `AWS_PROFILE` for AWS, `CLOUDSDK_ACTIVE_CONFIG_NAME` for gcloud, and the account's address for Google Workspace. Set each on its own: no command sets them all.
- The order is the `--target` flag, then the variable, then a safe default. Production is never a default, and a write to production needs the flag.
- Changing a system's `<SYSTEM>_TARGET` swaps every key and URL of that system. The shell sets each key from the cache for the target in force, so a shell that switches target keeps no other target's key, even one its caller exported.
- An agent uses an `agent-<name>` AWS profile, a scoped IAM user. Its access key is a 1Password item the AWS CLI reads through `credential_process`, so `~/.aws/credentials` holds no agent key. `aws-setup.sh keys` and `aws-setup.sh rotate` run from a terminal only.
- The Google sign-in of workspace-mcp lasts 7 days while its OAuth app is in Testing: sign in again each week.

Standing dev accounts:

- `test-dev` is the standing test target: read-only, read-write and ingestion keys, one pipeline and a default agent policy, stored as `<system>-test-dev-<purpose>[-<access>]`. A test run mints its own keys on top, and its teardown leaves the standing objects.
- The demo target, named in the config repository, has the same setup and is frozen: a script writes to it only when its name is spelled out on the command line. To share it, invite each person as a member with their own login, one at a time, and remove a member the same way; never hand out a shared password or key.

A worked example, a user made for one purpose: the `test-dev` owner signs in to the dev web app in headless Chromium, through Playwright, so a recorder or a test needs no person at the keyboard.

- Why its own user: a personal sign-in, often single sign-on with a second factor, reaches everything you can, and no script can answer it. The purpose user has a password login, owns one dev account, and can be reset or deleted alone.
- Where the password lives: the 1Password item `<system>-test-dev-password`; the shell cache exports it as an environment variable.
- How the browser gets it: the script reads the variable and types it into the sign-in form. It is never an argument, so no process list shows it, and the script never prints it.
- The mailed 6-digit code: the command a `<SYSTEM>_PROVISION_CODE_CMD` variable names reads it from the mailbox. It takes only mail newer than the sign-in, so it never returns an earlier code.
- The session: the script saves the signed-in browser state to a file of mode 0600, outside every repository, and reuses it while the app accepts it. Delete the file when the purpose ends: it is a login.
- To add another such user: create it in the target account with its own address and a password login; from a terminal, store the password as `<system>-<target>-password`; list it in the registry; then run `secrets cache`.

Rotation, leaks and scans:

- Each registry line carries a rotate-by date, and `secrets doctor` reports one that is `OVERDUE`. An agent's AWS key has 90 days: `aws-setup.sh rotate ACCOUNT`, then `aws-setup.sh revoke-old ACCOUNT` once every machine reads the new key. After any rotation, `secrets cache` refills the shell's cache.
- A key that leaked where others can read it, such as a public repository or a shared drive: revoke it at its issuer, store the new one under the same name, run `secrets cache`, then `scan-for-secrets mask --apply` to mask the old value in local logs. A key exposed only in local files is not rotated.
- `scan-for-secrets scan` reads the current folder: run it before you commit, publish or hand the folder over. `critical` reads your dotfiles, `~/bin`, `~/repos`, the tool config folders and the AI session stores; a weekly job runs it, and its findings show on Jobs, under Reports. `mask` lists where your own key values sit in transcripts and logs.
- The pre-push leak guard refuses a commit that names a private host, address, path or account id, and a review blocks on a leaked secret.

What an agent can still read:

- Every key the shell cache loads: an agent's shell is your shell.
- The dev provision password. A command reads the mailed code, so an agent can start an owner session in a dev account: there the code is no second factor.
- The admin AWS login stays its own profile; the agent runtime's deny rules, not the store, keep an agent off it.

## Builder sandbox

An unattended builder is an AI agent that writes code while you are away. `sd.builder_sandbox` puts its shell commands in Claude Code's sandbox. It is off by default. `sd_install.py --repo` offers it once on macOS; change it later in the dashboard, under Settings, This machine, or with `sd config set sd.builder_sandbox on|off`. A change applies to each builder started after it, a build's next fix round too; a running builder keeps what it started with. It needs Claude Code 2.1.341 or later, the first version that hides the keys below. Your own sessions, the supervisor, its gate and the lane never run in it.

- A command can write in the project, its shared `.git` folder and the temporary folders. It can also write sd's own records: the workflow database, the gate slots and the `sd.tmp_disk` RAM disk.
- Blocked: every other write, your SSH and AWS keys, and `gh`, whose sign-in file it cannot read. A bare `mktemp` on macOS fails too; one that uses `$TMPDIR` works. A network host is blocked until the builder names it for a command and the permission check allows it.
- pip and uv work there with a cache of the build's own, which goes when the builder ends; your own caches stay closed to it. Both check certificates against the public roots they ship with, as the sandbox blocks the macOS check, so a package index behind a private certificate authority fails.
- On macOS a command can open network ports and connect to any port on this machine, because tests start servers on `127.0.0.1`. So it can also reach your other local services, such as the dashboard or a local model. Claude Code has no narrower setting.
- On macOS another machine on your network can also reach a server that a command starts on all addresses (`0.0.0.0`): the sandbox does not block incoming connections, though a firewall can. A server on `127.0.0.1` answers this machine only.
- Your other files stay readable. Name the shell file that exports your keys, such as `sd config set sd.secrets_file ~/.config/example/keys.sh`, and its commands cannot read that one either.
- The builder lists what was blocked in its report, a note on the item. Look for `Operation not permitted`, or `deny network-outbound` and a host.
- To allow one more path, add it to `sandbox.filesystem.allowWrite` in `~/.claude/settings.json`; Claude Code joins that list with the builder's. A host goes in `sandbox.network.allowedDomains`. Neither turns the sandbox on for your own sessions.
- To exempt one repository, such as a game whose Unity tests need paths the sandbox blocks, name its checkout: `sd config set sd.builder_sandbox_exempt ~/repos/example-game`, or the field under the switch in Settings. Commas separate more than one. Its builders then run with no sandbox; every other repository's stay in it. `sd config unset sd.builder_sandbox_exempt` ends every exemption.
- A sandbox that cannot start stops the build: the item is blocked, and the reason says `sandbox required but unavailable`. A setting that does not read stops it too.
- The limit: only shell commands run in it. Claude's Read, Edit and Write tools, hooks and MCP servers run outside it and follow the permission rules. Anthropic says the sandbox is not a security boundary: it catches mistakes and does not stop a determined attacker.

## Available controls

`sd task` and the dashboard create and update ordinary tasks directly in the
database, without a Git checkout, PRD or GitHub issue. `sd today` and `sd store
items` use the same queries as Today and Tasks. Completion of an ordinary
task is independent of code delivery. `sd task status ID done --delivered-by`
verifies delivery evidence; `sd task cancel --reason` records a cancellation
of a task or followup without waiting for another merge, and
`sd work cancel --reason` does the same for a writing piece.

Writing uses shared stage and review-evidence checks through `sd writing` and
the Writing page. After the verified one-time cutover, stages, parking and
publication metadata belong to the database; drafts and research stay in Git.
The supported operational controls inspect existing launchd jobs and database
builds. Running an arbitrary agent command or terminating an unowned
process is not a dashboard action.

The automation policies below describe the intended development loop. They do
not mean an autonomous queue runner, send box, one-click revert, or repository
settings editor is installed. Consult the current command help and dashboard
controls for executable operations.

## Defaults

These run without being asked.

- A checkout whose `repo.managed` is no gets no pack gate, receipt or lane.
  `sd-ship`, `sd-check --record-receipt` and `sd-ship lane enqueue` refuse there.
  A plain `sd-check` runs there: a local run, with no receipt and no `sd/local-gate` status.
  `sd-status` reads there too: it writes nothing.
  `sd-ship prepare` and `merge` run there too: they read readiness from GitHub alone.
  Merge needs the policy's `merge_method`, an open approved PR at `--expected-head`, checks SUCCESS and CLEAN.
  `sd-review` runs there, review only: it reads a diff, and its gate check does not run.
  The refusal names the remedy: `sd fleet standard` in that checkout, which sets managed last.
  The Build and auto-pickup still take a task there, with a GitHub remote.
  Its run reviews, runs the repository's own checks, pushes the branch and opens a draft pull request.
  No lane, merge or pack file reaches the repository; the owners merge, and the merge closes the task.
  A checkout with no row proceeds; only a row marked unmanaged refuses.
- `sd-status` reports. It never writes.
- An item reference a person reads names its repository: `widget sd:5103`, or `fleet sd:5103` for an item in none.
  A table with a Repo column may keep its ID cell bare; trailers, `--ref` keys, `--json` and refusals keep the bare `sd:<n>`.
- `sd-review --scope branch --challenge` runs on the machine before a push.
  Blocking findings are fixed or recorded before the branch leaves.
  Under `repo.ci = local`, see Gate first, then review the same head under [Parallel work](current-architecture.md#parallel-work).
- The required check runs on the exact head: `sd/local-gate` under `repo.ci = local`, CI otherwise.
  A row that declares its ci `github` (`sd db repo ci PATH github`) or `jenkins` skips the local gate at `sd-ship prepare` and `sd-ship review`, `--no-item` too, and says so; `sd-review --challenge` alone still runs it.
  The skip is an opt-in: a row with no ci reads `github` in `sd db repo list` and still runs the gate.
  It records the check as `skipped`, never `pass`, and counts only while the row still declares that ci.
  Preserve review, ownership, protection, and authorization gates.
- `sd-ship` commits enumerated paths, pushes, opens the pull request, waits
  for CI once in the background, merges with an explicit title and body
  whose trailer names the item, and runs `git fetch -p`. The repository
  setting `delete_branch_on_merge` removes
  the remote branch.
  After each confirmed in-scope merge, follow `skills/sd-ship/references/post-merge-closeout.md`.
- Expected branch protection requires pull requests, current CI, and up-to-date branches, with no required approvals.
  Configure it deliberately in GitHub; installation does not grant a protection exception.
  `sd-status` reports gaps; executable merge stops when required protection is absent.
  Protection is read from both of GitHub's mechanisms: the classic object first, and when that is absent, the branch's active rulesets.
  A ruleset with a `pull_request` or `required_status_checks` rule is the protection, held to the same guards; one that only forbids deletion or force-push is not.
  One accepted gap changes that gate: an `unprotected` entry in the repo row's `status` declaration, read at merge time.
  Under it, `sd-ship merge` requires every check run, every status, and a `pull_request` run of every workflow at the head to pass.
  The receipt records `declared_gap: unprotected`. Any other gap, and a `.github/sd-status.json` file, do not change the gate.
- `make check` runs `sd-docs-lint` against the checkout's own `docs/work/`, `docs/spec/` and `docs/decisions/`.
  `sd-ship` runs it again at delivery time. A consumer that wants the gate
  checks the pack out in its own workflow and runs `<pack>/bin/sd-docs-lint`
  from there; the machine-scope installer puts no `bin/` in a consumer,
  and nothing runs the lint there otherwise. A runner has no database, so
  rule 2 reads statuses from git there, with full history, and checks
  fewer items than the machine with the rows; each run prints which source
  it read. `make check` passes `--no-history`: rule 2 then fetches nothing
  and reads no `git log`, and an item only git could answer reads `unknown`.
  The delivery question stays with the lint `sd-ship` runs.
- A commit to the pack, the system repository or the writing repository names
  what needed it: `Needed-by: <item id>` or `Needed-by: cost | efficiency |
  visibility`. `sd-ship` warns when the trailer is missing and ships anyway.

## Opt-in

These run only when asked by name.

- A work item is a row: `sd task add`. Its status, notes and progress live on the row.
  Write `docs/work/<date>-<slug>/design.md` only for a change that moves state in steps.
  The design names its row with `item: sd:<n>`; there is no `prd.md` or `implement.md` to write.
  An older item keeps its `prd.md`; an active one carries no `status:` line,
  and `sd-docs-lint` fails one that does. Every checkout reads status from the
  item's row. A checkout or CI runner with no database asks git whether the
  item is delivered, by the merge trailers, and nothing else.
  `ready_to_send` marks a finished artifact waiting on you.
- Update `docs/spec/` on the same branch when a change alters behaviour it documents.
- A review pass beyond the table below. Ask for it by name; the item records
  that you did.
- `sd-handoff`. Write a packet when you stop mid-task. Followups, decisions and
  open questions are already on the item; the packet carries only what is not.

## No-CI mode

A repository whose `repo.ci` row says `local` runs no GitHub Actions.
`github` is the default. Every reader treats a missing column, row or library as `github`.

`sd fleet standard`, run from a checkout, brings that repository to the whole managed standard.
That covers the sd db row, GitHub merge and protection settings, Actions as `sd ci local` sets them, and the untracked fleet files.
It previews an unmanaged row too, and sets `managed` and `runner_merge` last, after every other step held.
It writes no ruleset, never turns Dependabot alerts on (off is a kept choice), and changes no GitHub setting outside `sd.fleet_owners`.
A checkout that tracks a `Jenkinsfile`, or a policy that declares jenkins checks, keeps its `ci`.
There it requires no `sd/local-gate`, leaves the workflows on, and stamps for the `ci` the row keeps: no merge posts that status.
It writes no check: with `ci` local, `sd-ship prepare` refuses, before any review, a repository where `sd-check` finds nothing to run.
Commit a Makefile with a `check` target first.
Its dry run also names the reviewers that would read the repository's diff and what allows them, as `sd-review --explain` answers.

Switch a repository with `sd ci local`, run from its checkout.
It is a dry run; `--apply` makes the changes, and a second run finds none.
It refuses a repository the sd database does not mark managed (`repo.managed = no`).
It needs `admin` on the repository and makes three changes, each only where it does not hold yet:

- It sets `repo.ci` to `local`, as `bin/sd db repo ci <path> local` does.
- It makes `sd/local-gate` the one required status check, `strict` on, in whichever mechanism the default branch uses.
  Classic protection has its required checks replaced.
  A repository ruleset keeps every other rule; only its status-check rule changes, or is added.
  The dropped contexts are named: their workflows no longer run, and a required context that never reports blocks every merge.
  A branch protected classically with no required checks refuses; add the check in the branch settings.
  A required check it cannot rewrite stops the run before any write: an organization ruleset's, or another protected branch's.
- A private repository has Actions disabled outright.
  A public one keeps Actions on for its dynamic workflows (CodeQL, Dependabot, Copilot).
  Each workflow its files declare is disabled.

After the switch:

- `sd-ship merge` checks the reviewed head out into a clean, detached `git worktree`.
  It runs `sd-check` there, not in your checkout, and removes the worktree after.
- The child drops `PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, `CONDA_PREFIX` and `PATH` entries inside your checkout.
  It also drops any `PATH` entry whose parent holds `pyvenv.cfg`: a virtualenv's `bin`, wherever it lives.
- A Rust repository (any tracked `Cargo.toml`) builds into a warm folder the gate owns, not the worktree's `target/`.
  Each repository keeps one per gate slot, at least two, under `${XDG_CACHE_HOME:-~/.cache}/sd/gate/`, one gate at a time in each; `CARGO_TARGET_DIR` names it.
  A warm run gets `CARGO_INCREMENTAL=0`. When every one is held, the run builds cold in its worktree.
  Your own `CARGO_TARGET_DIR` never reaches the check.
  `SD_GATE_CARGO_TARGETS` sets the count, `0` switches the cache off, and `SD_GATE_CACHE_DIR` moves it.
  Cargo prunes nothing there, so the gate bounds the cache at `sd.gate_cache_gb`.
  Past it, the gate removes the least recently used free folders, its own last, and names each on stderr.
- This is a self-hosted runner, not a hermetic build.
  The gate guarantees a clean tree at the exact head, a scrubbed Python environment and no virtualenv on `PATH`.
  The rest of `PATH` and the system tools are this machine's image.
  The repository's own `check` entrypoint owns a hermetic environment if it needs one.
- It posts the result to that exact commit as the `sd/local-gate` status, `success` or `failure`.
  It refuses to post for any commit other than the one the worktree held.
- The description carries `inputs <digest>` as provenance: the head, the copied `CLAUDE.local.md` and the pack's `bin/` files.
  A repository whose `gate_reuse` declaration adds `"pack": "sd-check"` declares that its check runs no other pack command.
  Its inputs then hash only what `sd-check` and the gate's `sd_gate_run` import, so a pack landing elsewhere voids no receipt.
- Every merge attempt posts a fresh status. `sd-ship prepare` runs this same gate, through `sd-review --gate-check`.
  Prepare's pass leaves a receipt; the merge gate at the same head and binding, within 30 minutes, reads it instead of running `sd-check` again.
  The status then says `(reused)`. The merge gate never writes a receipt.
  Prepare reads one too: a pass that `sd gate check` or an earlier prepare left at the same head and binding.
  A repository whose row carries a `gate_reuse` declaration keys receipts by tree and merge base instead of head, for 6 hours.
  The merge base binds by its tree, not its commit.
  The pack's own declaration adds `"tool": "tree"`: its gate runs the gated tree's own `bin/sd-check` and binds that tree, not the checkout's `bin/`.
  A pack landing between a builder's gate and the lane's prepare then keeps the pack item's receipt.
  The field counts only when the running pack belongs to the gated repository; any other repository's gate keeps the checkout binding.
  A pass whose binding moved during the run leaves no receipt, and the result's `receipt_skipped` names what moved.
  Inputs outside the repository are not bound; `lib/sd_pack/sd_gate_receipts.py` names the binding and this trust boundary.
- Given the base branch, the gate passes `sd-check --base`: a repository's declared docs-only scope applies.
- `sd-ship merge --watch` starts no remote watch: no remote check is coming, and the gate runs to completion in the merge.
- The merge then requires that status as `success` at the head, posted by the authenticated account.
  Missing, failed, pending, naming another commit, or from another account: each refuses.
- Under a declared gap, the status replaces the `pull_request` workflow runs `every_check` asks for.
  Under protection, the status is required beside the protection's own contexts.
- Protection for such a repository should require `sd/local-gate`; `sd ci local` sets that.
  A merge path of the repository's own (a Dependabot merge, a script that merges) gets no status from `sd-ship merge`.
  Have it run `sd gate post --head SHA` first, or its required check never reports.
  `--slot-timeout SECONDS` bounds its wait for a gate slot (whole seconds, 1 to 14400): past it the verb exits 75, as `sd gate run --max-wait` does, and posts no status.
  A precheck runs before the wait, so it may have run and passed by then; no other check ran.
  A slot once held is never taken back, so a running check ends on its own; with no flag the wait ends after 14400 seconds and the gate posts `failure`.
  After a switch, grep the repository for such automation, such as a script that polls check runs.
  `sd-status` reports it as the one produced context, so a required workflow context shows as not produced.
- Under a declared gap, a head that already carries a failed check run still refuses: a workflow that ran before the switch, or a billing-blocked one.
  GitHub reports the pull request `unstable`, not `clean`, and `every_check` requires every check run to pass.
  Under protection, `unstable` merges: only the required checks and the local gate are read.
  Push a fresh commit to the branch; an empty one will do. Nothing runs on it but the local gate.
- `sd fleet stamp` and `sd-review setup-github` lay no workflow and say why.
  Absence is not drift: `setup-github --check` prints `absent` and exits 0.
  A tracked route workflow never runs; `--check` names it `REMOVE`, and the stamp names it too.
  Remove it with `sd-review setup-github --remove`, which also lifts its Dependabot guard; `--dry-run` previews.
- Routing needs no workflow. `sd-ship prepare` routes in its local review pass and records the plan in the receipt.
  The route workflow only printed that plan to a job summary; nothing reads it.

## Modes

`CLAUDE.local.md` carries one `mode:` line per repository. The installer writes
the block; the file is untracked by construction.

- `full`: planning artifacts go to `docs/work/` in the repository; everything above ships; merge only with `runner_merge: auto` on the row.
- `minimal`: planning artifacts go nowhere, by convention only; nothing enforces it; the small-change path only ships.
- `guest`: planning artifacts go nowhere in the repository; both checks below refuse them; the small-change path ships, to pull-request-ready; no posts, no labels.

`minimal` holds no work items by agreement, not by a check.
`sd-docs-lint` skips its `docs/work` rules there: a local folder and the pages that name it are not linted.
`sd_lib.guest_artifact_refusal` and `sd-ship`'s push check refuse
`docs/work/`, `docs/spec/` and `docs/decisions/` in `guest` only, so a
`minimal` repository can commit and push them unrefused. `sd-ship` also adds
the `Work: sd:<id>` line in `minimal`, as it does in `full`. Only `guest`
refuses the review routing lane (R10-D5): `minimal` is written by hand and
never detected, so it names the operator's own quiet repository, and may
install the lane.

Access decides where artifacts go, whichever namespace holds the
repository. Without a `mode:` line, the pack asks three questions of the
remote: can you administer it, is it not a fork, can anyone else push. Admin,
not a fork, nobody else: `full`, in your namespace or an organisation's.
Anything else, including no answer: `guest`. A root with no remote, or
no git at all, is `full`; there is no one to expose anything to. The
no-git case is decided on its own rather than falling into whichever
exception branch the remote lookup raises. The questions are asked
again before every artifact write and every push, and a `no` makes the
run `guest` whatever the line says: a `mode: full` you wrote is a ceiling,
never a floor: detection lowers it and never raises it, so a repository
that gains a collaborator stops
receiving your planning artifacts before the next push, not after the
next merge. The push check reads what the push adds over `origin/<base>`
and refuses a guest push that carries planning paths, to an upstream or to
your own fork alike; no fork integration branch exists. A lowered run leaves a note on the
item saying which answer lowered it, once per item and remote however many
runs it takes, and `sd-status` names the planning artifacts the shared tree
was already carrying, which are yours to move. Mode never decides merging.
`runner_merge: auto` is a per-repository policy you set once with
`bin/sd db repo runner-merge <path> auto`, off by default, and nothing derives it.
Every merge asks the same three questions again, one function for both gates.
Two of the three answers are final: a repository you do not administer, and a
fork, are refusals no setting reaches, and so is a question the remote could
not answer at all. The third -- "nobody else may push" -- is the one the row
speaks for, because co-ownership is exactly what you decided about when you
set the row. `auto` answers it and a merge proceeds; `manual`, no row, or a
database that cannot be read suspends it with the reason shown. A merge the
row let through says so on its receipt, naming the repository, the setting and
who else may push, so an ownership merge and a row-authorized one are not one
sentence.

## Standing authorization

Core settings use `sd config get|set|unset|list` and the existing atomic machine configuration writer.
The file is `~/.config/sd-ai-command-pack/config.json`, honoring `XDG_CONFIG_HOME`.
These keys serve every machine and live in the workflow database as `setting` rows: `sd.fleet_owners`, `sd.copilot_review`, `sd.review_tool_changes`, `sd.hub_name`, `sd.status_companions`, `sd.ticket_guard`, `sd.run_limit`, `sd.preview` and the `sd.notion_*` publish ids.
Every plugin key (`acme.*`, for a plugin with the prefix `acme`) is a `setting` row too.
`sd config set` and `unset` write the row; with a database the row alone answers, the file's line for that key is not read, and `get` names it on stderr.
A machine with no database and no `hub.json` keeps them in the file. A database that cannot be read is an error, never the file's value.
`sd config list sd --json` gives each key's `source`: `database`, `file` or `default`.
Merge permission is one setting, `repo.runner_merge`: a column on the repository row in the workflow database, not an `sd` key.
Set it with `bin/sd db repo runner-merge <path> auto|manual`; `bin/sd db repo list` shows it as each row's last field.
`auto` lets the runner and the assistant merge active, in-scope work without asking, only through `sd-ship prepare` then `sd-ship merge`.
No value permits a merge that skips the review lane, such as a raw `gh pr merge` or a web squash; a refusal from `sd-ship` is a stop.
`manual`, no row, or an unreadable database means ask the operator first. An explicit instruction to wait wins.
`sd.assistant_merge` is retired: `repo.runner_merge` is the assistant's setting too.

The reserved `sd` namespace declares these settings:

- `sd.external_reviews`: `configured` permits private code and scoped review context to eligible configured providers.
  It includes future registry entries; registry configuration chooses capability, while this explicit operator grant authorizes transmission.
  `deny` vetoes all local allowances. Absence supplies no standing grant.
- `sd.review_tool_changes`: `keep`, the default, keeps a review and its rebuttals across a change to the
  review tools alone; a policy change still re-reviews. `strict`, or a value that does not read,
  voids rebuttals on a tool change and re-reviews, unless the review replay finds the reviewers
  would be asked the same. Settings → Fleet sets it.
- `sd.copilot_review`: when `sd-ship` requests a Copilot review by itself. `deep` requests one on deep-tier changes only,
  `always` on every reviewing tier, `never` on none. Absence reads `deep`, so a repository with no
  review declaration gets Copilot on deep changes and on nothing else.
  A review declaration that names `copilot_review.automatic_deep` overrides `deep` and `always`; one that does not inherits.
  `never` wins over the declaration.
  `sd-review` reports the effective policy, its source and the repository's say under `remote_reviews.copilot`.
  `sd-ship` resolves the decision again at dispatch, from the setting as it stands then and the tiers the
  retained passes recorded, so a setting changed after the review takes effect without another review.
  `sd-ship prepare --copilot-review request|skip` overrides both for one prepare.
- `sd.gate_slots`: how many gates (`sd-check` runs, `sd gate run`, the pack's `make test`) may run at once on
  this machine; `0` is no cap. Absence reads a quarter of the cores. `SD_GATE_SLOTS` overrides it
  for one run. It grants nothing;
  see [Parallel work](current-architecture.md#parallel-work).
- `sd.gate_workers`: how many test workers one local run of the pack's tests starts, 1 to 99.
  Absence reads five eighths of the cores over the gate cap, rounded up: a worker's children load more than one core. `TEST_WORKERS` overrides it for one run.
  It grants nothing.
- `sd.tmp_disk`: the absolute path of a RAM disk the gate and the tests put their temp folders on, used only
  while it is mounted and holds its ready marker. Absence is off: the pack assumes no operator's volume. It grants nothing.
- `sd.review_slots`: how many reviews may run their reviewers at once on this machine; `0` is no cap.
  Absence reads 2. `SD_REVIEW_SLOTS` overrides it for one run. It grants nothing.
- `sd.bundle_max`: how many items one build bundle takes when this machine claims it, a mechanical item half
  of one. Absence reads 3. The claim fixes a build child's budget at 120 minutes per 3 slots it took, never
  less. It grants nothing.
- `sd.bundle_max_low`: how many items one build bundle takes while every member reads low risk:
  its area averaged 0.5 blocking build rounds per item or fewer over 30 days.
  Low items that name one file group into one bundle of at most three; past three, or on a migration
  (`build.MIGRATIONS`), a low item naming a file already in the bundle stops it, as does one naming a file a normal member changes; an area with no build history caps it at `sd.bundle_max`; an item naming `build.STATE_CODE`
  builds alone, whatever the cap. Absence reads 8. The claim notes on
  each item why it joined or was left out. It grants nothing. An item that names a `docs/work/<date>-<slug>/`
  design in its title or body adds a new mechanism: it builds alone, and its build reaches no review until
  the body or each design.md it names holds a failure table.
- `sd.build_model`: the model every build bundle this machine claims runs its builder on, as the builder's
  `--model` takes it (`opus`, `sonnet`, `fable` or a model id). Absence runs opus, and sonnet for an
  all-mechanical bundle. An all-mechanical bundle runs at medium effort, whatever the model, until its
  fix rounds escalate; every other builder call runs at high effort. It grants nothing.
- `sd.lane_parallel`: how many lanes run at once on this machine, 1 to 8, counting runners an earlier hosted
  run started, since a runner outlives the run that started it. Absence reads 5; the gate's slots and load limit still hold lanes back below it. It grants nothing.
- `sd.lane_train`: how many queued entries of one repository one lane run gates at once as a stack, and
  lands as one train pull request, 1 to 9; 1 gates and lands each entry alone. Absence reads 6. It grants nothing.
- `sd.machine_cap`: how many code-writing builders, drafts and interactive builders may run at once on this
  machine, 1 to 16. Absence reads 6; the load guard still holds builds back. It grants nothing.
- `sd.repo_cap`: how many build bundles may build at once in one repository when this machine claims them,
  1 to 6. Absence reads 1, the one-bundle-per-repository rule. It grants nothing.
- `sd.builder_sandbox`: `on` runs the shell commands of each unattended builder this machine starts in Claude
  Code's sandbox; see Builder sandbox. Absence reads `off`. It grants nothing.
- `sd.builder_sandbox_exempt`: the repositories, as comma-separated checkout paths, whose builders run without that
  sandbox while it is on; see Builder sandbox. Absence exempts none.
- `sd.secrets_file`: a file of secrets a sandboxed builder's shell commands may not read, such as the shell file
  that exports your keys. Absence names none. It grants nothing.
- `sd.auto`: what this machine does with no word from the operator, as a comma list of `threads`, `push`, `rule` and `enqueue`.
  `rule` lets a session take the option it recommends for a step that can be undone; `enqueue` lets a lead enqueue its build where `repo.runner_merge` is `auto`.
  `push` adds three messages to the hub's pushes, each sent once with the item's dashboard link: `<repo> sd:N landed` when a lane entry merges, `<repo> sd:N builder ended` when a lead ends a builder run, and `<repo> sd:N builder over budget` when an open run is silent past its budget and 30 minutes. A failure pushes with `push` unset too.
  Absence names none: sessions ask as before. A delete, a spend, a publish and an action that reaches another person always ask.
- `sd.overload_fallback`: `1` lets the hub build an overloaded satellite's fresh queued builds of a
  repository checked out there. Absence or `0` leaves them for the satellite. It grants nothing.
- `sd.gate_load_max`: the gate queue starts a gate only while load1 is below this; `0` is no load condition.
  Below 90% CPU busy, averaged over at least the last minute and over the last few seconds, load1 and load5 read busy times cores instead.
  Absence is no load condition. `SD_GATE_LOAD_MAX` overrides it for one run. It grants nothing.
- `sd.gate_check_seconds`: seconds one repository gate run may take, the merge gate's and `sd-review`'s check alike; unset is 7200, and a value past 9000 reads 9000, which the 180-minute lane-run job bounds.
- `sd.gate_settle_seconds`: seconds between two gate starts, and of low load1 while load5 is high; `0` is none.
  Absence reads 45. `SD_GATE_SETTLE_SECONDS` overrides it for one run. It grants nothing.
- `sd.fleet_owners`: comma-separated GitHub logins whose repositories `sd fleet stamp` treats as the operator's own.
  Absence reads the login `gh` is signed in as. It grants nothing.
- `sd.hub_name`: the hub's tailnet name, its MagicDNS name or bare machine name. A machine with its own database serves it
  on the tailnet and runs lanes from it only while its tailnet name matches; `bin/sd db fence` answers.
  Absence is no fence. It grants nothing; docs/sd-db.md has the answers and callers.
- `sd.status_companions`: the repositories `sd-status` lists beside the one it runs in, labelled by repository,
  as `<repo>=<other>[,<other>]` with `;` between repositories, each spelled as `bin/sd db repo list` names it.
  Absence lists none. A machine with no database refuses `set`. It grants nothing.
  Settings → Fleet sets it with a picker: pick a repository, then tick the repositories to list beside it. A tick saves
  at once and changes that repository's line alone; ticking B under A does not list A beside B. A repository the value
  names and the registry does not hold stays, marked not registered. Unticking the last companion of all is refused, as
  the key takes a value: `sd config unset --shared sd.status_companions` unsets it.
- `sd.jira_recent_days`: the days `sd-status` looks back for Jira rows; it lists the assigned or filed rows Jira
  updated inside them and counts the rest. A whole number from 1; absence reads 30. It grants nothing.
- `sd.gate_cache_gb`: the most gigabytes the local gate's warm Rust build folders may hold; `0` is no bound.
  Absence reads 40. `SD_GATE_CACHE_GB` overrides it for one run. It grants nothing.
- `sd.lane_root`: the folder that holds each repository's `sd-ship lane` logs and runner lock, as `<root>/<repository>/lane/`.
  The queue is in the hub database; a `queue/queue.json` an earlier version left there is imported once and kept as `queue.json.imported-<stamp>`.
  Absence reads `$XDG_STATE_HOME/sd/lanes`. `SD_LANE_ROOT` overrides it. It grants nothing.
- `sd.bulk_storage_root`: the folder for large uncommitted data, as `<root>/<repository>/`; see
  [Parallel work](current-architecture.md#parallel-work). A bare `sd db backup` writes under `<root>/sd-workflow/backups`,
  and Machines' Disk area sizes the folder on the machine that names it.
  Absence is no bulk root: an ended build's logs then stay in `$XDG_STATE_HOME/sd/builds`. It grants nothing.
- `sd.privacy_patterns`: the privacy-pattern file `sd-docs-lint --pr-body` checks a pull request body against, one
  extended regular expression per line. Absence reads `privacy-patterns` in `$SYSTEM_TOOLS_CONFIG`, else in
  `${XDG_CONFIG_HOME:-~/.config}/system`. A missing file, or one with no pattern, fails, so no body publishes unscanned;
  `python3 bin/sd_install.py --repo` starts it with the home directory; the operator adds the rest. It grants nothing.
- `sd.notion_private_folder` and `sd.notion_team_folder`: the Notion page id, or page URL, of the folder a `notion=` mirror goes to;
  `notion=dict(team=True)` takes the team one. `sd.notion_experiments` and `sd.notion_experiment_tasks`: the data source ids
  `sd-research-kit project` writes item rows to. While the database holds no row for one, its old variable answers
  (`SD_NOTION_PRIVATE_FOLDER`, `SD_NOTION_TEAM_FOLDER`, `SD_NOTION_EXPERIMENTS`, `SD_NOTION_EXPERIMENT_TASKS`).
  A machine with no database refuses `set`. They grant nothing.
- `sd.ticket_guard`: `on` refuses a take of an item whose open ticket another person holds, as the last sync
  read it: a move to in progress, a Build and a teammate start. The hourly sync then moves no such Jira ticket, and
  assigns to you the GitHub issue of an item in progress in a `file` repository. A row every machine reads; absence is off.
  A machine with no database refuses `set`. It grants nothing; docs/sd-db-reference.md § Ticket guard has the cases.
- `sd.run_limit`: how many builder runs may start in any 24 hours on all machines together, 1 to 9999.
  Each build run, its retry, each draft and each teammate run counts from its start; a Fix session writes no run and does not, nor does a run cancelled before it starts.
  At the limit a queued build or a retry waits and starts by itself once the window has room, auto-pickup queues nothing,
  a new teammate run is refused, and a running builder finishes. The Queue names the limit as the reason.
  The window is fixed at 24 hours. A row every machine reads; absence is no limit, and a value that does not read starts nothing.
  A machine with no database refuses `set`. It grants nothing.
- `sd.preview`: the preview items whose unfinished work is on for everyone, as item ids, comma-separated, such as
  `15925,16000`. `SD_PREVIEW` adds ids for one process and removes none. Absence names none. A dashboard page
  whose `Page.preview` is one of them registers when the server starts. The item page's Preview panel adds and
  removes one id. A server that starts with `SD_PREVIEW` set is
  a preview: a strip names the items and the data, live data is read-only, and a copy takes row edits alone.
  A row every machine reads; a row that does not read is unknown, never off. It grants nothing.

Installation supplies no grant. A new operator must state their own policy; never copy another user's personal permission.
These settings start no background work, enable no runner policy, and bypass no ownership, review, CI, or protection gate.
Review depth, author exclusions, spending limits, and the review table's automatic pass caps remain unchanged.
The upstream pull-request exception in `AGENTS.md` still requires permission for that specific PR.

Review resolution is ordered: machine deny; present local restriction; configured standing policy; otherwise refusal.
A local named list restricts recipients. An explicit empty list denies all; malformed local consent refuses.
An absent local key inherits standing policy. `--explain` and review receipts identify the authorization source.
Linked worktrees share the main checkout's local block; installer output and review receipts name that canonical path.
Unreadable existing configuration paths refuse, including directories and dangling links.
Ship receipts bind the external-review policy source and value; changing it invalidates the recorded review.
Unrelated machine settings do not invalidate reviews.

## Overrides

The `CLAUDE.local.md` block carries these keys, and the pack reads no others.

- `mode: full | minimal | guest`
- `check: <the command that verifies this repo>`
- `test: <optional, when the repo spells its tests separately>`
- `lint: <optional, same>`
- `reviewers: <entry@recipient pairs that may receive this repository's diff, e.g. claude@claude+3f9a1c2e, baseten@inference.baseten.co>`
- `guest_allow: docs/decisions   (optional; the only tree a guest repository can take out of the refusal)`

`check`, `test` and `lint` run in that order and are optional; one combined command can use `check` alone.
`reviewers` restricts the effective authorization described above. Each local entry binds its destination:
a URL host, or an executable with a fingerprint of its command and declared environment names.
A changed destination or fingerprint needs a changed local allowance. Standing `configured` policy follows the current registry instead.
Transport restrictions and the operator's responsibility for tool configuration remain unchanged.

The installer preserves an existing answer, including empty denial. Malformed existing blocks and unknown answers refuse without rewriting consent.
Without local consent it inherits an explicit machine policy, or offers enabled recipients with no default grant.
An explicit empty answer writes a durable empty restriction. Earlier installers erased some empty answers;
missing historical keys cannot distinguish those answers from repositories never configured. Inspect them before granting standing policy.

Everything under Opt-in above is asked for by name, in the moment, rather
than switched on in a file. Naming it is already the whole cost, and a key that
turns a lane on permanently is a default in disguise: it stops being a decision
you make about this change and becomes one you made about this repository,
months ago, for reasons the file does not record.
