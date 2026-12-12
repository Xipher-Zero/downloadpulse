"""Canonical human-facing transfer display name.

Presentation only: never rewrites persisted transfer identity, source/request
provenance, or acquisition candidate truth. Consumes bounded artifact-name
facts the caller already has in hand (current authoritative artifact
filenames) and produces one deterministic, conservative display string.

Historical precedent (DP 1.0.12 UI presentation pass, Section 15/28 audit):
``backend/services/manager_v2.py`` (commit ``4372cec2``, "Derive useful
direct-link batch names") introduced ``direct_link_collection_name`` /
``_direct_link_collection_base`` to build a useful parent label for a
direct-link submission batch from resolved filenames, with an explicit
conservative rule: recognize a small, fixed set of multipart/split-archive
filename patterns and collapse them to a shared stem; never invent a common
name across unrelated filenames. That logic survived the Universal Transfer
Core rewrite (``a1a33583``) as ``transfers.requests.direct_link_collection_name``
/ ``_direct_link_collection_base`` and remains live today, called once at
direct-link SUBMISSION time with an always-empty ``resolved_names`` list
(``application/service.py``) — so it can never reflect real artifact
filenames once they become known, and the raw root/request name (e.g.
``1fichier.com - <hash> + 23 more``) is what list surfaces have shown ever
since. This module reuses that same proven pattern-matching core (the three
multipart/split-archive regexes and the case-insensitive common-base check)
against the transfer's CURRENT authoritative artifact filenames instead, so
the display name reflects what is actually being downloaded.

This module is also the one owner of a multi-file name's wording
(``multi_file_name``): a shown name plus how many OTHER files or links there
are reads "<name> + N more" -- the submitted name a direct-link batch is
given (``transfers.requests.direct_link_collection_name``) and the
representative-filename form below alike, so one transfer is never named both
ways. A derived collection base, itself none of the files, counts every file:
"<base> + N files". Each name also carries its structured parts
(``TransferDisplayName.parts``), from which the browser says it in the
reader's language (``transfer.name.more`` / ``transfer.name.files``); the
English text stays the API's and the journal's.

It is also the one owner of a PROVISIONAL title (``provisional_name``): a
transfer with no artifact filename yet, whose stored name is still exactly
the placeholder its submission was given (``transfers.requests
.direct_link_collection_name`` of its members: one link's
``direct_link_filename``, or a group's "<first> + N more") and whose first
link an integration declares it names a site for (``IntegrationPresentation
.pending_site``), is titled "<site> Download (Name Pending)", or, when the
site has no curated name or a group's links are not all on it, "<label>
(Name Pending)" with the label that integration declares for one transfer
(``IntegrationPresentation.transfer_label``, else its name): Media
Downloads' "Media Download (Name Pending)". Once resolving the title has
definitively stopped without one (``SubmittedRoots.stopped``), "(Name
Unavailable)" in place of "(Name Pending)"; a Retry that resolves again
says Pending again. Core composes; it names no integration. Projected only:
the stored name, filenames and identity are never touched, and the first
real name -- a resolved file, or a root the provider renamed -- replaces it.
"""
from __future__ import annotations

import re
from typing import NamedTuple, Optional, Sequence

_UNNAMED = "(unnamed)"


class TransferDisplayName(NamedTuple):
    """A transfer's title: its English ``text`` and, for a multi-file name,
    its ``parts`` -- ``{"name", "count", "form"}``, ``form`` being ``"more"``
    (``name`` is one of the files or links; ``count`` the others) or
    ``"files"`` (``name`` is a derived collection base; ``count`` every file)
    -- else ``None``."""
    text: str
    parts: Optional[dict] = None

    def _provisional(self, form: str) -> Optional[dict]:
        parts = self.parts
        return {"site": parts.get("site")} if isinstance(parts, dict) and parts.get("form") == form else None

    @property
    def pending(self) -> Optional[dict]:
        """``{"site"}`` while this title is provisional and its resolution is
        still under way (``provisional_title``), else ``None``: what the
        browser extension's job view says beside ``name`` (``name_pending``)
        so it can say the title in its language."""
        return self._provisional("pending")

    @property
    def unavailable(self) -> Optional[dict]:
        """``{"site"}`` while this title is provisional and its resolution has
        definitively stopped without a real title (``provisional_title``),
        else ``None``: the job view's ``name_unavailable``."""
        return self._provisional("unavailable")


