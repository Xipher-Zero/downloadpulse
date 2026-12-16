"""The ONE owner of the native external-client contract (protocol v1).

An external client submits demand, inspects its own jobs and deliveries,
acknowledges a delivery, withdraws its demand and asks for advisory pause or
resume. Everything it does goes through an existing owner:

* admission -- the ``ApplicationService`` submission seams, with the job's own
  ``SubmissionDemand`` (its ID reserved here first, so a job and its demand
  can never diverge: the job is accepted exactly when that demand exists);
* withdrawal -- the demand ledger (``ApplicationService.withdraw_demand``);
  the transfer core alone decides what withdrawn demand means;
* pause/resume -- adjudicated here, applied by the core transition
  (``engine.pause``/``engine.resume``) on the operator-control boundary
  (``ApplicationService.adjudicated_control``), never through an operator
  route, and only while this job's demand is the transfer's only demand;
* delivery -- the engine's own delivery-time re-verification
  (``engine.delivered_material``), confined to the client's profile root;
* a protocol without request IDs (the *arr SABnzbd dialect) -- the same
  admission under a key this owner derives (``submit_live``), and the
  client's whole visible queue and history (``visible``).

No queue, provider, executor, candidate or deletion authority is exposed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
import weakref
from dataclasses import dataclass

from auth.accounts import owned_account_ids
from auth.models import AuthMechanism, Principal
from auth.permissions import Capability, account_permits
from auth.throttle import DualWindowRateLimiter
from core.logging_utils import sanitize_exception
from db.database import get_db
from db.event_journal import JournalEvent, record
from external import intake as intake_owner
from transfers import demand_fulfilment as fulfilled
from transfers.request_context import HANDED_OFF, ContextCapacity, ContextRefused, RequestContext, request_contexts
from core.settings_constraints import path_within
from external.profiles import DeliveryProfile, category_key, client_flavor, confined_to
from transfers.filesystem import member_payload
from transfers.input_required import InputChallengeChanged
from transfers.models import SubmissionDemand
from transfers.runtime_telemetry import acquisition_eta_payload
from transfers.requests import normalize_direct_links
from transfers import file_selection as fs

logger = logging.getLogger("downloadpulse.external")
# Who withdrew a job's demand when an Admin retired a delivery profile (or the
# clients) it served: the durable record of that authorization, per job.
PROFILE_RETIRED = "administrator:profile_retired"
# HANDED_OFF (transfers.request_context): TransferRepository.hand_off_members: a collection handed off member by member
# A member job's own idempotency key (``handoff_admission``): + its demand ID. A
# control character no caller key can hold (``_key``), so it never collides.
HANDOFF_KEY = "\x1fhandoff:"

PROTOCOL = "downloadpulse.external/1"
MAX_ACTIVE_JOBS_PER_CLIENT = 2000
MAX_CONTROLS_PER_JOB = 64
MAX_PAGE = 200
DEFAULT_PAGE = 100
# How many unsettled jobs one list request or one maintenance pass refreshes.
REFRESH_BUDGET = 200
# An available, unacknowledged delivery is re-verified at most this often by
# list polling; inspecting one job or its delivery always re-verifies.
DELIVERY_RECHECK_SECONDS = 60.0
# A reservation whose demand never came to exist was never accepted: the
# caller was never given its ID. It is forgotten after this long.
RESERVATION_TTL_SECONDS = 24 * 3600
# When this process last re-offered acknowledged deliveries' folders to their
# retirement (``ExternalClients._retire_acknowledged_folders``); 0: never.
_FOLDER_RETIREMENT_ASKED_AT = 0.0
# Where that traversal resumes: the ``(acknowledged_at, job_id, generation)``
# of the last delivery it offered, or ``None`` to start from the oldest.
# Process memory only: after a restart the walk simply begins again.
_FOLDER_RETIREMENT_CURSOR: tuple[float, str, int] | None = None
# Where the walk over unfinished profile retirements resumes: the last
# transfer it offered, or ``None`` to start from the lowest. Process memory
# only (``ExternalClients._settle_pending_retirements``).
_RETIREMENT_SETTLEMENT_CURSOR: int | None = None
_KEY_LIMIT = 200
_TERMINAL = frozenset(fulfilled.SETTLED_TRANSFER_STATES)   # core's settled transfer states
# Where a collection may be held for its person's choice (B3-3): not yet acquiring.
_CHOOSABLE_STATUSES = frozenset({"pending", "queued", "ready", "processing", "input_required"})


def _awaiting_choice(view: dict | None) -> bool:
    """Whether DownloadPulse holds a transfer at its Select entries for a collection
    of independent members (a playlist), still to be chosen."""
    return bool(view and view.get("eligible") and view.get("mutable") and view.get("explicit_only")
                and view.get("decision") == "pending")
_PHASES = ("accepted", "queued", "processing", "completed", "failed", "withdrawn")

# Mutations (submit, withdraw, control, acknowledge) per client per minute.
external_mutation_limiter = DualWindowRateLimiter(per_peer_limit=120, global_limit=1200, max_peers=4096)
_submission_locks: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()
_control_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()

REFUSAL_CODES = (
    "client_credential_required", "rate_limited", "client_job_limit", "invalid_request", "idempotency_key_required",
    "idempotency_conflict", "unknown_category", "source_kind_not_permitted", "invalid_source", "unsupported_source",
    "source_too_large", "source_refused", "source_unavailable", "local_network_confirmation_required",
    "acquisition_scope_required", "submission_outcome_unknown", "job_not_found", "control_limit",
    "control_conflict", "delivery_mismatch", "unknown_generation", "stale_generation", "duplicate_torrent",
    "profile_root_outside_downloads", "cookie_capacity",
)



def _browser_grant(credential_id: str, demand_id: str):
    """The registrant's grant for a browser submission's context
    (``RequestContexts.register``): its token is not revoked, and its job's
    reservation still exists (before admission, that is what it may become)."""
    async def valid() -> bool:
        async with get_db() as db:
            token = await db.fetchone("SELECT revoked_at FROM account_tokens WHERE id=?", (str(credential_id),))
            if token is None or token["revoked_at"] is not None:
                return False
            return await db.fetchone("SELECT 1 FROM external_jobs WHERE reserved_demand_id=?",
                                     (str(demand_id),)) is not None
    return valid

async def _active_jobs(db, client_id: str) -> int:
    """The one count ``MAX_ACTIVE_JOBS_PER_CLIENT`` limits: this client's
    unsettled jobs, reservations included, read in the caller's transaction."""
    row = await db.fetchone(
        """SELECT COUNT(*) AS n FROM external_jobs WHERE client_id=?
           AND COALESCE(json_extract(projection,'$.settled'),0)=0""", (client_id,))
    return int(row["n"])


def _member_job_of(row, parent: dict, member_demand: str) -> bool:
    """Whether ``row`` is the member job (or its reservation) of ``parent``'s
    member demand ``member_demand``: that demand, the parent's client,
    account and credential, the browser kind (B03)."""
    return (row is not None and row["reserved_demand_id"] == member_demand
            and row["demand_id"] in (None, member_demand) and row["client_id"] == parent["client_id"]
            and row["account_id"] == parent["account_id"] and row["credential_id"] == parent["credential_id"]
            and row["kind"] == BROWSER)


CLIENT_JOB_LIMIT_WORDS = ("The browser that sent this has too many unfinished downloads. Choose fewer items, "
                          "or try again when some have finished.")


async def handoff_admission(db, handoff) -> None:
    """The admission owner of a collection handoff
    (``transfers.handoff_admission``; registered by the composition), inside
    core's own transaction ``db`` -- never another connection, never a
    commit. For each browser job that owns one of the collection's demands,
    its client's population after the handoff -- its unsettled jobs and
    reservations (``_active_jobs``, the count ``_reserve`` limits), less the
    collection's own jobs the members replace, plus each member job not yet
    reserved -- may not exceed ``MAX_ACTIVE_JOBS_PER_CLIENT``; else
    ``client_job_limit``, and core records nothing.

    * ``CONFIRM`` (the operator's choice): each member's job is reserved --
      ``HANDOFF_KEY`` + its future demand, ``demand_id`` empty -- so the
      capacity is held from the choice to the handoff, and counted by every
      concurrent ``_reserve`` (one SQLite writer: they cannot both pass).
    * ``HANDOFF`` (the members admitted, their demands written): each
      reservation becomes its member's job, bound to that demand; a member
      with none is created, under the same count. This is the one place a
      member's job is made.

    A key or demand held by anything else is a conflict and refused: never
    passed over (B03)."""
    from transfers.handoff_admission import CONFIRM, UNAVAILABLE_WORDS, HandoffRefused
    now = _now()
    owned: dict[str, list[tuple[dict, object]]] = {}
    for demand in handoff.demands:
        job = await db.fetchone(
            "SELECT * FROM external_jobs WHERE COALESCE(demand_id,reserved_demand_id)=? AND kind=?",
            (demand.id, BROWSER))
        if job is not None:
            owned.setdefault(str(job["client_id"]), []).append((dict(job), demand))
    for client_id, parents in owned.items():
        reserved, missing = [], []
        for job, demand in parents:
            for member in handoff.member_demands(demand):
                row = await db.fetchone("SELECT * FROM external_jobs WHERE client_id=? AND idempotency_key=?",
                                        (client_id, HANDOFF_KEY + member))
                holder = await db.fetchone("SELECT id FROM external_jobs WHERE demand_id=?", (member,))
                if row is not None:
                    if not _member_job_of(row, job, member) or (holder is not None and holder["id"] != row["id"]):
                        raise HandoffRefused("handoff_conflict", UNAVAILABLE_WORDS)
                    reserved.append((job, member, dict(row)))
                elif holder is not None:
                    raise HandoffRefused("handoff_conflict", UNAVAILABLE_WORDS)
                else:
                    missing.append((job, member))
        replaced = sum(1 for job, _demand in parents
                       if not json.loads(job["projection"] or "{}").get("settled"))
        if await _active_jobs(db, client_id) - replaced + len(missing) > MAX_ACTIVE_JOBS_PER_CLIENT:
            raise HandoffRefused("client_job_limit", CLIENT_JOB_LIMIT_WORDS)
        confirm = handoff.stage == CONFIRM
        for job, member in missing:
            ordinal = member.rpartition(":")[2]
            await db.execute(
                """INSERT INTO external_jobs(id,client_id,account_id,credential_id,idempotency_key,
                       intent_digest,source_kind,source_summary,category,profile_id,profile_snapshot,display_name,
                       client_reference,reserved_demand_id,demand_id,delivery_id,created_at,accepted_at,updated_at,
                       kind)
                   VALUES(?,?,?,?,?,?,?,?,'','','{}','',?,?,?,?,?,?,?,?)""",
                ("job_" + uuid.uuid4().hex, client_id, job["account_id"], job["credential_id"], HANDOFF_KEY + member,
                 "sha256:" + hashlib.sha256(f"{job['intent_digest']}#{ordinal}".encode()).hexdigest(),
                 job["source_kind"], json.dumps({"kind": "links", "count": 1, "handed_off_from": job["id"]},
                                                sort_keys=True),
                 job["client_reference"], member, None if confirm else member, "dlv_" + uuid.uuid4().hex, now,
                 None if confirm else now, now, BROWSER))
        if not confirm:
            for job, member, row in reserved:
                if row["demand_id"] is None:
                    await db.execute("UPDATE external_jobs SET demand_id=?,accepted_at=?,updated_at=? "
                                     "WHERE id=? AND demand_id IS NULL", (member, now, now, row["id"]))
            for job, _demand in parents:
                for member in handoff.member_demands(_demand):
                    row = await db.fetchone("SELECT * FROM external_jobs WHERE demand_id=?", (member,))
                    if not _member_job_of(row, job, member):
                        raise HandoffRefused("handoff_conflict", UNAVAILABLE_WORDS)
                    await _audit(db, "external_job_accepted", "External job accepted from a collection", row,
                                 outcome="accepted", detail=f"handed off from {job['id']}")


class ExternalRefused(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422, retryable: bool = False, **extra):
        super().__init__(message)
        self.code, self.message, self.status, self.retryable, self.extra = code, message, status, retryable, extra

    def body(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable, **self.extra}


def _lock(table, key) -> asyncio.Lock:
    lock = table.get(key)
    if lock is None:
        lock = asyncio.Lock()
        table[key] = lock
    return lock


# The client kinds (``external.store``): an Integration's jobs are delivered
# into a delivery profile; a person's connected browser's jobs are that
# person's own downloads, as Quick Add's are -- no category, profile or
# delivery. Its pause and resume are its person's own (``_person_controls``),
# not an advisory hold. Everything else (identity, idempotency, listing,
# isolation, withdrawal, limits) is one and the same for both.
BROWSER = "browser"
# What a browser may submit: every kind DownloadPulse's own Quick Add takes.
BROWSER_SOURCE_KINDS = frozenset({"links", "magnet", "nzb_link", "nzb", "torrent", "metalink"})
# The longest address a browser link's ``resource_addresses`` may name.
MAX_RESOURCE_ADDRESS = 8192
# ``resource_addresses`` on a browser links job (1.0.17): where each link's resource was asked for.
RESOURCE_NAMING_VERSION = 1


def _browser(principal: Principal | None) -> bool:
    return getattr(principal, "credential_kind", "") == BROWSER


def _kind(job: dict) -> str:
    return str(job.get("kind") or "integration")


def _person_controls(job: dict, principal: Principal | None) -> bool:
    """Whether a control on ``job`` is its person's own Pause/Resume rather than
    an advisory request. A connected browser acts for the person who connected
    it, and that person may pause and resume any download in DownloadPulse --
    one other people's requests share included; the people sort a disagreement
    out between them (operator, 2026-11-22). An Integration is no person: its
    pause stays an advisory hold it alone may release, never against another
    requester's interest."""
    return _kind(job) == BROWSER and account_permits(principal, Capability.TRANSFERS_OPERATE)


def _person_owns(control: dict | None, hold: dict | None) -> bool:
    """Whether the transfer's standing pause is still exactly the person's own
    Pause this control applied (no holder: an operator pause, at the generation
    it wrote) -- so the browser may say it paused it."""
    return bool(control is not None and hold is not None and hold["paused"] and not hold["holder"]
                and not control["pause_holder"] and control["pause_generation"] is not None
                and int(hold["generation"]) == int(control["pause_generation"]))


def _delivered_kind(job: dict) -> None:
    """Delivery and acknowledgement exist only for an Integration's job."""
    if _kind(job) == BROWSER:
        raise ExternalRefused("not_applicable", "A browser's download has no delivery", status=409)


def client_of(principal: Principal | None) -> str:
    """The external client a request acts as. Only an Integration token
    carries one; a session, a password or the standalone principal is no
    external client, whatever its role."""
    if (principal is None or principal.mechanism is not AuthMechanism.API_TOKEN
            or not principal.client_id or not principal.account_id):
        raise ExternalRefused("client_credential_required", "An Integration token is required", status=403)
    return principal.client_id


def _holder(control_id: str) -> str:
    """The pause owner's name for the one advisory hold a control applied."""
    return f"external:{control_id}"


def _owns(control: dict | None, hold: dict | None) -> bool:
    """Whether the transfer's standing pause intent is still exactly the hold
    ``control`` applied: paused, that holder, that generation. Anything else
    -- an operator's or global write since (whatever its timestamp), a
    settlement, no intent -- is not the client's."""
    return bool(control is not None and hold is not None and hold["paused"]
                and control["pause_holder"] and hold["holder"] == control["pause_holder"]
                and control["pause_generation"] is not None
                and int(hold["generation"]) == int(control["pause_generation"]))


def _visible(job: dict | None) -> bool:
    """Whether a job is still in its client's view: its demand not withdrawn
    and its delivery neither acknowledged (even when its material has since
    gone, which is what an importing client's move looks like) nor expired.
    A failed job stays visible until its client removes it."""
    if job is None or not job["demand_id"]:
        return False
    projection = json.loads(job["projection"]) if job["projection"] else {}
    delivery = projection.get("delivery") or {}
    return (projection.get("phase") != "withdrawn" and delivery.get("acknowledged_at") is None
            and delivery.get("state") not in {"acknowledged", "expired"})


def _live(job: dict | None) -> bool:
    """Whether a job may still answer an identical live submission: visible
    and not failed."""
    projection = json.loads(job["projection"]) if job and job["projection"] else {}
    return _visible(job) and projection.get("phase") != "failed"


