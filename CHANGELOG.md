# Changelog

## [1.0.20.1] — Security Hotfix

### Fixed

- **A download's file list is no wider than it needs to be.** The panel of files beside a download's name had an empty
  strip after the status. It now ends as close to the status as it starts before the file name, and its width stays
  the same while you scroll. The longest French status is no longer cut off, nor are the longest Italian and Brazilian
  Portuguese ones in a narrow window. The reason under a waiting status may be shortened sooner; point at it with the
  mouse to read all of it.

### Security

- **The desktop installers are built with stricter safeguards.** The Mac that builds the macOS app now runs only this
  project's own release builds, each in a workspace made for that build and removed after it. When a release is put
  together, each installer is accepted only from the build made for its own system. This is a precaution: no earlier
  installer is known to have been affected. Nothing changes in how you install or update.

## [1.0.20] — Clearer file lists, and website cookies only over an encrypted connection

**Two things to know before you update:**

- **Desktop app: update the browser extension to 1.0.18 or later.** Extensions 1.0.17 and earlier send website
  cookies to DownloadPulse unencrypted, and the desktop app no longer accepts them. A download from such an extension
  arrives without your sign-in on the website, or is refused if it brings cookies anyway, so one that needs the
  sign-in can fail. Extensions from 1.0.18 on send cookies encrypted, over a secured connection. Server
  installations are not affected.
- **Some files are now kept when you delete a download with its files.** This protects files an old download may
  share with another one. It can keep a file you did want to delete, and it does not cover every case: see below.

### Changed

- **A download's files open beside its name.** The list of files now opens as a small panel at the download's name,
  in Downloads and on the Dashboard, and no longer moves the rows below it. One list is open at a time.
- **A file's status explains itself.** Point at a file's status in that list to see the same explanation Details gives.
- **Languages are listed in one order:** English first, then by their English names.
- **Security:** the bundled Usenet service uses a newer version of its JSON component (ujson 6.0.0), which fixes a
  memory leak (CVE-2026-145573).
- **Files an old download may share are kept.** Before 1.0.19, DownloadPulse could lose the link between a download
  and a file it shared with another one. An old download that may have lost such a link now keeps files of the same
  name.
  - A User cannot delete such a file when the old download is another account's, even after the old download is
    removed. An Admin can delete it once the old download is removed.
  - Only the name is compared, so an unrelated file can be kept too, including one you download from now on.
  - You can still remove the download without deleting its files.

### Fixed

- **The keyboard keeps its place on the Dashboard.** When Download Activity refreshed, a selected button in its list
  lost keyboard focus. It now stays selected.

### Known limitations

- **A file shared before 1.0.19 can still be deleted in some cases.** The protection ends when the old download gets a
  file of its own. It can also end when the old download is linked to another file of the same name, when another of
  its sources is chosen instead, or when it is found to differ from one file and then fails. A file that was shared
  under another name is not recognized. If several people use your DownloadPulse, check before you delete files of
  downloads from before 1.0.19.

### Upgrading

- **Make a backup before you upgrade,** and save it (**Save Backup**) to a place outside DownloadPulse's data folder.
  Keep it private: it contains your accounts and settings.

## [1.0.19] — See each file in a download, and delete its files when you remove it

### Added

- **See the files of a download without leaving the list.** A download with several files can be
  opened in place, on Downloads and in Download Activity on the Dashboard. Each file shows its name,
  progress and status, and what it is waiting for.
- **Remove can delete the downloaded files too.** When you remove a download, you can tick **Also
  delete downloaded files**. The box is never ticked for you, and without it finished files stay in
  your folder as before.
  - DownloadPulse deletes only files it can confirm are the ones it downloaded. It keeps a file that
    has changed, and one that another download still uses or may be using. The message afterwards says
    how many files were deleted, kept or already gone.
  - A User can delete downloaded files only when no other account ever requested them. Where that is not
    certain, the box is not shown, and the download can still be removed without deleting its files. An
    Admin is not held to this, but files another download needs are kept for an Admin too.
- **A file's status explains itself.** In a download's details, point at a file's status to read what
  it means and what the file is waiting for.
- **An offer to switch on a premium service that works.** When the connection of a premium service that
  is switched off is verified, DownloadPulse asks whether to activate it.
- **Bulgarian.** DownloadPulse is now available in 20 languages. The Bulgarian translation was made and
  checked by AI; no native speaker has reviewed it yet.

### Changed

- **A busy server no longer uses up a file's retries.** While the server a file comes from answers
  only that it is getting too many requests or connections right now, the file waits and asks again
  automatically, at a limited pace and never sooner than the server allows. Any other failure is handled as before.
  - This waiting has no time limit. It also applies when Download Error Retries is 0. To end it, pause or
    remove the download.
- **A number and its unit stand together** in the middle of a number field, in every supported browser.

### Fixed

- **Another link to the same file can rescue it after its retries run out.** When one of a download's
  links is confirmed to be the same file only after that file has used up its automatic retries, the file
  now continues from that link, as long as the download itself has not ended.
- **A busy server no longer ends the check of a merged download.** A download shown as **Consolidated ·
  Match pending** is checked again later, instead of never, when the server was too busy to answer.

### Known limitations

- **Downloads that already failed stay as they are.** Updating does not restart a download that ran out
  of retries in an earlier version. Use **Retry** on it where that is offered.
- **A merged download can stay unverified.** If an earlier version lost track of which file it was merged
  with, 1.0.19 cannot restore that. If its file is later merged into another download, the automatic check
  stops until you use **Retry**.

### Upgrading

- **Make a backup before you upgrade.** Starting 1.0.18 or earlier on data that 1.0.19 has used is not
  supported. Make a backup and save it (**Save Backup**) to a place outside DownloadPulse's data folder.
  Keep it private: it contains your accounts and settings. To go back, set aside the data folder 1.0.19
  used, start the earlier version with a new, empty data folder, then add the saved backup (**Add
  Backup**) and restore it. Backups made with 1.0.18 restore in 1.0.19.

## [1.0.18] — A mirror joins a download only when its content matches

### Changed

- **A link from a premium service joins a download already in your list only after a content
  check.** Debrid-Link, Real-Debrid, AllDebrid and Premiumize links no longer join an existing
  download just because their file name and size match it. DownloadPulse first checks that the
  content is the same, as it does for ordinary links, so two different files that share a name
  and size stay two downloads.
  - This withdraws the 1.0.17 change "A mirror of a file already in your list joins it sooner
    with AllDebrid". An AllDebrid link to a file already in your list is now unlocked first. When
    your AllDebrid account has no download free, such a link waits for the account instead of
    joining at once.
- **A link a premium service takes stays with premium services.** If a premium service that is
  switched on supports a web link when you add it, that link is never downloaded directly, for a
  single link as well as for a download of several links. If the service later fails, runs out of
  retries, becomes unavailable, is switched off, or turns out not to cover the link on your plan,
  the link waits for it, moves to another service that supports it, or fails and shows why.
  - A link that no switched-on service supports when you add it still downloads directly, as
    before. Each link added as its own transfer is judged on its own, and downloads that had
    already started before 1.0.18 keep their earlier behaviour.
- **A download merged before it is proven to be the same file no longer reads as proven.** It
  shows **Consolidated · Match pending** while a later check is scheduled to decide it, and
  **Consolidated · Unverified** when no check is scheduled, instead of an ordinary
  **Consolidated**.
- **Units sit inside number fields.** A number field that takes a unit, such as hours or
  days, shows it inside the field, between the value and its + button.

### Fixed

