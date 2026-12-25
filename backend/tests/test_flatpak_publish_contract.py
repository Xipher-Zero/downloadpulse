"""The signed Flatpak repository's publication contract (.github/workflows/flatpak-publish.yml,
packaging/desktop/flatpak/publish-repo.sh): only the latest release is published, only a bundle
whose GitHub digest and Desktop Artifacts provenance check out, signed by the key whose public
half is in the repository, uploaded objects first, to the primary server and the standby (the
failover mirror; both required), the newest five versions kept. AUDIT-1.0.12: the keys are secrets
of the flatpak-publish environment (R3-2), and the copy downloaded from the primary server is
verified against the committed public key before the signing key is loaded (R3-3)."""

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


def test_a_release_and_its_hotfix_are_release_tags_and_nothing_else_is():
    pattern = re.search(r'\[\[ "\$TAG" =~ (\S+) \]\]', WORKFLOW).group(1)
    accepted = subprocess.run(["bash", "-c", f'for t in v1.0.20 v1.0.20.1 1.0.20.1 v1.0 v1.0.20h1 v1.0.20.1.1 v1.0.20-rc1; do'
                               f' [[ "$t" =~ {pattern} ]] && echo "$t"; done; true'], capture_output=True, text=True, check=True).stdout
    assert accepted.split() == ["v1.0.20", "v1.0.20.1"]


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


def test_uploads_put_objects_first_and_a_failed_standby_fails_the_run():
    primary = WORKFLOW[WORKFLOW.index("Upload to the primary server"):WORKFLOW.index("Upload to the standby server")]
    standby = WORKFLOW[WORKFLOW.index("Upload to the standby server"):WORKFLOW.index("The served repository offers")]
    for step, host in ((primary, "PRIMARY"), (standby, "STANDBY")):
        first, second = step.index("--ignore-existing"), step.index("--delete-after")
        assert first < second and step.count(f'"dpflatpak@${host}:"') == 2
        # The refs and the signed summary wait for the second pass.
        assert "--exclude '/repo/refs/' --exclude '/repo/summar*'" in step[:second]
    assert "continue-on-error" not in primary
    # AUDIT-1.0.12 R3-3: the standby's outcome is held only until the served check has run, then a
    # standby that did not take this version fails the run (never green with a stale failover).
    assert "id: standby" in standby and standby.index("continue-on-error: true") < standby.index("rsync")
    check = WORKFLOW[WORKFLOW.index("- name: The standby server took this version"):WORKFLOW.index("- name: Forget the keys")]
    assert WORKFLOW.index("The served repository offers") < WORKFLOW.index("- name: The standby server took this version")
    assert "steps.standby.outcome" in check and '[ "$OUTCOME" != success ]' in check and "exit 1" in check
    assert "continue-on-error" not in check


def _step(name: str) -> str:
    start = WORKFLOW.index(f"- name: {name}")
    end = WORKFLOW.find("\n      - ", start + 1)
    return WORKFLOW[start:end if end != -1 else len(WORKFLOW)]


def test_the_keys_are_secrets_of_the_release_only_environment():
    """AUDIT-1.0.12 R3-2: only the publish job, in the flatpak-publish environment, reads the keys."""
    assert WORKFLOW.count("environment: flatpak-publish") == 1
    assert WORKFLOW.count("secrets.FLATPAK_GPG_PRIVATE_KEY") == 1 and WORKFLOW.count("secrets.FLATPAK_DEPLOY_SSH_KEY") == 1
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        if workflow.name != "flatpak-publish.yml":
            assert "FLATPAK_GPG_PRIVATE_KEY" not in workflow.read_text() and "FLATPAK_DEPLOY_SSH_KEY" not in workflow.read_text()


def test_the_primary_copy_is_verified_before_the_signing_key_is_loaded():
    """AUDIT-1.0.12 R3-3: download, verify against the committed public key, only then import the key."""
    download = WORKFLOW.index('rsync -a "dpflatpak@$PRIMARY:" "$site/"')
    verify = WORKFLOW.index('verify-repo.sh "$site"')
    key_import = WORKFLOW.index("gpg --batch --quiet --import")
    sign = WORKFLOW.index('publish-repo.sh "$BUNDLE"')
    assert WORKFLOW.count("gpg --batch --quiet --import") == 1
    assert download < verify < key_import < sign < WORKFLOW.index("Upload to the primary server")
    assert "secrets.FLATPAK_GPG_PRIVATE_KEY" in _step("The signing key")
    assert "secrets." not in _step("The primary server's repository, verified")
    # The signed result is verified (with the new commit expected) before any upload, the key already gone.
    repo = _step("Add it to the repository")
    assert repo.index('rm -rf "$GNUPGHOME"') < repo.index('verify-repo.sh "$SITE" "$commit"')
    # A first publish (empty server folder) needs the explicit bootstrap input.
    assert "ALLOW_EMPTY: ${{ github.event_name == 'workflow_dispatch' && inputs.bootstrap && '1' || '0' }}" in WORKFLOW
    verify_script = (FLATPAK / "verify-repo.sh").read_text()
    assert 'pubkey="$here/downloadpulse-flatpak.gpg"' in verify_script
    for check in ("gpg-verify-summary=true", "unexpected ref", "unexpected config entry", "unexpected top-level entry",
                  "summary index has no signature", "has no repository marker", "symlink"):
        assert check in verify_script, check
    # DELTA-1 D-1: each retained commit is verified by OSTree itself (pulled by checksum through a remote that
    # requires the committed key), never by matching text a commit body could carry.
    assert 'pull --commit-metadata-only served "$commit"' in verify_script and "--set=gpg-verify=true" in verify_script
    assert "Good signature" not in verify_script and "ostree --repo=\"$repo\" show --gpg" not in verify_script


def test_hosts_are_pinned_and_the_token_is_read_only():
    assert "StrictHostKeyChecking=yes" in WORKFLOW
    pinned = {line.split()[0] for line in (FLATPAK / "known_hosts").read_text().splitlines() if line.strip()}
    hosts = set(re.findall(r"(?:PRIMARY|STANDBY): (\S+)", WORKFLOW))
    assert hosts == pinned and len(hosts) == 2
    assert "contents: write" not in WORKFLOW and "id-token" not in WORKFLOW
    assert "persist-credentials: false" in WORKFLOW
