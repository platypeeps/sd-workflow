"""`sd`'s shared names: the manifest vocabulary, its patterns and its refusals (pack sd:11310)."""

from __future__ import annotations

import re

MANIFEST_NAME = "sd-plugin.json"
LOCK_NAME = "sd-plugin.lock"

#: The plugin interface this pack is at, and the oldest one it still serves (sd:15848): the manifest, the `Page`
#: contract, the import table and the shared `/ui/` files. `docs/plugins.md`, Interface versions, says when each moves.
INTERFACE = 1
INTERFACE_OLDEST = 1

# The closed vocabulary a plugin may use to describe one kind (R11-D14). Eight
# keys, and a ninth is a decision record rather than a commit. The invariant
# is enforced here, once: a kind carrying a key that is not in this set is
# refused by name, because the failure it prevents is a typo --
# `protected_fields` for `protected-fields` -- that would otherwise read as a
# kind with no protected fields at all and pass every other check.
KIND_KEYS = frozenset({
    "fields", "initial-status", "protected-fields", "transitions",
    "human-only", "unique-fields", "floor", "sections",
})

# Of the eight, these two are what a kind cannot be missing and still be a
# kind: nothing can be stored without a field list, and nothing can be created
# without a status to create it in. The other six are optional, and the verb
# that needs one refuses at use time rather than at registration -- a kind with
# no `sections` is a kind `sd store add` cannot render, which is a fact about
# `add` and not about the manifest. Requiring all eight here would refuse
# well-formed manifests for verbs their plugin never calls.
KIND_REQUIRED = ("fields", "initial-status")

# `sd` and `se` are reserved: the backbone owns one and the other names the
# surfaces that folded into it, whose renders may still exist on some machine.
# `build` is the build runner's settings namespace, its keys per host (`build.rate_hold.<host>`): a plugin
# holding it would let `remove` clear a live rate-limit hold (lead review of sd:12211).
# `sweep` likewise: the realm sweep's keys are per realm (`sweep.work.mail_query`). `refresh`
# and `display` are core rows too (sd:15114). These are every core settings namespace a plugin
# prefix fits whose keys no fixed list names; hoa, home, issues and skills are in CORE_SETTINGS.
RESERVED_PREFIXES = frozenset({"sd", "se", "build", "sweep", "refresh", "display"})
#: Settings rows the core reads under a prefix a plugin may hold (review of sd:12087): `remove`
#: never deletes them. The hoa.* and home.* rows the HOA and Home pages read stay kept after those
#: pages left the core (sd:11260); build.* is the build runner's; issues.categories is Tickets' list, a built-in plugin's (sd:16363);
#: `sd skill intake` reads and writes skills.intake_repos, with the Skills plugin on or off (sd:16356).
CORE_SETTINGS = frozenset({"hoa.water_system_folder", "hoa.light_system_folder", "hoa.google_account",
                           "home.drive_folder", "home.google_account", "build.auto_pickup", "build.paused_repos",
                           "issues.categories", "skills.intake_repos"})
# Eight letters fit `research`, whose plugin keeps its URLs (sd:15114).
PREFIX_PATTERN = re.compile(r"^[a-z]{2,8}$")
# A tab or action name reaches an argv. Leading dashes and
# anything shell-shaped are excluded so a name can never read as a flag.
TAB_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
# Kind names, statuses and action names travel the same way -- into an argv, or
# into a path segment -- so they answer to the same shape. Spelled as its own
# name rather than reused under `TAB_PATTERN` because the two are equal by
# argument and not by coincidence, and a future tab rule must not silently
# become a status rule.
NAME_PATTERN = TAB_PATTERN
# A frontmatter key, matching what the vault's own notes already carry: this is
# the character set `pack.py`'s frontmatter reader accepts, so a field this
# refuses is a field that would not have parsed anyway.
FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
# `owner/name`, the only shape `issues.repo` may hold. GitHub's own charset,
# and exactly two segments -- a third would name a path inside a repository
# rather than a repository.
REPO_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

# `store` is a sibling of `dashboard`, not a ninth `kinds.*` key. The eight
# describe the *shape* of a kind -- what fields it has, what statuses it moves
# between, what a person may not overwrite -- and none of that changes when the
# same kind is kept somewhere else. Where it is kept is a driver's business, so
# it lives in the driver's block, the count of eight keys is untouched.
STORE_KEYS = frozenset({"driver"})
#: Keys a `db` store once carried: the vault root and a folder per kind, for
#: the base pages the vault mirrored. Rows are the only home now (sd:11254),
#: so a manifest that still names one refuses with the form that replaces it.
RETIRED_STORE_KEYS = frozenset({"root", "bases"})
# A closed set rather than an `if`. A manifest that says `"driver": "vualt"`
# refuses by name instead of falling through to a default. Under `db` the rows
# are the source, through `sd_db.records`, and nothing else holds them (sd:11254).
DRIVERS = frozenset({"db"})
#: The `vault` driver read and wrote the notes themselves. It was removed once
#: no plugin named it (sd:4627); a manifest that still does refuses by name.
REMOVED_DRIVERS = frozenset({"vault"})
#: Who a `db` store write names in its notes.
STORE_WHO = "sd store"

class Refusal(Exception):
    """The invocation was understood and declined. Exit 1."""


class UsageError(Exception):
    """The invocation was wrong. Exit 2."""