class SubmittedRoots(NamedTuple):
    """What a transfer's submission says about its title, from its ROOT
    requests (``presentation_repository.submitted_roots``): ``members`` --
    the link of each submitted member, in submission order (a row of
    alternate sources is one member, said by its first link), exactly the
    ``source_urls`` admission named the transfer from
    (``direct_link_collection_name``) -- and ``stopped``: whether resolving
    the title has definitively stopped (every root failed or was skipped,
    or the transfer was cancelled). A root waiting to retry on its own, or
    put back by Retry, is still resolving."""
    members: tuple
    stopped: bool = False


def _provisional_title(form: str, site: Optional[str], label: str) -> TransferDisplayName:
    site = str(site or "").strip() or None
    state = "Name Pending" if form == "pending" else "Name Unavailable"
    text = f"{site} Download ({state})" if site else f"{str(label).strip()} ({state})"
    return TransferDisplayName(text, {"form": form, "site": site})


def pending_name(site: Optional[str], label: str) -> TransferDisplayName:
    """A provisional title while its resolution is under way: "<site>
    Download (Name Pending)" for the ``site`` a medium is on, else "<label>
    (Name Pending)" with the declaring integration's own ``label`` for one
    transfer; its parts ``{"form": "pending", "site"}`` let the browser and
    the browser extension say it in the reader's language
    (``transfer.name.pending_site`` / ``transfer.name.pending``)."""
    return _provisional_title("pending", site, label)


def unavailable_name(site: Optional[str], label: str) -> TransferDisplayName:
    """A provisional title whose resolution has definitively stopped without
    a real title: "<site> Download (Name Unavailable)", else "<label> (Name
    Unavailable)"; parts ``{"form": "unavailable", "site"}``
    (``transfer.name.unavailable_site`` / ``transfer.name.unavailable``)."""
    return _provisional_title("unavailable", site, label)


def _declared_pending_site(address: str) -> Optional[tuple[str, str]]:
    """``(site, label)`` from the integration that declares ``address`` names
    a site while its title is unread (``IntegrationPresentation.pending_site``):
    the site's name, ``""`` when unnamed, and that integration's label for
    one transfer (``transfer_label``, else its name); ``None`` when no
    integration claims it."""
    from integrations.catalog import definitions
    for definition in definitions:
        presentation = definition.presentation
        declared = presentation.pending_site
        site = declared(address) if declared is not None else None
        if site is not None:
            return site, presentation.transfer_label or definition.name
    return None


def provisional_name(submitted, root_name: Optional[str]) -> Optional[TransferDisplayName]:
    """The provisional title of a transfer that has no artifact filename,
    or ``None``. Only while its stored name is still exactly the placeholder
    its submission was admitted with (``direct_link_collection_name`` over
    its members, the one function admission names it by): a name anyone or
    anything else gave it -- a provider's resolved title, an operator's -- is
    never replaced. One link or several alike: a group's placeholder
    ("watch + 4 more") is never its title either.

    ``submitted``: the transfer's ``SubmittedRoots`` (a bare link is one
    member still resolving). Its first member must be a link an integration
    names a site for (``IntegrationPresentation.pending_site``): that names
    the title. Several members say the site only when every one is on that
    same site, else the integration's own label. Pending while resolution
    is under way, Unavailable once it has definitively stopped."""
    from transfers.requests import direct_link_collection_name

    if isinstance(submitted, str) or submitted is None:
        submitted = SubmittedRoots((submitted,) if submitted else ())
    members = tuple(str(member or "").strip() for member in submitted.members)
    if not members or not all(member.lower().startswith(("http://", "https://")) for member in members[:1]):
        return None
    if str(root_name or "").strip() != direct_link_collection_name([], list(members)):
        return None
    declared = _declared_pending_site(members[0])
    if declared is None:
        return None
    site, label = declared
    if len(members) > 1 and any(_declared_pending_site(member) != declared for member in members[1:]):
        site = None
    return (unavailable_name if submitted.stopped else pending_name)(site, label)


def multi_file_name(name: str, count: int) -> TransferDisplayName:
    """``name`` -- one file or link of several -- and the ``count`` others."""
    return TransferDisplayName(f"{name} + {int(count)} more", {"name": name, "count": int(count), "form": "more"})


def _collection_name(base: str, count: int) -> TransferDisplayName:
    return TransferDisplayName(f"{base} + {int(count)} files", {"name": base, "count": int(count), "form": "files"})

_MULTIPART_BASE_PATTERNS = (
    re.compile(r"(?i)^(?P<base>.+)\.part\d+\.rar$"),
    re.compile(r"(?i)^(?P<base>.+)\.r\d{2,3}$"),
    re.compile(r"(?i)^(?P<base>.+)\.(?:7z|zip|rar)\.\d{3}$"),
)


