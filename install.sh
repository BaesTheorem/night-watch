#!/bin/bash
# Night Watch: install the launchd services for the current checkout.
# Fills the __DIR__ / __PYTHON__ placeholders in launchd/*.plist.template,
# writes real plists to ~/Library/LaunchAgents, and (re)loads them.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
LA="$HOME/Library/LaunchAgents"
UID_="$(id -u)"

[ -x "$PY" ] || { echo "Missing venv. Run:  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"; exit 1; }
mkdir -p "$LA" "$DIR/logs"

# Build the process-name shim (see launchd/procname_shim.c) so each service
# shows as night-watch-<name> in Activity Monitor instead of "Python".
# Falls back to the plain venv python if the toolchain isn't available.
SHIM="$DIR/.venv/bin/night-watch-shim"
PYCFG="$("$PY" -c 'import sys,os;print(os.path.join(sys.base_exec_prefix,"bin"))')/python3-config"
if [ -x "$PYCFG" ] && command -v clang >/dev/null; then
  # shellcheck disable=SC2046
  clang -O2 $("$PYCFG" --includes) "$DIR/launchd/procname_shim.c" $("$PYCFG" --ldflags --embed) -o "$SHIM" || SHIM=""
else
  SHIM=""
fi

for t in "$DIR"/launchd/*.plist.template; do
  label="$(basename "$t" .plist.template)"
  dest="$LA/$label.plist"
  svc_py="$PY"
  if [ -n "$SHIM" ]; then
    svc_py="$DIR/.venv/bin/night-watch-${label#com.nightwatch.}"
    ln -f "$SHIM" "$svc_py"
  fi
  sed -e "s#__DIR__#$DIR#g" -e "s#__PYTHON__#$svc_py#g" "$t" > "$dest"
  launchctl bootout "gui/$UID_/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$UID_" "$dest" 2>/dev/null || launchctl load "$dest"
  echo "installed $label"
done
echo "Night Watch services installed. Open the GUI with:  $PY app.py"
