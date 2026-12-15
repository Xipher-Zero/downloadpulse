"""*arr compatibility: the translation every download-client dialect shares.

A dialect (``api.arr_sabnzbd``) owns only wire syntax. What a client's item
*is* -- which logical job, whether it is finished, where its output lies, what
removing it means -- is decided here, from the native external contract
(``external.service.ExternalClients``) alone. Nothing here admits, schedules,
deletes or owns anything: no table, no queue, no worker.
"""
from __future__ import annotations

import re

from core.settings_constraints import path_within
from external.intake import MAX_METALINK_BYTES, MAX_NZB_BYTES, MAX_TORRENT_BYTES
from external.profiles import client_flavor
from external.service import ExternalClients, ExternalRefused

# Each dialect answers at its protocol's own default path -- what Sonarr and
# Radarr call with URL Base blank: SABnzbd's exact ``/api`` (never anything
# beneath it, which is DownloadPulse's native API) and qBittorrent's
# ``/api/v2/…`` -- and at the DownloadPulse-prefixed path earlier installations
# configured as URL Base. Both are routes of the one adapter callable.
SABNZBD_API_PATHS = ("/api", "/api/sabnzbd/api")
QBITTORRENT_ADD_PATHS = ("/api/v2/torrents/add", "/api/qbittorrent/api/v2/torrents/add")
# The protocol endpoints whose clients can carry the Integration token only as
# an ``apikey`` query parameter. The authentication boundary verifies that key
# exactly as a Bearer token, and only on these exact paths. (The qBittorrent
# dialect is Bearer-only and is not one of them.)
QUERY_KEY_PATHS = frozenset(SABNZBD_API_PATHS)
# Every path of the qBittorrent dialect's one route pair: exactly what
# ``/api/v2/{section}/{method}`` and its prefixed form match (one segment each).
_QBITTORRENT_PATH = re.compile(r"/api(?:/qbittorrent/api)?/v2/[^/]+/[^/]+")

