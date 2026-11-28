# AutoBangumi: qBittorrent wire behaviour (it has no SABnzbd client)

Source: https://github.com/EstrellaXD/Auto_Bangumi @ `a091029c252077cf286c4f375b6cfe7b85193bdd` (main, "Merge pull request #1166 from EstrellaXD/4.0-dev", 2026-11-19, backend 4.0.1).
Paths below are relative to `backend/src/module/`.
Checked against the DownloadPulse dialect files as of 2026-11-28 03:20.
AutoBangumi has no SABnzbd support: `downloader/client/` holds only qb, aria2 and mock.

## Authentication: cookie only, and login cannot be skipped

- Login is `POST /api/v2/auth/login` with form fields `username` and `password` (downloader/client/qb_downloader.py:155-158). The SID cookie is kept by one long-lived httpx client (qb_downloader.py:100-114).
- Success is a 200 with a body starting `Ok`, or a 204 (qb_downloader.py:164-169).
- `Fails` or a 401 counts as bad credentials. It is not retried, and the client is latched until the settings change (qb_downloader.py:170-181; downloader/download_client.py:280-290, 321-335).
- A 403 counts as an IP ban (qb_downloader.py:182-186). Anything else is retried three times, 5 s apart.
- Every connection goes through `auth()` (download_client.py:311-321, 363-368). The connection check is just that login (checker/checker.py:52-80).
- A 403 on a later call triggers one single-flight re-login (qb_downloader.py:219-245).
- There is no API-key option, no Bearer support and no way to set custom headers.
- **Result: it cannot authenticate to a Bearer-only dialect.**

## Calls

- **Setup wizard:** `GET /`. The body must contain "qbittorrent" or "vuetorrent". It then logs in (api/setup.py:255-285).
- **Submit** (qb_downloader.py:404-507; download_client.py:457-524):
  - Form fields:
    - `savepath=<root>/<Title (year)>/Season N`, always sent (downloader/path.py:122-152)
    - `category=Bangumi` (download_client.py:502)
    - `paused=false`, `stopped=false`, `autoTMM=false`, `contentLayout=NoSubfolder`
    - `tags=ab:<id>`
    - `urls`: a magnet, or several joined with `\n`
  - Files go in the multipart field `torrents` with filename `torrent.torrent`. A list goes as `torrents_0`, `torrents_1`… with filenames `torrent_<i>.torrent`. The type is `application/x-bittorrent`.
  - **How the reply is read:**
    - `200 Ok.` means added.
    - A 200 or 202 with a JSON `success_count` (or `pending_count`) that is truthy means added (qb_downloader.py:448-463).
    - Otherwise it is a duplicate only if every hash is already in `torrents/info?hashes=a|b` (qb_downloader.py:381-389). If not, it raises.
    - **A 409 on a file upload is always taken as a duplicate.** On a magnet, only when the hash is present (qb_downloader.py:479-492).
- **Polling:**
  - `torrents/info` with `filter=completed&category=Bangumi`, the default (download_client.py:376-383; manager/renamer.py:780).
  - Also with no filter (manager/renamer.py:783-785) and with `tag=` (qb_downloader.py:273-294).
  - AB does not map states itself: it relies on the server's `filter=completed`. Paused and stopped are matched locally by state prefix.
  - The existence check is `torrents/info?hashes=<h>` (qb_downloader.py:296-316).
- **Finished files and renaming:** files are never located on disk. They are renamed in place inside the client.
  - `GET torrents/files?hash=` returns names. A status of 300 or more counts as an empty list (qb_downloader.py:318-330; manager/renamer.py:838-840).
  - Title and season are parsed from the segments of `save_path` (downloader/path.py:82-101).
  - `POST torrents/renameFile` with `hash`, `oldPath` and `newPath`. Success is a 2xx and then `newPath` appearing in `torrents/files`. A 409 means the destination exists (qb_downloader.py:567-615).
  - `POST torrents/addTags` with `tags=ab:renamed` (qb_downloader.py:643-647).
  - `POST torrents/setCategory` with `BangumiCollection`. On a 409 it calls `createCategory` with an empty `savePath`, then `setCategory` again (qb_downloader.py:629-641, 267-271; manager/renamer.py:916).
- **Other calls:**
  - `POST torrents/setLocation` when a series path changes (qb_downloader.py:623-627; manager/torrent.py:254)
  - `POST rss/setRule` (qb_downloader.py:617-621; manager/torrent.py:267)
  - `POST torrents/stop` or `torrents/start`, falling back to `pause`/`resume` on a 404 (qb_downloader.py:534-565)
  - `POST torrents/delete` with `hashes=a|b` and `deleteFiles`. Success is any status under 300 (qb_downloader.py:518-532)
  - `POST auth/logout`, whose errors are ignored (qb_downloader.py:253-265)
- **Version checks:** none. It adapts to the reply shape: `Ok.`, JSON, 204, 409, or a 404 on stop/start.

## Calls the dialect doesn't answer, and requirements it fails

**Not answered (404):** `/` (wizard only), auth/login, auth/logout, torrents/files, torrents/renameFile, torrents/addTags, torrents/setLocation, rss/setRule, torrents/stop/start/pause/resume.
**Declined with 409:** setCategory, and createCategory for `BangumiCollection`.
**Ignored parameters:** `filter`, `tag`, and `tags`/`contentLayout` on add.

**Likely failures:**
1. The login is mandatory and there is no Bearer, so it never connects.
2. `savepath` is always set, so DP returns 409. AB records a file upload refused that way as a **duplicate**, a silent loss that is never retried. A magnet refused that way is recorded as failed.
3. The category `Bangumi` must exist as a DP category.
4. Season collections send several magnets or files in one request. DP answers 400 ("exactly one"). A one-element file list sent as `torrents_0` is accepted as of 03:19.
5. `filter=completed` is ignored, so unfinished jobs reach the renamer.
6. DP returns no `tags` field, so the `ab:` markers are lost.
7. DP's `save_path` is the profile root, so AB parses the wrong series title and season.
8. Without `torrents/files` and `renameFile`, AB's core rename feature cannot work at all.
