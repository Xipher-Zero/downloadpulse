# Supply-Chain / Release Artifact Policy

This document is the explicit artifact-authority and build-input-hardening
policy. It makes the release contract precise, and it deliberately does **not**
claim bit-identical rebuilds.

## 1. Authoritative release artifact

> One publishable candidate artifact exists per full Git source SHA. Its
> `sha-<40-char-git-sha>` tag is write-once: it is created on first
> publication and is never overwritten. After publication the exact immutable
> OCI manifest digest is the authoritative runtime and attestation identity.
> A candidate is not a release until that digest has passed the required
> qualification workflows.

The rule, exactly as implemented:

- **The source commit identifies one candidate.** The full 40-character Git
  SHA of the pushed commit is the only authoritative description of "what changed."
  A branch name, tag, or file diff is a pointer to a SHA, never a substitute
  for it. No short-SHA identity is used anywhere in the publication,
  qualification, or promotion chain.
- **The source-SHA tag is write-once.** `Image`'s `publish` job (a push,
  or an authorized publishing dispatch) first runs the same build and smoke
  qualification as `build-and-smoke-test` -- the same steps, by YAML alias, on
  its own runner -- and fails before any registry login if it does not pass.
  It then derives exactly one tag,
  `ghcr.io/xipher-zero/downloadpulse:sha-<full-git-sha>`, and before building
  anything to publish it checks whether that tag already exists:
  - **absent** — the job builds and pushes the multi-architecture image once;
  - **present, recorded `org.opencontainers.image.revision` equals the exact
    `GITHUB_SHA`, both linux platform children present, and its build
    provenance verifies (below)** — the job reuses the existing candidate: it
    builds nothing, pushes nothing, and carries the existing digest into
    verification;
  - **present but the recorded revision is anything else, its build
    provenance does not verify, or the registry check cannot be answered
    conclusively** — the job fails closed. It never overwrites the tag and
    never guesses. The recorded revision is a self-declared annotation, so it
    is never trusted on its own.

  The check happens *before* publication; the job does not push first and
  detect replacement afterwards.
- **Runs for one source SHA are serialized.** `Image` declares a
  workflow-level concurrency group keyed on the full `github.sha` with
  `cancel-in-progress: false`, so two runs for the same commit (for example a
  branch push and a tag push at one commit) cannot race through the
  existence check and publication. The second run reaches the existence check
  only after the first has finished, finds a valid candidate, and reuses it.
  GHCR offers no conditional tag write, so this serialization plus the
  pre-publish check is the enforcement mechanism for write-once.
- **A rerun is idempotent.** Re-running `Image` for a SHA that already
  has a candidate reuses that candidate and reports its existing digest.
- **A new candidate requires a new source SHA.** A change that should
  produce a different image — a base-image refresh (§3), a package-set change
  (§4), a dependency refresh (§5), any Dockerfile change — is a new source
  commit, which is a new candidate under its own `sha-<full-git-sha>` tag.
  "Same Git SHA, different image digest" is never a second candidate under
  one source identity.
- **Manifest-list digest authority.** The `sha256:...` manifest-list (index)
  digest behind the `sha-<full-git-sha>` tag is the authoritative identity
  of the candidate once published — not the tag string, which exists only to
  locate it.
- **Per-architecture child qualification.** `Container Security` and
  `Candidate Runtime Qualification` resolve
  `${IMAGE_NAME}:sha-${GITHUB_SHA}`, verify the index records the full
  source revision, resolve the `amd64` and `arm64` child digests, and qualify
  each child individually by digest (vulnerability scan, non-root runtime,
  health, integration behavior, archive round-trip). A candidate is not
  qualified until both children pass.
- **SBOM / provenance / attestation.** `Image` publishes with
  `provenance: mode=max` and an SBOM; `Container Security` and `Candidate
  Runtime Qualification` each write and sign an in-registry attestation
  (`container-security/v1`, `candidate-runtime/v1`) bound to the exact
  digest they qualified. `release-promotion.yml` re-verifies both
  attestations target that same digest before promoting.
- **Build provenance.** `Image`'s `attest` job -- its own small job after
  `publish`, taking the digest `publish` pushed as that job's output
  (`pushed_digest`) -- signs SLSA build provenance
  (`actions/attest-build-provenance`, predicate
  `https://slsa.dev/provenance/v1`) for exactly that digest, stored
  with GitHub's attestations and in the registry. `Image`'s read-only
  `provenance` job then verifies it (both the fresh and the reuse path)
  before the testing alias follows the candidate; the qualifiers wait for it
  (bounded, 10 minutes) after the index appears. A candidate is reused by
  `Image`, qualified by `Container Security` and `Candidate Runtime
  Qualification`, and promoted by `Release Promotion` only once that
  provenance verifies with `gh attestation verify`:
  - signed by `Xipher-Zero/downloadpulse/.github/workflows/image.yml` itself
    (`--cert-identity-regex`, anchored at both ends), on a GitHub-hosted
    runner (`--deny-self-hosted-runners`);
  - for this exact commit: the certificate's source digest
    (`--source-digest`) and the signing workflow's own digest both equal the
    candidate SHA;
  - from a **qualifying ref** — `refs/heads/main`, `refs/heads/1.0.<n>`,
    `refs/heads/staging/*`, `refs/tags/v*`, `refs/tags/internal-v*` —
    checked in the signer identity and again, with `jq`, on the
    certificate's source ref. A `release-ops/*` one-shot branch, a pull
    request or any other ref never qualifies. (An authorized publishing
    dispatch from `feature/`, `fix/` or `chore/` verifies its own test image
    in `Image`; that provenance qualifies nowhere else.)

  The qualification attestations are pinned the same way to their own
  signer: `container-security/v1` to `container-security.yml`,
  `candidate-runtime/v1` to `candidate-runtime-qualification.yml`. A
  candidate published before build provenance existed (1.0.7 and earlier
  `sha-` tags) carries none, so it can never be reused, qualified or
  promoted; its write-once tag is not overwritten either — qualify a new
  source commit. Likewise a candidate first published by a `feature/`,
  `fix/` or `chore/` dispatch never qualifies: land such work as a new
  commit, not by fast-forwarding to the dispatched SHA.
- **Least privilege.** `Container Security` and `Candidate Runtime
  Qualification` run read-only (`contents`, `actions`, `packages` read);
  only their `evidence` job, which signs and pushes the attestation, holds
  `packages`/`id-token`/`attestations` write. In `Image` only the `attest`
  job holds `id-token`/`attestations` write (with the `packages` write it
  needs to push the attestation); it runs only the GHCR sign-in and the
  signing action -- no build tool and no privileged image. `publish` holds
  `packages` write alone. The Docker Hub login (for authenticated base-image
  pulls) is removed right after the build that needs it, before any test,
  npm or Playwright code runs: Docker Hub is stored under three names
  (`docker.io`, `index.docker.io`, `https://index.docker.io/v1/`), so each is
  logged out, any `docker.io` entry left in the Docker config is purged with
  `jq`, and the step fails if one is still there.
- **Build tool images by digest.** The privileged images the build actions
  run are pinned by multi-architecture index digest in every workflow, never
  by floating tag: `docker/setup-qemu-action`'s binfmt image
  (`image: docker.io/tonistiigi/binfmt@sha256:…`, its default
  `tonistiigi/binfmt:latest` resolved) and `docker/setup-buildx-action`'s
  BuildKit (`driver-opts: image=docker.io/moby/buildkit@sha256:…`, its
  default `moby/buildkit:buildx-stable-1` resolved); a comment beside each
  names the release tag the digest was resolved from. Dependabot's
  `github-actions` ecosystem updates the actions' own SHA pins but not these
  image digests in workflow YAML, and its `docker` ecosystem reads only
  Dockerfiles, so they are refreshed by hand: re-resolve the index digest of
  the action's default tag (or the newest stable release tag) with a registry
  inspection (`docker buildx imagetools inspect moby/buildkit:buildx-stable-1`,
  `docker buildx imagetools inspect tonistiigi/binfmt:latest`) -- never
  hand-typed -- update every workflow that names it and its tag comment, when
  an action pin moves to a release with a new default, and at each release
  cut.
- **Mutable release tags only point to previously qualified digests.**
  `release-promotion.yml` requires a full 40-character `candidate_sha` and a
  successful run of each required workflow, matched by workflow file
  (`.path`), `push` event, qualifying branch or tag and exact `head_sha`
  across every page of runs; it derives `source_tag=sha-<candidate_sha>`,
  resolves the immutable source digest, verifies the recorded revision,
  verifies the build provenance and both qualification attestations against
  that digest, each pinned to its signer workflow, and only then runs
  `docker buildx imagetools create` to move
  `latest` (or a `v*`/`internal-v*` tag) onto it. Promotion never triggers a
  build. A fix needed at promotion time is a new source commit and therefore
  a new candidate that must independently clear every required gate first.

