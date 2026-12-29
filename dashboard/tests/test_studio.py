"""Studio, slices 2 and 3 (sd:6920, sd:6921): the projects it lists, the files it serves, the ranges it answers, the
stage moves on a project's item and the pins and hides on its files. The page and studio.js are the sdw plugin's since
pack sd:11262; the files, the stage moves and this module stay core, and the plugin's page reads them.

The data comes later (fun-ai-stuff sd:6923), so every case builds its own `REPO_ROOT` with a registered repository and
its `project.json` files. The cases are the design's failure table rows for slice 2 (its design, now in git history):
a bad file and an escaping root each list as a problem, the resolve cases run against a studio root, and each Range
header shape answers its status and bytes.
"""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from sd_dashboard import studio
from sd_db.testing import patience
from support import ScreenCase, with_built_ins  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession

#: 1000 bytes of ASCII, so a slice of it says which bytes came back.
MEDIA = bytes(48 + i % 10 for i in range(1000))


def register(connection, path: Path) -> None:
    connection.execute("INSERT INTO repo (path, managed, created_at, updated_at) VALUES (?, 1, ?, ?)",
                       (str(path), "2026-11-01T00:00:00Z", "2026-11-01T00:00:00Z"))
    connection.commit()


def fixture(base: Path) -> tuple[Path, Path]:
    """`REPO_ROOT` with one registered-to-be repository of projects, and a folder outside it; (repo root, outside)."""
    root, outside = base / "repos", base / "outside"
    art = root / "example" / "art"
    cat = art / "shirts" / "cat"
    (cat / "candidates").mkdir(parents=True)
    (cat / "media").mkdir()
    (cat / "candidates" / "one.png").write_bytes(b"\x89PNG one")
    (cat / "candidates" / "notes.md").write_text("not media", encoding="utf-8")
    (cat / "candidates" / ".hidden.png").write_bytes(b"hidden")
    (cat / "media" / "clip.mp4").write_bytes(MEDIA)
    (cat / "media" / "take.wav").write_bytes(MEDIA)
    (cat / "stray.png").write_bytes(b"in the folder, in no root")
    outside.mkdir(parents=True)
    (outside / "secret.png").write_bytes(b"outside")
    (cat / "previews").symlink_to(outside, target_is_directory=True)
    # A file in a root that links out of it: to the project folder, and out of the repository.
    (cat / "candidates" / "link.png").symlink_to(cat / "stray.png")
    (cat / "candidates" / "out.png").symlink_to(outside / "secret.png")
    (cat / "project.json").write_text(json.dumps({
        "kind": "shirt", "title": "Cat shirt", "brief": "A cat on a shirt.", "item": "sd:42",
        "roots": {"candidates": "candidates", "media": "media", "previews": "previews", "print": "../escape", "poster": "candidates"},
    }), encoding="utf-8")
    (art / "songs" / "broken").mkdir(parents=True)
    (art / "songs" / "broken" / "project.json").write_text("{not json", encoding="utf-8")
    (art / "node_modules" / "dep").mkdir(parents=True)
    (art / "node_modules" / "dep" / "project.json").write_text("{}", encoding="utf-8")
    return root, outside


def song_with_renders(root: Path, outside: Path) -> Path:
    """A song as fun-ai-stuff keeps one (pack sd:7514): its films in illustrated-film/renders/<Title>.mp4, beside a
    deeper draft, a subtitles folder, a note, a hidden partial, a link out and a link to a sibling."""
    song = root / "example" / "art" / "songs" / "tune"
    renders = song / "illustrated-film" / "renders"
    (renders / "drafts").mkdir(parents=True)
    (song / "illustrated-film" / "subtitles").mkdir()
    (song / "project.json").write_text(json.dumps({"kind": "song", "title": "Tune"}), encoding="utf-8")
    for name in ("Who Pays?.mp4", "All Rise! (Subtitled).mp4", "Don't Stop.mp4"):
        (renders / name).write_bytes(MEDIA)
    (renders / "notes.md").write_text("not media", encoding="utf-8")
    (renders / ".partial.mp4").write_bytes(MEDIA)
    (renders / "drafts" / "deeper.mp4").write_bytes(MEDIA)
    (song / "illustrated-film" / "subtitles" / "Who Pays.mp4").write_bytes(MEDIA)
    (outside / "film.mp4").write_bytes(MEDIA)
    (renders / "linked.mp4").symlink_to(outside / "film.mp4")
    (renders / "inside.mp4").symlink_to(renders / "Who Pays?.mp4")
    return song


