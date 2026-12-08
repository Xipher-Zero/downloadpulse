#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Checks a copy of DownloadPulse's served Flatpak folder against the committed public key alone
# (AUDIT-1.0.12 R3-3). The Flatpak Publish workflow runs it on the copy it downloads from the primary
# server BEFORE the signing key is loaded or anything is re-signed, and again on the result before it is
# uploaded anywhere. Nothing here touches the network or needs a private key.
#
#   verify-repo.sh <site dir> [expected app commit]
#
# Refuses, unless every one of these holds:
#   - the folder holds only repo/, downloadpulse.flatpakref, downloadpulse.flatpakrepo and
#     downloadpulse-flatpak.gpg, with no symlinks or special files anywhere;
#   - repo/ is an archive-mode OSTree repository whose config has only the keys publish-repo.sh's
#     tools write (a flatpak.* key becomes summary metadata that every client applies, such as
#     redirect-url, so an unknown one is refused, not re-signed);
#   - its refs are exactly app/net.downloadpulse.desktop/x86_64/master, plus the appstream/x86_64 and
#     appstream2/x86_64 branches that flatpak build-update-repo writes, with no remote or mirror refs;
#   - the summary and the summary index are signed by the committed key, and the summary names exactly
#     those refs at the commits the repository holds for them;
#   - every commit the repository holds for each ref is signed by the committed key, and the newest app
#     commit carries the repository marker (publish-repo.sh; older retained ones may predate it);
#   - given an expected app commit, the app ref points at it.
# ALLOW_EMPTY=1 lets an empty folder pass: the very first publish only (the workflow's bootstrap input).
set -euo pipefail

site="$1"; expect="${2:-}"
APP=net.downloadpulse.desktop
APP_REF="app/$APP/x86_64/master"
here="$(cd "$(dirname "$0")" && pwd)"
pubkey="$here/downloadpulse-flatpak.gpg"
fail() { echo "verify-repo: $site: $*" >&2; exit 1; }

[ -d "$site" ] || fail "not a folder"
if [ -z "$(find "$site" -mindepth 1 -print -quit)" ]; then
  [ "${ALLOW_EMPTY:-0}" = 1 ] || fail "is empty (a first publish needs the bootstrap input)"
  echo "verify-repo: $site is empty: a first publish"; exit 0
fi

# The shape: only what publish-repo.sh writes, only plain files and folders.
odd="$(find "$site" -mindepth 1 ! -type f ! -type d -print -quit)"
[ -z "$odd" ] || fail "holds a symlink or special file: $odd"
while IFS= read -r -d '' entry; do
  case "${entry#"$site"/}" in
    repo|downloadpulse.flatpakref|downloadpulse.flatpakrepo|downloadpulse-flatpak.gpg) ;;
    *) fail "unexpected top-level entry: ${entry#"$site"/}" ;;
  esac
done < <(find "$site" -mindepth 1 -maxdepth 1 -print0)
repo="$site/repo"
[ -d "$repo" ] && [ -f "$repo/config" ] || fail "no repo/ with a config"
while IFS= read -r -d '' entry; do
  case "${entry#"$repo"/}" in
    config|objects|refs|summary|summary.sig|summary.idx|summary.idx.sig|summaries|deltas|delta-indexes|extensions) ;;
    tmp|state|.lock) ;;  # working state; never uploaded (rsync-local.exclude)
    *) fail "unexpected entry in repo/: ${entry#"$repo"/}" ;;
  esac
done < <(find "$repo" -mindepth 1 -maxdepth 1 -print0)

# The config: before ostree reads it, only the keys and values our tools write.
section=""
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%$'\r'}"
  case "$line" in
    ''|'#'*) continue ;;
    '['*']') section="${line#[}"; section="${section%]}"; continue ;;
  esac
  key="${line%%=*}"; value="${line#*=}"
  case "$section.$key=$value" in
    core.repo_version=1|core.mode=archive-z2|core.mode=archive|core.indexed-deltas=true) ;;
    flatpak.title=DownloadPulse|flatpak.default-branch=master) ;;
    *) fail "unexpected config entry [$section] $line" ;;
  esac
done < "$repo/config"

# The refs: exactly ours.
have_refs="$(cd "$repo/refs" && find . -type f | sed 's|^\./||' | sort)"
while IFS= read -r ref; do
  case "$ref" in
    "heads/$APP_REF"|heads/appstream/x86_64|heads/appstream2/x86_64) ;;
    *) fail "unexpected ref: refs/$ref" ;;
  esac
