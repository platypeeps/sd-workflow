"""Studio's files (sd:6920): which address `/studio/files/` serves, under which policy, and the ranges it answers. The
screen and its tests are the Studio plugin's since sd:16367.

Every case builds its own `REPO_ROOT` with a registered repository and its `project.json` files.
"""

from __future__ import annotations

import json
import os
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from sd_dashboard import studio
from sd_db.testing import patience
from support import ScreenCase  # type: ignore[import-not-found]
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


class TheFiles(ScreenCase):
    def setUp(self):
        super().setUp()
        self.root, self.outside = fixture(Path(self.tmp.name))
        self.art = self.root / "example" / "art"
        register(self.connection, self.art)

    def served(self, tail, root=None):
        """The file `tail` serves, as resolved, or None."""
        found = studio.located(self.connection, tail, root or self.root)
        return found and found[0]

    def project(self, folder: str, data) -> Path:
        """A project at `folder` of the repository, its `project.json` holding `data`."""
        path = self.art / folder
        path.mkdir(parents=True, exist_ok=True)
        (path / "project.json").write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_a_project_json_with_no_kind_or_of_another_shape_serves_nothing_and_stops_no_other(self):
        for number, data in enumerate(({"roots": {"media": "media"}}, [], 7, {"kind": "song", "roots": ["media"]},
                                       {"kind": "song", "roots": {"media": 7}}, {"kind": "song", "roots": {"media": "../p0/media"}},
                                       {"kind": ["song"]}, {"kind": "song", "roots": {"poster": "media"}},
                                       {"kind": "song", "roots": {"media": "gone"}})):
            with self.subTest(data=data):
                media = self.project(f"p{number}", data) / "media"
                media.mkdir()
                (media / "a.mp3").write_bytes(MEDIA)
                self.assertIsNone(self.served(f"art/p{number}/media/a.mp3"))
        self.assertIsNotNone(self.served("art/shirts/cat/candidates/one.png"))

    def test_a_project_in_build_output_or_too_deep_serves_nothing(self):
        for folder in ("build/p", ".hidden/p", "a/b/c/d/e"):
            media = self.project(folder, {"kind": "song", "roots": {"media": "media"}}) / "media"
            media.mkdir()
            (media / "a.mp3").write_bytes(MEDIA)
            with self.subTest(folder=folder):
                self.assertIsNone(self.served(f"art/{folder}/media/a.mp3"))

    def test_a_songs_final_video_is_served_and_nothing_else_in_its_folder_is(self):
        song = self.project("songs/tune", {"kind": "song"})
        (song / "final-video.mp4").write_bytes(MEDIA)
        (song / "other.mp4").write_bytes(MEDIA)
        self.assertEqual(self.served("art/songs/tune/final-video.mp4"), (song / "final-video.mp4").resolve())
        self.assertIsNone(self.served("art/songs/tune/other.mp4"))
        self.project("songs/tune", {"kind": "episode"})
        self.assertIsNone(self.served("art/songs/tune/final-video.mp4"), "the file is a song's output alone")

    def test_a_final_video_that_links_out_of_its_folder_is_not_served(self):
        song = self.project("songs/tune", {"kind": "song"})
        (self.outside / "film.mp4").write_bytes(MEDIA)
        (song / "final-video.mp4").symlink_to(self.outside / "film.mp4")
        self.assertIsNone(self.served("art/songs/tune/final-video.mp4"))

    def test_a_songs_films_in_its_renders_folder_are_served_and_nothing_deeper(self):
        """sd:7514: a song's films land in illustrated-film/renders/<Title>.mp4."""
        renders = song_with_renders(self.root, self.outside) / "illustrated-film" / "renders"
        for name in ("All Rise! (Subtitled).mp4", "Don't Stop.mp4", "Who Pays?.mp4"):
            self.assertEqual(self.served(quote(f"art/songs/tune/illustrated-film/renders/{name}")), (renders / name).resolve())
        for tail in ("renders/drafts/deeper.mp4", "subtitles/Who%20Pays.mp4", "renders/notes.md", "renders/.partial.mp4",
                     "renders/linked.mp4", "renders/inside.mp4", "renders"):
            with self.subTest(tail=tail):
                self.assertIsNone(self.served(f"art/songs/tune/illustrated-film/{tail}"))
        self.assertIsNone(self.served("art/songs/tune/Who%20Pays%3F.mp4"))

    def test_a_repository_outside_repo_root_or_unregistered_or_a_missing_repo_root_serves_nothing(self):
        for path in (Path(self.tmp.name) / "elsewhere", self.root / "example" / "loose"):
            (path / "p" / "media").mkdir(parents=True)
            (path / "p" / "media" / "a.mp3").write_bytes(MEDIA)
            (path / "p" / "project.json").write_text('{"kind": "song", "roots": {"media": "media"}}', encoding="utf-8")
        register(self.connection, Path(self.tmp.name) / "elsewhere")
        for tail, root in (("elsewhere/p/media/a.mp3", None), ("loose/p/media/a.mp3", None),
                           ("art/shirts/cat/candidates/one.png", Path(self.tmp.name) / "no-such-root")):
            with self.subTest(tail=tail):
                self.assertIsNone(self.served(tail, root))

    def test_two_registered_repositories_with_one_name_are_each_served_under_their_parent(self):
        """sd:7392: two checkouts named art under different parents are each keyed parent-name."""
        twin = self.root / "other" / "art"
        (twin / "p" / "media").mkdir(parents=True)
        (twin / "p" / "media" / "a.mp3").write_bytes(MEDIA)
        (twin / "p" / "project.json").write_text('{"kind": "song", "roots": {"media": "media"}}', encoding="utf-8")
        register(self.connection, twin)
        self.assertIsNotNone(self.served("example-art/shirts/cat/candidates/one.png"))
        self.assertIsNotNone(self.served("other-art/p/media/a.mp3"))
        self.assertIsNone(self.served("art/shirts/cat/candidates/one.png"))

    def test_a_qualified_key_that_still_clashes_or_is_no_name_is_not_served(self):
        """sd:7392: example/art keys as example-art, which a checkout of that name holds already; `_drafts-art` is no
        URL segment."""
        for path in (self.root / "_drafts" / "art", self.root / "x" / "example-art"):
            (path / "p" / "media").mkdir(parents=True)
            (path / "p" / "media" / "a.mp3").write_bytes(MEDIA)
            (path / "p" / "project.json").write_text('{"kind": "song", "roots": {"media": "media"}}', encoding="utf-8")
            register(self.connection, path)
        for tail in ("example-art/shirts/cat/candidates/one.png", "example-art/p/media/a.mp3", "_drafts-art/p/media/a.mp3"):
            with self.subTest(tail=tail):
                self.assertIsNone(self.served(tail))

    def test_a_dot_a_hidden_or_a_control_name_never_resolves_and_a_title_does(self):
        """sd:7395: the looser last-segment rule still refuses '..', a leading dot, a control or format character."""
        media = self.art / "shirts" / "cat" / "media"
        for name in ("Song Title!.mp4", ".hidden.mp4", "bell\x07.mp4", "rtl\u202egnp.mp4"):
            (media / name).write_bytes(MEDIA)
        self.assertEqual(studio.located(self.connection, "art/shirts/cat/media/Song%20Title%21.mp4", self.root),
                         ((media / "Song Title!.mp4").resolve(), "video/mp4"))
        for tail in ("art/shirts/cat/media/.hidden.mp4", "art/shirts/cat/media/bell%07.mp4", "art/shirts/cat/media/rtl%E2%80%AEgnp.mp4",
                     "art/shirts/cat/media/..", "art/shirts/cat/media/%2E%2E%2Fclip.mp4", "art/shirts/cat/media/..%2F..%2Fstray.png",
                     "art/shirts/cat/media/a%00.mp4"):
            with self.subTest(tail=tail):
                self.assertIsNone(self.served(tail))
        for name in ("..", ".", ".mp4", "a/b.mp4", "a\x00.mp4", "tab\t.mp4", "", "Song Title!.mp4"):
            with self.subTest(name=name):
                self.assertEqual(studio.file_name(name), name == "Song Title!.mp4")

