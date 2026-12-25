"""A repository's policy (sd:6715): the reader, the session-start line and the commit step's convention check."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parents[1] / "lib" / "sd_pack"))
import io  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import urllib.error  # noqa: E402

import sd_lib  # noqa: E402
import sd_repo_policy  # noqa: E402
import sd_ship_jenkins  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402

ORG = {"mode": "org", "issues": "read", "review": {"human": 1},
       "commit_convention": {"types": ["feat", "fix", "doc", "chore"], "aliases": {"docs": "doc"},
                             "body": "required", "footer": r"^Ref: LOG-\d+$"}}


class Policy(unittest.TestCase):

    def test_policy_is_a_declaration_kind_its_reader_checks(self):
        self.assertIn("policy", sd_lib.DECLARATION_KINDS)
        self.assertEqual(sd_lib.declaration_problems("policy", ORG), [])
        self.assertEqual(sd_lib.declaration_problems("policy", {"mode": "org", "push": "auto"}),
                         ["the policy declaration: push is ask in a org repository; auto is for managed ones only "
                          "(note #34749)"])

    def test_issues_takes_file_and_still_refuses_auto(self):
        """Pack sd:15778: `file` is the forge issue loop; `auto` stays no value, in any mode."""
        for mode in ("managed", "org", "external"):
            with self.subTest(mode=mode):
                self.assertEqual(sd_repo_policy.problems({"mode": mode, "issues": "file"}), [])
        self.assertEqual(sd_repo_policy.problems({"issues": "auto"}),
                         ["the policy declaration: issues takes off, read, ask or file; auto is no value (note #34749, "
                          "pack sd:15778)"])
        self.assertIn("issues is one of off, read, ask, file", " ".join(sd_repo_policy.problems({"issues": "on"})))

    def test_base_is_a_branch_name_the_readers_take(self):
        """sd:12894: `base` names the branch pull requests target; an option, a range or markup is refused,
        and the library reader takes exactly what the check accepts."""
        from sd_db.writes import policy_base
        self.assertEqual(sd_lib.declaration_problems("policy", {"base": "nightly"}), [])
        self.assertEqual(policy_base({"policy": {"base": "release/1.2"}}), "release/1.2")
        for bad in ("", "-x", "a..b", "HEAD", "x.lock", "a b", "nightly\n", "/a", "a/", ".a", "a/.b", 3, None,
                    "n\u00e9", "x" * 201):
            self.assertEqual(len(sd_lib.declaration_problems("policy", {"base": bad})), 1, bad)
            self.assertIsNone(policy_base({"policy": {"base": bad}}), bad)
        self.assertIsNone(policy_base({"policy": {}}))
        self.assertIsNone(policy_base(None))

    def test_a_trailer_template_is_required_in_the_trailer_block(self):
        """sd:11308: `Ref: {jira}` wants a Jira key and `Signed-off-by:
        {author}` a git identity, in the last paragraph, never in a fence."""
        convention = {"trailers": ["Ref: {jira}", "Signed-off-by: {author}"]}
        good = "fix: x\n\nWhy.\n\nRef: LOG-12\nSigned-off-by: Operator <operator@example.test>\n"
        self.assertEqual(sd_repo_policy.check_message(good, convention), good)
        for message, said in (
                ("fix: x\n\nWhy.\n\nSigned-off-by: Operator <operator@example.test>", "no trailer matches Ref: {jira}"),
                ("fix: x\n\nRef: log-12\nSigned-off-by: Operator <operator@example.test>", "Ref: {jira}"),
                ("fix: x\n\nRef: LOG-12\nSigned-off-by: operator", "Signed-off-by: {author}"),
                ("fix: x\n\nRef: LOG-12\nSigned-off-by: Operator <operator@example.test>\n\nWhy.", "Ref: {jira}"),
                ("fix: x\n\n```\nRef: LOG-12\nSigned-off-by: Operator <operator@example.test>\n```", "Ref: {jira}")):
            with self.subTest(message=message), self.assertRaisesRegex(sd_repo_policy.ConventionRefused, re.escape(said)):
                sd_repo_policy.check_message(message, convention)

    def test_a_folded_trailer_value_is_read_and_moved_whole(self):
        """sd:11810: validation and footer_last read one line, so a folded
        (continuation-line) trailer value was cut, as git unfolds it."""
        convention = {"trailers": ["Ref: {jira}", "Signed-off-by: {author}"]}
        folded = "fix: x\n\nWhy.\n\nRef:\n  LOG-12\nSigned-off-by: Operator\n   <operator@example.test>\n"
        self.assertEqual(sd_repo_policy.check_message(folded, convention), folded)
        self.assertEqual(sd_repo_policy.git_trailers(folded.rstrip("\n").split("\n")),
                         ["Ref: LOG-12", "Signed-off-by: Operator <operator@example.test>"])
        body = "Why.\nSigned-off-by: Operator\n   <operator@example.test>\nMore prose.\n\nRef: LOG-12\n"
        self.assertEqual(sd_repo_policy.footer_last(body, convention),
                         "Why.\nMore prose.\n\nRef: LOG-12\nSigned-off-by: Operator\n   <operator@example.test>\n")
        # Lead review: outside git's trailer block a line that is a trailer alone stays one; the indented
        # prose under it is not folded into it (which cut `Ref: LOG-12` from the squash's block).
        mixed = "Why.\nRef: LOG-12\n    indented example\n"
        moved = sd_repo_policy.footer_last(mixed, convention)
        self.assertEqual(moved, "Why.\n    indented example\n\nRef: LOG-12\n")
        self.assertEqual(sd_repo_policy.check_message("fix: x\n\n" + moved, {"trailers": ["Ref: {jira}"]}),
                         "fix: x\n\n" + moved)
        # An indented line under prose is no continuation: it stays where it was.
        prose = "Why.\n  indented\n\nRef: LOG-12\n"
        self.assertEqual(sd_repo_policy.footer_last(prose, convention), prose)

    def test_a_trailer_template_checks_the_item_key_and_the_author(self):
        """sd:11436: with values, `Ref: {jira}` wants the item's key (or its project's) and `Signed-off-by:
        {author}` the commit's author, not any key or identity."""
        import sqlite3
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript(
            "CREATE TABLE repo(path TEXT, jira_project TEXT); CREATE TABLE item(id INTEGER, repo TEXT, external_id TEXT);"
            "INSERT INTO repo VALUES ('~/repos/example/a', 'LOG'), ('~/repos/example/b', NULL);"
            "INSERT INTO item VALUES (1, '~/repos/example/a', 'jira:LOG-12'), (2, '~/repos/example/a', NULL),"
            " (3, '~/repos/example/b', 'jira:not a key'), (4, NULL, NULL);")
        me = "Operator <operator@example.test>"
        self.assertEqual(sd_repo_policy.trailer_placeholders(connection, (1,), [me, me, " "]),
                         {"jira": ["LOG-12"], "author": [me]})
        self.assertEqual(sd_repo_policy.trailer_placeholders(connection, (2,), [])["jira"], ["LOG"])
        self.assertEqual(sd_repo_policy.trailer_placeholders(connection, (3, 4), [])["jira"], [])
        self.assertEqual(sd_repo_policy.trailer_placeholders(connection, (), [])["jira"], [])
        convention = {"trailers": ["Ref: {jira}", "Signed-off-by: {author}"]}
        good = f"fix: x\n\nWhy.\n\nRef: LOG-12\nSigned-off-by: {me}\n"
        for values in ({"jira": ["LOG-12"], "author": [me]}, {"jira": ["LOG"], "author": [me]},
                       {"jira": [], "author": []}, None):
            with self.subTest(values=values):
                self.assertEqual(sd_repo_policy.check_message(good, convention, values), good)
        for values, said in (({"jira": ["LOG-1"], "author": [me]}, "Ref: {jira} (jira: LOG-1)"),
                             ({"jira": ["OTHER"], "author": [me]}, "Ref: {jira} (jira: OTHER)"),
                             ({"jira": ["LOG-12"], "author": ["Someone <someone@example.test>"]},
                              "Signed-off-by: {author} (author: Someone <someone@example.test>)")):
            with self.subTest(values=values), self.assertRaisesRegex(sd_repo_policy.ConventionRefused, re.escape(said)):
                sd_repo_policy.check_message(good, convention, values)
        # A key is matched whole: LOG-12 is not LOG-123, and a regex character in a name is literal.
        with self.assertRaises(sd_repo_policy.ConventionRefused):
            sd_repo_policy.check_message(good.replace("LOG-12", "LOG-123"), convention, {"jira": ["LOG-12"]})
        with self.assertRaises(sd_repo_policy.ConventionRefused):
            sd_repo_policy.check_message(good.replace(me, "Operatorx <operator@example.test>"), convention,
                                         {"author": ["Operator. <operator@example.test>"]})

    def test_attribution_none_refuses_a_co_author_or_generated_line(self):
        convention = {"attribution": "none"}
        for line in ("Co-Authored-By: Example <bot@example.test>", "co-authored-by: x", "Generated with [Tool](https://tool.example.test)",
                     "\U0001f916 Generated with [Tool](https://tool.example.test)", "\U0001f916 Generated with Tool",
                     # sd:11809: the trailer form names the tool as plainly as the linked label.
                     "Generated-with: Tool", "generated-with:Tool"):
            with self.subTest(line=line), self.assertRaisesRegex(sd_repo_policy.ConventionRefused, "attribution"):
                sd_repo_policy.check_message(f"fix: x\n\nWhy.\n\n{line}", convention)
        # Prose that starts with the words is no attribution (lane review).
        prose = "fix: x\n\nGenerated with the replay script to check the retry."
        self.assertTrue(sd_repo_policy.check_message(prose, convention).startswith("fix: x"))
        fenced = "fix: x\n\n```\nCo-Authored-By: Example <bot@example.test>\n```"
        self.assertTrue(sd_repo_policy.check_message(fenced, convention).startswith("fix: x"))
        allowed = "fix: x\n\nCo-Authored-By: Example <bot@example.test>"
        self.assertTrue(sd_repo_policy.check_message(allowed, {"attribution": "allowed"}).startswith("fix: x"))
        self.assertTrue(sd_repo_policy.check_message(allowed, {}).startswith("fix: x"))

    def test_the_new_convention_keys_refuse_what_they_cannot_check(self):
        for convention, said in (({"trailers": "Ref: {jira}"}, "trailers is a list"),
                                 ({"trailers": ["Ref"]}, "not <Key>: <value>"),
                                 ({"trailers": ["Ref: {ticket}"]}, "{ticket}"),
                                 ({"trailers": [""]}, "trailers is a list"),
                                 ({"attribution": "some"}, "attribution is one of")):
            with self.subTest(convention=convention):
                found = sd_lib.declaration_problems("policy", {**ORG, "commit_convention": convention})
                self.assertTrue(any(said in problem for problem in found), found)
        self.assertEqual(sd_lib.declaration_problems("policy", {**ORG, "commit_convention": {
            "trailers": ["Ref: {jira}", "Signed-off-by: {author}", "Reviewed: yes"], "attribution": "none"}}), [])

    def test_with_preset_merges_one_level_and_a_row_key_wins(self):
        preset = {"mode": "org", "commit_convention": {"types": ["feat"], "body": "required"}, "issues": "read"}
        row = {"commit_convention": {"types": ["feat", "doc"]}, "issues": "off"}
        self.assertEqual(sd_repo_policy.with_preset(preset, row),
                         {"mode": "org", "commit_convention": {"types": ["feat", "doc"], "body": "required"},
                          "issues": "off"})
        self.assertIs(sd_repo_policy.with_preset(None, row), row)
        self.assertEqual(sd_repo_policy.with_preset(preset, None), preset)
        self.assertEqual([sd_repo_policy.owner_key(o) for o in ("Example-Org", "example", "1password", "")],
                         ["policy.owner.example_org", "policy.owner.example", None, None])
        # sd:11412: the writer, `sd db repo declare owner:LOGIN`, names the row this reader reads.
        from sd_db.jobs.cli import owner_setting

        self.assertEqual([owner_setting(o) for o in ("Example-Org", "example")],
                         ["policy.owner.example_org", "policy.owner.example"])
        # Last class pass: the writer's key rule is a copy of the reader's, so every login takes the same answer
        # from both, a refusal where the reader has no row.
        from sd_db.errors import SdDbError

        for login in ("", "1password", "Example-Org", "a_b", "a.b", "ex ample", "\u00c9cole", "a" * 40, "-x", "x-", "X",
                      "x\n", "x/y", "owner:x", "9", "_x"):
            with self.subTest(login=login):
                read = sd_repo_policy.owner_key(login)
                try:
                    written = owner_setting(login)
                except SdDbError:
                    written = None
                self.assertEqual(written, read)
        self.assertEqual(sd_repo_policy.preset_problems("policy.owner.example", {"merge": "auto"}),
                         ["policy.owner.example holds merge; a preset holds only commit_convention, issues, "
                          "issues_scope, merge_method, runtime_data, test (sd:11412)"])

    def test_the_issues_scope_key_takes_all_or_mine(self):
        """pack sd:7672: `issues_scope` sits beside `issues` and governs what intake lists."""
        for word in ("all", "mine"):
            self.assertEqual(sd_lib.declaration_problems("policy", {**ORG, "issues_scope": word}), [])
        for word in ("Mine", "some", "", None, 1):
            with self.subTest(word=word):
                self.assertEqual(sd_lib.declaration_problems("policy", {**ORG, "issues_scope": word}),
                                 [f"the policy declaration: issues_scope is one of all, mine, not {word!r}"])

    def test_no_policy_reads_as_todays_managed_defaults(self):
        self.assertEqual(sd_repo_policy.effective(None), sd_repo_policy.DEFAULTS)
        self.assertEqual(sd_repo_policy.summary(None), "")

    def test_an_org_repository_asks_for_every_act_it_leaves_out(self):
        held = sd_repo_policy.effective({"mode": "org"})
        self.assertEqual([held[act] for act in sd_repo_policy.ACTS], ["ask", "ask", "ask"])
        self.assertEqual(held["commit_convention"]["line_max"], 72)

    def test_the_session_start_line_names_what_an_agent_may_do(self):
        self.assertEqual(sd_repo_policy.summary(ORG),
                         "Repository policy (sd db repo declare . policy): mode=org, commit=ask, push=ask, pr=ask, "
                         r"merge=squash, issues=read, review=human(1), types=feat|fix|doc|chore, aliases=docs->doc, "
                         r"body=required, footer=^Ref: LOG-\d+$, title<=63, lines<=72")

    def test_the_session_start_line_names_the_linked_repositories(self):
        line = sd_repo_policy.summary({**ORG, "links": ["~/repos/system", "~/repos/example-org/sd-writing"]})
        self.assertTrue(line.endswith(", links=~/repos/system|~/repos/example-org/sd-writing"), line)
        self.assertEqual(sd_repo_policy.summary({"links": ["~/repos/system"]}),
                         "Repository policy (sd db repo declare . policy): mode=managed, commit=auto, push=auto, "
                         "pr=auto, merge=squash, issues=off, review=none, links=~/repos/system")

    def test_an_alias_is_rewritten_before_the_commit(self):
        message = "docs: say how\n\nThe body.\n\nRef: LOG-12\n"
        self.assertEqual(sd_repo_policy.check_message(message, ORG["commit_convention"]),
                         "doc: say how\n\nThe body.\n\nRef: LOG-12\n")

    def test_alias_rewrite_then_footer_missing_refuses_before_commit(self):
        """Design § Failure table: the rewrite yields a message the org's hook still refuses."""
        with self.assertRaises(sd_repo_policy.ConventionRefused) as refused:
            sd_repo_policy.check_message("docs: say how\n\nThe body.\n", ORG["commit_convention"])
        self.assertEqual(str(refused.exception), r"no footer line matches ^Ref: LOG-\d+$")

    def test_each_broken_rule_is_named(self):
        convention = ORG["commit_convention"]
        cases = {"docs say how": "is not a Conventional Commit",
                 "build: x\n\nbody\n\nRef: LOG-1": "type 'build' is not one of",
                 "fix: x\n\nRef: LOG-1": "the convention requires a body",
                 "fix: " + "x" * 70 + "\n\nbody\n\nRef: LOG-1": "over 63",
                 "fix: x\n\n" + "y" * 80 + "\n\nRef: LOG-1": "line 3 is 80 characters, over 72"}
        for message, rule in cases.items():
            with self.subTest(message=message[:30]):
                with self.assertRaises(sd_repo_policy.ConventionRefused) as refused:
                    sd_repo_policy.check_message(message, convention)
                self.assertIn(rule, str(refused.exception))
        fenced = "fix: x\n\nbody\n```\n" + "z" * 90 + "\n```\nhttps://example.com/" + "p" * 80 + "\n\nRef: LOG-1"
        self.assertTrue(sd_repo_policy.check_message(fenced, convention).startswith("fix: x"))

    def test_a_trailer_line_moves_last_and_is_no_body(self):
        """sd:11308 review: footer_last moved only `footer` lines, and a
        trailer-only paragraph counted as the required body."""
        convention = {"trailers": ["Ref: {jira}"], "body": "required"}
        body = "The body.\n\nRef: LOG-1\n\nItem: sd:1\n"
        self.assertEqual(sd_repo_policy.footer_last(body, convention), "The body.\n\nItem: sd:1\nRef: LOG-1\n")
        fenced = "The body.\n\n```\nRef: LOG-1\n```\n\nItem: sd:1\n"
        self.assertEqual(sd_repo_policy.footer_last(fenced, convention), fenced)
        with self.assertRaisesRegex(sd_repo_policy.ConventionRefused, "requires a body"):
            sd_repo_policy.check_message("fix: x\n\nRef: LOG-1", convention)

    def test_the_footer_and_each_trailer_are_required_apart(self):
        """sd:11308 review round 3: one "is a trailer line" answer stood for
        "the footer is there", so a sign-off alone passed a required Ref
        footer. Every mix of the three lines names exactly what is missing."""
        convention = {"footer": r"^Ref: LOG-\d+$", "body": "required",
                      "trailers": ["Signed-off-by: {author}", "Reviewed: yes"]}
        lines = {"no footer line matches": "Ref: LOG-1",
                 "no trailer matches Signed-off-by: {author}": "Signed-off-by: Operator <operator@example.test>",
                 "no trailer matches Reviewed: yes": "Reviewed: yes"}
        for held in range(2 ** len(lines)):
            kept = [said for bit, said in enumerate(lines) if held >> bit & 1]
            block = "\n".join(lines[said] for said in kept)
            message = "fix: x\n\nWhy.\n" + (f"\n{block}\n" if block else "")
            missing = [said for said in lines if said not in kept]
            with self.subTest(kept=kept):
                if not missing:
                    self.assertEqual(sd_repo_policy.check_message(message, convention), message)
                    continue
                with self.assertRaises(sd_repo_policy.ConventionRefused) as refused:
                    sd_repo_policy.check_message(message, convention)
                self.assertEqual([said for said in lines if said in str(refused.exception)], missing)
                self.assertNotIn("requires a body", str(refused.exception))
        # The trailer block is no body, whichever of its lines it holds.
        for block in lines.values():
            with self.subTest(block=block), self.assertRaisesRegex(sd_repo_policy.ConventionRefused, "requires a body"):
                sd_repo_policy.check_message(f"fix: x\n\n{block}", convention)

    PROSE_REF = "fix: retry\n\nExplain the retry.\nIt keeps the request.\nRef: LOG-12\n"

    def test_a_trailer_in_prose_is_no_trailer(self):
        """sd:11308 lead review: git reads a mixed last paragraph as no
        trailer block (`git interpret-trailers --parse` prints nothing), so
        a `Ref:` line in prose must not meet a required trailer."""
        with self.assertRaisesRegex(sd_repo_policy.ConventionRefused, r"no trailer matches Ref: \{jira\}"):
            sd_repo_policy.check_message(self.PROSE_REF, {"trailers": ["Ref: {jira}"]})
        split = "fix: retry\n\nExplain the retry.\nIt keeps the request.\n\nRef: LOG-12\n"
        self.assertEqual(sd_repo_policy.check_message(split, {"trailers": ["Ref: {jira}"], "body": "required"}), split)

    def test_a_key_value_body_is_a_body_when_no_trailer_is_required(self):
        """sd:11308 lead review at 07bd2b998: with only `body: required`, a
        body that git reads as a trailer block was taken out of the body
        count, so a `Reason:` body refused. It counts as before."""
        for message in ("fix: retry\n\nReason: The worker can time out.\n", "fix: x\n\nKey: value\n"):
            with self.subTest(message=message):
                self.assertEqual(sd_repo_policy.check_message(message, {"body": "required"}), message)

    def test_a_whitespace_line_separates_paragraphs_as_git_reads_them(self):
        """sd:11308 lead review at 07bd2b998: git reads a space-only line as
        a paragraph break, but the body count did not, so the body and the
        trailer were one paragraph and the body went missing."""
        message = "fix: retry\n\nKeep retry state.\n \nRef: LOG-12\n"
        convention = {"body": "required", "trailers": ["Ref: {jira}"]}
        self.assertEqual(sd_repo_policy.check_message(message, convention), message)
        body = message.split("\n\n", 1)[1]
        self.assertEqual(sd_repo_policy.footer_last(body, convention), body)

    def test_a_quoted_footer_example_stays_prose(self):
        """sd:11383 lead review: an unanchored footer pattern matched a quoted,
        indented or inline example, and the squash moved it into the trailer
        block as a live Jira reference. Only a `Token: value` line moves."""
        convention = {"footer": r"Ref: LOG-\d+"}
        for example in ("> Ref: LOG-1", "    Ref: LOG-1", "Put `Ref: LOG-1` last."):
            body = f"Write it like this:\n{example}\n\nWhy.\n"
            self.assertEqual(sd_repo_policy.footer_last(body, convention), body)
        self.assertEqual(sd_repo_policy.footer_last("Why.\nRef: LOG-1\n\nMore.\n", convention),
                         "Why.\n\nMore.\n\nRef: LOG-1\n")

    def test_the_normalizer_splits_a_mixed_last_paragraph(self):
        """sd:11308 lead review: footer_last left one mixed paragraph as it
        was, so its trailer stayed prose to git."""
        convention = {"trailers": ["Ref: {jira}"]}
        body = self.PROSE_REF.split("\n\n", 1)[1]
        self.assertEqual(sd_repo_policy.footer_last(body, convention),
                         "Explain the retry.\nIt keeps the request.\n\nRef: LOG-12\n")
        tail = "The body.\n\nMore prose.\nRef: LOG-1\n"
        self.assertEqual(sd_repo_policy.footer_last(tail, convention), "The body.\n\nMore prose.\n\nRef: LOG-1\n")

    def test_the_trailer_block_is_the_one_git_parses(self):
        """`git_trailers` reads no trailer git does not, and the same ones on
        each plain shape. It reads none where git takes a quarter-trailer
        block, a comment line or a `---` line in it (`sd_lib.trailer_block`
        refuses rather than reads prose). `--no-divider`, as `git log
        %(trailers)` reads a commit."""
        same = ["fix: x\n\nWhy.\n\nRef: LOG-1\n", "fix: x\n\nRef: LOG-1\n", "fix: x\nRef: LOG-1\n",
                "fix: x\n\nWhy.\nRef: LOG-1\n", "fix: x\n\nWhy.\n\nRef: LOG-1\n  continued\nItem: sd:1\n",
                "fix: x\n\nWhy.\n\nRef : LOG-1\n", "fix: x\n\nWhy.\n\nNo trailer here: at all\n",
                "fix: x\n\nWhy.\n\n```\nRef: LOG-1\n```\n", "fix: x\n\nWhy.\n\nRef: LOG-1\n\n\n",
                "fix: x\n\nA.\nB.\nC.\nD.\nSigned-off-by: A <a@example.test>\n",
                "fix: x\n\nWhy.\n\n---\nmore\n\nRef: LOG-1\n", self.PROSE_REF]
        fewer = ["fix: x\n\nA.\nB.\nC.\nSigned-off-by: A <a@example.test>\n",
                 "fix: x\n\nWhy.\n\n# note\nRef: LOG-1\n", "fix: x\n\nWhy.\n\nRef: LOG-1\n---\nAfter: rule\n"]
        for message in same + fewer:
            with self.subTest(message=message):
                parsed = subprocess.run(["git", "interpret-trailers", "--parse", "--no-divider"], input=message,
                                        text=True, capture_output=True, check=True, env=clean_environment(),
                                        timeout=60).stdout
                keys = [line.split(":", 1)[0].strip() for line in parsed.splitlines()]
                ours = [line.split(":", 1)[0].strip()
                        for line in sd_repo_policy.git_trailers(message.rstrip("\n").split("\n"))
                        if not line[:1].isspace()]
                self.assertEqual(ours, keys if message in same else [])
                self.assertTrue(set(ours) <= set(keys))

    def test_a_fenced_footer_example_stays_in_its_fence(self):
        """Review advisory note #36094: a fenced `Ref: LOG-1` is an example, not the footer."""
        body = "The body.\n\n```\nRef: LOG-1\n```\n\nCloses: sd:1\n"
        self.assertEqual(sd_repo_policy.footer_last(body, {"footer": r"^Ref: LOG-\d+$"}), body)
        with self.assertRaises(sd_repo_policy.ConventionRefused):
            sd_repo_policy.check_message("fix: x\n\n" + body.replace("\n\nCloses: sd:1", ""), ORG["commit_convention"])

    def test_an_approval_counts_only_from_a_human_on_the_head(self):
        head = "a" * 40
        reviews = [None, {}, {"user": None}, {"user": {"login": 3}, "state": "APPROVED", "commit_id": head},
                   {"user": {"login": "bot[bot]"}, "state": "APPROVED", "commit_id": head},
                   {"user": {"login": "old"}, "state": "APPROVED", "commit_id": "b" * 40},
                   {"user": {"login": "x"}, "state": "APPROVED", "commit_id": head},
                   {"user": {"login": "x"}, "state": "COMMENTED", "commit_id": head},
                   {"user": {"login": "y"}, "state": "APPROVED", "commit_id": head},
                   {"user": {"login": "y"}, "state": "CHANGES_REQUESTED", "commit_id": head}]
        self.assertEqual(sd_repo_policy.approvals(reviews, head), ["x"])

    def test_runtime_data_is_a_list_of_globs(self):
        """sd:10906: a build's ruling round reads the declared runtime data; the reader takes a list of globs."""
        self.assertEqual(sd_repo_policy.problems({"runtime_data": ["data/**", "templates/*.py"]}), [])

    def test_bot_order_and_contribution_are_declared_and_checked(self):
        """sd:12016: review.bot_order is an ordered list of bot logins; contribution
        holds issue_first, cla and pr_template, a path inside the checkout."""
        good = {"review": {"bot_order": ["linter[bot]", "scanner[bot]"]},
                "contribution": {"via": "branch", "issue_first": True, "cla": True,
                                 "pr_template": ".github/pull_request_template.md"}}
        self.assertEqual(sd_repo_policy.problems(good), [])
        for value in ({"review": {"bot_order": "linter[bot]"}}, {"review": {"bot_order": ["a", "a"]}},
                      {"contribution": []}, {"contribution": {"via": "mirror"}}, {"contribution": {"cla": "yes"}},
                      {"contribution": {"issue_first": 1}}, {"contribution": {"pr_template": "/etc/passwd"}},
                      {"contribution": {"pr_template": "../outside.md"}}, {"contribution": {"pr_template": ""}},
                      {"contribution": {"pr_template": "a\nb.md"}}, {"contribution": {"other": 1}}):
            with self.subTest(value=value):
                self.assertTrue(sd_repo_policy.problems(value))

    def test_the_cla_record_counts_only_on_the_head(self):
        """sd:12016: a CLA record counts only when it passed on the head, by an exact name;
        absent is never green."""
        head = "a" * 40
        passing = {"name": "license/cla", "head_sha": head, "status": "completed", "conclusion": "success"}
        self.assertTrue(sd_repo_policy.cla_passed([passing], [], head))
        self.assertTrue(sd_repo_policy.cla_passed([], [{"context": "license/cla", "state": "success",
                                                        "sha": head}], head))
        for runs, statuses in (([], []), ([{**passing, "head_sha": "b" * 40}], []),
                               ([{**passing, "conclusion": "failure"}], []),
                               ([{**passing, "name": "license/cla-extra"}], []),
                               ([], [{"context": "license/cla", "state": "failure", "sha": head},
                                     {"context": "license/cla", "state": "success", "sha": head}])):
            with self.subTest(runs=runs, statuses=statuses):
                self.assertFalse(sd_repo_policy.cla_passed(runs, statuses, head))

    def test_bot_order_names_the_first_bot_without_a_review_of_the_head(self):
        head = "a" * 40
        reviews = [{"user": {"login": "Scanner[bot]"}, "state": "COMMENTED", "commit_id": head,
                    "submitted_at": "2026-09-19T20:00:00Z"},
                   {"user": {"login": "linter[bot]"}, "state": "COMMENTED", "commit_id": "b" * 40,
                    "submitted_at": "2026-09-19T20:01:00Z"}, None]
        self.assertEqual(sd_repo_policy.pending_bot(["linter[bot]", "scanner[bot]"], reviews, head),
                         "linter[bot]")
        reviews.append({"user": {"login": "linter[bot]"}, "state": "APPROVED", "commit_id": head,
                        "submitted_at": "2026-09-19T20:02:00Z"})
        # sd:12420: scanner reviewed before linter, out of turn; it must review again after linter.
        self.assertEqual(sd_repo_policy.pending_bot(["linter[bot]", "scanner[bot]"], reviews, head),
                         "scanner[bot]")
        reviews.append({"user": {"login": "scanner[bot]"}, "state": "COMMENTED", "commit_id": head,
                        "submitted_at": "2026-09-19T20:03:00+00:00"})
        self.assertIsNone(sd_repo_policy.pending_bot(["linter[bot]", "scanner[bot]"], reviews, head))

    def test_bot_order_reads_review_time_not_list_position(self):
        """sd:12420: the turn is the time GitHub stamps a review submitted, compared as an instant across
        offsets; list position breaks a tie only. A review with no, a naive or a malformed time has no
        turn, so it holds rather than passes."""
        head, order = "a" * 40, ["linter[bot]", "scanner[bot]"]

        def bot(login, when):
            return {"user": {"login": login}, "state": "COMMENTED", "commit_id": head, "submitted_at": when}

        # Listed scanner first, but stamped after linter once the offset is applied.
        self.assertIsNone(sd_repo_policy.pending_bot(
            order, [bot("scanner[bot]", "2026-09-19T14:05:00-06:00"), bot("linter[bot]", "2026-09-19T20:00:00Z")],
            head))
        # The same second: list order decides, linter listed first passes, scanner first holds.
        same = "2026-09-19T20:00:00Z"
        self.assertIsNone(sd_repo_policy.pending_bot(order, [bot("linter[bot]", same), bot("scanner[bot]", same)],
                                                     head))
        self.assertEqual(sd_repo_policy.pending_bot(
            order, [bot("scanner[bot]", same), bot("linter[bot]", same)], head), "scanner[bot]")
        for when in (None, "", "2026-09-19T20:00:00", "yesterday", 1700000000, ["x"], "2026-09-19T20:00:00Z\n"):
            with self.subTest(when=when):
                self.assertEqual(sd_repo_policy.pending_bot(["linter[bot]"], [bot("linter[bot]", when)], head),
                                 "linter[bot]")

    def test_an_out_of_turn_review_is_told_from_no_review(self):
        """sd:12420 review: a bot that reviewed the head before the bot it follows waits on a new review a
        retry never asks for, so the caller must tell it from one that has not reviewed at all."""
        head, order = "a" * 40, ["linter[bot]", "scanner[bot]"]

        def bot(login, when, commit=head, state="COMMENTED"):
            return {"user": {"login": login}, "state": state, "commit_id": commit, "submitted_at": when}

        early = bot("Scanner[bot]", "2026-09-19T19:00:00Z")
        linter = bot("linter[bot]", "2026-09-19T20:00:00Z")
        self.assertEqual(sd_repo_policy.pending_bot(order, [early, linter], head), "scanner[bot]")
        self.assertTrue(sd_repo_policy.reviewed_out_of_turn("scanner[bot]", [early, linter], head))
        for reviews in ([linter], [linter, bot("scanner[bot]", "2026-09-19T19:00:00Z", "b" * 40)],
                        [linter, bot("scanner[bot]", "2026-09-19T19:00:00Z", state="PENDING")],
                        [linter, bot("scanner[bot]", None)], [linter, None, "junk"]):
            with self.subTest(reviews=reviews):
                self.assertFalse(sd_repo_policy.reviewed_out_of_turn("scanner[bot]", reviews, head))

    def test_a_human_approval_counts_only_after_the_last_bot(self):
        """sd:12420: under review.bot_order a human approval counts only when submitted after the last bot's
        turn; one given before, or while a bot waits, does not."""
        head, order = "a" * 40, ["linter[bot]", "scanner[bot]"]

        def review(login, when, state="APPROVED", kind="User"):
            return {"user": {"login": login, "type": kind}, "state": state, "commit_id": head, "submitted_at": when}

        early = review("reviewer-a", "2026-09-19T19:00:00Z")
        bots = [review("linter[bot]", "2026-09-19T20:00:00Z", "COMMENTED", "Bot"),
                review("scanner[bot]", "2026-09-19T20:01:00Z", "COMMENTED", "Bot")]
        self.assertEqual(sd_repo_policy.approvals([early, *bots], head), ["reviewer-a"], "no order: as before")
        self.assertEqual(sd_repo_policy.approvals([early, *bots], head, order), [])
        self.assertEqual(sd_repo_policy.approvals([early, bots[0]], head, order), [], "a bot still waits")
        late = review("reviewer-b", "2026-09-19T20:02:00Z")
        self.assertEqual(sd_repo_policy.approvals([early, *bots, late], head, order), ["reviewer-b"])
        again = review("reviewer-a", "2026-09-19T20:03:00Z")
        self.assertEqual(sd_repo_policy.approvals([early, *bots, late, again], head, order),
                         ["reviewer-a", "reviewer-b"])

    def test_a_copilot_review_under_any_login_alias_takes_its_turn(self):
        """sd:13575: GitHub posts a Copilot review under any of its logins, so a `bot_order` naming one
        reads the others as the same reviewer; no second request is owed. Another bot stays exact."""
        head, earlier = "a" * 40, "2026-09-19T20:00:00Z"

        def bot(login, when):
            return {"user": {"login": login}, "state": "COMMENTED", "commit_id": head, "submitted_at": when}

        for named in sd_repo_policy.COPILOT_LOGINS:
            for posted in ("Copilot", "copilot-pull-request-reviewer",
                           "copilot-pull-request-reviewer[bot]"):
                with self.subTest(named=named, posted=posted):
                    order = ["linter[bot]", named]
                    reviews = [bot("linter[bot]", earlier), bot(posted, "2026-09-19T20:01:00Z")]
                    self.assertIsNone(sd_repo_policy.pending_bot(order, reviews, head))
                    self.assertEqual(sd_repo_policy.approvals(
                        [*reviews, {**bot("reviewer-a", "2026-09-19T20:02:00Z"), "state": "APPROVED"}],
                        head, order), ["reviewer-a"])
        self.assertEqual(sd_repo_policy.pending_bot(
            ["linter[bot]", "copilot"], [bot("linter[bot]", earlier), bot("copilot-extra", earlier)], head),
            "copilot")
        self.assertEqual(sd_repo_policy.pending_bot(["scanner[bot]"], [bot("copilot", earlier)], head),
                         "scanner[bot]")

    def test_a_dco_check_is_no_cla(self):
        """sd:12016 review: a DCO check certifies each commit's origin, not a signed CLA, so its pass
        holds no CLA requirement, as a check run or as a status."""
        head = "a" * 40
        for name in ("dco", "DCO"):
            with self.subTest(name=name):
                self.assertFalse(sd_repo_policy.cla_passed(
                    [{"name": name, "head_sha": head, "status": "completed", "conclusion": "success"}], [], head))
                self.assertFalse(sd_repo_policy.cla_passed(
                    [], [{"context": name, "state": "success", "sha": head}], head))
        self.assertNotIn("dco", sd_repo_policy.CLA_CHECKS)

    def test_an_unsubmitted_bot_review_is_no_review(self):
        """sd:12016 review: a PENDING review is a draft nobody else sees, so it does not let the merge
        past its bot."""
        head = "a" * 40
        reviews = [{"user": {"login": "linter[bot]"}, "state": "PENDING", "commit_id": head}]
        self.assertEqual(sd_repo_policy.pending_bot(["linter[bot]"], reviews, head), "linter[bot]")
        reviews.append({"user": {"login": "linter[bot]"}, "state": "COMMENTED", "commit_id": head,
                        "submitted_at": "2026-09-19T20:00:00Z"})
        self.assertIsNone(sd_repo_policy.pending_bot(["linter[bot]"], reviews, head))

    def test_extreme_values_are_refused_not_raised(self):
        for value in ([], "x", None, 1, {"review": []}, {"review": {"human": True}}, {"review": {"human": 10 ** 30}},
                      {"commit_convention": {"footer": "("}}, {"commit_convention": {"line_max": float("inf")}},
                      {"commit_convention": {"title_max": 0}}, {"links": "x"}, {"ci": []},
                      {"commit_convention": {"aliases": {"a": 1}}}, {"review": {"reviewers": [""]}},
                      {"runtime_data": "data/**"}, {"runtime_data": [" "]}, {"runtime_data": [1]}):
            with self.subTest(value=value):
                self.assertTrue(sd_repo_policy.problems(value))


