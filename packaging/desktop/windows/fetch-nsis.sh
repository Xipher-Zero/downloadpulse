#!/bin/bash
# NSIS 3.11 for Windows and its source, as pinned in official.sha256 beside this file.
#   fetch-nsis.sh <out-dir>
# Fetched once per run (the workflow's shared inputs), before anything is built. SourceForge is the
# only host of these exact bytes, but it has many mirrors, and the one it picks may not answer: its
# own choice is asked first, then other mirrors by name, each with a short limit. A file counts only
# when it matches its pin, whichever mirror sent it.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"; out="$1"; mkdir -p "$out"
fetched=0
while read -r digest name url; do
  got=""
  for mirror in "" psychz deac-riga cytranet-dal cfhcable; do
    from="$url${mirror:+?use_mirror=$mirror}"
    if curl -sSfL --connect-timeout 20 --max-time 120 -o "$out/$name" "$from" \
        && echo "$digest  $out/$name" | sha256sum -c -; then got=1; break; fi
    echo "$name: not obtained from ${mirror:-the mirror SourceForge chose}" >&2
  done
  [ -n "$got" ] || { rm -f "$out/$name"; echo "$name could not be fetched from any mirror" >&2; exit 1; }
  fetched=$((fetched + 1))
done < <(grep -E '^[0-9a-f]{64}  nsis-' "$here/official.sha256")
[ "$fetched" -eq 2 ] || { echo "expected 2 pinned NSIS files, found $fetched" >&2; exit 1; }
