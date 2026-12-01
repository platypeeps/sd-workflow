---
paths:
  - "research.conf.py"
  - "docs/dashboard/**"
  - "00-overview/**"
  - "05-architecture/**"
  - "10-sources/**"
  - "20-map/**"
  - "30-brief/**"
  - "40-docs/**"
  - "90-scratch/**"
  - "vendor/**"
---

## Rendering

```bash
sd-research-kit render
```

Add or edit pages in `research.conf.py`, never by editing generated files.

## Publishing — local by default, mirrors on request

`sd-research-kit render` publishes every overview, map, brief, report, and survey as HTML
on the dashboard's Documents tab. A document whose `research.conf.py` entry carries
`obsidian=dict()` also gets a Markdown copy in the Obsidian vault; the vault's own repo
writes every entry. Both copies are local. `90-scratch/` is not published.

**Do not publish research as an artifact.**

An outward mirror is opt-in, per document. The user designates a document. Record the
designation as a `notion=` or `drive=` key in that document's `research.conf.py` entry.

By default a designated document mirrors into this repo's own page or folder at that
destination — put its URL here when the repo designates one.
