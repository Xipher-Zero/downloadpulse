# *arr Compatibility: the SABnzbd Dialect

Sonarr and Radarr can use DownloadPulse as a **SABnzbd download client**, and so
can any other application that targets the supported part of SABnzbd's API with
an API key (1.0.9: e.g. FlexGet, LazyLibrarian and Questarr; see §2 and §6). The
dialect is a translation over the native external-client contract
(`EXTERNAL_CLIENT_PROTOCOL.md`); it is not a second downloader, and there is no
application-specific behavior.

> *arr owns its submissions and its interest in the result.
> DownloadPulse owns acquisition, transfers, execution and files.

Owners in the code:

- `backend/api/arr_sabnzbd.py`: SABnzbd wire syntax and nothing else.
- `backend/external/arr.py`: the translation any download-client dialect shares
  (removal, output location, the query-key paths).
- `backend/external/service.py`: every decision (jobs, live submission, the
  visible view, withdrawal, acknowledgment, delivery).
- `backend/auth/middleware.py`: verification of the API key.

## 1. Setup

1. **Token.** An Admin issues an Integration token for an Integration account
   (`POST /api/accounts/{id}/tokens`).
   - One token per *arr instance gives each its own client and its own items.
   - One token shared by several instances is **one client**: they see each
     other's items. Tell them apart by category.
   - Rotating a token (`succeeds`) keeps every item and `nzo_id`.
   - Revoking it refuses the next call and withdraws nothing.
2. **Delivery profile.** An Admin adds a profile (`PUT /api/external/profiles`):
   - `categories`: the *arr category (`tv`, `movies`). The match is exact, as *arr
     compares it.
   - `clients`: the token's client ID.
   - `source_kinds`: `nzb` for uploaded NZBs (`addfile`, what *arr sends),
     `nzb_link` for NZB links (`addurl`). Each is permitted separately: a profile
     with `nzb` alone refuses `addurl`.
   - `local_root`: where DownloadPulse's completed downloads lie (the download
     folder or beneath it).
   - `import_root`: the same directory as *arr sees it, if *arr mounts it
     elsewhere.
3. **Download client in *arr.** Settings → Download Clients → **SABnzbd**:
   - **Host / Port**: DownloadPulse.
   - **URL Base**: blank. *arr then calls SABnzbd's own `/api?mode=…`, which
     DownloadPulse answers. `/api/sabnzbd` still works as URL Base, for
     installations configured that way; it reaches the same endpoint.
   - **API Key**: the token.
   - **Category**: the profile's category.
   - Leave **Use SSL** to match your listener.
4. **Filesystem.** *arr must be able to read the completed files at the path
   DownloadPulse reports (next section). DownloadPulse copies, links and moves
   nothing.

### Paths: one set of files, two points of view

DownloadPulse and *arr usually run in different containers or hosts and see the
**same** completed files under **different** paths. Four settings are
involved; they are not interchangeable:

| Setting | Where | What it is |
|---|---|---|
| **Download Folder** | DownloadPulse → Settings → Downloads | Where DownloadPulse writes every download, in DownloadPulse's own filesystem view (for example `/download`). |
| **DP Download Path** | Integration Delivery Profile (Settings → Users & Access) | The same directory, or one beneath the Download Folder, as DownloadPulse sees it. |
| **External Import Path** | the same Integration Delivery Profile | That **same directory as *arr sees it**. DownloadPulse replaces the DP Download Path prefix with it and keeps the rest of each path (the release folder and file names). Empty means *arr sees the same path DownloadPulse does. |
| **Root Folder** | *arr → Settings → Media Management | *arr's **final library** (for example `/movies`). It is **not** a download path; never point it at the Download Folder. |

Each completed job is reported to *arr as one folder named after the
submitted NZB file, without `.nzb` (for example `Release.Name.2026.1080p-GRP/`),
never after a file inside it (an `.nfo`, `.par2` or `info.txt`), beneath the
External Import Path. The files in it keep their own names. A second job
with the same name gets its own folder. *arr's Completed Download Handling then imports from
there into its Root Folder, moving or copying (hardlinking) the files as its
own settings say.

