# ReadMeABook: qBittorrent and SABnzbd wire behaviour

Source: https://github.com/kikootwo/ReadMeABook @ `b095c05a947979ffac7e56a0d005d645da9cf7c5` (main, 2026-11-16, package 1.3.0).
Paths below are relative to `src/lib/`.
Checked against the DownloadPulse dialect files as of 2026-11-28 03:20.

## qBittorrent (`integrations/qbittorrent.service.ts`, `qbs` below)

**Authentication: cookie only, no Bearer.**
- Login is `POST /api/v2/auth/login` with form fields `username` and `password`, plus `Referer` and `Origin` headers and HTTP Basic of the same credentials (qbs:217-248).
- Login needs a 2xx with a `Set-Cookie` header. Without one it throws (qbs:259-271). The body is not checked.
- The cookie is replayed as `Cookie` (qbs:203-205).
- **Auth-optional mode**, when the username and password are both empty, skips the login (qbs:167, 211-215). But the axios instance is still created with `auth:{username:'',password:''}` (qbs:186-196), so every call sends `Authorization: Basic Og==`.
- There is no API-key option and no way to set custom headers. A 403 makes it log in again and retry once (qbs:347-354).
- **Result: it cannot authenticate to a Bearer-only dialect.** DP answers Basic with a 401 challenge, and a missing credential with 401, or 403 in open mode.

**Calls, in order:**
- **Connection test:** login, then `GET /api/v2/app/version` (qbs:905-936).
  - In auth-optional mode the version call is the whole connectivity test, so it must succeed.
  - The setup-wizard variant is at qbs:941-1052.
- **Before each add, the category step** (qbs:577-663). It runs only for a category RMAB owns: the default `readmeabook`, or its recorded `ownedCategory` (utils/download-category.ts:24-27).
  - `GET torrents/categories`. The reply must be a JSON object keyed by exact name (qbs:55-59, 592-598).
  - If the category is missing: `POST torrents/createCategory` with `category` and `savePath=<download dir>` (qbs:605-617).
  - If its savePath differs from RMAB's download dir: `POST torrents/editCategory` (qbs:628-640).
  - When the category is ensured, the add sends `autoTMM=true`. When it isn't, the add sends `autoTMM=false` and `savepath` (qbs:49-51, 321-323).
- **Presence check before the add:** `torrents/info?hashes=<v1>` and `<v2>`, then one unfiltered list. The list must be HTTP 200 and a JSON array, or nothing is added (qbs:376-384, 409-423; integrations/torrent-probe.ts:26-31).
- **Magnet add** (qbs:463-481): form fields `urls` (single), `category`, `autoTMM`/`savepath`, `paused=false`, `ratioLimit=-1`, `seedingTimeLimit=-1` and `tags=audiobook` (qbs:1166-1173).
- **.torrent add** (qbs:544-567): multipart field `torrents`, filename `<v1>.torrent`, type `application/x-bittorrent`, with the same fields.
- **How an add is accepted** (integrations/qbittorrent-ids.ts:53-70):
  - Either the text `Ok.`,
  - or JSON with `success_count===1`, `failure_count===0`, `pending_count===0` and exactly one `added_torrent_ids` entry equal to the v1 or v2 hash.
  - On a 409 it checks presence again: if the torrent is there, it is taken over; if not, it throws (qbs:362-369, 390-395, 426-431).
- **Status polling:** `torrents/info?hashes=<id>`. A not-found result is retried three times (qbs:675-702, 1180-1211).
  - Fields read: hash, infohash_v1, name, size, progress, dlspeed, downloaded, eta, state, category, save_path, content_path, completion_on, added_on, seeding_time, ratio (qbs:1260-1290).
  - Done: the `*UP`/`stoppedUP` states map to seeding (qbs:1295-1327).
  - Failed: `error` and `missingFiles`.
- **Finding the finished files:** `content_path`, falling back to `save_path/name` (qbs:1268).
  - It must sit at or under `save_path`, or the monitor waits for it to be relocated (processors/monitor-download.processor.ts:136-175).
  - Then remote-to-local path mapping is applied (same file, 177-205).
- **Removal:** `POST torrents/delete` with `hashes=<id>` and `deleteFiles=true` (qbs:800-826). It is called from the seeding cleanup when the requirement is met (processors/cleanup-seeded-torrents.processor.ts:279), and on request delete or cancel.
  - The seeding requirement uses `seeding_time` and `ratio` (utils/seeding-policy.ts:37-59).
- **Post-import category:** `POST torrents/setCategory`. A failure is only logged as a warning (processors/post-import-category.ts:74; qbs:873-898).
- **Admin actions:** `torrents/pause`, `torrents/resume` and `torrents/files` (qbs:746-847).
- **Version checks:** none.

**Calls the dialect doesn't answer (404):** auth/login, app/version, torrents/editCategory, torrents/pause, torrents/resume, torrents/files.
**Declined with 409:** setCategory, and createCategory for an unknown category.