JENKINS = {"provider": "jenkins", "url": "http://127.0.0.1:10168", "job": "team/repo/PR-{pr}"}
HEAD = "a" * 40


def answering(*bodies):
    """A urlopen double that answers each poll with the next body; an exception body is raised."""
    calls = []

    def opener(address, timeout):
        calls.append(address)
        body = bodies[min(len(calls), len(bodies)) - 1]
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(json.dumps(body).encode())
    opener.calls = calls
    return opener


def build(result, sha=HEAD, building=False):
    return {"number": 7, "result": result, "building": building, "url": "http://jenkins/7/",
            "actions": [{}, {"lastBuiltRevision": {"SHA1": sha}}]}


class UnquotedRefusal(unittest.TestCase):
    """Review of sd:13357: `quote=False` is for an answer that is stored or sent on, so a refusal names the
    rule each message broke and no text of the message or of `values`."""

    CONVENTION = {"types": ["fix", "doc"], "aliases": {"docs": "doc"}, "body": "required", "title_max": 40,
                  "line_max": 60, "footer": r"^Ref: LOG-\d+$", "attribution": "none",
                  "trailers": ["Ref: {jira}", "Signed-off-by: {author}"]}

    def test_a_refusal_holds_the_marker_from_no_part_of_the_message(self) -> None:
        mark = "zqsecretqz"
        values = {"jira": [f"{mark.upper()}-1"], "author": [f"{mark} <{mark}@example.test>"]}
        messages = [
            f"{mark}: words", f"{mark}", f"fix({mark}): words", f"fix: {mark}", f"fix: {mark} " + "w" * 60,
            f"docs: {mark}", f"{mark}({mark})!: {mark}", f"fix: words\n\n{mark} " + "w" * 80,
            f"fix: words\n\n{mark}\n\nRef: {mark}", f"fix: words\n\nWhy.\n\nSigned-off-by: {mark} <{mark}@x.test>",
            f"fix: words\n\nWhy.\n\nCo-Authored-By: {mark} <{mark}@example.test>", f"fix: words\n\nRef: LOG-1 {mark}",
            "", f"\n{mark}", f"fix: \u00e9{mark}\n\n```\n{mark}\n```\n", f"fix:{mark}", f"{mark}: " + "w" * 5000,
        ]
        for message in messages:
            with self.subTest(message=message[:40]):
                with self.assertRaises(sd_repo_policy.ConventionRefused) as refused:
                    sd_repo_policy.check_message(message, self.CONVENTION, values, quote=False)
                self.assertNotIn(mark, str(refused.exception).lower())

    def test_the_quoted_refusal_still_names_the_type(self) -> None:
        with self.assertRaisesRegex(sd_repo_policy.ConventionRefused, "type 'chore' is not one of fix, doc"):
            sd_repo_policy.check_message("chore: words\n\nWhy.\n\nRef: LOG-1", {**self.CONVENTION, "trailers": []})


