# sd-research writing piece mode

## Writing piece mode

With `piece=` or `from=idea`, run from the root of a content repository (it
holds `content/`, `profile/` and `templates/`). Keep to notes and sources;
draft prose is separate work.

1. **Find the work.** `piece=`: `sd writing get --piece <year>/<slug> --json`
   and use the registered `item.path`; a revived piece may stay under
   `content-parked/`, and never gets a second folder. `from=idea`: list
   `sd store list sdw.blog-idea --status drafting`, read each with
   `sd store get sdw.blog-idea "<title>"`, and skip any idea a piece
   already links (`grep -rl 'obsidian_source: "<idea path>"' content/ content-parked/`).
2. **Create a new piece, only for work that has none.** A registered piece
   keeps its `index.md`: skip this step. Otherwise, when
   `content/<year>/<slug>/index.md` does not exist, copy
   `templates/piece-template.md` there and fill `title`, `type`, `created` and
   `updated`. For an idea: a 5 to 8 word kebab-case slug from its title,
   `type: blog`, `tags` from its `topics`, the extra field
   `obsidian_source: "<the idea note's path in the vault>"`, and its
   description and `Argument` section seeded into `## Notes / angle`. Then
   `sd writing register --piece <year>/<slug>`. Do not copy the template over
   an existing `index.md`: it holds the piece's draft prose.
3. **Read the topic notes first:** `sd store list sdw.topic --status active --full`.
   Take `## Ground truth` as orientation (never a citation), `## Feeds` as
   sources to read directly, and `## Boundaries` and `## Sweep notes` for scope
   and query angles. An idea's `topics` match the printed `slug:` lines.
   Entity profiles the repository's `CLAUDE.md` names are background too:
   re-verify any claim from one at a public primary source.
4. Run this skill's workflow on the piece's thesis, as an `Agent` sub-agent
   with `model: opus` and `format=report` (`deep` for a paper). Bare web
   search instead is a degradation: say so in the report, and let it show in
   the claim markings.
5. Fold the result into `research.md` beside `index.md`: sources, key facts,
   quotes, counterarguments, open questions. Every claim gets a source and a
   marking per the safety rules. Write down what the piece will tell the
   reader to do, and the remedy evidence for it, or its absence.
6. `sd writing stage --piece <year>/<slug> --stage researching`.
7. Report per piece: folder, source count, the topic notes and profiles that
   fed in, ground truth that proved wrong (fix it in that topic note), what
   the remedy evidence covers and does not, and open questions. For
   `from=idea`, offer to draft it next.