- **AllDebrid links that take time to generate no longer hold up other downloads.** While
  AllDebrid prepares a link, other downloads and settings changes carry on. DownloadPulse asks
  AllDebrid for that link only once, even across a pause or restart, and links added from the web
  interface no longer wait an extra minute after AllDebrid finishes.
  - If a download's AllDebrid link expires and AllDebrid needs time to make a new one, the download
    shows **Waiting for provider** and then continues by itself from where it stopped, as the same
    download in the same place, even after a pause, restart or Retry. If AllDebrid does not finish
    within ten minutes, the download stops and shows why.
- **A Real-Debrid torrent whose stored copy is unavailable moves on to another provider.** When
  Real-Debrid reports that its own copy of a torrent's file is unavailable, DownloadPulse tries
  another provider instead of failing the download as if the torrent itself were gone.

### Security

- **The server image no longer contains setuid or setgid programs.** Nothing DownloadPulse runs
  uses them. Running the container as root, the start-up account setup and switching to your
  `PUID`/`PGID` are unaffected.

### Known limitations

- **Links unlocked before the upgrade can still be merged once by name and size.** Two links that
  Debrid-Link, Real-Debrid, AllDebrid or Premiumize unlocked with 1.0.17, and that were still
  waiting to be matched when you upgraded, can still be merged by their file name and size alone,
  one time. Links unlocked with 1.0.18 always need the content check.

### Upgrading

- **Going back to an earlier version needs a backup made before the upgrade.** Starting 1.0.17 or
  earlier on data that 1.0.18 has used is not supported. Before you upgrade, make a backup and save
  it (**Save Backup**) to a place outside DownloadPulse's data folder. Keep it private: it contains your
  accounts and settings. To go back, set aside the data folder 1.0.18 used, start the earlier version
  with a new, empty data folder, then add the saved backup (**Add Backup**) and restore it. Backups made
  with 1.0.17 restore in 1.0.18.

## [1.0.17] — Downloads named after the file they deliver

### Added

- **A download takes the name its server gives the file.** When the server answering a direct link
  names the file it sends, as many download pages do, DownloadPulse names the download after that
  file instead of after the link, unless you gave it a name. If the server names nothing, or does
  not answer within a few seconds, the name comes from the link as before. The check asks the server
  for one byte, with only the cookies and referrer the download was sent with, never a password.
  - When a download caught in the browser was redirected, the browser extension (1.0.19 or later)
    also sends the address it was first requested at. DownloadPulse uses that address only to name a
    download whose own link names nothing, and does not keep it.
- **A mirror of a file already in your list joins it sooner with AllDebrid.** When a hoster link
  sent to AllDebrid is, by AllDebrid's own file name and exact size, the same file as a download
  already in your list from another host, it joins that download straight away as another source,
  without being unlocked. So it is not held up when your AllDebrid account has no download free.
  This applies when AllDebrid is the first provider tried for the link; a link that cannot be matched
  this way is unlocked and handled as before. Other providers work as before.
- **The browser extension keeps your downloads' history when you reconnect.** With extension 1.0.19
  or later, the downloads a removed connection sent are shown again when the same account of the
  same DownloadPulse is connected again. Each account has its own private, random identifier for
  this, which proves nothing about the account and is never accepted as a sign-in. Restoring a
  backup made before 1.0.17 gives its accounts new identifiers, so history the extension kept for
  them before the restore is not shown again.

### Changed

- **Number fields have − and + buttons** throughout Settings and in the Usenet server form, the same
  everywhere.
- **The server image takes Debian's shadow-utils security update** (login.defs and passwd).

### Fixed

- **The coloured accent on Dashboard, Statistics and Authentication cards** turns its corner in one
  colour, without a seam.

## [1.0.16] — Secure browser connections and sign-ins from the extension

### Added

- **Secure connections to the browser extension on this computer.** The browser extension
  (1.0.18 or later) can secure its connection to the DownloadPulse desktop app on the same
  computer. You approve it in the DownloadPulse window after checking that the codes the window
  and the extension show are the same. Once it is secured, the downloads, link checks, sign-ins
  and cookies the extension sends are encrypted, and the extension sends them only after
  DownloadPulse has proved it is the one you approved.
  - A connection made before 1.0.16 keeps working, but it is not secured: the extension offers
    **Secure connection**, which secures it in place. An older extension's connection is shown as
    not secured when you approve it. Support for connections that are not secured will be removed
    in a later release.
  - On the desktop app, a browser is approved only in the DownloadPulse window, never in a browser
    tab.
  - A backup never holds the keys that secure browser connections. After a restore, each secured
    browser stays connected, but DownloadPulse takes no downloads, link checks or sign-ins from it
    until it is secured again from the extension. If the backup is restored on a server rather than
    the desktop app, disconnect that browser in Connected browsers and connect it again.
  - Connections to a DownloadPulse server over HTTPS work as before.
- **Answer a download's sign-in from the browser extension.** When a download sent from the
  extension needs a sign-in, the extension shows the question in its own window, naming the
  download and the server the sign-in goes to (extension 1.0.18 or later). Only the browser that
  sent the download can answer it, and only while that download is waiting for it.
- **Reorder your downloads from the browser extension.** The extension can move the downloads that
  browser sent up or down within the places they already hold in the queue (extension 1.0.18 or
  later). It never moves anyone else's downloads.
- **Provider priority.** In Settings, administrators can give each premium provider a priority from
  0 (highest, the default) to 100. When more than one of them could take a download, DownloadPulse
  tries them in that order; everything else about how a provider is chosen stays the same.

### Changed

- **The sign-in dialog says who the sign-in is for**: the site or server that receives the
  details you type. DownloadPulse does not send a sign-in when it cannot tell where it goes.
- **The desktop apps bundle UnRAR 7.30** (7.23 before) on all three platforms, with RARLAB's
  security fixes.

### Fixed

- **A video's progress no longer drops to 0%** while DownloadPulse is still fetching or putting it
  together.
- **Every release's notes appear in software stores again.** Some items from earlier releases'
  notes were missing from the app's store listing.
- **Help says "more than one link in Quick Add"**, matching what DownloadPulse does.
- **Statistics no longer counts an automation's cancelled work as deleted.** When a connected
  application withdraws a download that nothing else still needs, the Activity Log records it as
  cancelled and then retired, and Statistics counts it as Cancelled. Entries recorded before
  1.0.16 keep their counts.
- **A collection handed off to its downloads no longer counts as deleted** in Statistics; each of
  its downloads counts by its own outcome. This also applies to collections handed off before
  1.0.16.

## [1.0.15] — Choose how to add, and find a download by its link

### Added

- **Choose How to Add.** When you add more than one link in Quick Add, a playlist, or a video that
  is part of a playlist, DownloadPulse asks how to add it. It replaces the question "Download the
  item or its collection?".
  - For a video in a playlist, choose **Single video** (the default) or **Entire playlist**.
  - When you add more than one item or a playlist, choose **Grouped transfer** (the default: one
    transfer for everything) or **Individual transfers** (a separate transfer for each item).
  - For a playlist added as individual transfers, each video you then choose becomes its own
    transfer. When the playlist was sent from the browser, each video keeps the browser's sign-in
    until it ends, even if you remove the playlist.
  - **Add Downloads** adds them; **Cancel** adds nothing. The browser extension asks the same
    question (extension 1.0.17 or later).
- **Choose a playlist's videos in the browser extension.** A playlist sent from the extension
  opens its list of videos in the extension, instead of waiting there as "Preparing" while
  DownloadPulse asked for the choice (extension 1.0.17 or later). Only the person who sent it, from
  that browser, can choose, and only with an account that may choose files. If someone else has
  also asked DownloadPulse for the same playlist, the extension says to choose in DownloadPulse
  instead. If the choice is made in another window, an open Select entries or Select files dialog
  closes and says "The selection was made in another window."