## 2. Rebuilds are not assumed reproducible

Building the exact same Dockerfile against the exact same Git SHA at a later
time is **not** assumed to produce an identical digest, because:

- Debian package repositories (`apt-get install`) serve whatever package
  versions are current on the mirror at build time, not a snapshot pinned to
  the Dockerfile's authoring date.
- The base image digest, once refreshed (see §3), changes the base
  filesystem candidate for every subsequent build until refreshed again.
- Even with a hash-pinned Python lock (§5) and a digest-pinned base image
  (§3), OS-level package drift alone is enough to change layer digests
  between two builds of the identical source tree on different days.

This is why the write-once rule in §1 exists: the workflow never rebuilds a
SHA that already has a candidate, so the drift described here cannot move a
published `sha-<full-git-sha>` tag to a different artifact. This policy does
not attempt to eliminate the drift itself with vendored/mirrored Debian
package snapshots — that would be a materially larger, separate change.
Instead, it accepts the drift explicitly and compensates with the per-digest
qualification model in §1: **every published candidate is qualified as
itself**, never assumed equivalent to a build of the same source made at a
different time.

## 3. Base image digest

The Dockerfile pins the Python base image by verified multi-architecture
manifest-list digest:

```dockerfile
FROM python:3.12.14-slim-trixie@sha256:<verified manifest-list digest>
```

The pinned digest must resolve to a **manifest list / OCI index** (not a
single-architecture child manifest) containing at least `linux/amd64` and
`linux/arm64`, verified with a trusted registry inspection command, e.g.:

```bash
docker buildx imagetools inspect python:3.12.14-slim-trixie
```

or an equivalent registry API query. Never hand-type or guess a digest.
Dependabot (`.github/dependabot.yml`, `docker` ecosystem) proposes patch and
digest refreshes of this base for the application and package Dockerfiles in
one grouped pull request; it is reviewed like any other base refresh.

**Base-image digest refresh procedure:**

1. Re-resolve the current manifest-list digest for the intended tag
   (`python:3.12.14-slim-trixie`, or a newer patch/minor tag when
   deliberately upgrading Python).
2. Update the `FROM` line's digest.
3. Push to a branch the `Image` workflow publishes (the current release
   branch such as `1.0.14`, or a `staging/*` branch; `main` only receives
   already-qualified SHAs by fast-forward).
   This produces a new source SHA and therefore a new
   candidate, which must clear every required qualification gate (§1) before
   any promotion.
4. Never edit only the digest without also expecting and running full
   requalification — a base refresh is exactly the kind of change §1's
   "a new candidate requires a new source SHA" rule exists for.

## 4. Debian package refresh policy

`apt-get install --no-install-recommends` installs whatever package versions
the pinned base image's configured repositories currently serve. This
Dockerfile does **not** run a blanket `apt-get upgrade` — the base image
digest (§3) already fixes the base filesystem candidate, and an unbounded
upgrade would reintroduce exactly the kind of undeclared drift this policy
exists to make explicit.

Security freshness for the apt-installed layer (`aria2` -- see §4a --, `curl`, `gosu`,
`zstd`, `7zip`, `7zip-rar`) is enforced by:

- deliberate, periodic base-image digest refresh (§3), which picks up
  whatever patched packages the new base snapshot carries;
- the existing `Container Security` Trivy scan (fixable HIGH/CRITICAL fails
  the gate) on every qualification cycle, plus its weekly scheduled rerun
  against the currently-promoted digest;
- requalification of the resulting new digest before any promotion.

