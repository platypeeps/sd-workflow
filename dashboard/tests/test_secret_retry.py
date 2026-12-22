"""sd:15442: an `@secret` dashboard.sh could not read at start is read again in the background."""

import tempfile
import unittest
from pathlib import Path

from sd_dashboard import secret_retry


def _fake(root: Path, st_secret: str, dotenv: str) -> dict:
    """A fake system checkout whose `st_secret` is `st_secret`, and a project-dashboard .env."""
    (root / "system/lib").mkdir(parents=True)
    (root / "system/lib/config.sh").write_text(f"st_secret() {{ {st_secret}; }}\n")
    (root / "config/project-dashboard").mkdir(parents=True)
    (root / "config/project-dashboard/.env").write_text(dotenv)
    return {"PATH": "/usr/bin:/bin", "HOME": str(root), "SYSTEM_TOOLS_CONFIG": str(root / "config"),
            "SYSTEM_TOOLS_ROOT": str(root / "system")}


class SecretRetryTest(unittest.TestCase):

    def setUp(self):
        secret_retry.UNSET.clear()
        self.addCleanup(secret_retry.UNSET.clear)

    def test_a_read_that_timed_out_is_set_when_a_later_read_resolves(self):
        # The first read stalls past its deadline, as op did under launchd; the second answers.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = _fake(root, f'if [ -e "{root}/tried" ]; then printf s3cret-value; '
                              f'else : > "{root}/tried"; sleep 30; fi',
                        "A=@secret:slow\nB=plain\n")
            thread = secret_retry.start(env, delays=(0, 0), timeout=1)
            assert thread is not None
            self.assertEqual(secret_retry.UNSET, {"A": "did not resolve at start; the dashboard reads it again"})
            thread.join(20)
            self.assertFalse(thread.is_alive())
        self.assertEqual(env.get("A"), "s3cret-value")
        self.assertEqual(secret_retry.UNSET, {})

    def test_only_a_ref_the_environment_lacks_is_retried(self):
        # dashboard.sh sets each ref that resolved and keeps an exported value, an empty one too.
        with tempfile.TemporaryDirectory() as directory:
            env = _fake(Path(directory), "printf x", "A=@secret:a\nB=@secret:b\nC=@secret:c\nD=plain\n")
            env.update(A="resolved", B="")
            self.assertEqual(secret_retry.missed(env), {"C": "c"})

    def test_a_shell_default_ref_is_retried_as_the_launcher_reads_it(self):
        # Review of build/sd-4701: dashboard.sh's `_st_names` reads `: "${NAME:=...}"` defaults, which
        # read_env skips, so such a ref the launcher unset was never retried.
        with tempfile.TemporaryDirectory() as directory:
            env = _fake(Path(directory), "printf s3cret-value",
                        ': "${F:=@secret:f}"\n  : ${G=@secret:g}\n: "${H:=@secret:h}"\n: "${I:=plain}"\n# : "${J:=@secret:j}"\n')
            env["H"] = ""
            self.assertEqual(secret_retry.missed(env), {"F": "f", "G": "g"})
            thread = secret_retry.start(env, delays=(0,), timeout=5)
            assert thread is not None
            thread.join(10)
        self.assertEqual((env.get("F"), env.get("G"), env["H"]), ("s3cret-value", "s3cret-value", ""))

    def test_one_still_unset_is_named_on_health_without_its_value(self):
        with tempfile.TemporaryDirectory() as directory:
            env = _fake(Path(directory), 'printf "%s: secret %s did not resolve.\\n" "$2" "$1" >&2; return 1',
                        "A=@secret:nope\n")
            thread = secret_retry.start(env, delays=(0, 0), timeout=5)
            assert thread is not None
            thread.join(20)
        # A hung `op` can outlive its kill (note #151636), so the tries end; Health says so.
        self.assertFalse(thread.is_alive())
        self.assertNotIn("A", env)
        self.assertIn("A: secret nope did not resolve.", secret_retry.UNSET["A"])
        self.assertIn("(try 2 of 2); no more tries", secret_retry.UNSET["A"])
        rows = secret_retry.rows(secret_retry.UNSET)
        self.assertEqual([(r["id"], r["state"], r["what"]) for r in rows], [("secret:A", "warning", "A · unset")])

    def test_no_reader_stops_the_retry_and_stays_named(self):
        with tempfile.TemporaryDirectory() as directory:
            env = _fake(Path(directory), "printf x", "A=@secret:a\n")
            env["SYSTEM_TOOLS_ROOT"] = str(Path(directory) / "absent")
            thread = secret_retry.start(env, delays=(0,), timeout=5)
            assert thread is not None
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIn("did not resolve", secret_retry.UNSET["A"])

    def test_a_file_that_does_not_read_retries_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            env = _fake(Path(directory), "printf x", "A='open\n")
            self.assertIsNone(secret_retry.start(env, delays=(0,), timeout=1))
        self.assertEqual(secret_retry.UNSET, {})


if __name__ == "__main__":
    unittest.main()
