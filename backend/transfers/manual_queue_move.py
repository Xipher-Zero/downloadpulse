"""The operator queue move: a transfer's place in the durable queue.

The queue is ``torrents.priority`` (``TransferRepository.queue``): resolution
and execution admission already serve it in that order. A move names the
transfer's new neighbours (``before_id``/``after_id``) in the complete queue,
never page positions, and is refused unchanged when those neighbours are no
longer adjacent there (``queue_changed``). Move to Top (``top``) names a set
of transfers instead: its queue members become the front of the queue, in
their current queue order, ahead of every other member (``top_of_queue``) --
one transfer or a selection alike, planned and committed as one move.

A move is read as the overtakes it makes (``overtakes``): every transfer it
ranks above one it ranked below before -- the moved transfer when it goes
up, or every member it fell below when it goes down, so dragging A below B
and dragging B above A mean the same. Each overtaking
transfer holds the operator's promotion (``torrents.queue_promotion``),
committed with the new order: the authority to take an execution slot from
work ranked below it. Nothing else creates one -- an ordinary submission, an
absolute priority, or a move that overtakes nothing.

A promotion is acted on only by the real execution admission: when
``TransferEngine._dispatch`` proves an artifact of the promoted transfer
waits for nothing but a slot, it selects, by the current queue rank and the
writers actually occupying slots, the minimal number of writers ranked below
it, the lowest-ranked first (``displaced``) -- whichever transfers the drag
crossed -- and the one native control owner
(``TransferEngine._converge_execution``) re-checks eligibility immediately
before it retires each through the one writer retirement and requeues its
artifact. Whatever defers that -- the promoted transfer not yet resolved,
paused, held, or a writer finalizing or not proven stopped -- the promotion
stands and a later pass converges.

A writer whose acquired progress the retirement would lose is displaced only
when the operator confirmed exactly that attempt: a move previews the
displacement it would cause now and, unconfirmed, changes nothing and reports
the consequence (``RestartConfirmationRequired``). The confirmed attempts are
recorded with the promotion; no other attempt is ever restarted for it. When
admission finds the promotion waiting only on a restart nobody confirmed --
the transfer was not eligible when it was moved, or the confirmed attempt was
replaced since -- it says so (``restart_consent_ids``), and the operator
reaffirms the transfer's place (``reaffirm``) through the same confirmation.
A writer that cannot be interrupted safely now (finalizing, unresolved,
paused, a native transition) is never chosen.
"""
from __future__ import annotations

from dataclasses import dataclass

from transfers import journal_events as je
from transfers.continuation import parks_on_pause, retirement_keeps_progress