class TheProjects(ScreenCase):
    def setUp(self):
        super().setUp()
        self.root, self.outside = fixture(Path(self.tmp.name))
        register(self.connection, self.root / "example" / "art")

    def read(self):
        return studio.document(self.connection, now="2026-11-01T07:00:00Z", repo_root=self.root)

    def test_each_project_json_in_a_registered_repository_lists_and_build_output_is_skipped(self):
        doc = self.read()
        self.assertEqual([p["id"] for p in doc["projects"]], ["art/shirts/cat", "art/songs/broken"])
        cat = doc["projects"][0]
        self.assertEqual((cat["kind"], cat["title"], cat["brief"], cat["item"]), ("shirt", "Cat shirt", "A cat on a shirt.", 42))

    def test_a_project_json_with_no_kind_is_another_tools_and_is_not_listed(self):
        other = self.root / "example" / "art" / "tests" / "fixtures"
        other.mkdir(parents=True)
        (other / "project.json").write_text('{"name": "a fixture of another tool"}', encoding="utf-8")
        self.assertEqual([p["id"] for p in self.read()["projects"]], ["art/shirts/cat", "art/songs/broken"])

    def test_a_file_that_does_not_parse_lists_with_its_error(self):
        broken = self.read()["projects"][1]
        self.assertIn("project.json does not parse", broken["error"])
        self.assertEqual(broken["roots"], [])
        self.assertEqual(self.read()["attention"], {"state": "caution", "n": 2, "what": "projects whose project.json lists a problem"})

    def test_a_root_outside_its_folder_or_with_an_unknown_role_is_dropped_with_its_reason(self):
        cat = self.read()["projects"][0]
        self.assertEqual([r["role"] for r in cat["roots"]], ["candidates", "media"])
        problems = " | ".join(cat["problems"])
        self.assertIn("root previews previews leaves the project folder", problems)
        self.assertIn("root print '../escape' is not a folder name inside the project", problems)
        self.assertIn("root 'poster' is not a role", problems)

    def test_a_root_lists_its_media_from_disk_and_nothing_else(self):
        roots = {r["role"]: r for r in self.read()["projects"][0]["roots"]}
        self.assertEqual([f["path"] for f in roots["candidates"]["files"]], ["shirts/cat/candidates/one.png"])
        self.assertEqual([(f["name"], f["type"], f["ranged"], f["bytes"]) for f in roots["media"]["files"]],
                         [("clip.mp4", "video", True, 1000), ("take.wav", "audio", True, 1000)])

    def test_each_file_and_project_says_when_it_last_changed(self):
        # pack sd:7490: a file carries its mtime, and a project the newest of its files' and its project.json's.
        art = self.root / "example" / "art"
        for path, stamp in (("shirts/cat/project.json", 1_700_000_000), ("shirts/cat/candidates/one.png", 1_760_000_000),
                            ("shirts/cat/media/clip.mp4", 1_790_000_000), ("shirts/cat/media/take.wav", 1_710_000_000),
                            ("shirts/cat/stray.png", 1_800_000_000), ("songs/broken/project.json", 1_720_000_000)):
            os.utime(art / path, (stamp, stamp))
        cat, broken = self.read()["projects"]
        self.assertEqual({f["name"]: f["modified"] for r in cat["roots"] for f in r["files"]},
                         {"one.png": "2025-10-09T08:53:20Z", "clip.mp4": "2026-09-21T14:13:20Z", "take.wav": "2024-03-09T16:00:00Z"})
        # stray.png is newer, but in no root: the gallery does not serve it, so it does not count.
        self.assertEqual(cat["updated"], "2026-09-21T14:13:20Z")
        self.assertEqual(broken["updated"], "2024-07-03T09:46:40Z")

    def test_a_root_says_whether_it_holds_rendered_results_and_a_kind_names_its_render_verb(self):
        # pack sd:7490: reference and candidates are inputs and options; the other roles hold what was rendered.
        song = self.root / "example" / "art" / "songs" / "tune"
        (song / "media").mkdir(parents=True)
        (song / "project.json").write_text(json.dumps({"kind": "song", "title": "Tune", "roots": {"media": "media"}}), encoding="utf-8")
        cat, _, tune = self.read()["projects"]
        self.assertEqual([(r["role"], r["result"]) for r in cat["roots"]], [("candidates", False), ("media", True)])
        self.assertEqual((cat["render"], tune["render"]), ("", "assemble"))
        self.assertEqual(studio.RESULTS, ("selected", "print", "stickers", "previews", "media"))
        self.assertIn(studio.RENDER["song"], studio.SONG_VERBS)
        self.assertEqual(set(studio.RENDER), {"song", studio.FILMS})

    def test_a_songs_final_video_lists_as_a_result_and_nothing_else_in_its_folder_does(self):
        # pack sd:7490 (decision #43036): song_pipeline.py assemble writes final-video.mp4 in the song folder, in no
        # root; it lists under the role "final", counts toward updated, and is the only file of the folder that does.
        song = self.root / "example" / "art" / "songs" / "tune"
        song.mkdir(parents=True)
        (song / "project.json").write_text(json.dumps({"kind": "song", "title": "Tune"}), encoding="utf-8")
        (song / "final-video.mp4").write_bytes(MEDIA)
        (song / "other.mp4").write_bytes(MEDIA)
        for path, stamp in (("project.json", 1_700_000_000), ("final-video.mp4", 1_790_000_000), ("other.mp4", 1_800_000_000)):
            os.utime(song / path, (stamp, stamp))
        tune = self.read()["projects"][2]
        self.assertEqual([(r["role"], r["result"], [f["path"] for f in r["files"]]) for r in tune["roots"]],
                         [("final", True, ["songs/tune/final-video.mp4"])])
        self.assertEqual(tune["updated"], "2026-09-21T14:13:20Z")
        self.assertEqual([r["role"] for r in self.read()["projects"][0]["roots"]], ["candidates", "media"], "a shirt has none")
        located = studio.located(self.connection, "art/songs/tune/final-video.mp4", self.root)
        self.assertEqual(located[0] if located else None, (song / "final-video.mp4").resolve())
        self.assertIsNone(studio.located(self.connection, "art/songs/tune/other.mp4", self.root))

    def test_a_final_video_that_links_out_of_its_folder_is_not_listed_or_served(self):
        song = self.root / "example" / "art" / "songs" / "tune"
        song.mkdir(parents=True)
        (song / "project.json").write_text(json.dumps({"kind": "song", "title": "Tune"}), encoding="utf-8")
        (self.outside / "film.mp4").write_bytes(MEDIA)
        (song / "final-video.mp4").symlink_to(self.outside / "film.mp4")
        self.assertEqual(self.read()["projects"][2]["roots"], [])
        self.assertIsNone(studio.located(self.connection, "art/songs/tune/final-video.mp4", self.root))

    def test_a_songs_films_in_its_renders_folder_list_as_results_and_nothing_deeper(self):
        # pack sd:7514: no song has final-video.mp4; its films land in illustrated-film/renders/<Title>.mp4.
        song = song_with_renders(self.root, self.outside)
        tune = self.read()["projects"][2]
        films = ["songs/tune/illustrated-film/renders/" + name for name in ("All Rise! (Subtitled).mp4", "Don't Stop.mp4", "Who Pays?.mp4")]
        self.assertEqual([(r["role"], r["result"], [f["path"] for f in r["files"]]) for r in tune["roots"]],
                         [("final", True, films)])
        for film in films:
            located = studio.located(self.connection, quote(f"art/{film}"), self.root)
            self.assertEqual(located[0] if located else None, (self.root / "example" / "art" / film).resolve(), film)
        for tail in ("renders/drafts/deeper.mp4", "subtitles/Who%20Pays.mp4", "renders/notes.md", "renders/.partial.mp4",
                     "renders/linked.mp4", "renders/inside.mp4", "renders"):
            with self.subTest(tail=tail):
                self.assertIsNone(studio.located(self.connection, f"art/songs/tune/illustrated-film/{tail}", self.root))
        self.assertIsNone(studio.located(self.connection, "art/songs/tune/Who%20Pays%3F.mp4", self.root))
        self.assertTrue((song / "illustrated-film" / "renders" / "Who Pays?.mp4").is_file())
        with mock.patch.object(studio, "FILES", 1):
            final = self.read()["projects"][2]["roots"][0]
        self.assertEqual(([f["name"] for f in final["files"]], final["cut"]), (["All Rise! (Subtitled).mp4"], True))

    def test_a_renders_folder_that_does_not_list_is_a_problem_not_an_empty_list(self):
        # pack sd:7514: a failed read is unknown, not "no film"; a missing folder is no film.
        song_with_renders(self.root, self.outside)
        real = os.listdir

        def refuse(path):
            if Path(path).name == "renders":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)
        with mock.patch.object(studio.os, "listdir", refuse):
            tune = self.read()["projects"][2]
        self.assertEqual((tune["roots"], tune["problems"]),
                         ([], ["final illustrated-film/renders/ could not be read: Permission denied"]))

    def test_a_root_with_more_than_files_lists_the_first_and_says_it_was_cut(self):
        with mock.patch.object(studio, "FILES", 1):
            roots = {r["role"]: r for r in self.read()["projects"][0]["roots"]}
        self.assertEqual(([f["name"] for f in roots["media"]["files"]], roots["media"]["cut"]), (["clip.mp4"], True))
        self.assertEqual(([f["name"] for f in roots["candidates"]["files"]], roots["candidates"]["cut"]), (["one.png"], False))

    def test_a_repository_outside_repo_root_or_unregistered_lists_nothing(self):
        other = Path(self.tmp.name) / "elsewhere"
        (other / "p").mkdir(parents=True)
        (other / "p" / "project.json").write_text('{"kind": "song"}', encoding="utf-8")
        register(self.connection, other)
        unregistered = self.root / "example" / "loose" / "p"
        unregistered.mkdir(parents=True)
        (unregistered / "project.json").write_text('{"kind": "song"}', encoding="utf-8")
        self.assertEqual([p["repo"] for p in self.read()["projects"]], ["art", "art"])

    def test_a_machine_with_no_project_json_shows_an_empty_list(self):
        empty = Path(self.tmp.name) / "bare"
        (empty / "example" / "repo").mkdir(parents=True)
        doc = studio.document(self.connection, now="2026-11-01T07:00:00Z", repo_root=empty)
        self.assertEqual((doc["projects"], doc["problems"], doc["attention"]["state"]), ([], [], "ok"))

    def test_a_folder_the_scan_cannot_read_is_a_problem_not_an_empty_list(self):
        """sd:7151: os.walk skips a folder it cannot list unless asked; the scan says so instead of finding nothing."""
        locked = self.root / "example" / "art" / "songs"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        doc = self.read()
        self.assertEqual([p["id"] for p in doc["projects"]], ["art/shirts/cat"])
        self.assertEqual(len(doc["problems"]), 1, doc["problems"])
        self.assertRegex(doc["problems"][0], r"^art: songs could not be read: .*Permission denied")
        self.assertEqual(doc["attention"]["state"], "caution")
        self.assertEqual(doc["repositories"], 1)

    def test_a_repo_root_that_does_not_resolve_is_a_problem_not_an_empty_list(self):
        missing = Path(self.tmp.name) / "no-such-root"
        doc = studio.document(self.connection, now="2026-11-01T07:00:00Z", repo_root=missing)
        self.assertEqual(doc["projects"], [])
        self.assertEqual(len(doc["problems"]), 1, doc["problems"])
        self.assertTrue(doc["problems"][0].startswith(f"REPO_ROOT {missing} does not resolve: "), doc["problems"])

    def test_two_registered_repositories_with_one_name_are_each_keyed_by_their_parent_and_read(self):
        """sd:7392: two checkouts named art under different parents are both read, each keyed parent-name."""
        twin = self.root / "other" / "art"
        (twin / "p" / "media").mkdir(parents=True)
        (twin / "p" / "media" / "a.mp3").write_bytes(MEDIA)
        (twin / "p" / "project.json").write_text('{"kind": "song", "roots": {"media": "media"}}', encoding="utf-8")
        register(self.connection, twin)
        doc = self.read()
        self.assertEqual(doc["problems"], [])
        self.assertEqual(doc["repositories"], 2)
        self.assertEqual([p["id"] for p in doc["projects"]], ["example-art/shirts/cat", "example-art/songs/broken", "other-art/p"])
        self.assertIsNotNone(studio.located(self.connection, "example-art/shirts/cat/candidates/one.png", self.root))
        self.assertIsNotNone(studio.located(self.connection, "other-art/p/media/a.mp3", self.root))
        self.assertIsNone(studio.located(self.connection, "art/shirts/cat/candidates/one.png", self.root))

    def test_a_qualified_key_that_still_clashes_is_neither_served_and_named(self):
        """sd:7392: example/art keys as example-art, which a checkout named example-art already holds: neither is served."""
        for path in (self.root / "other" / "art", self.root / "x" / "example-art"):
            (path / "p").mkdir(parents=True)
            (path / "p" / "project.json").write_text('{"kind": "song"}', encoding="utf-8")
            register(self.connection, path)
        doc = self.read()
        self.assertEqual(doc["problems"], ["Two registered repositories take the key example-art (example/art, x/example-art): "
                                           "neither is served."])
        self.assertEqual([p["id"] for p in doc["projects"]], ["other-art/p"])
        self.assertEqual(doc["repositories"], 1)
        self.assertIsNone(studio.located(self.connection, "example-art/shirts/cat/candidates/one.png", self.root))

    def test_a_qualified_key_that_is_no_name_is_not_served_and_named(self):
        """sd:7392: a twin under `_drafts` keys as `_drafts-art`, which no URL segment may be: it is named, not served."""
        twin = self.root / "_drafts" / "art"
        (twin / "p").mkdir(parents=True)
        (twin / "p" / "project.json").write_text('{"kind": "song"}', encoding="utf-8")
        register(self.connection, twin)
        doc = self.read()
        self.assertEqual(doc["problems"], ["The registered repository _drafts/art shares its name, and _drafts-art is no key: "
                                           "it is not served."])
        self.assertEqual(([p["id"] for p in doc["projects"]], doc["repositories"]),
                         (["example-art/shirts/cat", "example-art/songs/broken"], 1))

    def test_a_repository_whose_own_folder_does_not_list_is_not_counted_as_read(self):
        checkout = self.root / "example" / "art"
        checkout.chmod(0)
        self.addCleanup(checkout.chmod, 0o755)
        doc = self.read()
        self.assertEqual((doc["projects"], doc["repositories"]), ([], 0))
        self.assertRegex(doc["problems"][0], r"^art could not be read: .*Permission denied")

    def test_a_media_name_with_spaces_and_punctuation_lists_and_resolves(self):
        """sd:7395: a final render is named like a title; the gallery lists it and the file route finds it."""
        media = self.root / "example" / "art" / "shirts" / "cat" / "media"
        (media / "Song Title!.mp4").write_bytes(MEDIA)
        roots = {r["role"]: r for r in self.read()["projects"][0]["roots"]}
        self.assertIn("shirts/cat/media/Song Title!.mp4", [f["path"] for f in roots["media"]["files"]])
        found = studio.located(self.connection, "art/shirts/cat/media/Song%20Title%21.mp4", self.root)
        self.assertEqual(found, ((media / "Song Title!.mp4").resolve(), "video/mp4"))

    def test_a_name_with_undecodable_bytes_is_skipped_and_the_scan_goes_on(self):
        """sd:7406: os.walk yields 'bad\\udcff.png' on Linux; quote() raised and blanked the whole scan."""
        walk = os.walk

        def with_a_bad_name(*args, **kwargs):
            for current, folders, names in walk(*args, **kwargs):
                if current.endswith("media"):
                    names.append("bad\udcff.png")
                yield current, folders, names
        with mock.patch.object(studio.os, "walk", with_a_bad_name):
            doc = self.read()
        self.assertEqual(doc["problems"], [])
        listed = [f["name"] for r in doc["projects"][0]["roots"] for f in r["files"]]
        self.assertEqual(sorted(listed), ["clip.mp4", "one.png", "take.wav"])

    def test_a_view_request_for_an_undecodable_name_is_a_refusal_not_a_crash(self):
        """sd:7406: JSON carries a lone surrogate ('\\udcff'); quote() raised UnicodeEncodeError, not ValueError."""
        write = studio.view_request({"file": "art/shirts/cat/media/bad\udcff.png", "pinned": True})
        with self.assertRaisesRegex(ValueError, "No studio file"):
            write(self.connection)

    def test_a_dot_a_hidden_or_a_control_name_still_never_lists_or_resolves(self):
        """sd:7395: the looser last-segment rule still refuses '..', a leading dot, a control or format character."""
        media = self.root / "example" / "art" / "shirts" / "cat" / "media"
        for name in (".hidden.mp4", "bell\x07.mp4", "rtl\u202egnp.mp4"):
            (media / name).write_bytes(MEDIA)
        listed = [f["name"] for r in self.read()["projects"][0]["roots"] for f in r["files"]]
        self.assertEqual(sorted(listed), ["clip.mp4", "one.png", "take.wav"])
        for tail in ("art/shirts/cat/media/.hidden.mp4", "art/shirts/cat/media/bell%07.mp4", "art/shirts/cat/media/rtl%E2%80%AEgnp.mp4",
                     "art/shirts/cat/media/..", "art/shirts/cat/media/%2E%2E%2Fclip.mp4", "art/shirts/cat/media/..%2F..%2Fstray.png",
                     "art/shirts/cat/media/a%00.mp4"):
            with self.subTest(tail=tail):
                self.assertIsNone(studio.located(self.connection, tail, self.root))
        for name in ("..", ".", ".mp4", "a/b.mp4", "a\x00.mp4", "tab\t.mp4", "", "Song Title!.mp4"):
            with self.subTest(name=name):
                self.assertEqual(studio.file_name(name), name == "Song Title!.mp4")

