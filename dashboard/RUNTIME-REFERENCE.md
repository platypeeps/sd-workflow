# Dashboard runtime reference

The [runtime guide](RUNTIME.md) covers installing and running the dashboard;
this page holds the rest, each part once.

## Icons

Every page links the dashboard's icons from `sd_dashboard/static/`
(`caching.ICONS`, pack sd:6322): `icon.svg` for the tab, `icon-32.png` for a
browser without SVG icons, `favicon.ico` at `/favicon.ico`, and the opaque
180 px `apple-touch-icon.png` for Add to Home Screen. The policy refuses a
data: icon, so a page with a warning count swaps the tab's mark for
`icon-warning.svg`; the title carries the count. The PNGs and the ICO are
renders of `icon.svg`; after an edit, render them again with `rsvg-convert`
(`-w 32` for `icon-32.png`) and Pillow (`favicon.ico` at 16, 32 and 48 px).
The home-screen icon is full bleed, since iOS masks its corners: render it
at `-w 180` with `viewBox="-1.1 -2.3 35 35"` and the tile `<rect>` swapped
for one paper fill over that box (no border, no rounding), which leaves 15%
or more clear on each side; save it as RGB.

## Private front door

The runtime can also install a private route for the server's authenticated
front door. Keep this configuration in a separate file such as
`~/.config/sd/dashboard-private.json`; retaining the original local-only
configuration lets the old LaunchAgent use it during rollback.

