"""The SABnzbd download-client dialect for Sonarr and Radarr.

Wire syntax only: ``GET|POST /api?mode=…`` -- SABnzbd's own path, which
Sonarr and Radarr call with URL Base blank -- answered in SABnzbd's JSON
shapes, over the native external contract (``external.service``) and the
shared *arr translation (``external.arr``). ``/api/sabnzbd/api`` (URL Base
``/api/sabnzbd``) is the same endpoint. The client configures DownloadPulse as a
SABnzbd download client with an Integration token as its API key; the
authentication boundary verifies that key exactly as a Bearer token, on those
two exact paths only (``external.arr.QUERY_KEY_PATHS``).

Answered: ``version``, ``auth``, ``get_config``, ``get_cats``, ``addfile``,
``addurl``, ``queue``, ``history`` (with SABnzbd's ``nzo_ids`` and ``search``
filters) and their ``name=delete`` -- what Sonarr and Radarr call, and what other
SABnzbd clients use to connect, submit and follow their items. Everything else is
declined explicitly. Refusals are SABnzbd's ``{"status": false, "error"}``
with HTTP 200, the form *arr reports. A ``nzo_id`` is the native job ID: stable
from queue to history, across restarts and across whatever transfer serves it.
The full protocol mapping is ``docs/internal/architecture/ARR_SABNZBD_COMPATIBILITY.md``.
"""
from __future__ import annotations

import base64
from datetime import datetime
from decimal import Decimal
import math
import posixpath
from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from application.dependencies import get_application
from application.service import ApplicationService
from core.config import get_settings
from api import arr_sabnzbd_protocol as sabnzbd_protocol
from external import arr
from core.units import format_bytes
from external.intake import MAX_NZB_BYTES
from external.service import ExternalClients, ExternalRefused, client_of
from services.maintenance_gate import ApplicationMaintenanceActive
from transfers.errors import TransferError

router = APIRouter()

# The dialect's fixed protocol identity (``api.arr_sabnzbd_protocol``).
SABNZBD_VERSION = sabnzbd_protocol.SABNZBD_VERSION

_MIB = 1024 * 1024
# The most items one history or delete request names.
MAX_HISTORY_PAGE = 500
MAX_DELETE_IDS = 100
# The source kinds this dialect lists: only what it accepts (an uploaded or a
# linked NZB). A job of another kind the same client submitted in the same
# category -- a torrent through the qBittorrent dialect -- is never this
# dialect's item.
NZB_KINDS = tuple(sorted(arr.ADAPTER_SOURCE_KINDS[arr.SABNZBD]))
# SABnzbd fields a submission may not carry: a user script would be code
# DownloadPulse runs for the client, and an archive password a secret it would
# have to apply; DownloadPulse owns both for its own work. (``nzbname`` is the
# job's name as the client lists it: the native display name. ``pp``, the
# post-processing level a client asks for, is accepted as ``priority`` is and
# never honored: DownloadPulse's own extraction setting decides -- see
# ``_POST_PROCESSING``.)
_UNSUPPORTED_SUBMIT_FIELDS = ("script", "password")
# SABnzbd's ``pp`` values: -1 or empty (the category's default), 0 to 3 (none,
# +repair, +unpack, +delete). Any other is SABnzbd's category default too.
_POST_PROCESSING = frozenset({"", "-1", "0", "1", "2", "3"})
# SABnzbd's default category: always listed first, the defaults a submission
# without a category takes. DownloadPulse has none -- every submission names
# one of the client's categories -- so it is listed (as SABnzbd always lists
# it, with SABnzbd's own empty folder, meaning ``complete_dir``) and refused as
# a submission's category.
DEFAULT_CATEGORY = "*"
# SABnzbd's "no script" value, in its history slots: DownloadPulse runs none.
_NO_SCRIPT = "None"
# The multipart fields SABnzbd takes an uploaded NZB from.
_NZB_FIELDS = ("name", "nzbfile")
# SABnzbd's "add paused" priority: there is no client-held paused submission.
_PAUSED_PRIORITY = "-2"
# A native queue reason -> the SABnzbd slot status *arr reads. Each is in
# *arr's ``SabnzbdDownloadStatus``; an unknown string would fail its whole poll.
_QUEUE_STATUS = {
    "awaiting_resolution": "Grabbing", "queued": "Queued", "resolving": "Grabbing",
    "input_required": "Queued", "downloading": "Downloading", "verifying": "Verifying",
    "verifying_material": "Verifying", "finalizing": "Extracting", "paused": "Paused",
}


