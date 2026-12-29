"""What a cron job's file states, read as text (sd:16400). Every job here is invented."""

from __future__ import annotations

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

    def test_an_open_quote_is_no_answer(self):
        with self.assertRaisesRegex(ValueError, "a quote opened on line 2 is never closed"):
            job_file.read('# Review by: 2027-01-01\nJOB_PROMPT="never ends\n# Done when: x\n')


if __name__ == "__main__":
    unittest.main()
