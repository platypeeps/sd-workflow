"""What an operator's answer does beyond recording it: the options that act on their item (sd:13023, sd:15300).

`workflow.rule_question`, the one answer path of the dashboard's Answer and `sd task note --answers`, reads them,
so every way of answering acts the same way.
"""

from __future__ import annotations

import re

from .writes import MARKED, parse

#: The question the mail plugin's realm sweep asks about an answered wait (sd:13023), and its two options;
#: `sd_mail_realm_sweep` writes the question from this template.
SWEEP_CLOSE, SWEEP_KEEP = "Close it", "Keep waiting"
SWEEP_WAIT_QUESTION = ("The {realm} sweep read a reply in the thread this wait names. Close the wait if the person you "
                       "asked answered what you asked.\nOption: " + SWEEP_CLOSE + " (Recommended)\nOption: " + SWEEP_KEEP)
#: The option that parks its open item by hand, on any question (sd:15300): a ruling to keep a building item out
#: of the build queue left it to the run's skip, which set it ready, and auto-pickup built it again.
PARK_IT = "Park it"
_SWEEP_FIRST_LINE = re.compile(re.escape(SWEEP_WAIT_QUESTION.split("\n", 1)[0]).replace(r"\{realm\}", "[a-z]+") + r"\Z")


def picks(label: str, ruling: str) -> bool:
    """Whether `ruling` picks option `label`: the label, a mark `writes.MARKED` reads on either side of it and the
    CLI's `label: words` form, case aside."""
    return re.fullmatch(re.escape(label) + r"(?: \(recommended\))?(?:: .*)?", MARKED.sub("", ruling.strip()).strip(),
                        re.IGNORECASE | re.DOTALL) is not None


def parks(question: str | None, ruling: str) -> bool:
    """Whether `ruling` picks `Park it`, or an option `question` offers that starts with it, as `Park it until ...`
    does (sd:16651)."""
    offered = [MARKED.sub("", option).strip() for option in parse(question or "")[1]]
    return any(picks(label, ruling) for label in (PARK_IT, *offered) if re.match(PARK_IT + r"\b", label, re.IGNORECASE))


def closes_sweep_wait(question: str | None, ruling: str) -> bool:
    """Whether `ruling` answers the sweep's wait `question` with `Close it`. Any other question or answer closes
    nothing."""
    first = (question or "").split("\n", 1)[0]
    return bool(_SWEEP_FIRST_LINE.match(first)) and picks(SWEEP_CLOSE, ruling)