def name_item(root: Path, item: int, folder: str = "shirts/cat") -> None:
    """The project at `folder` names `item` as its sd item."""
    manifest = root / "example" / "art" / folder / "project.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "item": f"sd:{item}"}), encoding="utf-8")


class TheStage(ScreenCase):
    """The design's row "Move a stage": a stale revision and a skipped stage are each refused, and nothing is written."""

    def setUp(self):
        super().setUp()
        self.root, _ = fixture(Path(self.tmp.name))
        register(self.connection, self.root / "example" / "art")
        self.number = self.item("Cat shirt")
        name_item(self.root, self.number)

    def cat(self):
        return studio.document(self.connection, now="2026-11-01T07:00:00Z", repo_root=self.root)["projects"][0]

    def move(self, target, revision=None):
        from sd_db import workflow

        project = studio.naming(self.connection, self.number, self.root)
        revision = revision or workflow.item_state(self.connection, self.number)["revision"]
        return studio.move_stage(self.connection, self.number, project, target, who="dashboard", expected_revision=revision)

    def test_each_kind_has_its_strip_and_an_item_with_no_stage_starts_at_the_first(self):
        self.assertEqual(studio.STAGES["shirt"], ("brief", "candidates", "selected", "print_export", "approved", "ordered"))
        self.assertEqual(studio.STAGES["song"], ("lyrics", "suno", "selections", "film", "delivered"))
        self.assertEqual(studio.STAGES["episode"], ("idea", "outlined", "scripted", "in_production", "published"))
        self.assertEqual([studio.next_stage("song", s) for s in (None, "lyrics", "delivered", "drafting")], ["lyrics", "suno", None, None])

    def test_the_document_carries_the_items_stage_its_next_and_the_revision_a_move_posts(self):
        from sd_db import workflow

        cat = self.cat()
        self.assertEqual((cat["stage"], cat["next"], cat["strip"][0]), ("", "brief", "brief"))
        self.assertEqual(cat["revision"], workflow.item_state(self.connection, self.number)["revision"])
        self.move("brief")
        self.assertEqual((self.cat()["stage"], self.cat()["next"]), ("brief", "candidates"))

    def test_a_missing_item_or_a_stage_off_the_strip_lists_as_a_problem(self):
        name_item(self.root, 9999)
        self.assertIn("item sd:9999 does not exist", self.cat()["problems"])
        name_item(self.root, self.number)
        from sd_db.writes import set_item_fields

        set_item_fields(self.connection, self.number, stage="drafting")
        cat = self.cat()
        self.assertIn(f"item sd:{self.number} is at stage 'drafting', which is not on the shirt strip", cat["problems"])
        self.assertEqual(cat["next"], "")

    def test_a_move_to_the_next_stage_writes_the_stage_and_a_note(self):
        state = self.move("brief")
        self.assertEqual(state["item"]["stage"], "brief")
        self.assertEqual(self.move("candidates")["item"]["stage"], "candidates")
        notes = [n["body"] for n in state["notes"] if n["kind"] == "comment"]
        self.assertEqual(notes, ["Studio stage none -> brief by dashboard (art/shirts/cat)"])

    def test_a_stale_revision_is_refused_and_writes_nothing(self):
        from sd_db import workflow

        stale = workflow.item_state(self.connection, self.number)["revision"]
        self.move("brief")
        before = tuple(self.connection.iterdump())
        with self.assertRaises(workflow.StaleItem):
            self.move("candidates", revision=stale)
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_a_skipped_stage_a_step_back_or_one_off_the_strip_is_refused_and_writes_nothing(self):
        from sd_db import workflow
        from sd_db.writes import set_item_fields

        self.move("brief")
        for target in ("selected", "brief_x", "lyrics", "ordered"):
            before = tuple(self.connection.iterdump())
            with self.subTest(target=target), self.assertRaisesRegex(workflow.WorkflowError, "one stage at a time"):
                self.move(target)
            self.assertEqual(tuple(self.connection.iterdump()), before)
        self.move("candidates")
        with self.assertRaisesRegex(workflow.WorkflowError, "one stage at a time"):
            self.move("brief")
        set_item_fields(self.connection, self.number, stage="drafting")
        before = tuple(self.connection.iterdump())
        with self.assertRaisesRegex(workflow.WorkflowError, "not on the shirt strip"):
            self.move("brief")
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_a_note_that_fails_after_the_stage_leaves_the_stage_unmoved(self):
        """Steps: the stage and its note are one transaction; a failure between them undoes the stage."""
        from sd_db import writes

        before = tuple(self.connection.iterdump())
        with mock.patch.object(writes, "add_note", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.move("brief")
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_two_projects_naming_one_item_are_refused(self):
        song = self.root / "example" / "art" / "songs" / "two"
        song.mkdir(parents=True)
        (song / "project.json").write_text(json.dumps({"kind": "song", "item": f"sd:{self.number}"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, f"Two projects name sd:{self.number}"):
            studio.naming(self.connection, self.number, self.root)


#: A stand-in tool: prints its argv after its own name, and exits 0.
ECHO = "import sys\nprint(' '.join(sys.argv))\n"


class TheActions(ScreenCase):
    """Slice 4 (sd:6922): the `studio.*` rows of `run_actions.ACTIONS`. Each argv is fixed text, a project the server
    found and a verb from its list; nothing the page sends enters it otherwise."""

    def setUp(self):
        super().setUp()
        self.root, _ = fixture(Path(self.tmp.name))
        self.art = self.root / "example" / "art"
        register(self.connection, self.art)
        (self.art / "Makefile").write_text("check:\n\t@echo checked\n", encoding="utf-8")
        for folder, kind, tool in (("gang/episodes/door", "episode", "gang/tools/episode.py"),
                                   ("songs/tune", "song", "songs/tools/song_pipeline.py")):
            (self.art / folder).mkdir(parents=True)
            (self.art / folder / "project.json").write_text(json.dumps({"kind": kind, "title": folder}), encoding="utf-8")
            (self.art / tool).parent.mkdir(parents=True, exist_ok=True)
            (self.art / tool).write_text(ECHO, encoding="utf-8")
        patched = mock.patch.dict(os.environ, {"REPO_ROOT": str(self.root)})
        patched.start()
        self.addCleanup(patched.stop)

    def run_action(self, **values):
        from sd_dashboard import run_actions

        return run_actions.request(values)(self.connection)

    def test_check_runs_make_check_in_the_projects_checkout(self):
        status, answer = self.run_action(action="studio.check", project="art/shirts/cat")
        self.assertEqual((status, answer["exit"], answer["line"]), (200, 0, f"cd {self.art.resolve()} && make check"))
        self.assertEqual(answer["output"], "checked")

    def test_an_unknown_project_or_an_extra_field_runs_nothing(self):
        for values in ({"project": "art/shirts/dog"}, {"project": "art/shirts/cat", "argv": "rm -rf /"}, {}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.run_action(action="studio.check", **values)

    def test_episode_runs_the_tool_above_the_project_with_its_folder(self):
        status, answer = self.run_action(action="studio.episode", project="art/gang/episodes/door", verb="check")
        folder = (self.art / "gang" / "episodes" / "door").resolve()
        self.assertEqual((status, answer["exit"]), (200, 0), answer)
        self.assertEqual(answer["output"], f"{(self.art / 'gang' / 'tools' / 'episode.py').resolve()} check {folder}")

    def test_song_runs_the_pipeline_with_the_song_alone(self):
        status, answer = self.run_action(action="studio.song", project="art/songs/tune", verb="validate")
        self.assertEqual((status, answer["output"].split()[1:]), (200, ["validate", "tune"]), answer)

    def test_song_assemble_replaces_the_last_render_and_the_tool_keeps_its_backup(self):
        # pack sd:7490 (decision #43036): assemble refuses while final-video.mp4 exists unless --replace, which keeps
        # the old render in media/final-backups; Re-render and Song assemble both pass it.
        status, answer = self.run_action(action="studio.song", project="art/songs/tune", verb="assemble")
        self.assertEqual((status, answer["output"].split()[1:]), (200, ["assemble", "--replace", "tune"]), answer)

    def film(self, script: str, render="npx --yes example render --output 'renders/Who Pays?.mp4' --fps 24", *, last=True):
        """Render the song's film with `script` as the `npx` on PATH: (status, answer, the renders folder). With `last`
        false the song has no renders folder yet, as before its first render."""
        folder = self.art / "songs" / "tune" / "illustrated-film"
        renders, commands = folder / "renders", Path(self.tmp.name) / "commands"
        for made in (renders if last else folder, commands):
            made.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps({"scripts": {"render": render}}), encoding="utf-8")
        if last:
            (renders / "Who Pays?.mp4").write_bytes(b"last film")
        (commands / "npx").write_text("#!/bin/sh\n" + script, encoding="utf-8")
        (commands / "npx").chmod(0o755)
        path = {"PATH": f"{commands}:{os.environ['PATH']}"}
        with mock.patch.dict(os.environ, path):
            status, answer = self.run_action(action="studio.song", project="art/songs/tune", verb="film")
        return status, answer, renders

    #: A stub render: it says where it ran and what it got, and writes its fifth argument, the output.
    RENDERS = 'pwd; printf "%s\\n" "$@"; printf "new film" > "$5"\n'

    def kept(self, renders: Path) -> dict:
        return {path.name: path.read_bytes() for path in renders.iterdir()}

    def test_a_songs_film_has_its_own_verb_that_runs_its_render_script_and_replaces_the_film(self):
        # sd:15997: assemble writes final-video.mp4 alone; the film renders as its own package.json says.
        self.assertIn(studio.RENDER[studio.FILMS], studio.SONG_VERBS)
        self.assertGreater(studio.FILM_SECONDS, 300)
        final = self.art / "songs" / "tune" / "final-video.mp4"
        final.write_bytes(b"assembled")
        status, answer, renders = self.film(self.RENDERS)
        self.assertEqual((status, answer.get("exit")), (200, 0), answer)
        ran_in, *argv = answer["output"].splitlines()
        self.assertEqual(ran_in, str(renders.parent.resolve()))
        self.assertEqual((argv[:4], argv[5:7]), (["--yes", "example", "render", "--output"], ["--fps", "24"]))
        self.assertRegex(argv[4], r"^renders/\.rerender-[0-9a-f]+\.mp4$")
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"new film"})
        self.assertEqual(final.read_bytes(), b"assembled")

    def test_a_film_render_that_fails_or_writes_nothing_keeps_the_last_film(self):
        for name, script in (("fails", self.RENDERS + "exit 3\n"), ("writes nothing", "exit 0\n"),
                             ("writes an empty file", ': > "$5"\n'),
                             ("prints no UTF-8", self.RENDERS + "printf '\\377'\n")):
            with self.subTest(name):
                status, answer, renders = self.film(script)
                self.assertEqual((status, answer.get("exit")), (200, 3 if name == "fails" else 1), answer)
                self.assertIn("The last film is as it was.", answer["output"])
                self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"last film"})

    def test_a_film_render_past_its_bound_ends_its_children_and_keeps_the_last_film(self):
        """The render is a tree of processes: a child that outlived the bound would write on after the answer."""
        script = 'printf half > "$5"\nsleep 60 &\necho $! > child\nwait\n'
        with mock.patch.object(studio, "FILM_SECONDS", 1):
            status, answer, renders = self.film(script)
        self.assertEqual((status, answer.get("outcome")), (504, "unknown"), answer)
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"last film"})
        child, deadline = int((renders.parent / "child").read_text()), time.monotonic() + patience(5)
        with self.assertRaises(ProcessLookupError):
            while time.monotonic() < deadline:  # killed; launchd or init reaps it a moment later
                os.kill(child, 0)
                time.sleep(0.01)

    def test_a_film_render_past_its_bound_answers_with_the_end_of_its_output(self):
        """sd:16138: a 504 carried all the render had printed; an answer that ran carries the last OUTPUT_CHARS."""
        from sd_dashboard.run_actions import OUTPUT_CHARS

        script = f"head -c {OUTPUT_CHARS + 100} /dev/zero | tr '\\0' a\nsleep 60\n"
        with mock.patch.object(studio, "FILM_SECONDS", 1):
            status, answer, _ = self.film(script)
        self.assertEqual((status, len(answer["error"])), (504, OUTPUT_CHARS))
        self.assertRegex(answer["error"], r"^a+\nThe render ran past 1 s and was ended\. The last film is as it was\.$")

    def test_a_film_render_whose_clean_up_fails_answers_and_lets_the_next_press_run(self):
        """sd:16138: the unlink raised before the lock was freed, so each later press said a render is running."""
        self.enterContext(mock.patch.object(studio, "FILMING", threading.Lock()))
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "Permission denied")):
            status, answer, renders = self.film(self.RENDERS + "exit 3\n")
        self.assertEqual((status, answer["exit"]), (200, 3), answer)
        self.assertEqual(len(self.kept(renders)), 2)
        _, answer, _ = self.film(self.RENDERS)
        self.assertEqual(answer["exit"], 0, answer)
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"new film"})

    def test_a_film_render_clears_what_an_interrupted_one_left_and_only_one_runs(self):
        renders = self.art / "songs" / "tune" / "illustrated-film" / "renders"
        renders.mkdir(parents=True)
        left = f".rerender-{'0a' * 16}.mp4"
        (renders / left).write_bytes(b"half")
        with studio.FILMING:
            _, answer, _ = self.film(self.RENDERS)
        self.assertEqual((answer["exit"], answer["output"]), (1, "A film render is running; nothing ran."))
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"last film", left: b"half"})
        self.film(self.RENDERS)
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"new film"})

    def test_a_songs_first_film_renders_with_no_renders_folder_yet(self):
        """Review of sd:15997: the clean-up listed a folder that was not there, so a first render never started."""
        status, answer, renders = self.film(self.RENDERS, last=False)
        self.assertEqual((status, answer.get("exit")), (200, 0), answer)
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"new film"})

    def test_a_film_render_leaves_files_that_only_share_its_prefix(self):
        """Review of sd:15997: the clean-up deleted every `.rerender-*.mp4`, so a file the operator kept went too."""
        renders = self.art / "songs" / "tune" / "illustrated-film" / "renders"
        renders.mkdir(parents=True)
        others = {name: b"kept" for name in (".rerender-notes.mp4", f".rerender-{'0a' * 16}-old.mp4",
                                             f".rerender-{'0A' * 16}.mp4", f".rerender-{'0a' * 15}.mp4")}
        for name, body in others.items():
            (renders / name).write_bytes(body)
        self.film(self.RENDERS)
        self.assertEqual(self.kept(renders), {"Who Pays?.mp4": b"new film", **others})

    def test_a_film_whose_script_names_no_film_in_renders_runs_nothing(self):
        for render in ("npx example render", "npx example render --output", "npx example render --output ../out.mp4",
                       "npx example render --output renders/../../x.mp4", "npx example render --output renders/.x.mp4",
                       "npx example render --output renders/notes.txt",
                       "npx example render --output renders/a.mp4 --output renders/b.mp4", "make film --output renders/a.mp4",
                       "npx example render --output 'renders/a.mp4", "", 7, None):
            with self.subTest(render=render), self.assertRaisesRegex(ValueError, "illustrated-film/.*; nothing ran"):
                self.film("touch ran\n", render)
        folder = self.art / "songs" / "tune" / "illustrated-film"
        self.assertFalse((folder / "ran").exists())
        for text in ("{", "[]", '{"scripts": []}', None):
            with self.subTest(package=text), self.assertRaisesRegex(ValueError, "illustrated-film/.*; nothing ran"):
                (folder / "package.json").unlink() if text is None else (folder / "package.json").write_text(text, encoding="utf-8")
                self.run_action(action="studio.song", project="art/songs/tune", verb="film")

    def test_a_renders_folder_that_links_elsewhere_renders_nothing(self):
        folder, outside = self.art / "songs" / "tune" / "illustrated-film", Path(self.tmp.name) / "elsewhere"
        folder.mkdir()
        outside.mkdir()
        (folder / "renders").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "illustrated-film/.*; nothing ran"):
            self.film(self.RENDERS)
        self.assertEqual(self.kept(outside), {"Who Pays?.mp4": b"last film"})

    def test_a_verb_off_the_list_or_a_project_of_another_kind_runs_nothing(self):
        cases = [("studio.episode", "art/gang/episodes/door", "rm"), ("studio.song", "art/songs/tune", "import"),
                 ("studio.episode", "art/shirts/cat", "check"), ("studio.song", "art/gang/episodes/door", "validate")]
        for action, project, verb in cases:
            with self.subTest(action=action, project=project, verb=verb), self.assertRaises(ValueError):
                self.run_action(action=action, project=project, verb=verb)

    def test_a_project_with_no_tool_above_it_runs_nothing(self):
        (self.art / "songs" / "tools" / "song_pipeline.py").unlink()
        with self.assertRaisesRegex(ValueError, "no songs/tools/song_pipeline.py|no tools/song_pipeline.py"):
            self.run_action(action="studio.song", project="art/songs/tune", verb="validate")

    def test_a_slow_action_answers_504_unknown(self):
        (self.art / "Makefile").write_text("check:\n\t@sleep 5\n", encoding="utf-8")
        with mock.patch.object(studio, "CHECK_SECONDS", 1):
            status, answer = self.run_action(action="studio.check", project="art/shirts/cat")
        self.assertEqual((status, answer["outcome"]), (504, "unknown"))

    def test_session_starts_claude_in_herdr_and_notes_the_item(self):
        from sd_dashboard import fix_session
        with_built_ins(self)  # Session goes with the Sessions plugin (sd:16358)
        number = self.item("Cat shirt")
        name_item(self.root, number)
        launched = []
        with mock.patch.object(fix_session, "_launch", lambda d, label, text: launched.append((d, label, text)) or "pane-7"):
            status, answer = self.run_action(action="studio.session", project="art/shirts/cat")
        self.assertEqual((status, answer["exit"]), (200, 0), answer)
        directory, label, text = launched[0]
        self.assertEqual((directory, label), (self.art.resolve(), "studio-art-shirts-cat"))
        self.assertIn("shirts/cat/project.json", text)
        self.assertNotIn("A cat on a shirt", text, "the brief is read from the file, never typed from the page")
        notes = self.connection.execute("SELECT body FROM note WHERE item = ?", (number,)).fetchall()
        self.assertIn("pane pane-7", notes[-1]["body"])

    def test_session_with_herdr_down_or_a_note_that_fails_says_so(self):
        from sd_dashboard import fix_session
        with_built_ins(self)  # Session goes with the Sessions plugin (sd:16358)
        with mock.patch.object(fix_session, "_launch", lambda *_: (503, {"error": "Fix failed: herdr is not running"})):
            status, answer = self.run_action(action="studio.session", project="art/shirts/cat")
        self.assertEqual((status, answer["exit"], answer["output"]), (200, 1, "herdr is not running"))
        name_item(self.root, 9999)
        with mock.patch.object(fix_session, "_launch", lambda *_: "pane-8"):
            status, answer = self.run_action(action="studio.session", project="art/shirts/cat")
        self.assertEqual(answer["exit"], 1)
        self.assertIn("claude started in herdr pane pane-8, but the note on sd:9999 was not recorded", answer["output"])