def _error(message: str) -> JSONResponse:
    return JSONResponse({"status": False, "error": message})


def _int(params, name: str, default: int) -> int:
    value = params.get(name)
    if value in (None, ""):
        return default
    if not str(value).isdigit():
        raise ExternalRefused("invalid_request", f"{name} must be a non-negative integer")
    return int(value)


def _category(params) -> str | None:
    value = (params.get("category") or params.get("cat") or "").strip()
    return None if value in ("", "*") else value


# SABnzbd's own path, exactly ``/api`` (URL Base blank), and the prefixed one
# (URL Base ``/api/sabnzbd``): one endpoint (``external.arr.SABNZBD_API_PATHS``).
@router.api_route("", methods=["GET", "POST"], include_in_schema=False)
@router.api_route("/sabnzbd/api", methods=["GET", "POST"])
async def sabnzbd_api(request: Request, application: ApplicationService = Depends(get_application)):
    # The query string and a POST form body alike (``api.arr_sabnzbd_protocol``):
    # parsed once -- by the authentication boundary, which read the key from it.
    wire = await sabnzbd_protocol.read(request)
    try:
        return await _answer(request, wire, application)
    finally:
        await wire.close()


async def _answer(request: Request, wire: sabnzbd_protocol.SabnzbdRequest, application: ApplicationService):
    if wire.problem is not None:
        return _error(wire.problem)
    params, mode = wire.params, wire.mode
    if mode in sabnzbd_protocol.KEYLESS_ANSWERS:
        # ``version`` (the fixed SABnzbd compatibility version, never
        # DownloadPulse's release number) and ``auth`` (by the API key): the
        # same answers the authentication boundary gives a keyless request.
        return sabnzbd_protocol.KEYLESS_ANSWERS[mode]
    if wire.upload is not None and mode != "addfile":
        return _error("Only addfile takes a file")
    principal = getattr(request.state, "principal", None)
    external = ExternalClients(application)
    try:
        client_id = client_of(principal)
        if mode == "get_config":
            return _config(client_id)
        if mode == "get_cats":
            named = sorted({entry["name"] for entry in _config(client_id)["config"]["categories"]} - {DEFAULT_CATEGORY})
            return {"categories": [DEFAULT_CATEGORY, *named]}
        if mode in {"status", "fullstatus"}:
            # The one status figure this dialect states: where completed jobs
            # are (``completedir``), the folder ``get_config`` names. No speed,
            # disk, server or warning figures: DownloadPulse has none of
            # SABnzbd's, and none is invented.
            return {"status": {"completedir": _config(client_id)["config"]["misc"]["complete_dir"]}}
        if mode == "addfile":
            return await _addfile(request, wire, external, principal)
        if mode in {"queue", "history"}:
            name = params.get("name")
            if name == "delete":
                return await _delete(application, external, principal, params)
            if name:
                return _error(f"{mode} {name} is not supported")
            if mode == "queue":
                return await _queue(external, principal, params)
            return await _history(external, principal, params)
        if mode == "addurl":
            return await _addurl(external, principal, params)
        return _error("not implemented")
    except ExternalRefused as exc:
        return _error(f"{exc.message} ({exc.code})")


def _config(client_id: str) -> dict:
    """The categories this client may submit an NZB under, each one's folder
    as the client sees it (its profile's import root). No sorting, no
    pre-check; completed deliveries leave the history after the shortest
    profile retention."""
    profiles = [profile for profile in get_settings().external_delivery.for_client(client_id)
                if arr.ADAPTER_SOURCE_KINDS[arr.SABNZBD] & set(profile.source_kinds) and profile.categories]
    roots = [profile.effective_import_root for profile in profiles]
    days = max(1, math.ceil(min(profile.retention_hours for profile in profiles) / 24)) if profiles else 7
    return {"config": {
        "misc": {"complete_dir": posixpath.commonpath(roots) if roots else "/", "pre_check": False,
                 "history_retention": "", "history_retention_option": "days-delete",
                 "history_retention_number": days},
        "categories": [{"name": DEFAULT_CATEGORY, "dir": "", "pp": "", "script": "", "priority": 0},
                       *({"name": category, "dir": profile.effective_import_root, "pp": "", "script": "",
                          "priority": 0} for profile in profiles for category in profile.categories)],
        "sorters": [],
    }}


