"""The SABnzbd dialect's protocol identity and request representation.

**Identity.** ``SABNZBD_VERSION`` is the SABnzbd release whose API the dialect
answers, as SABnzbd's own ``mode=version`` states it. Clients choose calls by it
(LazyLibrarian filters by ``nzo_ids`` above 3.2.0; *arr checks minimums), so it is the
dialect's compatibility identity: fixed, owned here, changed only by a
deliberate requalification of the dialect -- never DownloadPulse's release
number, which is not a SABnzbd version (ARR_SABNZBD_COMPATIBILITY.md §1). It
claims an API, never an operational capability: what the dialect answers is
still only what DownloadPulse's own state supports.

**Representation.** Read once per request.

SABnzbd takes every API parameter -- ``apikey`` among them -- from the query
string or from a POST form body (url-encoded or multipart), alike: a client may
send ``mode``, ``cat``, ``name`` and its key in either. This module is the
dialect's one reader of that representation. The authentication boundary asks
it for the key (``auth.middleware``, on ``external.arr.QUERY_KEY_PATHS`` only);
the dialect (``api.arr_sabnzbd``) asks it for the parameters and the uploaded
file. The body is parsed at most once, under the dialect's own upload ceiling
(``external.arr.UPLOAD_CEILINGS``, enforced before this is reached), and the
parse is kept on the request for both; nothing is buffered twice.

Every parameter has one value. The same name given more than once -- twice in
the query, twice in the body, or in both -- with the same value is that value;
with different values the request is ambiguous and is refused (``problem``),
never resolved by position. Every ``apikey`` presented is kept (``keys``) so the
authentication boundary can refuse one that disagrees with another.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import Request
from starlette.responses import JSONResponse

# The body representations SABnzbd reads parameters from.
FORM_MEDIA_TYPES = frozenset({"application/x-www-form-urlencoded", "multipart/form-data"})
# A SABnzbd request's parameters are few; its one file is the uploaded NZB.
MAX_FIELDS = 32
MAX_FILES = 1
KEY = "apikey"
SABNZBD_VERSION = "5.1.3"
# The modes SABnzbd answers without an API key: what the endpoint is and how it
# authenticates. Neither names, reads or changes anything of any client.
KEYLESS_ANSWERS = {"version": {"version": SABNZBD_VERSION}, "auth": {"auth": "apikey"}}
KEYLESS_MODES = frozenset(KEYLESS_ANSWERS)
_STATE = "arr_sabnzbd_request"
MALFORMED = "The request body is not a valid form"
# What a body that is not a valid form raises while it is parsed (Starlette
# raises HTTPException for a parser error inside an application).
_UNPARSEABLE = (MultiPartException, HTTPException, UnicodeDecodeError, ValueError)


@dataclass
class SabnzbdRequest:
    params: dict[str, str] = field(default_factory=dict)
    keys: frozenset[str] = frozenset()
    upload: UploadFile | None = None
    upload_field: str | None = None
    # Why the request cannot be interpreted (a malformed body, an ambiguous
    # parameter), or ``None``.
    problem: str | None = None
    form: FormData | None = None

    @property
    def mode(self) -> str:
        return "" if self.problem else self.params.get("mode", "")

    async def close(self) -> None:
        if self.form is not None:
            form, self.form = self.form, None
            await form.close()


def _media_type(request: Request) -> str:
    return str(request.headers.get("content-type") or "").partition(";")[0].strip().lower()


def carries_form(request: Request) -> bool:
    """Whether the request's body is a form this dialect reads parameters from."""
    return request.method.upper() == "POST" and _media_type(request) in FORM_MEDIA_TYPES


async def read(request: Request) -> SabnzbdRequest:
    """The request's parameters, keys and uploaded file: the query string and,
    for a POST form, its body. Parsed on first call and kept on the request."""
    cached = getattr(request.state, _STATE, None)
    if cached is not None:
        return cached
    parsed = SabnzbdRequest()
    setattr(request.state, _STATE, parsed)
    items: list[tuple[str, str | UploadFile]] = list(request.query_params.multi_items())
    if carries_form(request):
        try:
            parsed.form = await request.form(max_files=MAX_FILES, max_fields=MAX_FIELDS)
        except _UNPARSEABLE:
            # Only the body's own form is judged here: the ceiling's refusal
            # (the request body limiter's) and a disconnect propagate unchanged.
            parsed.problem = MALFORMED
            return parsed
        items.extend(parsed.form.multi_items())
    values: dict[str, set[str]] = {}
    keys: set[str] = set()
    for name, value in items:
        if isinstance(value, UploadFile):
            parsed.upload, parsed.upload_field = value, name
        elif name == KEY:
            if value.strip():
                keys.add(value.strip())
        else:
            values.setdefault(name, set()).add(value)
    parsed.keys = frozenset(keys)
    for name, given in values.items():
        if len(given) > 1:
            parsed.problem = f"{name[:64]} is given more than once with different values"
            return parsed
        parsed.params[name] = next(iter(given))
    return parsed


async def close(request: Request) -> None:
    """Release a parsed body's spooled files (idempotent)."""
    cached = getattr(request.state, _STATE, None)
    if cached is not None:
        await cached.close()


def keyless_answer(request: Request) -> JSONResponse | None:
    """A keyless mode's answer (``KEYLESS_ANSWERS``) for a request already
    read, else ``None``. The authentication boundary returns it to a request
    that presents no key -- as it returns the dialect's refusals -- so no
    anonymous request ever reaches the routed action."""
    cached = getattr(request.state, _STATE, None)
    answer = None if cached is None else KEYLESS_ANSWERS.get(cached.mode)
    return None if answer is None else JSONResponse(answer)