async def _claims_settled(db, demand_ids) -> bool:
    """Whether every one of these demands belongs to an external job whose
    CURRENT delivery generation (the newest; not superseded) is
    acknowledged -- read through ``db``, inside whatever transaction it holds."""
    ids = sorted({str(item) for item in demand_ids})
    if not ids:
        return False
    rows = await db.fetchall(
        f"""SELECT j.demand_id FROM external_jobs j
            JOIN external_deliveries d ON d.job_id = j.id AND d.generation =
                (SELECT MAX(generation) FROM external_deliveries WHERE job_id = j.id)
            WHERE j.demand_id IN ({",".join("?" * len(ids))}) AND d.superseded_at IS NULL
              AND d.acknowledged_at IS NOT NULL""", tuple(ids))
    return {str(row["demand_id"]) for row in rows} == set(ids)


def _admit_mutation(client_id: str) -> None:
    if not external_mutation_limiter.allow(client_id):
        raise ExternalRefused("rate_limited", "Too many requests; slow down", status=429, retryable=True)


def _now() -> float:
    return time.time()


def _iso(value) -> str | None:
    if value is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(value), timezone.utc).isoformat().replace("+00:00", "Z")


def _settings():
    from core.config import get_settings

    return get_settings()


def _admissible(profile: DeliveryProfile) -> None:
    """Refuse a NEW admission through a profile that can deliver nothing: one
    whose ``local_root`` a Download Folder move left outside the folder. A job
    so admitted would only ever fail delivery
    (``profile_root_outside_downloads``) once acquired; until the Admin moves
    the root inside, nothing new is admitted through it. Asked only where a
    job is reserved (``_reserve``), so a replay of a job already accepted
    still answers that job."""
    if not confined_to(_settings().download_folder, profile.local_root):
        raise ExternalRefused("profile_root_outside_downloads",
                              "This category's delivery profile lies outside the Download Folder")