async def _addfile(request: Request, wire: sabnzbd_protocol.SabnzbdRequest, external: ExternalClients, principal):
    """One uploaded NZB, received whole, then submitted through the native
    contract (``submit_live``). Success -- its ``nzo_id`` -- is answered only
    once the job and its one demand are durable."""
    params = wire.params
    if request.method != "POST":
        return _error("addfile requires a multipart POST")
    refused = _submission_refused(params)
    if refused is not None:
        return refused
    category, refused = _submission_category(params)
    if refused is not None:
        return refused
    upload = wire.upload if wire.upload_field in _NZB_FIELDS else None
    if upload is None:
        return _error("The NZB must be the multipart file field 'name' or 'nzbfile'")
    data = await upload.read(MAX_NZB_BYTES + 1)
    given = PurePosixPath(str(upload.filename or "").replace("\\", "/")).name
    if len(data) > MAX_NZB_BYTES:
        return _error(f"The NZB exceeds the {format_bytes(MAX_NZB_BYTES)} limit (source_too_large)")
    # The native intake takes an uploaded NZB under a ``*.nzb`` name; the file
    # part's name says nothing about its bytes (the NZB reader judges them), so
    # a name without that suffix -- a temporary file's -- is given it here. A
    # ``*.nzb`` name is kept exactly as sent (it is part of the submission's
    # identity).
    named = given.lower().endswith(".nzb")
    stem = given[:-4] if named else given
    filename = given if named else f"{stem[:250] or 'upload'}.nzb"
    job, _created = await external.submit_live(principal, {
        "category": category, "display_name": _display_name(params, stem),
        "source": {"kind": "nzb", "nzb_base64": base64.b64encode(data).decode("ascii"), "filename": filename}})
    return {"status": True, "nzo_ids": [job["id"]]}


def _submission_refused(params) -> JSONResponse | None:
    """What neither submission mode takes: a paused add, a script or an
    archive password, which DownloadPulse owns for its own work, and a ``pp``
    that is no SABnzbd post-processing level. (A valid ``pp`` is accepted and,
    as ``priority``, not honored: DownloadPulse's own extraction setting
    decides what a delivery holds.)"""
    if params.get("priority") == _PAUSED_PRIORITY:
        return _error("adding a paused job is not supported")
    for field in _UNSUPPORTED_SUBMIT_FIELDS:
        if params.get(field):
            return _error(f"{field} is not supported")
    if str(params.get("pp") or "").strip() not in _POST_PROCESSING:
        return _error("pp must be -1, 0, 1, 2 or 3")
    return None


def _submission_category(params) -> tuple[str, JSONResponse | None]:
    """The category a submission names. SABnzbd's default (``*``, or none)
    is no category of DownloadPulse's: refused, never mapped to one."""
    category = (params.get("cat") or params.get("category") or "").strip()
    if category in ("", DEFAULT_CATEGORY):
        return category, _error("A category is required: name one of this client's categories "
                                "(DownloadPulse has no default category)")
    return category, None


def _display_name(params, fallback: str = "") -> str:
    """The job's name as the client lists it: SABnzbd's ``nzbname`` when
    given, else the fallback (an uploaded NZB's file name)."""
    return (str(params.get("nzbname") or "").strip() or fallback)[:256]


async def _addurl(external: ExternalClients, principal, params):
    """A remote NZB (``name`` is its http(s) link), submitted as the native
    NZB link (``nzb_link``): the native intake normalizes it, and DownloadPulse
    itself fetches it under its network-safety owner and reads it with the
    one NZB reader before anything is admitted -- this dialect fetches
    nothing. The delivery profile must permit NZB links: one that permits
    only NZB files refuses it (``source_kind_not_permitted``). Success -- its
    ``nzo_id`` -- is answered once the job and its one demand are durable;
    the job is then listed in the queue and history as an uploaded NZB is."""
    refused = _submission_refused(params)
    if refused is not None:
        return refused
    url = str(params.get("name") or "").strip()
    if not url:
        return _error("name (the NZB's URL) is required")
    category, refused = _submission_category(params)
    if refused is not None:
        return refused
    job, _created = await external.submit_live(principal, {
        "category": category, "display_name": _display_name(params),
        "source": {"kind": "nzb_link", "url": url}})
    return {"status": True, "nzo_ids": [job["id"]]}


