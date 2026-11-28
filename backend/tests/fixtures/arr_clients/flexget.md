# FlexGet: qBittorrent and SABnzbd wire behaviour

Source: github.com/Flexget/Flexget `develop` @ `881fc079ba0f47eaa67ab7a34ec44477278c9bb9` (2026-11-24, 3.22.15.dev; latest release v3.22.14).
Files: `flexget/plugins/clients/qbittorrent.py` (QB), `flexget/plugins/output/sabnzbd.py` (SAB), `flexget/plugins/output/download.py` (DL).
Dependency: qbittorrent-api v2026.11.0 @ `d8e371cf` (pinned `~=2026.8`, pyproject.toml:122), used only by `from_qbittorrent`.

## qBittorrent (output plugin `qbittorrent`)

### Authentication
- `api_key` option sets `Authorization: Bearer <key>` on the session (QB:128-129). No login call follows (QB:133-137).
- It was added in commit 1c12f3bb34 on 2026-10-14. The first release containing it is **v3.22.4**: v3.22.3 is 2 commits behind it, v3.22.4 is 5 ahead.
- With api_key, the only auth failure FlexGet detects is a 401 or 403 on `app/webapiVersion`, which raises PluginError (QB:133-137).
- With username and password, FlexGet POSTs `/api/v2/auth/login` with form `username`, `password` and keeps the SID cookie in the `requests.Session` (QB:138-147).
  - Success is `response.ok` (QB:86). Commit 7ce7c00089 (2026-05-13) changed that from requiring the body `== 'Ok.'`.
- With no credentials, login is skipped (QB:122, 133-148).
- **Bearer-only dialect: compatible** with FlexGet >= v3.22.4 when `api_key` is set.

### Calls, in order
1. `GET /api/v2/app/webapiVersion` (QB:94-103).
   - The body is ignored.
   - Any status other than 404 counts as v2. A 404 falls back to `GET /version/api` and the v1 paths (QB:105-112).
   - The version is never compared.
2. If there are no api_key and both username and password are set: `POST /api/v2/auth/login` (QB:138-147).
3. For each accepted entry, if it has a string `torrent_info_hash`: `GET /api/v2/torrents/info?hashes=<lowercase hash>` (QB:151-191, 337-340).
   - It needs status 200 and a JSON list (QB:177-187).
   - A non-empty list means the torrent is already present, and the entry is **silently skipped** (QB:187-189).
4. Add a `.torrent`: `POST /api/v2/torrents/add`, multipart (QB:193-210).
   - The file part is `torrents`, an open file object (QB:198-200).
   - The filename is the temp file's basename: an md5 hex digest of the URL with **no `.torrent` extension** (DL:279-281, 319).
   - No part Content-Type is sent.
   - The other fields are parts with no filename (QB:198).
5. Add a magnet: `POST /api/v2/torrents/add`, multipart with `urls=<magnet>` plus the same fields (QB:212-228).
6. Fields (QB:246-310):
   - `savepath` (config `path`) and `downloadPath` (`incomplete_path`).
   - `label` **and** `category`, both set to the config `label` (QB:265-268).
   - `tags`.
   - `paused=true` **and** `stopped=true` when `add_paused` (QB:278-281).
   - `skip_checking`, `upLimit`, `dlLimit`, `ratioLimit`, `seedingTimeLimit`, `inactiveSeedingTimeLimit`.
7. Success is any 2xx, and the body is ignored (QB:83-92). A non-2xx calls `entry.fail` (QB:208, 226).
8. There is no status polling and no removal: the plugin is fire-and-forget.

### `from_qbittorrent` input plugin (qbittorrent-api)
- With an api_key, every request carries Bearer and nothing logs in (qbittorrentapi request.py:927-928, auth.py:92-98). A 403 is not retried (request.py:629).
- `POST /api/v2/torrents/info` with **form** fields (torrents.py:1311-1330).
- `POST /api/v2/torrents/files` with form `hash=` (torrents.py:691-705, 2719-2721).
- Fields read with `[]` (QB:429-456): `name`, `magnet_uri`, `size`, `infohash_v1`, `infohash_v2`, `num_seeds`, `num_leechs`, `ratio`, `category`, `state`, `eta`, `added_on`, `completion_on`, `content_path`, `download_path`, `save_path`, `dlspeed`, `upspeed`, plus `files[].name`.

## SABnzbd (output plugin `sabnzbd`)
- Authentication: config `key` is sent as the **query** parameter `apikey` (SAB:51-52).
  - Config `username` and `password` are sent as query `ma_username` and `ma_password` (SAB:61-64).
- The only call is `GET <config url><urlencode(params)>` (SAB:91-94). The config URL is used verbatim, e.g. `http://h:8080/sabnzbd/api?`.
  - `mode=addurl`, `name=<nzb URL>` and `nzbname=<entry title>` are always sent (SAB:80-89).
  - `mode=addlocalfile` with `name=<entry location>` is used for `file://` URLs (SAB:85-87).
  - Optional: `cat`, `script`, `pp`, `priority` (SAB:53-60, 75-79).
  - **No `output` parameter** is sent, and FlexGet never uses `addfile`.
- Success means the body text does not contain `error` (case-insensitive) (SAB:103-106).
  - `status` and `nzo_ids` are never parsed.
  - A transport error or an HTTPError calls `entry.fail('sabnzbd unreachable')` (SAB:95-101).
- There is no connection test, version check, polling or removal.

## Likely trip-ups with DownloadPulse
- **The .torrent filename has no extension.**
  - DownloadPulse's intake requires a filename ending in `.torrent` (backend/external/intake.py:122-123, 154-155) and answers `415 invalid_source`.
  - FlexGet's upload name is `md5(url)` with no extension, so **every .torrent upload is refused**. Magnets pass.
- A category is required: FlexGet sends `category` only when `label` is configured, otherwise DownloadPulse answers 409.
- `path` or `incomplete_path` sends `savepath` or `downloadPath`, which get a 409. `add_paused` sends `paused=true` and `stopped=true`, which also get a 409.
- Duplicate check: `info?hashes=` returns DownloadPulse's job for that hash, so a resubmitted hash is silently skipped. That matches qBittorrent's behaviour.
- `from_qbittorrent`:
  - It POSTs `torrents/info` with form fields, but DownloadPulse reads only query parameters, so the form filters are ignored.
  - It reads `magnet_uri`, `num_seeds`, `num_leechs`, `added_on`, `completion_on`, `download_path`, `dlspeed` and `upspeed`, which DownloadPulse does not emit. The result is a KeyError.
  - It calls `torrents/files`, which DownloadPulse does not answer (404).
- SABnzbd: FlexGet only uses `addurl` and `addlocalfile`.
  - DownloadPulse declines `addurl` with `{"status":false,"error":...}`, and FlexGet fails the entry because the body contains "error".
  - DownloadPulse would also reject `nzbname`, which FlexGet always sends.
  - **Incompatible.**
