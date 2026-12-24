# The workflow database: one machine, hub, lane host and judgments

`bin/sd db` runs the workflow database's verbs from this checkout's `lib/`.
This page covers one machine; the [database reference](sd-db-reference.md) holds the rest, each part once.
The module docstrings under `lib/sd_db/` hold the detail.

## One machine

A single machine is its own hub.
`sd db init` creates its database at `~/.local/share/sd/sd.db`, and every `sd` command opens that file.
It needs no `serve`, no Tailscale and no `~/.config/sd/hub.json`.
Leave `sd.hub_name` and `repo.lane_host` unset: the fence then reads `off`, and every lane runs here.
`sd.overload_fallback` matters only with a satellite.
`python3 bin/sd_install.py --jobs on` starts the two launchd jobs that run builds and merges unattended; `--jobs off` removes them.
Each start reads `~/.config/shell/env.sh`: export `CUSTOM_CLAUDE_CODE_OAUTH_TOKEN` there to give the builders their Claude login.

Everything about a second machine is in the reference, from
[One hub, many satellites](sd-db-reference.md#one-hub-many-satellites-serve-and-hubjson) to [Refusals](sd-db-reference.md#refusals).

## Reference sections

- [One hub, many satellites: `serve` and `hub.json`](sd-db-reference.md#one-hub-many-satellites-serve-and-hubjson)
  - [`serve` on the hub](sd-db-reference.md#serve-on-the-hub)
  - [The fence: a returning old hub](sd-db-reference.md#the-fence-a-returning-old-hub)
  - [Peer identity on the tailnet](sd-db-reference.md#peer-identity-on-the-tailnet)
  - [`hub.json` on a satellite](sd-db-reference.md#hubjson-on-a-satellite)
  - [A satellite on another build](sd-db-reference.md#a-satellite-on-another-build)
  - [A lost `COMMIT`: `request_outcome`](sd-db-reference.md#a-lost-commit-request_outcome)
- [Refusals](sd-db-reference.md#refusals)
  - [What a session may not run](sd-db-reference.md#what-a-session-may-not-run)
  - [Hub-only verbs](sd-db-reference.md#hub-only-verbs)
- [Lane host](sd-db-reference.md#lane-host)
- [Channels](sd-db-reference.md#channels)
- [Clone profiles and Dependabot](sd-db-reference.md#clone-profiles-and-dependabot)
- [GitHub issues](sd-db-reference.md#github-issues)
- [Jira project](sd-db-reference.md#jira-project)
- [Declarations](sd-db-reference.md#declarations)
- [`judgments`: what the judgment models cost, by stage](sd-db-reference.md#judgments-what-the-judgment-models-cost-by-stage)
  - [What a row holds](sd-db-reference.md#what-a-row-holds)
  - [Batches and gate events](sd-db-reference.md#batches-and-gate-events)
  - [Cost](sd-db-reference.md#cost)
  - [Labels: whether a judgment was right](sd-db-reference.md#labels-whether-a-judgment-was-right)
  - [The comparison arms](sd-db-reference.md#the-comparison-arms)
- [`telemetry report`: the monthly lane report](sd-db-reference.md#telemetry-report-the-monthly-lane-report)
- [`review`: one queue of small questions](sd-db-reference.md#review-one-queue-of-small-questions)
- [The state kinds](sd-db-reference.md#the-state-kinds)
- [The item kinds and the note kinds](sd-db-reference.md#the-item-kinds-and-the-note-kinds)
- [`records documents`: learning rows to Documents](sd-db-reference.md#records-documents-learning-rows-to-documents)
- [`sd reports brief`: routine briefs](sd-db-reference.md#sd-reports-brief-routine-briefs)
- [`sd reports messages`: the Slack watchers' feed](sd-db-reference.md#sd-reports-messages-the-slack-watchers-feed)
- [The newest restorable snapshot](sd-db-reference.md#the-newest-restorable-snapshot)
- [`sd votes`: board votes](sd-db-reference.md#sd-votes-board-votes)
- [Renaming a repository](sd-db-reference.md#renaming-a-repository)
- [Retiring a repository](sd-db-reference.md#retiring-a-repository)
