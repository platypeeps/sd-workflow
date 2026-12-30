"""Stop a command that an old `python3` started, and say which version it needs (sd:16460).

`sd`, `sd-check`, `sd-review` and `sd-ship` import this before any other pack module: the others fail on an old Python
with a traceback. So this file keeps to syntax that Python 3.9, the one macOS ships, can read.
"""

import sys

if sys.version_info < (3, 14):
    print(f"sd needs Python 3.14 or newer as python3; {sys.executable} is {sys.version_info[0]}.{sys.version_info[1]}. "
          "Install one with: brew install python. Then put its folder first on PATH: "
          "https://platypeeps.github.io/sd-workflow/troubleshooting#the-install-line-stops-at-once", file=sys.stderr)
    raise SystemExit(2)