There is no separate "pin exact apt package versions" mechanism in this
policy; that would require vendoring or mirroring Debian's package pool,
which is out of scope for this policy. If a specific package needs an
explicit floor (a CVE fix not yet in the pinned base's repository snapshot),
address it as its own scoped change, not as a policy-wide requirement.

**Observed in practice:** the first exact-SHA `Container Security` run after
removing the blanket `apt-get upgrade` found the pinned
base digest already carried fixable HIGH/CRITICAL CVEs in base-layer packages
this Dockerfile never explicitly installs (`gzip`, `libpcre2-8-0`,
`libsqlite3-0`, `perl-base`) — re-querying the registry confirmed no newer
manifest-list digest existed yet for the pinned tag. The gate is working as
designed (§2: "every published candidate is qualified as itself"); the correct
response is exactly the scoped floor described above: a deliberate, NAMED
`apt-get install --only-upgrade <exact packages>` line for only the packages
Trivy flagged, not a reversion to blanket upgrade and not a version pin
(Debian's repository remains a moving target regardless — §2). Drop that
line once a base-digest refresh (§3) already carries the fix, rather than
accumulating named-package upgrades indefinitely.

## 4a. Explicitly patched Debian package: aria2

`aria2` (and the `libaria2-0` library it is built around) is the one
runtime package the image does not take from the archive as built. It is
still Debian's package, rebuilt from Debian's own source with exactly two
repo-owned changes, so dpkg, the SBOM and vulnerability scanning keep seeing
it as Debian's `aria2`. It is its own immutable supply-chain artifact, with
one explicit chain:

```
packaging/aria2/  (Debian source version, patch, build configuration, base)
        |  aria2 Package workflow: native amd64 + arm64 builds, qualified
        v
ghcr.io/xipher-zero/downloadpulse-aria2@sha256:<multi-arch manifest digest>
        |  application Dockerfile: FROM ...@sha256 AS aria2-packages
        v
DownloadPulse image digest  (Image -> Container Security -> Candidate
                           Runtime Qualification -> Release Promotion)
```

- **Source:** Debian source package `aria2` at the version named by
  `ARIA2_SOURCE_VERSION` in `packaging/aria2/Dockerfile` (`1.37.0+debian-3`,
  the version Trixie serves for the pinned base), fetched with
  `apt-get source` from the same signed Debian repository configuration the
  base image uses. apt verifies the `.dsc`, orig and debian tarballs against
  the signed Sources index; no upstream tarball, Git branch or vendored
  source tree is involved.
- **Changes (exactly two, both in `packaging/aria2/`):**
  - `connect-tunnel-exact-read.patch` (DEP-3 header), appended to the
    package's own `debian/patches/series` after Debian's patches. aria2
    1.37.0 read a CONNECT response with one buffered `recv` and discarded
    every byte after its header, so a server-first tunnelled protocol -- an
    FTP greeting, an SSH banner -- that arrived in the same read was lost
    and the transfer timed out. The patch reads a tunnel's response no
    further than its header; ordinary HTTP responses are read exactly as
    before.
  - `disable-bittorrent.rules.patch`, applied to Debian's `debian/rules`
    with fuzz 0: aria2 is configured `--disable-bittorrent`. DownloadPulse
    resolves magnets and `.torrent` files through providers; its aria2
    executor fetches only HTTP(S), FTP and SFTP and is never a BitTorrent
    client. Upstream's switch removes the BitTorrent implementation (peer
    wire, trackers, DHT, PEX, LPD, seeding) and every BitTorrent option,
    including the upload limit; Metalink and every other feature are left
    exactly as Debian configures them.
- **One build script:** `packaging/aria2/build-package.sh` owns the patch
  set, the configuration and the `+dpN` suffix. The package image and the
  hosted runtime test layer (`tests.yml`, which rebuilds the runner
  distribution's own aria2 source the same way) both run it; neither
  restates any of it.
- **Version:** the rebuilt packages carry `ARIA2_PACKAGE_VERSION`
  (`1.37.0+debian-3+dp2`; `+dp1` was the CONNECT patch alone), which sorts
  after the archive version it derives from, so version-based advisories
  still resolve against it.
- **Qualification (one verifier):** `packaging/aria2/verify-features.sh`
  checks the INSTALLED packages, from the binary's own feature report
  rather than the build command: the exact package version, BitTorrent not
  an enabled feature and no BitTorrent option defined, and HTTPS, SFTP and
  Metalink enabled. It runs in the package build, in the application
  image build, in the Image smoke test, in Candidate Runtime
  Qualification (both architectures) and in the hosted runtime test layer.
  The real-runtime suite additionally proves the daemon options DownloadPulse
  passes start the binary, every BitTorrent input (magnet, `.torrent`,
  `aria2.addTorrent`) is refused, and the CONNECT same-read FTP greeting and
  SSH banner cases pass.
- **Artifact:** `packaging/aria2/Dockerfile` builds the packages on the
  pinned Trixie base and publishes a `scratch` package carrier -- not an
  aria2 runtime -- holding `/packages/` (the two `.deb` files), `/source/`
  (Debian's source package as fetched plus both DownloadPulse patches: the
  complete corresponding source of the shipped binaries), `/VERSION`,
  `/SHA256SUMS`, `/aria2c-version.txt` and `/verify-features.sh`. The aria2
  Package workflow builds it natively on `ubuntu-24.04` and
  `ubuntu-24.04-arm` (no emulation) with provenance and SBOM, and publishes
  the multi-arch manifest write-once as
  `ghcr.io/xipher-zero/downloadpulse-aria2:<version with + as ->`, annotated
  with a hash of every tracked file under `packaging/aria2/`. A published
  version is never rebuilt: changed inputs without a version bump fail
  closed, and the publish job refuses to create over an existing tag.
- **Consumption:** the application Dockerfile names the artifact by its
  manifest DIGEST, never its tag, copies only the two packages, `VERSION`
  and the verifier (to `/usr/share/downloadpulse/aria2/`), installs the
  packages in its single apt transaction -- so their runtime dependencies
  resolve from the Debian archive exactly as the archive package's would --
  and runs the verifier. No compiler, build dependency or aria2 source tree
  reaches the application image, and application builds never compile
  aria2.
- **Licensing:** aria2 is GPL-2.0-or-later; the rebuilt package ships
  Debian's own `copyright` file, and the artifact carries the complete
  corresponding source beside the binaries, which is also published in
  this repository and Debian's archive (`SOURCE_OFFER.md`).
- **Refresh:** when Trixie publishes a newer aria2 source (a security
  update), or the patch set, configuration or base changes, bump
  `ARIA2_SOURCE_VERSION` and/or the `+dpN` package version in
  `packaging/aria2/` in the same change, confirm both patches still apply,
  let the aria2 Package workflow publish the new artifact, pin its new
  digest in the application Dockerfile, and requalify the new image digest
  (§6). Drop the rebuild entirely once the archive package carries an
  equivalent CONNECT fix and DownloadPulse no longer needs BitTorrent removed
  at build time.

## 4b. Rebuilt Debian package: FFmpeg

`ffmpeg` (the `ffmpeg` and `ffprobe` tools) is Media Downloads' local
finalizer: it copies already-acquired native streams into the one planned
container and never acquires, decodes for output or encodes anything. Debian's
own `ffmpeg` binary package also carries `ffplay`, links every encoder,
filter, device and GPU library, and pulls a ~420 MB closure (LLVM and Mesa
through SDL2 among it). DownloadPulse therefore rebuilds it, like aria2 (§4a),
as its own immutable supply-chain artifact:

```
packaging/ffmpeg/  (Debian source version, build configuration, base)
        |  FFmpeg Package workflow: native amd64 + arm64 builds, qualified
        v
ghcr.io/xipher-zero/downloadpulse-ffmpeg@sha256:<multi-arch manifest digest>
        |  application Dockerfile: FROM ...@sha256 AS ffmpeg-packages
        v
DownloadPulse image digest  (Image -> Container Security -> Candidate
                           Runtime Qualification -> Release Promotion)
```

- **Source:** Debian source package `ffmpeg` at the version named by
  `FFMPEG_SOURCE_VERSION` in `packaging/ffmpeg/Dockerfile`
  (`7:7.1.6-0+deb13u1`, the version Trixie serves for the pinned base),
  fetched with `apt-get source` from the signed Debian repository
  configuration the base image uses; apt verifies the `.dsc`, orig and
  debian tarballs against the signed Sources index. Debian's own patches
  are applied by `apt-get source`; DownloadPulse adds none.
- **Configuration (one build script):** `packaging/ffmpeg/build-package.sh`
  owns the configuration and the `+dpN` suffix: `--disable-everything`, then
  only the local `file` and `pipe` protocols (`--disable-network`: no network
  protocol exists in the binary), the demuxers of the containers and subtitle
  formats yt-dlp's native downloaders produce, the muxers of the planned
  final containers, the stream families' parsers, every bitstream filter and
  the native decoders of those stream families (probing never depends on a
  parser alone). No encoder, device, GPU or external library; `ffplay` is not
  built. Nothing GPL is enabled, so the build is LGPL-2.1-or-later.
- **Package:** Debian's binary package name `ffmpeg`, version
  `FFMPEG_PACKAGE_VERSION` (`7:7.1.6-0+deb13u1+dp1`, sorting after the
  archive version), recording `Source: ffmpeg (<source version>)` and Debian's
  own `copyright` file, with `Depends` computed by `dpkg-shlibdeps` (libc
  only), so dpkg, the SBOM and vulnerability scanning resolve it as Debian's
  FFmpeg. Two clean builds produce bit-identical binaries and payload; only
  the control file's `Installed-Size` follows the building filesystem's block
  accounting (`du -sk`), so the published `.deb` (identified by its digest in
  `/SHA256SUMS`) is the one artifact, never a local rebuild.
- **Qualification (one verifier):** `packaging/ffmpeg/verify-features.sh`
  checks the INSTALLED package from the binaries' own reports: the exact
  version and recorded source, exactly the `file` and `pipe` protocols for
  input and output, no encoder, the finalization containers, subtitle
  demuxers and `aac_adtstoasc` present, an LGPL build, and no library beyond
  libc/libm. It runs in the package build and wherever the package is
  installed.
- **Artifact and consumption:** exactly as §4a: a `scratch` package carrier
  holding `/packages/` (the one `.deb`), `/source/` (Debian's source package
  as fetched plus the build script: the complete corresponding source),
  `/VERSION`, `/SHA256SUMS`, `/ffmpeg-version.txt` and `/verify-features.sh`,
  built natively on `ubuntu-24.04` and `ubuntu-24.04-arm` with provenance and
  SBOM, published write-once as
  `ghcr.io/xipher-zero/downloadpulse-ffmpeg:<version without epoch, + as ->`
  annotated with a hash of every tracked file under `packaging/ffmpeg/`, and
  consumed by the application Dockerfile by manifest DIGEST.
- **Licensing:** LGPL-2.1-or-later; the package ships Debian's `copyright`
  file and the artifact carries the complete corresponding source
  (`SOURCE_OFFER.md`).
- **Refresh:** when Trixie publishes a newer ffmpeg source (a security
  update) or the configuration or base changes, bump
  `FFMPEG_SOURCE_VERSION` and/or the `+dpN` package version in
  `packaging/ffmpeg/` in the same change, let the FFmpeg Package workflow
  publish the new artifact, pin its new digest in the application
  Dockerfile, and requalify the new image digest (§6).

## 4c. Carried advisories without a Debian fix

`Container Security` reports every MEDIUM+ finding but blocks only on HIGH or
CRITICAL findings that have a fix (`ignore-unfixed: true`). An advisory Debian
has not fixed therefore does not fail the gate. Every HIGH or CRITICAL one the
image carries is recorded here with how it is reached and what limits it, and
it is removed from this list once the image ships the fix.

This list is documentation, not a gate input: the scan job checks out no
repository file, there is no `.trivyignore`, and nothing here suppresses a
finding. An entry never makes an advisory acceptable to the gate; a fix in
Debian makes the gate block until the image is rebuilt, whatever this list
says. An entry whose disposition reads *pending operator* records the
reachability evidence and awaits an explicit operator decision; it is not an
acceptance. An *accepted* entry holds only under the conditions it states:
it is re-evaluated when Debian publishes a fix (the gate then blocks anyway)
or when its reachability assumptions change, and acceptance never extends to
a newly found advisory or to materially changed exposure.

An entry's **Evidence** line says what its reach statement rests on: *absent
from image* means the image's package list and full file listing show the
named component missing. *No reachable path identified* means the component
is present and no path from DownloadPulse to it was found by reading the code.
That is not a proof that it is unreachable.

### 7zip: CVE-2026-14266 (HIGH, Debian status `affected`)

- **What:** a heap buffer overflow in 7-Zip's XZ decompression (`C/XzDec.c`),
  reachable with a crafted archive (ZDI-26-444; fixed upstream in 7-Zip
  26.02). CVSS vector `AV:L/AC:H/PR:N/UI:R`. The image carries Debian's
  `25.01+dfsg-1~deb13u2`. In 25.01 only the XZ, ZIP (method 95), DMG and
  SquashFS handlers reach `XzDec.c`: XZ is not a 7z codec, and neither the 7z
  nor the RAR decoders call it, so a real `.7z` or RAR cannot reach it.
- **How DownloadPulse reaches 7-Zip:** only through archive extraction, which
  is off by default (`extract_enabled: false`). 7-Zip is never reachable
  over the network: it has no listener, is not exposed through the API, and
  only runs as a child of the extractor, against files that have already been
  downloaded. Those archives are still untrusted content, so the limit is
  which parsers 7-Zip may use on them, not who can reach it:
  - `.xz`, `.tar.xz` and `.txz` are decoded by Python's `lzma` (the system
    liblzma), never by 7-Zip;
  - `.tar.zst`, `.tzst` and `.tar.lzma` are decoded by `zstd` or Python's
    `lzma`, then read by Python's validated TAR path
    (`postprocessors/archive/secure.py`), never by 7-Zip;
  - 7-Zip receives only `.7z` and RAR, and every call (listing and
    extraction) pins its ONE parser (`_seven_zip_type_switches`): `-t7z`,
    or, for RAR whose signature DownloadPulse has verified, `-trar5` (RAR5)
    or `-trar` (RAR 1.5-4.x). Multi-volume sets open through the same pinned
    parser.
- **Correction (1.0.12 audit, R3-1/V1):** this entry used to say that RAR
  "cannot reach the XZ code". That was false: until 1.0.12 RAR went to 7-Zip
  with no `-t`, and an unpinned 7-Zip falls back to a signature search when
  its first parse fails. A file that only starts with a RAR signature was
  opened as the ZIP behind it, and its XZ entry was decoded in `XzDec.c`
  (reproduced with the shipped 7-Zip and DownloadPulse's own extractor). The
  pin closes that route for the XZ decoder and for every other handler, on
  any 7-Zip version: the crafted file is refused before anything is
  extracted (`backend/tests/seven_zip_parser_check.py`).
- **Server image:** **closed by the pin.** The image still installs Debian's
  vulnerable `7zip`, but DownloadPulse never lets it choose a parser, so the
  vulnerable decoder is unreachable from DownloadPulse's extraction. The
  residual risk is a flaw in the 7z or RAR parsers themselves. 7-Zip runs as
  the unprivileged runtime account (uid 99), in its own process and in an
  isolated staging directory, with the extraction budgets of `SECURITY.md` →
  Archive extraction.
- **Desktop packages:** they bundle upstream 7-Zip **26.06** (Windows
  `7z.exe`/`7z.dll`/`7za.exe`, macOS and Linux `7zz`), which carries the fix
  and the later 26.03-26.06 fixes, and run it under the same pin. There
  7-Zip runs as the person's own account, without the image's uid-99
  isolation.
- **Exit:** Debian publishes a fixed `7zip`. The image installs `7zip` from
  the repository at build time, so the next image build takes the fix. The
  gate then treats the advisory as fixable, so an older image is held back
  until it is rebuilt. Remove this entry in the same change; the parser pin
  stays. Disposition: **Accepted** by the operator on 2026-12-12 (AUDIT-1.0.15 correctives), conditional on the parser pin
  (server) and 7-Zip 26.06 (desktop).

### 7zip: CVE-2026-48095 (HIGH, Debian status `affected`)

- **What:** a heap overflow in 7-Zip's NTFS image handler, fixed upstream in
  26.01. The handler is found by signature fallback ("NTFS " at offset 3)
  whatever the file's name.
- **Reach:** the same as CVE-2026-14266 above. 7-Zip receives only `.7z` and
  verified RAR, and every call pins one parser (`-t7z`, `-trar5`, `-trar`),
  so the signature fallback that would select the NTFS handler never runs.
  **Server image: closed by the pin. Desktop packages:** 7-Zip 26.06 carries
  the fix.
- **Exit:** as for CVE-2026-14266. Disposition: **Accepted** by the operator on 2026-12-12 (AUDIT-1.0.15 correctives),
  conditional on the parser pin (server) and 7-Zip 26.06 or later (desktop).

### libxml2: CVE-2026-6653 (CRITICAL), CVE-2026-74860, -86138, -86140, -86142, -86143, -86144 (HIGH; Debian `affected`)

- **What:** a use-after-free in internal-subset entity handling (6653), a
  double free in the Python bindings (74860), an integer overflow in
  `xmlDictAddQString` (86138), and flaws in DTD-validation error formatting
  (86140), XPointer (86142), custom output callbacks (86143) and XInclude
  option propagation (86144).
- **Reach:** the image's only libxml2 consumer is `aria2c` (via
  `libaria2`). No Python libxml2 binding or lxml is installed. aria2 uses
  only a SAX push parser with default options (`xmlCreatePushParserCtxt`,
  `xmlParseChunk`). It never validates, evaluates XPointer, processes
  XInclude or writes XML, so **74860, 86140, 86142, 86143 and 86144 are
  unreachable**. DownloadPulse never gives aria2 a Metalink
  (`follow-metalink=false` globally and per job) and drives it over
  JSON-RPC. aria2 still parses an XML-RPC body on its loopback RPC port
  before it checks the secret, but neither remaining flaw is reachable
  there, so **6653 and 86138 are also unreachable**:
  - 6653 needs parameter-entity resolution, and aria2's SAX handler
    provides none (`getParameterEntity` is NULL);
  - 86138 needs a qualified name of about 1 GiB, against libxml2's
    50,000-byte name limit and aria2's 2 MiB request limit (checked against
    the image's own libxml2, AUDIT-1.0.15 corrective B05-V).
- **Known limit (the parser itself):** that pre-authentication XML parse is
  reachable by any process in the container. With host networking it is
  also reachable by every local account on the host and by any web page in a
  browser on that host: a `text/plain` POST needs no CORS preflight. On the
  desktop, aria2 is built without libxml2, but its XML-RPC uses expat on the
  same loopback as the person's browser. A future advisory in default SAX
  namespace parsing (libxml2 on the server, expat on the desktop) is rated
  against this reach.
- **Exit:** Debian publishes a fixed `libxml2` (point release noted by the
  tracker), or aria2's use of libxml2 or DownloadPulse's use of aria2
  changes. Disposition: **Accepted** by the operator on 2026-12-12
  (AUDIT-1.0.15 correctives), conditional on access to aria2's local RPC
  listener (host networking included) and on the unreachability stated
  above.

### sqlite3: CVE-2026-119373, -119374, -119379 (HIGH; Debian `affected`)

- **What:** FTS5 `fts5MergeRowidLists` (119373; needs a `detail=none` table
  with negative rowids and a prefix MATCH), FTS5 secure-delete on a
  corrupted index (119374; needs a crafted database file) and the session
  extension's changeset apply (119379).
- **Reach:** DownloadPulse's own FTS5 indexes are default-detail tables keyed by
  positive ids, and no query uses the prefix form that 119373 needs: every
  `MATCH` text is one quoted phrase (`event_journal._phrase`). **119373's trigger
  is not met.** Python's
  `sqlite3` has no changeset API, and aria2 links SQLite only for
  `--load-cookies`, which DownloadPulse never passes. **119379 is
  unreachable.** The only foreign database DownloadPulse opens is a backup
  that an Admin restores (`ADMINISTER`, after `PRAGMA integrity_check`), so
  **119374 needs an Admin**, who already holds the installation.
- **Corrected (AUDIT-1.0.19 R3-D5, 2026-12-22):** this entry said that a restored
  backup's schema fingerprint refuses a `detail=none` table. That was **false**.
  Backup validation compares table and column names, and the definitions of
  indexes, triggers and views. It does not compare a table's options: FTS5
  tables altered to `detail=none`, a prefix index, `pgsz=65536` or secure-delete
  each passed it and `PRAGMA integrity_check` (a probe of copies of those
  checks, not a full restore). So a crafted backup that an Admin restores can
  bring such an index into the live database: 119374's condition is real, not
  theoretical, and 119373 rests on the absence of prefix queries alone. The
  dispositions below are unchanged. Rebuilding the search indexes during a
  restore is separate hardening, not part of this record.
- **Exit:** Debian publishes a fixed `sqlite3`, or DownloadPulse starts
  opening another foreign database, or uses `detail=none` FTS5, a prefix query
  or changesets.
  Disposition: **Accepted** by the operator on 2026-12-12 (AUDIT-1.0.15 correctives), conditional on 119374 needing an
  Admin's restore of a crafted backup (with its FTS5 secure-delete
  preconditions), on 119379 staying unreachable as stated, and on 119373's
  trigger (a prefix query) staying absent, the corrected reason above.