SABNZBD = "sabnzbd"
QBITTORRENT = "qbittorrent"
# The external source kinds each dialect actually accepts: SABnzbd takes an
# uploaded NZB (``addfile``) or an NZB link (``addurl``), qBittorrent a magnet
# or a .torrent. Nothing else a profile permits (links) makes either dialect
# usable. Each kind is still the profile's to permit: a profile that permits
# NZB files and not NZB links takes ``addfile`` and refuses ``addurl``.
ADAPTER_SOURCE_KINDS = {SABNZBD: frozenset({"nzb", "nzb_link"}), QBITTORRENT: frozenset({"magnet", "torrent"})}
NATIVE_JOBS_PATH = "/api/external/v1/jobs"
# The request body ceiling of each path that carries an external client's
# uploaded file: the native external upload ceiling of its kind plus room for
# its framing -- multipart for a dialect, base64 inside JSON for the native
# submission (which carries the largest inline kind, a .torrent).
# The browser extension's submission (``/api/browser/v1/jobs``) is the same
# owner's (``ExternalClients``) with a browser token, carrying a .torrent, NZB
# or Metalink base64 inside JSON, beside a link's bounded sign-in and referrer:
# without its own ceiling it met the 20 MiB default, so a file above ~15.7 MB
# never fit (1.0.8, WS-A11). Its ceiling is the largest inline kind's plus room.
BROWSER_JOBS_PATH = "/api/browser/v1/jobs"
UPLOAD_CEILINGS = {**{path: MAX_NZB_BYTES + 64 * 1024 for path in SABNZBD_API_PATHS},
                   **{path: MAX_TORRENT_BYTES + 64 * 1024 for path in QBITTORRENT_ADD_PATHS},
                   NATIVE_JOBS_PATH: (MAX_TORRENT_BYTES * 4) // 3 + 64 * 1024,
                   # Sealed on a secured connection (AUDIT-1.0.16 AC-01): that JSON encrypted
                   # (+16 bytes) and base64 again, in its envelope -- so sealing never lowers
                   # what a browser can send. The intake's own source limits still judge it.
                   BROWSER_JOBS_PATH: ((((max(MAX_TORRENT_BYTES, MAX_METALINK_BYTES, MAX_NZB_BYTES) * 4) // 3
                                         + 128 * 1024 + 16) * 4) // 3 + 4 * 1024)}


def adapter_of(path: str) -> str | None:
    """The dialect whose routes serve exactly this path, or ``None``."""
    if path in SABNZBD_API_PATHS:
        return SABNZBD
    if _QBITTORRENT_PATH.fullmatch(path):
        return QBITTORRENT
    return None


def eligible_clients(catalog, adapter: str) -> set[str]:
    """The clients of every delivery profile through which ``adapter`` is
    usable: one that has a category and permits a source kind the dialect
    accepts."""
    kinds = ADAPTER_SOURCE_KINDS[adapter]
    return {client for profile in catalog.profiles
            if profile.categories and kinds & set(profile.source_kinds) for client in profile.clients}


async def available(adapter: str) -> bool:
    """Whether a dialect is exposed at all: derived, never stored, from the
    current profile catalog and the current tokens -- some eligible profile's
    client holds a token ``resolve_token`` would accept. One client is enough
    to expose the dialect; it authenticates nobody (every request still proves
    its own token and sees only its own client's categories and jobs)."""
    from auth.accounts import any_active_client
    from core.config import get_settings

    clients = eligible_clients(get_settings().external_delivery, adapter)
    return bool(clients) and await any_active_client(clients)


# Why a failed job may be no fault of what was submitted -- the obstructions
# an operator clears, after which the same job continues: the provider's or
# executor's credentials, configuration, availability or account limits, and
# DownloadPulse's own storage. Every other acquisition failure -- a source that
# is gone or refused, content that failed (a download client's own failure,
# integrity), a security refusal, retries exhausted on any of them, or no
# recorded reason at all -- is the submission's, as it always was.
_OBSTRUCTION_CATEGORIES = frozenset({
    "authentication_failed", "authorization_failed", "credential_missing", "credential_expired",
    "credential_invalid", "invalid_configuration", "provider_unavailable", "provider_degraded",
    "provider_maintenance", "executor_unavailable", "rate_limited", "quota_exceeded", "account_limited",
    "concurrency_limited", "disk_full", "permission_denied", "path_unavailable", "local_io_failure",
    "local_resource_exhausted", "application_storage_full", "application_storage_read_only",
    "application_storage_unavailable", "download_storage_full", "download_storage_read_only",
    "download_storage_unavailable",
})
# The delivery reasons (``ExternalClients._deliverable``) that say nothing
# about the release: it was acquired, and what blocks it is the profile's
# configuration or what happened to the material afterwards.
_DELIVERY_OBSTRUCTIONS = frozenset({
    "profile_unavailable", "profile_root_outside_downloads", "outside_export_root", "material_missing",
    "extraction_outputs_unrecorded", "extraction_outputs_unattributable", "nothing_delivered",
})


def release_failed(job: dict) -> bool:
    """Whether a client may treat a failed job as final for what it
    submitted -- a download client's "failed", on which *arr blocklists the
    release and searches for another. Every failed job is, as it always
    was, except a positive obstruction an operator clears with the release
    never at fault: an acquisition failure of an obstruction category
    (``_OBSTRUCTION_CATEGORIES``), or a delivery-side reason
    (``_DELIVERY_OBSTRUCTIONS``). Unknown, missing or ambiguous reasons
    (a finalization that failed, a shared transfer that failed, a demand
    that is gone) stay final: a release must never wait forever on a
    failure only a new search can end."""
    if job.get("phase") != "failed":
        return False
    reason = job.get("reason")
    if reason in _DELIVERY_OBSTRUCTIONS:
        return False
    if reason == "acquisition_failed":
        category = str((job.get("error") or {}).get("category") or "")
        return category not in _OBSTRUCTION_CATEGORIES
    return True


def output_location(delivery: dict) -> tuple[str, int] | None:
    """Where a client imports a completed job from, and its total size: the
    single delivered file, or the one folder that holds every delivered file.

    Only an ``available`` delivery has an output. A folder must lie strictly
    beneath the profile's import root -- the import root itself is shared by
    every job delivered through the profile, so offering it would hand the
    client other jobs' files. Such a delivery has no single-location form
    (``None``)."""
    if delivery.get("state") != "available" or not delivery.get("files"):
        return None
    paths = [str(item["import_path"]) for item in delivery["files"]]
    size = int(delivery.get("total_bytes") or 0)
    if len(paths) == 1:
        return paths[0], size
    import_root = str(delivery.get("import_root") or "/")
    flavor = client_flavor(import_root)
    folder = flavor.commonpath(paths)
    strictly_beneath = path_within(import_root, folder, flavor) and not path_within(folder, import_root, flavor)
    if not strictly_beneath:
        return None
    return folder, size


async def remove(external: ExternalClients, principal, job_id: str) -> str:
    """A client's "remove this item", decided by the job's own condition
    (never by a dialect flag):

    * with a committed delivery -> acknowledge that generation (idempotent):
      the client's interest is satisfied; DownloadPulse's transfer and history
      stay. This holds while an operator Retry has reopened the work, too: a
      client's removal never withdraws, and so never cancels, work the
      operator reopened;
    * anything else -> withdraw the job's own demand: the core cancels the
      work only if no other demand still needs it (atomically, at its own
      commit), and leaves shared work running; work so cancelled, needed by
      nobody, leaves the ordinary transfer lists (soft delete, history kept);
    * already withdrawn -> nothing.

    Another client's or an unknown job is ``job_not_found``."""
    view = await external.job(principal, job_id)
    if view["phase"] == "withdrawn":
        return "already_withdrawn"
    delivery = view["delivery"]
    if delivery.get("generation") is not None:
        try:
            await external.acknowledge(principal, job_id, {"delivery_id": delivery["delivery_id"],
                                                           "generation": delivery["generation"]})
        except ExternalRefused as exc:
            if exc.code != "stale_generation":
                raise
            # A newer generation was committed meanwhile: the removal is of
            # the item as it stands now.
            await external.acknowledge(principal, job_id, {"delivery_id": delivery["delivery_id"],
                                                           "generation": int(exc.extra["current_generation"])})
        return "acknowledged"
    await external.withdraw(principal, job_id, retire_unclaimed=True)
    return "withdrawn"
