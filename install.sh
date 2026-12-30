#!/bin/sh
# Install sd on this Mac with one pasted line, and type no clone:
#   curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh
# Look at it first, with sample data and no install:
#   curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh -s -- --sample
#
# It clones into ~/sd-workflow and runs `bin/sd_install.py --solo` there; docs/quickstart.md says what that does.
# Everything is in one function, called on the last line, so a download cut short runs nothing. The script itself
# arrives on stdin, so each command gets /dev/null there.

main() {
  url=https://github.com/platypeeps/sd-workflow
  target="$HOME/sd-workflow"
  export GIT_TERMINAL_PROMPT=0
  if [ "$#" -gt 1 ] || { [ "$#" = 1 ] && [ "$1" != --sample ]; }; then
    echo "usage: install.sh [--sample]" >&2
    return 2
  fi
  if ! git --version >/dev/null 2>&1; then
    echo "sd needs Git. Install it with: xcode-select --install. Then run this line again." >&2
    return 2
  fi
  fits='import sys; sys.exit(sys.version_info < (3, 14))'
  if ! python3 -I -c "$fits" >/dev/null 2>&1; then
    # Each sd command starts `python3` from PATH, so a newer one under another name is named, not used.
    for name in python3.15 python3.14; do
      newer=$(PATH="$PATH:/opt/homebrew/bin:/usr/local/bin" command -v "$name") || continue
      folder=$("$newer" -I -c 'import sys; print(sys.base_prefix + "/bin")' 2>/dev/null) || continue
      "$folder/python3" -I -c "$fits" >/dev/null 2>&1 || continue
      {
        echo "sd needs Python 3.14 or newer as python3. $newer is new enough. Make it python3 with this line:"
        echo "  export PATH=\"$folder:\$PATH\""
        echo "Add it to your shell profile too, as each sd command starts python3 from PATH. Then run the install line again."
      } >&2
      return 2
    done
    echo "sd needs Python 3.14 or newer as python3. Install it with: brew install python. Without Homebrew, use https://www.python.org/downloads/. Then run this line again." >&2
    return 2
  fi

  if [ "$#" = 1 ]; then
    spare=$(mktemp -d "${TMPDIR:-/tmp}/sd-try.XXXXXX") || return 1
    # Ctrl-C ends the dashboard, which removes its own folder; then this one goes.
    trap 'rm -rf "$spare"' EXIT
    trap : INT TERM HUP
    git clone --quiet --depth 1 "$url" "$spare/sd" </dev/null || {
      echo "The clone of $url failed, so nothing was kept. Run this line again." >&2
      return 1
    }
    "$spare/sd/dashboard/dashboard.sh" serve --sample </dev/null
    return
  fi

  # An sd that another folder serves: --solo would point this machine's commands at the new clone. Another tool may be
  # called sd too, so only one beside sd_install.py counts.
  for found in "$(command -v sd)" "$HOME/.local/bin/sd"; do
    [ -e "$found" ] || continue
    from=$(python3 -I -c 'import os, sys; print(os.path.dirname(os.path.dirname(os.path.realpath(sys.argv[1]))))' "$found") || return 1
    if [ -f "$from/bin/sd_install.py" ] && ! [ "$from" -ef "$target" ]; then
      echo "sd is already installed from $from, so nothing changed. Update it with: python3 $from/bin/sd_install.py --pull" >&2
      return 1
    fi
  done

  if [ -e "$target/.git" ] && [ -f "$target/bin/sd_install.py" ]; then
    echo "sd is already cloned at $target; finishing the install"
  elif [ -e "$target" ] || [ -L "$target" ]; then
    echo "$target exists and is no clone of sd, so nothing changed. Move it, then run this line again." >&2
    return 1
  else
    # Beside the target, then renamed: a clone cut short never leaves a half-made one under the name.
    spare=$(mktemp -d "$HOME/.sd-workflow.XXXXXX") || return 1
    trap 'rm -rf "$spare"' EXIT
    trap 'exit 130' INT TERM HUP
    echo "cloning $url into $target"
    git clone --quiet "$url" "$spare/sd" </dev/null || {
      echo "The clone failed, so nothing was kept. Run this line again." >&2
      return 1
    }
    python3 -I -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$spare/sd" "$target" || return 1
  fi
  python3 "$target/bin/sd_install.py" --solo </dev/null
}

{ main "$@"; }
