# Mylar3: qBittorrent and SABnzbd wire behaviour

Source: github.com/mylar3/mylar3 `master` @ `cdc94a44425b6f3f9cdb9b6e5f9d88ae2fee3316` (tag v0.8.3, 2025-08-17).

Abbreviations:
- QC: `mylar/torrent/clients/qbittorrent.py`
- LQ: `lib/qbittorrent/client.py`, the bundled python-qbittorrent, put on the path by Mylar.py:26
- RS: `mylar/rsscheck.py`
- WS: `mylar/webserve.py`
- SB: `mylar/sabnzbd.py`
- SE: `mylar/search.py`
- HE: `mylar/helpers.py`

`python3-dev` (3ea9b99730, 80 commits ahead) changes none of this wire behaviour. It only adds a `None` guard on history `script` in SB:189 and SB:199.

## qBittorrent

### Authentication: cookie only, no API-key path
- `Client(host)` first sends an unauthenticated `GET /api/v2/app/preferences` (LQ:11-32).
  - 200 sets `_is_authenticated=True`.
  - 404 raises RuntimeError.
  - Any other status sets False.
- `TorrentClient.connect` then **always** calls `login(username, password)` (QC:21-37).
  - That makes a new Session and sends `POST /api/v2/auth/login` with form `username`, `password` (LQ:92-112).
  - Only a body of exactly `Ok.` marks it authenticated. Failure is returned as text and never raised.
- If `_is_authenticated` is False, every later call raises `LoginRequired` before sending anything (LQ:70-71).
- There is no API-key option and no way to add headers. **Bearer-only dialect: not compatible.**
  - An authenticating reverse proxy that injects `Authorization: Bearer` would work only if DownloadPulse also answered `GET app/preferences` with 200, which it does once the header is injected.
  - The login POST would still not return `Ok.`. That is harmless in that case, because `_is_authenticated` is already True from the probe.

### Calls, in order (RS:1431-1450 → QC:59-154)
1. Connect: `GET app/preferences`, then `POST auth/login` (above).
   - The test button also calls `GET /api/v2/app/version`, whose body is logged as the version (QC:33-35, LQ:122-127, WS:8345-8358).
2. Duplicate check: `GET /api/v2/torrents/properties?hash=<lowercase hash>` (QC:80-83, LQ:164-170).
   - A truthy 2xx body means "already exists", and the add is aborted.
   - A non-2xx means "not present".
3. Add (LQ:272-323): `POST /api/v2/torrents/add`, multipart.
   - A `.torrent` goes in file part `torrents`.
     - The **filename is the full local path** string (LQ:318-319). It is built in RS:1127-1134, and `.torrent` is appended only when the indexer link does not already end in `torrent`.
     - No part Content-Type is sent.
   - A magnet goes in field `urls` (LQ:291-295).
   - Optional fields (QC:89-99):
     - `category` (QBITTORRENT_LABEL)
     - `savepath` (QBITTORRENT_FOLDER)
     - `paused=true` (LOADACTION 'pause')
   - Success is any 2xx, and the body is ignored (LQ:79-90).
4. Optional force start: `POST /api/v2/torrents/setForceStart` with form `hashes=<h>&value=true` (QC:119-125, LQ:614-623).
5. After `sleep(5)`: `GET torrents/properties?hash=` again, reading `total_size`, `save_path` and `addition_date` with `[]` (QC:129-151).
6. Then `GET /api/v2/torrents/files?hash=`, using `files[0]['name']` when there is one file (QC:137-142, LQ:188-194).
7. Any exception makes the snatch return `"fail"` (RS:1446-1450).
8. There is no status polling and no removal over the API.

## SABnzbd

### Authentication
- The connection test sends `GET /api?mode=version` **without an apikey** (WS:7450-7458).
- Submission POSTs the key as a **form field** together with `mode` (SB:45-49).
- Queue, history and delete send the apikey as a **query** parameter (SB:43, 90, 124, 179, 331).
- Nothing is sent with `ma_username` or `ma_password`. sabparse.py scrapes the SAB web UI only to discover the key.

### Calls
1. Test, and startup when SAB_VERSION is unset (WS:7421-7507, mylar/__init__.py:413-416):
   - `GET /api?mode=version`: `version = json['version']`, falling back to the raw body text.
   - Then `GET /api?mode=get_config&section=misc&output=json&keyword=api_key&apikey=K`. This **requires `config.misc.api_key`**, and Mylar overwrites its stored SAB_APIKEY with that value (WS:7495-7506).
2. Submit (SE:3533-3566 → SB:41-76): `POST /api` with a form body.
   - Fields: `apikey`, `mode=addurl`, `name=<Mylar's own URL>/api?apikey=…&cmd=downloadNZB&nzbname=…`, `cmd`, `nzbname`, `output=json`, `priority` (−100/−1/0/1/−2), and `cat` if set.
   - Success requires `json['status'] is True`, and the nzo_id is `''.join(json['nzo_ids'])`.
   - **Mylar never uses addfile.**
