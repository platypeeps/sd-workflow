"""read_env resolves `@secret:<name>` through system's st_secret (sd:11642).

A fake system checkout holds a stub lib/config.sh; no backend lives in code.
"""

import os
import tempfile
import unittest
from pathlib import Path

from sd_db import config

STUB = """\
st_secret() {
    case "$1" in
        tok) printf 's3cret-value' ;;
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

    def test_a_ref_resolves(self):
        self.write("TOKEN=@secret:tok\nPLAIN=x\n")
        self.assertEqual(config.read_env("ha-mcp", self.env), {"TOKEN": "s3cret-value", "PLAIN": "x"})

    def test_an_exported_value_wins_and_the_ref_is_never_read(self):
        self.write("TOKEN=@secret:missing\n")
        for exported in ("mine", ""):
            env = dict(self.env, TOKEN=exported)
            self.assertEqual(config.read_env("ha-mcp", env), {"TOKEN": exported})

    def test_a_failing_ref_raises_naming_the_var_not_a_value(self):
        self.write("TOKEN=@secret:missing\n")
        with self.assertRaises(config.SecretError) as caught:
            config.read_env("ha-mcp", self.env)
        self.assertIn("TOKEN", str(caught.exception))
        self.assertNotIn("s3cret-value", str(caught.exception))

    def test_a_missing_system_checkout_raises_naming_the_path(self):
        self.write("TOKEN=@secret:tok\n")
        env = dict(self.env, SYSTEM_TOOLS_ROOT=str(self.root / "absent"))
        with self.assertRaises(config.SecretError) as caught:
            config.read_env("ha-mcp", env)
        self.assertIn(str(self.root / "absent/lib/config.sh"), str(caught.exception))

    def test_read_env_file_stays_raw(self):
        self.write("TOKEN=@secret:tok\n")
        path = self.root / "config/ha-mcp/.env"
        self.assertEqual(config.read_env_file(path, self.env), {"TOKEN": "@secret:tok"})


if __name__ == "__main__":
    unittest.main()
