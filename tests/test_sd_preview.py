"""The `preview` declaration's validator (sd:15925): what `served` and `none` hold, and what is refused."""

from __future__ import annotations

import json
import pathlib
import random
import sys
import unittest
import urllib.parse
from typing import Any

from sd_db.repos import DECLARATION_KINDS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parents[1] / "lib" / "sd_pack"))
import sd_lib  # noqa: E402

SERVED = {"kind": "served", "start": ["dashboard/dashboard.sh", "serve", "--port", "0"], "address": "http://192.0.2.1:8001/"}


def problems(value: Any) -> list[str]:
    return sd_lib.declaration_problems("preview", value)


class ThePreviewDeclaration(unittest.TestCase):
    def test_preview_is_a_kind_in_both_tuples(self) -> None:
        self.assertIn("preview", sd_lib.DECLARATION_KINDS)
        self.assertIn("preview", DECLARATION_KINDS)

    def test_served_and_none_read(self) -> None:
        for value in (SERVED, {**SERVED, "trains": {"15925": 16001}}, {**SERVED, "address": "https://example.test"},
                      {**SERVED, "start": ["serve", "--name", ""], "trains": {}}, {"kind": "none"},
                      {"kind": "none", "trains": {"15925": 15925, "7": 8}}):
            with self.subTest(value=value):
                self.assertEqual(problems(value), [])

    def test_a_later_or_unknown_kind_is_refused(self) -> None:
        for value in ({}, {"kind": "bogus"}, {"kind": "static", "start": ["x"], "build": ["y"]},
                      {"kind": "command"}, {"kind": "Served"}, {"kind": ["served"]}, {"kind": {"served": 1}},
                      {"kind": None}, {"kind": 1}):
            with self.subTest(value=value):
                self.assertEqual(problems(value), ["the preview declaration: kind is served or none"])

    def test_each_field_is_refused_when_wrong(self) -> None:
        long = "x" * 100000
        cases = {
            "takes no": [{**SERVED, "build": ["make"]}, {**SERVED, "port": 1}, {**SERVED, long: 1},
                         {"kind": "none", "start": ["x"]}, {"kind": "none", "address": "http://example.test"}],
            "start is": [{**SERVED, "start": value} for value in
                         (None, "serve", [], [""], [1], [None], [["serve"]], ["serve", long], ["a\x00b"], ["x"] * 65,
                          {"0": "serve"})],
            "address is": [{**SERVED, "address": value} for value in
                           (None, "", 1, ["http://example.test"], "example.test", "ftp://example.test",
                            "javascript:alert(1)", "http://", "http:///path", "http://example.test/a b",
                            "http://example.test\n", "http://exa\x07mple.test", "http://example.test/" + long)],
            "trains maps": [{"kind": "none", "trains": value} for value in
                            (None, [], "15925", {"sd:1": 2}, {"0": 2}, {"01": 2}, {"1": "2"}, {"1": 0}, {"1": -1},
                             {"1": True}, {"1": 1.5}, {"1": [2]}, {"1": {"2": 3}}, {"1": 10**30}, {long: 1}, {1: 2})],
        }
        for needle, values in cases.items():
            for value in values:
                with self.subTest(needle=needle, value=str(value)[:80]):
                    found = problems(value)
                    self.assertEqual(len(found), 1, str(found)[:200])
                    self.assertIn(needle, found[0])
        self.assertEqual(len(problems({"kind": "served"})), 2)

    def test_the_address_names_a_host_and_a_port_that_can_be_opened(self) -> None:
        for address in ("http://example.test:65535", "http://example.test:1/x", "https://host", "http://my-host.example.test./",
                        "http://192.0.2.1:8001", "http://[2001:db8::1]:8001/x", "https://[::1]", "http://example.test?q=1"):
            with self.subTest(address=address):
                self.assertEqual(problems({**SERVED, "address": address}), [])
        for address in ("http://:8001", "http://.", "http://...:80", "http://a..b", "http://-", "http://example.test:0",
                        "http://example.test:65536", "http://example.test:999999999999", "http://example.test:http",
                        "http://example.test:", "http://example.test:-1", "http://example.test:80:80",
                        "http://999.999.999.999", "http://192.0.2", "http://[]", "http://[::g]", "http://[192.0.2.1]",
                        "http://[::1", "http://::1", "http://[::1]x", "http://user@:8001", "http://user:pw@example.test",
                        "http://example.test\\@other.test", "http://exa%20mple.test"):
            with self.subTest(address=address):
                self.assertEqual(problems({**SERVED, "address": address}),
                                 ["the preview declaration: address is an http or https URL of at most 2000 characters, "
                                  "with a host, any port from 1 to 65535 and no user name"])

    def test_no_string_holds_a_surrogate(self) -> None:
        """A lone surrogate does not encode as UTF-8, so the row's writer raised on it."""
        lone = "\ud800"
        for value in ({**SERVED, "start": ["serve", lone]}, {**SERVED, "start": ["\udfff"]},
                      {**SERVED, "address": "http://example.test/" + lone}, {**SERVED, "address": f"http://{lone}.test"},
                      {**SERVED, "kind": lone}, {**SERVED, lone: 1}, {"kind": "none", "trains": {lone: 1}},
                      {"kind": "none", "trains": {"1": lone}}):
            with self.subTest(value=ascii(value)[:120]):
                found = problems(value)
                self.assertEqual(len(found), 1, ascii(found))
                found[0].encode()

    def test_any_value_is_answered_with_a_list_and_never_raises(self) -> None:
        draw = random.Random(15925)
        leaves: list[Any] = [None, True, False, 0, -1, 1.5, float("nan"), 10**5000, "", "served", "none", "\x00",
                             "é", "\ud800", "x" * 100000, "http://example.test", "1", "http://:1", "http://.",
                             "http://[::1]:65535", "http://h:0", "http://h:65536", "http://h:x", ["serve"], ["\udfff"]]
        keys = ["kind", "start", "address", "trains", "build", "1", "", "x" * 1000]

        def value(depth: int) -> Any:
            shape = draw.randrange(4 if depth < 4 else 1)
            if shape == 1:
                return [value(depth + 1) for _ in range(draw.randrange(4))]
            if shape in (2, 3):
                return {draw.choice(keys): value(depth + 1) for _ in range(draw.randrange(5))}
            return draw.choice(leaves)

        for round_ in range(3000):
            made = value(0)
            if round_ % 2:
                made = {"kind": draw.choice(["served", "none"]), **(made if isinstance(made, dict) else {"trains": made})}
            if round_ % 4 == 1:  # a served shape, so the leaves reach each field's own check
                made = {"kind": "served", "start": draw.choice([["serve"], ["serve", value(3)]]),
                        "address": draw.choice(["http://example.test", value(3)])}
            found = problems(made)
            self.assertIsInstance(found, list)
            if not isinstance(made, dict) or made.get("kind") not in ("served", "none"):
                self.assertTrue(found)
            elif not found:  # what is accepted can be stored and opened
                json.dumps(made, ensure_ascii=False).encode()
                if made["kind"] == "served":
                    address = urllib.parse.urlsplit(made["address"])
                    self.assertTrue(address.hostname and address.hostname.strip("."), made["address"])
                    self.assertTrue(address.port is None or 0 < address.port <= 65535, made["address"])


if __name__ == "__main__":
    unittest.main()