class Release(unittest.TestCase):
    """sd:6881, sd:7014. `release` takes the tag's `verify` and the deploy bump's repository, file and key."""

    def test_the_release_key_takes_a_verify_command(self):
        self.assertEqual(sd_repo_policy.problems({"release": {}}), [])
        self.assertEqual(sd_repo_policy.problems({"release": {"verify": "make smoke"}}), [])
        for release, problem in (([], "release is a JSON object"), ({"verify": ""}, "release: verify is a non-empty string"),
                                 ({"verify": 1}, "release: verify is a non-empty string"),
                                 ({"tag": "v1"}, "release: unknown key(s) tag")):
            with self.subTest(release=release):
                self.assertEqual(sd_repo_policy.problems({"release": release}), [f"the policy declaration: {problem}"])

    def test_a_deploy_repository_file_and_key_are_declared_together(self):
        deploy = {"deploy_repo": "~/repos/org/deploy", "file": "values.yaml", "key": "image.tag"}
        self.assertEqual(sd_lib.declaration_problems("policy", {"release": {**deploy, "verify": "make smoke"}}), [])
        for release in ({"deploy_repo": "~/repos/org/deploy"}, {"file": "values.yaml"}, {"key": "image.tag"},
                        {"deploy_repo": "~/repos/org/deploy", "file": "values.yaml"}):
            with self.subTest(release=release):
                self.assertEqual(sd_lib.declaration_problems("policy", {"release": release}),
                                 ["the policy declaration: release: deploy_repo, file and key are declared together"])
        self.assertEqual(sd_lib.declaration_problems("policy", {"release": {**deploy, "key": " "}}),
                         ["the policy declaration: release: key is a non-empty string"])


