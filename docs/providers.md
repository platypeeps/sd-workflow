# Providers

The provider registry maps roles to providers.
It is `~/.local/share/sd/providers.yaml`; with none there, `sd-review` and `sd_install.py --repo` read the `providers.yaml` the pack ships, and one that does not read is refused.
Reusable skill procedures name roles; operator policy owns preferred entries.

Deep changes ask two local reviews, run at once; cheap and standard changes ask one: a second reader pays off only on the riskiest tier.
The readers are the first eligible entries on the reviewer order: with the shipped order, codex, then agy.
Depth is best effort: the findings are unioned, and the review passes when every reader that answered passes.
A reader that fails gives its slot to the next entry; the receipt keeps the registry order.
With one ready reader, or one left after a runtime failure, that reader is the review.
Claude's reader also gets the ranked addition: trace callers and config readers, rank by production impact.
Skip requires none; planning, lensed and challenged reviews ask at least one reader at any tier.
A head whose only new commits merge main into branch files asks one reader, the two primaries in turn.
Tier selection still follows repository policy; the tier never adds a third reader.
Complete local review before any Copilot request; [Standing authorization](configuration.md#standing-authorization) holds the policy.
A completed Copilot review must cover the merge head, or an ancestor whose diff to it touches only skippable `docs/` paths.

```yaml
bills:
  anthropic: { cost: subscription }
  openai:    { cost: subscription }
  local:     { cost: local, cap_usd_month: 50 }
providers:
  claude:  { start: "claude -p",  vendor: anthropic, bill: anthropic, roles: [author, reviewer], reader: claude-json }
  codex:   { start: "codex exec", vendor: openai,    bill: openai,    roles: [author, reviewer], reader: codex-json }
  exo:     { url: "http://127.0.0.1:52415/v1", model: example-model, vendor: example, bill: local,
             roles: [reviewer, fallback], max_tokens: 65536, price: { in: 0, out: 0 } }
roles:
  author:   [claude, codex]
  reviewer: [codex, claude]
  fallback: [exo]
```

A capped bill takes `url` entries only, because the library makes those
calls and can refuse one before it is sent; a `start` entry on a capped
bill is refused when the file is read.

Each entry also carries `env`, the list of variables the entry's process
receives beside `PATH`, `HOME`, `LANG`, `TERM` and `TMPDIR`, `env:
[OPENAI_API_KEY]` for `codex`; left out of the example above for width. A
session inherits the variables its own entry names and no other entry's.
That is inheritance, not isolation: the session runs as you, in your
`HOME`, and can read the file the keys live in.

Model pins, meters, token ceilings, reasoning controls and `response_format`: [the `url` entry detail](#url-entry-detail) below.
Change a pin by editing the registry file, never by a page.
A `url` answer that fails the findings schema retries once on the same entry only when its `price` is zero in and out;
a priced entry falls through to the next reviewer.

Adding a provider is an entry; adding money is a bill. Both role lines are
read in order. `author` is picked when a build starts and never switched
mid-item. `reviewer` is the first entry that is enabled, is on no bill at its
cap this month, and answers its preflight (the cap check is below).
The registry refuses a file whose first `author` and first `reviewer`
are the same entry; no check reads which vendor authored a change. A rate limit,
a missing binary, a failed run or a timeout falls through to the next, and the
run says which one reviewed and why the earlier ones did not. With none left,
the review refuses by name rather than reading its own work.
Only entries on the reviewer order participate in automatic fallback.
Enabled reviewer-capable entries outside that order require an explicit `--provider` selection.
With a database, the order in force is its rows: `sd providers configure` sets it, `sd providers list` shows it, and `sd-review --explain` names it on its `order from` line; the file's `roles:` lists only seed those rows. The shipped seed contains Codex, then agy, then Claude, and an empty `fallback`; other providers remain explicit-only until an order names them.
Existing provider files and database orders remain unchanged until the operator migrates them.
A third list, `fallback`, is the order Scoring's Suggest labels asks: the first enabled entry, the next when a
call fails. It may be empty, a file may leave it out, and no check pairs it with `author`; `sd providers configure` sets it.
The chain continues until the required count completes or eligible entries run out; the
required readers run at once, and a failed one's slot takes the next entry. A completed
review with findings counts; it does not trigger a replacement. Consent, author
exclusions and spending limits apply to every fallback, and earlier findings remain.
`vendor` is the
maker of the model, not the tool; `bill` is whose money. A bill with
`cap_usd_month` is held per call, and a `url` entry on a capped bill is
held to it before its request is sent. Every `url` call `sd-review` makes
goes through the library's `sd_db.calls.call` (`source:bin/sd-review::charged_call`):
the call's bound, the prompt's estimated tokens at `price.in` plus
`max_tokens` at `price.out`, is reserved against the bill's month; the
request is claimed, sent once, and the row is settled at the usage the
answer carries or bound at the reservation when it cannot be costed. A
bound that would pass the cap is refused by the ledger and the fallthrough
passes the entry over. Before the chain is built, `review` sweeps
reservations whose process is gone and asks the ledger which capped bills
are at their cap this month (`source:bin/sd-review::capped_bills`); those
reach `reviewer_chain` and `pick` in `lib/sd_pack/sd_registry.py` as bill name to
the month's total, so the fallthrough skips every entry on such a bill and
`--provider` refuses one by name, saying what the month spent or holds.
Once the registry read succeeds, a fault at the ledger -- no library to
reach with no state file beside the registry, a library older than
`sd_db.calls`, or a reservation the database will not take -- refuses an
entry on a capped bill naming the fault and dispatches an entry on an
uncapped bill as before: unknown is not uncapped. A state file that exists
but cannot be read, or exists while the library cannot be imported, is
refused at registry read (`source:lib/sd_pack/sd_registry.py::read_runtime`), and
nothing is dispatched. A `url` entry on a capped bill without a usable
`price.in`, `price.out` and `max_tokens` is refused at registry read, on
the file and on the merged rows, since a cap the ledger cannot reserve
against is not a cap. Entries with `url` share one OpenAI-compatible client
and one reader. This file is identity and seed; enabled, order and caps
are rows the dashboard edits, and the library merges file and rows on
every read.

`sd-review --provider <name>` picks one entry for one run. The dashboard's
item page offers the same list, with vendor, cost and reason beside each
name. Copilot and Greptile are not entries: they post on the pull request, and
this lane never posts.

This file is the only list of provider identities. `sd-review` reads it through the
library. The repo row's review declaration carries repository policy, paths and severity;
it names no provider chain. Effective authorization restricts the registry's
reviewer chain before vendor, transport, availability and spending gates run.

## `url` entry detail

The detail behind `url` registry entries in [Providers](#providers).
It describes the meter, token ceiling and reasoning controls a `url` entry can use.
The shipped file carries no `url` entry: the hosted ones below were removed
unused, and a local OpenAI-compatible endpoint is added as an entry. They
stay here as the measured examples of each control.

Pins as of 2026-09-05, each read from the vendor's model list on that day:
`kimi-k3` is Moonshot's current flagship with a one-million-token window;
`MiniMax-M3` is MiniMax's newest, and it runs on the Token Plan the
operator has already paid, so the entry's price is zero and the bill
carries a meter instead: the plan grants use in a five-hour window and a
weekly window, and `GET /v1/token_plan/remains` on `www.minimax.io`, with
the same key, answers with `current_interval_remaining_percent` and
`current_weekly_remaining_percent` for `model_name: general`, probed
2026-09-05. The bill carries that meter as a URL and the variable holding
its key as `meter_env`. A review reads it only for an eligible selected or fallback provider: one `GET` to
that URL, and to no other -- the scheme, host, port and path are pinned in
`lib/sd_pack/sd_registry.py` and any other value is refused naming the value and
the four, with nothing sent -- then the two percents written as `meter`
rows for every enabled entry on the bill, then the newest row per window
read back. A window at zero, no row at all, or a newest row older than
five hours puts the bill beside the capped ones, so fallthrough passes it
over and `--provider` refuses it by name; a `GET` that fails writes nothing,
names itself in the result's `meter_faults`, and the rows already there
decide; `--explain` and `--dry-run` send nothing and read the rows alone. A
`meter:` without a `meter_env:` reads, and caps the bill at that step naming
the missing field, because a reinstall never rewrites this file in your
home. The Baseten registry entry pinned `deepseek-ai/DeepSeek-V4-Pro-0813`.
`max_tokens` bounds generated reasoning and the final answer together;
exhausting it does not establish that the review subject was too large.
Those entries gave each reviewer 65536, well under each model's
documented output ceiling. At 16384, `kimi-k3` spent the whole budget
reasoning on a 35k-token prompt and sent no answer (sd:1805); K3 always
thinks, and its effort can only drop to `low`. A stop at the ceiling reads
`<name> hit max_tokens (N) and it sent no answer`, with the completion
tokens and reasoning bytes, and `sd-ship` repeats that detail in its
refusal, one equal share of its bound per failed reviewer, each under its
name. A `length` stop below the ceiling says the context window may be
full and names shortening the review input first. An entry with no
`max_tokens` reads `stopped on length with no max_tokens set`, and names
setting one (sd:1819). The installer never rewrites the registry in your home, so a
home copy still at 16384 keeps the old ceiling until you edit it.
URL entries can declare one optional control: `thinking: disabled|adaptive`
or `reasoning_effort: none|low|high|max`. The client sends `thinking` as
`{"type": "disabled"}` or `{"type": "adaptive"}`, and effort as a top-level
string. Both registry readers validate and preserve these fields; omission
retains the endpoint default. These values require support from the selected
model: MiniMax-M3 supports disabled thinking, and Baseten's DeepSeek-V4-Pro-0813
supports effort `none`. Lower reasoning can change finding quality; full
subject coverage and the required reviewer count remain mandatory.
A URL entry can also declare `response_format: json_schema`. `sd-review`
then sends the findings schema as a strict `response_format`, in the copy
Moonshot's strict mode takes: every property typed, `line` as `anyOf`
integer or null, and no `minLength` or `maxItems`. The answer is still parsed
against the full schema. Only an entry that declares the field sends it; an
endpoint that accepts it may ignore it, as MiniMax-M3 does (sd:1827).
The `kimi` entry declared it. A home copy keeps its own entries; add the
line there by hand.
Incomplete output still fails the review. A pin is changed by editing the
registry file, never by a page.
A `url` answer that fails the findings schema is retried once on the same
entry only when its `price` names both `in` and `out` as zero, so a retry
never doubles a bill; the failed attempt stays in the outcomes with any
blocker it recovered. A priced entry falls through to the next reviewer as
before. Temperature is not a registry field: `kimi-k3` refuses any value but
1, and MiniMax-M3 at 0.2 broke the schema as often as at its default (sd:1821).