### sqlite3: CVE-2026-154739, CVE-2026-154740 (HIGH; Debian `affected`)

- **What:** two heap buffer overflows in FTS5, SQLite through 3.55.0 (advisory texts read 2026-12-23,
  `release-1.0.19/audit/phase0/advisories/`). 154740 (`fts5MergePrefixLists()`): a crafted or malformed FTS5 index,
  from a malicious database file or attacker-supplied SQL, **and then** a prefix `MATCH` query. 154739
  (`fts5ExprNearIsMatch()`): an FTS5 table with `pgsz=65536` **and then** a `NEAR` query.
- **Reach:** the first half of each is possible: backup validation does not compare FTS5 options (the entry above), so
  an Admin (`ADMINISTER`) who restores a crafted backup can bring in either table. The second half is not: every
  `MATCH` text DownloadPulse binds is one quoted phrase (`event_journal.py`, `resource_search.py`), in which `alpha*`
  and `NEAR(…)` are literal text. Ordinary names, links and searches need neither a malformed index nor a special
  page size. **The stated triggers are not met, by code reading and one probe. No applicable path was identified.
  Unreachability is not proven.**
- **Limits:** the texts name the prefix and `NEAR` queries as triggers but do not say that no other operation reaches
  the same code. DownloadPulse also runs FTS5's `integrity-check` and SQLite's `integrity_check`, the latter on a
  supplied backup. SQLite's source was not read, and the probe used SQLite 3.53.1, not the image's 3.46.1.
