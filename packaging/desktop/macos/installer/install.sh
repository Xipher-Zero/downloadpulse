#!/bin/sh
# The steps of Install DownloadPulse (install.applescript, which asks; this
# acts), in the installer's own Resources:
#   install.sh source <installer.app/>      the DMG's DownloadPulse.app beside it, or nothing
#   install.sh running <DownloadPulse.app>  "yes" when that DownloadPulse runs
#   install.sh close <DownloadPulse.app>    its own Quit, waited for: "closed" or "running"
#   install.sh writable <DownloadPulse.app> "yes" when the person can replace it unaided
#   install.sh install <source.app> <DownloadPulse.app>   replace it (ditto); nothing changed on failure
#   install.sh open <DownloadPulse.app>     open it
# A running DownloadPulse is its supervisor (desktop/supervisor.py) started by
# the bundle's own launcher (packaging/desktop/macos/build-app.sh: Contents/MacOS/DownloadPulse),
# matched by its whole command line as a literal string -- never a pattern, so
# no other program, and no DownloadPulse elsewhere, is ever signalled.
set -eu

supervisor() {   # the command line build-app.sh's launcher execs: -I -B since 1.0.12, -I before
  printf '%s' "$1/Contents/Resources/app/runtime/python/bin/python3 -I -B $1/Contents/Resources/app/desktop/supervisor.py"
}
supervisor_before_1012() {
  printf '%s' "$1/Contents/Resources/app/runtime/python/bin/python3 -I $1/Contents/Resources/app/desktop/supervisor.py"
}

pids() {   # $1: "exact" (either supervisor command line, $2 or $3) or "prefix" (any process running from the bundle)
  ps -axww -o pid= -o command= | awk -v mode="$1" -v want="$2" -v also="${3:-}" '{
    pid = $1; sub(/^ *[0-9]+ /, "")
    if ((mode == "exact" && ($0 == want || $0 == also)) || (mode == "prefix" && index($0, want) == 1)) print pid }'
}

case "$1" in
source)
  folder="$(cd "$(dirname "$2")" && pwd)"
  if [ -d "$folder/DownloadPulse.app/Contents" ]; then printf '%s' "$folder/DownloadPulse.app"; fi ;;
running)
  if [ -n "$(pids exact "$(supervisor "$2")" "$(supervisor_before_1012 "$2")")" ]; then echo yes; else echo no; fi ;;
close)
  # SIGTERM: the supervisor's Quit (Signals) -- the window, then the backend's
  # own shutdown, which stops aria2. Waited for up to 60 seconds, as the
  # Windows installer waits, until nothing runs from the bundle any more.
  targets="$(pids exact "$(supervisor "$2")" "$(supervisor_before_1012 "$2")")"
  if [ -n "$targets" ]; then kill -TERM $targets 2>/dev/null || true; fi
  i=0
  while [ $i -lt 120 ]; do
    if [ -z "$(pids prefix "$2/Contents/")" ]; then echo closed; exit 0; fi
    sleep 0.5; i=$((i + 1))
  done
  echo running ;;
writable)
  folder="$(dirname "$2")"
  if [ -w "$folder" ] && { [ ! -e "$2" ] || { [ -O "$2" ] && [ -w "$2" ]; }; }; then echo yes; else echo no; fi ;;
install)
  # A copy beside the old one, checked, then swapped in by two renames: a
  # failure at any step leaves the installed DownloadPulse as it was. ditto
  # keeps the signature, extended attributes and quarantine as they are.
  folder="$(dirname "$3")"
  new="$folder/.DownloadPulse.app.installing-$$"; old="$folder/.DownloadPulse.app.replaced-$$"
  trap 'rm -rf "$new"' EXIT
  ditto "$2" "$new"
  codesign --verify --deep --strict "$new"
  if [ -e "$3" ]; then mv "$3" "$old"; fi
  if ! mv "$new" "$3"; then
    if [ -e "$old" ]; then mv "$old" "$3"; fi
    exit 1
  fi
  rm -rf "$old" ;;
open)
  if [ -n "${DOWNLOADPULSE_INSTALLER_TEST_APPLICATIONS:-}" ]; then
    # Test mode: a new instance, in the test's own home (its own data root).
    open -n --env "HOME=$HOME" "$2"
  else
    open "$2"
  fi ;;
*)
  echo "install.sh: unknown step $1" >&2; exit 2 ;;
esac
