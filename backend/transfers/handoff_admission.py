"""Admission of a collection handoff (Individual transfers, A05/B04).

A collection submitted with Individual transfers hands each confirmed member
to a transfer of its own (``TransferRepository.hand_off_members``). Whatever
else follows that submission -- an external client's job for it, and the
client's limits -- is not core's: core states the handoff's facts, inside
its own transaction, to the one admission owner the composition registered
(``TransferRepository.handoff_admission``), which may refuse it or record
what follows it in that same transaction. Core never learns what the owner
counts, its limits or its protocol; a refusal's ``code`` and words are the
owner's, carried through unchanged.

The owner is asked twice, each time inside core's own ``BEGIN IMMEDIATE``
(never on another connection, never committing):

* ``CONFIRM``: the operator confirms the members (``confirm_file_selection``),
  before the choice is recorded. A refusal records nothing: the selection
  stays open to correct, the collection and every demand unchanged.
* ``HANDOFF``: the members are admitted and the collection settled
  (``hand_off_members``), the members' demands already written in the
  transaction. A refusal admits nothing and settles nothing.

Without an owner, a handoff whose collection a credential submitted (an
integration or a browser) is refused -- never handed off unadmitted: the
owner is optional only where nothing could need it.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

CONFIRM = "confirm"
HANDOFF = "handoff"


def member_demand_id(demand_id: str, ordinal: int) -> str:
    """The demand a collection's demand ``demand_id`` is carried as on its
    ``ordinal``-th member (from 1): deterministic, so every pass, restart and
    owner names the same one."""
    return f"{demand_id}:{int(ordinal)}"


@dataclass(frozen=True)
class HandoffDemand:
    id: str
    account_id: str | None
    credential_id: str | None


@dataclass(frozen=True)
class Handoff:
    """One collection's handoff, as core states it: the collection, its
    outstanding demands, and how many members it hands off (each demand is
    carried to each member as ``member_demand_id(demand, ordinal)``,
    ordinals 1..``members``)."""
    stage: str
    transfer_id: int
    demands: tuple[HandoffDemand, ...]
    members: int

    def member_demands(self, demand: HandoffDemand) -> tuple[str, ...]:
        return tuple(member_demand_id(demand.id, ordinal) for ordinal in range(1, self.members + 1))


class HandoffRefused(Exception):
    """The admission owner's refusal: its own ``code`` and English words."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


UNAVAILABLE = "handoff_unavailable"
UNAVAILABLE_WORDS = "These items cannot be added as separate transfers right now. Try again later."

Admission = Callable[[Any, Handoff], Awaitable[None]]


async def admit(owner: Admission | None, db, handoff: Handoff) -> None:
    """Ask ``owner`` inside the caller's transaction ``db``. No owner: allowed
    only when no demand was submitted under a credential."""
    if owner is None:
        if any(demand.credential_id for demand in handoff.demands):
            raise HandoffRefused(UNAVAILABLE, UNAVAILABLE_WORDS)
        return
    await owner(db, handoff)
