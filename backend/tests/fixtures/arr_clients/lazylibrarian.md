# LazyLibrarian: qBittorrent and SABnzbd wire behaviour

Source: gitlab.com/LazyLibrarian/LazyLibrarian `master` @ `2fffdd55984530c6f2adae7224052e662dce4c3f` (2026-11-28).

Abbreviations:
- QB: `lazylibrarian/qbittorrent.py`
- LIB: `lib/qbittorrent.py`
- SAB: `lazylibrarian/sabnzbd.py`
- DM: `lazylibrarian/downloadmethods.py`
- DC: `lazylibrarian/download_client.py`

## qBittorrent

### Authentication
- `get_client()` builds a new `Client` before **every** operation, logs in, then requires a truthy `GET app/webapiVersion` (QB:37-72).
- Login (LIB:189-224) depends on the configuration:
  - With user and password set: `POST /api/v2/auth/login` with form `username`, `password`. Success is a body of `Ok.` **or** status 204. Anything else raises WrongCredentialsError.
  - With either one empty: no login and no credentials (LIB:211-213).
  - With `QBITTORRENT_NOAUTH`: no login, and the user and password are sent as **HTTP Basic** (LIB:206-209).
- Any 403 triggers a re-login and a retry, up to 3 times, unless NOAUTH is set (LIB:172-174).
- There is no API-key or Bearer option. **Bearer-only dialect: not compatible.** The only workaround is a reverse proxy that injects `Authorization: Bearer`, with NOAUTH set or empty credentials.

### Calls, in order
1. On every operation: `POST auth/login` (when configured), then `GET /api/v2/app/webapiVersion`.
   - `raise_for_status` applies, the body must be truthy, and the version is not compared (QB:63-71, LIB:103-108, 149-187).
2. Test: `check_link` additionally sends `GET /api/v2/app/version` (QB:419-431).
3. Add, using the arguments from `get_args` (QB:672-694):
   - Always `paused='False'` or `'True'`.
   - `savepath` if QBITTORRENT_DIR is set.
   - `category` if a label is set.
   - `ratioLimit` and `seedingTimeLimit` from provider options.
4. A `.torrent` add is `POST /api/v2/torrents/add`, multipart (QB:615-640, LIB:450-473).
   - File part `torrents` from raw bytes, so requests names the file `torrents`, **with no extension**. No part Content-Type is sent.
   - `label` is added and equals `category`.
5. A magnet or URL add (QB:643-669, LIB:420-448) sends multipart fields `urls=<link>`, a dummy part `_dummy=_dummy`, and the same arguments.
6. Add response (QB:434-462, 477-546):
   - A WebAPI 2.14+ JSON summary is classified as rejected, pending or accepted. `added_torrent_ids[0]` replaces LL's own hash when it is valid hex.
   - `Ok.` or an empty body counts as "legacy".
   - **Any 409** is treated as a duplicate (QB:32-34, 549-612). LL then looks the hash up and adopts the torrent if its category matches.
7. Confirm the add: `GET /api/v2/torrents/properties?hash=` once per second for 10 s, or 60 s if pending (QB:508-528, LIB:282-288).
   - A 404 means keep polling.
   - After that, LL scans the whole of `torrents/info` (QB:533-546).
8. Pause, only with TORRENT_PAUSED (QB:465-474, LIB:520-528): `GET app/version`, then `POST torrents/pause` or `torrents/stop`.
9. Name: `GET torrents/info?hashes=<h>` reads `name`, matching on `hash`, `infohash_v1` or `infohash_v2` (QB:82-131, 163-185; DM:980).
10. Progress: `GET torrents/info?hashes=<h>` reads `state` and `progress` (QB:248-287, DC:684).
    - Finished means **only** `stoppedUP` or `pausedUP`.
    - `error` marks the item Aborted (DC:690-693).
11. Files: `GET /api/v2/torrents/files?hash=` (QB:140-160, LIB:306-312, DC:362). A failure is non-fatal because the content check is skipped (DC:154-162).
12. Location:
    - `get_folder` reads `content_path` from `info?hashes=` (QB:188-214).
    - `get_content_path` reads it from `info?category=<label>`, matching `hash ==` the lowercase id exactly (QB:217-245).