A path is only a name: both sides must actually **mount the same storage**,
and *arr's user must be able to **traverse** every directory down to the files
and **read** them (and write, for a move-style import). Typing a path creates
no mount and grants no permission.

**Recommended: translate once, in DownloadPulse.** An illustrative example --
these host paths are examples, not defaults:

| | DownloadPulse container | Radarr (another host) |
|---|---|---|
| Storage | `/download` (bind mount) | `/Volumes/SABnzbdDATA/AriaNG Downloads` (network share of the same disk) |
| Setting | Download Folder `/download`; profile DP Download Path `/download`; External Import Path `/Volumes/SABnzbdDATA/AriaNG Downloads` | no Remote Path Mapping |
| A finished file | `/download/Release.Name.2026.1080p-GRP/Release.Name.2026.1080p-GRP.mkv` | reported and imported as `/Volumes/SABnzbdDATA/AriaNG Downloads/Release.Name.2026.1080p-GRP/Release.Name.2026.1080p-GRP.mkv` |

**Alternative: an *arr Remote Path Mapping.** Use it only when the profile does
not translate (External Import Path empty) and *arr cannot see DownloadPulse's
path. In *arr → Settings → Download Clients → Remote Path Mappings:

- **Host**: exactly the Host configured for the DownloadPulse download client;
- **Remote Path**: DownloadPulse's path (the DP Download Path, e.g. `/download/`);
- **Local Path**: where *arr sees that directory.

Configure **one** of the two, not both: a mapping applied on top of an
already-translated path no longer matches anything. Changing either setting
needs no redownload: DownloadPulse reports the new path on *arr's next poll.

### After the import

*arr removes a completed item from its download client once it has imported
it (Completed Download Handling with "Remove Completed"). That removal is
DownloadPulse's **acknowledgement** of the delivery. Its effect:

- The transfer and its history stay in DownloadPulse.
- If *arr moved the files out, DownloadPulse removes the **empty** folder it had
  created for them -- only once every claim on that transfer is a delivery
  its client has acknowledged, and only if the folder is empty at that
  moment. It deletes no file and never empties anything: a copy-style import,
  a hardlink import or any leftover file keeps the folder and everything in
  it. Another client's or an operator's own request for the same transfer
  keeps it too.
- An item *arr imported but never removed is not acknowledged: its folder
  stays, and the item leaves *arr's history at the profile's Retention.
- Folders from before this behaviour, and folders of transfers acknowledged
  before it existed, are left as they are.

### Troubleshooting

| Symptom | Check |
|---|---|
| Queue shows **Downloaded — Waiting to Import**, or *arr reports `No files found are eligible for import in /download/...` | *arr is looking at DownloadPulse's own path. Set the profile's External Import Path to the directory as *arr sees it (or add a Remote Path Mapping), then let *arr poll again. No resubmission is needed. |
| The reported path is right but *arr still cannot import | From *arr's host, list the reported folder: the share or mount must be present, and *arr's user must be able to enter every directory and read the files (write, for a move). |
| A folder exists but holds no video, or an unexpected file type | Look at the files in the folder: *arr imports only media it recognises. This is the posting's content, not a path problem. |
| The download client test fails with `404` | No usable integration yet: the profile needs a category, `nzb` among its Source Types, and an active token of an authorized client (above). |
| Jobs never appear in *arr's queue | The *arr category must match a category of a profile that authorizes this token's client. |
| Completed downloads stay in *arr's queue | Enable Completed Download Handling and "Remove Completed" in *arr; until it removes them, the deliveries are not acknowledged. |
| An empty folder remains after import | It is kept if another client or an operator's own request still needs the transfer, if anything is left in it, or if the delivery was not acknowledged. DownloadPulse never deletes the folder's contents. |

*arr's **Test** checks:

