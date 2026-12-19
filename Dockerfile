# aria2 is DownloadPulse's own qualified package artifact (docs/SUPPLY_CHAIN_POLICY.md
# section 4a): Debian's aria2 1.37.0+debian-3 rebuilt by packaging/aria2/ with
# the CONNECT exact-read patch and BitTorrent compiled out, built once per
# architecture by the aria2 Package workflow and consumed here by its immutable
# multi-arch manifest DIGEST (tag 1.37.0-debian-3-dp2 is only a human alias).
# This build never compiles aria2; only the two packages, their version and the
# one feature verifier are taken from it.
FROM ghcr.io/xipher-zero/downloadpulse-aria2@sha256:e9c4020d9e62cd71435684565f859a3e631b319ef693caf44a010976ffb6dee7 AS aria2-packages

# FFmpeg is likewise DownloadPulse's own qualified package artifact (section 4b):
# Debian's ffmpeg 7:7.1.6-0+deb13u1 source rebuilt by packaging/ffmpeg/ for
# local stream copy only (file/pipe protocols, no encoder, device, network
# protocol or external library), consumed by its multi-arch manifest DIGEST
# (tag 7.1.6-0-deb13u1-dp1 is only a human alias). This build never compiles it.
FROM ghcr.io/xipher-zero/downloadpulse-ffmpeg@sha256:d1dac889e1003b3ae0f46ac56cbcb21134151d3ab36659c73ce0c3c034e8acf6 AS ffmpeg-packages

FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app

ARG APP_VERSION=unknown
ARG VCS_REF=unknown
LABEL org.opencontainers.image.title="DownloadPulse: Universal Transfer Manager"
LABEL org.opencontainers.image.version="${APP_VERSION}"
LABEL org.opencontainers.image.description="Universal transfer orchestration for debrid services and Usenet plus direct network and media sources with managed download engines"
LABEL org.opencontainers.image.source="https://github.com/Xipher-Zero/downloadpulse"
LABEL org.opencontainers.image.revision="${VCS_REF}"
LABEL org.opencontainers.image.licenses="GPL-2.0-or-later"