- **Search by status or by link.** Search in Downloads matches a name, a transfer ID, a status as
  the download shows it (such as Failed or Waiting for retry), or a link a download was added
  from, whole or in part. The Activity Log search finds a name, a transfer ID or a link, and shows
  every event of that download. A link matches only as Details shows it.
- **Name history in the Activity Log.** A **Transfer renamed** event records when a download's
  name changes, with the link it was added from beneath it. A media download whose name is not
  known yet reads "Media Download (Name Pending)", and one whose name cannot be read reads "Media
  Download (Name Unavailable)".
- **Maximum concurrent downloads in the top bar.** For administrators, a new control beside the
  running count sets how many downloads run at the same time, with − and + buttons. It says so
  when the server did not confirm a new value. The custom speed cap gets the same buttons.
- **Link count.** A download added from several links shows how many, in Downloads and on the
  Dashboard.
- **Live progress in the browser extension.** The extension's popup shows each download's speed,
  time remaining and progress as they change (extension 1.0.17 or later). It shows only the
  downloads that browser sent.
- **"Understanding download progress" in Help**, with illustrations: the solid bar is verified
  progress, the thinner hatched lane beneath it is work in flight, and an estimated figure is
  marked as estimated.

### Changed

- **The Dashboard's Download Activity lists the downloads that are actively downloading first**,
  then the queue.
- **A failed download keeps its place in the queue.**
- **Details shows a download's Original Resource on one line**, shortened, with an arrow that shows
  the complete link. For a web address (HTTP or HTTPS) with a host name or IPv4 address, **Copy
  URL** copies that link, without the … mark that shows where something was removed. Anything
  DownloadPulse removes from a link for safety, such as a sign-in token, is never shown or copied,
  so a copied link may not work on its own if the site needs what was removed.
- **Quick Add says which items were not added**, and whether an item may already have been added,
  so you can check Downloads before adding it again.

### Fixed

- **A stopped download that cannot resume offers Restart**, even when it had downloaded nothing
  yet. Before, a video stopped at 0% offered Resume. The browser extension shows such a download as
  Stopped (extension 1.0.17 or later).
- **A YouTube "My Mix" link is downloaded as its one video** and no longer offers "Entire
  playlist", which could not be read. A playlist that cannot be read now fails, instead of
  downloading one video in its place.
- **A click on a row is no longer lost when the list refreshes under it** (Downloads and the
  Dashboard's recent downloads).
- **A late answer from the server no longer resets Settings.** Open menus, unsaved edits and the
  scroll position stay as they were.
- **The Activity Log filter panel stays beside its button** when opened while the page is still
  sliding in.

### Security

- **orjson is removed** from the server and from every desktop app. It has published advisories
  that no orjson release fixes. The bundled SABnzbd uses ujson instead. Releases before 1.0.15 still
  include orjson.
- **The server image takes the glibc security update** (CVE-2026-136270).

## [1.0.14] — A file you already have is not downloaded again

### Added

- **A file DownloadPulse already has, or is already downloading, is not fetched a second time
  when it is sent again under another name or from another host.** For example, an application
  might send the same file from a different mirror after the first copy has finished. DownloadPulse
  compares the new source with the file it already holds and, when they are the same, settles the
  new download with that file instead of downloading it again. The new download shows as
  Consolidated. When the file had already finished, you get one completion notice through your
  own notification settings, and the existing download moves to the top of the Downloads list
  (its completion time is unchanged).
  - It decides by content, not by name. The copies must be the same size and match in samples
    from the beginning and the end; for a download that is still in progress, the same SHA-256 (or
    stronger) checksum also proves it. If any of the new download's sources publishes a SHA-256
    (or stronger) checksum that differs from the existing file's, they are treated as different.
    A name, address or size match alone is never enough.
  - This matching works within one account only. A download another account has asked for, or has
    joined, is never settled this way, and nobody gains access to another account's file through
    it.
  - It covers single files only. Torrents and other downloads with several files keep matching
    by name, as before. A temporary link issued by a debrid service is not read just to compare
    it.
  - If the existing file has been moved, changed or deleted, the new download goes ahead as
    usual.

## [1.0.13] — Download speed in the browser extension

### Added

- **The browser extension shows each download's speed** in its popup, between "Downloading" and
  the estimate, exactly as the Downloads list shows it (extension 1.0.16 or later). When a
  download stalls, the popup's figure follows. For developers: the browser job view carries
  `bytes_per_second`.

### Changed

- **The Windows installer is not code-signed, and the build no longer prepares for it.** SignPath
  Foundation declined the project, and no paid certificate will be used. The dormant signing steps
  and their configuration are removed; the README and release documentation say how to check a
  download instead (`SHA256SUMS` and the GitHub build-provenance attestation). If Windows warns
  you, choose More info, then Run anyway.

## [1.0.12] — Drag and drop, and fixes from external testing

### Added

- **Drag and drop anywhere in the window.** Drop `.torrent`, `.nzb` and Metalink (`.meta4`,
  Metalink 4 `.metalink`) files to add them; a dropped list of links, or link text, opens in Quick
  Add for review. A full-window overlay shows while you drag and stays for the whole drag; an
  account that can't add downloads sees "Can't add here". Several files are added one at a time,
  with one summary; several torrents open their file selection one after another. A dropped file
  no longer replaces the page, and the file picker accepts several files at once. The Linux and
  macOS desktop apps take file-manager and Finder drops natively; Windows and browsers keep their
  web drop.
- **An Activity Log "By item" view**, beside Everything: events grouped per download, with each
  download's full history on request.
- **Per-download speed** on each download's progress line; the estimate stays where 1.0.11 put
  it.
- **The queue position** shows on each queued download in the Downloads list, as an
  accent-coloured disc.
- **Retry on Download Activity**, the same as on Downloads.
- **macOS: an Edit menu** (Undo, Redo, Cut, Copy, Paste, Select All), so the usual Cmd shortcuts
  work in the window.
- **macOS: an "Install DownloadPulse" helper in the DMG**, beside drag-to-Applications. If
  DownloadPulse is running it offers to close it, then replaces the app (rolling back on failure)
  and opens the new one.

### Changed

- **Closing a password-protected desktop window to the tray signs that window out**; it reopens
  on the sign-in page. The window is first covered in its theme's background, so the sign-in page
  no longer flashes as it closes. Browser, extension and integration sessions are unaffected, and
  downloads keep running.
- **Stop instead of Pause for downloads that would start over**, with a confirmation. Pause All and
  bulk pause ask first when they include such downloads. A download that will start over when
  resumed shows **Restart**. The browser extension (1.0.15) shows the same Stop, confirmation and
  Restart in its popup.
- **Media links not yet named** read "Site Download — Name Pending", with the site's name (or
  "Media Download — Name Pending"), until the real name is known.
- **Show in folder is a folder icon** on every Downloads layout, with its name as the tooltip.
- **The sign-in page fits the window** without scrolling, down to 480 px high.
- **Smaller fixes from testing:** the search "too short" notice waits until you stop typing; the
  first-run folder step has Back instead of Cancel; clearer folder-check wording, and a macOS note
  about the system's folder-access prompt; one-sentence Ready and Done tooltips, and a new Help
  topic on download status.

### Fixed

- **macOS: the Save dialog** opens in front, in Downloads, with the file's own name.
- **Details explains why a live stream can't be downloaded** while it is live.
- **Windows: 7z and RAR archives with non-ASCII names** (or in a folder with one) now extract
  instead of failing when they are listed.
- **A missing or wrong archive password fails at once** instead of leaving 7-Zip waiting.
- **The desktop apps no longer write Python bytecode into their installed app** (and so into the
  signed macOS bundle).

### Security

