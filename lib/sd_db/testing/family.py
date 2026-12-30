"""Patch a name in every module of a split family (pack sd:11310).

`build`, `build_run` and the pack's `sd_lane`, `sd_ship_cli`, `sd_main` and
the research plugin's `sd_research_publish` split into sibling modules behind a facade. A
function that moved reads its globals from its new module, so
`mock.patch.object(build, "clock")` would patch the facade alone and the
moved caller would read the real clock: a silent no-op. `patch_family`
patches the name in every family module that defines or imports it, and
raises when none does, so a patch on a name that moved away fails loudly.

    with patch_family(build, "clock", return_value=NOW) as clock:
        ...

Here, not under `tests/`: the dashboard suite imports it too, and importing
the `tests` package there would move its `HOME` and `TMPDIR`.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any
from unittest import mock

#: Each facade's sibling modules, by module name. A split adds its new
#: modules here; `patch_family` imports them at the patch.
FAMILIES: dict[str, tuple[str, ...]] = {
    "sd_db.build": ("sd_db.build_base", "sd_db.build_asked", "sd_db.build_closed", "sd_db.build_queue",
                    "sd_db.build_lane", "sd_db.build_paused", "sd_db.build_claim", "sd_db.build_reap"),
    "sd_db.build_run": ("sd_db.build_run_base", "sd_db.build_run_judge", "sd_db.build_run_dispatch",
                        "sd_db.build_run_build", "sd_db.build_run_review", "sd_db.build_run_fix",
                        "sd_db.build_run_lane"),
    # The pack's flat helper folder, lib/sd_pack: top-level modules, no package (sd:11310).
    "sd_lane": ("sd_lane_base", "sd_lane_git", "sd_lane_checks", "sd_lane_queue", "sd_lane_train",
                "sd_lane_process", "sd_lane_land", "sd_lane_prune", "sd_lane_run", "sd_lane_watch", "sd_lane_owners"),
    "sd_ship_cli": ("sd_ship_cli_base", "sd_ship_cli_renewal", "sd_ship_cli_copilot", "sd_ship_cli_gate",
                    "sd_ship_cli_prepare", "sd_ship_cli_close", "sd_ship_cli_merge", "sd_ship_cli_observe"),
    "sd_main": ("sd_main_base", "sd_main_manifest", "sd_main_plugin", "sd_main_config", "sd_main_sections",
                "sd_main_store", "sd_main_gate"),
    # The research plugin's engine (sd:13594): its own tests patch it through this table.
    "sd_research_publish": ("sd_research_publish_base", "sd_research_publish_targets", "sd_research_publish_text",
                            "sd_research_publish_images", "sd_research_publish_delivery",
                            "sd_research_publish_requests", "sd_research_publish_queue", "sd_research_publish_hook"),
}


def members(modules: ModuleType | tuple[ModuleType, ...]) -> list[ModuleType]:
    """Each module given, then its family's siblings, once each, in that order."""
    given = modules if isinstance(modules, tuple) else (modules,)
    found: list[ModuleType] = []
    for module in given:
        family = FAMILIES.get(module.__name__)
        if family is None:
            raise ValueError(f"{module.__name__} is no split family: name it in FAMILIES")
        for each in (module, *(importlib.import_module(name) for name in family)):
            if all(each is not seen for seen in found):
                found.append(each)
    return found


class FamilyPatch:
    """One `mock.patch.object` per family module that holds the name, all set to one value."""

    def __init__(self, modules, name: str, new: Any = mock.DEFAULT, **kwargs: Any) -> None:
        self.modules, self.name, self.new, self.kwargs = modules, name, new, kwargs
        self.patchers: list[Any] = []

    def start(self) -> Any:
        family = members(self.modules)
        targets = [module for module in family if self.name in vars(module)]
        if not targets:
            if not self.kwargs.get("create"):
                names = ", ".join(module.__name__ for module in family)
                raise AttributeError(f"no module of {names} defines or imports {self.name!r}")
            targets = family[:1]
        first = mock.patch.object(targets[0], self.name, self.new, **self.kwargs)
        value = first.start()
        self.patchers = [first]
        for module in targets[1:]:
            patcher = mock.patch.object(module, self.name, value)
            patcher.start()
            self.patchers.append(patcher)
        return value

    def stop(self) -> None:
        while self.patchers:
            self.patchers.pop().stop()

    def __enter__(self) -> Any:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


class FamilyPatches:
    """`mock.patch.multiple` over a family: one `FamilyPatch` per name."""

    def __init__(self, modules, **values: Any) -> None:
        self.patches = [FamilyPatch(modules, name, value) for name, value in values.items()]

    def start(self) -> dict[str, Any]:
        started: dict[str, Any] = {}
        try:
            for patch in self.patches:
                started[patch.name] = patch.start()
        except BaseException:
            self.stop()
            raise
        return started

    def stop(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()

    def __enter__(self) -> dict[str, Any]:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def patch_family(modules, name: str, value: Any = mock.DEFAULT, **kwargs: Any) -> FamilyPatch:
    """`mock.patch.object(module, name, value, **kwargs)` on every module of `modules`' families that holds `name`.

    `modules` is a facade module, such as `sd_db.build`, or a tuple of them.
    `create=True` patches the first module when none holds the name.
    """
    return FamilyPatch(modules, name, value, **kwargs)


def patch_family_multiple(modules, **values: Any) -> FamilyPatches:
    """`mock.patch.multiple(module, **values)` across `modules`' families."""
    return FamilyPatches(modules, **values)