class QueueMoveRefused(Exception):
    """Nothing was moved: ``not_queued`` (the transfer is no queue member) or
    ``queue_changed`` (the named neighbours are not where the operator saw
    them, or the plan was overtaken while it was committed)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class RestartConfirmationRequired(Exception):
    """The move would interrupt active writers that cannot keep what they
    acquired. Nothing was changed. ``transfers`` lists each affected logical
    transfer once, with every attempt the operator must confirm; ``changed``
    marks a confirmation that no longer covers the current consequence."""

    def __init__(self, transfers: tuple[dict, ...], *, changed: bool):
        super().__init__("reordering restarts active transfers")
        self.transfers = transfers
        self.changed = bool(changed)


@dataclass(frozen=True)
class QueueMove:
    priority: int
    moved: bool
    # The transfers whose place the move set: the moved one, or Move to
    # Top's block in its queue order.
    members: tuple[int, ...]
    # ``unchanged`` | ``queued`` (admitted by ordinary admission whenever it
    # is eligible and a slot is free) | ``preempting`` (lower-ranked writers
    # yield it their slots) | ``waiting`` (it waits for a slot nothing could
    # safely release now).
    outcome: str
    preempting: tuple[dict, ...] = ()


def proposed_queue(queue: tuple[int, ...], transfer_id: int, *, before_id: int | None,
                   after_id: int | None) -> tuple[int, ...]:
    """The queue with ``transfer_id`` placed between its named neighbours."""
    rest = [member for member in queue if member != transfer_id]
    anchors = [anchor for anchor in (before_id, after_id) if anchor is not None]
    if not anchors or any(anchor == transfer_id or anchor not in rest for anchor in anchors):
        raise QueueMoveRefused("queue_changed")
    if before_id is not None and after_id is not None and rest.index(after_id) + 1 != rest.index(before_id):
        raise QueueMoveRefused("queue_changed")
    index = rest.index(before_id) if before_id is not None else rest.index(after_id) + 1
    rest.insert(index, transfer_id)
    return tuple(rest)


def top_of_queue(queue: tuple[int, ...], transfer_ids) -> tuple[int, ...]:
    """The queue with the members among ``transfer_ids`` first, in their
    current queue order, and every other member after them in its own."""
    wanted = frozenset(transfer_ids)
    return (tuple(member for member in queue if member in wanted)
            + tuple(member for member in queue if member not in wanted))


def interruption(writer: dict, executor) -> str | None:
    """How retiring ``writer`` now would end: ``resumable`` (its progress
    becomes DP material a fresh writer continues from), ``idle`` (it has not
    started acquiring), ``restart`` (its acquired progress is lost), or
    ``None`` when it cannot be interrupted safely now."""
    if (executor is None or writer["paused"] or writer["native_transition_from"]
            or writer["state"] not in {"queued", "running"}
            or writer["artifact_state"] not in {"queued", "downloading"}):
        return None
    if writer["state"] == "running" and writer["progress"].get("acquiring") is False:
        return None                                   # finalizing: wait for its own end
    if retirement_keeps_progress(executor.capabilities, writer["continuation"].get("strategy")):
        return "resumable"
    return "restart" if writer["state"] == "running" else "idle"


def pause_discards_progress(writer: dict, executor) -> bool:
    """Whether DownloadPulse Pause, now, would discard what ``writer`` has
    acquired: retiring it would restart it (``interruption``) and its
    executor does not park a paused job it resumes itself
    (``parks_on_pause``; Pause leaves such a job quiesced, its progress
    kept). Decided from the writer's durable facts and its executor's
    declared capabilities only -- never from a site, a filename or an
    executor identity. Read by the Downloads projection (the row's Stop) and
    by the in-app Pause All and bulk pause consent."""
    return interruption(writer, executor) == "restart" and not parks_on_pause(executor.capabilities)


def resume_restarts(attempt: dict, executor) -> bool:
    """Whether Resume, now, starts a paused transfer's unfinished artifact
    over from the beginning: ``attempt`` -- its last writer, ended without
    succeeding, no writer since -- ran under an executor whose declared
    capabilities keep nothing a writer retires with
    (``retirement_keeps_progress``). However much it had acquired, even
    nothing, there is nothing to resume: such a download is stopped, not
    paused, and its Resume is Restart (operator, 2026-12-12). The paused side
    of ``pause_discards_progress``. A transfer paused before any writer ran
    has no such attempt and stays paused. Decided from durable facts and
    declared capabilities only."""
    if executor is None:
        return False
    return not retirement_keeps_progress(executor.capabilities, (attempt.get("continuation") or {}).get("strategy"))


def affected_transfers(victims: list[dict], names: dict[int, str]) -> tuple[dict, ...]:
    """Each affected logical transfer once, whatever number of its writers,
    named by ``names`` (its display name, as Downloads shows it)."""
    grouped: dict[int, list[dict]] = {}
    for victim in victims:
        grouped.setdefault(victim["transfer_id"], []).append(victim)
    affected = []
    for transfer_id, writers in grouped.items():
        progress = [writer["progress"] for writer in writers]
        totals = [int(item.get("total_bytes") or 0) for item in progress]
        estimates = [item.get("estimated_percentage") for item in progress]
        affected.append({
            "transfer_id": transfer_id,
            "name": str(writers[0]["name"] or ""),
            "display_name": names.get(transfer_id) or str(writers[0]["name"] or ""),
            "attempt_ids": [writer["attempt_id"] for writer in writers],
            "completed_bytes": sum(max(0, int(item.get("completed_bytes") or 0)) for item in progress),
            "total_bytes": sum(totals) if all(totals) else None,
            "estimated_percentage": (float(estimates[0]) if len(writers) == 1
                                     and isinstance(estimates[0], (int, float)) else None),
        })
    return tuple(affected)


def overtakes(queue: tuple[int, ...], proposed: tuple[int, ...]) -> frozenset[int]:
    """The transfers the move ranks above a transfer they ranked below
    before: for one moved transfer, itself when it passed any member going
    up, or each member it fell below going down; for Move to Top, each
    selected transfer that passed an unselected one -- never one that
    already led every member it now leads."""
    new = {member: index for index, member in enumerate(proposed)}
    overtaking, lowest_above = set(), -1
    for member in queue:                                # in the old order
        if lowest_above > new[member]:
            overtaking.add(member)
        lowest_above = max(lowest_above, new[member])
    return frozenset(overtaking)


def yield_order(writers, rank: dict[int, int], transfer_id: int) -> list[dict]:
    """The writers ranked below ``transfer_id``, in the order they would yield
    to it: lowest-ranked first, then the later artifact. THE order ``displaced``
    takes them in."""
    return sorted((writer for writer in writers if rank.get(writer["transfer_id"], -1) > rank[transfer_id]),
                  key=lambda item: (-rank[item["transfer_id"]], -int(item["artifact_id"])))


def displaced(writers, rank: dict[int, int], transfer_id: int, *, wanted: int, free: int, capacity: int,
              executor_of, restartable: frozenset[str] | None = None,
              releasing: frozenset[str] = frozenset()) -> tuple[list[dict], bool, list[dict]]:
    """THE displacement rule: by current queue rank and the writers actually
    occupying slots, the writers ranked below ``transfer_id`` that yield
    their slots so ``wanted`` waiting artifacts (its own and every one ranked
    above it) get one; whether that is still unmet; and the restarts it would
    need that nobody confirmed (``withheld``).

    A browser's own rearrangement is admitted only if it leaves every input
    this rule reads from the queue order unchanged (``widens_promoted_displacement``,
    AUDIT-1.0.16 R1-2/N-13): a new order-dependent input read here must be
    added to that rule's comparison too.

    Never more than capacity allows; slots already free, writers already
    ``releasing`` theirs and lower-ranked writers that are finalizing (about
    to free theirs) count first. Writers are taken lowest-ranked first; a
    restart is taken only for an attempt in ``restartable`` (``None``: any,
    to preview what a move would need confirmed)."""
    lower = yield_order(writers, rank, transfer_id)
    finalizing = sum(1 for writer in lower if writer["attempt_id"] not in releasing
                     and writer["state"] == "running" and writer["progress"].get("acquiring") is False)
    needed = max(0, min(wanted, max(1, capacity)) - free - len(releasing) - finalizing)
    victims, withheld = [], []
    for writer in lower:
        if len(victims) >= needed:
            break
        if writer["attempt_id"] in releasing:
            continue
        kind = interruption(writer, executor_of(writer["executor_id"]))
        if kind is None:
            continue
        if kind == "restart" and restartable is not None and writer["attempt_id"] not in restartable:
            withheld.append(writer)
            continue
        victims.append({**writer, "kind": kind})
    return victims, len(victims) < needed, withheld


async def _preview(engine, overtaking: frozenset[int], rank: dict[int, int]):
    """The displacement the overtakes would cause now. Each eligible
    overtaking transfer asks for a slot for each queued artifact without a
    writer (one while it is still resolving), behind the capacity-only
    waiters ranked above it; an ineligible one is left to admission."""
    repository = engine.repository
    owners = await repository.artifact_transfers(engine.capacity_only_blocked_ids())
    writers = await repository.queue_writers()
    free = await engine.free_execution_slots()
    victims, unmet, demand = [], False, 0
    for transfer_id in sorted(overtaking, key=rank.__getitem__):
        if not engine.dispatch_permitted or not await engine._live(transfer_id, admission=True):
            continue
        demand += await repository.writer_demand(transfer_id)
        ahead = sum(1 for owner in owners.values() if owner in rank and rank[owner] < rank[transfer_id])
        chosen, short, _withheld = displaced(
            writers, rank, transfer_id, wanted=ahead + demand, free=free,
            capacity=engine.policy.max_active_executions, executor_of=engine.registry.executors.get,
            releasing=frozenset(victim["attempt_id"] for victim in victims))
        victims += [{**victim, "for": transfer_id} for victim in chosen]
        unmet = unmet or short
    return victims, unmet


async def move_in_queue(engine, transfer_id: int | None = None, *, before_id: int | None = None,
                        after_id: int | None = None, top: frozenset[int] = frozenset(), reaffirm: bool = False,
                        confirmed: frozenset[str] = frozenset()) -> QueueMove:
    """Plan and commit one operator queue move, or change nothing.

    ``top`` is Move to Top: the queue members among those transfers move to
    the front together (``top_of_queue``) -- their overtakes, displacement
    and restart confirmation planned once over the whole proposed queue;
    transfers that are no queue member are left as they are, and only a
    selection without one is refused (``not_queued``). ``reaffirm`` keeps
    the transfer where it is and renews the promotion it already holds, with
    the restarts the operator confirmed now. Planned from
    durable truth under the execution-admission lock, so no admission or
    pause intent interleaves; committed in one transaction that re-checks the
    queue, re-planned once when that check finds the plan overtaken.
    ``preempting`` names the writers displaced now; admission still selects
    them, from current truth, when a promoted transfer actually waits."""
    repository = engine.repository
    confirmed = frozenset(str(item) for item in confirmed)
    async with engine._dispatch_lock:
        for _attempt in range(2):
            queue = await repository.queue()
            if top:
                members = tuple(member for member in queue if member in top)
                if not members:
                    raise QueueMoveRefused("not_queued")
                transfer_id = members[0]
                proposed = top_of_queue(queue, members)
                overtaking = overtakes(queue, proposed)
            elif transfer_id not in queue:
                raise QueueMoveRefused("not_queued")
            else:
                members = (transfer_id,)
                if reaffirm:
                    proposed = queue
                    held = await repository.queue_promotion(transfer_id)
                    overtaking = frozenset({transfer_id}) if held is not None else frozenset()
                else:
                    proposed = proposed_queue(queue, transfer_id, before_id=before_id, after_id=after_id)
                    overtaking = overtakes(queue, proposed)
            if not overtaking and proposed == queue:
                transfer = await repository.get(transfer_id)
                return QueueMove(int(transfer.priority or 0), False, members, "unchanged")
            rank = {member: index for index, member in enumerate(proposed)}
            victims, unmet = await _preview(engine, overtaking, rank)
            held = {member: set((await repository.queue_promotion(member) or {}).get("restart") or ())
                    for member in overtaking}
            restarts = [victim for victim in victims if victim["kind"] == "restart"]
            unconfirmed = [victim for victim in restarts
                           if victim["attempt_id"] not in confirmed | held[victim["for"]]]
            if unconfirmed:
                names = await repository.display_names({victim["transfer_id"] for victim in unconfirmed})
                raise RestartConfirmationRequired(affected_transfers(unconfirmed, names), changed=bool(confirmed))
            if reaffirm and not restarts:
                # Nothing to confirm now: the promotion stands as it is.
                transfer = await repository.get(transfer_id)
                return QueueMove(int(transfer.priority or 0), False, members, "preempting" if victims
                                 else "waiting" if unmet else "queued", tuple(
                    {"transfer_id": victim["transfer_id"], "attempt_id": victim["attempt_id"],
                     "restart": False} for victim in victims))
            promotions = {member: {"restart": sorted(
                victim["attempt_id"] for victim in restarts if victim["for"] == member)}
                for member in overtaking}
            if reaffirm:
                events = (je.queue_reaffirmed(transfer_id, confirmed=len(restarts)),)
            elif top:
                # Each transfer whose place the block changed, once.
                events = tuple(je.queue_moved(member, before_id=None, after_id=None,
                                              promoted=member in overtaking)
                               for index, member in enumerate(members) if queue[index] != member)
            else:
                events = (je.queue_moved(transfer_id, before_id=before_id, after_id=after_id,
                                         promoted=bool(overtaking)),)
            priority = await repository.commit_queue_move(
                transfer_id, expected=queue, proposed=proposed, promotions=promotions, events=events)
            if priority is not None:
                outcome = "preempting" if victims else "waiting" if unmet else "queued"
                return QueueMove(priority, not reaffirm, members, outcome, tuple(
                    {"transfer_id": victim["transfer_id"], "attempt_id": victim["attempt_id"],
                     "restart": victim["kind"] == "restart"} for victim in victims))
    raise QueueMoveRefused("queue_changed")


def rearranged(queue: tuple[int, ...], own: tuple[int, ...], order: tuple[int, ...]) -> tuple[int, ...]:
    """The queue with ``own`` (members, in their current queue order) placed
    in ``order`` (the same members) within exactly the places they hold now:
    every other member keeps its place, and so its order among the others."""
    places = iter(order)
    wanted = frozenset(own)
    return tuple(next(places) if member in wanted else member for member in queue)


async def widens_promoted_displacement(engine, queue: tuple[int, ...], proposed: tuple[int, ...],
                                       own: frozenset[int]) -> bool:
    """Whether putting ``proposed`` in ``queue``'s place (a rearrangement of the
    ``own`` transfers among their own places) could change what any existing
    queue promotion displaces -- and so could introduce or widen the
    displacement of someone else's writer.

    This neither predicts nor re-derives the displacement planner: it refuses
    any rearrangement that changes an input the planner reads from the queue
    order. The planner (``_engine_base._displace_for`` and ``displaced``) reads,
    for each promoted transfer:

    * which transfers rank at or above it. Its demand (``wanted``) is the
      capacity-only waiters among them, and the pass consumes free slots for
      them before it reaches the promotion. Both depend on that set, never on
      its internal order;
    * the writers ranked below it, in yield order (lowest-ranked first, by
      ``(-rank, -artifact_id)``). Finalizing, eligibility, confirmed restarts
      and slots already being released all read that sequence.

    Promoted transfers never move (``rearrange_own`` refuses them), and neither
    does anything outside ``own``, so their RELATIVE order is the same in both
    orders. (Their priority values may not be: ``commit_queue_move`` renumbers
    the whole queue. Only relative order is read -- by the walk across
    promotions, ``_yield_due``, and ``_outranked`` / ``_waiting_rank``; a
    ``_waiting_rank`` captured before a mid-pass commit and compared after it
    is a race every operator move shares, and it can only make a transfer wait
    with a slot free, or take one, never displace anyone: AUDIT-1.0.16 N-13.)
    The walk's interleaving of slot-freeing observations with dispatch above a
    promotion reads the same two inputs below.
    When, for every promotion, the own transfers above it are the same set and
    the writers below it are the same sequence, the planner gets identical
    inputs whatever the runtime state: how many artifacts wait, which writers
    are finalizing, how many slots are free, which writers an earlier
    promotion is already releasing, which restarts each promotion confirmed.
    Its displacement is then identical. Anything else is refused.

    So a rearrangement may reorder own downloads above every promotion, and own
    downloads with no writer within the same stretch between promotions. It may
    not move an own download past a promotion, or change the order in which
    writers below a promotion would yield. Conservative by design: a refused
    rearrangement might in fact have displaced no one. Judged at commit, under
    the admission lock."""
    promotions = await engine.repository.promoted_queue_members()
    promoted = [member for member in queue if member in promotions]
    if not promoted:
        return False
    writers = await engine.repository.queue_writers()

    def inputs(order: tuple[int, ...], beneficiary: int):
        rank = {member: index for index, member in enumerate(order)}
        above = frozenset(member for member in own if rank[member] < rank[beneficiary])
        below = tuple(writer["attempt_id"] for writer in yield_order(writers, rank, beneficiary))
        return above, below

    return any(inputs(queue, beneficiary) != inputs(proposed, beneficiary) for beneficiary in promoted)


async def rearrange_own(engine, order: tuple[int, ...], *, expected: tuple[int, ...],
                        demand_fence: dict[int, frozenset[str]]) -> bool:
    """A browser's reordering of its person's own transfers (WS2.2): ``order``
    is a new order of exactly the transfers ``expected`` names, in the queue
    order the browser was shown. They take each other's places only; no other
    member moves, nothing is promoted, so no writer is displaced or restarted
    for it -- execution admission simply serves the queue in its new order.
    A transfer holding the operator's queue promotion is never the browser's to
    move, and a rearrangement that would introduce or widen the displacement of
    anyone else's writer by an existing promotion is refused
    (``widens_promoted_displacement``, AUDIT-1.0.16 R1-2). That rule is
    conservative: a rearrangement that could change what an existing promotion
    displaces is refused even when it would in fact displace no one -- for
    example two own writers below a promotion trading places (AUDIT-1.0.16
    N-14). Own reorders above every promotion, and within a stretch that leave
    the writers' yield sequence unchanged, stand.

    Planned under the execution-admission lock and committed in one
    transaction that re-checks the whole queue and that each transfer's
    outstanding demand is still only the browser's own (``demand_fence``).
    ``False``, with nothing written, when anything moved since: the browser
    reads the order again. Changes nothing when the order is the same."""
    if sorted(order) != sorted(expected) or len(set(order)) != len(order) or not order:
        raise QueueMoveRefused("queue_changed")
    repository = engine.repository
    async with engine._dispatch_lock:
        queue = await repository.queue()
        if tuple(member for member in queue if member in frozenset(expected)) != tuple(expected):
            return False
        if frozenset(expected) & await repository.promoted_queue_members():
            return False
        proposed = rearranged(queue, tuple(expected), tuple(order))
        if proposed == queue:
            return True
        if await widens_promoted_displacement(engine, queue, proposed, frozenset(expected)):
            return False
        moved = [member for index, member in enumerate(proposed) if queue[index] != member]
        # Each transfer whose place changed, by its new neighbour (the next one; the last by the one before).
        events = tuple(je.queue_moved(member, before_id=proposed[index + 1] if index + 1 < len(proposed) else None,
                                      after_id=proposed[index - 1] if index + 1 >= len(proposed) else None,
                                      promoted=False)
                       for index, member in enumerate(proposed) if member in moved)
        priority = await repository.commit_queue_move(moved[0], expected=queue, proposed=proposed, promotions={},
                                                      events=events, demand_fence=demand_fence)
        return priority is not None