done <<< "$have_refs"
grep -qx "heads/$APP_REF" <<< "$have_refs" || fail "no $APP_REF"
refs="$(sed 's|^heads/||' <<< "$have_refs")"

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT

# The summary: signed by the committed key (OSTree checks it on fetch), naming each ref at the repository's commit.
ostree init --mode=archive-z2 --repo="$work/check"
ostree --repo="$work/check" remote add --set=gpg-verify=true --set=gpg-verify-summary=true \
  --gpg-import="$pubkey" served "file://$(cd "$repo" && pwd)"
summary_refs="$(ostree --repo="$work/check" remote refs served 2>"$work/err" | sed 's|^served:||' | sort)" \
  || fail "the summary is not signed by the committed key: $(cat "$work/err")"
[ "$summary_refs" = "$(sort <<< "$refs")" ] || fail "the summary names other refs than the repository holds: $summary_refs"
while IFS= read -r ref; do
  ostree --repo="$work/check" pull --commit-metadata-only served "$ref" >/dev/null 2>"$work/err" \
    || fail "$ref: the summary's commit is not signed by the committed key: $(cat "$work/err")"
  [ "$(ostree --repo="$work/check" rev-parse "served:$ref")" = "$(ostree --repo="$repo" rev-parse "$ref")" ] \
    || fail "$ref: the summary names another commit than the repository holds"
done <<< "$refs"
# The summary index (what flatpak 1.9+ reads first, falling back to the summary only without one): present
# only with its signature, signed by the committed key, and offering the same app commit.
[ ! -e "$repo/summary.idx" ] || [ -f "$repo/summary.idx.sig" ] || fail "the summary index has no signature"
head_commit="$(ostree --repo="$repo" rev-parse "$APP_REF")"
export FLATPAK_USER_DIR="$work/flatpak" XDG_CACHE_HOME="$work/cache"; mkdir -p "$FLATPAK_USER_DIR" "$XDG_CACHE_HOME"
flatpak --user remote-add --gpg-import="$pubkey" --no-enumerate served "file://$(cd "$repo" && pwd)"
offered="$(flatpak --user remote-info --show-commit served "$APP_REF" 2>"$work/err")" \
  || fail "the summary index is unreadable or not signed by the committed key: $(cat "$work/err")"
[ "$offered" = "$head_commit" ] || fail "the summary index offers $offered, not the repository's $head_commit"

# Every commit held for every ref: signed by the committed key. Each one is pulled by checksum, alone, into
# a fresh repository through a remote that requires the committed key's signature (OSTree's own verification
# result and exit status; no human-readable output is parsed, so nothing a commit body says can pass it), which
# also checks the commit object's checksum. The walk follows each commit's parent while the repository holds it.
ostree init --mode=archive-z2 --repo="$work/commits"
ostree --repo="$work/commits" remote add --set=gpg-verify=true --set=gpg-verify-summary=true \
  --gpg-import="$pubkey" served "file://$(cd "$repo" && pwd)" >/dev/null
while IFS= read -r ref; do
  commit="$(ostree --repo="$repo" rev-parse "$ref")"; depth=0
  while :; do
    ostree --repo="$work/commits" pull --commit-metadata-only served "$commit" >/dev/null 2>"$work/err" \
      || fail "$ref: commit $commit is not signed by the committed key: $(tail -n 3 "$work/err")"
    depth=$((depth + 1)); [ "$depth" -le 100 ] || fail "$ref: more than 100 retained commits"
    parent="$(ostree --repo="$work/commits" rev-parse "$commit^" 2>/dev/null)" || break
    ostree --repo="$repo" show "$parent" >/dev/null 2>&1 || break     # pruned: history ends here
    commit="$parent"
  done
done <<< "$refs"

# The newest app commit carries the repository marker (publish-repo.sh). Older retained ones may predate it:
# the repository was bootstrapped with 1.0.10, before the marker existed (1.0.11).
[ "$(ostree --repo="$repo" cat "$head_commit" /files/share/downloadpulse/flatpak-channel 2>/dev/null)" = repository ] \
  || fail "$APP_REF: the newest commit $head_commit has no repository marker"
[ -z "$expect" ] || [ "$head_commit" = "$expect" ] || fail "$APP_REF is $head_commit, not $expect"
echo "verify-repo: $site: verified ($APP_REF at $head_commit; refs: $(tr '\n' ' ' <<< "$refs"))"