def _key(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExternalRefused("idempotency_key_required", "An idempotency key is required")
    value = value.strip()
    if len(value) > _KEY_LIMIT or any(ord(char) < 32 for char in value):
        raise ExternalRefused("invalid_request", f"An idempotency key is 1-{_KEY_LIMIT} printable characters")
    return value


async def _audit(db, event_type: str, message: str, job: dict, *, transfer_id=None, outcome=None, detail=None,
                 severity="info") -> None:
    """One credential-safe journal record, in the caller's transaction: the
    job and client IDs only -- never a source, token, path or another
    client's facts."""
    await record(db, JournalEvent(
        "transfer", f"transfer.{event_type}", severity, message, "external_job", job["id"],
        transfer_id=transfer_id, outcome=outcome,
        detail=f"client {job['client_id']}" + (f"; {detail}" if detail else ""),
        provenance=f"external_jobs:{job['id']}"))


@dataclass
class _Plan:
    """What a refresh found: the projection and, when the job's material is
    deliverable now, the delivery generation it would commit."""
    projection: dict
    material_key: str | None = None
    files: list | None = None
    import_root: str = ""
    retention_hours: int = 0
    unavailable_reason: str | None = None
    transfer_id: int | None = None


class ExternalClients:
    """Native external-client operations over one ``ApplicationService``."""

    def __init__(self, application):
        self.application = application

    @property
    def repository(self):
        return self.application.repository

    # ── capability negotiation ──────────────────────────────────────────────

    async def capabilities(self, principal: Principal) -> dict:
        client_id = client_of(principal)
        profiles = _settings().external_delivery.for_client(client_id)
        return {
            "protocol": PROTOCOL, "client_id": client_id,
            "operations": ["submit", "list", "inspect", "withdraw", "control", "delivery", "acknowledge"],
            "source_kinds": sorted({kind for profile in profiles for kind in profile.source_kinds}),
            "profiles": [profile.public() for profile in profiles],
            "phases": list(_PHASES),
            "delivery_states": ["unavailable", "partial", "available", "acknowledged", "expired"],
            "controls": {"kinds": ["pause", "resume"], "advisory": True},
            "polling": {"cursor": "change_seq", "max_page": MAX_PAGE, "authoritative": True},
            "events": {"supported": False},
            "idempotency": {"required": True, "scope": "client", "max_key_length": _KEY_LIMIT},
            "limits": {"active_jobs": MAX_ACTIVE_JOBS_PER_CLIENT, "mutations_per_minute":
                       external_mutation_limiter.per_peer_limit, "links": intake_owner.MAX_LINKS,
                       "torrent_bytes": intake_owner.MAX_TORRENT_BYTES, "nzb_bytes": intake_owner.MAX_NZB_BYTES},
            "refusal_codes": list(REFUSAL_CODES),
        }

    # ── submission ──────────────────────────────────────────────────────────

    async def submit(self, principal: Principal, body: dict) -> tuple[dict, bool]:
        client_id = client_of(principal)
        if not isinstance(body, dict):
            raise ExternalRefused("invalid_request", "The request body must be an object")
        key = _key(body.get("idempotency_key"))
        intent = (self._browser_intent(body) if _browser(principal)
                  else self._intent(client_id, body, keyed=True))
        _admit_mutation(client_id)
        return await self._submit_keyed(principal, client_id, key, intent)

    async def links_intent(self, principal: Principal, body: dict) -> dict:
        """What a links job of ``body["links"]`` would ask a browser's person
        (``ApplicationService.submission_intent``), the links read exactly as
        a links job reads them. Pure; bounded like a mutation, since it is
        asked once per submission."""
        if not isinstance(body, dict) or set(body) - {"links"}:
            raise ExternalRefused("invalid_request", "The request body is an object with links only")
        try:
            source = intake_owner.normalize({"kind": "links", "links": body.get("links")})
        except intake_owner.IntakeRefused as exc:
            raise ExternalRefused(exc.code, exc.message, status=exc.status) from None
        _admit_mutation(client_of(principal))
        try:
            return self.application.submission_intent(list(source.links))
        except ValueError as exc:
            raise ExternalRefused("invalid_source", sanitize_exception(exc, max_length=200)) from None

    @staticmethod
    def _browser_intent(body: dict) -> dict:
        """A connected browser's submission: the person's own download, into
        their normal Downloads exactly as Quick Add admits it. No category
        or delivery profile exists to select; nothing else is accepted."""
        display_name = body.get("display_name") or ""
        reference = body.get("client_reference")
        if not isinstance(display_name, str) or len(display_name) > 256:
            raise ExternalRefused("invalid_request", "display_name is at most 256 characters")
        if reference is not None and (not isinstance(reference, str) or len(reference) > 256):
            raise ExternalRefused("invalid_request", "client_reference is at most 256 characters")
        unknown = set(body) - {"source", "display_name", "client_reference", "idempotency_key", "cookies",
                               "referrer", "acquisition_scopes", "grouping", "resource_addresses"}
        if unknown:
            raise ExternalRefused("invalid_request", f"Unknown field(s): {', '.join(sorted(unknown))}")
        try:
            source = intake_owner.normalize(body.get("source"))
        except intake_owner.IntakeRefused as exc:
            raise ExternalRefused(exc.code, exc.message, status=exc.status) from None
        if source.kind not in BROWSER_SOURCE_KINDS:
            raise ExternalRefused("source_kind_not_permitted", "A browser may not submit that source kind")
        # The links' sign-in and referrer (transfers.request_context): links only, each cookie
        # for a sent link's own site. Core holds them for this submission; never part of the
        # request's identity: not in the digest, never replayed.
        context = RequestContext()
        if "cookies" in body or "referrer" in body:
            if source.kind != "links":
                raise ExternalRefused("invalid_request", "cookies and referrer go only with links")
            try:
                context = RequestContext.from_submission(body.get("cookies"), body.get("referrer"),
                                                         list(source.links))
            except ContextRefused as exc:
                raise ExternalRefused("invalid_request", str(exc)) from None
        # The person's answer, link by link, to a link that names one item
        # inside an enclosing collection (``ApplicationService
        # ._acquisition_scopes``, which validates each): links only. Part of
        # the request's identity -- another answer is another submission.
        scopes = body.get("acquisition_scopes")
        if scopes is not None:
            if source.kind != "links" or not isinstance(scopes, dict) or len(scopes) > len(source.links) or not all(
                    isinstance(link, str) and scope in {"item", "collection"} for link, scope in scopes.items()):
                raise ExternalRefused("invalid_request",
                                      "acquisition_scopes maps a submitted link to item or collection")
            try:
                scopes = {normalize_direct_links([link])[0]: scope for link, scope in scopes.items()}
            except (ValueError, IndexError):
                raise ExternalRefused("invalid_request", "acquisition_scopes names a link that is not valid") from None
        # The person's grouping (``ApplicationService.GROUPINGS``), links only. A
        # browser sends one job per item it adds (each its own demand), so
        # ``"individual"`` here means one thing: the collection this one item
        # acquires is handed off member by member once its person confirms
        # them (``TransferRepository.hand_off_members``), each member then its
        # own job (``_follow_handoff``). Part of the request's identity;
        # ``"grouped"`` is the same intent as none.
        grouping = body.get("grouping")
        if grouping is not None:
            if source.kind != "links" or grouping not in {"grouped", "individual"}:
                raise ExternalRefused("invalid_request", "grouping is grouped or individual, with links only")
            if grouping == "individual" and len(source.links) != 1:
                raise ExternalRefused("invalid_request", "Individual transfers are sent one item per job")
        # Where each link's resource was asked for, when the link is where it was led to (a
        # browser download's redirected address): naming context only
        # (``ApplicationService.submit_links``), links only. Not the request's identity: not in
        # the digest; never kept.
        named = body.get("resource_addresses")
        if named is not None:
            if source.kind != "links" or not isinstance(named, dict) or len(named) > len(source.links) or not all(
                    isinstance(link, str) and isinstance(address, str) and len(address) <= MAX_RESOURCE_ADDRESS
                    for link, address in named.items()):
                raise ExternalRefused("invalid_request", "resource_addresses maps a submitted link to an address")
            try:
                named = {normalize_direct_links([link])[0]: normalize_direct_links([address])[0]
                         for link, address in named.items()}
            except (ValueError, IndexError):
                raise ExternalRefused("invalid_request", "resource_addresses names an address that is not valid") from None
            if set(named) - set(source.links):
                raise ExternalRefused("invalid_request", "resource_addresses names a link that was not submitted")
        digest = intake_owner.intent_digest(source, profile_id="", category_key=BROWSER,
                                            display_name=display_name.strip(), client_reference=reference,
                                            acquisition_scopes=scopes, grouping=grouping)
        return {"source": source, "digest": digest, "category": "", "profile": None,
                "display_name": display_name.strip(), "reference": reference, "context": context,
                "acquisition_scopes": scopes or None, "grouping": "individual" if grouping == "individual" else None,
                "resource_addresses": named or None}

    async def submit_live(self, principal: Principal, body: dict) -> tuple[dict, bool]:
        """Submit for a client protocol whose caller supplies no request
        identity (the SABnzbd dialect's ``addfile``, the qBittorrent dialect's
        ``torrents/add``): a best-effort accommodation, never exactly-once.

        The idempotency key is derived here, under this owner, from the
        authenticated client and an identity of the source this owner proved,
        and carries a sequence number. Concurrent submissions of one identity
        serialize on its submission lock, so they resolve to one job and one
        demand. In-process only: the HTTP contract still requires a caller key.

        * An NZB, uploaded or linked (the SABnzbd dialect's ``addurl``):
          the exact bytes or the normalized link, category and filename. An
          identical submission answers the latest job of that identity only
          while that job is still live for the client -- its demand not
          withdrawn, not failed, its delivery neither acknowledged nor
          expired. Otherwise it is a new job under the next sequence number.
        * A magnet or ``.torrent``: its v1 info-hash, which the intake owner
          computed (never the caller's claim). One client holds at most one
          visible item per info-hash, as a torrent client does: the same hash
          in the same category answers that item while it is live; while it is
          visible but failed, or held under another category, the submission
          is refused (``duplicate_torrent``) and nothing is admitted or
          replaced. Once it has left the client's view, the hash is a new
          job."""
        client_id = client_of(principal)
        if not isinstance(body, dict):
            raise ExternalRefused("invalid_request", "The request body must be an object")
        if "idempotency_key" in body:
            raise ExternalRefused("invalid_request", "A live submission derives its own identity")
        intent = self._intent(client_id, body, keyed=False)
        source = intent["source"]
        torrent = source.kind in {"magnet", "torrent"}
        if source.kind not in {"nzb", "nzb_link"} and not torrent:
            raise ExternalRefused("unsupported_source",
                                  "Only an NZB (uploaded or linked), a magnet or a .torrent is submitted without "
                                  "a caller key")
        document = ({"v": 1, "btih": str(source.summary["info_hash"]).lower()} if torrent else
                    {"v": 1, "source": source.identity, "category": intent["category"], "filename": source.filename})
        identity = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        base = f"live:{identity}:"
        _admit_mutation(client_id)
        async with _lock(_submission_locks, (client_id, base)):
            async with get_db() as db:
                rows = await db.fetchall(
                    "SELECT * FROM external_jobs WHERE client_id=? AND substr(idempotency_key,1,?)=?",
                    (client_id, len(base), base))
            numbered = [(int(row["idempotency_key"][len(base):]), row) for row in rows
                        if row["idempotency_key"][len(base):].isdigit()]
            sequence, latest = max(numbered, key=lambda item: item[0], default=(0, None))
            if torrent and latest is not None and latest["demand_id"]:
                current = await self._refresh(latest["id"])
                if _visible(current):
                    if _live(current) and current["category"] == intent["category"]:
                        logger.info("external live submission replayed: client %s job %s", client_id, current["id"])
                        return await self._view(current), False
                    raise ExternalRefused("duplicate_torrent", "This torrent is already present for this client",
                                          status=409)
            elif latest is not None and latest["intent_digest"] == intent["digest"]:
                if not latest["demand_id"]:
                    # A reservation an interruption left: completed under its
                    # own key, never admitted twice.
                    return await self._submit_keyed(principal, client_id, latest["idempotency_key"], intent)
                current = await self._refresh(latest["id"])
                if _live(current):
                    logger.info("external live submission replayed: client %s job %s", client_id, current["id"])
                    return await self._view(current), False
            return await self._submit_keyed(principal, client_id, f"{base}{sequence + 1}", intent)

    def _intent(self, client_id: str, body: dict, *, keyed: bool) -> dict:
        category = body.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ExternalRefused("unknown_category", "A category is required")
        display_name = body.get("display_name") or ""
        reference = body.get("client_reference")
        if not isinstance(display_name, str) or len(display_name) > 256:
            raise ExternalRefused("invalid_request", "display_name is at most 256 characters")
        if reference is not None and (not isinstance(reference, str) or len(reference) > 256):
            raise ExternalRefused("invalid_request", "client_reference is at most 256 characters")
        allowed = {"category", "source", "display_name", "client_reference"} | ({"idempotency_key"} if keyed else set())
        unknown = set(body) - allowed
        if unknown:
            # Nothing else is part of the contract: no provider, executor,
            # priority, queue position or destination is ever accepted.
            raise ExternalRefused("invalid_request", f"Unknown field(s): {', '.join(sorted(unknown))}")
        profile = _settings().external_delivery.select(client_id, category)
        if profile is None:
            raise ExternalRefused("unknown_category", "This category selects no delivery profile for this client")
        try:
            source = intake_owner.normalize(body.get("source"))
        except intake_owner.IntakeRefused as exc:
            raise ExternalRefused(exc.code, exc.message, status=exc.status) from None
        if source.kind not in profile.source_kinds:
            raise ExternalRefused("source_kind_not_permitted", "This profile does not accept that source kind")
        digest = intake_owner.intent_digest(source, profile_id=profile.id, category_key=category_key(category),
                                            display_name=display_name.strip(), client_reference=reference)
        return {"source": source, "digest": digest, "category": category.strip(), "profile": profile,
                "display_name": display_name.strip(), "reference": reference}

    async def _submit_keyed(self, principal: Principal, client_id: str, key: str, intent: dict) -> tuple[dict, bool]:
        source, digest = intent["source"], intent["digest"]
        async with _lock(_submission_locks, (client_id, key)):
            async with get_db() as db:
                existing = await db.fetchone(
                    "SELECT * FROM external_jobs WHERE client_id=? AND idempotency_key=?", (client_id, key))
            if existing is not None:
                if existing["intent_digest"] != digest:
                    raise ExternalRefused("idempotency_conflict",
                                          "This idempotency key was used for a different submission", status=409)
                if existing["demand_id"]:
                    logger.info("external submission replayed: client %s job %s", client_id, existing["id"])
                    return await self._view(existing), False
                if await self.repository.demand(existing["reserved_demand_id"]) is not None:
                    return await self._view(await self._accept(existing)), True
                job = existing
            else:
                job = await self._reserve(principal, client_id, key, digest, source, intent["category"],
                                          intent["profile"], intent["display_name"], intent["reference"])
            # The one registration with core (transfers.request_context): on the admitting path only,
            # before the demand commits, so the transfer's first resolution already has it.
            if intent.get("context"):
                try:
                    request_contexts.register(job["reserved_demand_id"], intent["context"],
                                              owner=principal.account_id,
                                              valid=_browser_grant(principal.credential_id, job["reserved_demand_id"]))
                except ContextCapacity:
                    raise ExternalRefused("cookie_capacity", "Too many downloads with a sign-in are waiting; retry "
                                          "shortly", status=503, retryable=True) from None
            try:
                await self._admit(principal, job, source, intent.get("acquisition_scopes"), intent.get("grouping"),
                                  intent.get("resource_addresses"))
            except ExternalRefused:
                if await self.repository.demand(job["reserved_demand_id"]) is None:
                    request_contexts.release(job["reserved_demand_id"])
                raise
            return await self._view(await self._accept(job)), True

    async def _reserve(self, principal, client_id, key, digest, source, category, profile, display_name, reference):
        now = _now()
        job_id = "job_" + uuid.uuid4().hex
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            if await _active_jobs(db, client_id) >= MAX_ACTIVE_JOBS_PER_CLIENT:
                await db.rollback()
                raise ExternalRefused("client_job_limit", "This client has too many unsettled jobs", status=429,
                                      retryable=True)
            # The catalog as it is NOW, inside this write transaction: the
            # profile write owner (``api.external_routes``) counts a profile's
            # dependent jobs and replaces the catalog inside its own one, so a
            # reservation either exists before a catalog change (and is
            # counted) or is selected against the changed catalog -- never
            # admitted under a profile that has just been removed or narrowed.
            if _browser(principal):
                await db.execute(
                    """INSERT INTO external_jobs(id,client_id,account_id,credential_id,idempotency_key,intent_digest,
                           source_kind,source_summary,category,profile_id,profile_snapshot,display_name,
                           client_reference,reserved_demand_id,delivery_id,created_at,updated_at,kind)
                       VALUES(?,?,?,?,?,?,?,?,'','','{}',?,?,?,?,?,?,?)""",
                    (job_id, client_id, principal.account_id, principal.credential_id, key, digest, source.kind,
                     json.dumps(source.summary, sort_keys=True), display_name, reference,
                     str(uuid.uuid4()), "dlv_" + uuid.uuid4().hex, now, now, BROWSER))
                await db.commit()
                return await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))
            current = _settings().external_delivery.select(client_id, category)
            if current is None or current.id != profile.id or source.kind not in current.source_kinds:
                await db.rollback()
                raise ExternalRefused("unknown_category", "This category selects no delivery profile for this client")
            try:
                _admissible(current)
            except ExternalRefused:
                await db.rollback()
                raise
            profile = current
            await db.execute(
                """INSERT INTO external_jobs(id,client_id,account_id,credential_id,idempotency_key,intent_digest,
                       source_kind,source_summary,category,profile_id,profile_snapshot,display_name,client_reference,
                       reserved_demand_id,delivery_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, client_id, principal.account_id, principal.credential_id, key, digest, source.kind,
                 json.dumps(source.summary, sort_keys=True), category, profile.id,
                 json.dumps(profile.model_dump(), sort_keys=True), display_name, reference,
                 str(uuid.uuid4()), "dlv_" + uuid.uuid4().hex, now, now))
            await db.commit()
            return await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))

    @staticmethod
    async def profile_dependents(db, profile_id: str, clients=None) -> int:
        """How many of a delivery profile's jobs still depend on it, in the
        caller's transaction (``profile_dependent_jobs``). The authoritative
        impact of changing what the profile delivers
        (``api.external_routes.put_external_profiles``)."""
        return len(await ExternalClients.profile_dependent_jobs(db, profile_id, clients))

    @staticmethod
    async def profile_dependent_jobs(db, profile_id: str, clients=None) -> list[dict]:
        """The delivery profile's jobs that still depend on it, by their
        durable ownership (``external_jobs.profile_id``), in the caller's
        transaction: every reservation not yet accepted (its admission may
        be in flight) and every accepted job not yet settled -- its demand
        not withdrawn, its delivery neither acknowledged nor expired, its work
        not cancelled or deleted -- whichever client issued it and whether
        or not that client's token still exists. ``clients``, when given,
        only those clients' jobs."""
        clients = None if clients is None else sorted(set(clients))
        if clients == []:
            return []
        where = f" AND j.client_id IN ({','.join('?' * len(clients))})" if clients else ""
        return await db.fetchall(
            f"""SELECT j.id, j.client_id, j.demand_id, j.reserved_demand_id, j.profile_id FROM external_jobs j
                WHERE j.profile_id=?
                AND (j.demand_id IS NULL OR COALESCE(json_extract(j.projection,'$.settled'),0)=0)
                AND NOT {fulfilled.demand_withdrawn_sql("COALESCE(j.demand_id, j.reserved_demand_id)")}{where}
                ORDER BY j.created_at, j.id""",
            (str(profile_id), *(clients or ())))

    @staticmethod
    async def retire_dependents_in(db, jobs: list[dict]) -> list[str]:
        """An Admin's retirement of these dependent jobs, inside the catalog
        write's own transaction: each one's demand (or, for a reservation, the
        demand its admission is reserving, once it exists) is withdrawn by
        ``PROFILE_RETIRED`` -- the durable, per-job record of the
        authorization -- and audited. Nothing else is decided here: what the
        withdrawal means for the work (cancelled only if nobody else needs
        it) is the core's, after commit (``settle_retired``), and recovered
        by maintenance if that never runs. Returns the jobs retired."""
        from application.service import ApplicationService

        demand_ids = [str(job["demand_id"] or job["reserved_demand_id"]) for job in jobs]
        await ApplicationService.withdraw_demand_in(db, demand_ids=demand_ids, by=PROFILE_RETIRED)
        for job in jobs:
            await _audit(db, "external_job_retired", "External job retired with its delivery profile", job,
                         outcome="retired")
        return [str(job["id"]) for job in jobs]

    async def settle_retired(self, job_ids) -> int:
        """Apply retired jobs' withdrawn demand through the canonical owner
        (``ApplicationService.withdraw_demand``, exactly a download client's
        "remove"): work nobody else needs is cancelled -- its writers stopped,
        DownloadPulse's own provider resources given back -- and leaves the
        ordinary lists; shared work and completed material stay. Idempotent;
        a job whose demand does not exist yet (an admission still in flight)
        is retired when it is accepted. Returns how many were settled."""
        settled = 0
        for job_id in job_ids:
            try:
                async with get_db() as db:
                    row = await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (str(job_id),))
                if row is None or not row["demand_id"]:
                    continue
                await self.application.withdraw_demand((row["demand_id"],), by=PROFILE_RETIRED,
                                                       retire_unclaimed=True)
            except Exception as exc:  # noqa: BLE001 - maintenance completes it
                logger.warning("retired external job %s not yet settled: %s", job_id, sanitize_exception(exc))
                continue
            settled += 1
            await self._refresh_settled(row["id"])
        return settled

    async def _refresh_settled(self, job_id) -> None:
        """Refresh a job whose core settlement is done. A failure leaves the
        projection stale but unsettled, so the ordinary refresh owner
        (``_refresh_unsettled``) converges it on a later pass; the core
        settlement is never repeated for it (its work has reached its end)."""
        try:
            await self._refresh(job_id)
        except Exception as exc:  # noqa: BLE001 - one job never stops the others
            logger.warning("settled external job %s refresh failed: %s", job_id, sanitize_exception(exc))

    async def _admit(self, principal, job: dict, source, acquisition_scopes=None, grouping=None,
                     resource_addresses=None) -> None:
        """Admit through the existing submission seam with the job's reserved
        demand. A refusal admitted nothing: the reservation is forgotten. An
        unknown outcome keeps it, and a retry (or maintenance) completes it
        from the ledger -- never by admitting twice."""
        from application.service import AcquisitionScopeRequired, LocalNetworkConfirmationRequired
        from transfers.errors import Retryability, TransferError

        demand = SubmissionDemand(principal.account_id, principal.credential_id, id=job["reserved_demand_id"])
        application = self.application
        try:
            if source.kind == "links":
                await application.submit_links(list(source.links), selection_mode="all", demand=demand,
                                               **({"acquisition_scopes": acquisition_scopes}
                                                  if acquisition_scopes else {}),
                                               **({"grouping": grouping} if grouping else {}),
                                               **({"resource_addresses": resource_addresses}
                                                  if resource_addresses else {}))
            elif source.kind == "magnet":
                await application.submit_magnet(source.magnet, source="external", selection_mode="all", demand=demand)
            elif source.kind == "nzb_link":
                await application.submit_nzb_link(source.url, source="external", demand=demand)
            elif source.kind == "metalink":
                async def descriptor(data=source.metalink):
                    yield data

                await application.submit_meta4(descriptor(), source.filename, source="external",
                                               selection_mode="all", demand=demand)
            elif source.kind == "nzb":
                # Staged and read by the existing NZB reader before admission.
                await application.submit_nzb(source.nzb, source.filename, source="external", demand=demand,
                                             validate=True)
            else:
                await application.submit_torrent(source.torrent, source.filename, source="external",
                                                 selection_mode="all", demand=demand)
        except LocalNetworkConfirmationRequired:
            await self._forget(job)
            raise ExternalRefused("local_network_confirmation_required",
                                  "This source is on the private network and needs an operator's confirmation") from None
        except AcquisitionScopeRequired as exc:
            await self._forget(job)
            # Each asking link by its position and its choices (never the
            # caller's own input echoed back): the client answers with
            # ``acquisition_scopes`` under a new key.
            raise ExternalRefused("acquisition_scope_required",
                                  "A link names one item inside a collection; submit the item or the collection",
                                  links=[dict(link) for link in exc.links]) from None
        except ValueError as exc:
            await self._forget(job)
            raise ExternalRefused("invalid_source", sanitize_exception(exc, max_length=200)) from None
        except TransferError as exc:
            if await self.repository.demand(job["reserved_demand_id"]) is None:
                await self._forget(job)
            status = int(getattr(exc, "status_code", 0) or 0)
            retryable = exc.error.retryability is not Retryability.NEVER
            code = "source_unavailable" if status >= 500 or retryable else "source_refused"
            raise ExternalRefused(code, "The source was refused: " + str(exc.error.category),
                                  status=503 if code == "source_unavailable" else 422, retryable=retryable) from None
        except Exception as exc:
            if await self.repository.demand(job["reserved_demand_id"]) is None and not isinstance(
                    exc, (asyncio.CancelledError,)):
                logger.warning("external submission not admitted (client %s): %s", job["client_id"],
                               sanitize_exception(exc, max_length=200))
                raise ExternalRefused("submission_outcome_unknown",
                                      "The submission could not be completed; retry with the same idempotency key",
                                      status=503, retryable=True) from None
            raise

    async def _forget(self, job: dict) -> None:
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                f"""DELETE FROM external_jobs WHERE id=? AND demand_id IS NULL
                   AND NOT {fulfilled.demand_registered_sql("external_jobs.reserved_demand_id")}""", (job["id"],))
            await db.commit()

    async def _accept(self, job: dict) -> dict:
        """Bind the job to its now-durable demand: accepted exactly once."""
        demand = await self.repository.demand(job["reserved_demand_id"])
        if demand is None:
            raise ExternalRefused("submission_outcome_unknown",
                                  "The submission is not yet registered; retry with the same idempotency key",
                                  status=503, retryable=True)
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job["id"],))
            if row is not None and not row["demand_id"]:
                now = _now()
                await db.execute("UPDATE external_jobs SET demand_id=?, accepted_at=?, updated_at=? WHERE id=?",
                                 (row["reserved_demand_id"], now, now, row["id"]))
                await _audit(db, "external_job_accepted", "External job accepted", row,
                             transfer_id=int(demand["transfer_id"]), outcome="accepted")
                profile = (_settings().external_delivery.by_id(row["profile_id"])
                           if _kind(row) != BROWSER else None)
                if _kind(row) != BROWSER and (profile is None or row["client_id"] not in profile.clients):
                    # Its admission was in flight when an Admin retired the
                    # profile (or this client from it): the retirement
                    # covers it, in this same commit.
                    await self.retire_dependents_in(db, [dict(row)])
            await db.commit()
        retired = await self._retired(job["id"])
        if retired:
            await self.settle_retired([job["id"]])
        return await self._refresh(job["id"])

    async def _retired(self, job_id: str) -> bool:
        async with get_db() as db:
            row = await db.fetchone(
                f"""SELECT 1 FROM external_jobs j
                   WHERE j.id=? AND {fulfilled.demand_withdrawn_by_sql("j.demand_id")}""", (str(job_id), PROFILE_RETIRED))
        return row is not None

    # ── reads ───────────────────────────────────────────────────────────────

    async def _owned(self, principal: Principal, job_id: str) -> dict:
        client_id = client_of(principal)
        async with get_db() as db:
            row = await db.fetchone(
                "SELECT * FROM external_jobs WHERE id=? AND client_id=? AND demand_id IS NOT NULL",
                (str(job_id or "")[:64], client_id))
        if row is None or str(row["account_id"]) not in set(await owned_account_ids(principal.account_id)):
            # Another client's job is indistinguishable from none.
            raise ExternalRefused("job_not_found", "Job not found", status=404)
        return row

    async def job(self, principal: Principal, job_id: str) -> dict:
        row = await self._owned(principal, job_id)
        return await self._view(await self._refresh(row["id"]))

    async def jobs(self, principal: Principal, *, after: int = 0, limit: int = DEFAULT_PAGE,
                   phase: str | None = None) -> dict:
        client_id = client_of(principal)
        owners = await owned_account_ids(principal.account_id)
        limit = max(1, min(int(limit), MAX_PAGE))
        if phase is not None and phase not in _PHASES:
            raise ExternalRefused("invalid_request", "Unknown phase")
        await self._refresh_unsettled(client_id=client_id)
        marks = ",".join("?" * len(owners))
        params: list = [client_id, *owners, int(after)]
        where = ""
        if phase is not None:
            where = " AND json_extract(projection,'$.phase')=?"
            params.append(phase)
        async with get_db() as db:
            rows = await db.fetchall(
                f"""SELECT * FROM external_jobs WHERE client_id=? AND account_id IN ({marks})
                    AND demand_id IS NOT NULL AND change_seq>?{where} ORDER BY change_seq LIMIT ?""",
                (*params, limit + 1))
            high = await db.fetchone(
                f"SELECT COALESCE(MAX(change_seq),0) AS n FROM external_jobs WHERE client_id=? "
                f"AND account_id IN ({marks}) AND demand_id IS NOT NULL", (client_id, *owners))
        more = len(rows) > limit
        rows = rows[:limit]
        return {"jobs": [await self._view(row) for row in rows],
                "next_cursor": int(rows[-1]["change_seq"]) if rows else int(after),
                "more": more, "high_water": int(high["n"])}

    async def telemetry(self, principal: Principal) -> dict:
        """The live figures of this client's downloads that are downloading now
        (the browser's open popup, ~2 Hz): each one's current progress, estimate
        and rate, as its job view shows them, read from their one owners now --
        ``_effective_progress`` for the progress (the figure the live sampler
        persists every 0.5 s), ``TransferEngine.acquisition_progress`` for the
        estimate and rate. A read only: no job is refreshed, nothing is written
        and no cursor moves; which jobs are downloading is the projection's own
        answer (``reason``), so a job that stops downloading leaves this answer
        at the next listing's refresh. The same isolation as ``jobs``: this
        client's jobs of its own accounts, nothing of anyone else's.

        Complete, not truncated: every such job is answered, bounded by the
        client's own active-job limit (``MAX_ACTIVE_JOBS_PER_CLIENT``, which no
        client's unfinished jobs can exceed) -- never by transfer concurrency,
        since any number of a client's jobs may be served by one transfer (a
        repeated send, a consolidation). Its work follows the transfers, not
        the jobs: one query for the jobs and their transfers, then once per
        distinct serving transfer its serving answer, facts, progress and
        (one call for all) estimate and rate, shared by every job it serves."""
        client_id = client_of(principal)
        owners = await owned_account_ids(principal.account_id)
        marks = ",".join("?" * len(owners))
        async with get_db() as db:
            rows = await db.fetchall(
                f"""SELECT j.id, j.projection, {fulfilled.demand_transfer_sql("j.demand_id")} AS transfer_id
                    FROM external_jobs j
                    WHERE j.client_id=? AND j.account_id IN ({marks})
                      AND {fulfilled.demand_registered_sql("j.demand_id")}
                      AND json_extract(j.projection,'$.reason')='downloading'
                      AND COALESCE(json_extract(j.projection,'$.settled'),0)=0
                    ORDER BY j.change_seq LIMIT ?""", (client_id, *owners, MAX_ACTIVE_JOBS_PER_CLIENT))
        serving: dict[int, int] = {}
        for transfer_id in dict.fromkeys(int(row["transfer_id"]) for row in rows):
            serving[transfer_id] = await self._control_target(transfer_id)
        targets = list(dict.fromkeys(serving.values()))
        engine = getattr(self.application, "engine", None)
        etas, rates = await engine.acquisition_progress(targets) if engine is not None and targets else ({}, {})
        projections = [(row, json.loads(row["projection"]) if row["projection"] else {}) for row in rows]
        # Progress only for the transfers whose jobs say one (as their job view does), each read once.
        wanted = list(dict.fromkeys(serving[int(row["transfer_id"])] for row, projection in projections
                                    if projection.get("progress") is not None))
        facts = await fulfilled.transfer_facts(wanted)
        effective = {target: await self._effective_progress(facts[target]) for target in wanted if target in facts}
        jobs = []
        for row, projection in projections:
            target = serving[int(row["transfer_id"])]
            stored = projection.get("progress")
            progress = {**stored, "effective": effective[target]} if stored is not None and target in effective else stored
            jobs.append({"id": row["id"], "progress": progress,
                         "estimate": acquisition_eta_payload(etas.get(target)),
                         "bytes_per_second": rates.get(target)})
        return {"jobs": jobs}

    async def visible(self, principal: Principal, *, settled: bool, category: str | None = None, start: int = 0,
                      limit: int = MAX_ACTIVE_JOBS_PER_CLIENT, kinds: tuple[str, ...] | None = None) -> dict:
        """The client's jobs still in its view (``_visible``), for a client
        protocol that lists a whole queue or history rather than polling by
        cursor: unfinished jobs (``settled=False``) oldest first, or finished
        ones -- completed or failed -- newest first, each finished job with
        its delivery (files only while available, re-verified now: a listing
        that offers a path to import from must not repeat a stale one).
        ``category``, when given, is matched exactly as the job recorded it;
        ``kinds``, when given, limits the listing to those source kinds.
        The same predicate as ``_visible``. Bounded by ``limit``."""
        client_id = client_of(principal)
        owners = await owned_account_ids(principal.account_id)
        await self._refresh_unsettled(client_id=client_id)
        phases = ("completed", "failed") if settled else ("accepted", "queued", "processing")
        marks = ",".join("?" * len(owners))
        params: list = [client_id, *owners, *phases]
        where = ""
        if category is not None:
            where = " AND category=?"
            params.append(category)
        if kinds is not None:
            where += f" AND source_kind IN ({','.join('?' * len(kinds)) or 'NULL'})"
            params.extend(kinds)
        order = "updated_at DESC, id" if settled else "created_at, id"
        async with get_db() as db:
            total = await db.fetchone(
                f"""SELECT COUNT(*) AS n FROM external_jobs WHERE client_id=? AND account_id IN ({marks})
                    AND demand_id IS NOT NULL AND json_extract(projection,'$.phase') IN (?,?{',?' if not settled else ''})
                    AND COALESCE(json_extract(projection,'$.delivery.state'),'') NOT IN ('acknowledged','expired')
                    AND json_extract(projection,'$.delivery.acknowledged_at') IS NULL
                    {where}""", tuple(params))
            rows = await db.fetchall(
                f"""SELECT * FROM external_jobs WHERE client_id=? AND account_id IN ({marks})
                    AND demand_id IS NOT NULL AND json_extract(projection,'$.phase') IN (?,?{',?' if not settled else ''})
                    AND COALESCE(json_extract(projection,'$.delivery.state'),'') NOT IN ('acknowledged','expired')
                    AND json_extract(projection,'$.delivery.acknowledged_at') IS NULL
                    {where} ORDER BY {order} LIMIT ? OFFSET ?""",
                (*params, max(0, int(limit)), max(0, int(start))))
        jobs = []
        for row in rows:
            if settled and json.loads(row["projection"] or "{}").get("phase") == "completed":
                row = await self._refresh(row["id"])
                view = await self._view(row)
                view["delivery"] = await self._delivery_view(row, include_files=True)
            else:
                view = await self._view(row)
            jobs.append(view)
        return {"jobs": jobs, "total": int(total["n"]), "globally_paused": await self.repository.globally_paused()}

    async def delivery(self, principal: Principal, job_id: str) -> dict:
        row = await self._owned(principal, job_id)
        _delivered_kind(row)
        row = await self._refresh(row["id"])
        return await self._delivery_view(row, include_files=True)

    # ── withdrawal ──────────────────────────────────────────────────────────

    async def withdraw(self, principal: Principal, job_id: str, *, retire_unclaimed: bool = False) -> dict:
        """Withdraw the job's own demand. ``retire_unclaimed`` (a download
        client's "remove"): the work it served, once cancelled and needed by
        nobody, also leaves the ordinary transfer lists
        (``ApplicationService.withdraw_demand``)."""
        row = await self._owned(principal, job_id)
        _admit_mutation(row["client_id"])
        demand = await self.repository.demand(row["demand_id"])
        already = demand is not None and demand["withdrawn_at"] is not None
        if not already:
            await self.application.withdraw_demand((row["demand_id"],), by=f"external:{row['client_id']}",
                                                   retire_unclaimed=retire_unclaimed)
            async with get_db() as db:
                await db.execute("BEGIN IMMEDIATE")
                await _audit(db, "external_job_withdrawn", "External job withdrawn by its client", row,
                             transfer_id=int(demand["transfer_id"]) if demand else None, outcome="withdrawn")
                await db.commit()
        await request_contexts.release_ended(row["demand_id"])   # eagerly, by settle()'s own rule
        await self._reconcile_controls(job_id=row["id"])
        view = await self._view(await self._refresh(row["id"]))
        return {**view, "already_withdrawn": already}

    # ── a playlist's choice of videos (B3-3, operator 2026-12-12) ───────────
    #
    # DownloadPulse holds a collection of independent members (a playlist) at its
    # Select entries until its person chooses. The browser that sent it may show
    # that same choice and answer it, within the boundaries the controls keep:
    # only this browser's own job (``_owned``); only the pending choice DownloadPulse
    # itself offers, its own entries by their own ids, with the dialog's public
    # fields only; decided only while this browser's request is the transfer's one
    # demand and the person's role may choose files (``TRANSFERS_DESTROY``, as the
    # dialog's Confirm requires); committed through the dialog's own owner
    # (``ApplicationService.confirm_file_selection``), fenced by that demand. Cancel
    # is the job's own withdrawal. Nothing is admitted and no authority is added.

    async def _choice_pending(self, transfer_id: int) -> bool:
        return _awaiting_choice(await self._selection_presentation(transfer_id))

    async def _selection_presentation(self, transfer_id: int) -> dict | None:
        try:
            return await self.application.file_selection(int(transfer_id))
        except KeyError:
            return None

    async def _may_choose(self, job: dict, principal: Principal, transfer_id: int) -> tuple[bool, frozenset]:
        """Whether this browser may answer the transfer's choice, and the demand the
        commit must still find: its own job's alone."""
        mine = frozenset({str(job["demand_id"])})
        if not account_permits(principal, Capability.TRANSFERS_DESTROY):
            return False, mine
        outstanding = {str(row["id"]) for row in await self.repository.outstanding_demand(int(transfer_id))}
        return outstanding == set(mine), mine

    async def selection(self, principal: Principal, job_id: str) -> dict:
        """The choice DownloadPulse holds this browser's job at, if any: ``{"awaiting":
        false}`` otherwise. ``decidable``: whether this browser may answer it (else
        it is answered in DownloadPulse)."""
        row = await self._owned(principal, job_id)
        return await self._selection_view(row, principal)

    async def _selection_view(self, job: dict, principal: Principal) -> dict:
        demand = await self.repository.demand(job["demand_id"])
        if demand is None or demand["withdrawn_at"] is not None:
            return {"awaiting": False}
        transfer_id = int(demand["transfer_id"])
        view = await self._selection_presentation(transfer_id)
        if not _awaiting_choice(view):
            return {"awaiting": False}
        decidable, _expected = await self._may_choose(job, principal, transfer_id)
        title = (await self.repository.display_name_records((transfer_id,))).get(transfer_id)
        return {
            "awaiting": True, "decidable": decidable, "manifest_id": str(view["manifest_id"]),
            "title": title.text if title is not None else None,
            "entries": [{"entry_id": str(entry["entry_id"]), "name": str(entry["name"]),
                         "size_bytes": int(entry.get("size_bytes") or 0)} for entry in view.get("entries", [])],
            "selected_entry_ids": [str(item) for item in view.get("selected_entry_ids") or []],
            "source_truncated": bool(view.get("source_truncated")), "source_total": view.get("source_total"),
        }

    async def choose(self, principal: Principal, job_id: str, body: dict) -> dict:
        """Answer the job's pending choice with DownloadPulse's own entries
        (``{manifest_id, entry_ids}``), exactly as the Select entries dialog's
        Confirm does."""
        row = await self._owned(principal, job_id)
        if not isinstance(body, dict) or set(body) - {"manifest_id", "entry_ids"}:
            raise ExternalRefused("invalid_request", "Only manifest_id and entry_ids are accepted")
        manifest_id, entry_ids = body.get("manifest_id"), body.get("entry_ids")
        if not isinstance(manifest_id, str) or not 0 < len(manifest_id) <= 128 \
                or not isinstance(entry_ids, list) or not 0 < len(entry_ids) <= fs.MAX_SELECTION_ENTRIES \
                or not all(isinstance(item, str) and 0 < len(item) <= 128 for item in entry_ids):
            raise ExternalRefused("invalid_request", "manifest_id and one or more entry_ids are required")
        _admit_mutation(row["client_id"])
        await self._choose(row, principal, manifest_id, entry_ids)
        return {**await self._view(await self._refresh(row["id"])), "chosen": len(entry_ids)}

    async def _choose(self, job: dict, principal: Principal, manifest_id: str, entry_ids: list) -> None:
        demand = await self.repository.demand(job["demand_id"])
        if demand is not None and demand["withdrawn_at"] is not None and demand["withdrawn_by"] == HANDED_OFF:
            # Individual transfers: chosen, and each chosen video is its own job now.
            raise ExternalRefused("selection_not_pending", "This choice was already made", status=409)
        if demand is None or demand["withdrawn_at"] is not None:
            raise ExternalRefused("job_withdrawn", "This download was removed", status=409)
        transfer_id = int(demand["transfer_id"])
        if not _awaiting_choice(await self._selection_presentation(transfer_id)):
            raise ExternalRefused("selection_not_pending", "Nothing is waiting to be chosen", status=409)
        decidable, expected = await self._may_choose(job, principal, transfer_id)
        if not decidable:
            raise ExternalRefused("selection_elsewhere", "Choose in DownloadPulse", status=409)
        try:
            result = await self.application.confirm_file_selection(
                transfer_id, manifest_id, list(entry_ids), expected_demand=expected)
        except KeyError:
            raise ExternalRefused("selection_not_pending", "Nothing is waiting to be chosen", status=409) from None
        if result.outcome == fs.SelectionOutcome.REFUSED:
            raise ExternalRefused("client_job_limit" if result.code == "client_job_limit" else "selection_refused",
                                  "These videos cannot be added right now", status=429 if
                                  result.code == "client_job_limit" else 409, retryable=True)
        if result.outcome in {fs.SelectionOutcome.CONFLICT, fs.SelectionOutcome.NOT_FOUND}:
            raise ExternalRefused("selection_not_pending", "This choice was already made", status=409)
        if result.outcome == fs.SelectionOutcome.INVALID:
            raise ExternalRefused("invalid_request", "Those entries are not this playlist's")

    # ── a sign-in DownloadPulse asks for (WS2.1, INPUT_REQUIRED) ─────────────
    #
    # DownloadPulse alone decides that a transfer needs input and what it may be
    # (its current challenge: ``transfers.input_required``). The browser that sent
    # the download may show that same question and answer it, as Select entries'
    # choice is answered above: only this browser's own job (``_owned``); only the
    # current challenge, by its id and generation; decided only while this
    # browser's request is the transfer's one demand, and the person's role may
    # answer input (``TRANSFERS_OPERATE``, as the application's input route
    # requires). The answer goes through the application's own input command,
    # fenced again by that demand, to the one broker that holds it in memory
    # only; the broker takes it only while that demand is still the transfer's
    # one demand (``_engine_base`` receipt and take fences). That fence governs
    # the browser's answer up to its consumption, nothing after: once taken, the
    # answer is the transfer's sign-in material and follows the established
    # lineage, adoption and proof-lease rules (INPUT_REQUIRED_LIFECYCLE.md),
    # exactly as an answer given in DownloadPulse does. Cancel is the job's own
    # withdrawal. Where the browser may not answer it is answered in
    # DownloadPulse, and nothing of the question but that is shown.

    _INPUT_REASONS = frozenset({"auth_required", "server_identity_required"})
    _INPUT_FIELDS = ("username", "password", "private_key", "passphrase")
    MAX_INPUT_BYTES = 512 * 1024

    async def _may_answer(self, job: dict, principal: Principal, transfer_id: int) -> tuple[bool, frozenset]:
        mine = frozenset({str(job["demand_id"])})
        if not account_permits(principal, Capability.TRANSFERS_OPERATE):
            return False, mine
        outstanding = {str(row["id"]) for row in await self.repository.outstanding_demand(int(transfer_id))}
        return outstanding == set(mine), mine

    async def _pending_challenge(self, job: dict):
        """``(transfer_id, challenge)`` the job's transfer waits on, or ``(None, None)``."""
        demand = await self.repository.demand(job["demand_id"])
        if demand is None or demand["withdrawn_at"] is not None:
            return None, None
        transfer_id = int(demand["transfer_id"])
        engine = self.application.engine
        transfer = await self.repository.get(transfer_id)
        if transfer is None or str(getattr(transfer.state, "value", transfer.state)) != "input_required":
            return transfer_id, None
        challenge = await engine.challenges.current(transfer_id)
        if challenge is None or challenge.reason.value not in self._INPUT_REASONS:
            return transfer_id, None
        return transfer_id, challenge

    async def input(self, principal: Principal, job_id: str) -> dict:
        """The question DownloadPulse holds this browser's job at, if any:
        ``{"awaiting": false}`` otherwise. ``decidable``: whether this browser
        may answer it; only then is the question itself (its public descriptor,
        the one the application shows) included."""
        from transfers.input_required import challenge_recipient, public_challenge
        row = await self._owned(principal, job_id)
        transfer_id, challenge = await self._pending_challenge(row)
        if challenge is None:
            return {"awaiting": False}
        decidable, _mine = await self._may_answer(row, principal, transfer_id)
        if not decidable:
            return {"awaiting": True, "decidable": False}
        return {"awaiting": True, "decidable": True,
                "challenge": public_challenge(challenge, await challenge_recipient(self.repository, challenge))}

    async def answer_input(self, principal: Principal, job_id: str, body: dict) -> dict:
        """Answer the job's current question (``{challenge_id, generation, method,
        <the method's fields>}``) through the application's own input command.
        The answer acknowledges receipt only: the question closes when
        DownloadPulse says so. Nothing submitted is echoed, kept or logged."""
        values: dict = {}
        try:
            row = await self._owned(principal, job_id)
            if not isinstance(body, dict) \
                    or set(body) - {"challenge_id", "generation", "method", "binding", *self._INPUT_FIELDS}:
                raise ExternalRefused("invalid_request", "Only the question's own fields are accepted")
            challenge_id, generation, method = body.get("challenge_id"), body.get("generation"), body.get("method")
            binding = body.get("binding")
            # ``binding``: the presentation the browser showed and the person decided on (AUDIT-1.0.16 R2-4):
            # required, so a browser that cannot show what it is answering cannot answer.
            if not isinstance(challenge_id, str) or not 0 < len(challenge_id) <= 128 \
                    or not isinstance(generation, int) or isinstance(generation, bool) \
                    or not isinstance(method, str) or not 0 < len(method) <= 64 \
                    or not isinstance(binding, str) or not 0 < len(binding) <= 128:
                raise ExternalRefused("invalid_request", "challenge_id, generation, method and binding are required")
            values = {name: body[name] for name in self._INPUT_FIELDS if name in body}
            _admit_mutation(row["client_id"])
            transfer_id, challenge = await self._pending_challenge(row)
            if challenge is None:
                demand = await self.repository.demand(row["demand_id"])
                if demand is None or demand["withdrawn_at"] is not None:
                    raise ExternalRefused("job_withdrawn", "This download was removed", status=409)
                raise ExternalRefused("input_not_pending", "Nothing is waiting to be answered", status=409)
            decidable, mine = await self._may_answer(row, principal, transfer_id)
            if not decidable:
                raise ExternalRefused("input_elsewhere", "Answer in DownloadPulse", status=409)
            if challenge.id != challenge_id or challenge.generation != generation:
                raise ExternalRefused("input_stale", "This question was replaced", status=409)
            try:
                await self.application.submit_input(transfer_id, challenge_id=challenge_id, method=method,
                                                    values=values, generation=generation, expected_demand=mine,
                                                    binding=binding)
            except KeyError:
                raise ExternalRefused("input_not_pending", "Nothing is waiting to be answered", status=409) from None
            except InputChallengeChanged:
                raise ExternalRefused("input_stale", "This question was replaced", status=409) from None
            except ValueError:
                # Stale, a field outside the method, missing input, a duplicate pending answer,
                # or the transfer's requests changed: the broker received nothing.
                raise ExternalRefused("input_not_accepted", "The answer was not accepted", status=409) from None
            return {"accepted": True}
        finally:
            values.clear()
            if isinstance(body, dict):
                body.clear()

    # ── the person's own queue order (WS2.2) ────────────────────────────────
    #
    # DownloadPulse's queue is the one order (``torrents.priority``). A browser
    # may rearrange its person's own downloads within the places they already
    # hold there, and nothing else: only this browser's own jobs; only downloads
    # still in the queue whose one demand is this browser's own request (a
    # download someone else also needs is not this browser's to place); only when
    # the person's role may change the queue (``TRANSFERS_OPERATE``); never a
    # download the operator promoted. Every other download keeps its place,
    # nothing is promoted, no running download is interrupted for it, and a
    # rearrangement that would make an existing promotion displace anyone else's
    # running download, or more of it, is refused (``manual_queue_move.rearrange_own``,
    # which decides it).

    async def _movable(self, principal: Principal) -> list[tuple[dict, int]]:
        """This browser's movable jobs, in the queue's order: ``(job, transfer_id)``."""
        if not account_permits(principal, Capability.TRANSFERS_OPERATE):
            return []
        client_id = client_of(principal)
        accounts = set(await owned_account_ids(principal.account_id))
        async with get_db() as db:
            rows = await db.fetchall(
                f"""SELECT j.*, {fulfilled.demand_transfer_sql("j.demand_id")} AS served_transfer_id
                    FROM external_jobs j
                    WHERE j.client_id=? AND j.demand_id IS NOT NULL
                      AND {fulfilled.demand_registered_sql("j.demand_id")}
                      AND NOT {fulfilled.demand_withdrawn_sql("j.demand_id")}""", (client_id,))
        rows = [row for row in rows if str(row["account_id"]) in accounts]
        if not rows:
            return []
        promoted = await self.repository.promoted_queue_members()
        rank = {member: index for index, member in enumerate(await self.repository.queue()) if member not in promoted}
        demands = await self.repository.outstanding_demand_many(int(row["served_transfer_id"]) for row in rows)
        movable = []
        for row in rows:
            transfer_id = int(row["served_transfer_id"])
            if transfer_id in rank and {str(item["id"]) for item in demands.get(transfer_id, [])} == {str(row["demand_id"])}:
                movable.append((row, transfer_id))
        return sorted(movable, key=lambda item: rank[item[1]])

    async def queue_order(self, principal: Principal) -> dict:
        """``{"jobs": [job id, ...]}``: this browser's movable downloads, first first."""
        return {"jobs": [str(row["id"]) for row, _transfer in await self._movable(principal)]}

    async def reorder(self, principal: Principal, body: dict) -> dict:
        """Place this browser's movable downloads in a new order (``{order, expected}``,
        both its job ids: ``expected`` the order it was shown). Refused unchanged
        (``queue_changed``) when that is no longer the order; the browser reads it
        again. Answers the order now."""
        client_id = client_of(principal)
        if not isinstance(body, dict) or set(body) - {"order", "expected"}:
            raise ExternalRefused("invalid_request", "Only order and expected are accepted")
        order, expected = body.get("order"), body.get("expected")
        if not isinstance(order, list) or not isinstance(expected, list) or not 0 < len(expected) <= MAX_ACTIVE_JOBS_PER_CLIENT \
                or not all(isinstance(item, str) and 0 < len(item) <= 64 for item in [*order, *expected]) \
                or sorted(order) != sorted(expected) or len(set(expected)) != len(expected):
            raise ExternalRefused("invalid_request", "order must rearrange exactly the jobs in expected")
        _admit_mutation(client_id)
        from transfers.manual_queue_move import QueueMoveRefused
        movable = await self._movable(principal)
        if [str(row["id"]) for row, _transfer in movable] != expected:
            raise ExternalRefused("queue_changed", "The order changed; read it again", status=409)
        by_job = {str(row["id"]): (row, transfer_id) for row, transfer_id in movable}
        try:
            committed = await self.application.rearrange_own_queue(
                tuple(by_job[item][1] for item in order), expected=tuple(by_job[item][1] for item in expected),
                demand_fence={transfer_id: frozenset({str(row["demand_id"])}) for row, transfer_id in movable})
        except QueueMoveRefused:
            committed = False
        if not committed:
            raise ExternalRefused("queue_changed", "The order changed; read it again", status=409)
        return await self.queue_order(principal)

    # ── advisory pause / resume ─────────────────────────────────────────────

    async def control(self, principal: Principal, job_id: str, body: dict) -> dict:
        row = await self._owned(principal, job_id)
        if not isinstance(body, dict) or body.get("kind") not in {"pause", "resume"}:
            raise ExternalRefused("invalid_request", "kind must be pause or resume")
        request_key = _key(body.get("request_key"))
        if set(body) - {"kind", "request_key"}:
            raise ExternalRefused("invalid_request", "Only kind and request_key are accepted")
        _admit_mutation(row["client_id"])
        async with _lock(_control_locks, row["id"]):
            async with get_db() as db:
                existing = await db.fetchone("SELECT * FROM external_controls WHERE job_id=? AND request_key=?",
                                             (row["id"], request_key))
                count = await db.fetchone("SELECT COUNT(*) AS n FROM external_controls WHERE job_id=?", (row["id"],))
            if existing is not None:
                if existing["kind"] != body["kind"]:
                    raise ExternalRefused("control_conflict", "This request key was used for another control",
                                          status=409)
                if existing["disposition"] == "pending":
                    # An interrupted request, retried under its own identity:
                    # settled from what the pause owner shows, never re-applied.
                    existing = await self._recover_pending(existing)
                return {**await self._control_view(existing), "replayed": True}
            if int(count["n"]) >= MAX_CONTROLS_PER_JOB:
                raise ExternalRefused("control_limit", "This job has too many control requests", status=429)
            control_id = "ctl_" + uuid.uuid4().hex
            decision = await self._adjudicate(row, principal, request_key, body["kind"], control_id)
            control = await self._record_control(row, principal, request_key, body["kind"], decision, control_id)
        await self._refresh(row["id"])
        return {**await self._control_view(control), "replayed": False}

    async def _adjudicate(self, job: dict, principal: Principal, request_key: str, kind: str,
                          control_id: str) -> dict:
        """DownloadPulse's decision on one advisory request, made and applied
        on the operator-control boundary so no operator control interleaves
        between what it read and what it did. A pause is applied as this
        control's own hold (``holder``); a resume releases only that exact
        hold, fenced by its generation at the pause owner
        (``TransferRepository.set_pause_and_fence``). Ownership that cannot be
        proven is never assumed: the request is declined.

        A decision that applies a transition is first recorded ``pending``
        (``_write_pending``), committed before the transition, so no
        interruption can leave a hold this owner does not know about."""
        demand = await self.repository.demand(job["demand_id"])
        transfer_id = await self._control_target(int(demand["transfer_id"]))
        if demand["withdrawn_at"] is not None:
            return {"disposition": "declined", "reason": "job_withdrawn", "transfer_id": transfer_id}
        holder = _holder(control_id)
        person = _person_controls(job, principal)

        async def decide_as_person():
            # The person's own Pause/Resume, exactly DownloadPulse's (``engine.pause``
            # / ``engine.resume``), except that a browser never lifts a global pause.
            status = await self._status(transfer_id)
            globally = await self.repository.globally_paused()
            hold = await self.repository.pause_hold(transfer_id)
            paused = bool(hold and hold["paused"]) or status == "paused"
            if status in _TERMINAL or status is None:
                return {"disposition": "declined", "reason": "already_settled"}
            if globally:
                return {"disposition": "declined", "reason": "globally_paused"}
            if kind == "pause":
                if paused:
                    return {"disposition": "honored", "reason": "already_paused"}
                return {"disposition": "honored", "reason": "paused", "apply": ("pause", None)}
            if not paused:
                return {"disposition": "honored", "reason": "not_paused"}
            return {"disposition": "honored", "reason": "resumed", "apply": ("resume", None)}

        async def decide():
            status = await self._status(transfer_id)
            globally = await self.repository.globally_paused()
            hold = await self.repository.pause_hold(transfer_id)
            active = await self._active_pause(job["id"])
            mine = _owns(active, hold)
            paused = bool(hold and hold["paused"]) or status == "paused"
            observed = int(hold["generation"]) if hold else 0
            if status in _TERMINAL or status is None:
                return {"disposition": "declined", "reason": "already_settled"}
            if kind == "pause":
                if mine:
                    return {"disposition": "honored", "reason": "already_paused"}
                if globally:
                    return {"disposition": "declined", "reason": "globally_paused"}
                if paused:
                    return {"disposition": "declined", "reason": "paused_independently"}
                if {str(item["id"]) for item in await self.repository.outstanding_demand(transfer_id)} \
                        != {str(job["demand_id"])}:
                    return {"disposition": "declined", "reason": "shared_interest"}
                await self._write_pending(job, principal, request_key, kind, control_id, transfer_id, holder,
                                          observed)
                return {"disposition": "honored", "reason": "paused", "pending": True,
                        "apply": ("pause", holder)}
            if not mine:
                if paused:
                    return {"disposition": "declined",
                            "reason": "globally_paused" if globally else "paused_independently"}
                return {"disposition": "honored", "reason": "not_paused"}
            if globally:
                return {"disposition": "declined", "reason": "globally_paused"}
            await self._write_pending(job, principal, request_key, kind, control_id, transfer_id,
                                      active["pause_holder"], observed)
            return {"disposition": "honored", "reason": "resumed", "pending": True,
                    "apply": ("release", (active["pause_holder"], int(active["pause_generation"])))}

        from services.maintenance_gate import ApplicationMaintenanceActive
        from transfers.storage import StorageHealthError

        try:
            decision = await self.application.adjudicated_control(
                transfer_id, decide_as_person if person else decide)
        except (ApplicationMaintenanceActive, StorageHealthError) as exc:  # refused before decide: nothing applied
            logger.info("external control not applied (job %s): %s", job["id"], type(exc).__name__)
            decision = {"disposition": "declined", "reason": "maintenance_active", "retryable": True}
        applied, hold = decision.pop("applied", ()), decision.pop("hold", None)
        if person:
            if decision["reason"] == "paused" and hold and hold["paused"] and not hold["holder"]:
                decision["pause_generation"] = int(hold["generation"])
            decision["transfer_id"] = transfer_id
            return decision
        if decision["reason"] == "paused":
            if hold and hold["paused"] and hold["holder"] == holder:
                decision.update(pause_holder=holder, pause_generation=int(hold["generation"]))
            else:
                decision.update(disposition="declined", reason="ownership_unproven")
        elif decision["reason"] == "resumed" and applied is None:
            # The pause owner refused the fenced release: not provably ours.
            decision.update(disposition="declined", reason="ownership_unproven")
        decision["transfer_id"] = transfer_id
        # Demand admitted between the check and the pause: the pause cannot
        # stand against another requester's interest.
        if (kind == "pause" and decision["disposition"] == "honored" and decision["reason"] == "paused"
                and {str(item["id"]) for item in await self.repository.outstanding_demand(transfer_id)}
                != {str(job["demand_id"])}):
            decision["revoke"] = "shared_interest_joined"
        return decision

    @staticmethod
    async def _write_pending(job: dict, principal: Principal, request_key: str, kind: str, control_id: str,
                             transfer_id: int, holder: str, observed: int) -> None:
        """The durable pre-application record: this request, the hold it is
        about to apply (pause) or release (resume), and the pause-intent
        generation observed before it -- committed before the transition."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """INSERT INTO external_controls(id,job_id,request_key,kind,credential_id,disposition,reason,
                       transfer_id,pause_holder,observed_generation,created_at)
                   VALUES(?,?,?,?,?,'pending','applying',?,?,?,?)""",
                (control_id, job["id"], request_key, kind, principal.credential_id, transfer_id, holder,
                 int(observed), _now()))
            await db.commit()

    async def _record_control(self, job: dict, principal: Principal, request_key: str, kind: str,
                              decision: dict, control_id: str) -> dict:
        """The decision's durable result: a pending record is completed in
        place; a decision that applied nothing is recorded new."""
        now = _now()
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            if decision["disposition"] == "honored" and decision["reason"] in {"paused", "resumed"}:
                # A new applied decision retires the job's earlier active one.
                await db.execute(
                    """UPDATE external_controls SET retired_at=?, retired_reason=?
                       WHERE job_id=? AND kind='pause' AND disposition='honored' AND retired_at IS NULL""",
                    (now, "resumed_by_client" if kind == "resume" else "superseded", job["id"]))
            if decision.get("pending"):
                await db.execute(
                    """UPDATE external_controls SET disposition=?, reason=?, pause_generation=?
                       WHERE id=? AND disposition='pending'""",
                    (decision["disposition"], decision["reason"], decision.get("pause_generation"), control_id))
            else:
                await db.execute(
                    """INSERT INTO external_controls(id,job_id,request_key,kind,credential_id,disposition,reason,
                           transfer_id,pause_holder,pause_generation,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (control_id, job["id"], request_key, kind, principal.credential_id, decision["disposition"],
                     decision["reason"], decision.get("transfer_id"), decision.get("pause_holder"),
                     decision.get("pause_generation"), now))
            await _audit(db, "external_control_decided", f"External {kind} request {decision['disposition']}", job,
                         transfer_id=decision.get("transfer_id"), outcome=decision["disposition"],
                         detail=decision["reason"])
            await db.commit()
            control = await db.fetchone("SELECT * FROM external_controls WHERE id=?", (control_id,))
        if decision.get("revoke"):
            await self._reconcile_controls(job_id=job["id"])
            async with get_db() as db:
                control = await db.fetchone("SELECT * FROM external_controls WHERE id=?", (control_id,))
        return control

    async def _recover_pending(self, control: dict) -> dict:
        """Settle a control an interruption left ``pending``, from what the
        pause owner shows -- read on the operator-control boundary, applying
        nothing (the caller holds the job's control lock):

        * pause, the intent is still exactly this control's hold -> it was
          applied and is still ours: ``honored`` with the hold's generation
          (an ordinary standing client hold from now on);
        * pause, the intent generation is still the one observed before the
          transition (and the transfer is not settled) -> nothing was ever
          written: ``declined / interrupted``;
        * resume, the hold it was releasing is still exactly the client's ->
          the release never happened: ``declined / interrupted``;
        * otherwise something wrote the intent since -- possibly this
          transition, possibly an operator after it -- so ownership cannot be
          proven: ``superseded / interrupted_unconfirmed``, and nothing is
          touched. A resume's released pause control is retired with it.

        Never re-applies, never creates a hold, never lifts one."""
        transfer_id = int(control["transfer_id"])

        async def decide():
            hold = await self.repository.pause_hold(transfer_id)
            status = await self._status(transfer_id)
            generation = int(hold["generation"]) if hold else 0
            untouched = generation == int(control["observed_generation"] or 0) and status not in _TERMINAL
            if control["kind"] == "pause":
                if hold is not None and hold["paused"] and hold["holder"] == control["pause_holder"]:
                    return {"outcome": ("honored", "paused", generation)}
                if untouched:
                    return {"outcome": ("declined", "interrupted", None)}
                return {"outcome": ("superseded", "interrupted_unconfirmed", None)}
            active = await self._active_pause(control["job_id"])
            if _owns(active, hold):
                return {"outcome": ("declined", "interrupted", None)}
            return {"outcome": ("superseded", "interrupted_unconfirmed", None)}

        decision = await self.application.adjudicated_control(transfer_id, decide)
        disposition, reason, generation = decision["outcome"]
        now = _now()
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            job = await db.fetchone("SELECT id, client_id FROM external_jobs WHERE id=?", (control["job_id"],))
            cursor = await db.execute(
                "UPDATE external_controls SET disposition=?, reason=?, pause_generation=? WHERE id=? "
                "AND disposition='pending'", (disposition, reason, generation, control["id"]))
            if cursor.rowcount:
                if control["kind"] == "pause" and disposition == "honored":
                    await db.execute(
                        """UPDATE external_controls SET retired_at=?, retired_reason='superseded'
                           WHERE job_id=? AND kind='pause' AND disposition='honored' AND retired_at IS NULL
                           AND id<>?""", (now, control["job_id"], control["id"]))
                if control["kind"] == "resume" and disposition == "superseded":
                    await db.execute(
                        """UPDATE external_controls SET retired_at=?, retired_reason='interrupted_unconfirmed'
                           WHERE job_id=? AND kind='pause' AND disposition='honored' AND retired_at IS NULL
                           AND pause_holder=?""", (now, control["job_id"], control["pause_holder"]))
                await _audit(db, "external_control_decided",
                             f"Interrupted external {control['kind']} request settled", job,
                             transfer_id=transfer_id, outcome=disposition, detail=reason)
            await db.commit()
            return await db.fetchone("SELECT * FROM external_controls WHERE id=?", (control["id"],))

    async def _recover_interrupted(self, limit: int = 200) -> int:
        """Every control an interruption left pending, each settled under its
        job's control lock (so an in-flight request is never mistaken for an
        interrupted one in this process)."""
        async with get_db() as db:
            rows = await db.fetchall("SELECT id, job_id FROM external_controls WHERE disposition='pending' "
                                     "ORDER BY created_at LIMIT ?", (int(limit),))
        settled = 0
        for row in rows:
            async with _lock(_control_locks, row["job_id"]):
                async with get_db() as db:
                    control = await db.fetchone("SELECT * FROM external_controls WHERE id=? "
                                                "AND disposition='pending'", (row["id"],))
                if control is None:
                    continue
                try:
                    await self._recover_pending(control)
                except Exception as exc:  # noqa: BLE001 - retried next pass
                    logger.warning("interrupted external control %s not settled yet: %s", row["id"],
                                   sanitize_exception(exc))
                    continue
            settled += 1
            await self._refresh(row["job_id"])
        return settled

    async def _latest_pause(self, job_id: str) -> dict | None:
        """The job's standing applied pause, its person's own included (no holder)."""
        async with get_db() as db:
            return await db.fetchone(
                """SELECT * FROM external_controls WHERE job_id=? AND kind='pause' AND disposition='honored'
                   AND reason='paused' AND retired_at IS NULL ORDER BY created_at DESC LIMIT 1""", (job_id,))

    async def _active_pause(self, job_id: str) -> dict | None:
        async with get_db() as db:
            return await db.fetchone(
                """SELECT * FROM external_controls WHERE job_id=? AND kind='pause' AND disposition='honored'
                   AND retired_at IS NULL AND pause_holder IS NOT NULL ORDER BY created_at DESC LIMIT 1""",
                (job_id,))

    @staticmethod
    async def _status(transfer_id: int) -> str | None:
        row = await fulfilled.transfer_fact(transfer_id)
        return None if row is None else str(row["status"])

    async def _reconcile_controls(self, *, job_id: str | None = None, limit: int = 200) -> int:
        """Re-adjudicate every applied client pause still standing: one whose
        hold an operator, a global control or settlement replaced is retired
        without touching anything; one another requester's demand now shares,
        or whose job was withdrawn while others still need the work, is
        released -- only through the fenced release of that exact hold, so a
        hold that is no longer provably the client's is never lifted.
        Idempotent; derived from durable state alone."""
        async with get_db() as db:
            rows = await db.fetchall(
                f"""SELECT c.*, j.demand_id, j.client_id FROM external_controls c JOIN external_jobs j ON j.id=c.job_id
                    WHERE c.kind='pause' AND c.disposition='honored' AND c.retired_at IS NULL
                    AND c.pause_holder IS NOT NULL {'AND c.job_id=?' if job_id else ''}
                    ORDER BY c.created_at LIMIT ?""", ((job_id,) if job_id else ()) + (int(limit),))
        changed = 0
        for control in rows:
            transfer_id = int(control["transfer_id"])
            demand = await self.repository.demand(control["demand_id"])

            async def decide(control=control, demand=demand, transfer_id=transfer_id):
                hold = await self.repository.pause_hold(transfer_id)
                status = await self._status(transfer_id)
                if not _owns(control, hold):
                    return {"outcome": ("superseded", "operator_changed_pause")}
                if status in _TERMINAL or status is None:
                    return {"outcome": ("superseded", "job_settled")}
                outstanding = {str(item["id"]) for item in await self.repository.outstanding_demand(transfer_id)}
                withdrawn = demand is None or demand["withdrawn_at"] is not None
                if not withdrawn and outstanding == {str(control["demand_id"])}:
                    return {"outcome": None}
                outcome = ("revoked", "job_withdrawn" if withdrawn else "shared_interest_joined")
                if not outstanding:
                    return {"outcome": outcome}      # nobody needs the work: the core settles it
                return {"outcome": outcome, "apply": ("release", (control["pause_holder"],
                                                                  int(control["pause_generation"])))}

            try:
                decision = await self.application.adjudicated_control(transfer_id, decide)
            except Exception as exc:  # noqa: BLE001 - one control never stops the others; retried next pass
                logger.warning("external pause reconciliation deferred (transfer %s): %s", transfer_id,
                               sanitize_exception(exc))
                continue
            outcome = decision["outcome"]
            if "applied" in decision and decision["applied"] is None:
                # The fenced release was refused: no longer provably this
                # client's hold (or a global pause holds it). Never lifted.
                outcome = ("superseded", "operator_changed_pause")
            if outcome is None:
                continue
            disposition, reason = outcome
            async with get_db() as db:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    """UPDATE external_controls SET disposition=CASE WHEN ?='revoked' THEN 'revoked'
                           ELSE disposition END, retired_at=?, retired_reason=? WHERE id=? AND retired_at IS NULL""",
                    (disposition, _now(), reason, control["id"]))
                if cursor.rowcount:
                    job = {"id": control["job_id"], "client_id": control["client_id"]}
                    await _audit(db, "external_control_decided", "External pause released", job,
                                 transfer_id=transfer_id, outcome=disposition, detail=reason)
                await db.commit()
            changed += 1
            await self._refresh(control["job_id"])
        return changed

    # ── delivery acknowledgment ─────────────────────────────────────────────

    async def acknowledge(self, principal: Principal, job_id: str, body: dict) -> dict:
        row = await self._owned(principal, job_id)
        _delivered_kind(row)
        if not isinstance(body, dict):
            raise ExternalRefused("invalid_request", "The request body must be an object")
        delivery_id, generation = body.get("delivery_id"), body.get("generation")
        if not isinstance(delivery_id, str) or not isinstance(generation, int) or isinstance(generation, bool):
            raise ExternalRefused("invalid_request", "delivery_id and an integer generation are required")
        _admit_mutation(row["client_id"])
        if delivery_id != row["delivery_id"]:
            raise ExternalRefused("delivery_mismatch", "That delivery is not this job's", status=409)
        already = False
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            target = await db.fetchone("SELECT * FROM external_deliveries WHERE job_id=? AND generation=?",
                                       (row["id"], generation))
            current = await db.fetchone(
                "SELECT MAX(generation) AS g FROM external_deliveries WHERE job_id=?", (row["id"],))
            if target is None:
                await db.rollback()
                raise ExternalRefused("unknown_generation", "No such delivery generation", status=409)
            if target["superseded_at"] is not None:
                await db.rollback()
                raise ExternalRefused("stale_generation", "A newer delivery generation replaced this one", status=409,
                                      current_generation=int(current["g"]))
            if target["acknowledged_at"] is not None:
                already = True
                await db.rollback()
            else:
                await db.execute(
                    "UPDATE external_deliveries SET acknowledged_at=?, acknowledged_by=? WHERE job_id=? AND generation=?",
                    (_now(), principal.credential_id, row["id"], generation))
                await _audit(db, "external_delivery_acknowledged", "External delivery acknowledged", row,
                             outcome="acknowledged", detail=f"generation {generation}")
                await db.commit()
        await self._retire_after_acknowledgement(row)
        view = await self._delivery_view(await self._refresh(row["id"]), include_files=False)
        return {**view, "already_acknowledged": already}

    async def _retire_after_acknowledgement(self, row: dict) -> None:
        """Once every claim on the job's transfer is settled -- each outstanding
        demand (its own and any consolidated into it) belongs to an external
        job whose CURRENT delivery generation is acknowledged -- ask the core
        to remove the transfer's empty collection folder. Acknowledgement
        alone decides eligibility, never a file's disappearance; a transfer
        served through another transfer, a demand from anyone else (an
        operator's own submission, an unacknowledged client) or a later
        generation keeps everything. Observational: whatever happens here, the
        acknowledgement stands and nothing about the job or transfer changes."""
        try:
            demand = await self.repository.demand(row["demand_id"])
            if demand is None or demand["withdrawn_at"] is not None:
                return
            transfer_id = int(demand["transfer_id"])
            transfer = await fulfilled.transfer_fact(transfer_id)
            if transfer is None or transfer["status"] != "completed":
                return
            if (await self._members(transfer_id, "completed"))["foreign"]:
                return
            outstanding = frozenset(str(item["id"]) for item in await self.repository.outstanding_demand(transfer_id))
            if not outstanding:
                return
            async with get_db() as db:
                if not await _claims_settled(db, outstanding):
                    return
            # The same proof is made again inside the removal's own
            # transaction: a newer, unacknowledged generation committed in
            # between keeps the folder.
            await self.application.retire_vacated_collection(
                transfer_id, expected_demand=outstanding,
                settled=lambda db: _claims_settled(db, outstanding))
        except Exception:  # noqa: BLE001 - an empty folder is never worth a refused acknowledgement
            logger.warning("Delivered folder retirement skipped for external job %s", row.get("id"), exc_info=True)

    # ── projection ──────────────────────────────────────────────────────────

    async def _refresh(self, job_id: str) -> dict:
        """Recompute one accepted job's projection from authoritative state,
        commit a delivery generation its material now earns, and record a
        new revision when anything public changed."""
        async with get_db() as db:
            job = await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))
        if job is None or not job["demand_id"]:
            return job
        _created, unfollowed = await self._follow_handoff(job)
        plan = await self._plan(job)
        if unfollowed:
            # Never settled as handed off while a member it handed off has no
            # job of its own: it stays this browser's, for the operator.
            plan.projection.update(phase="processing", reason="handoff_incomplete", actionability="operator")
        now = _now()
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            job = await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))
            current = await db.fetchone(
                "SELECT * FROM external_deliveries WHERE job_id=? ORDER BY generation DESC LIMIT 1", (job_id,))
            if plan.material_key is not None and (current is None or current["material_key"] != plan.material_key):
                generation = (int(current["generation"]) if current else 0) + 1
                if current is not None:
                    await db.execute("UPDATE external_deliveries SET superseded_at=? WHERE job_id=? AND generation=?",
                                     (now, job_id, current["generation"]))
                await db.execute(
                    """INSERT INTO external_deliveries(job_id,generation,material_key,files,import_root,committed_at,
                           expires_at) VALUES(?,?,?,?,?,?,?)""",
                    (job_id, generation, plan.material_key, json.dumps(plan.files, sort_keys=True), plan.import_root,
                     now, now + plan.retention_hours * 3600))
                await _audit(db, "external_delivery_committed", "External delivery committed", job,
                             transfer_id=plan.transfer_id, outcome="committed", detail=f"generation {generation}")
                current = await db.fetchone(
                    "SELECT * FROM external_deliveries WHERE job_id=? AND generation=?", (job_id, generation))
            elif current is not None:
                reason = plan.unavailable_reason if plan.material_key is None else None
                # Not yet verifiable (executors starting), and material being
                # acquired again (a reopen), are no observation: the committed
                # generation keeps its last observed state.
                if (reason != "verifying_material" and not plan.projection.get("_acquiring")
                        and (current["unavailable_reason"] or None) != reason):
                    await db.execute(
                        "UPDATE external_deliveries SET unavailable_reason=? WHERE job_id=? AND generation=?",
                        (reason, job_id, current["generation"]))
                    if reason:
                        await _audit(db, "external_delivery_unavailable", "External delivery became unavailable",
                                     job, transfer_id=plan.transfer_id, outcome="unavailable", detail=reason,
                                     severity="warning")
                if current["expired_at"] is None and now >= float(current["expires_at"]):
                    await db.execute("UPDATE external_deliveries SET expired_at=? WHERE job_id=? AND generation=?",
                                     (now, job_id, current["generation"]))
                    await _audit(db, "external_delivery_expired", "External delivery retention expired", job,
                                 transfer_id=plan.transfer_id, outcome="expired",
                                 detail=f"generation {current['generation']}")
                current = await db.fetchone(
                    "SELECT * FROM external_deliveries WHERE job_id=? AND generation=?", (job_id, current["generation"]))
            projection = self._finish(plan.projection, current, job, now)
            stored = json.loads(job["projection"]) if job["projection"] else None
            if stored != projection:
                seq = await db.fetchone("SELECT COALESCE(MAX(change_seq),0)+1 AS n FROM external_jobs")
                await db.execute(
                    """UPDATE external_jobs SET projection=?, revision=revision+1, change_seq=?, updated_at=?,
                           refreshed_at=? WHERE id=?""",
                    (json.dumps(projection, sort_keys=True), int(seq["n"]), now, now, job_id))
            else:
                await db.execute("UPDATE external_jobs SET refreshed_at=? WHERE id=?", (now, job_id))
            await db.commit()
            return await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))

    @staticmethod
    def _finish(projection: dict, current: dict | None, job: dict, now: float) -> dict:
        """Fold the delivery generation into the phase."""
        projection = dict(projection)
        if _kind(job) == BROWSER:
            # No delivery exists: completed is settled, as withdrawn and a
            # cancelled or deleted transfer are.
            for internal in ("_delivery_reason", "_acquiring", "_partial"):
                projection.pop(internal, None)
            projection["settled"] = projection["phase"] in {"withdrawn", "completed"} or (
                projection["phase"] == "failed" and projection["reason"] in {"cancelled", "deleted"})
            return projection
        unverifiable = projection.get("_delivery_reason") == "verifying_material"
        acquiring = projection.pop("_acquiring", False)
        delivery = {"state": "unavailable", "reason": projection.pop("_delivery_reason", "not_ready"),
                    "generation": None}
        if projection.pop("_partial", None) is not None and projection["phase"] in {"processing", "queued"}:
            delivery = {"state": "partial", "reason": "members_completing", "generation": None}
        if current is not None:
            generation = int(current["generation"])
            if current["expired_at"] is not None or now >= float(current["expires_at"]):
                state, reason = "expired", "retention_expired"
            elif current["unavailable_reason"]:
                state, reason = "unavailable", str(current["unavailable_reason"])
            elif current["acknowledged_at"] is not None:
                state, reason = "acknowledged", None
            else:
                state, reason = "available", None
            if unverifiable and state in {"available", "acknowledged"}:
                # Executors are starting: nothing is claimed until re-verified.
                state, reason = "unavailable", "verifying_material"
            reopened = acquiring and state in {"available", "unavailable"}
            if reopened:
                # The transfer was reopened and its material is being acquired
                # again: nothing is claimed until it completes and is
                # re-verified. The generation, and a loss it recorded, are
                # kept; the phase follows the core. An acknowledged or expired
                # delivery stays settled.
                state, reason = "unavailable", reason or "not_ready"
            delivery = {"state": state, "reason": reason, "generation": generation,
                        "committed_at": _iso(current["committed_at"]), "expires_at": _iso(current["expires_at"]),
                        "acknowledged_at": _iso(current["acknowledged_at"])}
            if projection["phase"] not in {"withdrawn"} and not reopened:
                projection["phase"] = "completed"
                if state != "unavailable":
                    projection["reason"], projection["actionability"] = "delivered", "none"
                # An unavailable delivery keeps the reason and actionability
                # its refresh observed (``_deliverable``): the acquisition
                # completed, but nothing is delivered now.
        projection["delivery"] = delivery
        settled = projection["phase"] == "withdrawn" or delivery["state"] in {"acknowledged", "expired"} or (
            projection["phase"] == "failed" and projection["reason"] in {"cancelled", "deleted"})
        projection["settled"] = bool(settled)
        return projection

    async def _follow_handoff(self, job: dict) -> tuple[list[str], list[str]]:
        """A browser job whose collection was handed off member by member
        (``TransferRepository.hand_off_members``: its demand withdrawn as
        ``handed_off``, each member carrying it as ``<demand>:<ordinal>``):
        each member's job was made in that same transaction by this service's
        admission owner (``handoff_admission``, the one place a member's job
        is created). This verifies it, never creates: a member counts as
        followed only when a job of this client, account and credential, of
        the browser kind, owns that member's demand (``_member_job_of``). Anything else
        is a conflict -- audited, logged, and the parent kept unsettled by
        ``_refresh`` -- never passed over. Returns the member jobs found (to
        refresh) and the member demands left unfollowed."""
        if _kind(job) != BROWSER or not job["demand_id"]:
            return [], []
        async with get_db() as db:
            members = await fulfilled.handed_off_members(db, job["demand_id"])
            if members is None:
                return [], []
            followed, conflicts = [], []
            for member in members:
                row = await db.fetchone("SELECT * FROM external_jobs WHERE demand_id=?", (member["id"],))
                if _member_job_of(row, job, member["id"]) and (member["account_id"], member["credential_id"]) == (
                        job["account_id"], job["credential_id"]):
                    if not row["projection"]:
                        followed.append(row["id"])
                else:
                    conflicts.append(member["id"])
            if conflicts:
                await db.execute("BEGIN IMMEDIATE")
                for member_id in conflicts:
                    await _audit(db, "external_job_handoff_conflict", "A handed-off member has no job of its own",
                                 job, outcome="conflict", detail=f"member demand {member_id}")
                await db.commit()
        for member_id in conflicts:
            logger.error("external job %s: handed-off member demand %s is not followed by a job of this client",
                         job["id"], member_id)
        for job_id in followed:
            await self._refresh_settled(job_id)
        return followed, conflicts

    async def _plan(self, job: dict) -> _Plan:
        demand = await self.repository.demand(job["demand_id"])
        if demand is None:
            return _Plan({"phase": "failed", "reason": "demand_missing", "actionability": "operator",
                          "progress": None})
        transfer_id = int(demand["transfer_id"])
        transfer = await self._transfer_row(transfer_id)
        status = str(transfer["status"]) if transfer else "deleted"
        plan = _Plan({"phase": "processing", "reason": status, "actionability": "wait", "progress": None},
                     transfer_id=transfer_id)
        projection = plan.projection
        if _kind(job) == BROWSER and transfer is not None:
            # The transfer's title as DownloadPulse shows it (the Downloads
            # list's derived display name: a media download's resolved title
            # replaces its link's placeholder). In the projection, so a change
            # of title is a change the browser's cursor sees. A provisional
            # title ("YouTube Download (Name Pending)") also says its site
            # (``name_pending``), so an extension says it in its own
            # language; ``name`` stays the English text older ones show. Once
            # resolving it has definitively stopped without a title ("YouTube
            # Download (Name Unavailable)"), ``name_unavailable`` says so
            # instead: an extension that predates it shows ``name``, which
            # already says Unavailable.
            title = (await self.repository.display_name_records((transfer_id,))).get(transfer_id)
            projection["name"] = title.text if title is not None else None
            # Only while it is provisional: a job whose title never was is unchanged.
            if title is not None and title.pending is not None:
                projection["name_pending"] = title.pending
            if title is not None and title.unavailable is not None:
                projection["name_unavailable"] = title.unavailable
        if demand["withdrawn_at"] is not None:
            by = str(demand["withdrawn_by"] or "")
            projection.update(phase="withdrawn", actionability="none", reason=(
                # Individual transfers: each confirmed member is its own job now
                # (``_follow_handoff``); this one acquires nothing itself.
                "handed_off" if by == HANDED_OFF else
                "withdrawn_by_client" if by.startswith("external:") else
                "withdrawn_by_administrator" if by in {"account_disabled", "account_deleted", PROFILE_RETIRED}
                else "withdrawn"))
            return plan
        members = await self._members(transfer_id, status)
        if _kind(job) == BROWSER and status == "consolidated":
            # 1.0.2 (operator, 2026-11-22): a browser job consolidated onto another
            # transfer's file is that file's download -- it follows the transfer core
            # says serves it now (``serving_transfer``), and is done only when nothing
            # is left to serve, never at the moment it joined.
            serving = await self.application.serving_transfer(transfer_id)
            shared = await self._transfer_row(serving) if serving != transfer_id else None
            if shared is not None:
                transfer, status = shared, str(shared["status"])
                if status == "consolidated":
                    status = "processing"
        if members["total"]:
            projection["progress"] = {"basis": "members", "completed_members": members["completed"],
                                      "total_members": members["total"],
                                      "percent": None if transfer is None or status == "consolidated"
                                      else round(float(transfer["progress"] or 0), 1)}
            if transfer is not None and status != "consolidated":
                # The figure DownloadPulse itself shows as the primary bar
                # (``percent`` stays verified material alone).
                projection["progress"]["effective"] = await self._effective_progress(transfer)
        if status in {"completed", "consolidated"}:
            if _kind(job) == BROWSER:
                # The person's own download is done: nothing is delivered
                # or acknowledged.
                projection.update(phase="completed", reason="completed", actionability="none")
                return plan
            await self._deliverable(job, transfer_id, status, members, plan)
            return plan
        if members["completed"] and members["completed"] < members["total"]:
            projection["_partial"] = True
        if status not in _TERMINAL:
            # The transfer's work is open. For a job with a committed
            # generation that is a reopen (Retry, reacquisition): its material
            # is being acquired again (``_finish``).
            projection["_acquiring"] = True
        mapping = {
            "pending": ("accepted", "awaiting_resolution", "wait"), "queued": ("queued", "queued", "wait"),
            "ready": ("queued", "queued", "wait"), "processing": ("processing", "resolving", "wait"),
            "input_required": ("processing", "input_required", "operator"),
            "downloading": ("processing", "downloading", "wait"), "verifying": ("processing", "verifying", "wait"),
            "extracting": ("processing", "finalizing", "wait"), "paused": ("processing", "paused", "wait"),
            "error": ("failed", "acquisition_failed", "operator"), "cancelled": ("failed", "cancelled", "resubmit"),
            "deleted": ("failed", "deleted", "resubmit"),
        }
        phase, reason, actionability = mapping.get(status, ("processing", "processing", "wait"))
        projection.update(phase=phase, reason=reason, actionability=actionability)
        if _kind(job) == BROWSER and status in _CHOOSABLE_STATUSES and await self._choice_pending(transfer_id):
            # A playlist's videos wait for their person's choice (B3-3): DownloadPulse's own
            # Select entries, which the browser may also answer (``selection``).
            projection.update(reason="selection_required", actionability="operator")
        if _kind(job) == BROWSER:
            # Stop and Restart (1.0.12): the engine owners' facts for the transfer
            # its controls act on, in the projection like ``name``, so a change
            # is one the browser's cursor sees. Passed through, never decided here.
            subject = int(transfer["id"]) if transfer else transfer_id
            projection["pause_discards_progress"], projection["resume_restarts"] = await self._restart_facts(subject)
            if status == "downloading":
                # Speed (1.0.13): only the class of the owner's rate for that transfer
                # ("moving", "zero", or ``None`` while it has no figure), so a stall or
                # a restart of the bytes moves the cursor once, and the view then shows
                # the owner's live figure; a figure changing while moving writes nothing.
                projection["rate_state"] = await self._rate_state(subject)
        if status == "paused":
            active = await self._active_pause(job["id"])
            hold = await self.repository.pause_hold(int(transfer["id"]) if transfer else transfer_id)
            projection["paused_by"] = (
                "client" if _owns(active, hold) or _person_owns(await self._latest_pause(job["id"]), hold)
                else "administrator" if await self.repository.globally_paused() else "operator")
        if status == "error" and transfer and transfer["normalized_error"]:
            try:
                error = json.loads(transfer["normalized_error"])
                projection["error"] = {"category": str(error.get("category") or ""),
                                       "retryability": str(error.get("retryability") or "")}
            except (TypeError, ValueError):
                pass
        return plan

    async def _effective_progress(self, transfer) -> dict:
        from transfers.read_models import (
            active_execution_bytes, active_execution_progress_sql, active_execution_projection, effective_progress)

        async with get_db() as db:
            row = await db.fetchone(active_execution_progress_sql("f.torrent_id = ?"), (int(transfer["id"]),))
        return effective_progress(transfer["status"], transfer["progress"], *active_execution_projection(row),
                                  active_execution_bytes(row),
                                  await self.repository.verified_material(int(transfer["id"])))

    async def _control_target(self, transfer_id: int) -> int:
        """The transfer a job's pause and resume act on: the one core says serves it now
        (``serving_transfer``) -- its own, or the shared transfer it was consolidated
        onto (1.0.2, operator 2026-11-22) -- under the same rules (a pause still needs
        this job to be its only requester; a resume releases only this job's own hold)."""
        return await self.application.serving_transfer(int(transfer_id))

    @staticmethod
    async def _transfer_row(transfer_id: int):
        return await fulfilled.transfer_fact(transfer_id)

    async def _members(self, transfer_id: int, status: str) -> dict:
        """The artifacts that fulfil the job's transfer (core's ``fulfilment``)."""
        return await fulfilled.fulfilment(transfer_id, status)

    async def _deliverable(self, job: dict, transfer_id: int, status: str, members: dict, plan: _Plan) -> None:
        from transfers.cohorts import artifact_withdrawn

        projection = plan.projection

        def blocked(reason: str, *, phase="failed", actionability="operator"):
            projection.update(phase=phase, reason=reason, actionability=actionability, _delivery_reason=reason)
            plan.unavailable_reason = reason

        if not members["rows"]:
            return blocked("nothing_delivered")
        if any(row["status"] != "completed" or row["owner_status"] not in {"completed"}
               for row in members["foreign"]):
            # The shared source can no longer serve this job: its owning
            # transfer failed or ended, or the owner's operator withdrew the
            # very artifact this job was consolidated onto
            # (``artifact_withdrawn``), which no work of that owner will ever
            # deliver until an explicit Retry of it. An UNVERIFIED association
            # to a withdrawn target is not such a failure: it is stale, and
            # the core reconsiders and reopens the job's own work
            # (``target_gone_sql``), exactly as for a failed target.
            failed = any(row["owner_status"] in {"error", "cancelled", "deleted"}
                         or (row["consolidated"] and artifact_withdrawn(row)) for row in members["foreign"])
            return blocked("shared_transfer_failed" if failed else "served_by_shared_transfer",
                           phase="failed" if failed else "processing",
                           actionability="operator" if failed else "wait")
        settings = _settings()
        profile = settings.external_delivery.by_id(job["profile_id"])
        if profile is None or job["client_id"] not in profile.clients:
            return blocked("profile_unavailable")
        if not confined_to(settings.download_folder, profile.local_root):
            return blocked("profile_root_outside_downloads")
        owners = {int(transfer_id) if status == "completed" else None,
                  *(int(row["torrent_id"]) for row in members["foreign"])} - {None}
        finalization = {owner: str(row["extraction_status"] or "")
                        for owner, row in (await fulfilled.transfer_facts(owners)).items()}
        generations = await fulfilled.material_generations(int(row["id"]) for row in members["rows"])
        if "error" in finalization.values():
            return blocked("finalization_failed")
        if self.application.integrations_starting():
            # Executors are still starting: material is not yet verifiable,
            # which is not the same as missing.
            return blocked("verifying_material", phase="processing", actionability="wait")
        entries: list[tuple[dict | None, str | None]] = []
        for owner in sorted(owners):
            rows = [row for row in members["rows"] if int(row["torrent_id"]) == owner]
            if finalization[owner] != "completed":
                entries.extend((row, None) for row in rows)
                continue
            # Post-processing replaced the delivered material: what the owner
            # consists of is the final file set its post-processor recorded.
            outputs = await self._finalized_outputs(owner)
            if outputs is None:
                return blocked("extraction_outputs_unrecorded")
            if owner != int(transfer_id) and not await self._covers_owner(owner, rows):
                # Extracted files cannot be attributed to individual artifacts:
                # another transfer's finalized set is delivered only whole.
                return blocked("extraction_outputs_unattributable")
            entries.extend((None, path) for path in outputs)
        files = await self._verified_files(entries, profile, generations)
        if isinstance(files, str):
            return blocked(files)
        plan.files = files
        plan.import_root = profile.effective_import_root
        plan.retention_hours = profile.retention_hours
        plan.material_key = "sha256:" + hashlib.sha256(json.dumps(
            {"local_root": profile.local_root, "import_root": plan.import_root,
             "files": [[item["artifact_id"], item["material_generation"], item.get("modified_ns"),
                        item["relative_path"], item["size"]] for item in files]}, sort_keys=True).encode()).hexdigest()
        projection.update(phase="completed", reason="delivered", actionability="none")

    @staticmethod
    async def _finalized_outputs(transfer_id: int) -> list[str] | None:
        """The final file set a finished post-processing recorded (core's ``finalized_outputs``)."""
        return await fulfilled.finalized_outputs(transfer_id)

    @staticmethod
    async def _covers_owner(owner: int, rows) -> bool:
        return await fulfilled.completed_canonical_artifact_ids(owner) <= {int(row["id"]) for row in rows}

    async def _verified_files(self, entries, profile: DeliveryProfile, generations) -> list | str:
        """Every delivered file verified now beneath the profile's root: an
        artifact's paths through the engine's own delivery-time verification,
        a recorded post-processing output by its own lstat (a regular file,
        no link anywhere beneath the root)."""
        engine = self.application.engine
        root = os.path.normpath(profile.local_root)
        export = profile.effective_import_root
        export_flavor = client_flavor(export)
        files: dict[str, dict] = {}
        for row, recorded in sorted(entries, key=lambda item: (int(item[0]["id"]) if item[0] else 0,
                                                                item[1] or "")):
            if row is not None:
                found = await self.repository.artifacts(int(row["torrent_id"]), artifact_id=int(row["id"]))
                paths = await engine.delivered_material(found[0]) if found else None
                if not paths:
                    return "material_missing"
            else:
                paths = (recorded,)
            for path in paths:
                normalized = os.path.normpath(str(path))
                if not path_within(root, normalized) or path_within(normalized, root):
                    return "outside_export_root"
                relative = normalized[len(root.rstrip(os.sep)) + 1:]
                if member_payload(root, relative) is None:
                    return "material_missing"
                try:
                    info = os.lstat(normalized)
                except OSError:
                    return "material_missing"
                files[relative] = {"artifact_id": int(row["id"]) if row is not None else None,
                                   "material_generation": generations.get(int(row["id"]), 0) if row is not None else 0,
                                   "relative_path": relative, "name": os.path.basename(relative),
                                   "size": info.st_size,
                                   "import_path": export_flavor.join(export, relative.replace(os.sep, export_flavor.sep))}
                if row is None:
                    files[relative]["modified_ns"] = info.st_mtime_ns
        if not files:
            return "material_missing"
        return [files[key] for key in sorted(files)]

    async def _refresh_unsettled(self, *, client_id: str | None = None, budget: int = REFRESH_BUDGET) -> int:
        """Refresh a bounded set of unsettled jobs, least recently refreshed
        first; an available delivery is re-verified at most every
        ``DELIVERY_RECHECK_SECONDS`` -- unless its transfer's work was
        reopened since (an operator Retry), which is refreshed now, so every
        listing sees the reopen at once and none offers the delivery."""
        now = _now()
        async with get_db() as db:
            rows = await db.fetchall(
                f"""SELECT id FROM external_jobs WHERE demand_id IS NOT NULL
                    AND COALESCE(json_extract(projection,'$.settled'),0)=0
                    {'AND client_id=?' if client_id else ''}
                    AND (COALESCE(json_extract(projection,'$.phase'),'')<>'completed' OR refreshed_at<?
                         OR {fulfilled.demand_work_open_sql("external_jobs.demand_id")})
                    ORDER BY refreshed_at LIMIT ?""",
                ((client_id,) if client_id else ()) + (now - DELIVERY_RECHECK_SECONDS, int(budget)))
        for row in rows:
            try:
                await self._refresh(row["id"])
            except Exception as exc:  # noqa: BLE001 - one job never stops the others
                logger.warning("external job %s refresh failed: %s", row["id"], sanitize_exception(exc))
        return len(rows)

    async def maintain(self) -> dict:
        """The maintenance pass (``core.scheduler``): complete accepted
        reservations from the ledger, forget never-admitted ones, re-adjudicate
        standing pauses, refresh a bounded set of unsettled jobs."""
        now = _now()
        async with get_db() as db:
            pending = await db.fetchall(
                f"""SELECT j.* FROM external_jobs j
                   WHERE j.demand_id IS NULL AND {fulfilled.demand_registered_sql("j.reserved_demand_id")} LIMIT 200""")
        for job in pending:
            await self._accept(job)
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            # A handoff's member reservation (``handoff_admission``) is not a
            # submission in flight: it holds its client's capacity while its
            # collection may still hand off, whatever its age, and is released
            # as soon as it no longer can (below).
            cursor = await db.execute(
                f"""DELETE FROM external_jobs WHERE demand_id IS NULL AND created_at<?
                   AND substr(idempotency_key,1,?)<>?
                   AND NOT {fulfilled.demand_registered_sql("external_jobs.reserved_demand_id")}""",
                (now - RESERVATION_TTL_SECONDS, len(HANDOFF_KEY), HANDOFF_KEY))
            forgotten = cursor.rowcount
            held = await db.fetchall(
                """SELECT id,reserved_demand_id FROM external_jobs WHERE demand_id IS NULL
                   AND substr(idempotency_key,1,?)=?""", (len(HANDOFF_KEY), HANDOFF_KEY))
            for row in held:
                collection = str(row["reserved_demand_id"]).rpartition(":")[0]
                live = await db.fetchone(f"SELECT 1 WHERE {fulfilled.demand_live_sql('?')}", (collection,))
                if live is None:
                    cursor = await db.execute(
                        f"""DELETE FROM external_jobs WHERE id=? AND demand_id IS NULL
                           AND NOT {fulfilled.demand_registered_sql("external_jobs.reserved_demand_id")}""",
                        (row["id"],))
                    forgotten += cursor.rowcount
            await db.commit()
        recovered = await self._recover_interrupted()
        released = await self._reconcile_controls()
        recovered_retirements = await self._settle_pending_retirements()
        refreshed = await self._refresh_unsettled()
        retired = await self._retire_acknowledged_folders()
        # Core settles its own holder every resolution cycle; this is only a second, harmless pass.
        cookies_released = await request_contexts.settle()
        return {"accepted": len(pending), "forgotten": forgotten, "recovered": recovered, "released": released,
                "refreshed": refreshed, "retired": retired, "profile_retirements": recovered_retirements,
                "cookies_released": cookies_released}

    async def _settle_pending_retirements(self, *, budget: int = REFRESH_BUDGET) -> int:
        """Profile retirements whose core settlement never finished -- a
        restart, a failure after the catalog write committed. Eligibility is
        the core's own state, never the job's projection (a refresh reads a
        withdrawn demand as settled long before the core acted on it): a
        transfer one of whose demands an Admin's profile retirement withdrew
        (the durable intent), that no outstanding demand still needs -- its
        own or one consolidated into its artifacts, exactly the core's
        ``unwanted_transfers`` rule -- and that has not reached its end
        (completed work keeps its delivery; deleted is done). Shared work
        a surviving demand needs, and completed work, never qualify; a
        settled one never qualifies again.

        Each is settled by the canonical owner exactly as ``settle_retired``
        does (``ApplicationService.withdraw_demand``, ``retire_unclaimed``).
        Fair and bounded: transfers are walked in id order, at most
        ``budget`` per pass, each pass resuming after the last one it offered
        and starting over once it reaches the end -- one that keeps failing
        is attempted again on every walk and never holds the others back; a
        restart begins the walk again. Returns how many were offered."""
        global _RETIREMENT_SETTLEMENT_CURSOR
        # Which transfers qualify is the core's rule (``unsettled_withdrawals``); this
        # edge keeps only its walk's cursor.
        rows = await self.application.unsettled_withdrawals(
            PROFILE_RETIRED, after=int(_RETIREMENT_SETTLEMENT_CURSOR or 0), limit=int(budget))
        # The end of the walk: the next pass starts over from the lowest.
        _RETIREMENT_SETTLEMENT_CURSOR = int(rows[-1]["transfer_id"]) if len(rows) == int(budget) else None
        for row in rows:
            try:
                await self.application.withdraw_demand((row["demand_id"],), by=PROFILE_RETIRED, retire_unclaimed=True)
            except Exception as exc:  # noqa: BLE001 - attempted again on the next walk
                logger.warning("profile retirement of transfer %s not yet settled: %s", row["transfer_id"],
                               sanitize_exception(exc))
                continue
            # Settled: a stale projection is the ordinary refresh owner's to
            # converge, never a reason to settle the transfer again.
            try:
                async with get_db() as db:
                    jobs = await db.fetchall(
                        f"""SELECT j.id FROM external_jobs j
                           WHERE {fulfilled.demand_withdrawn_by_sql("j.demand_id", of_transfer=True)}""",
                        (row["transfer_id"], PROFILE_RETIRED))
            except Exception as exc:  # noqa: BLE001 - _refresh_unsettled converges them
                logger.warning("retired jobs of transfer %s not refreshed: %s", row["transfer_id"],
                               sanitize_exception(exc))
                continue
            for job in jobs:
                await self._refresh_settled(job["id"])
        return len(rows)

    async def _retire_acknowledged_folders(self, *, budget: int = REFRESH_BUDGET) -> int:
        """The acknowledged-delivery folder retirement, asked again: an
        acknowledgement can arrive before the client's import has emptied the
        folder (or the folder is otherwise kept for now), and nothing else
        would ever ask again. Each CURRENT acknowledged delivery still inside
        its own retention window (``expires_at``) is offered to the one
        retirement owner (``_retire_after_acknowledgement``: every claim
        settled, re-proven in the removal's own transaction), at most every
        ``DELIVERY_RECHECK_SECONDS`` per process and at most ``budget`` per
        pass.

        Fair: the eligible deliveries are walked in one stable order --
        oldest acknowledgement first, ``(acknowledged_at, job_id,
        generation)`` -- each pass resuming after the last one it offered and
        starting over from the oldest once it reaches the end, so every
        eligible delivery is offered again within ``ceil(eligible / budget)``
        passes however many newer ones stay eligible; one acknowledged later
        joins the end of the current walk. Durable acknowledgements alone
        decide what is asked, so a restart (the walk begins again) converges;
        a folder already gone or still holding anything costs no write
        (``_vacancy``). Returns how many were asked."""
        global _FOLDER_RETIREMENT_ASKED_AT, _FOLDER_RETIREMENT_CURSOR
        now = _now()
        if now - _FOLDER_RETIREMENT_ASKED_AT < DELIVERY_RECHECK_SECONDS:
            return 0
        _FOLDER_RETIREMENT_ASKED_AT = now
        after = _FOLDER_RETIREMENT_CURSOR or (float("-inf"), "", 0)
        async with get_db() as db:
            rows = await db.fetchall(
                """SELECT j.*, d.acknowledged_at AS walk_at, d.generation AS walk_generation
                   FROM external_deliveries d JOIN external_jobs j ON j.id=d.job_id
                   WHERE d.acknowledged_at IS NOT NULL AND d.superseded_at IS NULL AND d.expires_at>?
                     AND (d.acknowledged_at, d.job_id, d.generation) > (?, ?, ?)
                   ORDER BY d.acknowledged_at, d.job_id, d.generation LIMIT ?""",
                (now, *after, int(budget)))
        # The end of the walk: the next pass starts over from the oldest.
        _FOLDER_RETIREMENT_CURSOR = (
            (float(rows[-1]["walk_at"]), str(rows[-1]["id"]), int(rows[-1]["walk_generation"]))
            if len(rows) == int(budget) else None)
        for row in rows:
            await self._retire_after_acknowledgement(row)
        return len(rows)

    # ── views ───────────────────────────────────────────────────────────────

    async def _acquisition(self, job: dict, projection: dict) -> tuple[dict | None, int | None]:
        """The transfer's estimated time remaining and current download rate
        (bytes/second), read at view time in one call from their one owner
        (``TransferEngine.acquisition_progress``, which the Downloads list
        reads for its estimate and per-download speed), the estimate in its
        one public form (``acquisition_eta_payload``), only while it
        downloads. ``(None, None)`` otherwise, without an engine, and each
        ``None`` where the owner has no figure. Never stored in the
        projection: a moving estimate or rate is no change; only the rate's
        class (``_rate_state``, in ``_plan``) is."""
        if projection.get("reason") != "downloading" or not job.get("demand_id"):
            return None, None
        engine = getattr(self.application, "engine", None)
        demand = await self.repository.demand(job["demand_id"])
        if engine is None or demand is None:
            return None, None
        # The transfer the job follows now (``_control_target``: its own, or the one it
        # was consolidated onto), as the row's status, controls and Stop/Restart are.
        transfer_id = await self._control_target(int(demand["transfer_id"]))
        etas, rates = await engine.acquisition_progress([transfer_id])
        return acquisition_eta_payload(etas.get(transfer_id)), rates.get(transfer_id)

    async def _rate_state(self, transfer_id: int) -> str | None:
        """The class of the transfer's current download rate from its one owner
        (``TransferEngine.acquisition_progress``): ``"moving"`` above 0,
        ``"zero"`` at a measured 0, ``None`` while the owner has no figure or
        there is no engine. Classified, never decided: no threshold of its own."""
        engine = getattr(self.application, "engine", None)
        if engine is None:
            return None
        _etas, rates = await engine.acquisition_progress([transfer_id])
        rate = rates.get(transfer_id)
        return None if rate is None else "zero" if rate == 0 else "moving"

    async def _restart_facts(self, transfer_id: int) -> tuple[bool, bool]:
        """Whether the transfer's Pause would discard its progress now
        (``pause_discards_progress``: the extension's Stop) and whether its
        Resume starts over (``resume_restarts``: its Restart), read from the
        engine's own owners (``TransferEngine.pause_restart_ids`` and
        ``resume_restart_ids``) through its existing access, as ``_acquisition``
        reaches the engine. ``False`` without an engine or its owners."""
        engine = getattr(self.application, "engine", None)
        if engine is None:
            return False, False
        from application import dispatch_admission as live_admission
        stop = transfer_id in await live_admission.pause_restart_ids(engine)
        restart = transfer_id in await live_admission.resume_restart_ids(engine, [transfer_id])
        return stop, restart

    async def _view(self, job: dict) -> dict:
        projection = json.loads(job["projection"]) if job["projection"] else {}
        estimate, rate = await self._acquisition(job, projection)
        if _kind(job) == BROWSER:
            return {
                "id": job["id"], "revision": int(job["revision"]), "cursor": int(job["change_seq"]),
                "submitted_at": _iso(job["created_at"]), "accepted_at": _iso(job["accepted_at"]),
                "updated_at": _iso(job["updated_at"]),
                "display_name": job["display_name"], "client_reference": job["client_reference"],
                "name": projection.get("name"), "name_pending": projection.get("name_pending"),
                "name_unavailable": projection.get("name_unavailable"),
                "source": json.loads(job["source_summary"]),
                "phase": projection.get("phase", "accepted"), "reason": projection.get("reason"),
                "actionability": projection.get("actionability", "wait"),
                "paused_by": projection.get("paused_by"), "error": projection.get("error"),
                "progress": projection.get("progress"), "estimate": estimate,
                # Read with the estimate (``_acquisition``), never in the projection.
                "bytes_per_second": rate,
                "control": await self._latest_control(job["id"]),
                # Derived in the projection (``_plan``); ``False`` for one not yet refreshed.
                "pause_discards_progress": projection.get("pause_discards_progress", False),
                "resume_restarts": projection.get("resume_restarts", False),
            }
        delivery = dict(projection.get("delivery") or {"state": "unavailable", "reason": "not_ready",
                                                        "generation": None})
        delivery["delivery_id"] = job["delivery_id"]
        control = await self._latest_control(job["id"])
        return {
            "id": job["id"], "revision": int(job["revision"]), "cursor": int(job["change_seq"]),
            "submitted_at": _iso(job["created_at"]), "accepted_at": _iso(job["accepted_at"]),
            "updated_at": _iso(job["updated_at"]), "category": job["category"], "profile_id": job["profile_id"],
            "display_name": job["display_name"], "client_reference": job["client_reference"],
            "source": json.loads(job["source_summary"]),
            "phase": projection.get("phase", "accepted"), "reason": projection.get("reason"),
            "actionability": projection.get("actionability", "wait"),
            "paused_by": projection.get("paused_by"), "error": projection.get("error"),
            "progress": projection.get("progress"), "estimate": estimate,
            "delivery": delivery, "control": control,
        }

    async def _latest_control(self, job_id: str) -> dict | None:
        async with get_db() as db:
            row = await db.fetchone(
                "SELECT * FROM external_controls WHERE job_id=? ORDER BY created_at DESC, id DESC LIMIT 1", (job_id,))
        return None if row is None else await self._control_view(row)

    async def _control_view(self, row: dict) -> dict:
        """The decision as recorded, and the effect observed NOW at the pause
        owner: the job's own client hold (``pausing``/``paused``) only while
        it still names that exact hold; otherwise the transfer's actual state
        -- paused by an operator or global control (``held_by_operator``) or
        not paused (``running``)."""
        effective = None
        if row["transfer_id"] is not None:
            transfer_id = int(row["transfer_id"])
            hold = await self.repository.pause_hold(transfer_id)
            status = await self._status(transfer_id)
            if (_owns(await self._active_pause(row["job_id"]), hold)
                    or _person_owns(await self._latest_pause(row["job_id"]), hold)):
                effective = "paused" if status == "paused" else "pausing"
            elif (hold is not None and hold["paused"]) or status == "paused":
                effective = "held_by_operator"
            else:
                effective = "not_paused"
        return {"request_key": row["request_key"], "kind": row["kind"],
                "disposition": "revoked" if row["disposition"] == "revoked" else row["disposition"],
                "reason": row["reason"], "requested_at": _iso(row["created_at"]),
                "retired_at": _iso(row["retired_at"]), "retired_reason": row["retired_reason"],
                "effective": effective}

    async def _delivery_view(self, job: dict, *, include_files: bool) -> dict:
        view = (await self._view(job))["delivery"]
        result = {"job_id": job["id"], **view}
        if include_files and view.get("generation") is not None and view["state"] in {"available", "acknowledged"}:
            async with get_db() as db:
                row = await db.fetchone("SELECT files, import_root FROM external_deliveries WHERE job_id=? "
                                        "AND generation=?", (job["id"], view["generation"]))
            files = json.loads(row["files"])
            result.update(
                representation="shared_path", import_root=row["import_root"], complete=True,
                files=[{"name": item["name"], "relative_path": item["relative_path"],
                        "import_path": item["import_path"], "size": item["size"]} for item in files],
                total_bytes=sum(int(item["size"]) for item in files))
        return result