class JenkinsWait(unittest.TestCase):
    """sd:6880. `sd-ship merge` waits on the Jenkins job the policy names, bound to the head SHA."""

    def test_the_ci_key_takes_jenkins_with_its_url_and_job(self):
        self.assertEqual(sd_repo_policy.problems({"mode": "org", "ci": JENKINS}), [])
        for ci in ({"provider": "circle", "url": "http://x", "job": "j"}, {"provider": "jenkins", "job": "j"},
                   {"provider": "jenkins", "url": "ftp://x", "job": "j"}, {**JENKINS, "token": "x"}):
            with self.subTest(ci=ci):
                self.assertTrue(sd_repo_policy.problems({"ci": ci}))
        self.assertIn("ci=jenkins", sd_repo_policy.summary({"mode": "org", "ci": JENKINS}))

    def test_the_test_key_takes_a_recipe(self):
        """sd:6882. `test` is setup and teardown commands and the env names the checks need."""
        self.assertEqual(sd_repo_policy.problems({"test": {"setup": "make db", "env": ["DB_URL"], "teardown": "x"}}), [])
        for test in ({"setup": ""}, {"setup": 1}, {"env": "DB_URL"}, {"env": ["1X"]}, {"env": ["A B"]},
                     {"before": "x"}, []):
            with self.subTest(test=test):
                self.assertTrue(sd_repo_policy.problems({"test": test}))

    def test_the_job_path_names_each_folder_and_the_pull_request(self):
        self.assertEqual(sd_ship_jenkins.job_url(JENKINS, 12),
                         "http://127.0.0.1:10168/job/team/job/repo/job/PR-12")

    def test_unreachable_jenkins_is_not_green(self):
        for error in (urllib.error.URLError("Connection refused"), urllib.error.HTTPError("u", 403, "x", {}, None),
                      ValueError("not JSON")):
            with self.subTest(error=error):
                with self.assertRaises(sd_ship_jenkins.Refusal) as caught:
                    sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=0, opener=answering(error))
                self.assertEqual(caught.exception.workflow["blocker"]["code"], "ci_unreachable")
                self.assertIn("sdm-login", str(caught.exception.workflow))

    def test_a_green_build_counts_only_for_the_head_it_built(self):
        other = {"builds": [build("SUCCESS", sha="b" * 40)]}
        with self.assertRaises(sd_ship_jenkins.Refusal) as caught:
            sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=0, opener=answering(other))
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "ci_missing")
        green = {"builds": [build("SUCCESS", sha="b" * 40), build("SUCCESS")]}
        self.assertEqual(sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=0, opener=answering(green))["number"], 7)

    def test_a_sha_that_only_contains_the_head_is_not_the_head(self):
        """Review of build 317: a substring match accepted SHA1 'b' + head + 'c' and any field echoing the head."""
        padded = build("SUCCESS", sha="b" + HEAD + "c")
        echoed = {**build("SUCCESS", sha="c" * 40), "actions": [{"causes": [{"shortDescription": HEAD}]}]}
        pulled = {**build("SUCCESS", sha="c" * 40), "actions": [{"revision": {"hash": "d" * 40, "pullHash": HEAD}}]}
        for builds, found in (([padded], None), ([echoed], None), ([pulled], 7)):
            with self.subTest(builds=builds):
                self.assertEqual((sd_ship_jenkins.head_build(JENKINS, 1, HEAD, answering({"builds": builds}))
                                  or {}).get("number"), found)

    def test_a_running_build_is_polled_until_it_ends(self):
        opener, slept = answering({"builds": [build(None, building=True)]}, {"builds": [build("FAILURE")]}), []
        with self.assertRaises(sd_ship_jenkins.Refusal) as caught:
            sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=600, opener=opener, sleep=slept.append)
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "ci_not_passing")
        self.assertEqual((len(opener.calls), slept), (2, [sd_ship_jenkins.POLL_SECONDS]))

    def test_a_build_still_running_at_the_end_of_the_wait_is_pending(self):
        with self.assertRaises(sd_ship_jenkins.Refusal) as caught:
            sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=0,
                                       opener=answering({"builds": [build(None, building=True)]}))
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "ci_pending")

    def test_a_job_not_indexed_yet_is_missing_not_running_or_unreachable(self):
        """sd:15330: `ci_pending` made the lane row read `waits on PR`, checks running, with no build to wait for."""
        with self.assertRaises(sd_ship_jenkins.Refusal) as caught:
            sd_ship_jenkins.wait_green(JENKINS, 1, HEAD, wait_seconds=0,
                                       opener=answering(urllib.error.HTTPError("u", 404, "x", {}, None)))
        self.assertEqual(caught.exception.workflow["blocker"]["code"], "ci_missing")