- the version: the dialect's fixed SABnzbd compatibility version (below);
- the key;
- that the category exists, with no sorting and no pre-check.

### Not Found until it is usable

Both paths of this dialect answer `404 Not Found` — to every caller, with or
without a key — until DownloadPulse has at least one usable SABnzbd integration:
a delivery profile with a category, permitting `nzb` or `nzb_link` (`links` does not count), that lists a client
holding an active Integration token (not revoked, of an enabled Integration
account). There is no switch: an Admin configures Integration Accounts and
Integration Delivery Profiles in Settings → Users & Access, and the dialect
appears or disappears with them on the next request — issuing, rotating or
revoking a token, disabling an account, or editing or removing a profile.

- A `404` here does not mean DownloadPulse is down. *arr's Test reports it as a
  failed connection; check the profile and token first.
- The qBittorrent dialect is exposed or hidden on its own, by its own source kinds.
- Exposure authenticates nobody: every request still needs its own token, and
  sees only its own client's categories and jobs.
- Revoking the last qualifying token withdraws nothing; the jobs stay.

### The compatibility version (1.0.9)

`mode=version` answers `5.1.3`, the SABnzbd release whose API this dialect is
qualified against (`api.arr_sabnzbd_protocol.SABNZBD_VERSION`). It is the
dialect's **protocol compatibility identity**, not a capability claim and not
DownloadPulse's release number:

- Clients choose calls by it. LazyLibrarian and Mylar3 filter by `nzo_ids`
  above 3.2.0 (below it, by `search` or a long `limit`); Mylar3's path remapping
  asks `mode=status` above 3.4.0 (`fullstatus` below); Sonarr, Radarr and Lidarr
  treat every version from 2.0.0 the same (Test fails below 0.7.0, warns on
  pre-check below 1.1.0). Every call those branches select at 5.1.3 is answered.
  (Mylar3 records the version only after a successful Test, which needs
  `misc.api_key`, never returned here (§6). So a Mylar3 that never connected to a
  real SABnzbd keeps its version-unknown branches: history by `limit=200`, and
  its path remapping ends at "file not found". The recommended Mylar3 setup,
  Completed Download Handling off, uses neither.)
  DownloadPulse's own release number (1.x) read as a SABnzbd version would
  select the oldest branches, and a later DownloadPulse release could silently
  change what every client does.
- It is fixed, owned by the dialect, and changes only when the dialect is
  deliberately requalified against a newer SABnzbd API (inventory, client
  version gates, this document).
- What the dialect answers is still only what DownloadPulse's own state
  supports: the version unlocks no fabricated figure (no speed, disk, server,
  script or stage data; see §2 and §4).
- DownloadPulse's own interfaces (`/api/version`, `/api/health`, the UI) keep
  reporting DownloadPulse's release version.

### The key: query string or form body

SABnzbd reads every parameter, `apikey` among them, from the query string or a
POST form body (url-encoded or multipart) alike. *arr sends the key as the
`apikey` query parameter; Mylar3 POSTs `addurl` as a url-encoded form and
ReadMeABook POSTs `addfile` as multipart with an empty query, both with the key
in the body. All are the same credential, the Integration token.