- **Applicable configurations:** the server image's `libsqlite3-0` 3.46.1-7+deb13u2, which the scan covers, **and the
  desktop applications' own SQLite copy**, which no container scan covers; the affected range includes every released
  version it could hold.
- **Fix status:** fixed in SQLite's source after 3.55.0 (check-ins `bbbd431a20` and `89c3edfb3a`); no fixed Debian
  package in any suite ("minor issue" for trixie).
- **Exit:** Debian publishes a fixed `sqlite3`, a SQLite release with the fixes can be bundled on the desktop, search
  gains prefix, `NEAR` or free FTS5 syntax, someone without `ADMINISTER` can supply SQL or a database, or the advisory
  names another trigger. Disposition: **Accepted conditionally** by the operator on 2026-12-22 (AUDIT-1.0.19 A-D5),
  because no applicable vulnerable path was identified. Reconciled on 2026-12-23 against the exact released 1.0.19 image, index `sha256:c2083507…` of `96180bb0` (Container Security run 51291947197, 2026-12-23: PASS): its
  conditions held. The acceptance is for 1.0.19 only. **Open for 1.0.20:** that candidate's own scan, its comparison
  with this record, and the operator's decision for it.

### sqlite3: CVE-2026-119586 (HIGH; Debian `affected`)

