"""sd:11398: `sd_db.config.read_env` resolves `VAR=@secret:<name>` through
system's `st_secret`, the one reader (system sd:11312), as its twin
`lib/system_tools_config.read_env` in the system checkout does."""

import os
import pathlib
import tempfile
import unittest
import unittest.mock

from sd_db import config

# A stand-in for the system checkout's `lib/config.sh`: `st_secret NAME VAR`
# prints the value of a known name and fails with the reader's text otherwise.
FAKE_CONFIG_SH = """\
st_secret() {
    case "$1" in
        example-token) printf '%s' 'from-store' ;;
        *) printf '%s: secret %s did not resolve from op://v/%s/credential.\\n' "${2:-st_secret}" "$1" "$1" >&2
           printf '  Export %s, or store it there and list %s in the registry.\\n' "$2" "$1" >&2
           return 1 ;;
    esac
}
"""


class ReadEnvResolvesSecretRefs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = pathlib.Path(self._tmp.name)
        self.system = base / "system-checkout"
        (self.system / "lib").mkdir(parents=True)
        (self.system / "lib/config.sh").write_text(FAKE_CONFIG_SH, encoding="utf-8")
        self.conf = base / "config"
        (self.conf / "example").mkdir(parents=True)
        self.env = {"HOME": str(base), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "SYSTEM_TOOLS_CONFIG": str(self.conf), "SYSTEM_TOOLS_ROOT": str(self.system)}

    def dotenv(self, text: str) -> None:
        (self.conf / "example/.env").write_text(text, encoding="utf-8")

    def test_a_ref_resolves_and_a_plain_value_stays(self) -> None:
        self.dotenv("TOKEN=@secret:example-token\nPLAIN=1\n")
        self.assertEqual(config.read_env("example", self.env), {"TOKEN": "from-store", "PLAIN": "1"})

    def test_an_exported_value_wins_and_its_ref_is_never_read(self) -> None:
        self.dotenv("TOKEN=@secret:gone-token\n")
        self.assertEqual(config.read_env("example", {**self.env, "TOKEN": ""}), {"TOKEN": ""})

    def test_an_unresolved_ref_raises_the_readers_text(self) -> None:
        self.dotenv("TOKEN=@secret:gone-token\n")
        with self.assertRaises(config.SecretError) as caught:
            config.read_env("example", self.env)["TOKEN"]
        text = str(caught.exception)
        self.assertIn("TOKEN: secret gone-token did not resolve", text)
        self.assertIn("Export TOKEN", text)
        self.assertNotIn("from-store", text)

    def test_an_unresolved_ref_fails_only_its_own_key(self) -> None:
        """Review of bundle 2573: a locked store raised for the whole file, so Gmail drafts, which
        read only EMAIL_FROM from notify/.env, failed on its NTFY_TOKEN ref."""
        self.dotenv("NTFY_TOKEN=@secret:gone-token\nEMAIL_FROM=operator@example.test\n")
        saved = config.read_env("example", self.env)
        self.assertEqual(config.setting("EMAIL_FROM", saved, {}), "operator@example.test")
        self.assertIn("NTFY_TOKEN", saved)
        with self.assertRaises(config.SecretError):
            config.setting("NTFY_TOKEN", saved, {})

    def test_a_ref_is_not_looked_up_until_its_key_is_read(self) -> None:
        """Bundle 2573 review: a stalled store held Gmail drafts, which read only EMAIL_FROM, for the
        reader's 120 s timeout while it resolved NTFY_TOKEN."""
        self.dotenv("NTFY_TOKEN=@secret:gone-token\nEMAIL_FROM=operator@example.test\n")
        with unittest.mock.patch.object(config, "secret", side_effect=AssertionError("looked up")) as lookup:
            saved = config.read_env("example", self.env)
            self.assertEqual(config.setting("EMAIL_FROM", saved, {}), "operator@example.test")
        lookup.assert_not_called()

    def test_no_system_checkout_reads_the_ref_as_before(self) -> None:
        """Review round 3 of sd:11398: a home with no system checkout has no secret reader; before
        this change `read_env` returned the value as written, and every reader of the file worked."""
        self.dotenv("TOKEN=@secret:example-token\nPLAIN=1\n")
        (self.system / "lib/config.sh").unlink()
        self.assertEqual(config.read_env("example", self.env), {"TOKEN": "@secret:example-token", "PLAIN": "1"})

    def test_a_checkout_without_st_secret_reads_the_ref_as_before(self) -> None:
        """Review of sd:11398: a system checkout that predates system sd:11312 has a config.sh with
        no st_secret. The ref stays as written, as on the base; it raised, breaking the file's readers."""
        self.dotenv("TOKEN=@secret:example-token\nPLAIN=1\n")
        (self.system / "lib/config.sh").write_text("st_shared() { :; }\n", encoding="utf-8")
        self.assertEqual(config.read_env("example", self.env), {"TOKEN": "@secret:example-token", "PLAIN": "1"})

    def test_secret_itself_says_the_reader_is_absent(self) -> None:
        """A direct caller of `secret` has no value to fall back to: it learns why, with both remedies."""
        (self.system / "lib/config.sh").write_text("st_shared() { :; }\n", encoding="utf-8")
        with self.assertRaises(config.NoSecretReader) as caught:
            config.secret("example-token", "TOKEN", self.env)
        text = str(caught.exception)
        self.assertIn("TOKEN: secret example-token did not resolve", text)
        self.assertIn("defines no st_secret", text)
        self.assertIn("Export TOKEN", text)
        self.assertTrue(issubclass(config.NoSecretReader, config.SecretError))

    def test_a_config_sh_that_fails_to_source_is_named(self) -> None:
        """Class pass: a config.sh that exits while sourced is the same unread reader."""
        self.dotenv("TOKEN=@secret:example-token\n")
        (self.system / "lib/config.sh").write_text("exit 3\n", encoding="utf-8")
        with self.assertRaises(config.SecretError) as caught:
            config.read_env("example", self.env).get("TOKEN")
        self.assertIn("Export TOKEN", str(caught.exception))

    def test_a_secret_error_is_a_value_error_callers_already_catch(self) -> None:
        """The home plugin catches `ValueError` from this reader, as for `EnvFileError`."""
        self.assertTrue(issubclass(config.SecretError, ValueError))


if __name__ == "__main__":
    unittest.main()