def name_item(root: Path, item: int, folder: str = "shirts/cat") -> None:
    """The project at `folder` names `item` as its sd item."""
    manifest = root / "example" / "art" / folder / "project.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "item": f"sd:{item}"}), encoding="utf-8")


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

    def test_every_file_in_a_root_answers_200_under_its_policy(self):
        for path, kind in (("candidates/one.png", "image/png"), ("media/clip.mp4", "video/mp4"), ("media/take.wav", "audio/wav")):
            with self.subTest(path=path):
                status, headers, _ = self.fetch(f"/studio/files/art/shirts/cat/{path}")
                self.assertEqual((status, headers["Content-Type"]), (200, kind))
                self.assertEqual(headers["Content-Security-Policy"], studio.policy(Path(path)))

    def test_an_item_a_project_names_has_no_stage_move_in_the_core(self):
        """sd:16367: the Studio plugin's own route moves it. The core's items route keeps writing's refusal for it."""
        from sd_db import workflow

        number = self.item("Cat shirt")
        manifest = self.root / "example" / "art" / "shirts" / "cat" / "project.json"
        manifest.write_text(json.dumps({"kind": "shirt", "item": f"sd:{number}"}), encoding="utf-8")
        revision, before = workflow.item_state(self.connection, number)["revision"], self.unjournalled()
        for stage, why in (("brief", "unknown writing stage"), ("drafting", "is not a writing piece")):
            with self.subTest(stage=stage):
                status, _, out = self.post(f"/api/items/{number}/stage", {"revision": revision, "stage": stage})
                self.assertEqual(status, 400, out)
                self.assertIn(why, out["error"])
                self.assertEqual(self.unjournalled(), before)

    def test_a_range_on_an_mp4_answers_206_with_its_bytes(self):
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/clip.mp4", Range="bytes=0-99")
        self.assertEqual((status, headers["Content-Range"], headers["Accept-Ranges"], body), (206, "bytes 0-99/1000", "bytes", MEDIA[:100]))
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/take.wav", Range="bytes=-10")
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 990-999/1000", MEDIA[990:]))

    def test_a_media_name_with_spaces_and_punctuation_is_linked_encoded_and_served_with_a_range(self):
        """sd:7395: the page links 'Song Title!.mp4' encoded; the server decodes it and answers 200 and a 206 Range."""
        (self.root / "example" / "art" / "shirts" / "cat" / "media" / "Song Title!.mp4").write_bytes(MEDIA)
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/Song%20Title!.mp4")
        self.assertEqual((status, headers["Content-Type"], body), (200, "video/mp4", MEDIA))
        status, headers, body = self.fetch("/studio/files/art/shirts/cat/media/Song%20Title%21.mp4", Range="bytes=10-19")
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 10-19/1000", MEDIA[10:20]))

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