A private configuration explicitly pairs `origin` with `operator_login`, for
example `https://YOUR-NODE.YOUR-TAILNET.ts.net:8443` and the node owner's exact
Tailscale login, plus the backend `port`. Preflight verifies the current node,
owner, HTTPS listener, exact loopback proxy, and absence of Funnel on that
authority. It refuses another service already occupying 8443. The installer
adds only that route when missing; it never changes the existing 443 service,
resets Serve, or enables Funnel. If unrelated Serve configuration changes
during installation, it refuses the replacement. Rollback removes only a route
this attempt added, and preserves a route edited concurrently for manual review.
Disabling the mount repeats the original `--bg --https=8443 --set-path=/`
flags, as required by the [Tailscale Serve CLI](https://tailscale.com/docs/reference/tailscale-cli/serve#disable-tailscale-serve).
A timed-out creation is checked against current Serve state before cleanup.
Removal must be observed, and unrelated Serve configuration must remain intact;
an accepted CLI command alone does not prove rollback succeeded.

Before replacing or rolling back a LaunchAgent, the installer checks its exact
plist bytes and the loaded command identity. A concurrent operator change is
preserved and reported for manual recovery, together with the backup path.
After requesting shutdown, it waits for launchd to confirm removal before replacing
or restoring the plist. Each wait has a ten-second deadline and rechecks ownership.
An unresolved shutdown preserves the files and reports manual recovery.
The associated route is also retained when service ownership is uncertain.
These checks do not make changes to launchd, files, and Serve one atomic
transaction; avoid concurrent runtime reconfiguration during the rollout.

The backend binds loopback. A private route requires server-side validation of
the proxy identity, configured operator, request origin, session, and CSRF token;
creating the route by itself does not provide authenticated workflow access.

## Direct Tailscale IP access

To avoid browser DNS resolution, add `ip_origin` to a private configuration:

```json
{"origin":"https://YOUR-NODE.YOUR-TAILNET.ts.net:8443","operator_login":"YOUR-LOGIN","port":8767,"ip_origin":"http://YOUR-TAILSCALE-IP:8768"}
```

Replace `YOUR-TAILSCALE-IP` with this node's IPv4 address from `tailscale ip -4`.
The address must belong to the running node and fall within `100.64.0.0/10`.
Use the same preflight and fingerprinted installation commands shown above.
The existing loopback backend and HTTPS route remain available.
The additional HTTP listener binds only the specified Tailscale IP on port 8768.
It does not create a Serve route or expose a LAN listener.

Each request resolves its TCP peer through `tailscale whois --json --proto=tcp`.
Only the configured operator can access the dashboard.
Tagged devices, forwarded identity headers, and unavailable identity evidence are refused.
The peer rules live in `sd_db.tailnet`, which `sd db serve` shares; the installed library must carry that module.
The current node address and absence of a conflicting Serve listener are checked on each remote request.
Session expiry, operator and origin binding, CSRF, HttpOnly, and SameSite remain enforced.
The IP origin uses HTTP, so its cookie omits the browser's Secure attribute.
Network traffic still travels over the encrypted Tailscale connection.
See [Tailscale server guidance](https://tailscale.com/docs/servers).

The health check reports `ip_origin` only while its listener thread is running.
The installer requires that confirmation before accepting the replacement.
Then open the literal IP URL from a connected Tailscale device.
Listener health does not establish browser reachability through the host's network policy.
Verify the selected `SD_DASHBOARD_PYTHON` interpreter; another Python installation can have different network access.
An alternative runtime must pass the dashboard suite before replacement.
This access option does not migrate the database or move the library.

## Workflow controls

Skills reads the installed pack receipt and its `skills/`, `contrib/` and
`skills/paths.json` files at runtime. Review, promotion, demotion and accepted proposals
queue isolated runner work. They never move files or create branches in the
operator checkout. Review proposals carry the source snapshot and the actual
reviewer's identity. The reviewer never shares a vendor with any of the latest authors.

The dashboard queues one kind of run: Build on Tasks posts
`/api/tasks/build`, which sets a planning item ready and queues one build
for each item in one transaction (pack sd:15858), then kickstarts the
`build-dispatch` job. Queue's Builds panel queues a blocked or cancelled
bundle again at `/api/queue/builds/retry`: Retry, or Send to builder
, which first notes a finding on each item; the bundle keeps
its lead, so its builder resumes the same worktree. A row whose branch has
a pull request links it (Open PR), read from `sd-ship`'s receipt, not from
GitHub. A queued or running
build is cancelled through
`/api/builds/<id>/cancel`, the route `sd builds cancel` matches,
bound to the build's revision; Queue's Builds panel posts it.

Operations is gone, and its addresses answer 404.
[REFERENCE.md](REFERENCE.md#pages) names the pages that hold its areas.
`/api/usage` (`usage_screen.py`) and Metrics' month (`/api/metrics?month=`, pack sd:7524) read
`sd_db.usage.read` -- `reads.usage_month` under the registry's merged caps, so
a legacy row cap on a `start` bill is no cap there (sd:234 slice 12h) -- on the request's read-only
connection and write nothing; the orphan sweep that `sd db usage` runs is the verb's alone. Metrics'
Configure saves provider enabled flags and both role orders together, after the
complete proposal passes the author/reviewer guard. The machine and vault views reuse bounded
read-only collectors; research configuration is parsed as data, never executed.
The obsolete Obsidian Skill Proposals action is replaced by the Skills workflow.
Sync from GitHub on Contributions, Machines and Checkouts runs `sd_db.sync_shadow` for each tracker in a server thread (sd:2207, sd:2894, `shadow_run`).
A run has one 120-second deadline; a Jira request in flight may take 30 seconds more. Jira is asked only while its plugin is on.
A second start is refused while a run is live, or while another `sd shadow sync` holds the library's shadow-sync lock.
A satellite refuses a start: the lock sits beside the hub's database file.
The run calls `gh` with the LaunchAgent's environment; gh's keychain login under launchd is not yet verified.

Fix on Tasks, Jobs and Today (sd:3456, `fix_session.py`) is the built-in plugin
Sessions (sd:16358, `plugins/sessions/`): off, no page draws it, its addresses
answer 404 and nothing asks herdr. It runs
`local-herdr/herdr.sh launch` from this checkout: a new workspace in the
operator's herdr session, with claude given a builder prompt for a task or an
debug prompt for a report. It never starts a process of its own:
herdr.sh starts a down session as herdr's headless server,
and a 503 in herdr.sh's words means herdr is missing or that server did not
start.
`herdr` must be on the LaunchAgent's PATH (`/opt/homebrew/bin` is). A launch
that does not answer in 90 seconds is a 504 whose outcome is not known.
Today's Queue view (sd:3466, `active_sessions.py`) reads `herdr session list --json` and `herdr agent list` in that
session, 5 seconds each, only when a Fix note or a worktree could tie an agent to an open item.
A herdr that does not answer leaves Fix launches shown as not confirmed, never as ended.
Today's `/api/now` also reads Queue's document (sd:5921, `queue_screen.document`): each lane, `sd gate status` and
the `lane retry --help` probe, beside the fleet read. A lane read that fails is a dark Lane row, never an empty lane.

Run (sd:5886, `run_actions.py`): a button that once gave a line to copy posts `/api/actions/run` with an action name and ids.
`run_actions.ACTIONS` is the one registry: it checks each id against the server's own rows and runs a fixed argv, never a line from the page.
Show log and Print need an installed job; Show biggest and Show use the machine's storage folder or a mount; Inspect listener a port number; Read state a tile in the tile list.
Each run waits in the POST, bounded (30 s unless the action sets more), and answers 200 with its exit and the last 64 KiB of output, which Details shows.
A refusal is a 4xx and ran nothing; a run past its bound is a 504 whose outcome is not known. The command journal keeps each run's own exit.
Local writes use the same route: Capture idea makes the `sd store add` its line names in the server's process (`pack_call`), Write runs `repos.set_declaration` at the reading the page showed (409 when the row changed), and Post nudge runs `gh ... comment --body-file -` with the URL from the contribution row and the draft on stdin.
Pull on Repos runs `git pull --ff-only` in a registered checkout under the lane's runner lock; it checks again there that the checkout is not pinned or a linked worktree, is on its default branch and is clean.
Run and Adopt on Skills start claude in a new herdr workspace through `fix_session._launch`; the session is the operator's.
Watches: Refresh starts claude the same way, in the vault `OBSIDIAN_VAULT` names, on the market-watch routine's per-entity step for one active market row; Add watch makes `sd store add sdw.market` in process for a candidate row.
Refresh all on Watches is Run now on the `market-watch` job, `/api/jobs/market-watch/retry`, as Jobs runs a job.
Document Request and Research Run file through `/api/items`, as Capture does, and their Undo is `cancel-task`.
Three stay copy only, each with its reason in the UI: Publish posts outside, Kickstart would end its own request, and Schedule needs a launchd agent sd does not add.

Draft email on Tasks (sd:3463) is the mail plugin's `sd_mail_email_draft` (sd:13652); with no `mail` plugin registered the request is a 400 that says so. It runs `claude -p` on Sonnet with no tools and no MCP servers.
The item's title, description and notes go on stdin.
It loads the token on the same line with `claude_env.SHELL_ENV`, which sources `~/.config/shell/env.sh` and maps `CUSTOM_CLAUDE_CODE_OAUTH_TOKEN` to `CLAUDE_CODE_OAUTH_TOKEN`.
It finds claude on PATH, else at `~/.local/bin/claude`.
It saves the reply through workspace-mcp's `draft_gmail_message`, as `EMAIL_FROM` (`notes_screen.workspace`), with no recipient; no send tool is called.
The model has 120 seconds and the draft call 30. Every run that reaches the model adds a note to the item: the subject, draft id and Drafts link, or the failure.
A draft call with no answer is recorded as not known, never as no draft.

Chat in every page's right pane (sd:5294, `chat.py`) runs `claude_env.command`, the `claude -p` line with `--tools Read,Grep,Glob`.
`POST /api/chat` waits for the answer: the page, the scope, the selected row and its item go on stdin with the question.
The run's directory is the selected item's repo, else the pack checkout for scope `pack`, the one registered checkout a plugin's area names for that area's id, else this checkout; an item whose repo is not on disk gets no answer.
It also reads the pack's `docs/` (`--add-dir`), so a setup question is answered from the troubleshooting pages, with the page's site address.
It has 120 seconds, plus its own `perl` alarm 10 seconds later, so a run a restarted server left still ends. One run at a time: a second question is a 409.
It writes nothing: no write, shell or web tool, no settings files (`--restricted`) and no MCP servers.

Adversarial review (sd:5064, `adversarial.py`) runs `local-adversarial-gate/adversarial-gate.sh run` from this checkout on a task, a brief, a repository or a change.
`POST /api/adversarial` answers 202 with a run id at once; `GET /api/adversarial/<id>` reads `queued`, `running`, `done` or `failed` with the reason.
The model and effort come from the `adversarial.model` and `adversarial.effort` settings, read before the run writes any state, else `gpt-6-astra` at `high`; codex runs read-only, bounded at 1800 seconds.
One run at a time: the runner holds `~/.local/state/system/adversarial-gate/lock`, and a second request is a 409 naming the first.
Codex writes its result beside the run's state file, `runs/<id>.md`; nothing lands in the reviewed checkout.
A done run files, in one transaction in the server's database, review batches in queue `adversarial` (one Approve-or-Reject question per recommendation, one batch per repository) and a brief, `<day> - Adversarial review · <kind> <label> · <time>Z`, that names them.
An item's review adds a comment note naming the brief and the batches, or the failure; `codex` must be on the LaunchAgent's PATH.
A change review with `pr` reviews an open pull request of a registered repository: the shadow rows must hold it open, `git ls-remote origin` names its head, and a head the checkout lacks is refused with the fetch line, since nothing here fetches.
A `deep` review runs the gate's `deep`: headless `claude -p` on `lenses/deep.md` with only Read, Grep, Glob and Agent, at the `adversarial.deep.*` setting rows (sd:5109; `opus`, `max`, 90 minutes and 8 sub-agents by default), which the Settings page's Dashboard section writes.
Its lock is `deep-<checkout hash>.lock` beside the codex one, so one deep review runs per repository and a codex review may run beside it; the claude binary is `CLAUDE_BIN`, else `claude` on PATH, else `~/.local/bin/claude`.
A `source` review runs codex on one research ledger row; its runner fetches the row's link first, one GET bounded at 20 s and 2 MB, so a source review reaches the network from the server's process, and a failed fetch is written into the input as not known.
Jev ordering is off for these runs unless the server starts with `JEV_ADVERSARIAL_GATE` set: it would send finding text to a third party.

Regenerate on Machines > Overview (sd:5405, `upload_link.py`) signs a new shared upload link with `local-shared-upload/shared_upload.py`.
It reads `<config>/shared-upload/.env` and runs `aws configure export-credentials` for the signing profile, bounded at 30 seconds; `aws` must be on the LaunchAgent's PATH.
The link is the workflow database setting row `dashboard.shared_upload_link`; the request answers its expiry, and no log line holds the link.

Run sweep on Tasks under Realm Personal or Work: `POST /api/tasks/sweep {"realm"}` has the mail plugin's `sd_mail_sweep` (sd:13652) run its `sd_mail_realm_sweep.py run <realm>`, detached, from this folder, and answers 202 at once; without that plugin it is a 400, and Tasks names the plugin beside each realm.
Each realm holds its own lock, `~/.local/state/system/<realm>-sweep/lock`, so the two may run together, and a second start of one is a 409; the run keeps `last.json` and `runs/` there.
The start (`sd_dashboard/sweep.py`, `spawn`) adds `~/.local/bin` to the LaunchAgent's PATH, for `sd` and `claude`; the run's stdout and stderr go to `start.log` beside the lock.
A plugin page starts its own sweep through the same `spawn`, as an area's plugin does with its own checkout's `tools/sweep.py run` (sd:14967).
It reads its filters from the workflow database's `sweep.<realm>.*` settings (sd:5109, Settings edits them) and `google.accounts.<realm>.email` from that database or the pack's config.json; it files its brief with `sd reports brief add`, under this checkout.
Publishing (sd:5102, `publishing.py`, `publish_drain.py`) uses the research plugin's mirror queue and receipts; it adds no store. While the plugin is not registered, a tick is refused, a write queues nothing, and each says so.
Publish to and Publish now are the Publishing plugin's (`plugins/publish/`); off, neither is drawn and nothing is queued.
Publish to on Documents adds the contract's `drive=dict()` or `notion=dict()` key to a trusted `research.conf.py` entry, then runs the plugin's `sd-research-kit publish`.
Publish to on Briefs writes `fields.publish.<channel>` on the item and calls the pack's `enqueue_briefs`; each brief add queues it again.
Unticking either calls the pack's `enqueue_trash` first, then drops the key or field; the next drain moves that one copy to the trash.
A document has no Obsidian box: the vault copy is gone.
A request that carries `hold` is never drained (sd:16001): the row names it held with its reason, and Publish now sends the document's other request alone or refuses.
Publish now answers 202 with a run id; the run takes Adversarial review's shape under `~/.local/state/system/publish-drain/`, one at a time, bounded at 900 seconds.
It runs `claude -p` on Sonnet, `--restricted`, allowing Notion and Drive read and write tools, Edit on the queue, and Bash on `sd db repo channels` and `sd-research-kit delivered` only.
A drain holding a trash request also gets `notion-delete-pages` and `update_drive_file`; both trash recoverably.
A drain holding a Drive update, a Drive request that names its `file`, also gets `get_doc_as_markdown`, `update_drive_file`,
the kit's `highlight` and Write to `sd-<run id>-*` names at the top of the workspace-mcp attachments folder, to mark what
changed.
The outcome is read from the queue, not the model. claude is `CLAUDE_BIN`, else on PATH, else `~/.local/bin/claude`; it needs the MCP servers `notion` and `workspace-mcp`.
A realm place's Overview buttons (sd:6162, sd:6164, `place_tiles.py`) run the commands `<config>/project-dashboard/place-tiles.conf` names, through `sweep.spawn`: `POST /api/place/tiles {realm, tile, action}` names a line, never a command.
Each command is split with no shell and runs in its tile's folder; one lock per action, `~/.local/state/system/place-tiles/<realm>/<tile>/<action>/lock`, makes a second start a 409 while Stop still runs beside Start.
Its output goes to `start.log` there, and a wrapper writes `exit` when it ends; a command that needs a login PATH (npm through fnm) names `/bin/zsh -lc "..."` in its line.
Every tile also gets Update, `git pull --ff-only` in its folder, when the folder holds its own `.git` and the tile names no other host, and Refresh when it has Start, Stop and Update: `place_tiles.refresh`, in a fresh `python3 -I`, runs the tile's own Stop and Update, then starts Start through `run`, so a server runs under Start's lock, not Refresh's; a line labelled Update or Refresh replaces that one.
Refresh stops at the first step that fails: a non-zero Stop runs no Update unless Start's lock is free and the tile's link refuses, Start's lock still held `STOP_WAIT` seconds after Stop runs no Update, and a Stop or Update past `STEP_SECONDS` is ended with its children (exit 124).
A hosted tile's Refresh runs on its host and writes no row for Start, so the hub's Start button does not show that start; Refresh's hover says so.
A tile line that names another machine's `<host>` runs nothing here: its button writes the setting row `place_tiles.request.<host>.<realm>.<tile>.<action>`, and that host's `repo-sync.sh follow` runs the act line of its own place-tiles.conf (system `local-repo-sync/satellite_tiles.py`) and writes `place_tiles.result.<...>` back; the tile reads pending until then.
Add source (sd:5112, `source_intake.py`) on the research plugin's page writes ledger rows without a model and never writes the operator's checkout.
A dropped file is staged first, raw, through `POST /api/research/intake/file` (up to 200 MB, under `~/.local/state/system/source-intake/staged/`, a day at most); `POST /api/research/intake` then fetches origin, adds a worktree in `~/worktrees/` on `source-intake/<stamp>` at `origin/main`, appends one grade `U` row per source, commits as `Authored-with: script`, files an item with `--ref source-intake:<stamp>` and runs `sd-ship lane enqueue --deliver`.
A file over 5 MB goes under `sd.bulk_storage_root` as `<root>/<checkout>/sources/`, and its row links it there; a URL's title comes from the source review's bounded fetch, so the server reaches the network here too.
A failure before the item removes the worktree, its branch and any bulk copy; a failed enqueue keeps them and notes the item with the line that retries.

File GitHub issue and File Jira issue on Tasks (sd:5103, `issue_filing.py`) draft with `claude_env.CLAUDE`, a `claude -p` line: no tools, no MCP servers, 180 seconds.
`POST /api/items/<id>/file-issue` answers 202 with a run id; `GET /api/issue-runs/<id>` reads the draft; only `POST /api/issue-runs/<id>/confirm` with the previewed text's digest files.
One draft or filing at a time: the runner holds `~/.local/state/system/issue-filing/lock`. A draft that `local-leak-guard/leak-guard.sh scan` refuses, or that finds no `<config>/privacy-patterns`, is blocked.
GitHub files through `gh issue create`, on the LaunchAgent's PATH or at `/opt/homebrew/bin/gh`, signed in as the operator; Jira through `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`, read from the server's environment (`<config>/project-dashboard/.env` or exported), as the Sync from GitHub reads them.
Jira's two calls are the Jira plugin's (`plugins/jira/lib/sd_jira_filing.py`, sd:16365). While it is off, a Jira run neither starts, files nor is checked (409), and its record stays as it is; `POST /api/jira/project`, which sets a repository's Jira project, answers 404.
Only an answer that proves a refusal is recorded as not filed. After any other failure the run looks for its issue: `gh api` lists the repository's newest issues, or JQL by project and age. It links the issue if found, or records the run as not known.
`POST /api/issue-runs/<id>/check` looks again for a not-known run's issue and never files.

Completed scheduled jobs call `sd reports ingest` once with their run identity,
log offset, times and exit code. `--end` names the byte where that run's lines stop,
so a run filed late files no later run's lines. Existing job output, emails and notifications
continue. Every run records a heartbeat, the job's health. A report item exists
only for an event. A failed job or explicit `SD_REPORT_ATTENTION: reason` line
files a report with a followup. The same failure again, while that report is
open, adds to its repeat count instead. A failed job that proved its data
safe prints `SD_REPORT_ATTENTION: data safe, one step failed: <step>`, and
its report takes that line as its title; any other failure is titled
`data at risk`. Only a line after the run's own
`[<job>] <time> starting` line counts, so a carried lost run never grades
the next one; a run without exactly one such line is at risk. A clean run after a failed one writes
only its heartbeat, which says the job recovered; it files no report (pack
sd:3509). A quiet success writes the heartbeat and no report. Success
is still not a claim that no findings exist; a job states findings with the
marker. A replayed run identity writes nothing new. If database ingestion
fails, the job keeps its original exit code and names the source log, offset and
run identity for manual replay. No extra scheduler or notification is started.