**Response requirements the dialect fails:**
- Authentication, as above.
- **Every add is refused with 409.** It always carries either `autoTMM=true` or a non-empty `savepath`, and DP refuses both (`arr_qbittorrent.py` `_add`, the savepath/autoTMM checks).
- `torrents/info` is missing seeding_time, added_on, completion_on, dlspeed, downloaded and tags. A seeding time limit therefore never fires, and ownership of legacy rows can't be proven.
- What matches: the JSON add receipt matches `acceptedAddId` exactly, and a completed DP job (`stoppedUP`, with `content_path` under `save_path`) satisfies the relocation check.

## SABnzbd (`integrations/sabnzbd.service.ts`, `sab` below)

**Authentication:** the `apikey` parameter, taken from the client's `password` field (sab:1215-1222).
- GET calls send it in the query (sab:191-197 and the others).
- **`addfile` sends it, together with `mode`, as multipart body fields** (sab:600-616).

**Calls:**
- **Connection test:** `mode=queue`, which must have no `status:false` and no `error` (sab:180-217), then `mode=version`, which must return a `version` (sab:254-268).
- **Category sync** before every add, and at startup:
  - `mode=get_config` (sab:278-305). `categories` must include a `*` entry or it throws (integrations/sabnzbd-categories.ts:35-37).
  - Then `mode=set_config&section=categories&keyword=<cat>&dir=<dir>`, whose reply is not checked (sab:379-498).
- **Submit:** always `addfile`, never `addurl`. RMAB fetches the NZB itself (sab:521-578).
  - It is a POST to `/api` with an empty query.
  - Multipart field `nzbfile` (filename from Content-Disposition or the URL, else `download.nzb`; type `application/x-nzb`).
  - Other fields: `mode=addfile`, `cat`, `priority` (-1/0/1/2), `pp=3`, `output=json` and `apikey` (sab:600-610).
  - Success is a non-empty `nzo_ids`. On `status:false` it throws the error text (sab:618-631).
  - It then checks whether the new job was set aside as a duplicate: if it is queued and not Paused, nothing more happens (integrations/sabnzbd-duplicates.ts:170-202).
- **Polling:**
  - Queue: `mode=queue` (sab:734-755). Status is matched by substring (sab:1066-1083).
  - History: `mode=history&limit=100`, then `nzo_ids=<id>&limit=20`, then the same with `archive=1` (sab:698-729, 765-790). A history status containing `completed` or `failed` decides the result (sab:1115-1131).
  - Finished files are in `storage`.
- **Acknowledge after organize:** `mode=history&name=delete&value=<id>`, without `del_files` (sab:874-895, 974-976).
- **Remove:** `mode=queue&name=delete&value=<id>&del_files=0|1` (sab:823-843).
- **Cancel:** the same call with `del_files=1`. It reads `nzo_ids` from the reply (sab:851-868).
- **Pause and resume:** `mode=pause` and `mode=resume`. Replies are not checked (sab:795-818).

**Modes the dialect doesn't answer:** set_config, pause and resume. RMAB ignores the replies to all three.

**Response requirements the dialect fails:**
- **`addfile` carries `apikey`, `mode` and `cat` only in the body.**
  - DP's `/api` authentication reads `apikey` from the query only (auth/middleware.py:337-341), so it answers `{"status":false,"error":"API Key Required"}` and RMAB throws.
  - The dialect also reads `mode` (arr_sabnzbd.py:93-94) and `cat` (arr_sabnzbd.py:145, 152) from the query only.
  - **So no RMAB NZB can be submitted.**
- `pp=3` is in the body. If DP starts parsing the body, it must not refuse `pp`, or every RMAB submission fails.
- `get_config` has no `*` category entry. Saving a client with a custom category name fails with 400 (app/api/admin/settings/download-clients/route.ts:160-167; utils/download-category.ts:117-123). The shared-category cleanup is also skipped.
- The history `completed` timestamp is missing.
- Already fixed: the `nzbfile` field name is accepted as of 03:20. The earlier revision accepted only `name`.

## Status after 1.0.9 round 3 (replayed in `test_arr_sabnzbd_adapter.py::test_readmeabook_*`)
The trip-ups above describe the tree before round 3. Now:
- `addfile` with `apikey`, `mode`, `cat`, `priority` and `pp` in the multipart body and an empty query submits. `pp` (a post-processing level) is accepted and not honored.
- `get_config` lists SABnzbd's default category `*` first, so the category sync and client save work. A submission naming `*` is refused.
- `set_config` is still not answered (RMAB ignores the reply): the category RMAB uses must be configured on a delivery profile.
- History slots carry `completed` (the delivery's commit time), and `storage` may be a folder.
- qBittorrent: unchanged, not usable (password login; `Basic Og==` answered 401).