class MergeAndCiKeys(unittest.TestCase):
    """pack sd:7366 slice 1: `policy.merge` (ask|auto) and `policy.ci.provider` (github|local|jenkins)."""

    def test_the_two_keys_read_and_their_odd_values_are_refused(self):
        for good in ({"merge": "ask"}, {"merge": "auto"}, {"ci": {"provider": "github"}}, {"ci": {"provider": "local"}},
                     {"mode": "org", "merge": "ask", "ci": {"provider": "local"}},
                     {"ci": {"provider": "jenkins", "url": "https://ci.example.test", "job": "j/PR-{pr}"}}):
            with self.subTest(good=good):
                self.assertEqual(sd_repo_policy.problems(good), [])
        self.assertEqual(sd_repo_policy.problems({"mode": "external", "merge": "auto"}),
                         ["the policy declaration: merge is ask in a external repository; auto is for managed ones "
                          "only (note #34749)"])
        self.assertEqual(sd_repo_policy.effective(None)["merge"], "ask")
        self.assertEqual(sd_repo_policy.effective({"mode": "org"})["merge"], "ask")

    def test_odd_inputs_are_refused_by_name_and_never_raise(self):
        """Property: every odd value of either key, at any nesting, is a named problem, not an exception."""
        odd = [None, "", "AUTO", "manual", "yes", 0, 1, True, -0.0, 1e308, float("inf"), [], ["auto"], {},
               {"merge": "auto"}, "a" * 5000]
        for value in odd:
            for policy in ({"merge": value}, {"ci": {"provider": value}}, {"ci": value}):
                with self.subTest(policy=policy):
                    found = sd_repo_policy.problems(policy)
                    if policy.get("ci") == {}:
                        self.assertEqual(found, [])
                    else:
                        self.assertTrue(found, policy)
        for junk in (None, [], "policy", 1, {"merge": {"merge": {"merge": "auto"}}}):
            with self.subTest(junk=junk):
                self.assertTrue(sd_repo_policy.problems(junk if not isinstance(junk, dict) else junk))

    def test_a_policy_of_row_settings_only_prints_no_session_line(self):
        """The backfill gives 27 rows a policy of `merge` and `ci` alone; the session line stays as it was."""
        self.assertEqual(sd_repo_policy.summary({"merge": "auto", "ci": {"provider": "local"}}), "")
        line = sd_repo_policy.summary({"issues": "read", "merge": "auto", "ci": {"provider": "local"}})
        self.assertEqual(line, sd_repo_policy.summary({"issues": "read"}))
        self.assertIn("ci=jenkins", sd_repo_policy.summary(
            {"ci": {"provider": "jenkins", "url": "https://ci.example.test", "job": "j"}}))