- **7-Zip reads only the archive format DownloadPulse checked** (7z, or the RAR version in the
  file's header), so a crafted `.rar` can no longer reach 7-Zip's other format decoders (such as
  the XZ decoder, CVE-2026-14266). The desktop apps bundle **7-Zip 26.06** on all three platforms.
- **Extraction stays inside its staging folder** when the download path contains a `*`, which
  could previously extract outside it.
- **Signing out the desktop window can no longer be undone by a request without a cookie**: only
  the cookie of a window session that was ended clears the window's pending sign-in state.
- **Flatpak Publish verifies the repository it copies from the primary server** (signatures,
  summary, refs and each kept commit, checked by OSTree against the pinned key) before the signing
  key is loaded and again after signing, and runs in its own environment. The supply-chain
  policy documents the signing key's custody, rotation and revocation; nothing changes for
  installed apps.

### Release engineering

- **Dependabot covers the desktop apps' dependency locks**, and the desktop apps' bundled upstream
  programs are tracked in `docs/DESKTOP_BUNDLED_BINARIES.md`.

## [1.0.11] — The Linux app from a signed Flatpak repository

### Added

- **The Linux desktop app installs and updates from DownloadPulse's own signed Flatpak
  repository.** `flatpak install --user https://downloadpulse.net/flatpak/downloadpulse.flatpakref`
  (or the **Install for Linux** button on downloadpulse.net/desktop, which a software centre opens)
  adds the `downloadpulse` remote; Flatpak checks every version against the repository's GPG key
  (fingerprint `2D31 A7BD 46F6 CB6E 55B1 2597 F428 5BF6 B1FE 4E5A`), and `flatpak update` or the
  software centre brings each new release. Each release is added to the repository only after its
  bundle matches the release's checksum and DownloadPulse's signed build provenance. The bundle
  file stays on each GitHub release.

### Changed

- **The update notice inside a Flatpak installed from the repository no longer offers the bundle
  download**, which would not install over it: it says which version is available, with its
  release notes, and the update comes through `flatpak update`. A Flatpak installed from the bundle
  file is still offered the new bundle. To move a bundle installation to the repository once (your
  settings, database and downloads are kept): `flatpak uninstall --user net.downloadpulse.desktop`,
  then the install command above.
- **The Windows installer declares its product version and company name** in its file
  properties, beside its product name and file version.

### Security

- **FFmpeg 7.1.6** (Debian's security update 7:7.1.6-0+deb13u1, rebuilt with DownloadPulse's
  stream-copy-only configuration as before) in the server image and in the desktop apps' tools,
  fixing high and critical FFmpeg vulnerabilities published since 1.0.10. The desktop apps' aria2
  is built with **OpenSSL 3.5.10** (Debian 3.5.10-1~deb13u1); the server image already takes
  Debian's current OpenSSL.

### Release engineering

- **Windows code signing through SignPath Foundation is prepared.** Once SignPath approves the
  project, the release build submits the Windows installer (only it: the programs inside it are
  shipped as their publishers release them) for signing and checks the signature before the
  installer is tested, hashed and attested. Until then the installer is built unsigned, as before.
  The code signing policy is at https://downloadpulse.net/code-signing.
- **A reduced hotfix lane** can ship a server fix on linux/amd64 before arm64, the full test suite
  and the desktop installers are done, only by an explicit choice on each workflow and never onto
  `latest` (docs/RELEASE_PROCESS.md, "Reduced hotfix lane").

## [1.0.10] — Usenet downloads of several files complete again

### Fixed

- **A Usenet download of several files no longer fails Local Verification after it has
  downloaded.** Since 1.0.8, when SABnzbd finished a job of several files (an album of RAR
  parts, for example), DownloadPulse moved the job's folder into the Download Folder, and
  checking the job again while it verified the files then refused it as "Local Verification
  Failed". The download stayed unfinished, kept its place among the active downloads, and the
  downloads after it never started. A job of a single file was not affected. A job already
  delivered is now recognised as delivered. Downloads stuck this way finish on their own after
  the update: their files are already in the Download Folder.

## [1.0.9] — More apps as download clients, and a tighter browser connection

### Security

- **On the desktop app, the browser extension's connection goes only through Local Port, and
  DownloadPulse proves itself only for its own address.** Another program on the same computer
  could stand in front of DownloadPulse and pass on the proof that the extension checks before it
  sends its connection key (for example while DownloadPulse was not running, or on a second
  address such as IPv6 `localhost`). The extension's interface now answers only on Local Port,
  and the proof is given only for the address the request was made to. Extension 1.0.9 always
  reaches a connection saved as `localhost` at `127.0.0.1`.
- **A web page can no longer press the extension's in-page buttons for you.** A page could make
  a selection, or move or cover the button, so that the person's next click counted as a press
  of DownloadPulse's in-page button and sent the page's links or magnets. A press now counts only
  after the person's own pointer has come onto the button, judged by the button's own position,
  and a tap on a touch screen goes to the confirm window. One narrow case remains, on Chromium
  only: a site written against DownloadPulse, a pointer resting 1–2 px beside the button, and a
  drift of a few pixels onto it. It can add links or magnets to your DownloadPulse, and nothing
  comes back to the page.
- **The extension forgets a connection after a refused sign-in only if it still holds the token
  that was refused.** An answer to an earlier request could otherwise make it forget a
  connection that had just been paired again.
- **The desktop installers now carry a signed record of where they were built.** Each installer
  and its source archive gets a build provenance attestation from DownloadPulse's own desktop
  workflow, so `gh attestation verify` can confirm it was built there, not only that it matches
  `SHA256SUMS`. The macOS build machine now runs its builds in a separate, unprivileged
  account that is cleaned before and after every build, and the desktop build's test runner is
  installed from its own hash-locked requirements.

### New

- **More applications can use DownloadPulse as their SABnzbd or qBittorrent download client.**
  Besides Sonarr and Radarr (and Lidarr, which uses the same code as Sonarr): Mylar3,
  ReadMeABook, LazyLibrarian, FlexGet, Questarr and the `qbittorrent-api` library, each with
  its own Integration token, as before. Checked against each application's own source code, not
  yet in a live installation of each.
  - The SABnzbd connection takes links to NZBs (`addurl`) when the Delivery Profile allows
    **NZB Links**. DownloadPulse fetches the link itself, under the same local-network rules as
    any other link.
  - The SABnzbd API key may be in the URL or in the request body, as SABnzbd accepts it. A
    request carrying two different keys, or the same setting twice with different values, is
    refused.
  - The qBittorrent connection takes a `.torrent` under any file name and reads its arguments
    from a form as well as from the URL.
  - Queue and history answer the filters and fields these applications read (`nzo_ids`,
    `search`, overall status and sizes, completion time).
  - Applications that sign in to qBittorrent only with a username and password still cannot use
    the qBittorrent connection: DownloadPulse accepts only API tokens. Most of them can use the
    SABnzbd connection.
- **The download-client connections report fixed versions, whatever DownloadPulse's own
  version.** The SABnzbd connection reports SABnzbd 5.1.3; before, it reported DownloadPulse's
  own version, and some applications choose how to talk to SABnzbd by its version, so 1.0.x sent
  them down their oldest paths. The qBittorrent connection now also answers its application
  version, v5.2.0, beside the WebAPI 2.15.1 it already reported. `/api/version` and the interface
  still show DownloadPulse's own version.
- **Help explains how to connect an application** (Settings › Integration Delivery Profiles),
  and the website guide "Sonarr, Radarr and other apps" has the notes for each application.

### Changed

- **Import Downloads Started Elsewhere is now off by default, and off after this update.** It
  was on from 1.0.5 for every installation that saved a premium service, though nobody chose
  it: DownloadPulse then added downloads it had not started (from the service's website,
  another app or another installation) to its own list. To keep doing that, turn it on again
  in each service's settings. A backup or configuration from an earlier version restores with
  it off too.

### Fixed

- **The Dashboard fits a short window without scrolling.** On Windows at 125% display scaling,
  a window of about 1262×810 left the bottom of Download Activity cut off. On short windows the
  overview cards and Quick Add are now more compact.
- **The extension says when this computer's DownloadPulse is already connected.** Its **+**
  screen named no server found; it now names the connection you already have.
- **Settings keeps the cards you opened, and the press you were making, when the sign-in
  check answers late.** The whole page was drawn again, closing every opened card and losing a
  click that straddled it.
- **A Windows notification that fails to show logs its own reason,** not PowerShell's
  progress output.
- **An upload sent without a declared size and larger than allowed is refused as too large
  (413) on every route,** not answered as a server error (500), or on the qBittorrent connection
  as a bad form (400). The upload was always cut off at the limit.
- **The SABnzbd connection's version and authentication checks answer without a key,** as
  SABnzbd does, so an application can identify it before its key is entered.

## [1.0.8] — A safer desktop, and Windows downloads that keep their names

### Security

- **The desktop window's local helper no longer serves files from your disk or hands out its
  access key.** The small server the desktop window runs on your own computer could be asked,
  by any program on it, for any file your account can read; and the key that controls the
  window went to the first program that asked for it. On Windows, macOS and Linux, that server
  now holds only the window's own settings and icons, and DownloadPulse takes the key itself
  as soon as the window starts. The server also answers only requests made to it by its own
  address, so a web page cannot reach it.
- **Only the desktop window itself can open a Save dialog or recolour its frame.** A program or
  browser connected through Local Port could ask DownloadPulse to show the Save dialog for a
  backup or a Transfer Trace Log on your screen, or to change the colours of the window's frame.
  These now answer only the desktop window, as closing and releasing the window already did. A
  browser connected through Local Port downloads those files the usual browser way.
- **The interactive API pages `/docs` and `/redoc` are gone.** They loaded their scripts from a
  public CDN at whatever version it served, with an Admin's sign-in. The API's description is
  still at `/openapi.json`: an Admin can download it while signed in and open it in any
  OpenAPI viewer.
- **Two sign-in loose ends are closed.** A live update stream opened with a username and
  password now ends when Username & Password is turned off, as signed-in sessions already did.
  And another website can no longer include DownloadPulse's own interface files (for example
  the script that sets up its appearance) and read what they say about your installation.