# System deps + gosu (for PUID/PGID user-switching).
# Debian's RAR codec is in non-free and plugs into the 7zip `7z` binary.
# zstd is the exact outer decoder for .tar.zst/.tzst composite archives.
# rsync is the rsync executor's native client (rsync daemon and rsync over SSH;
# the SSH transport is DownloadPulse's own channel, so no OpenSSH client ships).
# ffmpeg (ffmpeg, ffprobe) is the Media Downloads executor's one local lossless
# finalizer: stream copy into the planned container (Matroska included), never
# a re-encode, never a network input (its yt-dlp, yt-dlp-ejs and deno come from
# the hashed Python lock below; nothing is fetched or updated at run time).
# The slim base excludes most /usr/share/doc content, so explicitly re-include
# the 7zip-rar notices needed to ship its licensing terms with the image. The
# zz- prefix ensures these last-match-wins dpkg rules sort after the base image's
# docker filter configuration.
#
# Leveling remediation (DEP-001): the base image is pinned by
# verified multiarch manifest digest (see docs/SUPPLY_CHAIN_POLICY.md), so the
# base filesystem candidate is fixed at build time -- a blanket `apt-get
# upgrade` is deliberately NOT run here. Security freshness for the apt layer
# comes from deliberate base/package-pin refresh followed by full
# requalification of the resulting new image digest, not from silently
# floating package versions inside an otherwise-pinned build.
#
# Post-push exact-SHA Container Security qualification (docs/
# SUPPLY_CHAIN_POLICY.md section 4) found the pinned base digest above
# already carries fixable HIGH/CRITICAL CVEs in base-layer packages this
# Dockerfile never explicitly installs: gzip CVE-2026-41992, libpcre2-8-0
# CVE-2026-86145/CVE-2026-89161, libsqlite3-0 CVE-2026-11822/CVE-2026-11824,
# perl-base CVE-2026-13221/CVE-2026-42496/CVE-2026-8376/CVE-2026-42497/
# CVE-2026-48962/CVE-2026-57432/CVE-2026-57433, and the OpenSSL family
# (openssl, libssl3t64, openssl-provider-legacy) CVE-2026-75804/
# CVE-2026-84782, fixed by Trixie security update 3.5.7-1~deb13u3; apt and
# libapt-pkg7.0 CVE-2026-109518 (3.0.4), zlib1g CVE-2026-85091
# (1:1.3.dfsg+really1.3.1-1+deb13u1), and glibc (libc6, libc-bin)
# CVE-2026-136270, fixed by 2.41-12+deb13u6 (found on 1d49860); and
# shadow-utils (login.defs, passwd) CVE-2026-150246, fixed by
# 1:4.17.5-0+deb13u1 (found by the scheduled scan of the 1.0.16 image,
# run 49758686316).
# Re-querying the registry confirmed no newer manifest-list digest is
# published for this tag yet, so this is a deliberate, NAMED, --only-upgrade
# of exactly those fourteen packages to whatever the current apt snapshot serves
# -- not a blanket upgrade of the whole base layer, and not a version pin
# (Debian's repository is a moving target regardless; see policy section 2).
# If a future base-digest refresh already carries these fixes, this line
# becomes a no-op and should be dropped in that same change rather than
# carried forward indefinitely.
#
# aria2 and libaria2-0 are the qualified packages of the aria2-packages stage,
# installed in this same apt transaction so their ordinary runtime dependencies
# resolve from the Debian archive exactly as the archive package's would. The
# artifact's own verifier then checks the installed packages' exact version and
# compiled feature set (no BitTorrent; HTTPS, SFTP, Metalink), and stays in the
# image so image qualification runs the same check. The ffmpeg package of the
# ffmpeg-packages stage is installed and verified the same way (exact version,
# recorded Debian source, file/pipe protocols only, no encoder, LGPL, libc/libm).
ARG ARIA2_PACKAGE_VERSION=1.37.0+debian-3+dp2
ARG FFMPEG_PACKAGE_VERSION=7:7.1.6-0+deb13u1+dp1
COPY --from=aria2-packages /packages/ /tmp/aria2/
COPY --from=aria2-packages /VERSION /verify-features.sh /usr/share/downloadpulse/aria2/
COPY --from=ffmpeg-packages /packages/ /tmp/ffmpeg/
COPY --from=ffmpeg-packages /VERSION /verify-features.sh /usr/share/downloadpulse/ffmpeg/
RUN printf '%s\n' \
      'path-include=/usr/share/doc/7zip-rar/copyright' \
      'path-include=/usr/share/doc/unrar/copyright' \
      'path-include=/usr/share/doc/7zip-rar/unRarLicense.txt' \
      > /etc/dpkg/dpkg.cfg.d/zz-downloadpulse-license-notices && \
    sed -ri 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources && \
    apt-get update && \
    apt-get install -y --no-install-recommends --only-upgrade \
    gzip \
    libpcre2-8-0 \
    libsqlite3-0 \
    perl-base \
    openssl \
    libssl3t64 \
    openssl-provider-legacy \
    apt \
    libapt-pkg7.0 \
    zlib1g \
    libc6 \
    libc-bin \
    login.defs \
    passwd && \
    apt-get install -y --no-install-recommends \
    /tmp/aria2/aria2_*.deb \
    /tmp/aria2/libaria2-0_*.deb \
    /tmp/ffmpeg/ffmpeg_*.deb \
    rsync \
    curl \
    gosu \
    zstd \
    par2 \
    unrar \
    7zip \
    7zip-rar && \
    test "$(cat /usr/share/downloadpulse/aria2/VERSION)" = "${ARIA2_PACKAGE_VERSION}" && \
    bash /usr/share/downloadpulse/aria2/verify-features.sh "${ARIA2_PACKAGE_VERSION}" && \
    test "$(cat /usr/share/downloadpulse/ffmpeg/VERSION)" = "${FFMPEG_PACKAGE_VERSION}" && \
    bash /usr/share/downloadpulse/ffmpeg/verify-features.sh "${FFMPEG_PACKAGE_VERSION}" && \
    rm -rf /var/lib/apt/lists/* /tmp/aria2 /tmp/ffmpeg

# Python deps. DP 1.0.12 leveling remediation (DEP-001): requirements.txt is
# hash-pinned (pip-compile --generate-hashes); --require-hashes makes pip
# refuse to install anything whose downloaded artifact does not match one of
# the recorded hashes for every package in the closure, including transitive
# dependencies.
#
# This is the ONE Python install transaction in the image. The bundled Usenet
# acquisition service runs on this same interpreter, so its runtime closure is
# part of this lock (see the Usenet section of requirements.in) rather than a
# second install: a second transaction would escape --require-hashes and would
# be free to replace packages this one already selected.
COPY backend/requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

# `par2` performs the posting's verification/repair. `unrar` is present only
# because the service refuses to start acquiring without it ("Essential modules
# are missing"); it is never invoked for DownloadPulse work, which is always
# submitted repair-only and runs with the service's own unpackers disabled --
# DownloadPulse owns archive extraction.
# The Usenet acquisition service (SABnzbd) is bundled as a DownloadPulse-private
# component: it binds loopback only, its port is never published, and its web
# application is never exposed or proxied. Operators configure Usenet, never
# this service. The version is pinned and its checksum verified.
# 5.1.3 is the version characterized and qualified for this release; the
# checksum is verified before anything is unpacked. Only the source tree is
# unpacked here -- its Python dependencies were already installed, hashed, by
# the single locked transaction above, so this step installs nothing.
ARG USENET_SERVICE_VERSION=5.1.3
ARG USENET_SERVICE_SHA256=12a01e30ce166297a375ffc3a761f98bf7d93260e040391497f643f8a3525fed
RUN set -eux; \
    curl -fsSL -o /tmp/usenet-service.tar.gz \
      "https://github.com/sabnzbd/sabnzbd/releases/download/${USENET_SERVICE_VERSION}/SABnzbd-${USENET_SERVICE_VERSION}-src.tar.gz"; \
    echo "${USENET_SERVICE_SHA256}  /tmp/usenet-service.tar.gz" | sha256sum -c -; \
    mkdir -p /app/usenet; \
    tar -xzf /tmp/usenet-service.tar.gz --strip-components=1 -C /app/usenet; \
    rm -f /tmp/usenet-service.tar.gz; \
    test -f /app/usenet/SABnzbd.py; \
    python -c "import sabctools, cheroot, cherrypy, feedparser, configobj, apprise, guessit, puremagic, portend, rarfile"

# App
COPY backend/ /app/
COPY frontend/ /app/frontend/
# The host icons, unpacked by their one owner (packaging/host_icons.py; the
# desktop application unpacks them the same way); the parts are not shipped.
COPY packaging/host_icons.py /tmp/host_icons.py
RUN python /tmp/host_icons.py /app/frontend/host-icons.parts /app/frontend/static/icons/hosts \
    && rm -rf /app/frontend/host-icons.parts /tmp/host_icons.py
COPY CHANGELOG.md /app/CHANGELOG.md
COPY VERSION /app/VERSION
COPY LICENSE NOTICE SOURCE_OFFER.md /app/
COPY licenses/ /app/licenses/
COPY docs/DEPENDENCY_LICENSES.md /app/docs/DEPENDENCY_LICENSES.md

# Entrypoint (handles PUID/PGID + chown)
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Directories - owned by 99:100 by default
# Override at runtime via PUID / PGID environment variables
# Only the runtime state is the runtime account's: the database, backups and
# the Usenet service's own state (/app/data), the configuration (/app/config)
# and downloads. The application, its frontend, the bundled Usenet service and
# the license files stay root-owned as they were copied and installed, so the
# account that runs them can never change them.
#
# Then no regular file keeps a setuid or setgid bit (AUDIT-1.0.18 R3-D2
# set-id corrective; docs/SUPPLY_CHAIN_POLICY.md §4c). Debian's packages install
# setuid-root mount, umount, su, newgrp, chfn, chsh, gpasswd and passwd and setgid
# chage, expiry and unix_chkpwd. Nothing in the image needs them: the entrypoint's
# privileged phase already runs as root and drops privilege with gosu, and nothing
# DownloadPulse runs afterwards gains privilege. This is the final filesystem
# operation of the image: no later RUN or COPY installs or copies a file. Only the
# two mode bits are cleared -- every executable bit, owner, group and directory mode
# (a directory's setgid included) stays as installed -- and the build fails if any
# set-id regular file remains on the image root filesystem.
RUN mkdir -p /app/data /app/data/usenet /app/config /download && \
    chown -R 99:100 /app/data /app/config /download && \
    find / -xdev -type f -perm /6000 -exec chmod ug-s {} + && \
    test -z "$(find / -xdev -type f -perm /6000 -print -quit)"

# The exact source revision this image was built from, read by the running
# application's build identity (core.version.read_build_revision).
ENV DOWNLOADPULSE_BUILD_REVISION=${VCS_REF}

# glibc keeps one malloc arena per thread that ever allocated, for good: two
# bound the server's memory over a long uptime. SABnzbd inherits it; processes
# started through executors.process_ownership are given the same; aria2 keeps
# its own stricter 1 (executors.aria2.runtime).
ENV MALLOC_ARENA_MAX=2

EXPOSE 8095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD curl -f http://localhost:8095/api/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8095", "--workers", "1"]