def _name(job: dict) -> str:
    return job["display_name"] or str((job.get("source") or {}).get("name") or "") or job["id"]


def _filters(params):
    """SABnzbd's item filters a client may narrow a listing with: ``nzo_ids``
    (a comma list) and ``search`` (part of the name, any case). ``None`` when
    neither is given."""
    ids = {item.strip() for item in str(params.get("nzo_ids") or "").split(",") if item.strip()}
    search = str(params.get("search") or "").strip().casefold()
    if not ids and not search:
        return None
    return lambda job: (not ids or job["id"] in ids) and (not search or search in _name(job).casefold())


async def _listing(external: ExternalClients, principal, params, *, settled: bool, start: int, limit: int | None):
    """The client's visible items of this dialect (``external.visible``), one
    page: as listed, or -- with a filter -- every visible item read page by
    page, the filter applied, then the page taken, so the total and the page
    are the filtered ones."""
    category, keep = _category(params), _filters(params)
    if keep is None:
        return await external.visible(principal, settled=settled, category=category, start=start,
                                      kinds=NZB_KINDS, **({"limit": limit} if limit else {}))
    matched, offset, first = [], 0, None
    while True:
        page = await external.visible(principal, settled=settled, category=category, start=offset,
                                      limit=MAX_HISTORY_PAGE, kinds=NZB_KINDS)
        first = first or page
        matched.extend(job for job in page["jobs"] if keep(job))
        offset += len(page["jobs"])
        if not page["jobs"] or offset >= page["total"]:
            break
    return {**first, "jobs": matched[start:start + limit] if limit else matched[start:], "total": len(matched)}


async def _queue(external: ExternalClients, principal, params) -> dict:
    start, limit = _int(params, "start", 0), _int(params, "limit", 0)
    listing = await _listing(external, principal, params, settled=False, start=start, limit=limit or None)
    slots = []
    for index, job in enumerate(listing["jobs"], start=start):
        progress = job.get("progress") or {}
        # DownloadPulse's own primary figure (``effective``): the in-flight
        # execution while nothing is verified yet, else verified material.
        effective = progress.get("effective") or {}
        percent = effective.get("percent", progress.get("percent"))
        # *arr draws its progress bar from ``mb``/``mbleft`` alone
        # (``percentage`` is parsed but never read): they carry the
        # executor's own exact byte counters when DownloadPulse shows exactly
        # those, else SABnzbd's unknown form -- never verified material's
        # measurement, whose total is the artifacts' declared sizes (a NZB's
        # declared size is not what it delivers). Time left is DownloadPulse's
        # own estimate (the job's ``estimate``, from the one estimate owner),
        # else SABnzbd's unknown form; none is invented here.
        executor_bytes = effective.get("source") == "execution"
        total = effective.get("total_bytes") if executor_bytes else None
        completed = effective.get("completed_bytes") if executor_bytes else None
        mb, mbleft = (("%.2f" % (total / _MIB), "%.2f" % (max(0, total - (completed or 0)) / _MIB))
                      if isinstance(total, int) and total > 0 else ("0.00", "0.00"))
        slots.append({
            "index": index, "nzo_id": job["id"], "filename": _name(job), "cat": job["category"],
            "status": _QUEUE_STATUS.get(job["reason"], "Downloading"), "priority": "Normal",
            "mb": mb, "mbleft": mbleft, "timeleft": _timeleft(job.get("estimate")),
            "percentage": str(int(percent or 0)),
        })
    # SABnzbd's queue-wide figures, from the slots' own: the queue's state
    # (``Downloading`` only while an item is downloading, as SABnzbd says it),
    # what is known to remain (only executor-counted bytes; an unknown size
    # adds nothing, never an estimate), and the time until its last item is
    # done (the longest of DownloadPulse's own estimates, else unknown).
    paused = bool(listing["globally_paused"])
    known = [(Decimal(slot["mb"]), Decimal(slot["mbleft"])) for slot in slots]
    seconds = [_seconds(slot["timeleft"]) for slot in slots]
    return {"queue": {"paused": paused, "status": "Paused" if paused else (
                          "Downloading" if any(slot["status"] == "Downloading" for slot in slots) else "Idle"),
                      "mb": "%.2f" % sum(mb for mb, _left in known), "mbleft": "%.2f" % sum(left for _mb, left in known),
                      "timeleft": _timeleft({"seconds": max(seconds, default=0)}),
                      "noofslots": len(slots), "noofslots_total": listing["total"], "slots": slots}}


