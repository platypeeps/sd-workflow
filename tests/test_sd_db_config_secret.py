"""sd:11398: `sd_db.config.read_env` resolves `VAR=@secret:<name>` through
system's `st_secret`, the one reader (system sd:11312), as its twin
`lib/system_tools_config.read_env` in the system checkout does."""

import os
import pathlib
import tempfile
import unittest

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
            config.read_env("example", self.env)
        text = str(caught.exception)
        self.assertIn("TOKEN: secret gone-token did not resolve", text)
        self.assertIn("Export TOKEN", text)
        self.assertNotIn("from-store", text)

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
            config.read_env("example", self.env)
        self.assertIn("Export TOKEN", str(caught.exception))

    def test_a_secret_error_is_a_value_error_callers_already_catch(self) -> None:
        """home_screen catches `ValueError` from this reader, as for `EnvFileError`."""
        self.assertTrue(issubclass(config.SecretError, ValueError))


if __name__ == "__main__":
    unittest.main()
