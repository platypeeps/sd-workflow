"""sd:15442: an `@secret` dashboard.sh could not read at start, read again in the background.

dashboard.sh bounds each read at start, so a stalled `op` cannot hold the server up, and unsets a ref that missed.
Before this, it stayed unset until the next restart. `start` finds each such name, reads it again with backoff and a
longer bound, and sets it in this process's environment when it resolves: a reader of `os.environ`, and any child
started after, sees it. `UNSET` names each one still unset, for Health. Each retry's outcome and time is logged,
evidence for why the start read missed. The tries are few: under launchd `op read` can hang and outlive its kill
(sd:15442 note #151636), so each try may leave one `op` behind; a `keychain:` ref avoids `op` altogether.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections.abc import MutableMapping

from sd_db import config

#: Seconds before each retry, one try each; after the last, the name stays unset until a restart.
DELAYS = (15, 60, 300, 900)
#: One retry's bound: longer than the start's, as no start waits on it.
RETRY_SECONDS = 60.0
#: Variable -> why it is still unset, read by Health; a name leaves once its value is set.
UNSET: dict[str, str] = {}
#: A `: "${NAME:=@secret:ref}"` default, a name dashboard.sh's `_st_names` reads and `read_env` does not.
_DEFAULT_REF = re.compile(r'^[ \t]*:[ \t]+"?\$\{([A-Za-z_][A-Za-z0-9_]*):?=' + re.escape(config.SECRET_REF)
                          + r"([A-Za-z0-9._-]+)\}", re.M)


def missed(environ: MutableMapping[str, str]) -> dict[str, str]:
    """Variable -> secret name, for each `@secret` the project-dashboard .env assigns that `environ` lacks.

    dashboard.sh sets each ref that resolved and keeps an exported value, an empty one too, so the ones left are
    exactly those it unset. A .env that does not read retries nothing and says so."""
    path = config.config_dir("project-dashboard", environ) / ".env"
    try:
        values = config.read_env("project-dashboard", environ)
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except (OSError, ValueError) as error:
        print(f"sd-dashboard: no @secret retry: the project-dashboard .env did not read: {error}",
              file=sys.stderr, flush=True)
        return {}
    names = {var: dict.__getitem__(values, var)[len(config.SECRET_REF):] for var in values.pending}
    for var, ref in _DEFAULT_REF.findall(text):
        if var not in environ:
            names.setdefault(var, ref)
    return names


def start(environ: MutableMapping[str, str] | None = None, *, delays: tuple[float, ...] = DELAYS,
          timeout: float = RETRY_SECONDS) -> threading.Thread | None:
    """Retry each `missed` ref in a daemon thread; None when none missed."""
    env = os.environ if environ is None else environ
    names = missed(env)
    if not names:
        return None
    for var in names:
        UNSET[var] = "did not resolve at start; the dashboard reads it again"
    thread = threading.Thread(target=_retry, args=(names, env, delays, timeout), daemon=True,
                              name="sd-dashboard-secret-retry")
    thread.start()
    return thread


def _retry(names: dict[str, str], env: MutableMapping[str, str], delays: tuple[float, ...], timeout: float) -> None:
    for attempt, delay in enumerate(delays, 1):
        time.sleep(delay)
        for var, name in list(names.items()):
            started = time.monotonic()
            try:
                value = config.secret(name, var, env, timeout)
            except config.SecretError as error:
                why = (str(error).splitlines() or ["did not resolve"])[0]
                print(f"sd-dashboard: retry {attempt} of {len(delays)} for {var} failed after "
                      f"{time.monotonic() - started:.1f} s: {why}", file=sys.stderr, flush=True)
                if isinstance(error, config.NoSecretReader):  # no reader on this machine: a retry cannot help
                    del names[var]
                UNSET[var] = f"{why} (try {attempt} of {len(delays)})"
                continue
            env[var] = value
            del names[var]
            UNSET.pop(var, None)
            print(f"sd-dashboard: {var} resolved on retry {attempt}, the read took "
                  f"{time.monotonic() - started:.1f} s", file=sys.stderr, flush=True)
        if not names:
            return
    for var in names:
        UNSET[var] += "; no more tries: restart the dashboard, or give it a keychain: ref"


def rows(unset: dict[str, str]) -> list[dict]:
    """Health's warning row per variable in `unset`, beside the dashboard's own row; names no value."""
    return [{"id": f"secret:{var}", "state": "warning", "type": "secret", "what": f"{var} · unset", "detail": why,
             "kind": "Secret · this dashboard", "facts": {"Variable": var},
             "note": "The dashboard reads it again a few times in the background and sets it once it resolves; its log names "
                     "each try."}
            for var, why in sorted(dict(unset).items())]