- **The desktop app no longer runs with administrator or root rights, and the Windows installer
  keeps to its own folder.** On Windows, an installer started with "Run as administrator" also
  started DownloadPulse as administrator. It now starts DownloadPulse with your account's
  ordinary rights. On Windows, macOS and Linux, DownloadPulse now refuses to start as
  administrator or as root. On Windows and Linux a notice says why; on macOS it simply
  does not open (it writes nothing anywhere as root, its log included). Before, such a run could create files that
  later stopped DownloadPulse from starting normally. The installer now installs only inside
  your own `AppData\Local` folder, where other accounts on the computer cannot change the
  program. Setup and the uninstaller also no longer delete an `app` folder there that
  DownloadPulse did not create. The desktop build now checks Microsoft's signature on the
  WebView2 installer it carries, as it already did for the Visual C++ Redistributable.
- **Every DownloadPulse image now carries a signed record of where it was built, and a release
  can only be made from an image that has one.** The build now signs a record (build provenance)
  saying that DownloadPulse's own image workflow built that exact image from that exact commit.
  Before an image is reused, security-scanned, runtime-tested or published as a release, that
  record is checked, and so are the scan and test results, each of which must be signed by the
  workflow that produced it. Before, these checks trusted a label the image gave about itself.
  The signing runs in its own small step after the build, and the build tools the image
  workflow runs with that access are pinned to exact versions.
  Images built before this change have no such record and can never become a release. The
  workflows that scan and test images now have only read access, except for the one step that
  signs their result. The Docker Hub sign-in used for downloading base images is removed before
  any test code runs. Dependabot now also proposes updates for the browser test tools and the
  Docker base images.
- **The browser extension checks that it is talking to your DownloadPulse before it sends its
  connection key or your sign-in on a site.** Another program listening at DownloadPulse's
  address on your computer (for example on a shared computer while DownloadPulse is not
  running) could otherwise receive the extension's connection key and, for a video or a
  captured download, your sign-in on that site. DownloadPulse now proves to the extension that
  it is the one that issued its key, without the key being sent. Extension 1.0.8 asks for that
  proof once DownloadPulse offers it and sends nothing to a server that fails it. Earlier
  extensions keep working unchanged.

### Fixed

- **Windows: downloads whose names contain capital letters are no longer lost when they finish.**
  Since 1.0.0, on Windows, a download made through aria2 (HTTP and HTTPS links, debrid links and
  the update installer) was rejected by DownloadPulse's final check when its file name, or a
  folder below the download folder, had a capital letter, and the finished file was deleted.
  The check now compares the file DownloadPulse planned with the file aria2 wrote by their real
  names. This also stopped the in-app update on Windows: on 1.0.7 or older, install 1.0.8 once
  from downloadpulse.net; later updates work from inside the app.
- **Windows: a download into a folder that already exists with different capitals is kept.**
  The final check now compares file locations the way Windows does, without regard to case,
  for every kind of download.
- **Show in folder no longer follows a linked folder inside the download folder.** A file
  reached that way is reported as no longer there (and an update reached that way downloads
  again), as DownloadPulse's other checks of finished files already did.
- **The browser extension can send a .torrent or Metalink file up to DownloadPulse's own
  16 MB limit.** Files above about 15.7 MB were refused before DownloadPulse could read them, and
  the extension only said the send failed. An NZB file keeps its 8 MB limit.
- **Usenet: a finished job can never move other jobs' files.** If the Usenet service ever
  reported a finished job's file directly in its shared completed folder, DownloadPulse now
  waits instead of taking that whole folder.
- **Turning off update checks now turns off everything that talks to GitHub about releases.**
  The changelog endpoint (`/api/changelog`) serves only the copy shipped with DownloadPulse,
  and the desktop app no longer downloads an update it learned about before checks were
  turned off.