def _collection_base(filename: str) -> str:
    """Return a conservative collection stem for a known multipart filename.

    Only the fixed set of multipart/split-archive suffixes above are ever
    collapsed; an unrecognized filename is returned unchanged so an unrelated
    name never gets silently folded into a fabricated common base.
    """
    name = str(filename or "").strip()
    for pattern in _MULTIPART_BASE_PATTERNS:
        match = pattern.match(name)
        if match:
            base = match.group("base").rstrip(" .-_")
            if base:
                return base
    return name


def normalized_transfer_display_name(
    artifact_filenames: Sequence[str],
    root_name: Optional[str] = None,
    *,
    root_is_canonical_identity: bool = False,
) -> str:
    """The English text of ``transfer_display_name``."""
    return transfer_display_name(
        artifact_filenames, root_name, root_is_canonical_identity=root_is_canonical_identity).text


def transfer_display_name(
    artifact_filenames: Sequence[str],
    root_name: Optional[str] = None,
    *,
    root_is_canonical_identity: bool = False,
    root_source=None,
) -> TransferDisplayName:
    """Derive the canonical human-facing transfer title.

    Preference order (Section 15 of the DP 1.0.12 presentation task; narrowed
    by the DP 1.0.12 Workstream C name-regression correction):
    0. when the caller asserts ``root_is_canonical_identity`` (the transfer's
       durable submission kind is a torrent/magnet — a canonical
       source/request fact, never inferred from filename shape or count) and
       a non-blank root/request ``name`` exists, that root name IS the
       transfer's real identity and wins outright, regardless of how many
       artifacts exist or what they are named. A torrent/magnet root title
       must never be replaced by one arbitrary member filename.
    1. otherwise, a normalized artifact-derived name (single file, or a safe
       common collection base across multiple related files);
    2. a representative artifact filename plus the remaining file count, when
       no safe common base can be derived without over-normalizing;
    3. the root/request ``name`` fallback, only when no artifact filenames
       are available at all -- or, while that name is still the placeholder
       its submission ``root_source`` (``SubmittedRoots``, or one link) was
       admitted with and an integration names the link's site, the
       provisional title (``provisional_name``): Name Pending, or Name
       Unavailable once its resolution has definitively stopped;
    4. a final generic "(unnamed)" fallback.

    ``root_is_canonical_identity`` is the only caller-supplied policy input;
    it must be derived from durable submission/source semantics (e.g. the
    transfer's request kind), never from filename patterns, extensions, UI
    glyphs, provider identity, or member count.

    Deterministic and conservative: never strips words merely because they
    differ, never derives a name from source host/provider/candidate/request
    identity, never infers metadata absent from the filenames themselves
    (a provisional title says only which site, and that the name is pending).

    Count wording is form-dependent, by exactly what is visibly shown before
    the "+":

    - COLLECTION-IDENTITY form (a derived common base, e.g. "Example.Release"
      — not itself one of the N filenames): the count is the TOTAL file
      count, because none of the N files are separately named already.
      Example: 24 files ``Example.Release.part01.rar`` .. ``part24.rar`` ->
      ``"Example.Release + 24 files"``.
    - REPRESENTATIVE-FILENAME form (no safe common base; the first actual
      filename is shown as-is): the count is TOTAL MINUS ONE, because that
      shown filename already visibly accounts for one of the N files and
      counting it again would overstate the total -- the others, said as
      ``multi_file_name`` says them. Example: a 24-file set whose members do
      not share a recognized common base, with ``Example.Release.part01.rar``
      as the first filename -> exactly
      ``"Example.Release.part01.rar + 23 more"``.
    """
    names = [str(name).strip() for name in (artifact_filenames or []) if str(name or "").strip()]
    if not names:
        fallback = str(root_name or "").strip()
        return provisional_name(root_source, fallback) or TransferDisplayName(fallback or _UNNAMED)

    if root_is_canonical_identity:
        canonical_root = str(root_name or "").strip()
        if canonical_root:
            return TransferDisplayName(canonical_root)

    if len(names) == 1:
        return TransferDisplayName(names[0])

    total = len(names)
    bases = [_collection_base(name) for name in names]
    first_base = bases[0]
    if first_base and all(base.casefold() == first_base.casefold() for base in bases[1:]):
        # The derived base is not itself one of the N filenames: count every
        # file (Section 16's "Example.Release + 24 files" — total, not N-1).
        return _collection_name(first_base, total)

    # No safe common base: a representative filename (itself one of the N)
    # plus how many OTHER files exist, rather than an aggressive/wrong guess
    # ("Example.Release.part01.rar + 23 more" — total-1, since the shown name
    # already accounts for one of the files).
    return multi_file_name(names[0], total - 1)