class NoColumnReaders(unittest.TestCase):
    """pack sd:7366 failure table row "S1 readers switch": no code under `bin`,
    `lib` or `dashboard` reads `repo.runner_merge` or `repo.ci`; each reads the
    policy (`policy_merge`, `policy_ci`, `MERGE_SQL`, `CI_SQL`). Prose and
    docstrings are slice 2's; this reads SQL strings and row reads only."""

    ROOT = pathlib.Path(__file__).resolve().parents[1]
    #: `repo.ci` in SQL, `runner_merge` in any SQL string, a row read of either column.
    SQL = __import__("re").compile(r"\b(SELECT|WHERE|JOIN|UPDATE|INSERT)\b")
    ROWISH = {"row", "registered", "repo", "own", "lender", "found", "result"}

    def _sources(self):
        for top in ("bin", "lib", "dashboard"):
            for path in sorted((self.ROOT / top).rglob("*")):
                if not path.is_file() or "tests" in path.relative_to(self.ROOT).parts or path.suffix not in ("", ".py"):
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                if path.suffix == ".py" or text.startswith("#!") and "python" in text.partition("\n")[0]:
                    yield path, text

    def test_no_column_readers(self):
        import ast
        import re
        found = []
        for path, text in self._sources():
            tree = ast.parse(text)
            docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                          if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                          and node.body and isinstance(node.body[0], ast.Expr)
                          and isinstance(node.body[0].value, ast.Constant)}
            where = path.relative_to(self.ROOT)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                    # A write is not a read: the dual write's SET names both columns until slice 2.
                    sql = node.value.partition(" WHERE ")[2] if node.value.startswith("UPDATE repo SET") else node.value
                    if self.SQL.search(node.value) and (re.search(r"\brunner_merge\b", sql)
                                                        or re.search(r"\brepo\.ci\b", sql)
                                                        or re.search(r"\bSELECT\b[^;]*\bci\b[^;]*\bFROM repo\b", sql)
                                                        or re.search(r"\bci\s*(=|<>|!=|IN\b)", sql)):
                        found.append(f"{where}:{node.lineno} SQL {node.value[:60]!r}")
                if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                    key = node.slice.value
                    target = node.value.id if isinstance(node.value, ast.Name) else None
                    if key == "runner_merge" or (key == "ci" and target in self.ROWISH):
                        found.append(f"{where}:{node.lineno} row[{key!r}]")
                if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant)
                        and node.left.value in ("runner_merge", "ci") and isinstance(node.ops[0], ast.In)
                        and isinstance(node.comparators[0], ast.Call)
                        and getattr(node.comparators[0].func, "attr", None) == "keys"):
                    found.append(f"{where}:{node.lineno} {node.left.value!r} in ...")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
