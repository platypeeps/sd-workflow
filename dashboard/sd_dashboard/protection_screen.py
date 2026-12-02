"""Branch protection's columns, which Health and the GitHub page's Protection view read.

The gap ids are the ones `sd-status` prints for one repository. The v1
screen that drew them was removed in sd:11307.
"""

GAPS = (
    ("enforce_admins", "Admins"),
    ("required_checks", "Checks"),
    ("strict", "Strict"),
    ("required_not_produced", "Req. not produced"),
    ("produced_not_required", "Prod. not required"),
    ("reviews", "Reviews"),
    ("bypass", "Bypass"),
)
#: Read from the row's `merge_settings` list. The last two are the fleet
#: baseline (sd:1741): a repository another owner holds carries neither, so
#: its two cells read as not applicable. The required check is `ci`, or
#: `sd/local-gate` under `repo.ci = local`, so each cell names its own (sd:2509).
FLAGS = (("squash_message", "Squash message"), ("rebase_merge", "Rebase merge"),
         ("protection_source", "Classic protection"), ("required_check", "Required check"))

#: Which gap columns a status can answer. `unprotected` has no admins rule to
#: be exempt from, no checks to be strict about, no contexts to compare and
#: no ruleset to bypass; those cells read as not applicable rather than as
#: passing.
APPLICABLE = {
    "protected": frozenset(gap for gap, _ in GAPS),
    "unprotected": frozenset({"required_checks", "reviews"}),
    "unknown": frozenset(),
}
ORDER = {"unprotected": 0, "unknown": 1, "protected": 2}
