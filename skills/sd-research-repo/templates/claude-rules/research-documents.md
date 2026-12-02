---
paths:
  - "00-overview/**"
  - "05-architecture/**"
  - "10-sources/**"
  - "20-map/**"
  - "30-brief/**"
  - "40-docs/**"
  - "90-scratch/**"
  - "vendor/**"
---

## Layout

| Path | Holds |
|---|---|
| `00-overview/` | `understanding.md`, `open-questions.md`, `next-research.md` — fixed names |
| `05-architecture/` | `architecture.md` — one overview: an Archify diagram of the system or domain, its parts, and which stage covers each |
| `10-sources/` | `registry.md` (what was read, when, status), `references.md` (link list) |
| `20-map/` | `MAP-*.md` — structured ledgers, crosswalks, comparisons |
| `30-brief/` | `BRIEF-*` argued positions · `REVIEW-*` assessments · `SUMMARY-*` condensations |
| `40-docs/` | `PRD-` `DESIGN-` `PLAN-` `SPIKE-` `DISCOVERY-` `BENCHMARK-` `DECK-` `OUTREACH-` |
| `90-scratch/` | Throwaway and superseded. Never cited. |
| `docs/dashboard/` | Rendered HTML, served by the dashboard. Generated — never hand-edit. Gitignored. |
| `vendor/` | Third-party clones you only read. Gitignored. |

Use only the directories this repo needs; do not invent new ones.

An official repo you change is not vendored. Clone it into the official tree
(`<checkouts>/<org>/<name>`, beside your other checkouts), register it, and file its code work there.
This repo keeps the research, with a private remote of your own.

## Documents

Every document opens with an H1, a provenance paragraph, then `---`:

```markdown
# Title

Compiled 2026-08-27 from `owner/repo` @ `abc1234`, plus <other sources>.

---

## 1. First section
```

- `##` headings become the rail nav. Number them when order matters.
- State what is **verified** and what is **not verified** in a closing Status section.
- Corrections stay visible — say what changed and why, do not silently overwrite.