- DownloadPulse verifies it exactly as a Bearer token, and **only** on the two
  exact paths of this endpoint: `/api` and `/api/sabnzbd/api`. Nothing beneath
  `/api/` (DownloadPulse's own API) accepts it, in the query or a body, and
  neither does `/api/` or the qBittorrent dialect.
- A Bearer header carries it too. Any other `Authorization` scheme (Basic) is no
  credential here: it neither authenticates nor conflicts.
- **One key per request.** Every key presented (header, query, body, or the
  same position twice) must be the same: two different keys are refused ("API
  Key Incorrect"), never chosen between, and nothing is admitted.
- **The body is read only when needed, once, and bounded.** A key in the header
  or query is verified first, so a wrong one is refused with its body unread. A
  body is read only for a POST form, under this endpoint's own ceiling (the NZB
  limit plus framing, enforced before authentication, declared or streamed),
  with at most 32 fields, one file and 1 MB per non-file field. The one parse
  (`api.arr_sabnzbd_protocol`) serves both the authentication boundary and the
  dialect; nothing is buffered twice.
- **Keyless modes.** `version` and `auth` are answered to a request presenting
  no key, as SABnzbd answers them (Mylar3's Test sends `version` without one).
  They are answered at the authentication boundary from the dialect's own
  answers: the request stays anonymous and reaches no routed action and nothing
  of any client. A key that *is* presented is still verified. While the dialect
  is hidden (above) they are `404` like every other request.
- No session cookie, password or open-mode access authenticates there.
- DownloadPulse does not log request lines (`uvicorn.access` is held at WARNING),
  and its log sanitizer redacts `apikey=`.
- A reverse proxy in front of DownloadPulse logs URLs by default, exactly as it
  would for a real SABnzbd. Exclude the query string from its access log, or
  connect *arr to DownloadPulse directly on the private network.

## 2. Calls answered

| `mode` | Answer |
|---|---|
| `version` | `{"version": "5.1.3"}`: the fixed compatibility version (§1). Keyless |
| `auth` | `{"auth": "apikey"}`: the key is how this endpoint authenticates. Keyless |
| `get_config` | SABnzbd's default category `*` first (`dir` empty, SABnzbd's own form for `complete_dir`), then the categories this client may submit under. Each category's `dir` is its profile's `import_root`, and `complete_dir` is their common root. No sorters, no `pre_check`. History retention is `days-delete` with the shortest profile retention, in days. **No `api_key` or `nzb_key`**: a credential is never returned in a configuration response, not even the caller's own |
| `get_cats` | `{"categories": ["*", ...]}`: `*` first, as SABnzbd lists it, then the same categories, sorted |
| `status`, `fullstatus` | `{"status": {"completedir": <complete_dir>}}`: the folder `get_config` names (*arr's, for a relative `complete_dir`; Mylar3's path remapping, once it has a recorded version, §1). No other status figure: DownloadPulse has none of SABnzbd's speed, disk, server or warning figures, and none is invented |
| `addfile` (POST, multipart part `name` or `nzbfile`) | `{"status": true, "nzo_ids": ["job_…"]}`, given only once the job and its one demand are durable |
| `addurl` (GET or POST; `name` = the NZB's http(s) link) | The same, for the native `nzb_link`: DownloadPulse fetches the link itself (below) |
| `queue` | The client's unfinished NZB items (uploaded or linked) |
| `history` | The client's completed and failed NZB items (never a torrent the same client submitted through the qBittorrent dialect) |
| `queue&name=delete`, `history&name=delete` | See §5 |

`queue` and `history` take `start`, `limit`, `cat`/`category`, and SABnzbd's
filters `nzo_ids` (a comma list) and `search` (part of the name, any case). With
a filter, `noofslots`/`noofslots_total` and the page are the filtered ones.
Other filters (`failed_only`, `status`, `priority`, `archive`,
`last_history_update`) are ignored: the full listing is a valid answer.

Every parameter may be in the query string or a POST form body (§1). A name
given more than once with **different** values (in both, or twice in one) is
ambiguous and refused ("`<name>` is given more than once with different
values"), never resolved by position; the same value twice is that value.
(SABnzbd itself takes the query's value for some names and fails on others; a
refusal is the deterministic form.) A file part is taken only by `addfile`.

Refusals are SABnzbd's own `{"status": false, "error": "…"}` with HTTP 200.
That is the form *arr reports: for example "API Key Incorrect", "API Key
Required", or a refused submission with its native code.

Submission parameters, `addfile` and `addurl` alike:

- `cat` or `category` (required): selects the delivery profile, as below.
  SABnzbd's default `*` (or none) is no category of DownloadPulse's and is
  refused, never mapped to one.
- `nzbname`: the job's name as the client lists it (`filename` in the queue,
  `name` in the history): the native display name. It renames nothing on disk.
- `priority`: `-2` (add paused) is refused; any other value is accepted and
  orders nothing. DownloadPulse owns its queue.
- `pp` (1.0.9): a SABnzbd post-processing level (`-1` or empty, the category
  default; `0`–`3`) is accepted and, like `priority`, not honored:
  DownloadPulse's own extraction setting decides what a delivery holds.
  ReadMeABook always sends `3`. Any other value is refused.

Declined explicitly, with nothing changed:

- `script`, `password` on a submission: a script would be code DownloadPulse
  runs for the client, and an archive password a secret it would apply;
  DownloadPulse owns both for its own work;
- `addlocalfile`: a file path on the server is never read for a client;
- pause, resume (global or per item), priority, retry, `change_cat`,
  `set_config` (ReadMeABook ignores its reply), and every other mode;
- a file in any multipart field other than `name` or `nzbfile`.

## 3. Submission

**`addfile`:**

1. The upload is received whole.
2. It is bounded by the native external upload ceiling, **8 MB**. A larger NZB is
   refused with `source_too_large`; the request body is refused at the boundary
   beyond that.
3. A file name without the `.nzb` suffix (a temporary file's) is given it; the
   name says nothing about the bytes, which the NZB reader judges below. A
   `*.nzb` name is kept exactly as sent.
4. It is submitted as the native `nzb` source kind (`ExternalClients.submit_live`).
5. The existing staged-input owner stores it.
6. The existing NZB reader validates it **before admission**.
7. The canonical NZB request admits it.

A refused or malformed posting is discarded and admits nothing.

**`addurl` (1.0.9):** the link in `name` is submitted as the native `nzb_link`
source kind. The dialect fetches nothing: the native intake normalizes the link
(http or https only; no username or password in it), and the existing NZB-link
ingress fetches it -- every hop and redirect judged by the one network-safety
owner, streamed into the staged-input owner under its ceiling -- and the NZB
reader validates it before admission. A link to an address on the local
network (e.g. Prowlarr or NZBHydra on the LAN) follows DownloadPulse's standing
local-network policy, as every external submission does: with **Local Network
Connections** off it is refused (`destination_blocked`); with it on, an
external client cannot answer the confirmation, so it is refused
(`local_network_confirmation_required`) -- unless **Skip Local Connection
Confirmation** is on, in which case it is fetched and admitted. The link's query
(often an indexer's key) is sent as given to fetch it and never shown back; what
is kept is the fetched NZB and a name (from the link's path, or the name the
server gave the file). The job is then the same
as an uploaded NZB's: it is listed in the queue and history, delivered, removed
and acknowledged the same way.

**Retry identity (best-effort, not exactly-once).** SABnzbd's `addfile` carries
no request ID, and *arr resubmits a release later when a reply is lost.

- DownloadPulse therefore treats an identical submission as the same job: the same
  client, the exact same NZB bytes, the same category and the same filename.
  This holds **only while that job is still live**: not withdrawn, failed,
  acknowledged or expired.
- It then answers the same `nzo_id` and creates no second demand. Concurrent
  identical submissions resolve to one job.
- Once the job has left the client's view, the same NZB is a new job.
- An indexer that serves different bytes for the same release produces a
  different identity, and so a second job.
- Nothing is normalized and no time window applies.
- `addurl` likewise: the same client, the same normalized link and the same
  category is the same job while it is live.

This accommodates the missing request ID. It is not a promise of exactly-once
submission.

## 4. Queue and history

The item is the native **job**; `nzo_id` is its ID. It is stable from queue to
history, across restarts, provider switches and consolidation. A transfer ID is
never exposed.

| Native job | SABnzbd status |
|---|---|
| accepted / resolving | `Grabbing` |
| queued, input required | `Queued` |
| downloading, or served by shared work | `Downloading` |
| verifying, material not yet verifiable after a restart | `Verifying` |
| finalizing (extraction) | `Extracting` |
| paused (by DownloadPulse) | `Paused` |
| completed, with a delivery available now | history `Completed`, `storage` = its location |
| completed, not importable now | history `Verifying` (not a failure) |
| failed | history `Failed`, `fail_message` = `DownloadPulse: <reason>`; *arr's Failed Download Handling may blocklist the release and search again. This is every failure, as before, except the obstructions in the next row |
| failed, positively an obstruction an operator clears with the release never at fault: an acquisition failure of the provider's or executor's credentials, configuration, availability or account limits, or of DownloadPulse's own storage; or a delivery-side reason (an undeliverable profile, material removed after acquisition, extraction outputs not recorded or attributable, nothing selected) | history `Paused` (not a failure): *arr keeps waiting and blocklists nothing; the same `nzo_id` continues after the operator's Retry or fix. A failure of the source or content (including the Usenet service's own failure once its retries are spent), a security refusal, a failed finalization or shared transfer, or one without a recorded reason stays `Failed` |
| withdrawn, acknowledged, expired | absent |

Further rules:

- **Global pause.** When processing is globally paused, `queue.paused` is true
  and the queue's `status` is `Paused`.
- **Queue-wide figures (1.0.9).** SABnzbd's queue-level `status` (`Paused`,
  `Downloading` while any item is downloading, else `Idle`), `mb` and `mbleft` (the sums of the
  slots' own, so an unknown size adds nothing) and `timeleft` (the longest of
  the slots' own estimates: when the last item is done; `0:00:00` unknown).
  Mylar3's Completed Download Handling waits while `mbleft` is above zero: an
  item whose size DownloadPulse does not yet know reads `0.00` and ends that
  wait (§6).
- **Progress is the bar DownloadPulse shows.** Sonarr and Radarr draw their queue
  bar from `mb` and `mbleft` alone (`100 - mbleft / mb * 100`); they parse
  `percentage` but never read it. While a job is downloading and nothing is
  verified yet, DownloadPulse's own primary bar is the current execution's
  figure, so:
  - with the executor's exact byte counters (native Usenet: SABnzbd's own `mb`
    / `mbleft` for the running job), `mb` and `mbleft` carry them and *arr's
    bar moves with DownloadPulse's;
  - with only an estimate, or no in-flight figure, `mb` and `mbleft` read
    `0.00`: *arr draws no bar rather than an invented one;
  - once anything is verified, or past acquisition (repair, unpack),
    `percentage` is verified material and `mb`/`mbleft` read `0.00`.

  `percentage` always mirrors the same figure. A NZB's declared size is never
  used, so verified material's byte measurement (the artifacts' declared sizes,
  which the qBittorrent dialect carries) is not carried here, and no total is
  derived from a percentage.
- **Time left.** `timeleft` is the job's `estimate` (`H:MM:SS`): DownloadPulse's
  own figure from its one estimate owner, never computed here. With no number it
  reads `0:00:00`, SABnzbd's unknown form. *arr parses `timeleft` as a
  non-optional `H:M:S` / `D:H:M:S` time span and refuses anything else
  (`SabnzbdQueueTimeConverter`), so no other unknown representation exists.
  SABnzbd itself reports `0:00:00` when it has no estimate. Speed is not part of
  the contract. The qBittorrent
  dialect carries the same effective figure and exact bytes in its own fields
  (`size`, `progress`).
- **Completed means verified.** A job is Completed only when its whole delivery
  is committed and re-verified at that poll.
- **Retry of completed work.** When an operator retries or reacquires a job's
  completed, not yet removed, download, the item returns to the queue (its
  status follows the work, for example `Grabbing` or `Downloading`) under the
  same `nzo_id`, and is Completed again only once the work completes and is
  re-verified. An item *arr already removed stays removed.
- **`storage`** is the single delivered file, or the one folder holding every
  delivered file beneath the import root. Extraction outputs are the recorded
  final set. A folder is never reported as a file.
- **Further history fields (1.0.9).** `completed`: the delivery's commit time
  (Unix), for a Completed item; `0` (unknown) otherwise. `nzb_name`: the
  uploaded NZB's file name (empty for a link). `script`: SABnzbd's `"None"`
  (DownloadPulse runs no client script). `stage_log`: empty (no SABnzbd
  post-processing stages run). No `download_time`/`postproc_time`.
- **Shared folder.** A multi-file delivery lying loose in the import root has no
  folder of its own. It reads `Verifying` rather than offering other jobs' files.

## 5. Removal and `del_files`

Removal is decided by the item's condition. `del_files` and *arr's "delete data"
never authorize DownloadPulse to delete anything.

| Item | Effect |
|---|---|
| Unfinished, only this client needs the work | The job's demand is withdrawn. The core cancels the transfer and, needed by nobody, removes it from the ordinary Downloads and Dashboard lists (its soft delete: history and provenance stay), each step atomically against demand that arrives meanwhile. Only DownloadPulse's own incomplete material is reclaimed. At a provider, every resource DownloadPulse created or adopted for the transfer -- its route's and each prepared backup's -- is removed by a durable, retryable cleanup; a resource it only observed, or one another transfer still holds, is kept. A provider inventory that still lists a removed resource never brings the work back. |
| Unfinished, others need the work | Only this client's demand is withdrawn; the work continues. |
| Completed, or completed and since retried by an operator | The delivery is acknowledged. DownloadPulse keeps the transfer and its history; once every claim on the transfer is acknowledged, an empty folder DownloadPulse created for it is removed (see "After the import"). |
| Failed | The demand is withdrawn. The core's failure policy applies. |
| Another client's or an unknown ID | Skipped silently: the answer is the same either way. |

Two consequences:

- When *arr removes a completed download with "delete data", **it deletes the
  files itself**. They are ordinary files in a directory it can write.
- An imported file that was moved or deleted is downstream consumption. It is
  never treated as a failure and never reacquired.

## 6. Not supported

- `addlocalfile` (a server-side file path).
- A credential in `get_config` (`misc.api_key`, `nzb_key`). Mylar3's Test
  requires `misc.api_key` and reports "Invalid API Key provided" without it; it
  then keeps its own configured key, and submission and polling work.
- `set_config` (ReadMeABook creates its own category only when it is missing:
  configure the category on a delivery profile).
- Mylar3's Completed Download Handling for items whose size is unknown while
  they download (most debrid and Usenet acquisitions until the executor starts):
  Mylar3 ends its wait when `mbleft` is `0.00` and gives up if the item is not
  yet in history. With a multi-file delivery it also cannot import (it needs
  `storage` to be a file). Use Mylar3's Folder Monitor on the delivery folder
  with "Completed Download Handling" off: Mylar3 then only submits.
- A link on the local network unless the local-network settings allow it
  without confirmation (above), and NZBs compressed with gzip or bzip2.
- Archive passwords and scripts per submission; a post-processing level is
  accepted and not honored.
- NZBs over 8 MB.
- Client-held pause, priority or queue order.
- Per-category paths chosen by *arr.
- Any qBittorrent or torrent dialect (a later phase).

## 7. Live verification (after deployment only)

The deterministic suite (`backend/tests/test_arr_sabnzbd_adapter.py`) replays
the recorded upstream requests and checks every response against *arr's parsing
rules. It does not run Sonarr or Radarr. After deployment:

1. Issue a token, add a profile with `source_kinds` including `nzb`, and add
   DownloadPulse as a SABnzbd client in Sonarr.
2. **Test** must pass. A wrong key must report "API Key Incorrect".
3. Grab one release:
   - the item appears in Activity → Queue;
   - it is imported from `import_root` on completion;
   - with Remove Completed on, it disappears from history.
   DownloadPulse's transfer stays completed.
4. Remove a queued item in *arr. DownloadPulse cancels it only when no other client
   needs it.
5. Repeat with Radarr (`movies`).