class TheRange(unittest.TestCase):
    def test_each_header_shape_answers_its_status_and_bytes(self):
        cases = {
            None: (200, 0, 1000), "": (200, 0, 1000),
            "bytes=0-99": (206, 0, 100), "bytes=900-": (206, 900, 100), "bytes=-10": (206, 990, 10),
            "bytes=990-5000": (206, 990, 10), "bytes=-5000": (206, 0, 1000),
            "bytes=1000-": (416, 0, 0), "bytes=5000-6000": (416, 0, 0), "bytes=-0": (416, 0, 0),
            "bytes=0-1,5-9": (200, 0, 1000), "bytes=9-1": (200, 0, 1000), "lines=0-9": (200, 0, 1000),
            "bytes=-": (200, 0, 1000), "bytes=a-b": (200, 0, 1000),
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(studio.byte_range(header, 1000), expected)

    def test_an_empty_file_answers_any_range_with_416(self):
        self.assertEqual(studio.byte_range("bytes=0-", 0), (416, 0, 0))
        self.assertEqual(studio.byte_range(None, 0), (200, 0, 0))

    def test_an_open_range_is_cut_at_one_chunk(self):
        size = studio.CHUNK * 3
        self.assertEqual(studio.byte_range("bytes=0-", size), (206, 0, studio.CHUNK))


class TheServer(BrowserSession):
    def setUp(self):
        super().setUp()
        self.root, self.outside = fixture(Path(self.tmp.name))
        register(self.connection, self.root / "example" / "art")
        environment = mock.patch.dict(os.environ, {"REPO_ROOT": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def fetch(self, path, **headers):
        """(status, headers, bytes) for a GET with the session's cookie and `headers`."""
        request = urllib.request.Request(self.base + path, headers={"Cookie": self.cookie, **headers})
        try:
            answer = urllib.request.urlopen(request, timeout=patience(self.http_timeout))
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            return answer.status, answer.headers, answer.read()

    def doc(self):
        """The Studio document the sdw plugin's /api/sdw/studio reads (pack sd:11262)."""
        return studio.document(self.connection)

    def view(self, payload):
        """(status, answer) of the view write the sdw plugin's /api/sdw/studio/view posts: a refusal is a 400."""
        try:
            return 200, studio.view_request(payload)(self.connection)
        except ValueError as error:
            return 400, {"error": str(error)}

    def test_every_gallery_file_the_api_lists_answers_200_under_its_policy(self):
        doc = self.doc()
        paths = [f["path"] for p in doc["projects"] for r in p["roots"] for f in r["files"]]
        self.assertEqual(len(paths), 3)
        for path in paths:
            with self.subTest(path=path):
                status, headers, _ = self.fetch(f"/studio/files/art/{path}")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Security-Policy"], studio.policy(Path(path)))
        self.assertEqual(self.fetch("/studio/files/art/shirts/cat/candidates/one.png")[1]["Content-Type"], "image/png")

    def test_a_stage_move_posts_the_items_route_and_a_stale_or_skipped_one_writes_nothing(self):
        """The design's criterion: a stage move with a stale revision answers 409 and writes no note; a skip is a 400."""
        number = self.item("Cat shirt")
        name_item(self.root, number)
        cat = self.doc()["projects"][0]
        status, _, out = self.post(f"/api/items/{number}/stage", {"revision": cat["revision"], "stage": cat["next"]})
        self.assertEqual((status, out["item"]["stage"]), (200, "brief"), out)
        before = self.unjournalled()
        status, _, out = self.post(f"/api/items/{number}/stage", {"revision": cat["revision"], "stage": "candidates"})
        self.assertEqual((status, out.get("reload")), (409, True), out)
        self.assertEqual(self.unjournalled(), before)
        fresh = self.doc()["projects"][0]
        for payload in ({"stage": "selected"}, {"stage": "ordered"}, {"stage": "candidates", "reason": "a reason"}):
            with self.subTest(payload=payload):
                status, _, out = self.post(f"/api/items/{number}/stage", {"revision": fresh["revision"], **payload})
                self.assertEqual(status, 400, out)
                self.assertEqual(self.unjournalled(), before)
        status, _, out = self.post(f"/api/items/{number}/stage", {"revision": fresh["revision"], "stage": "candidates"})
        self.assertEqual((status, out["item"]["stage"]), (200, "candidates"), out)

    def test_an_item_no_project_names_still_moves_as_writing_moves_it(self):
        """Guards: the Studio branch takes only an item a project names; any other keeps writing's refusal."""
        from sd_db import workflow

        number = self.item("not a project")
        revision = workflow.item_state(self.connection, number)["revision"]
        status, _, out = self.post(f"/api/items/{number}/stage", {"revision": revision, "stage": "drafting"})
        self.assertEqual(status, 400, out)
        self.assertIn("is not a writing piece", out["error"])

    def test_pin_and_hide_write_the_files_view_and_a_file_not_served_writes_nothing(self):
        path = "art/shirts/cat/candidates/one.png"
        status, out = self.view({"file": path, "hidden": True})
        self.assertEqual((status, out["file"], out["hidden"]), (200, path, True), out)
        status, out = self.view({"file": path, "pinned": True})
        self.assertEqual((status, out["pinned"], out["hidden"]), (200, True, True), out)
        doc = self.doc()
        one = doc["projects"][0]["roots"][0]["files"][0]
        self.assertEqual((one["name"], one["pinned"], one["hidden"], doc["store"]), ("one.png", True, True, {"available": True, "reason": ""}))
        before = self.unjournalled()
        for payload in ({"file": "art/shirts/cat/stray.png", "hidden": True}, {"file": "art/shirts/cat/candidates/out.png", "hidden": True},
                        {"file": path}, {"file": path, "hidden": "yes"}, {"file": path, "tags": ["x"]}, {"hidden": True}):
            with self.subTest(payload=payload):
                status, out = self.view(payload)
                self.assertEqual(status, 400, out)
                self.assertEqual(self.unjournalled(), before)

    def test_pin_and_unpin_write_the_projects_view_and_a_project_not_listed_writes_nothing(self):
        # pack sd:7700: a project pins in the files' view state, under a key no gallery file can take.
        status, out = self.view({"project": "art/shirts/cat", "pinned": True})
        self.assertEqual((status, out["project"], out["pinned"]), (200, "art/shirts/cat", True), out)
        doc = self.doc()
        self.assertEqual({p["id"]: p["pinned"] for p in doc["projects"]}, {"art/shirts/cat": True, "art/songs/broken": False})
        self.assertFalse(any(f["pinned"] for p in doc["projects"] for r in p["roots"] for f in r["files"]))
        status, out = self.view({"project": "art/shirts/cat", "pinned": False})
        self.assertEqual((status, out["pinned"]), (200, False), out)
        doc = self.doc()
        self.assertFalse(doc["projects"][0]["pinned"])
        before = self.unjournalled()
        for payload in ({"project": "art/shirts/none", "pinned": True}, {"project": "art/shirts/cat", "hidden": True},
                        {"project": "art/shirts/cat", "pinned": "yes"}, {"project": "art/shirts/cat"}, {"project": 7, "pinned": True},
                        {"project": "art/shirts/cat", "file": "art/shirts/cat/candidates/one.png", "pinned": True}):
            with self.subTest(payload=payload):
                status, out = self.view(payload)
                self.assertEqual(status, 400, out)
                self.assertEqual(self.unjournalled(), before)

    def test_a_range_on_an_mp4_answers_206_with_its_bytes(self):
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/clip.mp4", Range="bytes=0-99")
        self.assertEqual((status, headers["Content-Range"], headers["Accept-Ranges"], body), (206, "bytes 0-99/1000", "bytes", MEDIA[:100]))
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/take.wav", Range="bytes=-10")
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 990-999/1000", MEDIA[990:]))

    def test_a_media_name_with_spaces_and_punctuation_is_linked_encoded_and_served_with_a_range(self):
        """sd:7395: the plugin's studio.js links 'Song Title!.mp4' encoded; the server decodes it and answers 200 and a 206 Range."""
        (self.root / "example" / "art" / "shirts" / "cat" / "media" / "Song Title!.mp4").write_bytes(MEDIA)
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/Song%20Title!.mp4")
        self.assertEqual((status, headers["Content-Type"], body), (200, "video/mp4", MEDIA))
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/Song%20Title%21.mp4", Range="bytes=10-19")
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 10-19/1000", MEDIA[10:20]))
        self.view({"file": "art/shirts/cat/media/Song Title!.mp4", "pinned": True})
        doc = self.doc()
        media = {f["name"]: f for r in doc["projects"][0]["roots"] for f in r["files"]}
        self.assertTrue(media["Song Title!.mp4"]["pinned"])

    def test_a_range_past_the_end_is_416_and_one_that_does_not_parse_gets_the_whole_file(self):
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/clip.mp4", Range="bytes=1000-")
        self.assertEqual((status, headers["Content-Range"], body), (416, "bytes */1000", b""))
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/clip.mp4", Range="bytes=0-1,5-9")
        self.assertEqual((status, headers["Content-Length"], body), (200, "1000", MEDIA))

    def test_audio_and_video_answer_without_a_sandbox_and_an_image_keeps_it(self):
        """pack sd:7513: Open loads a file as a top-level document. Under `sandbox` a media document has origin null,
        and Chrome blocks its own load (CORS, ERR_FAILED), so nothing plays; an image, and above all an SVG, keeps it."""
        cat = self.root / "example" / "art" / "shirts" / "cat"
        (cat / "media" / "now.mp3").write_bytes(MEDIA)
        (cat / "candidates" / "mark.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        for tail, status, headers in (("media/now.mp3", 200, {}), ("media/clip.mp4", 200, {}),
                                      ("media/clip.mp4", 206, {"Range": "bytes=0-9"}),
                                      ("media/take.wav", 416, {"Range": "bytes=1000-"})):
            with self.subTest(tail=tail, **headers):
                got, answer, _ = self.fetch(f"/studio/files/art/shirts/cat/{tail}", **headers)
                policy = answer["Content-Security-Policy"]
                self.assertEqual(got, status)
                self.assertNotIn("sandbox", policy)
                self.assertIn("default-src 'none'", policy)
                self.assertIn("media-src 'self'", policy)
                self.assertEqual(answer["X-Content-Type-Options"], "nosniff")
        for tail in ("candidates/mark.svg", "candidates/one.png"):
            with self.subTest(tail=tail):
                got, answer, _ = self.fetch(f"/studio/files/art/shirts/cat/{tail}")
                self.assertEqual((got, answer["Content-Security-Policy"], answer["X-Content-Type-Options"]),
                                 (200, studio.POLICY, "nosniff"))
                self.assertTrue(studio.POLICY.startswith("sandbox;"))

    def test_an_image_ignores_a_range(self):
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/candidates/one.png", Range="bytes=0-1")
        self.assertEqual((status, body, headers.get("Accept-Ranges")), (200, b"\x89PNG one", None))

    def test_a_songs_final_video_is_served_and_another_file_of_its_folder_is_404(self):
        song = self.root / "example" / "art" / "songs" / "tune"
        song.mkdir(parents=True)
        (song / "project.json").write_text(json.dumps({"kind": "song", "title": "Tune"}), encoding="utf-8")
        (song / "final-video.mp4").write_bytes(MEDIA)
        (song / "other.mp4").write_bytes(MEDIA)
        status, headers, body = self.fetch("/studio/files/art/songs/tune/final-video.mp4", Range="bytes=0-9")
        self.assertEqual((status, body, headers["Content-Security-Policy"]), (206, MEDIA[:10], studio.MEDIA_POLICY))
        self.assertEqual(self.fetch("/studio/files/art/songs/tune/other.mp4")[0], 404)

    def test_a_songs_render_with_a_question_mark_is_linked_encoded_and_served_with_a_range(self):
        """pack sd:7514: studio.js links renders/'Who Pays?.mp4' with %3F, so the "?" is no query; the server finds it."""
        song_with_renders(self.root, self.outside)
        status, headers, body = self.fetch("/studio/files/art/songs/tune/illustrated-film/renders/Who%20Pays%3F.mp4", Range="bytes=0-9")
        self.assertEqual((status, headers["Content-Range"], body, headers["Content-Security-Policy"]),
                         (206, "bytes 0-9/1000", MEDIA[:10], studio.MEDIA_POLICY))
        self.assertEqual(self.fetch("/studio/files/art/songs/tune/illustrated-film/renders/Who%20Pays?.mp4")[0], 404)
        for tail in ("renders/drafts/deeper.mp4", "subtitles/Who%20Pays.mp4", "renders/linked.mp4"):
            with self.subTest(tail=tail):
                self.assertEqual(self.fetch(f"/studio/files/art/songs/tune/illustrated-film/{tail}")[0], 404)

    def test_a_path_outside_its_roots_answers_404(self):
        for tail in ("art/shirts/cat/stray.png", "art/shirts/cat/previews/secret.png", "art/shirts/cat/candidates/.hidden.png",
                     "art/shirts/cat/candidates/link.png", "art/shirts/cat/candidates/out.png",
                     "art/shirts/cat/candidates/notes.md", "art/shirts/cat/candidates/../stray.png",
                     "art/shirts/cat/candidates/%2e%2e/stray.png", "art/shirts/cat/project.json", "missing/a.png", "art"):
            with self.subTest(tail=tail):
                self.assertEqual(self.fetch(f"/studio/files/{tail}")[0], 404)

    def test_a_file_without_a_session_is_refused(self):
        request = urllib.request.Request(self.base + "/studio/files/art/shirts/cat/candidates/one.png")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=patience(self.http_timeout))
        refused.exception.close()
        self.assertEqual(refused.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
