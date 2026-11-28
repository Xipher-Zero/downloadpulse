# Questarr: qBittorrent and SABnzbd wire behaviour

Source: https://github.com/Doezer/Questarr @ `99f3028f000b6f27148341a3e22d3b2956dd05a1` (main, 2026-11-26, package 1.6.0). This is the right project: owner Doezer, described as an "*Arr-inspired game manager". The other search hits are Home Assistant cards, docker wrappers and forks.
Paths below are relative to `server/downloaders/` unless they name another directory.
Checked against the DownloadPulse dialect files as of 2026-11-28 03:20 (`arr_qbittorrent.py` at 03:19, `arr_sabnzbd.py` at 03:20).

## qBittorrent

**Authentication: cookie only, no Bearer.**
- Login is `POST /api/v2/auth/login` with form fields `username` and `password` (qbittorrent.ts:1357-1382).
- Login succeeds on a 2xx with an empty body or `Ok.` (1385-1397). The client then takes the `SID`, `QBT_SID` or `SID_*` cookie (1407) and sends it back as `Cookie` (1511-1513).
- Login is skipped when the username or password is blank (1351-1355). The client then sends no credential at all.
- There is no API-key option and no way to set custom headers. The only headers it builds are `User-Agent` and `Cookie` (1506-1513).
- A 401 or 403 makes it log in again and retry once (1536-1565). Any other non-2xx except 409 throws (1567-1570).
- **Result: it cannot authenticate to a Bearer-only dialect.**

**Calls, in order:**
- **Connection test** (90-99): login, then `GET /api/v2/app/version`. The body text is only displayed (1334-1337).
- **Submit, step 1: URL add**, always tried first (295-314).
  - Form fields: `urls` (one value), `savepath` if one is configured, `category` (default `games`, shared/schema.ts:364), `paused=false|true` and `tags=questarr-add-<uuid>`.
  - A JSON reply is read only when its Content-Type is JSON (327-340). It succeeds if `success_count>=1`, or if `pending_count>=1` with `failure_count==0`. The hash comes from `added_torrent_ids[0]` (352).
  - A text reply of `Ok.` or empty counts as accepted (414-418). `Fails.` is handled as a duplicate.
  - **Any 409 is treated as success "already exists", with no id** (419-428).
  - A non-2xx reply for an http URL falls back to an upload (519-531).
- **Submit, step 2: .torrent upload** (676-736).
  - Multipart field `torrents`. The filename comes from the indexer's Content-Disposition, or is `torrent.torrent` (541, 617-623). Content type is `application/x-bittorrent` (687).
  - Other fields: `savepath`, `category`, `paused`, and `tags` only on a fallback retry (692-705).
  - Success is JSON `success_count>=1` or a non-empty `added_torrent_ids`, or the text `Ok.`/empty (749-776). A 409 is again treated as success (868-878).
  - It then checks `GET torrents/info?hashes=<hash>`, which must list the torrent (821-854).
- **After an add** (best effort, 151-181): `POST torrents/removeTags`, and `POST torrents/setForceStart` only when `initialState` is `force-started`.
- **Locating a torrent:**
  - By tag with `torrents/info?tag=` (207-212). A server that ignores the filter is detected through each item's `tags` field (56-67).
  - Otherwise by recency with `?sort=added_on&reverse=true` (223-269).
- **Status polling:** `GET torrents/info?hashes=<h>` (921-945) and `GET torrents/info` (1066-1084).
  - State mapping (1232-1290):
    - seeding: `*UP` states and `checkingUP`
    - completed: `pausedUP` and `stoppedUP`
    - paused: unknown states such as `moving`
    - error: `error` and `missingFiles`
  - `progress==1` promotes the status (1284-1290).
  - The cron counts a download as done when it is completed or seeding, or at progress>=100 unless it is unpacking or repairing (server/cron.ts:1524).
- **Finding the finished files** (947-1064): `GET torrents/properties`, `GET torrents/files` and `GET torrents/trackers`, all with `?hash=`. Any error makes the whole call return null (1060-1063).
  - The import path is `save_path` plus the common top-level folder of the file names (utils.ts:457-473).
  - With no details, the download is set to `manual_review_required` (server/cron.ts:1569).
- **Removal:** `POST torrents/delete` with `hashes` and `deleteFiles` (1112-1127). Auto-delete after import uses `true` (server/services/ImportManager.ts:1079).
- **Pause and resume:** `torrents/pause` and `torrents/resume` (1086-1110). It never uses stop/start.
- **Free space:** `app/preferences`, then `app/free_space?path=`, then `sync/maindata?rid=0`, then `transfer/info`. Each failure is ignored (1129-1230).
- **Version checks:** none.

**Calls the dialect doesn't answer (404):** auth/login, app/version, torrents/files, torrents/trackers, torrents/removeTags, torrents/pause, torrents/resume, app/free_space, sync/maindata, transfer/info.
**Declined with 409:** setForceStart, which matters only when configured.

**Response requirements the dialect likely fails:**
- Authentication, as above.
- `app/version` returns 404, so the connection test fails.
- DP's add returns 409 for a savepath, an unknown category or a duplicate. Questarr turns each of those into a silent success with no hash.
- `torrents/files` returns 404, so imports never get a path.
- `checkingUP` counts as complete in Questarr.
- `tags`, `added_on`, speed and peer fields are missing.

## SABnzbd

**Authentication:** an `apikey` query parameter on every call. The key is the downloader's `username` field (sabnzbd.ts:116-131; shared/schema.ts:1245-1247). The URL is `<urlPath>/api`. This works with DP.

**Calls:**
- **Connection test:** `GET /api?mode=version&output=json`. The reply needs a truthy `version` (266-283, 305-316).
- **Submit:** always `addfile`, never `addurl`. Questarr fetches the NZB itself (355-362).
  - It is a POST with query `mode=addfile`, `nzbname=<title>`, `cat=<category|games>`, `priority=0`, plus `password` when an archive password is resolved (378-383).
  - The multipart field is `name`, with filename `<title>.nzb` and type `application/x-nzb` (387-395).
  - A reply of `status:true` takes `nzo_ids[0]`. An error containing "duplicate" counts as success (318-345).
- **Polling the queue:** `mode=queue` (424-513).
  - It reads `queue.slots[]` (`nzo_id`, `filename`, `status`, `percentage`, `mb`, `mbleft`, `timeleft`, `cat`, `avg_age`), `queue.speed` and `queue.diskspace1` (772-789).
  - Status matching is case-insensitive (463-491). Unknown statuses count as downloading.
- **Polling the history** (535-598):
  - Calls, in order: `mode=history&nzo_ids=<id>`, then `limit=1000`, then both again with `archive=1`.
  - `status` must be exactly `Completed` or `Failed` (611-621).
  - Finished files are in `storage`, falling back to `path` with incomplete swapped for complete (643-669).
- **Removal:** `mode=queue&name=delete&value=<id>`, never with `del_files`. The reply must have `status:true` (750-770).
- **Pause and resume:** `mode=pause` and `mode=resume`. The reply must have `status:true` (712-748).

**Modes the dialect doesn't answer:** pause and resume, which return `status:false`.
**Likely failures:**
- `password` is refused, so a grab with an archive password fails.
- A DP queue slot at 100% with status Verifying or Grabbing counts as complete (server/cron.ts:1524), but no storage is found yet.
- `avg_age`, `speed`, `diskspace1` and the history `path` are missing.
- `nzo_ids` and `archive` are ignored, and `limit` is capped at 500.
- An earlier revision of the dialect refused `nzbname`, which would have blocked every Questarr NZB. The current code accepts it.