- **The Dashboard fits its window without a scrollbar.** At many window sizes (the desktop
  app's default window among them) Download Activity reached below the window and the whole
  Dashboard scrolled. Download Activity now takes exactly the room the cards and Quick Add
  leave, at every size, and only its own list scrolls. Only a window too short for even a
  small Download Activity (a short window; how short depends on its width) lets the page scroll again, so nothing
  is cut off. This is the same in the desktop app on every system and in a browser.
- **Windows and macOS: reopening the desktop window from the tray no longer flashes a dark
  square.** After the window had been closed to the tray for a while, opening it again could
  show a black square in its corner for about a second (seen with Dark mode). The window now
  appears first, filled with your mode's background, and DownloadPulse then loads into it. That
  background follows the mode you use now, even if you changed it while the window was closed.

### Upgrading

- **Windows: a DownloadPulse installed outside your `AppData\Local` folder must be uninstalled
  first.** DownloadPulse now installs only inside `AppData\Local`. If an older copy is installed
  somewhere else, setup says so and suggests the usual folder instead. Uninstall the old copy
  first (Settings > Apps > DownloadPulse), then run setup: otherwise uninstalling the old copy
  later would also remove the new one's Start-menu entry and its entry in Apps. Your downloads
  and settings are kept either way.
- **Windows, from 1.0.7 or older: install 1.0.8 once from downloadpulse.net.** The in-app update
  of those versions cannot finish (see Fixed); from 1.0.8 on it works again.

## [1.0.7] — Updates that explain themselves and install over a running app

### Changed

- **The update notice shows what is new, inside DownloadPulse.** Its **Release notes** title
  opens, beneath it, the notes of each release newer than yours (up to the last ten), newest
  first, in their own scrolling area; nothing opens a web page. **Not now** sits at the left of the footer, the
  download at the right.
- **The Windows installer updates a running DownloadPulse.** It asks, closes DownloadPulse as its
  own Quit does, installs the update and starts it again; downloads in progress continue where
  they left off. A DownloadPulse that does not close is yours to Quit from the tray, and setup
  offers Retry instead of stopping.

### Known limitations

- **The first update to 1.0.7 on Windows still asks you to Quit.** A DownloadPulse older than
  1.0.7 cannot be closed by the installer, which asks at once: Quit it from the tray, then
  choose Retry. Updates after 1.0.7 close it by themselves.
- **The new notice appears from the next update.** The notice is part of the version you run, so
  the release notes inside it are shown when you are offered an update after 1.0.7.

## [1.0.6] — A lighter tray on every desktop

The desktop applications were not published at 1.0.5: 1.0.6 is their first release since 1.0.4,
and it includes everything in the [1.0.5 release notes](https://github.com/Xipher-Zero/downloadpulse/releases/tag/v1.0.5).

### Changed

- **The Windows and macOS desktop lets go of the window's page while it sits in the tray.** As on
  Linux, a window hidden for 10 minutes gives up what the application's page holds, and Open
  brings it back as it was: the same page, filters, search, place in the list, open Details,
  Settings or Help section, Quick Add draft and dashboard pulse, opening as soon as it is ready,
  with a note of what happened while it was away. There the tray belongs to the window itself, so the window stays and only its page goes;
  the tray, the Dock icon and Cmd+Q are unchanged. A window that would lose something is kept as
  it is.

## [1.0.5] — A lighter desktop that comes back as you left it, and Usenet only when it is needed

### Added

- **Choose whether a provider imports downloads started elsewhere.** Each premium service
  (AllDebrid, Debrid-Link, Premiumize, Real-Debrid, TorBox) has **Import Downloads Started
  Elsewhere** in its Additional Settings. It is on by default, as before: a download on your
  account that another installation (or the service's own website) started is added here too.
  Turned off, only this installation's own downloads are followed, so a torrent your server
  started no longer appears in your desktop application.
- **A desktop window reopened from the tray says what happened while it was away (Linux).** One notice names what
  completed, what failed and what needs attention, and points to the Activity Log for the rest.
  When nothing happened, nothing is said.

### Changed

- **The Linux desktop frees its window's memory while it sits in the tray.** A window hidden
  for 10 minutes is closed behind the scenes and opened again from the tray as it was: the
  same page, filters, search, place in the list, open Details, Settings or Help section, Quick
  Add draft and dashboard pulse. A window that would lose something (a setting not yet saved, an
  open dialog, a sign-in under way) is kept as it is. In our testing an idle desktop dropped from
  600–1000 MB to about 150–180 MB.
- **A window reopened from the tray opens as soon as it is ready (Linux).** It shows no
  three-second loading screen; it draws one only if loading takes longer than half a second. A
  cold start keeps its loading screen.
- **The window's first frame follows the theme.** It is black in dark mode and white in light
  mode when the application starts (Linux and Windows), instead of a white flash.
- **SABnzbd runs only while it is needed.** With Usenet enabled, the bundled SABnzbd starts for
  a server test or an NZB and stops one minute after its last work. Provider Status shows it as
  **Idle** (blue): a new NZB starts it again.
- **Less memory and faster page loads.** On Linux the server and the desktop keep fewer malloc
  arenas; the desktop supervisor no longer loads a web framework and every language to show its
  tray words; a dashboard sparkline repaints in its own layer; and scripts and stylesheets are
  cached until they change, so a page opened again loads most of them from the browser's cache.
  The desktop window keeps its port between launches so that cache survives.
- **The update badge floats in the page's bottom-right corner.** Its x hides it in this browser
  until the next update check. It is not shown on screens narrower than 780px.

### Fixed

- **Show in folder works in the Linux desktop.** It opens your file manager with the file
  selected; before, the Flatpak's sandbox refused the request.
- **A video offered only with DRM says so.** Details reported "Requested format is not
  available"; it now says the media is DRM protected, which DownloadPulse cannot download.

### Known limitations

- **A window reopened from the tray can flash white for an instant.** On Linux, after the window
  was released, it can show white before the page draws, whatever the theme.

## [1.0.4] — A server secured from its first run, and signed-in YouTube downloads again

### Security

- **A new server is secured before it is set up.** Until its Setup Wizard finished, a new
  installation had no sign-in, and a Standalone server finished without a password and stayed
  open. Now a Standalone server sets the password you sign in with during setup, and setup is
  refused to anyone reaching DownloadPulse from the internet until it is finished; your home
  network, a VPN and the server itself set up as before. The desktop application is unchanged.
  Afterwards you can still run DownloadPulse without a password on a network you trust: Clear
  Password in My Account.
- **A Content-Security-Policy on the whole application.** Scripts run only from DownloadPulse
  itself, so a hostile file or download name cannot run as script in your browser.
- **IPv6 addresses that carry an IPv4 address are judged by it.** On an IPv6-only network with
  NAT64, a download link could be pointed at a device on your home network; such addresses are
  now refused like the home-network address they reach.

### Fixed

- **Signed-in YouTube downloads get their formats again.** With a browser's YouTube sign-in,
  downloads failed with "Requested format is not available"; yt-dlp 2026.11.23 asks YouTube in
  the order it now answers.
- **A row's reason stays on one line.** The reason under a download's status no longer adds a
  line to its row; one that does not fit ends in an ellipsis and shows whole on hover.
- **The Linux desktop shows its screenshots in software centres.** The Flatpak is built only
  when its store screenshots are served and in its catalog, so this release's has them.

### Changed

- **The example `docker-compose.yml` is generic.** It keeps DownloadPulse's files and your
  downloads in folders beside it (`./downloadpulse/`, `./downloads/`), runs as 1000:1000 and
  takes your timezone, user, group and public address from `.env` (copy `.env.example`). It has
  no `build:` and no healthcheck of its own: the image's applies.
- **The README is in plain words** and introduces the desktop application; internal design notes moved to
  `docs/internal/`; the upstream MIT notice is now `licenses/alldebrid-client-MIT.txt`.

### Upgrading

- **Compose from a clone: its folders have moved.** Point its `volumes:` at your existing
  folders, and set `PUID`/`PGID` (and `TZ`, now `Etc/UTC` by default) in `.env` if they are not
  1000:1000 (Unraid: 99:100), before
  `docker compose up -d`.
- **An installation already set up stays as it is.** With or without a password, nothing about
  its sign-in changes.

## [1.0.3] — Update notices, faster recovery, and a desktop that keeps your files

### Fixed

- **A source that says "not found" is not asked again.** A direct link whose server answered 404
  (or 410) waited for a timed retry of the same address before needing attention, even with
  another source available. The route now ends at once: another source is tried now, and with
  none the download shows Requires attention right away. A provider's link that may only have
  expired is still refreshed first.
- **Cancel removes the partial files it was writing.** Cancel left the full-size pre-allocated
  file and its control file in the download folder; only Delete removed them. A cancelled
  download now removes what it was writing, as a deleted one does; files that finished
  downloading stay. A cancelled download is final: Retry does not reopen it.
- **After a restart, downloads resume at once.** A download that was running when DownloadPulse
  stopped waited a full retry delay in Waiting for retry after the restart, and counted a
  failure. It now continues as soon as DownloadPulse is back.
- **Less work while idle.** With nothing downloading, DownloadPulse no longer re-reads its
  download list several times a second.
- **The Linux desktop keeps downloads only where they survive.** The Flatpak's setup wizard
  offered the home folder, which the sandbox does not keep: files marked done vanished when the
  application closed. A folder the sandbox does not keep is now refused, with the reason, and
  the wizard suggests your Downloads folder instead of an empty field. The folder browser says
  "Current folder" in the desktop application.
- **The desktop quits when there is no tray.** On desktops without a system tray (GNOME without
  an extension), closing the window only minimized it and nothing could quit. There, the close
  button now asks to quit and quits cleanly; with a tray it hides to it as before. Stopping
  the application from the system shuts it down in order, and the tray's absence is logged
  once instead of every few seconds; the desktop logs now rotate. A window that fails to start
  is said in a notification (Linux and Windows) and logged.
- **Rows say why.** Failed, Requires attention and Waiting for retry rows show the reason under
  their status (and when the next attempt is), the same reason Details gives.
- **File sizes in the units they are labelled in.** File and download sizes were counted in
  1024s but labelled MB; they are now decimal (140,064,536 bytes is 140.1 MB). Speeds and speed
  caps are unchanged. Upload limits are now exact decimal sizes (1 GB, 16 MB, 1 MB). A multi-file download has one name ("+ N
  more") everywhere, and a route whose download then failed shows as failed in Route History.
- **First run.** Users & Access names the built-in Administrator for what it is ("Built-in ·
  used when sign-in is off") instead of an account with no sign-in method. A browser that tries
  to connect before setup is finished is told to finish setup first.
- **Details stays current.** An open Details window was read once and could disagree with the
  row beside it. It now follows the download live, without losing your place.
- **No deprecation warning from sign-in at startup.** OpenID Connect sign-in uses the HTTP
  library its sign-in component asks for. On Linux it now checks the provider's certificate
  against the system's trust store, as macOS and Windows already did.
- **The database file is private.** The database and its journal files (`-wal`, `-shm`) are
  now mode 0600, set again at every start. In the container the data folder was already 0700
  (also set at every start), so a backup tool there still has to run as `PUID:PGID` (99:100 on
  Unraid) or as root, as before. On the desktop the data folder itself is not made private,
  so where your home folder is readable by other accounts, the file mode is now what keeps
  them out of the database.

### Added

- **Each page has its own address.** Downloads, Activity Log, Statistics, Settings and Help open
  at /downloads, /activity, /statistics, /settings and /help, so they can be bookmarked, and Back
  and Forward move between them. Escape closes the Details window and returns to the row it was
  opened from.
- **Show in folder** (desktop application): a finished download's row and Details reveal its
  file in the system's file manager.
- **Update notice.** When a newer release is out, Admins see it once per session: what is
  installed, what is new and a link to the release notes, then a badge in the top bar until they
  update. The desktop applications offer to download the installer through DownloadPulse,
  checked against the release's SHA-256, and show it in its folder; you run it yourself. A server
  only links the release. The first check runs about a minute after start (it was five), and
  Update Check Interval 0 turns off the check and the notice.

### Changed

- **The desktop's store listing describes the desktop application**, with screenshots, and its
  release notes are generated from this changelog.
- **The delete endpoint's provider flag is `remove_remote`.** `from_alldebrid` is still
  accepted; giving both with different values is refused.
- **Logs name DownloadPulse**, and the startup line says what it runs in (desktop application,
  container or host process).
- **README:** the setup wizard, the per-download pause, resume and cancel endpoints, the API
  token's label, and rootless Podman.

## [1.0.2] — Downloads with your sign-in, and one download per file

### Added

- **Downloads that need your sign-in.** A link sent from the browser extension can bring the
  browser's cookies for that link's site and the page it was started from, and DownloadPulse
  uses them for that one download, whichever service or engine fetches it: a file behind a
  sign-in, or a host that checks where a download was started, now downloads as it would in
  the browser. They are held only in memory for that download, used only for the addresses
  they belong to, and never stored or logged.

### Fixed

- **The same file is never downloaded twice.** Sending a direct link that DownloadPulse is
  already downloading -- or has paused -- started a second download from scratch. The same link
  now joins the existing download once its content is confirmed to be the same, and a paused one
  resumes from what it already has. When the second request is another account's, each keeps
  its own transfer and request, and the first transfer's history records that another
  account's request resumed it. A global pause, or an external client's own pause, is never
  lifted by it.
- **A browser download that joined another shows its real progress.** A download sent from the
  browser that joined one already in progress showed as done at once; it now shows the shared
  download's state and progress, and is done when that file is.
- **Pause and Resume from the browser work like they do in DownloadPulse.** The extension refused
  to pause a download another request also needed, and to resume one paused in DownloadPulse.
  A connected browser acts for the person who connected it, so either person may now pause or
  resume a shared download from their browser, whoever paused it, as they can in DownloadPulse.
  Only a global pause is still left for DownloadPulse to lift. An Integration's pause is
  unchanged: it is honoured only while no other request needs the download.

### Changed

- **One sign-in path for every download.** The video sign-in 1.0.14 introduced is now the same
  general mechanism, owned by the transfer core and handed to the service and engine that
  fetch the link, instead of something only Media Downloads could read. It is offered for
  every link, whether or not Media Downloads is on.

## [1.0.1] — Native notifications and dependency updates

### Fixed

- **macOS notifications carry DownloadPulse's name and icon.** The desktop app's window process now
  runs from the application bundle's own code folder, so macOS delivers its notifications as
  DownloadPulse's instead of through Script Editor.
- **Windows notifications carry DownloadPulse's name and icon.** They are Windows notifications under
  DownloadPulse's own application identity, which the installer registers (and the uninstaller
  removes), instead of a tray balloon naming `downloadpulse-shell.exe` with a generic information icon.

### Changed

- **Dependencies:** FastAPI 0.163.2, Uvicorn 0.54.0, uvloop 0.23.0, httptools 0.9.0, aiohttp
  3.14.5, Pydantic 2.14.3, bencode2 0.3.38, python-multipart 0.0.34, AsyncSSH 2.24.1, Authlib 1.9.9,
  joserfc 1.8.0 and yt-dlp 2026.10.26; FastAPI now brings opentelemetry-api 1.45.2 (Apache-2.0). The
  bundled Usenet service's own packages stay at the versions SABnzbd 5.1.3 requires.

## [1.0.0] — First public release

DownloadPulse 1.0.0 is the first public release: a self-hosted download manager for a server or NAS,
and a desktop application for Windows, macOS and Linux, used from your browser. You give it a link, a
magnet, a `.torrent`, an NZB, a Metalink file or a list of links; it records one durable transfer,
works out which of your enabled services can obtain it, downloads the files with the right download
engine, and keeps that transfer and its history whole even when its service, source or engine
changes along the way.

### Included

- **Sources:** HTTP(S), FTP & SFTP, SCP, rsync, WebDAV, Metalink and supported media pages, with no
  premium account needed; magnets, `.torrent` files and NZBs through the services that accept them.
- **Premium services and Usenet, all optional:** AllDebrid, Debrid-Link, Premiumize, Real-Debrid and
  TorBox, and a bundled Usenet service for your own news servers. Each is off until you connect your
  own account.
- **Switching and recovery:** automatic retry and failover, backup torrents on a second service, and
  operator-controlled switching of a transfer's service or source.
- **File selection, extraction and delivery:** choose the files of a multi-file download, optional
  extraction of common archives, and a download folder of your choice.
- **Sonarr and Radarr:** DownloadPulse acts as a SABnzbd or qBittorrent download client through
  Integration Delivery Profiles.
- **The browser extension:** send links, files and supported video pages from Firefox or a
  Chromium-based browser, and follow and control the downloads it sent.
- **Accounts and access:** Standalone and Server deployment types; Admin, User, ReadOnly User and
  Integration accounts; Username & Password sign-in, OpenID Connect, and revocable tokens for
  connected tools.
- **Operating it:** scheduled backups with in-application restore, a searchable event log,
  statistics, Discord notifications and Prometheus metrics.
- **The interface:** a dashboard, downloads list, details and statistics, themes, and 19 languages.

### Installation

- **Server:** the Docker image `ghcr.io/xipher-zero/downloadpulse:v1.0.0` (Linux, amd64 and arm64)
  listens on port 8095. See the README's Installation section for the compose file.
- **Desktop:** installers for Windows (x64), macOS (Apple silicon) and Linux (Flatpak, x86_64).

### Known limitations

These are deliberate boundaries of 1.0.0, not defects. Each one fails safe: nothing is lost or
silently changed, and DownloadPulse tells you why an action is not available.

- **A source that was split into several files cannot have its provider switched.** When one
  submitted source resolves to several files that DownloadPulse downloads as separate members (for
  example a folder on a server, a Metalink description, or a provider's folder link), Switch
  provider is not offered for that source, and a switch requested through the API is refused as
  *Unsupported Request*. A single torrent, including one with many files, and a single link
  (including one link of a download made of several links) can still be switched. Switching an
  individual file to another of its own sources is unaffected.
- **A link shared with another unfinished download cannot be switched.** When DownloadPulse has
  recognised that a link of one download is the same source as another unfinished download's and
  serves both from one, that link's provider cannot be switched; the request is refused as
  *Unsupported Request*, also when the sharing is recognised while the switch is being made. A
  download that is a single torrent is switched as a whole and is not affected by this rule.
- **Automatic promotion of a prepared backup is narrow.** DownloadPulse moves a torrent to a backup
  another provider has already prepared only for a download made of a single torrent, only to the
  first backup that is ready, and never while the download is paused, after you have chosen its
  files, after it has been split into files, after its download has started, or when it was routed
  by the provider you prefer anyway. Backups are prepared only by providers that support it for
  torrents: AllDebrid, Debrid-Link, Real-Debrid and Premiumize (Prepare Backup Torrents on by default,
  once the provider itself is enabled); TorBox only when you turn
  it on, because TorBox's limits on new and active torrents are restrictive. Usenet, the direct
  sources (HTTP(S), FTP/SFTP, SCP, rsync, WebDAV), Metalink and Media Downloads never prepare
  backups.
- **A question waiting for your answer holds up the rest of that download.** While one part of a
  download is asking for input (a password, a sign-in or another answer), no other part of the same
  download starts anything new until you answer. This includes switching another part's provider:
  the switch is accepted and that part's earlier download stops, but it starts again on the
  provider you chose only after the question is answered. Other work of that download that was
  already running keeps running. Other downloads are not affected.
- **Cancelling one volume of a multi-part archive can make its extraction fail.** If you cancel one
  file of a download and that file is a volume of a split archive (for example `part02.rar`), the
  download still finishes once its remaining files are complete, but extraction of that archive
  fails because a volume is missing. The download is shown as completed with *Extraction failed*,
  the delivered volumes are kept, and nothing is overwritten or deleted. Retry downloads it again
  and extracts again.
- **Not every switch can keep what was already downloaded.** Only aria2 and rsync can continue a
  partly downloaded file from data another source delivered. Switching a file to a source that Media
  Downloads or the Usenet service (SABnzbd) would download starts it again from the beginning, and
  DownloadPulse asks you to confirm before it discards progress; if the progress changes after you
  confirmed, nothing is switched and you are asked again. After a provider has given up, automatic
  failover to another provider happens only before the source's files have been created.
- **Sonarr and Radarr see DownloadPulse as a qBittorrent or SABnzbd client, with these limits:**
  - Through the qBittorrent connection, a failed download is shown as *error*, which Sonarr and
    Radarr treat as a warning and never blocklist. Only API-token sign-in is supported (not the
    qBittorrent login/cookie sign-in), a torrent is added as one magnet link or one `.torrent` file
    (an http(s) link to a torrent is refused),
    torrents that are BitTorrent v2-only are refused, and options DownloadPulse does not support (such
    as changing a category, share limits, priority or forced start) are refused rather than ignored.
  - Through the SABnzbd connection, a failed download is reported as *Failed* (so the release is
    blocklisted and another is searched for) unless the cause is one you can fix without a new
    release: a provider's or download engine's credentials, configuration, availability or account
    limits, DownloadPulse's own storage, or a Delivery Profile problem. Those are reported as *Paused*.
    A completed download that cannot be imported yet is reported as *Verifying*.
  - A submitted `.torrent` can be at most 16 MiB and an NZB at most 8 MiB. Each submission is one
    item; the SABnzbd connection accepts uploaded NZBs only (adding by URL is refused). The native
    external-client API (`/api/external/v1`) takes at most 100 links per submission.
  - A Delivery Profile whose DP Download Path is outside the Download Folder keeps offering its
    categories, but new downloads to it are refused (`profile_root_outside_downloads`) until its path
    is moved back inside.
- **Very large downloads are bounded.** A file manifest can list at most 20,000 entries (paths up to
  1,024 characters), a Metalink description at most 10,000 files and 20,000 sources (16 MiB), a
  WebDAV scan at most 10,000 files by default, and an rsync listing 16 MiB. A source beyond these
  limits is refused rather than downloaded in part. Switching the provider of a torrent with
  hundreds of files takes noticeably longer than an ordinary switch.
- **Work grows with the number of files in one transfer.** DownloadPulse opens a fresh database
  connection for each step it takes, and many steps are taken file by file, so the engine's work in
  each cycle grows with how many files a transfer has. In one measured case, a transfer of 133
  files took about 3,000 database connections per engine cycle. That is an observation of that
  transfer, not a rate DownloadPulse guarantees or bounds.
- **Two mirror links of one file can each use the provider.** When a file is submitted through two
  mirror links (two separate links, not one item with alternative sources), each link can create its
  own resource at a debrid provider before DownloadPulse recognises them as the same file. This can
  use more of the account's quota and leave a duplicate at the provider; only one copy is
  downloaded and kept locally.
- **Some provider refusals end the download instead of trying another provider.** Real-Debrid's
  "file not allowed" (code 28) and Debrid-Link's `infringingFile` are treated as a permanent
  failure of the content, so the download fails instead of being handed to another provider.
  (Real-Debrid's code 35, by contrast, does hand over to the next provider.)
- **Live updates after a lost connection.** If the browser's live connection fails after it has
  worked once, the page marks itself as not live and tries to reconnect every 10 seconds, re-reading
  what it shows when it reconnects; it does not switch to periodic refreshing in the meantime. Only a
  page whose very first connection fails refreshes on a timer instead. Reloading the page restores
  live updates as soon as the server is reachable.
- **A browser that stops reading live updates.** When a browser stops reading its live updates (for
  example a suspended tab), DownloadPulse stops sending to it once it is 100 updates behind and keeps
  at most two pending messages for it, so it never holds up other browsers or grows memory. Its
  network connection itself can stay open until the browser or the network closes it.
- **aria2 downloads write each file at its final location.** aria2, and rsync with Partial
  Transfers on, write the file at its final path while it downloads; the Usenet service, Media
  Downloads and rsync with Partial Transfers off (or rebuilding from other material) already
  download privately and move the finished file into place. A general staged, engine-owned download with an atomic move into place on verified
  completion (`STAGED-MATERIALIZATION-001`) is not implemented in 1.0.0. A file
  whose download cannot be proven to have produced its content (for example an unproven empty
  file) is rejected and removed rather than reported complete, so where a file is written in
  place it can exist briefly at its final path before DownloadPulse retires it.