3. Paused check: `GET /api?mode=queue&start=0&limit=5&output=json&apikey=K` reads `queue.status`. A KeyError there is not caught inside `sender` (SB:54-62, HE:3588-3597).
4. Completed-download handling (HE:3626-3627 → SB:78-146):
   - After 5 s it polls `GET /api?mode=queue&output=json&nzo_ids=<id>&category=<cat>&apikey=K`.
   - It reads top-level `noofslots` (SB:98). On real SAB this always raises KeyError, so Mylar falls back to `queue.status`, `queue.mbleft` and `queue.timeleft`.
   - It loops while status is Downloading, Idle or Queued and `mbleft > 0` (SB:110).
   - If status or mbleft is missing, the KeyError is caught (SB:142) and Mylar goes straight to the history check.
5. History check (SB:148-316): `GET /api?mode=history&failed=0&output=json&apikey=K&category=<cat>`, plus either `nzo_ids=<id>` when SAB_VERSION >= 3.2.0 or `limit=200` (SB:159-177).
   - For the matching slot Mylar reads `status`, **`script`** (eagerly, SB:189), `storage`, and `nzb_name`, `stage_log` and `bytes`.
   - Done is `Completed` or `Running`. `Failed` triggers stage_log analysis.
   - `Queued`, `Moving`, `Extracting`, `QuickCheck`, `Repairing` and `Verifying` get a retry after SAB_MOVING_DELAY. Anything else is "unhandled" (SB:283-301).
   - `storage` must be a **file** path that `os.path.isfile` finds on the Mylar host, or one remappable via SAB_TO_MYLAR/SAB_DIRECTORY (SB:205-253).
6. Acknowledge: `GET /api?mode=history&name=delete&value=<id>&output=json&apikey=K[&del_files=1]`. It requires `status is True` (SB:318-339).

## Likely trip-ups with DownloadPulse
- **qBittorrent cannot authenticate**: there is no Bearer, and the login needs `Ok.`.
  - Behind a Bearer-injecting proxy, the calls DownloadPulse does not answer are `app/version` (the test only), `torrents/setForceStart` (DownloadPulse declines it with 409, but Mylar ignores the error) and **`torrents/files`** (404, which fails the snatch).
  - DownloadPulse's `torrents/properties` returns only `hash`, `save_path` and `seeding_time`. Mylar needs `total_size` and `addition_date`, so the KeyError fails the snatch after the torrent was already submitted.
  - The filename can lack `.torrent` (RS:1131-1132), and DownloadPulse refuses that with 415.
  - `savepath` and `paused=true` each get a 409.
- **SABnzbd submission is `addurl` POSTed as a form**.
  - DownloadPulse declines addurl.
  - DownloadPulse reads `apikey` and `mode` only from the query string (`backend/auth/middleware.py:337-340`, `backend/api/arr_sabnzbd.py:88-89`), so the POST is refused with `API Key Required` before that.
  - DownloadPulse would also reject `nzbname`.
- `mode=version` is unauthenticated in Mylar, but DownloadPulse answers `{"status":false,"error":"API Key Required"}`, so Mylar records that JSON text as the version.
- `get_config` has no `misc.api_key`, so the test always reports "Invalid API Key".
- The DownloadPulse version (e.g. 1.0.8) parses as < 3.2.0, so Mylar uses `limit=200`. DownloadPulse ignores `nzo_ids` and `search` filters anyway.
- DownloadPulse's queue object lacks `status`, `mbleft` and `timeleft`. Mylar skips the download wait, finds nothing in history, retries once and gives up with "nzb removed".
  - The `nzb_monitor` paused check KeyErrors on `queue.status`.
- DownloadPulse's history slots lack `script` (a KeyError on a matching slot leads to `{'status': False}`), `stage_log` and `nzb_name`.
- `storage` must be a file, not a folder.

## Status after 1.0.9 round 3 (replayed in `test_arr_sabnzbd_adapter.py::test_mylar3_*`)
The "likely trip-ups" above describe the tree before round 3. Now:
- The key and every parameter are read from a POST form body as from the query: `addurl` POSTed as a form submits. `nzbname` and `priority` are accepted.
- `mode=version` is answered without a key, with the fixed compatibility version `5.1.3`. At that version Mylar3 would filter history by `nzo_ids` (>= 3.2.0) and ask `mode=status` for `completedir` when remapping (>= 3.4.0); both are answered. **But Mylar3 records the version only after a successful Test**, which needs `misc.api_key` (next point). So a Mylar3 without a version stored from a real SABnzbd keeps its version-unknown branches (`limit=200`; the remap ends at "file not found"). With CDH off (recommended) neither is used.
- `get_config` still has **no `misc.api_key`**: a credential is never returned in configuration. Mylar3's Test reports "Invalid API Key provided" and keeps its configured key; nothing is blocked.
- The queue carries queue-level `status`, `mb`, `mbleft` and `timeleft`, derived from the slots. While an item's size is unknown, `mbleft` is `0.00`, so CDH's wait ends early (no size is invented).
- History slots carry `script` (`"None"`), `stage_log` (`[]`), `nzb_name` and `completed`. `storage` is a file only for a single-file delivery.
- Recommended use: CDH off (`SAB_CLIENT_POST_PROCESSING=False`) with the Folder Monitor on the delivery folder.
- qBittorrent: unchanged, not usable (password login only).
