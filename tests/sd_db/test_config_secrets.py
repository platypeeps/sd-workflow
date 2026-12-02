"""read_env resolves `@secret:<name>` through system's st_secret (sd:11642).

A fake system checkout holds a stub lib/config.sh; no backend lives in code.
"""

import os
import tempfile
import time
import unittest
from pathlib import Path

from sd_db import config

STUB = """\
st_secret() {
    case "$1" in
        tok) printf 's3cret-value' ;;
        slow) sleep 30 ;;
        *) printf '%s: secret %s did not resolve.\\n' "$2" "$1" >&2; return 1 ;;
    esac
}
"""


class ReadEnvSecretTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "system/lib").mkdir(parents=True)
        (self.root / "system/lib/config.sh").write_text(STUB, encoding="utf-8")
        (self.root / "config/ha-mcp").mkdir(parents=True)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
                    "SYSTEM_TOOLS_CONFIG": str(self.root / "config"),
                    "SYSTEM_TOOLS_ROOT": str(self.root / "system")}

    def write(self, text):
        (self.root / "config/ha-mcp/.env").write_text(text, encoding="utf-8")

    def setting(self, name, env=None, **kw):
        env = self.env if env is None else env
        return config.setting(name, config.read_env("ha-mcp", env), env, **kw)

    def test_a_ref_resolves(self):
        self.write("TOKEN=@secret:tok\nPLAIN=x\n")
        self.assertEqual(self.setting("TOKEN"), "s3cret-value")
        self.assertEqual(self.setting("PLAIN"), "x")

    def test_a_ref_the_caller_does_not_read_is_never_resolved(self):
        # Review of sd:11642: a failing ref for an unread name broke Gmail.
        self.write("EMAIL_FROM=operator@example.test\nNOTIFY_TOKEN=@secret:missing\n")
        self.assertEqual(self.setting("EMAIL_FROM"), "operator@example.test")

    def test_an_exported_value_wins_and_the_ref_is_never_read(self):
        self.write("TOKEN=@secret:missing\n")
        for exported in ("mine", ""):
            self.assertEqual(self.setting("TOKEN", dict(self.env, TOKEN=exported)), exported)

    def test_a_failing_ref_raises_naming_the_var_not_a_value(self):
        self.write("TOKEN=@secret:missing\n")
        with self.assertRaises(config.SecretError) as caught:
            self.setting("TOKEN")
        self.assertIn("TOKEN", str(caught.exception))
        self.assertNotIn("s3cret-value", str(caught.exception))

    def test_a_missing_system_checkout_raises_naming_the_path(self):
        env = dict(self.env, SYSTEM_TOOLS_ROOT=str(self.root / "absent"))
        with self.assertRaises(config.SecretError) as caught:
            config.secret("tok", "TOKEN", env)
        self.assertIn(str(self.root / "absent/lib/config.sh"), str(caught.exception))
        # sd:11398's ruling: read_env keeps the value as written there.
        self.write("TOKEN=@secret:tok\n")
        self.assertEqual(self.setting("TOKEN", env), "@secret:tok")

    def test_a_stalled_lookup_stops_at_its_deadline(self):
        # Review of sd:11642: st_secret's child (sleep, as op) holds the
        # pipe; the whole group must die at the deadline.
        self.write("TOKEN=@secret:slow\n")
        started = time.monotonic()
        with self.assertRaises(config.SecretError) as caught:
            self.setting("TOKEN", timeout=0.5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("TOKEN", str(caught.exception))
        self.assertIn("0.5 s", str(caught.exception))

    def test_read_env_file_stays_raw(self):
        self.write("TOKEN=@secret:tok\n")
        path = self.root / "config/ha-mcp/.env"
        self.assertEqual(config.read_env_file(path, self.env), {"TOKEN": "@secret:tok"})


if __name__ == "__main__":
    unittest.main()
