"""What a cron job's file states, read as text (sd:16400). Every job here is invented."""

from __future__ import annotations

import os
import subprocess
import sys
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
        job = job_file.read("A=one\nB=\"$A ${A}x $AB \\$A $LATER\"\nC='$A'\nD=$A/two\nLATER=x\nA+=\" more\"\n")
        self.assertEqual(job.values, {"A": "one more", "B": "one onex $AB $A $LATER", "C": "$A", "D": "one/two", "LATER": "x"})

    def test_a_command_splits_into_the_words_of_each_simple_command(self):
        one, many = job_file.ONE, job_file.MANY
        for text, want in {
            "a 'b c' \"d;e\" f\\ g '' ';'; h|i && j\nk": [["a", "b c", "d;e", "f g", "", ";"], ["h"], ["i"], ["j"], ["k"]],
            "a 5 >x 6>y 7 2>&1 <<<z &>w b#c # d; e": [["a", "5", "7", "b#c"]],
            'a "$B" $C "$@" \\$D \'$E\' "${F:-g}h" $((1 + 2))': [["a", one, many, many, "$D", "$E", one + "h", many]],
            'a "$(b "c ) d" | e)" f; (g; h) >i': [["b", "c ) d"], ["e"], ["a", one, "f"], ["g"], ["h"]],
            """a "b$" "c$ d" "$'e'" f$ $""": [["a", "b$", "c$ d", "$'e'", "f$", "$"]],
            'a $(($(b c) + (2 * D))) "$((1))"': [["b", "c"], ["a", many, one]], "a $((b c) | (d e))": [["b", "c"], ["d", "e"], ["a", many]],
            'a ${B:+"$B"} "${B:-"c }"}"': [["a", many, one]],
            "a \\\nb": [["a", "b"]], "": [], " \n": [],
            "case x in y|z) a ;; esac; b": [["case", "x", "in", "y"], ["z"], ["a"], ["esac"], ["b"]],
            "if a; then case $B in\ny) c \"$(case d in e) f;; esac)\" ;;\nesac; fi": [["if", "a"], ["then", "case", many, "in"], ["y"], ["case", "d", "in", "e"], ["f"], ["esac"], ["c", one], ["esac"], ["fi"]],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(job_file.commands(text), want)

    def test_a_command_whose_words_cannot_be_told_is_no_answer(self):
        for text, why in {"a 'b": "quote", 'a "b': "quote", "a `b`": "backtick", "a <<E\nb\nE": "heredoc", "a <(b)": "redirection", "a >": "redirection", "a $(b": "parenthesis", "a) b": "parenthesis", "case x in y) a;; esac)": "parenthesis", "case x in y) a `b`;; esac": "backtick",
                          "a $'b'": r"a \$ form", 'a "${b:-"$(c)"}"': r"a \$ form", "a $((`b` + 1))": "backtick", "a $((b": "parenthesis", "(" * 5000: "too deep"}.items():
            with self.subTest(text=text[:20]), self.assertRaisesRegex(ValueError, why):
                job_file.commands(text)

    def test_a_file_with_a_heredoc_is_no_answer(self):
        """Its text is no setting and no header, and quotes in it do not pair."""
        for start in ("JOB_PROMPT=$(cat <<EOF", 'JOB_PROMPT="$(cat <<EOF', 'JOB_PROMPT="$(cat "$HOME/a" <<-EOF',
                      "JOB_PROMPT=`cat <<EOF", 'JOB_PROMPT="`cat <<EOF', "cat <<'EOF' >x"):
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "heredoc"):
                job_file.read(f"# Mine.\n{start}\n# Review by: 2030-01-01\nJOB_MODEL=X\nsay \"hi\"\nEOF\n")

    def test_two_less_than_signs_in_a_text_are_no_heredoc(self):
        job = job_file.read('# a << b\nA="b << c"\nB=\'d <<E\'\nread -r C <<<x\nD="$(e)"\n')
        self.assertEqual(job.values, {"A": "b << c", "B": "d <<E", "D": job_file.RUN})

    def test_the_words_inside_a_substitution_are_no_settings(self):
        """Quotes pair anew in each `$( )`, and its output is known only to a run."""
        inner = "\nJOB_MODEL=X\n# Review by: 2030-01-01\nend"
        for value in (f"""\"$(printf '%s' "say:{inner}")\"""", f"""$(printf '%s' "say:{inner}")""", f"""\"a $(b "$(c "d{inner}")" (e)) f\"""", f"`b '{inner}'`", f"\"`b '{inner}'`\""):
            with self.subTest(value=value):
                job = job_file.read(f"A={value}\nB=1\n")
                self.assertEqual((sorted(job.values), job.headers, "X" in job.values["A"], job.values["B"]), (["A", "B"], {}, False, "1"))
        self.assertEqual(job_file.read("""A="x $(y "z") w"\nB=$((1 + 2))s\n""").values, {"A": f"x {job_file.RUN} w", "B": f"{job_file.RUN}s"})
        for text in ("A=$(b", "A=`b", 'A="$(b "c)"\n', "A=(b c)\n", "A=" + "$(" * 9 + ")" * 9):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "not told|never closed"):
                job_file.read(text)

    def test_a_comment_in_a_substitution_does_not_end_it(self):
        """bash skips the comment, so its parenthesis is no end and the words after it are no settings."""
        for text in ("OUT=$(echo ok # 1)\nJOB_TIMEOUT=0; echo ok)\nJOB_COMMAND=true\n",
                     "echo $(echo ok # it's 1)\nJOB_TIMEOUT=0; echo ok)\nJOB_COMMAND=true\n",
                     "OUT=$(# 1)\nJOB_TIMEOUT=0; (echo a#b # 2)\n) )\nJOB_COMMAND=true\n",
                     "$(echo true)JOB_TIMEOUT=0\nJOB_COMMAND=true\n"):
            with self.subTest(text=text):
                self.assertEqual({k: v for k, v in job_file.read(text).values.items() if k != "OUT"}, {"JOB_COMMAND": "true"})
        for text in ("echo $(a\nJOB_TIMEOUT=0\n", "echo $(a # b)\nJOB_TIMEOUT=0\n", "echo `a\nJOB_TIMEOUT=0\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "not told"):
                job_file.read(text)

    def test_a_substitution_with_no_end_is_refused_at_once(self):
        """Each `$( )` after it matched in two ways, so 22 of them took 4 seconds and each more one doubled that."""
        code = "import sys; from sd_db import job_file\ntry: job_file.read(sys.argv[1])\nexcept ValueError: print('refused')"
        for text in ("A=$(b\n" + "x $(c d)\n" * 60, 'A="$(b ' + "$(c $(d)) " * 60):
            with self.subTest(text=text[:9]):
                ran = subprocess.run([sys.executable, "-c", code, text], capture_output=True, text=True, timeout=20, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
                self.assertEqual(ran.stdout, "refused\n", ran.stderr)

    def test_a_value_set_where_it_may_not_run_is_not_known(self):
        """Its value is its own name, as for a variable the file does not set; the lines outside keep theirs."""
        for text in ("if false; then A=1; fi\n", "if false; then\nA=1\nfi\n", "false && A=1\n", "false &&\nA=1\n", "for x in; do\nif x; then :; fi\nA=1\ndone\n",
                     "case x in\ny)\nA=1\n;;\nesac\n", "f() {\nA=1\n}\n", "(\nA=1\n)\n", "A=1 true\n", "echo A=1\n", "echo \\\nA=1\n", "while false; do\nA=1; done\n", "false && # b\nA=1\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=0\n{text}").values, {"A": "$A"})
        kept = job_file.read("if a; then b; fi\nA=1 # c\nfor x in y; do { z; }; done\nB=2; C=3\n").values
        self.assertEqual((kept["A"], kept["B"]), ("1", "2"))

    def test_a_setting_after_a_semicolon_is_the_files_own(self):
        for text in ("B=1; A=1\n", "B='x;y'; A=1; C=3 # c\n", "B=1 ; export A=1\n", "set -u; A=1\n", "false && B=1; A=1\n", "false &&\nB=1; A=1\n", "if x; then B=1; fi; A=1\n", "\\\nA=1\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=0\n{text}").values["A"], "1")
        for text in ("true; false && A=1\n", "echo ';' A=1\n", "echo \\; A=1\n", "B=1; if x; then A=1; fi\n", "B=1; A=1 true\n", "true |&\nA=1\n", "true |\nexport A=1\n", "false || # c\n\nA=1\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=0\n{text}").values["A"], "$A")

    def test_a_subshell_on_one_line_ends_there(self):
        """Its `)` closes it, so the settings after it are the file's own; the `)` of a case pattern closes nothing."""
        for text in ("( true )\n", "(cd /x && b)\n", "(b;)\n", "((n++))\n", "f () { b; }\n", "x=1; (b) && c\n", "case x in (y) b ;; esac\n", "(case x in y) b ;; esac)\n", 'echo "$(b)" | (c "d")\n'):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=0\n{text}A=1\n").values["A"], "1")
        for text in ("case x in\ny) A=1 ;;\nesac\n", "if x; then (b); A=1; fi\n", "( f() { b; }\nA=1\n)\n", "( (b)\nA=1\n)\n", "(\ncase x in\ny) b ;;\nesac\nA=1\n)\n", "(A=1)\n", "( A=1 )\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=0\n{text}").values["A"], "$A")

    def test_a_setting_the_file_unsets_is_not_set(self):
        for text in ("unset A\n", "unset A", "unset -v B A # c\n", "true; unset A; C=1\n", "if x; then b; fi\nunset A\n", "unset A\n# c\n", "A=2\nunset A\nC='d'\n", "unset B \\\n  A\n"):
            with self.subTest(text=text):
                self.assertNotIn("A", job_file.read(f"A=1\n{text}").values)
        self.assertEqual(job_file.read("A=1\nB=$A\nunset A\nA+=2\n").values, {"A": "2", "B": "1"})
        for text in ("if x; then unset A; fi\n", "x && unset A\n", "unset A && x\n", "(unset A)\n", "f() {\nunset A\n}\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=1\n{text}").values, {"A": "$A"})
        for text in ("unset AB\n", "unset -f A\n", "echo 'unset A'\n", "# unset A\n", "x-unset A\n", "if x; then unset B; fi\n"):
            with self.subTest(text=text):
                self.assertEqual(job_file.read(f"A=1\n{text}").values, {"A": "1"})
        for text in ('unset "A"\n', "unset B 'A'\n", "unset $NAMES\n", "unset A[1]\n", "unset A#c\n", "unset A#c d\n", "unset B A#\n", "unset -v A#c; B=1\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "the names of an unset on line 2 are not told"):
                job_file.read(f"A=1\n{text}")

    def test_a_case_inside_a_substitution_is_refused(self):
        """The `)` of its pattern looks like the substitution's end, so its settings would count as the file's."""
        for text in ("B=$(case x in x)\nA=0; echo ok;; esac)\n", 'B="$(true; case x in x)\nA=0;; esac)"\n', "echo $(case x in x)\nA=0;; esac)\n",
                     *(f"B=$({lead} case x in x)\nA=0;; esac{end})\n" for lead, end in (("{", "; }"), ("!", ""), ("time", ""), ("if", "; then :; fi"))),
                     "B=$(case x\nin x)\nA=0;; esac)\n", "B=\"${C:-$({ case x in x)\nA=0;; esac; })}\"\n", "B=$(ca\\\nse x in x)\nA=0;; esac)\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "the end of a substitution on line 1 is not told"):
                job_file.read(text)
        self.assertEqual(job_file.read('A="$(date), in case x is in y"\n').values, {"A": "$_, in case x is in y"})

    def test_a_word_split_over_two_lines_is_refused(self):
        """Bash joins `i\\` and `f` into the word that opens a branch, so A may not be set."""
        with self.assertRaisesRegex(ValueError, "a word on line 2 is split over two lines"):
            job_file.read("A=0\ni\\\nf false; then\nA=1\nfi\n")
        self.assertEqual(job_file.read("A=x\\\ny\necho a \\\n  b\n").values, {"A": "xy"})

    def test_what_sourcing_the_file_runs_is_told(self):
        self.assertEqual(job_file.read("# a\nA='x y' # b\nJOB_PROMPT='x y'\nB=\"$(date)\"\nset -u; C=\\$\\(\n").own, "\nA='x y' \nJOB_PROMPT=x\n" 'B="$(date)"\nset -u; C=\\$\\(\n')

    def test_an_open_quote_is_no_answer(self):
        with self.assertRaisesRegex(ValueError, "a quote opened on line 2 is never closed"):
            job_file.read('# Review by: 2027-01-01\nJOB_PROMPT="never ends\n# Done when: x\n')


if __name__ == "__main__":
    unittest.main()
