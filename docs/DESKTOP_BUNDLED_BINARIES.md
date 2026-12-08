# Desktop bundled upstream binaries: inventory and advisory watch

AUDIT-1.0.12 R3-D2. Dependabot covers the desktop's Python locks (`.github/dependabot.yml`), but no
Dependabot ecosystem covers the native programs and runtimes the installers carry. This is their
tracked inventory: what each one is, where it comes from, where its pin lives, and how its advisories
are watched. Licences, notices and corresponding source: `docs/DEPENDENCY_LICENSES.md`, "Desktop native
components". Policy: `docs/SUPPLY_CHAIN_POLICY.md` §8.

**How it is kept.** A change to a pin below changes this file in the same commit (the pin's file is
named in "Pin"). At every release preparation, and at least monthly, the maintainer checks each row's
"Advisory watch" source and records any open advisory against a shipped version here, under "Open
advisories", with its disposition (§9 of *Boundary and Security Audits*: shipped and fixable is fixed or
carried with an exit condition). A fixable HIGH or CRITICAL advisory in a component that a default
desktop configuration reaches blocks the next desktop release until it is fixed or the operator
records the carry.

The "SHA-256" column is the pinned download's digest where the build downloads one file; for components
built from source it names the pin's location (several files each).

| Component | Version | Platforms | Source | SHA-256 / pin | Advisory watch |
|---|---|---|---|---|---|
| 7-Zip (`7z.exe`, `7z.dll`, `7za.exe`; `7zz`) | **26.06** (see note 1) | all | GitHub release `ip7z/7zip`, official binaries, unmodified | `packaging/windows-tools/official.sha256` (x64 installer, extra), `packaging/macos-tools/official.sha256` (macOS, source), `packaging/desktop/flatpak/net.downloadpulse.desktop.yml` (Linux) | GitHub releases of `ip7z/7zip` (watch: Releases); NVD/CVE search "7-Zip"; `docs/SUPPLY_CHAIN_POLICY.md` §4c for CVE-2026-14266 |
| UnRAR | 7.23 | all | RARLAB (`rarlab.com`): `unrarw64.exe` (Windows); `unrar` from the RAR 7.23 packages (macOS arm64, Linux x64) | Windows `89276cb1155b70ce8a1678311b78ce72485c9bebe7127882358da7ed48b85a9c`; macOS `68b393c000758d477fde43c955ff7542f12f76f3f5e87cdda923152fc791bd4d`; Linux `759b4b6aa0d9f77131882162951193f3a0e54bf60e1d8dc4255aa308accab588` | rarlab.com "What's new"; NVD/CVE search "UnRAR"/"WinRAR" (RARLAB publishes no advisories feed, no versioned Windows URL: a new release needs a new pin) |
| CPython runtime (python-build-standalone, `install_only_stripped`) | 3.12.14, build 20260901 | all | GitHub release `astral-sh/python-build-standalone` | `packaging/desktop/assemble.py` `RUNTIMES`: Windows `7c45c9622400d578709a9b2cddbe8124cc21d382409d9f13406d706d28e31b14`, macOS arm64 `81a359f1cfadd4da11766534c5913791cea55f26e1bb902cacd2a531bb1e4b2b`, Linux x64 `72748da13197c1fb161e3afeef20a6a385ff24f2165e6e2758e47008e7faba4c` | python.org security announcements (`security-announce` list) for CPython 3.12; python-build-standalone releases (they also carry OpenSSL, SQLite, XZ, libffi, expat, zlib, Tcl/Tk: watch those through the release notes) |
| Neutralino shell | v6.10.0 (commit `4361b63eb1157fc7dedb29b92815a08ec0002767`) plus DownloadPulse's patches | all | GitHub `neutralinojs/neutralinojs`, built from the tag on Windows/macOS/Flatpak; the release binary in the Linux layout before the Flatpak replaces it | release archive `e633f480737f229f582d8ec6165a52d789340950aef062560702122389f08329` (`assemble.py` `NEUTRALINO`); tag commit and patch digests in `packaging/desktop/neutralino/` and the Flatpak manifest | GitHub releases and security advisories of `neutralinojs/neutralinojs`; Microsoft WebView2 / WebKitGTK advisories for the web views it embeds |
| aria2 | 1.37.0 (Debian's source, DownloadPulse's patch, BitTorrent compiled out) | all | Debian trixie source package, built by the desktop recipes; the image uses `ghcr.io/xipher-zero/downloadpulse-aria2` (`docs/SUPPLY_CHAIN_POLICY.md` §4a) | Debian source from the digest-pinned base's signed archive (`packaging/macos-tools/prepare-sources.sh`, `packaging/windows-tools/`, Flatpak manifest) | Debian security tracker, source package `aria2`; GitHub `aria2/aria2` |
| OpenSSL, libssh2, c-ares (built into aria2) | 3.5.10, 1.11.1, 1.34.9 | all | Debian trixie source packages (as aria2) | as aria2 | Debian security tracker: `openssl`, `libssh2`, `c-ares`; openssl.org/news/vulnerabilities |
| FFmpeg / ffprobe (stream-copy capability set) | 7.1.6 | all | Debian trixie source package, DownloadPulse's configuration (`packaging/ffmpeg/`) | as aria2 (`packaging/ffmpeg/build-macos.sh`, Windows and Flatpak recipes) | Debian security tracker: `ffmpeg`; ffmpeg.org security page |
| par2cmdline (par2cmdline-turbo on Windows) | 0.8.1 (turbo 1.5.0) | all | Debian trixie source package; Windows: GitHub `animetosho/par2cmdline-turbo` tag v1.5.0 | Windows source `38ae0b5158c496c5fe60dfdfdc05ea18516a2efa9c3ea0dc2cd477df498937a3`; others as aria2 | Debian security tracker: `par2cmdline`; GitHub releases of `animetosho/par2cmdline-turbo` |
| zstd | 1.5.7 | all | Debian trixie source package `libzstd` | as aria2 | Debian security tracker: `libzstd` |
| rsync | 3.5.2 | all | samba.org source; Windows: built in MSYS2 from its PKGBUILD (`packaging/rsync/`) | source `a10d591825251e070f74c98df3daad195def4ed81b4a2de16169026aea33f6c8` (`packaging/macos-tools/official.sha256`); Windows recipe pins in `packaging/rsync/official.sha256` | rsync.samba.org security page; Debian security tracker: `rsync` |
| MSYS2 runtime and libraries beside `rsync.exe` (`msys-2.0.dll`, libiconv, libintl, libidn2, libunistring, liblz4, libxxhash, libzstd, popt, libopenssl) | as the pinned MSYS2 base provides | Windows | MSYS2 packages, from the pinned base in `packaging/rsync/official.sha256` | `packaging/rsync/official.sha256` | MSYS2 package pages / news (packages.msys2.org); Cygwin announcements |
| SABnzbd (the Usenet service, shipped as source) | 5.1.3 (patched on macOS) | all | GitHub release `sabnzbd/sabnzbd`, `SABnzbd-5.1.3-src.tar.gz` | `12a01e30ce166297a375ffc3a761f98bf7d93260e040391497f643f8a3525fed` (`Dockerfile` `USENET_SERVICE_SHA256`; the desktop assembler uses the same) | GitHub releases and security advisories of `sabnzbd/sabnzbd`; its Python closure is in the hashed locks (Dependabot ignores it: it moves with SABnzbd) |
| sabctools | 9.6.3 (Windows: DownloadPulse's patch) | all | PyPI sdist/wheels | hashed in the desktop locks | PyPI / GitHub `sabnzbd/sabctools`; GitHub dependency-graph alerts |
| NSIS installer stub | 3.11 | Windows | SourceForge `nsis` | `c7d27f780ddb6cffb4730138cd1591e841f4b7edb155856901cdf5f214394fa1` (`packaging/desktop/windows/official.sha256`) | NSIS news / SourceForge release notes; NVD/CVE search "NSIS" |
| Microsoft Visual C++ x64 Redistributable | 14.51 or newer, fetched at build time | Windows | `https://aka.ms/vc14/vc_redist.x64.exe` | not pinned by digest: Microsoft's valid Authenticode signature is required and the version and SHA-256 are recorded in each build's `PREREQUISITES.txt` | Microsoft Security Response Center (Visual C++ redistributable advisories); each build takes Microsoft's current file |
| Microsoft Edge WebView2 Evergreen Bootstrapper | fetched at build time | Windows | `https://go.microsoft.com/fwlink/p/?LinkId=2124703` | as the VC++ redistributable (signature required, digest recorded) | Microsoft Edge security release notes (the runtime it installs updates itself) |

The Flatpak's runtime (GNOME 49 from Flathub) is not bundled: Flathub ships and updates it.

**Note 1, 7-Zip.** The X1 workstream of 1.0.12 bumps the bundled 7-Zip from 25.01 to **26.06** on all
three platforms (the two `official.sha256` files, the Flatpak source and the corresponding source).
This inventory records the target version. Until X1's commit lands on the release branch, the pins in
the files named above still say 25.01, and 26.06's digests are the ones X1 commits. When X1 lands, this
row needs no change except the digests if they are wanted here.

## Open advisories

| Component | Advisory | Shipped version | Disposition |
|---|---|---|---|
| 7-Zip | CVE-2026-14266 | 25.01 at the audited 1.0.12 tree | Fixed upstream (26.02+); X1 bumps the desktop to 26.06. The image entry stays in `docs/SUPPLY_CHAIN_POLICY.md` §4c. |