def _seconds(timeleft: str) -> int:
    hours, minutes, seconds = (int(part) for part in timeleft.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def _timeleft(estimate) -> str:
    """SABnzbd's ``timeleft`` (``H:MM:SS``) from a job's estimate; its
    unknown form, ``0:00:00``, when there is no number."""
    seconds = (estimate or {}).get("seconds")
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
        return "0:00:00"
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


async def _history(external: ExternalClients, principal, params) -> dict:
    start = _int(params, "start", 0)
    limit = min(_int(params, "limit", 60) or MAX_HISTORY_PAGE, MAX_HISTORY_PAGE)
    listing = await _listing(external, principal, params, settled=True, start=start, limit=limit)
    slots = []
    for job in listing["jobs"]:
        # ``nzb_name``: the NZB's file name when the client uploaded one (a
        # link's NZB has none of its own here). ``script``: SABnzbd's
        # "no script" -- DownloadPulse runs none. ``stage_log``: no SABnzbd
        # post-processing stages are run, so none is reported. ``completed``:
        # when the delivery was committed (Completed only), else unknown (0).
        source = job.get("source") or {}
        slot = {"nzo_id": job["id"], "name": _name(job), "category": job["category"], "bytes": 0,
                "fail_message": "", "storage": "", "script": _NO_SCRIPT, "stage_log": [], "completed": 0,
                "nzb_name": str(source.get("name") or "") if source.get("kind") == "nzb" else ""}
        if arr.release_failed(job):
            slot.update(status="Failed", fail_message=f"DownloadPulse: {job['reason']}")
        elif job["phase"] == "failed":
            # Stopped until an operator clears it (``arr.release_failed``):
            # never Failed, which would blocklist a release that was never at
            # fault; *arr keeps waiting, and the job continues after the fix.
            slot["status"] = "Paused"
        else:
            location = arr.output_location(job["delivery"])
            if location is None:
                # Completed, but not importable now (material unavailable, or
                # no single folder holds it): never offered as Completed.
                slot["status"] = "Verifying"
            else:
                slot.update(status="Completed", storage=location[0], bytes=location[1],
                            completed=_unix(job["delivery"].get("committed_at")))
        slots.append(slot)
    return {"history": {"noofslots": listing["total"], "slots": slots}}


def _unix(stamp) -> int:
    """A delivery's ISO timestamp as SABnzbd's integer Unix time; 0 if none."""
    if not stamp:
        return 0
    try:
        return int(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


async def _delete(application: ApplicationService, external: ExternalClients, principal, params):
    """Remove the named items from this client's view (``external.arr.remove``).
    ``del_files`` is accepted and never deletion authority: what happens to the
    work and its files is decided by each job's own condition, and DownloadPulse
    deletes no file because a client asked. Another client's or an unknown ID
    is skipped, indistinguishably."""
    if params.get("del_files") not in (None, "", "0", "1"):
        return _error("del_files must be 0 or 1")
    ids = [item.strip() for item in str(params.get("value") or "").split(",") if item.strip()]
    if not ids:
        return _error("value is required")
    if len(ids) > MAX_DELETE_IDS or any(item.lower() == "all" for item in ids):
        return _error(f"name one to {MAX_DELETE_IDS} items by nzo_id")
    removed = []
    try:
        # A GET mutation: the same admission the mutation boundary gives POST.
        async with application.application_operation():
            for job_id in ids:
                try:
                    await arr.remove(external, principal, job_id)
                except ExternalRefused as exc:
                    if exc.code == "job_not_found":
                        continue
                    raise
                removed.append(job_id)
    except (ApplicationMaintenanceActive, TransferError):
        return _error("DownloadPulse is not accepting changes right now; retry later")
    return {"status": True, "nzo_ids": removed}
