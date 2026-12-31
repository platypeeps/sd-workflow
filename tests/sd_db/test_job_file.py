"""What a cron job's file states, read as text (sd:16400). Every job here is invented."""

from __future__ import annotations

import time
import unittest

from sd_db import job_file

WHOLE = r'''# Sorts the sample inbox.
#   Files one note per sender.
# Done when: the inbox is empty; "later" is a folder # not a state
# Review by: 2027-06-30
JOB_SCHEDULE="0 7 * * *"   # every morning
export JOB_TIMEOUT=20m
	JOB_DIR="$HOME/sample"/'in box'
JOB_ALLOWED_TOOLS='Read Bash(sample "x y":*)'
JOB_PROMPT="Say \"done\" for \$5, don't stop.
# Review by: 1999-01-01
# Done when: never
JOB_TIMEOUT=0
End with \`RESULT: ok\`."
JOB_DISALLOWED_TOOLS="Write $SHARED"  # and the shared list
'''


class TheJobFile(unittest.TestCase):
    def test_a_whole_file_reads_as_bash_reads_it(self):
        job = job_file.read(WHOLE)
        self.assertEqual(job.about, "Sorts the sample inbox. Files one note per sender.")
        self.assertEqual(job.values["JOB_SCHEDULE"], "0 7 * * *")
        self.assertEqual(job.values["JOB_DIR"], "$HOME/sample/in box")
        self.assertEqual(job.values["JOB_ALLOWED_TOOLS"], 'Read Bash(sample "x y":*)')
        self.assertEqual(job.values["JOB_DISALLOWED_TOOLS"], "Write $SHARED")

    def test_a_line_inside_a_prompt_is_the_prompts_text(self):
        """`# Review by:`, `# Done when:` and `JOB_TIMEOUT=0` in the prompt are neither a header nor a setting."""
        job = job_file.read(WHOLE)
        self.assertEqual(job.headers, {"Done when": 'the inbox is empty; "later" is a folder # not a state', "Review by": "2027-06-30"})
        self.assertEqual(job.values["JOB_TIMEOUT"], "20m")
        self.assertEqual(job.values["JOB_PROMPT"], 'Say "done" for $5, don\'t stop.\n# Review by: 1999-01-01\n# Done when: never\n'
                                                   'JOB_TIMEOUT=0\nEnd with `RESULT: ok`.')

    def test_no_header_and_an_empty_one_differ_from_a_value(self):
        self.assertEqual(job_file.read('JOB_COMMAND="true"\n').headers, {})
        self.assertEqual(job_file.read("# Done when:\n# Review by:   \n").headers, {"Done when": "", "Review by": ""})
        self.assertEqual(job_file.read(""), job_file.JobFile("", {}, {}))

    def test_the_last_of_two_lines_wins(self):
        job = job_file.read("# Done when: a\n# Review by: 2027-01-01\nJOB_TIMEOUT=1m\n# Done when: b\n# Review by: soon\nJOB_TIMEOUT=2m\n")
        self.assertEqual((job.headers, job.values), ({"Done when": "b", "Review by": "soon"}, {"JOB_TIMEOUT": "2m"}))

    def test_only_a_comment_at_the_start_of_a_line_is_the_jobs_own(self):
        job = job_file.read("A=x#y # Review by: 2027-01-01\n  # Done when: indented\n# Mine, not \"closed\n")
        self.assertEqual((job.about, job.headers, job.values), ('Mine, not "closed', {}, {"A": "x#y"}))

    def test_a_line_continued_in_a_string_joins(self):
        self.assertEqual(job_file.read('A="one \\\ntwo"\\\nthree\n').values, {"A": "one twothree"})

    def test_a_variable_the_file_sets_above_is_filled_in_as_bash_does(self):
        job = job_file.read("A=one\nB=\"$A ${A}x $AB \\$A $LATER\"\nC='$A'\nD=$A/two\nLATER=x\nE=${B:-$A}\n")
        self.assertEqual(job.values, {"A": "one", "B": "one onex $AB $A $LATER", "C": "$A", "D": "one/two", "LATER": "x", "E": "${B:-$A}"})

    def test_other_shell_in_the_file_leaves_no_setting_told(self):
        """sd:16539: each of these may set JOB_TIMEOUT, or not, and its end takes a shell to find."""
        for line in ("OUT=$(date)", 'OUT="$(date)"', "OUT=`date`", 'OUT="`date`"', "N=$((1 + 2))", "N=$[1 + 2]", 'OUT="${X:-$(date)}"', 'OUT="${JOB_TIMEOUT:=5m}"', "JOB_TIMEOUT=5m; B=1", "true; JOB_TIMEOUT=5m",
                     "JOB_TIMEOUT=5m;", "case x in\ny) JOB_TIMEOUT=5m ;;\nesac", "case x in\ny)\nJOB_TIMEOUT=5m\n;;\nesac", "if x; then\nJOB_TIMEOUT=5m\nfi", "false &&\nJOB_TIMEOUT=5m", "f() {\nJOB_TIMEOUT=5m\n}",
                     "(\nJOB_TIMEOUT=5m\n)", "JOB_TIMEOUT=5m true", "JOB_TIMEOUT+=5", "A=(b c)", "A=$'b'", "export A={b,c}", ". ./more.sh", "set -u", "unset -f A", 'unset "A"', "unset A#c", "i\\\nf x; then",
                     "cat <<EOF >x\nJOB_TIMEOUT=5m\nEOF", "JOB_PROMPT=$(cat <<EOF\nJOB_TIMEOUT=5m\nEOF\n)", 'A="never closed', "A='never closed", "A=b\r"):
            for text in (f"# Mine.\nJOB_TIMEOUT=1m\n{line}\n", f"# Mine.\nJOB_TIMEOUT=1m\n{line}\nJOB_COMMAND=true\n"):
                with self.subTest(text=text):
                    job = job_file.read(text)
                    self.assertEqual((job.about, job.values, job.unread), ("Mine.", {}, "line 3 of its file is more than a comment or a plain setting"))

    def test_a_comment_below_other_shell_may_be_its_text(self):
        """A header above it stands, unless the text below holds one that may replace it."""
        text = "# Mine.\n# Done when: a\n# Review by: 2027-01-01\ncat <<EOF\n# Review by: 2030-01-01\n# Not mine.\nEOF\n"
        job = job_file.read(text)
        self.assertEqual((job.about, job.headers), ("Mine.", {"Done when": "a"}))

    def test_shell_signs_inside_a_string_are_its_text(self):
        job = job_file.read("""A="b; c << d | (e) & \\$(f) \\`g\\`"\nB='$(h); `i`' # j; k $(l)\nC="^ok$"\n""")
        self.assertEqual((job.values, job.unread), ({"A": "b; c << d | (e) & $(f) `g`", "B": "$(h); `i`", "C": "^ok$"}, ""))

    def test_a_setting_the_file_unsets_is_not_set(self):
        for text in ("unset A\n", "unset A", "unset B A # c\n", "unset B \\\n  A\n", "export A\nunset A\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=1\n{text}"), job_file.JobFile("", {}, {}))
        self.assertEqual(job_file.read("A=1\nB=$A\nunset A\nC=$A\nexport B\n").values, {"B": "1", "C": "$A"})

    def test_one_plain_command_splits_into_its_words(self):
        one = job_file.ONE
        for text, want in {
            "a 'b c' \"d;e\" f\\ g '' ';' h#i\n": ["a", "b c", "d;e", "f g", "", ";", "h#i"],
            """a "$B" "${F:-$G/g}h" \\$D '$E' "b$" f$ $ "\\`" \\\n  "$@" """: ["a", one, one + "h", "$D", "$E", "b$", "f$", "$", "`", one],
            "": [], " \n": [],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(job_file.words(text), want)

    def test_any_other_command_is_no_answer(self):
        for text in ("a; b", "a;", "a\nb", "a && b", "a || b", "a | b", "a &", "(a)", "{ a; }", "a >b", "a 2>&1", "a <<E\nb\nE", "a `b`", 'a "`b`"', "a $(b)", 'a "$(b)"', "a $((1 + 2))", "a # b",
                     "case x in y) a ;; esac", "a 'b", 'a "b', "a $'b'", "a $B", "a x$B", "a ${B}", "a $@"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "more than one plain command|a variable outside quotes"):
                job_file.words(text)

    def test_a_long_file_that_does_not_match_is_refused_at_once(self):
        for text in ("A=" + "b" * 60000 + ";", 'A="' + "$b" * 30000, "A=" + "'b'" * 20000 + "(", "unset" + " a" * 30000 + ";", "A=" + "${b}" * 15000 + "`"):
            with self.subTest(text=text[:9]):
                start = time.monotonic()
                self.assertTrue(job_file.read(text).unread)
                self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()