13. Removal (QB:361-416, DC:1014, LIB:638-647):
    - `info?hashes=`, with a category check against the category recorded at snatch time. A state of `uploading` or `stalledUP` plus SEED_WAIT means keep the torrent.
    - Then `POST /api/v2/torrents/delete` with form `hashes=<hash>&deleteFiles=false|true`. A 2xx is success.

## SABnzbd
- Every call is a GET to `<host>:<port>[/<subdir>]/api?<urlencoded params>` (SAB:59-73, 196-206). The **apikey is a query parameter**.
- `ma_username` and `ma_password` are added to addurl, queue, history and delete calls when SAB_USER and SAB_PASS are set (SAB:97-100, 117-120, 130-133, 172-175).
- Test (SAB:25-48):
  1. `mode=auth`: any truthy JSON passes.
  2. `mode=version`: `json['version']` becomes the version tuple, SAB_VER.
  3. `mode=get_cats`: if SAB_CAT is set, `json['categories']` must contain it.
- Submit: `mode=addurl&output=json&name=<nzb url>&nzbname=<title>&apikey=…` plus either `category=<label>` or `cat=<use_label>`, and `maxage` (SAB:165-184; DM:195-230).
  - **LL never uses addfile.** SAB_EXTERNAL_HOST only points `name` at LL's own web server (DM:197-221).
  - Success is `status is True`, and the ID is `nzo_ids[0]`, or `'unknown'` if that is empty (SAB:221-226).
- Optional pause: `mode=queue&name=pause&value=<id>` (SAB:153-164, DM:229-230).
- Polling, for name, folder and progress (DC:296-337, 432-478, 563-623):
  - If SAB_VER > (3,2,0), filter with `nzo_ids=<id>`; otherwise with `search=<NZBtitle>`. Both use `limit=50`.
  - Queue slots: `nzo_id`, `filename`, `percentage`.
  - History slots: `nzo_id`, `name`, `status`, **`fail_message` read with `[]`**, and `storage`, which may be a file or a folder.
  - Completed with an empty fail_message means done.
  - Extracting or Fetching means 99%.
  - Failed, or a non-empty fail_message, means Aborted.
- Removal: `mode=queue&name=delete&value=<id>` then `mode=history&name=delete&value=<id>`, with `del_files=1` when removing data. The result is not checked (SAB:124-152, DC:1001-1004).

## Likely trip-ups with DownloadPulse
- **qBittorrent authentication is impossible without a proxy.**
  - The login POST would get 401 or 404, which raises WrongCredentialsError.
  - Anonymous `webapiVersion` gets 401, so `get_client` fails.
  - Basic auth via NOAUTH would not give an Integration principal.
- Behind a Bearer proxy:
  - **The .torrent filename is `torrents`**, and DownloadPulse refuses it with 415 because it requires a `.torrent` suffix (backend/external/intake.py:154-155). Magnets work.
  - An http(s) torrent URL gets 415.
  - `paused='True'`, `savepath` (QBITTORRENT_DIR) or a missing category each get a 409. **LL misreads every 409 as a duplicate** and goes looking for an existing torrent.
  - `app/version` (test and pause) and `torrents/files` get 404. The files 404 is non-fatal.
  - What works: `webapiVersion`, the JSON add summary (`added_torrent_ids` holds the v1 hash), `properties` (any truthy JSON), `info` with `state` `stoppedUP` and `content_path`, `error`, `category` and `delete`.
- SABnzbd:
  - **Submission is `addurl` only**, which DownloadPulse declines, so it is incompatible.
  - DownloadPulse would also reject `nzbname`.
  - `mode=auth` and `get_cats` get "not implemented", so the test fails whenever SAB_CAT is set. DownloadPulse requires a category, so it always is.
  - The DownloadPulse version `1.x` is treated as below 3.2.0, so LL uses `search=` plus `limit=50`. DownloadPulse ignores `search`, so items beyond the 50 newest are not found.

## Status after 1.0.9 round 3
- `mode=version` answers the fixed compatibility version `5.1.3` (no `v` prefix, which `versiontuple` would read as 0). LL therefore filters by `nzo_ids` with `limit=50` (above 3.2.0) instead of `search`; both filters are answered.
- `get_cats` lists `*` first, as SABnzbd does; LL's category check is unaffected.