- **What:** arbitrary command execution through the `.recover` command of the `sqlite3` command-line shell (scan
  title; filed against source package `sqlite3`, flagged on the image's `libsqlite3-0` 3.46.1-7+deb13u2).
- **Reach:** the `.recover` dot-command belongs to the shell, and the image has no shell. There is no `sqlite3`
  package and no `sqlite3` executable anywhere in the image. The library carries no recover-extension or
  `sqlite_dbdata` strings. DownloadPulse opens SQLite only through Python's `sqlite3` / `aiosqlite`, which expose no
  recover API. Python's own `python -m sqlite3` CLI is present, but its only dot-commands are `.version`, `.help` and
  `.quit`, and nothing runs it. aria2 links SQLite only for `--load-cookies`, which DownloadPulse never passes.
  **No reachable path was identified.**
- **Limits:** the reach is inferred from the advisory title, and the advisory text was not read. The library finding
  is a byte-string search, not symbol analysis. Embedded SQLite copies in other binaries (for example `deno`) are
  outside this scan finding and were not inspected.
- **Evidence:** vulnerable component **absent from image** (SPDX SBOM, `var/lib/dpkg/status` and the merged layer
  listing of the exact children `ec628b80…` / `65e53802…`, both architectures; AUDIT-1.0.18 R3-D2 packet).
- **Exit:** Debian publishes a fixed `sqlite3` (the gate then blocks until the image is rebuilt), or the image gains a
  `sqlite3` shell or any other recover implementation, or DownloadPulse starts running a SQLite shell or a recover
  API. Disposition: **Accepted** by the operator on 2026-12-18 (AUDIT-1.0.18 R3-D2), reconciled on 2026-12-18 against both children (`78701bb3…` / `9c825013…`) of the qualified 1.0.18 image `sha256:208e47d4…` (AUDIT-1.0.18 correctives closeout §5). Reconciled again on 2026-12-23 against the exact released 1.0.19 image, index `sha256:c2083507…` of `96180bb0` (Container Security run 51291947197, 2026-12-23: PASS): unchanged. To be reconciled against the exact 1.0.20 candidate's scan.

### curl: CVE-2026-12064, CVE-2026-8458 (HIGH; Debian `affected`)

- **Reach:** only `/usr/bin/curl` links libcurl, and the image runs it only
  as its `HEALTHCHECK` against `http://localhost:8095/api/health`. 12064
  needs a schemeless URL with `--proto-default sftp`/`scp`. 8458 needs HTTP
  Negotiate authentication with two service names. **Both are
  unreachable.**
- **Exit:** Debian publishes a fixed `curl`, or the image starts using
  curl beyond its local healthcheck. Disposition: **Accepted** by the operator on 2026-12-12 (AUDIT-1.0.15 correctives),
  conditional on that use.

### krb5: CVE-2026-137717 (HIGH; Debian `affected`)

- **What:** an unauthenticated attacker can crash the Kerberos KDC by exhausting its stack with an AS-REQ that
  carries many padata elements (MIT krb5 1.10 through 1.22.x before 1.22.4; Debian security tracker and Red Hat
  advisory CVE-2026-137717). The scan flags the image's `libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3` and
  `libkrb5support0` 1.21.3-5+deb13u2, built from source package `krb5`.
- **Reach:** the published advisory limits the flaw to hosts operating as a Kerberos KDC server. Client-only
  installations are not exposed (Red Hat). The image carries only the Kerberos client libraries, as dependencies
  of libcurl. It has no KDC: there is no `krb5-kdc` package, no `krb5kdc` executable and no `libkdb5`.
  DownloadPulse uses no Kerberos, GSSAPI or Negotiate authentication.
- **Limits:** none beyond the advisory's own scope statement. The image was read from its file and package listing
  and never run.
- **Evidence:** affected source package present; vulnerable server component **absent from both image
  architectures** (merged layer listing of the exact children `78701bb3…` / `9c825013…` of
  `sha256:208e47d4…`; AUDIT-1.0.18 correctives closeout).
- **Fix availability:** no fixed `krb5` package is currently available for Debian trixie (trixie and
  trixie-security are listed as vulnerable).
- **Exit:** Debian publishes a fixed `krb5` for trixie (the gate then blocks until the image is rebuilt), or the
  image gains a KDC, or DownloadPulse starts using Kerberos, GSSAPI or Negotiate authentication. Disposition:
  **Accepted** by the operator on 2026-12-18 (AUDIT-1.0.18 correctives closeout).

### krb5: CVE-2026-144715 (HIGH; Debian `affected`)

- **What:** an integer overflow and buffer overflow in `kadmind`, the Kerberos administration server, through
  kadmin set-key requests (Red Hat bug 2601850). Red Hat rates it Important; the attacker needs an administrator's
  set-key right in the Kerberos realm (read 2026-12-25). First reported by the scan of 2026-12-25, for the same four
  library packages as the entry above.
- **Reach:** none here. The image has no `kadmind`, no `krb5-admin-server` package and no `libkadm5` or `libkdb5`.
- **Evidence:** affected source package present; vulnerable server component **absent from image** (package list
  and file search of the 1.0.20 candidate `sha256:4e0b6e33…`, amd64; both architectures list the same four
  packages).
- **Fix status:** no fixed Debian package in any suite.
- **Exit:** Debian publishes a fixed `krb5`, or the image gains a Kerberos server. Disposition: **not applicable** by the
  operator's decision of 2026-12-25, as long as the released image holds none of the server's files; each release's
  record has the search of its own image.

### krb5: CVE-2026-144713 (HIGH; Debian `affected`)

- **What:** an attacker who controls a Kerberos realm connected to the local realm can issue tickets whose clients
  wrongly match rule-based `auth_to_local` settings meant for other realms (MIT krb5 1.8 through 1.22.x before 1.22.4;
  advisory text read 2026-12-23). The scan flags the same four library packages as the entry above.
- **Reach:** the trigger needs a service that accepts Kerberos logins, a second connected realm and such a rule.
  DownloadPulse accepts no Kerberos login, configures no realm, gives its SSH client no GSSAPI host, and locks no
  GSSAPI package. **The stated trigger is not met, by code reading. No applicable path was identified. Unreachability
  is not proven.**
- **Limits:** the text does not say that client-only installations are unaffected. An operator who adds a Kerberos
  configuration of their own to the container is outside this record.
- **Applicable configurations:** the server image. Nothing here covers a desktop host's own Kerberos libraries.
- **Fix status:** fixed upstream in 1.22.4; no fixed Debian package in any suite.
- **Exit:** Debian publishes a fixed `krb5`, or DownloadPulse starts accepting Kerberos, GSSAPI or Negotiate logins, or
  the image gains a realm or `auth_to_local` configuration, or the advisory names client use. Disposition: **Accepted
  conditionally** by the operator on 2026-12-22 (AUDIT-1.0.19 A-D5), because no applicable vulnerable path was
  identified. Reconciled on 2026-12-23 against the exact released 1.0.19 image, index `sha256:c2083507…` of `96180bb0` (Container Security run 51291947197, 2026-12-23: PASS): its
  conditions held. The acceptance is for 1.0.19 only. **Open for 1.0.20:** that candidate's own scan, its comparison
  with this record, and the operator's decision for it.

### dpkg: CVE-2026-91094 (HIGH; Debian `affected`)

- **What:** arbitrary file modification or deletion through symlink traversal in quilt-format source-package handling
  (scan title; filed against source package `dpkg`, flagged on the image's binary `dpkg` 1.22.22).
- **Reach:** quilt-format handling belongs to `dpkg-source` (`dpkg-dev` / `libdpkg-perl`). The image has neither
  package, no `dpkg-source` and no `Dpkg` Perl modules: the Python base image installs `dpkg-dev` only to build Python
  and then purges it. The binary `dpkg` that is present serves the image's own package layer at build time. The
  entrypoint and the backend never invoke any `dpkg` tool at runtime. **No reachable path was identified.**
- **Limits:** the reach is inferred from the advisory title, and the advisory text was not read. If the flaw also lies
  in a code path of the binary `dpkg` (for example unpacking a crafted package), that path is still not run by
  DownloadPulse at runtime, but this record does not establish that the binary is unaffected.
- **Evidence:** the named component (`dpkg-source`) is **absent from image**. The flagged binary package is present
  with no runtime invocation identified (SBOM, dpkg status, merged layer listing of both exact children; source read
  of `entrypoint.sh` and `backend/`).
- **Exit:** Debian publishes a fixed `dpkg`, or the image gains `dpkg-dev` / `libdpkg-perl` / `dpkg-source`, or
  DownloadPulse or its entrypoint starts invoking `dpkg` tools at runtime. Disposition: **Accepted** by the operator on 2026-12-18 (AUDIT-1.0.18 R3-D2), reconciled on 2026-12-18 against both children (`78701bb3…` / `9c825013…`) of the qualified 1.0.18 image `sha256:208e47d4…` (AUDIT-1.0.18 correctives closeout §5). Reconciled again on 2026-12-23 against the exact released 1.0.19 image, index `sha256:c2083507…` of `96180bb0` (Container Security run 51291947197, 2026-12-23: PASS): unchanged. To be reconciled against the exact 1.0.20 candidate's scan.

### glibc: CVE-2026-146838 (HIGH; Debian `affected`)

- **What:** `MB_CUR_MAX` is wrongly 1 for the CP1255 character set, so a program that calls `wcrtomb` or `wcsrtombs` in
  it with an output buffer sized from `MB_CUR_MAX` can overflow that buffer (glibc 2.0 to 2.44; advisory text read
  2026-12-23; `libc6` and `libc-bin` 2.41-12+deb13u6). Only the `yi_US` locale uses CP1255. CP1258 has the same fault,
  but no locale uses it.
- **Reach:** a CP1255 locale must be active. The image's only compiled locale is `C.utf8`. It has no
  `locale-archive`, no `locales` package and no `/usr/share/i18n` charmaps, so no CP1255 locale exists or can be built
  from the image's contents. The image sets `LANG=C.UTF-8`. Native tools that DownloadPulse spawns through its
  process owner run with `LC_ALL=C`. aria2 and the Usenet service inherit the container's `C.UTF-8`. Python decodes
  CP1255 with its own codec, not glibc's. glibc's iconv `CP1255` converter *is* present: libxml2 could load it for an
  XML document declaring that encoding, and aria2 is the only native libxml2 consumer, with DownloadPulse disabling
  `follow-metalink`. **No reachable path was identified. Unreachability is not proven.**
- **Limits:** the trigger is not met by code reading. The advisory does not name iconv, and does not expressly say that
  conversion through the present `CP1255` converter is safe. A Linux desktop session that itself uses `yi_US` was not
  examined. An operator
  who supplies `LOCPATH` and a compiled CP1255 locale, and sets `LANG` / `LC_*` to it, is outside this record.
- **Evidence:** affected library and the CP1255 iconv converter **present, but no reachable path identified**; no
  CP1255 locale is present (SBOM, dpkg status, merged layer listing and image configuration of both exact children;
  source read of the process environments).
- **Exit:** Debian publishes a fixed `glibc`, or the image gains a CP1255 locale (`locales`, `locales-all`, a
  `locale-archive` or a compiled `*.CP1255` locale), or DownloadPulse starts selecting a non-UTF-8 locale or feeding
  CP1255 data to a native iconv consumer, or the advisory proves to affect iconv conversion. Disposition: **Accepted** by the operator on 2026-12-18 (AUDIT-1.0.18 R3-D2), reconciled on 2026-12-18 against both children (`78701bb3…` / `9c825013…`) of the qualified 1.0.18 image `sha256:208e47d4…` (AUDIT-1.0.18 correctives closeout §5). Reconciled again on 2026-12-23 against the exact released 1.0.19 image, index `sha256:c2083507…` of `96180bb0` (Container Security run 51291947197, 2026-12-23: PASS): unchanged. To be reconciled against the exact 1.0.20 candidate's scan.

### util-linux: CVE-2026-76642, -78408, -78409, -78410; systemd: CVE-2026-16742; acl: CVE-2026-54369; ncurses: CVE-2025-69720; perl: CVE-2026-9538 (HIGH)

- **Reach:** no path from DownloadPulse's runtime to any of them was
  identified. The util-linux set-id condition below is proven on the qualified
  1.0.18 image.
  - The util-linux flaws need setuid `mount`, a privileged `nsenter` or an
    fstab user entry. DownloadPulse runs as uid 99 (the `PUID` account).
    **Corrected premise (AUDIT-1.0.18 R3-D2, 2026-12-18):** this entry said
    "The image has no setuid or setgid file". That was **false** in every
    image up to and including core `a756f3b7`: on both architectures `mount`,
    `umount`, `su`, `newgrp`, `chfn`, `chsh`, `gpasswd` and `passwd` were
    setuid-root and `chage`, `expiry` and `unix_chkpwd` setgid (merged-layer
    listing of the qualified children, AUDIT-1.0.18 R3-D2 packet,
    `evidence/setid-files-{amd64,arm64}.tsv`). Its own exit condition ("a
    setuid file") was therefore met.
    **Corrective:** the Dockerfile's final filesystem operation, after every
    package installation and file copy, clears the setuid and setgid bits of
    every regular file on the image root filesystem
    (`find / -xdev -type f -perm /6000 -exec chmod ug-s {} +`) and fails the
    build if one remains (`test -z "$(find / -xdev -type f -perm /6000 -print -quit)"`).
    Only those two bits change: executable bits, owners, groups and directory
    modes (a directory's setgid included) stay as installed. Nothing in the
    runtime depends on the removed bits: the entrypoint's privileged phase
    already runs as root and ends in `gosu`, and nothing DownloadPulse runs
    afterwards (the backend, aria2, the Usenet service, FFmpeg, 7-Zip, unrar,
    rsync, zstd, the `curl` healthcheck) invokes `su`, `mount`, `umount`,
    `newgrp`, `passwd`, `chage`, `chfn`, `chsh`, `gpasswd`, `expiry` or
    `unix_chkpwd`.
    **Premise restored and proven (AUDIT-1.0.18 correctives closeout §4,
    2026-12-18):** the merged-layer listing of both children of the qualified
    image `sha256:208e47d4…` (18 362 entries on amd64, 18 357 on arm64) holds no
    regular-file entry **and no hard-link entry** (tar type `h`) whose mode has
    `0o6000` set. The formerly set-id paths are still present, at `0o755`, so
    the empty listing comes from the strip, not from a package change. The
    build's own check fails any later image that would hold one.
    *Not examined this cycle:* file capabilities (`security.capability`
    extended attributes), a separate privilege route that this corrective and its
    evidence do not cover.
  - The systemd flaw is in `systemd-homed`, which the image does not contain.
  - The acl flaw needs a privileged caller on an attacker-controlled path.
    **Corrected (AUDIT-1.0.18 R3-D2):** this entry said the root phase of the
    entrypoint "runs only `chown`". It runs, as root: `getent` and `cut`
    (`entrypoint.sh:32,38,48,56`), `groupadd` (`:34`), `useradd` (`:51`), `id`
    (`:69,72`), `usermod` (`:71`), the shell's `umask` (`:86,88`), `chown`
    (recursively on `/app/data` and `/app/config`, `:101`; on `/download`, or
    recursively when `CHOWN_DOWNLOADS_RECURSIVE=true`, `:108,112`), `chmod`
    (`:117,120`) and finally `gosu` (`:129`), which drops to the runtime
    account (`exec "$@"` instead, as root, only for an explicit `PUID=0`,
    `:127`). The ownership and mode targets are DownloadPulse's own state and
    the download mount.
    **Reachability established (1.0.20 release, 2026-12-24):** of these programs
    only `useradd` and `usermod` link libacl (`ldd` over every program of the
    1.0.16 image, `libacl1 2.3.2-2+b1`; `chown`, `chmod`, `groupadd`, `getent`,
    `id`, `cut` and `gosu` do not). shadow calls it only while copying a home
    directory, which `useradd -M` and `usermod -g` do not do. After the
    entrypoint, rsync alone uses it: DownloadPulse never passes `--acls`, so
    rsync only reads a target directory's default ACL (`default_perms_for_dir`)
    to compute the new file's mode, as the runtime account. With an explicit
    `PUID=0` that read is made as root; it can influence that mode only, and
    writes no ACL. Debian 13 has no fixed package (`no-dsa`, fixed in
    2.4.0-1; a point release is planned; Debian advises against backporting
    the single patches). Repeated on the 1.0.20 candidate image
    `sha256:4e0b6e33…` (2026-12-25): the same programs link it. shadow is now
    4.17.5; its home-copying code is unchanged, and the entrypoint's own
    `useradd` and `usermod` calls, run as root, left the target of a symlink
    planted at the account's home untouched. Carried in 1.0.20 on this
    evidence under the operator's decision of 2026-12-25 (no fix or mitigation
    to apply), for that release only. From 1.0.20.1 on it is carried under the operator's
    decision of the same day without a term: each release's image is scanned, a supported fix is
    applied when there is one, and it is decided again when a program that uses libacl, or how it
    is called, changes.
  - The ncurses flaw is in the `infocmp` CLI, which nothing runs.
  - The perl flaw is in `Archive::Tar`, which the image does not install.
    `perl-base` serves dpkg, and DownloadPulse reads TAR with Python.
- **Exit:** Debian publishes each fix (perl's is `postponed` by Debian), or
  any condition above changes (a setuid or setgid regular file in the image,
  `systemd-homed`, a libacl consumer run as root on an attacker-controlled
  path, `infocmp` use, or `Archive::Tar` installed).
  Disposition: **Accepted** by the operator on 2026-12-12 (AUDIT-1.0.15
  correctives), conditional on those absences. Its set-id premise was found
  false and corrected under operator disposition (a) on 2026-12-18
  (AUDIT-1.0.18 R3-D2); the acceptance's set-id condition is met by the image
  evidence above.

## 4d. Python dependencies with an advisory and no fixed release

`pip-audit` runs over `backend/requirements.txt` in CI without ignores, and
this section never adds one. A locked package with an advisory and no fixed
release is handled like this:

1. If DownloadPulse does not need the package, or only as an optional
   accelerator of a bundled component that has a supported fallback, the
   package leaves `requirements.in` and every generated lock (server and the
   three desktop locks) by the normal regeneration (§5 and each desktop
   lock's header). The removal is then proven against the component's own
   import order, at runtime.
2. Otherwise the advisory is recorded here with: its ID (and aliases), the
   package and locked version, the affected function, its reachability in
   DownloadPulse and the conditions that limit it, the evidence level, the
   operator's risk decision (who, when, and on what terms; *pending operator*
   until one is given), and its reevaluation and exit criterion (a fixed
   release, or a named date or event). Recording it changes nothing in the
   gate: `pip-audit` keeps failing and the release stays held until a fixed
   version is locked or the package is removed. The only exception is a
   per-ID ignore for that one advisory, which the operator approves
   specifically, in the same change that adds it to the CI command, with
   this record cited. There is no blanket suppression.

**orjson (PYSEC-2026-4403, -4405, -4406; no fixed release):** removed under
rule 1 in 1.0.15. It was in the closure only as the bundled SABnzbd's
optional faster encoder (`sabnzbd/api.py`: orjson, then ujson, then
`json`), and no DownloadPulse code imports it. Without it SABnzbd encodes
its API answers with `ujson`, which is locked. DownloadPulse's Usenet client
reads those answers unchanged: version, add, queue, history and config were
checked against the bundled service with and without orjson.
Removal approved by the operator on 2026-12-12 as the remedy for AUDIT-1.0.15
R3-1. Releases up to and including 1.0.14 still ship orjson 3.11.9 and remain
affected until replaced. The built image and desktop artifacts of the first
release without it are confirmed by release qualification (Container Security
on both architectures, Desktop Artifacts).

## 5. Python dependency lock and hash refresh procedure

`backend/requirements.txt` is generated from `backend/requirements.in` with
hashes for every resolved package (direct and transitive) via `pip-tools`:

```bash
cd backend
python -m piptools compile \
  --generate-hashes \
  --strip-extras \
  --output-file=requirements.txt \
  requirements.in
```

Run this with `requirements.txt` already present at the output path so
`pip-compile` reuses currently-pinned versions and only changes a version
when `requirements.in` (or a transitive constraint) forces it — an
opportunistic version bump is not an expected side effect of a hash refresh.

The Docker build installs with hash enforcement:

```dockerfile
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
```

`--require-hashes` makes `pip` refuse to install anything — including a
transitive dependency — whose downloaded artifact does not match one of the
recorded hashes. Every package in `requirements.txt` must carry at least one
`--hash=sha256:...` entry, or the install fails closed rather than silently
accepting an unverified artifact.

**Refresh procedure:** regenerate `requirements.txt` (above) whenever
`requirements.in` changes, or periodically to pick up transitive security
fixes; either way this is a normal source change that produces a new
source SHA (a new candidate) and must clear qualification (§1) before
promotion, exactly like any other change.

`requirements-dev.txt` and `requirements-qa.txt` are not hash-pinned by this
policy — they are development/CI-only inputs, never installed into the
shipped runtime image. If they are hash-pinned in the future, do so
consistently and update every CI install command in the same change; a
half-hashed include graph (some files hash-pinned, others not, feeding into
each other) is worse than none.

## 6. Any build-input refresh requires requalification

To make the invariant explicit and non-optional: refreshing **any** of the
following is a new source commit and therefore a new candidate, full stop —

- the pinned base image digest (§3);
- the Debian package set actually installed (indirectly, via a base refresh
  or an `apt-get install` package-list change);
- `backend/requirements.in` / the regenerated hash-pinned
  `backend/requirements.txt` (§5);
- the Dockerfile's own build steps.

None of these may be promoted to a mutable tag (`latest`, a `v*` release
tag) without independently clearing `Tests`, `CodeQL`, `Browser Runtime`,
`Container Security`, and `Candidate Runtime Qualification` on the exact
resulting digest, per the existing `release-promotion.yml` gate.

## 7. Release secrets, the Flatpak repository key and its publication

AUDIT-1.0.12 R3-2 and R3-3. This section owns where the desktop release secrets live, who can read
them, how the Flatpak repository key is kept, rotated and revoked, and what Flatpak Publish checks
before it signs anything.

### 7a. The secrets live in environments, not in the repository

| Secret | GitHub environment | Deployment rule (the only refs whose jobs can read it) | The one job that references it |
|---|---|---|---|
| `FLATPAK_GPG_PRIVATE_KEY` (the repository signing key) | `flatpak-publish` | tags `v*`; branch `main` | `flatpak-publish.yml` `publish` |
| `FLATPAK_DEPLOY_SSH_KEY` (rrsync write access to the served folder on both servers) | `flatpak-publish` | as above | as above |

- A Flatpak publication runs on a `release: published` event (its ref is the release tag) or by hand
  from `main`; Desktop Artifacts' approved commit is pushed to a release branch. No other ref needs
  these secrets, so a workflow on any other branch (a pushed branch rewriting its own workflow file)
  gets nothing.
- An environment secret is only a restriction once the repository-wide secret of the same name is
  **deleted**: a job with an environment still sees repository secrets. The settings steps are in the
  1.0.12 X2 operator packet. Until they are done, the workflows still work with the repository secrets.
- A tag `v*` passes the `flatpak-publish` rule, so creating `v*` tags is restricted to the maintainer
  by a tag ruleset (same packet). The rule closes "any branch"; it does not close a compromised
  maintainer account, which remains the residual (R3-2, L).
- No other workflow may name the Flatpak secrets (`tests/test_flatpak_publish_contract.py`).
- a commit or summary signed by a **new signing subkey** of the same primary is **rejected** by a client
  holding the old export ("Can't check signature: public key not found"); it is accepted only after the
  client imports the new export (primary + subkey binding);
- a commit signed by a subkey **while it was valid** is rejected once that subkey has **expired** in the
  client's keyring ("BAD signature ... Key expired"): an expiry date reaches users only through a key
  import, so an expiring key stops every update for users who did not re-import before it;
- a commit carrying **two signatures** (primary and subkey) is accepted by both old and new keyrings.

So moving CI to an expiring signing subkey is **not** transparent to existing users today.

**Rotation (operator procedure; choose one).**
- **(A) Now: online primary, narrowed.** Keep the current key, readable only through `flatpak-publish`
  (§7a), with the offline backup and revocation certificate made and checked. No user impact.
- **(B) Offline primary, CI subkey, with a one-time user step.**
  1. On an offline machine with the backup: `gpg --quick-add-key 2D31A7BD46F6CB6E55B12597F4285BF6B1FE4E5A ed25519 sign <expiry>`
     (a long expiry, e.g. 5y; extending it later reaches users only by another import).
  2. Export the public key with the subkey (`gpg --export 2D31A7BD…`) and commit it as
     `downloadpulse-flatpak.gpg`; `publish-repo.sh` and `verify-repo.sh` then need the signing check
     changed to accept the subkey of that primary (a code change, reviewed as such). The served
     `.flatpakrepo`/`.flatpakref` and the site pick it up on the next publication.
  3. Transition: CI signs with **both** the primary and the subkey (`--gpg-sign` twice), so every
     client keeps verifying, while the release notes and the site ask users to run
     `flatpak remote-modify --gpg-import=downloadpulse-flatpak.gpg downloadpulse` (with `--user` for a
     per-user remote) once.
  4. Cutover, announced in advance: replace the environment secret with the subkey alone
     (`gpg --armor --export-secret-subkeys <subkey fingerprint>!`, so the primary's secret part is a stub);
     keep the primary offline. Users who did not import must then import or re-add the remote before
     they receive updates; the Flatpak bundle on the release page stays available.
  5. Renew the subkey's expiry (offline) well before it lapses, and ship the new export the same way.
- **(C) Transparent rotation, later.** When a flatpak release supports repository-published key updates
  (flatpak PR #6798's `xa.gpg-keys-url`: new subkeys of an already trusted primary are imported
  automatically) and it is the version users run, do (B) without the user step.

Recommendation: (A) now; (C) when flatpak ships it; (B) only if the operator accepts a user-visible step.

**Revocation (key compromise).** Clients do not fetch revocations, so revoking only protects people who
re-add the remote. Steps: remove the secret from the environment; stop publishing; generate a new key
offline; publish the new public key (repository, `.flatpakrepo`/`.flatpakref`, site, release notes)
and the revocation certificate; every user runs `flatpak remote-modify --gpg-import=<new key> downloadpulse`
or removes and re-adds the remote. Until they do, their flatpak still trusts the old key: a compromise
is a user-visible recovery, which is why the key is readable only through `flatpak-publish`.

### 7c. What Flatpak Publish checks (R3-3)

- The served folder copied from the primary server is not trusted. `packaging/desktop/flatpak/verify-repo.sh`
  checks it against the committed public key alone, **before** the signing key is on the runner: only
  the expected files (no symlinks), an archive repository whose config has only the keys our tools write
  (a `flatpak.*` key would become summary metadata such as `redirect-url`), exactly the app ref and the
  two appstream refs, a summary and summary index signed by the key and agreeing with the refs, every
  retained commit signed by the key, and the repository marker in the newest app commit (older retained ones may predate it). A failure stops the
  run with nothing signed or uploaded.
- An empty folder passes only with the dispatch input `bootstrap` (a first publication).
- After `publish-repo.sh` signs, the private key is deleted and the result is verified again, with the
  new commit expected, before anything is uploaded.
- The primary is uploaded first (required), then the standby. The served check of `downloadpulse.net`
  still runs if the standby upload failed, and then the run **fails**: a stale failover mirror is never
  green.
- **Re-syncing the standby** after such a failure, without publishing again (a re-run would add a second
  commit of the same version): with the deploy key, copy the primary down (`rsync -a dpflatpak@<primary>: site/`),
  run `verify-repo.sh site`, then the workflow's two upload passes to the standby (objects first with
  `--ignore-existing` and the refs, summary and config excluded, then `--delay-updates --delete-after`).

## 8. Desktop artifacts

AUDIT-1.0.12 R3-D3. The desktop installers (Windows EXE, macOS DMG, Linux Flatpak) are release
artifacts with their own supply chain beside the image's (§1–§6).

- **Where they are built.** `desktop-artifacts.yml`: Windows and Linux on GitHub-hosted runners, macOS
  on the self-hosted Mac (no secret reaches it). Each platform builds and smoke-tests its own installer.
- **The self-hosted Mac.** `packaging/ci-runner/macos/` has its protection: a root supervisor that starts the runner
  for one job at a time, in a home made for that job, only after the runner account was cleaned and verified, and
  keeps it offline otherwise; and
  an admission check that ends the runner before a job's first step unless GitHub's own record names this repository,
  `desktop-artifacts.yml`, a push or a manual run, and a release branch. It is in effect only once an administrator has installed it there
  (its README, Activation); the release record says whether that was done. Its limits are listed there.
- **Residual risk: a copied runner registration.**
  - *Known, from the runner's source (2.338.2), the Mac's file modes and this workflow:* the registration is three files; they
    are the runner's whole identity, and the runner ties them to no machine; the account that runs the jobs can read
    them; nothing the handover checks, GitHub's record of the artifact included, shows which machine made a macOS build,
    and the published artifact is then attested as this workflow's.
  - *Inferred, not tried:* that GitHub would accept a copy from another machine while the Mac is offline and give it a
    release's job. GitHub's side of this is not published. No copy is known to have been taken.
  - *Held against it:* a job of any other branch or workflow is ended before its first step, unless the job debugger below holds it; installers are published only for the commit named
    below; the registration is renewed when the protection is installed and after any suspicion; before a macOS
    installer is published, the Mac's own record of the job is compared with GitHub's (its README). This finds a false
    build, it does not prevent one. Registrations for a single job would; the project does not use them, for what they
    would need for every build.
  - *Disposition:* **accepted** by the operator on 2026-12-25 as a standing limit, not for one release. It is decided again
    when a premise changes: a second person or a token with write access is found, outside contributors' runs need no approval,
    the supervisor or the home made for each job is gone, or a job that is no release's was admitted. Then the runner is
    kept offline until the cause is known, before it is registered again.
- **Residual risk: GitHub's job debugger.** A job can be started again with `enable_debugger` (GitHub's REST API). The runner
  (2.338.2) then waits for a debugger before the admission check and runs its commands; it has no setting against that.
  It takes write access to Actions. Asked for once on this runner (2026-12-25), GitHub accepted the request and did not enable
  the debugger. The repository has one collaborator and a read-only workflow token; which personal tokens and
  applications of theirs could ask is not known. *Disposition:* **accepted** by the operator on 2026-12-25 (Low), as a standing
  limit. Decided again when a debugger is seen to work here, or who may write, the runner's abilities or how it is trusted change.
- **One platform's build cannot stand in for another's.** Any job of a run may add an artifact to it or replace one of the same
  name, and until 1.0.20.1 the handover took builds by name, so code in one build could have changed the others'
  installers (no such case is known). Now each build is a job of its own; the handover and the attestation take each archive by the id and
  SHA-256 its own job hands over, and refuse a missing, replaced or additional file (`packaging/desktop/handover.py`,
  `test_desktop_handover.py`). No build can replace the inputs all jobs share: only the job that makes them may save a
  cache in this workflow (`cache-mode`, which GitHub enforces with the job's cache token). *What remains:* a build that is itself hostile can falsify its own platform's installer, and any
  job can make the handover fail. A hostile job of another workflow on the same branch could still replace that cache;
  handing the inputs over by artifact id and digest would end that.
- **Publication is per commit and explicit.** Only the commit the repository variable
  `DESKTOP_INSTALLERS_UPLOAD_SHA` names in full hands its installers and their corresponding source to
  the handover; every other run publishes nothing.
- **Build provenance** (AUDIT-1.0.9 R3-4). Every published set gets a signed SLSA build provenance
  attestation naming `desktop-artifacts.yml`, the commit and the run, by a hosted job that holds the only
  `id-token`/`attestations` write. Flatpak Publish verifies it (`gh attestation verify --signer-workflow
  … --source-digest <tag commit>`) and the asset's GitHub digest before it imports a bundle.
- **Python.** The desktop runtime locks (`packaging/desktop/{windows,macos,linux}/requirements.txt`) are
  fully hashed and installed `--require-hashes`; their shared pins equal `backend/requirements.txt`
  (tests). The test runner installs beside the layout, never inside it, from its own hash lock
  (`packaging/desktop/test-runner-requirements.txt`, AUDIT-1.0.9 R3-2). Dependabot covers the
  desktop-only packages (`.github/dependabot.yml`).
- **Bundled upstream binaries** (7-Zip, UnRAR, the Python runtime, Neutralino, aria2, FFmpeg, rsync,
  …): every download is pinned by SHA-256 or by a signed upstream source; the inventory, with each
  component's source, pin and advisory watch, is `docs/DESKTOP_BUNDLED_BINARIES.md`. A pin change is a
  new candidate and requalifies the desktop, as §6 requires for the image.
- **Signing.** Windows: unsigned (SignPath Foundation declined the project on 2026-12-08; no paid
  certificate). macOS: ad hoc signature in CI; notarization needs operator credentials and is
  never run by the scripts. Linux: the Flatpak repository's GPG key (§7b); the bundle on the release page
  is covered by the provenance attestation and `SHA256SUMS`.
- **Known limit.** No automated advisory gate scans the desktop installers (the image has Container
  Security's Trivy gate). The watch in `docs/DESKTOP_BUNDLED_BINARIES.md` is manual, at every release
  preparation and monthly. An automated check (for example a filesystem/SBOM scan of the assembled
  layouts) is a backlog item (AUDIT-1.0.12 R3-1 option c). §4c's 7-Zip record covers the image only; the
  desktop's 7-Zip is tracked in the inventory.
