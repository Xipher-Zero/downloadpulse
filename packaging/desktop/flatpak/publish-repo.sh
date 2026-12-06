#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Adds one released Flatpak bundle to DownloadPulse's GPG-signed Flatpak repository
# (served at https://downloadpulse.net/flatpak/), keeping the newest KEEP versions.
#
#   publish-repo.sh <bundle.flatpak> <site dir> <gpg key id>
#
# <site dir> is the served folder: repo/ (the OSTree repository), downloadpulse.flatpakref,
# downloadpulse.flatpakrepo and downloadpulse-flatpak.gpg. It may be empty (a first publish).
# GNUPGHOME must hold the signing key. Nothing here touches the network: the Flatpak Publish
# workflow copies the served folder down, runs this, and copies it back up (objects first, the
# summary and refs last, so a reader never sees a ref whose objects aren't there yet).
set -euo pipefail

bundle="$1"; site="$2"; key="$3"
KEEP="${KEEP:-5}"
APP=net.downloadpulse.desktop
URL="${FLATPAK_REPO_URL:-https://downloadpulse.net/flatpak/repo/}"
here="$(cd "$(dirname "$0")" && pwd)"
pubkey="$here/downloadpulse-flatpak.gpg"

# The public key in the repository is the one that signs: refuse any other.
want="$(gpg --batch --with-colons --show-keys "$pubkey" | awk -F: '/^fpr/{print $10; exit}')"
have="$(gpg --batch --with-colons --list-secret-keys "$key" | awk -F: '/^fpr/{print $10; exit}')"
[ -n "$want" ] && [ "$want" = "$have" ] || { echo "signing key $have is not $want ($pubkey)" >&2; exit 1; }

mkdir -p "$site/repo"
[ -f "$site/repo/config" ] || ostree init --mode=archive-z2 --repo="$site/repo"

# The repository's copy is the released bundle plus one marker file,
# /app/share/downloadpulse/flatpak-channel = "repository": inside the sandbox nothing else tells an
# installation from this repository (updated by flatpak update) from one installed from the bundle
# file (backend/application/updates.py offers the bundle download only to the latter).
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
ostree init --mode=bare-user-only --repo="$work/in"
flatpak build-import-bundle --no-update-summary "$work/in" "$bundle"
source_commit="$(ostree --repo="$work/in" rev-parse "app/$APP/x86_64/master")"
ostree --repo="$work/in" checkout -U "$source_commit" "$work/app"
version="$(grep -o -m1 '<release version="[^"]*"' "$work/app/files/share/metainfo/$APP.metainfo.xml" | cut -d'"' -f2)"
[ -n "$version" ] || { echo "no release version in the bundle's metainfo" >&2; exit 1; }
install -d "$work/app/files/share/downloadpulse"
printf 'repository\n' > "$work/app/files/share/downloadpulse/flatpak-channel"
flatpak build-export --no-update-summary --gpg-sign="$want" --subject="DownloadPulse $version" \
  --body="From the released bundle, commit $source_commit, plus the repository marker." \
  "$site/repo" "$work/app" master
# --prune-depth counts the older versions kept beside the newest.
flatpak build-update-repo --gpg-sign="$want" --title="DownloadPulse" --default-branch=master \
  --generate-static-deltas --prune --prune-depth=$((KEEP - 1)) "$site/repo"

key64="$(base64 -w0 "$pubkey")"
cp "$pubkey" "$site/downloadpulse-flatpak.gpg"
cat > "$site/downloadpulse.flatpakrepo" <<EOF
[Flatpak Repo]
Title=DownloadPulse
Url=$URL
Homepage=https://downloadpulse.net/desktop
Comment=DownloadPulse, the download manager
Icon=https://downloadpulse.net/favicon.svg
GPGKey=$key64
EOF
cat > "$site/downloadpulse.flatpakref" <<EOF
[Flatpak Ref]
Name=$APP
Branch=master
Title=DownloadPulse
Url=$URL
SuggestRemoteName=downloadpulse
RuntimeRepo=https://dl.flathub.org/repo/flathub.flatpakrepo
IsRuntime=false
GPGKey=$key64
EOF

# What the repository now offers, newest first, each commit's signature checked.
commit="$(ostree --repo="$site/repo" rev-parse "app/$APP/x86_64/master")"
ostree --repo="$site/repo" log "app/$APP/x86_64/master" | grep -E '^(commit|Version|Date)' || true
# Checked against the published public key alone (what a user's flatpak trusts), not the signer's keyring.
verify="$work/verify"; mkdir -p "$verify"
cp "$pubkey" "$verify/trustedkeys.gpg"
ostree --repo="$site/repo" show --gpg-homedir="$verify" "$commit" | grep -q 'Good signature' \
  || { echo "the new commit $commit is not signed by $want" >&2; exit 1; }
[ "$(ostree --repo="$site/repo" cat "$commit" /files/share/downloadpulse/flatpak-channel)" = repository ] \
  || { echo "the new commit $commit has no repository marker" >&2; exit 1; }
echo "published $commit ($version)"
[ -z "${GITHUB_OUTPUT:-}" ] || { echo "commit=$commit"; echo "version=$version"; } >> "$GITHUB_OUTPUT"
