"""The signed Flatpak repository's publication contract (.github/workflows/flatpak-publish.yml,
packaging/desktop/flatpak/publish-repo.sh): only the latest release is published, only a bundle
whose GitHub digest and Desktop Artifacts provenance check out, signed by the key whose public
half is in the repository, uploaded objects first, to the primary server (required) and the
standby (a failover mirror), the newest five versions kept."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "flatpak-publish.yml").read_text()
FLATPAK = ROOT / "packaging" / "desktop" / "flatpak"
SCRIPT = (FLATPAK / "publish-repo.sh").read_text()


def _fingerprint(path: Path) -> str:
    out = subprocess.run(["gpg", "--batch", "--with-colons", "--show-keys", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return next(line.split(":")[9] for line in out.splitlines() if line.startswith("fpr:"))


def test_runs_on_publication_or_by_hand_for_the_latest_release_only():
    assert "release:\n    types: [published]" in WORKFLOW
    assert "workflow_dispatch:" in WORKFLOW
    assert "releases/latest" in WORKFLOW and "is not the latest release" in WORKFLOW


def test_the_bundle_is_verified_before_it_is_signed():
    verify = WORKFLOW.index("gh attestation verify")
    assert WORKFLOW.index("sha256sum -c -") < verify < WORKFLOW.index("publish-repo.sh \"$BUNDLE\"")
    assert "--signer-workflow \"$GITHUB_REPOSITORY/.github/workflows/desktop-artifacts.yml\"" in WORKFLOW
    assert "--source-digest \"$commit\"" in WORKFLOW


def test_the_signing_key_is_the_published_one():
    fpr = re.search(r"KEY_FPR: ([0-9A-F]{40})", WORKFLOW).group(1)
    assert _fingerprint(FLATPAK / "downloadpulse-flatpak.gpg") == fpr
    # The script refuses any other secret key, and checks the new commit against the public key alone.
    assert "is not $want" in SCRIPT and 'cp "$pubkey" "$verify/trustedkeys.gpg"' in SCRIPT


def test_five_versions_are_kept():
    assert 'KEEP="${KEEP:-5}"' in SCRIPT and "--prune --prune-depth=$((KEEP - 1))" in SCRIPT
    assert "KEEP:" not in WORKFLOW


def test_uploads_put_objects_first_and_the_standby_never_blocks():
    primary = WORKFLOW[WORKFLOW.index("Upload to the primary server"):WORKFLOW.index("Upload to the standby server")]
    standby = WORKFLOW[WORKFLOW.index("Upload to the standby server"):WORKFLOW.index("The served repository offers")]
    for step, host in ((primary, "PRIMARY"), (standby, "STANDBY")):
        first, second = step.index("--ignore-existing"), step.index("--delete-after")
        assert first < second and step.count(f'"dpflatpak@${host}:"') == 2
        # The refs and the signed summary wait for the second pass.
        assert "--exclude '/repo/refs/' --exclude '/repo/summar*'" in step[:second]
    assert standby.index("continue-on-error: true") < standby.index("rsync")
    assert "continue-on-error" not in primary


def test_hosts_are_pinned_and_the_token_is_read_only():
    assert "StrictHostKeyChecking=yes" in WORKFLOW
    pinned = {line.split()[0] for line in (FLATPAK / "known_hosts").read_text().splitlines() if line.strip()}
    hosts = set(re.findall(r"(?:PRIMARY|STANDBY): (\S+)", WORKFLOW))
    assert hosts == pinned and len(hosts) == 2
    assert "contents: write" not in WORKFLOW and "id-token" not in WORKFLOW
    assert "persist-credentials: false" in WORKFLOW
