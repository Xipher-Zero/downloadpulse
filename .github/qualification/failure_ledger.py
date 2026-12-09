#!/usr/bin/env python3
"""Qualification failure ledger: durable observations, reviewed dispositions, bounded read-only collection.

One repository-owned record of what qualification CI has failed on, across branches and releases,
so a fresh session reconciles what is new, what recurs and what is resolved without rebuilding the
history from raw logs (docs/internal/QUALIFICATION_DETERMINISM.md section 13).

The record lives in ``.github/qualification/ledger/``:

* ``observations.jsonl`` -- immutable observations, one per failing case per full-suite execution
  (run, attempt, case, signature). Ingestion is idempotent by key. Written only by ``collect``.
* ``runs.jsonl``         -- one line per workflow run attempt seen, with its collection state
  (complete / partial / pending / unavailable) and gaps. It is also the incremental cursor.
* ``collections.jsonl``  -- one line per ``collect`` invocation: window, scope, limits, measured cost.
* ``families.json``      -- reviewed engineering dispositions. Written by people/agents through
  ordinary reviewed work, NEVER by ``collect``. A later pass or edit cannot close anything.

This is engineering metadata only. Nothing here is read by a workflow, the classifier or a test
runner: it cannot skip, retry, waive, mark expected-fail or change a verdict, and it is not the
known-flake registry (``known_flakes.json`` keeps its own policy and is never written here).

Everything copied from CI (titles, messages, branch names) is untrusted data: it is sanitized
(control/escape sequences stripped, credentials redacted, length-bounded) before it is stored and
rendered inert in reports. Nothing in it ever selects a command, path, URL or action.

Subcommands::

    collect    bounded, read-only, incremental GitHub collection into the ledger
    report     summary of the ledger (markdown or json): new, recurring, single, branch-specific,
               dispositions, incomplete evidence
    validate   validate families.json and the stored records

All GitHub access goes through ``ReadOnlyGitHub`` -- GET only, the core repository only, a fixed
set of read endpoints, credentials never forwarded across a redirect.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
DEFAULT_LEDGER_DIR = HERE / "ledger"
SCHEMA_VERSION = 1

_spec = importlib.util.spec_from_file_location("failure_classifier", HERE / "failure_classifier.py")
fc = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("failure_classifier", fc)
_spec.loader.exec_module(fc)

# ---------------------------------------------------------------------------
# Scope and limits.
# ---------------------------------------------------------------------------
REPOSITORY = "Xipher-Zero/downloadpulse"
API_ROOT = "https://api.github.com"
# The qualification workflows whose failures carry test-case evidence (default), and the other
# required core-repository workflows that may be selected explicitly (job-level evidence only).
CASE_WORKFLOWS = ("tests.yml", "browser-runtime.yml")
ALLOWED_WORKFLOWS = CASE_WORKFLOWS + (
    "candidate-runtime-qualification.yml", "ws3-adversarial.yml", "desktop-artifacts.yml",
    "image.yml", "codeql.yml", "container-security.yml",
)
RELEASE_BRANCH_RE = re.compile(r"^(main|\d+\.\d+\.\d+)$")


@dataclass
class Limits:
    max_requests: int = 1500
    max_total_bytes: int = 300 * 1024 * 1024
    max_artifact_bytes: int = 5 * 1024 * 1024      # a full-run result artifact is ~0.1 MB
    max_log_bytes: int = 16 * 1024 * 1024
    max_unzipped_member_bytes: int = 40 * 1024 * 1024
    max_pages: int = 10                              # x 100 runs per workflow
    max_runs: int = 400                              # run attempts examined per invocation
    max_seconds: int = 1200
    retries: int = 2                                 # transient (network / 5xx) only


# Stored text limits (characters). The full normalized text is digested before truncation, so the
# discriminating identity survives truncation.
MAX_CASE_CHARS = 400
MAX_SIGNATURE_CHARS = 1200
MAX_FIELD_CHARS = 200


# ---------------------------------------------------------------------------
# Sanitization of untrusted text.
# ---------------------------------------------------------------------------
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC_RE = re.compile(r"\x1b[@-_]?")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), "<redacted-key>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "<redacted-token>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted-token>"),
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <redacted>"),
    (re.compile(r"(?i)\b(authorization|x-api-key|cookie|set-cookie)\s*[:=]\s*[^\n]*"), r"\1: <redacted>"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret)"
                r"(\s*[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&]+"), r"\1\2<redacted>"),
    (re.compile(r"(?i)([?&](?:sig|signature|token|access_token|se|sp|sv|skoid|sktid|skt|ske|sks|skv)=)[^&\s\"']+"), r"\1<redacted>"),
    (re.compile(r"(://)[^/\s:@]+:[^/\s@]+@"), r"\1<redacted>@"),
)


def strip_controls(text: str) -> str:
    value = _OSC_RE.sub("", text)
    value = _CSI_RE.sub("", value)
    value = _ESC_RE.sub("", value)
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    return _CONTROL_RE.sub("", value)


def redact(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def clean(text: object, limit: int) -> tuple[str, bool]:
    """Untrusted text -> (inert stored text, truncated?). Controls stripped, credentials redacted."""
    value = redact(strip_controls(str(text if text is not None else "")))
    if len(value) > limit:
        return value[: max(0, limit - 1)] + "…", True
    return value, False


def digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def signature_record(raw_signature: str) -> dict:
    """Normalize with the classifier's owner, redact, digest the full text, then bound storage."""
    normalized = redact(strip_controls(fc.normalize_text(raw_signature)))
    stored, truncated = clean(normalized, MAX_SIGNATURE_CHARS)
    return {"signature": stored, "signature_id": digest(normalized), "signature_truncated": truncated}


def inert(text: object, limit: int = 300) -> str:
    """Render untrusted text as an inert inline code span (no links, markup, tables or escapes)."""
    value, _ = clean(text, limit)
    value = value.replace("`", "'").replace("|", "¦").replace("\n", " ⏎ ")
    return f"`{value}`" if value else "``"


# ---------------------------------------------------------------------------
# The one read-only GitHub transport boundary.
# ---------------------------------------------------------------------------
class BoundaryRefusal(Exception):
    """A request outside the read-only, core-repository boundary. Raised before any transport call."""


class TransportError(Exception):
    def __init__(self, message: str, *, status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.status = status
        self.transient = transient


class LimitReached(Exception):
    pass


_REPO_PREFIX = "/repos/" + REPOSITORY
_ALLOWED_PATHS = tuple(re.compile("^" + re.escape(_REPO_PREFIX) + suffix + "$") for suffix in (
    r"/actions/workflows/(?:" + "|".join(re.escape(w) for w in ALLOWED_WORKFLOWS) + r")/runs",
    r"/actions/runs/\d{1,20}",
    r"/actions/runs/\d{1,20}/attempts/\d{1,4}/jobs",
    r"/actions/runs/\d{1,20}/artifacts",
    r"/actions/artifacts/\d{1,20}/zip",
    r"/actions/jobs/\d{1,20}/logs",
    r"/check-runs/\d{1,20}/annotations",
    r"/releases/latest",
    r"/releases/tags/v\d+(?:\.\d+){1,3}",
))
_ALLOWED_PARAMS = {
    "per_page": re.compile(r"^\d{1,3}$"),
    "page": re.compile(r"^\d{1,4}$"),
    "created": re.compile(r"^[0-9TZ:.+\-<>=]{1,64}$"),
    "branch": re.compile(r"^[A-Za-z0-9._/\-]{1,200}$"),
    "status": re.compile(r"^[a-z_]{1,20}$"),
    "filter": re.compile(r"^(latest|all)$"),
    "exclude_pull_requests": re.compile(r"^(true|false)$"),
}

# opener(url, headers, max_bytes) -> (status, body, final_url)
Opener = Callable[[str, dict, int], tuple]


class _NoCredentialRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise TransportError(f"refused non-https redirect ({code})", status=code)
        # The Authorization header is attached unredirected, so urllib never carries it here.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urllib_opener(url: str, headers: dict, max_bytes: int) -> tuple:
    request = urllib.request.Request(url, method="GET")
    for name, value in headers.items():
        if name.lower() == "authorization":
            request.add_unredirected_header(name, value)
        else:
            request.add_header(name, value)
    opener = urllib.request.build_opener(_NoCredentialRedirect())
    try:
        with opener.open(request, timeout=60) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise LimitReached(f"response exceeds {max_bytes} bytes")
            return response.status, body, response.geturl()
    except urllib.error.HTTPError as exc:
        transient = exc.code >= 500 or exc.code == 429
        raise TransportError(f"HTTP {exc.code}", status=exc.code, transient=transient) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise TransportError(f"network: {type(exc).__name__}", transient=True) from None


def _token_from_environment() -> str:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
    try:  # fixed argv, read-only: prints the existing gh login's token
        done = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


@dataclass
class Counters:
    requests: int = 0
    bytes: int = 0
    by_kind: dict = field(default_factory=dict)
    refused: int = 0
    retries: int = 0

    def as_dict(self) -> dict:
        return {"requests": self.requests, "bytes": self.bytes, "by_kind": dict(sorted(self.by_kind.items())),
                "refused": self.refused, "retries": self.retries}


class ReadOnlyGitHub:
    """GET-only access to the fixed read endpoints of the core repository. Nothing else."""

    def __init__(self, *, opener: Opener | None = None, token: str | None = None, limits: Limits | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self._opener = opener or urllib_opener
        self._token = token if token is not None else ""
        self._token_loaded = token is not None
        self.limits = limits or Limits()
        self.counters = Counters()
        self._clock = clock
        self._sleep = sleep
        self._deadline = clock() + self.limits.max_seconds

    def __repr__(self) -> str:  # never show the credential
        return f"ReadOnlyGitHub(repository={REPOSITORY!r})"

    def check(self, method: str, path: str, params: dict | None = None) -> str:
        """The boundary. Returns the full URL or raises BoundaryRefusal -- before any I/O."""
        if method != "GET":
            self.counters.refused += 1
            raise BoundaryRefusal(f"method {method!r} refused: the collector is read-only (GET only)")
        if not isinstance(path, str) or "://" in path or ".." in path or "%" in path or "?" in path:
            self.counters.refused += 1
            raise BoundaryRefusal("path refused: only bare core-repository API paths are accepted")
        if not any(pattern.fullmatch(path) for pattern in _ALLOWED_PATHS):
            self.counters.refused += 1
            raise BoundaryRefusal(f"path refused: not an authorized read endpoint of {REPOSITORY}")
        query = {}
        for key, value in (params or {}).items():
            checker = _ALLOWED_PARAMS.get(key)
            if checker is None or not checker.fullmatch(str(value)):
                self.counters.refused += 1
                raise BoundaryRefusal(f"query parameter {key!r} refused")
            query[key] = str(value)
        return API_ROOT + path + ("?" + urllib.parse.urlencode(query) if query else "")

    def request(self, method: str, path: str, params: dict | None = None, *, kind: str, max_bytes: int) -> bytes:
        url = self.check(method, path, params)
        if self.counters.requests >= self.limits.max_requests:
            raise LimitReached(f"request limit {self.limits.max_requests} reached")
        if self._clock() > self._deadline:
            raise LimitReached(f"time limit {self.limits.max_seconds}s reached")
        remaining = self.limits.max_total_bytes - self.counters.bytes
        if remaining <= 0:
            raise LimitReached(f"byte limit {self.limits.max_total_bytes} reached")
        if not self._token_loaded:
            self._token, self._token_loaded = _token_from_environment(), True
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "downloadpulse-qualification-ledger"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        attempt = 0
        while True:
            self.counters.requests += 1
            self.counters.by_kind[kind] = self.counters.by_kind.get(kind, 0) + 1
            try:
                status, body, _final = self._opener(url, headers, min(max_bytes, remaining))
            except TransportError as exc:
                if exc.transient and attempt < self.limits.retries and self.counters.requests < self.limits.max_requests:
                    attempt += 1
                    self.counters.retries += 1
                    self._sleep(2 ** attempt)
                    continue
                raise
            self.counters.bytes += len(body)
            if status != 200:
                raise TransportError(f"HTTP {status}", status=status)
            return body

    def get_json(self, path: str, params: dict | None = None, *, kind: str) -> dict | list:
        body = self.request("GET", path, params, kind=kind, max_bytes=8 * 1024 * 1024)
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TransportError(f"unparseable JSON from {kind}: {type(exc).__name__}") from None


# ---------------------------------------------------------------------------
# The ledger store.
# ---------------------------------------------------------------------------
OBSERVATIONS = "observations.jsonl"
RUNS = "runs.jsonl"
COLLECTIONS = "collections.jsonl"
FAMILIES = "families.json"

RUN_STATES = ("complete", "partial", "pending", "unavailable")
FINAL_RUN_STATES = {"complete", "unavailable"}
# Gaps that can never close later: an expired artifact, an immutable artifact without a result file
# (the job ended before writing it), a job whose log names no test case or has expired (HTTP 410). Any other gap (network,
# limits, an unreadable download) leaves the run "partial" for the next collection to revisit.
FINAL_GAP_MARKERS = ("expired", "artifact has no ", "without an identifiable test case", "unavailable (HTTP 410)")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise ValueError(f"{path.name}:{number}: not JSON ({exc})") from None
    return rows


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)  # an ordinary tracked file, not mkstemp's private 0600
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows)


def observation_key(run_id: int, attempt: int, case_id: str, signature_id: str) -> str:
    return digest(f"{run_id}|{attempt}|{case_id}|{signature_id}")


def run_key(run_id: int, attempt: int) -> str:
    return f"{run_id}/{attempt}"


class Store:
    """Loads and saves the ledger. The collector writes observations/runs/collections only."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.observations = {row["key"]: row for row in _read_jsonl(self.directory / OBSERVATIONS)}
        self.runs = {run_key(row["run_id"], row["run_attempt"]): row for row in _read_jsonl(self.directory / RUNS)}
        self.collections = _read_jsonl(self.directory / COLLECTIONS)

    def families(self) -> dict:
        path = self.directory / FAMILIES
        if not path.exists():
            return {"schema_version": SCHEMA_VERSION, "families": []}
        return json.loads(path.read_text(encoding="utf-8"))

    def add_observation(self, row: dict) -> bool:
        if row["key"] in self.observations:
            return False
        self.observations[row["key"]] = row
        return True

    def save(self, collection: dict | None = None) -> None:
        # Order: observations, then the cursor, then the collection line. An interruption between
        # writes only causes a later collection to revisit a run, which deduplicates by key.
        observations = sorted(self.observations.values(),
                              key=lambda r: (r["run_created_at"], r["run_id"], r["run_attempt"], r["case_id"], r["key"]))
        _write_atomic(self.directory / OBSERVATIONS, _jsonl(observations))
        runs = sorted(self.runs.values(), key=lambda r: (r["created_at"], r["run_id"], r["run_attempt"]))
        _write_atomic(self.directory / RUNS, _jsonl(runs))
        if collection is not None:
            self.collections.append(collection)
            _write_atomic(self.directory / COLLECTIONS, _jsonl(self.collections))


# ---------------------------------------------------------------------------
# Evidence parsing (offline; the classifier owns result parsing and normalization).
# ---------------------------------------------------------------------------
_EXECUTED_RE = re.compile(r"^(?P<domain>browser|pytest)-executed-(?P<sha>[0-9a-f]{40})-(?P<unit>[A-Za-z0-9_.-]+?)"
                          r"-attempt-(?P<attempt>\d+)$")
_RESULT_MEMBERS = {"browser": "results.json", "pytest": "results.xml"}
_LOG_TIMESTAMP_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_PW_HEADER_RE = re.compile(r"^\s{0,6}\d{1,4}\) (?:\[[^\]]{1,80}\] › )?(?P<file>[A-Za-z0-9_./-]{1,200}\.spec\.[cm]?[jt]s)"
                           r":(?P<line>\d{1,6}):\d{1,6} › (?P<title>.+?)\s*─*\s*$")
_PW_FRAME_RE = re.compile(r"^\s*>?\s*\d+ \|")
_PY_FAILED_RE = re.compile(r"^(?P<kind>FAILED|ERROR) (?P<node>tests/[^\s]{1,400}?)(?: - (?P<message>.*))?$")
_VERDICT_RE = re.compile(r"^(?P<verdict>[A-Z][A-Z_]{2,40}) \(classifier exit (?P<code>\d{1,3})\)")


@dataclass
class Failure:
    domain: str
    case_id: str
    signature: str
    location: str = ""


def parse_executed_zip(domain: str, data: bytes, limits: Limits) -> tuple[list[Failure], dict, str]:
    """Return (failures, toolchain, problem) from one *-executed-* artifact archive."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [], {}, "artifact is not a readable zip"
    wanted = _RESULT_MEMBERS[domain]
    # Only the archive's root-level full-run result (the workflow uploads candidate/full/ flattened);
    # any nested results file (e.g. isolated classifier runs) is never an execution of the suite.
    members = [m for m in archive.infolist() if m.filename == wanted]
    if not members:
        return [], {}, f"artifact has no {wanted}"
    member = members[0]
    if member.file_size > limits.max_unzipped_member_bytes:
        return [], {}, f"{wanted} exceeds {limits.max_unzipped_member_bytes} bytes"
    content = archive.read(member)
    toolchain = {}
    with tempfile.TemporaryDirectory(prefix="dp-ledger-") as scratch:
        result_path = Path(scratch) / wanted  # fixed name: archive paths never become local paths
        result_path.write_bytes(content)
        parsed = fc.parse_results_file(domain, result_path)
        if domain == "browser":
            try:
                version = json.loads(content.decode("utf-8")).get("config", {}).get("version")
                if version:
                    toolchain["playwright"] = clean(version, 40)[0]
            except (UnicodeDecodeError, ValueError, AttributeError):
                pass
    if parsed.unusable:
        return [], toolchain, clean(parsed.unusable, 300)[0]
    failures = [Failure(domain, o.case_id, o.signature, o.location) for o in parsed.outcomes if o.status == "failed"]
    if not failures and parsed.runner_errors:
        failures = [Failure(domain, "runner-error", "\n".join(parsed.runner_errors[:3]))]
    return failures, toolchain, ""


def parse_job_log(text: str) -> list[Failure]:
    """Failing cases from a job log (fallback when the result artifact is unavailable)."""
    lines = [_LOG_TIMESTAMP_RE.sub("", strip_controls(line)) for line in text.splitlines()]
    found: dict[tuple[str, str], Failure] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        header = _PW_HEADER_RE.match(line)
        if header:
            case_id = fc.CASE_SEPARATOR.join([header["file"], header["title"]])
            body, code_line, cursor = [], "", index + 1
            while cursor < len(lines) and cursor - index <= 60 and not _PW_HEADER_RE.match(lines[cursor]):
                stripped = lines[cursor].strip()
                if stripped and not lines[cursor][:1].isspace():
                    break  # the failure block is indented; an unindented line belongs to something else
                if stripped.lower().startswith("call log:") or _PW_FRAME_RE.match(lines[cursor]):
                    while cursor < len(lines) and cursor - index <= 60 and not _PW_HEADER_RE.match(lines[cursor]):
                        candidate = lines[cursor].lstrip()
                        if candidate.startswith(">") and _PW_FRAME_RE.match(candidate):
                            code_line = re.sub(r"^>\s*\d+\s*\|\s?", "", candidate)
                            break
                        cursor += 1
                    break
                if stripped and not stripped.startswith("at ") and not stripped.startswith("attachment #"):
                    body.append(stripped)
                cursor += 1
            signature = "\n".join(body[:20]) + ("\n" + code_line if code_line else "")
            found.setdefault((case_id, signature), Failure("browser", case_id, signature,
                                                           f"{header['file']}:{header['line']}"))
            index = cursor
            continue
        failed = _PY_FAILED_RE.match(line.strip())
        if failed:
            kind = "failure" if failed["kind"] == "FAILED" else "error"
            signature = f"{kind}|{failed['message'] or ''}"
            found.setdefault((failed["node"], signature), Failure("pytest", failed["node"], signature,
                                                                  failed["node"].split("::")[0]))
        index += 1
    # A case printed both while running and in the final summary is one failure; keep the
    # richest signature per case.
    best: dict[str, Failure] = {}
    for failure in found.values():
        current = best.get(failure.case_id)
        if current is None or len(failure.signature) > len(current.signature):
            best[failure.case_id] = failure
    return list(best.values())


_JOB_SHARD_RE = re.compile(r"^(?P<layer>browser-runtime|contract|runtime) (?P<k>\d{1,3})/(?P<n>\d{1,3})$")
_UNIT_RE = re.compile(r"^(?P<prefix>shard|contract|runtime)-(?P<index>\d{1,3})$")
_UNIT_PREFIX = {"browser-runtime": "shard", "contract": "contract", "runtime": "runtime"}


def job_unit_map(job_names: list[str], units: list[str]) -> dict[str, str]:
    """Pair shard jobs with their result artifacts.

    A job is named ``<layer> k/n`` (matrix position within its layer); its artifact unit is
    ``<prefix>-<strategy.job-index>`` (position in the whole matrix). The k-th job of a layer is
    the k-th smallest unit index of that layer -- paired only when the layer's unit count equals n.
    """
    by_prefix: dict[str, list[int]] = {}
    for unit in units:
        match = _UNIT_RE.match(unit)
        if match:
            by_prefix.setdefault(match["prefix"], []).append(int(match["index"]))
    pairs = {}
    for name in job_names:
        match = _JOB_SHARD_RE.match(name)
        if not match:
            continue
        prefix = _UNIT_PREFIX[match["layer"]]
        indexes = sorted(set(by_prefix.get(prefix, [])))
        k, n = int(match["k"]), int(match["n"])
        if len(indexes) == n and 1 <= k <= n:
            pairs[name] = f"{prefix}-{indexes[k - 1]}"
    return pairs


def parse_annotations(annotations: list) -> list[str]:
    verdicts = []
    for item in annotations if isinstance(annotations, list) else []:
        match = _VERDICT_RE.match(str(item.get("message") or "")) if isinstance(item, dict) else None
        if match and str(item.get("title") or "").endswith("qualification"):
            verdicts.append(match["verdict"])
    return verdicts


# ---------------------------------------------------------------------------
# Collection.
# ---------------------------------------------------------------------------
def _iso(value: str | None) -> str:
    return clean(value or "", 40)[0]


def _parse_time(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class CollectionResult:
    record: dict
    new_observations: int
    gaps: list[str]


def _repo_path(suffix: str) -> str:
    return _REPO_PREFIX + suffix


def _domain_for(workflow: str) -> str:
    return {"browser-runtime.yml": "browser", "tests.yml": "pytest"}.get(workflow, "job")


def _job_unit(name: str) -> str:
    return clean(name, MAX_FIELD_CHARS)[0]


def collect(client: ReadOnlyGitHub, store: Store, *, since: str | None, until: str | None,
            workflows: tuple[str, ...] = CASE_WORKFLOWS, branches: tuple[str, ...] = (),
            reason: str = "", now: Callable[[], str] | None = None) -> CollectionResult:
    for workflow in workflows:
        if workflow not in ALLOWED_WORKFLOWS:
            raise BoundaryRefusal(f"workflow {workflow!r} is not a core-repository qualification workflow")
    now = now or (lambda: datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    started = time.monotonic()
    collection_id = f"c-{now()}"
    gaps: list[str] = []
    window = {"since": since, "until": until, "anchor": None}
    new_total = 0
    examined = skipped_final = 0
    stop: str | None = None

    try:
        if since is None:
            latest = client.get_json(_repo_path("/releases/latest"), kind="release")
            window["since"] = _iso(latest.get("published_at"))
            window["anchor"] = clean(latest.get("tag_name"), 40)[0]
        if window["until"] is None:
            window["until"] = now()
        created = f"{window['since']}..{window['until']}"
        for workflow in workflows:
            runs: list[dict] = []
            scopes = branches or (None,)
            for branch in scopes:
                page, fetched, total = 1, 0, None
                while True:
                    params = {"per_page": 100, "page": page, "created": created, "exclude_pull_requests": "true"}
                    if branch:
                        params["branch"] = branch
                    listing = client.get_json(_repo_path(f"/actions/workflows/{workflow}/runs"), params, kind="runs")
                    batch = listing.get("workflow_runs") or []
                    total = int(listing.get("total_count") or 0)
                    runs.extend(batch)
                    fetched += len(batch)
                    if fetched >= total or not batch:
                        break
                    if page >= client.limits.max_pages:
                        gaps.append(f"{workflow}{' ' + branch if branch else ''}: pagination stopped at "
                                    f"{fetched} of {total} runs (max_pages={client.limits.max_pages})")
                        break
                    page += 1
            for run in runs:
                latest_attempt = int(run.get("run_attempt") or 1)
                for attempt in range(1, latest_attempt + 1):
                    key = run_key(int(run["id"]), attempt)
                    known = store.runs.get(key)
                    if known and known["state"] in FINAL_RUN_STATES:
                        skipped_final += 1
                        continue
                    if examined >= client.limits.max_runs:
                        raise LimitReached(f"run limit {client.limits.max_runs} reached")
                    examined += 1
                    added, run_gaps = _collect_attempt(client, store, workflow, run, attempt, latest_attempt,
                                                       collection_id)
                    new_total += added
                    gaps.extend(run_gaps)
    except LimitReached as exc:
        stop = str(exc)
        gaps.append(f"collection stopped early: {stop}; later runs were not examined")
    except TransportError as exc:
        stop = str(exc)
        gaps.append(f"collection stopped early: {stop}; later runs were not examined")

    record = {
        "schema_version": SCHEMA_VERSION,
        "collection_id": collection_id,
        "collected_at": now(),
        "repository": REPOSITORY,
        "window": window,
        "workflows": list(workflows),
        "branches": list(branches) or "all",
        "reason": clean(reason, MAX_FIELD_CHARS)[0],
        "complete": stop is None and not gaps,
        "stopped": stop,
        "gaps": [clean(g, 400)[0] for g in gaps][:200],
        "run_attempts_examined": examined,
        "run_attempts_skipped_already_final": skipped_final,
        "new_observations": new_total,
        "cost": {**client.counters.as_dict(), "seconds": round(time.monotonic() - started, 1)},
        "limits": vars(client.limits),
    }
    store.save(record)
    return CollectionResult(record, new_total, gaps)


def _collect_attempt(client: ReadOnlyGitHub, store: Store, workflow: str, run: dict, attempt: int,
                     latest_attempt: int, collection_id: str) -> tuple[int, list[str]]:
    run_id = int(run["id"])
    head_sha = str(run.get("head_sha") or "")
    if not fc.is_sha(head_sha):
        head_sha = "unknown"
    base = {
        "repository": REPOSITORY,
        "workflow": workflow,
        "run_id": run_id,
        "run_attempt": attempt,
        "head_branch": clean(run.get("head_branch"), MAX_FIELD_CHARS)[0],
        "head_sha": head_sha,
        "event": clean(run.get("event"), 40)[0],
        "run_created_at": _iso(run.get("created_at")),
    }
    row = {"run_id": run_id, "run_attempt": attempt, "workflow": workflow, "head_branch": base["head_branch"],
           "head_sha": head_sha, "event": base["event"], "created_at": base["run_created_at"],
           "status": None, "conclusion": None, "state": "pending", "gaps": [], "failed_jobs": [],
           "classifier_verdicts": [], "observations": 0, "evidence": [], "collection_id": collection_id}
    gaps: list[str] = []
    added = 0
    is_latest = attempt == latest_attempt
    status = clean(run.get("status"), 20)[0]
    conclusion = clean(run.get("conclusion"), 20)[0]
    row["status"] = status if is_latest else "completed"
    row["conclusion"] = conclusion if is_latest else None

    if is_latest and status != "completed":
        row["state"] = "pending"
        row["gaps"] = ["run not completed when collected"]
        store.runs[run_key(run_id, attempt)] = row
        return 0, []
    if is_latest and conclusion == "success":
        row["state"] = "complete"
        store.runs[run_key(run_id, attempt)] = row
        return 0, []

    try:
        jobs: list[dict] = []
        page = 1
        while True:
            listing = client.get_json(_repo_path(f"/actions/runs/{run_id}/attempts/{attempt}/jobs"),
                                      {"per_page": 100, "page": page}, kind="jobs")
            jobs.extend(listing.get("jobs") or [])
            if len(jobs) >= int(listing.get("total_count") or 0) or not listing.get("jobs"):
                break
            if page >= 5:
                gaps.append(f"run {run_id}/{attempt}: job listing stopped at {len(jobs)} of {listing.get('total_count')}")
                break
            page += 1
        if not is_latest:
            conclusions = {str(j.get("conclusion")) for j in jobs}
            row["conclusion"] = "failure" if "failure" in conclusions else ("cancelled" if "cancelled" in conclusions
                                                                            else "success")
        bad_jobs = [j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "cancelled", "startup_failure")]
        row["failed_jobs"] = [{"job_id": int(j["id"]), "name": _job_unit(j.get("name")),
                               "conclusion": clean(j.get("conclusion"), 20)[0]} for j in bad_jobs]
        if not bad_jobs:
            row["state"] = "complete"
            store.runs[run_key(run_id, attempt)] = row
            return 0, []

        domain = _domain_for(workflow)
        evidence_jobs: set[int] = set()
        if domain in ("browser", "pytest"):
            artifacts: list[dict] = []
            page = 1
            while True:
                listing = client.get_json(_repo_path(f"/actions/runs/{run_id}/artifacts"),
                                          {"per_page": 100, "page": page}, kind="artifacts")
                artifacts.extend(listing.get("artifacts") or [])
                if len(artifacts) >= int(listing.get("total_count") or 0) or not listing.get("artifacts"):
                    break
                if page >= 5:
                    gaps.append(f"run {run_id}/{attempt}: artifact listing stopped at {len(artifacts)} of "
                                f"{listing.get('total_count')}")
                    break
                page += 1
            executed = []
            for artifact in artifacts:
                match = _EXECUTED_RE.match(str(artifact.get("name") or ""))
                if match and match["domain"] == domain and int(match["attempt"]) == attempt:
                    executed.append((artifact, match))
            unit_of_job = job_unit_map([str(j.get("name") or "") for j in bad_jobs], [m["unit"] for _a, m in executed])
            units_with_failures: set[str] = set()
            shard_jobs = [j for j in bad_jobs if _JOB_SHARD_RE.match(str(j.get("name") or ""))]
            paired = all(str(j.get("name")) in unit_of_job for j in shard_jobs)
            wanted = set(unit_of_job.values()) if paired else {m["unit"] for _a, m in executed}
            for artifact, match in executed:
                if match["unit"] not in wanted:
                    continue  # a shard that passed: nothing to observe, nothing downloaded
                name = clean(artifact.get("name"), MAX_FIELD_CHARS)[0]
                if artifact.get("expired"):
                    gaps.append(f"run {run_id}/{attempt}: artifact {name} expired")
                    continue
                size = int(artifact.get("size_in_bytes") or 0)
                if size > client.limits.max_artifact_bytes:
                    gaps.append(f"run {run_id}/{attempt}: artifact {name} is {size} bytes, over the cap")
                    continue
                data = client.request("GET", _repo_path(f"/actions/artifacts/{int(artifact['id'])}/zip"),
                                      kind="artifact", max_bytes=client.limits.max_artifact_bytes)
                failures, toolchain, problem = parse_executed_zip(domain, data, client.limits)
                if problem:
                    gaps.append(f"run {run_id}/{attempt}: artifact {name}: {problem}")
                    continue
                reference = {"kind": "executed-artifact", "artifact_id": int(artifact["id"]), "name": name}
                row["evidence"].append(reference)
                if failures:
                    units_with_failures.add(match["unit"])
                for failure in failures:
                    added += _add(store, base, failure, reference, toolchain, collection_id, unit=match["unit"])
            # A failed job is covered only by its OWN result artifact, and only if that artifact shows a
            # failing case. Anything else (static checks, inventory, security, a crash before results)
            # falls back to that job's log.
            evidence_jobs = {int(j["id"]) for j in bad_jobs
                             if unit_of_job.get(str(j.get("name") or "")) in units_with_failures}
        # Fallback: a failed job whose case evidence is not in a parsed result artifact.
        for job in bad_jobs:
            job_id = int(job["id"])
            name = _job_unit(job.get("name"))
            if job.get("conclusion") == "failure":
                try:
                    notes = client.get_json(_repo_path(f"/check-runs/{job_id}/annotations"),
                                            {"per_page": 50}, kind="annotations")
                    row["classifier_verdicts"].extend({"job": name, "verdict": v} for v in parse_annotations(notes))
                except TransportError as exc:
                    gaps.append(f"run {run_id}/{attempt}: annotations for job {job_id}: {exc}")
            if job.get("conclusion") != "failure":
                # Cancelled / timed out / startup failure: incomplete execution, never a test failure.
                # Recorded even when the job's own result artifact also showed failing cases.
                reference = {"kind": "job-conclusion", "job_id": job_id, "name": name}
                failure = Failure("job", f"job:{workflow}:{name}", f"job {job.get('conclusion')}")
                added += _add(store, base, failure, reference, {}, collection_id, unit=name, incomplete=True)
                continue
            if job_id in evidence_jobs:
                continue
            try:
                body = client.request("GET", _repo_path(f"/actions/jobs/{job_id}/logs"), kind="log",
                                      max_bytes=client.limits.max_log_bytes)
            except TransportError as exc:
                gaps.append(f"run {run_id}/{attempt}: log for job {job_id} unavailable ({exc})")
                continue
            except LimitReached as exc:
                if "exceeds" not in str(exc):
                    raise
                gaps.append(f"run {run_id}/{attempt}: log for job {job_id} {exc}")
                continue
            reference = {"kind": "job-log", "job_id": job_id, "name": name}
            row["evidence"].append(reference)
            failures = parse_job_log(body.decode("utf-8", errors="replace"))
            if not failures:
                failures = [Failure("job", f"job:{workflow}:{name}", "job failed; no test case identified in its log")]
                gaps.append(f"run {run_id}/{attempt}: job {name} failed without an identifiable test case")
            for failure in failures:
                added += _add(store, base, failure, reference, {}, collection_id, unit=name)
    except TransportError as exc:
        gaps.append(f"run {run_id}/{attempt}: {exc}")
        row["state"] = "partial"
        row["gaps"] = [clean(g, 400)[0] for g in gaps]
        store.runs[run_key(run_id, attempt)] = row
        return added, gaps

    row["observations"] = sum(1 for o in store.observations.values()
                              if o["run_id"] == run_id and o["run_attempt"] == attempt)
    row["gaps"] = [clean(g, 400)[0] for g in gaps]
    if not gaps:
        row["state"] = "complete"
    elif all(any(marker in g for marker in FINAL_GAP_MARKERS) for g in gaps):
        row["state"] = "unavailable"  # final: the missing evidence cannot arrive later
    else:
        row["state"] = "partial"      # revisited by the next collection
    store.runs[run_key(run_id, attempt)] = row
    return added, gaps


def _add(store: Store, base: dict, failure: Failure, reference: dict, toolchain: dict, collection_id: str,
         *, unit: str, incomplete: bool = False) -> int:
    case_id, case_truncated = clean(failure.case_id, MAX_CASE_CHARS)
    case_full = redact(strip_controls(failure.case_id))
    signature = signature_record(failure.signature)
    row = {
        **base,
        "key": observation_key(base["run_id"], base["run_attempt"], case_full, signature["signature_id"]),
        "domain": failure.domain,
        "case_id": case_id,
        "case_digest": digest(case_full),
        "case_truncated": case_truncated,
        "location": clean(failure.location, MAX_FIELD_CHARS)[0],
        **signature,
        "unit": clean(unit, MAX_FIELD_CHARS)[0],
        "evidence": reference,
        "toolchain": toolchain,
        "incomplete_execution": incomplete,
        "collection_id": collection_id,
    }
    return 1 if store.add_observation(row) else 0


# ---------------------------------------------------------------------------
# Reviewed dispositions.
# ---------------------------------------------------------------------------
STATUSES = ("unresolved", "established-test-defect", "established-product-defect", "valid-test", "corrected",
            "obsolete", "deferred-nonblocking")
OPEN_STATUSES = {"unresolved", "established-test-defect", "established-product-defect", "deferred-nonblocking"}
KINDS = ("intermittent", "deterministic", "compatibility", "infrastructure", "unknown")
_FAMILY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FAMILY_KEYS = {"id", "title", "status", "kind", "domain", "members", "design", "cause", "materiality", "rationale",
                "evidence", "correction", "closure", "residual", "related", "history"}


def validate_families(document: dict) -> list[str]:
    problems: list[str] = []
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
        return ["families.json: schema_version must be 1"]
    seen_ids: set[str] = set()
    seen_members: dict[tuple, str] = {}
    for index, family in enumerate(document.get("families") or []):
        where = f"families[{index}]"
        if not isinstance(family, dict):
            problems.append(f"{where}: not an object")
            continue
        fid = family.get("id")
        where = f"family {fid!r}"
        unknown = set(family) - _FAMILY_KEYS
        if unknown:
            problems.append(f"{where}: unknown keys {sorted(unknown)}")
        if not isinstance(fid, str) or not _FAMILY_ID_RE.match(fid):
            problems.append(f"{where}: id must match {_FAMILY_ID_RE.pattern}")
        elif fid in seen_ids:
            problems.append(f"{where}: duplicate id")
        seen_ids.add(fid)
        status = family.get("status")
        if status not in STATUSES:
            problems.append(f"{where}: status must be one of {STATUSES}")
        if family.get("kind") not in KINDS:
            problems.append(f"{where}: kind must be one of {KINDS}")
        if family.get("domain") not in ("browser", "pytest", "job", "infrastructure"):
            problems.append(f"{where}: domain must be browser, pytest, job or infrastructure")
        for text_key in ("title", "rationale"):
            if not isinstance(family.get(text_key), str) or not family[text_key].strip():
                problems.append(f"{where}: {text_key} is required")
        members = family.get("members")
        if not isinstance(members, list) or not members:
            problems.append(f"{where}: members must list at least one case")
            members = []
        for member in members:
            if isinstance(member, dict) and set(member) <= {"spec", "note"} and isinstance(member.get("spec"), str) \
                    and re.match(r"^[A-Za-z0-9_./-]{1,200}\.spec\.[cm]?[jt]s$", member["spec"]):
                pair = ("spec", member["spec"])  # a whole spec file: cases named by file in a carried record
                if pair in seen_members and status != "obsolete":
                    problems.append(f"{where}: spec {member['spec']!r} already belongs to {seen_members[pair]!r}")
                seen_members[pair] = fid
                continue
            if not isinstance(member, dict) or not isinstance(member.get("case_id"), str) or not member["case_id"]:
                problems.append(f"{where}: every member needs a case_id (or a spec file)")
                continue
            signature_id = member.get("signature_id", "*")
            if signature_id != "*" and not re.match(r"^sha256:[0-9a-f]{64}$", str(signature_id)):
                problems.append(f"{where}: member signature_id must be sha256:<64 hex> or '*'")
            pair = (member["case_id"], signature_id)
            if pair in seen_members and status != "obsolete":
                problems.append(f"{where}: member {member['case_id']!r} already belongs to {seen_members[pair]!r}")
            seen_members[pair] = fid
        evidence = family.get("evidence")
        if not isinstance(evidence, list) or not evidence or not all(isinstance(e, str) and e.strip() for e in evidence):
            problems.append(f"{where}: evidence must list at least one reference")
        cause = family.get("cause")
        if not isinstance(cause, dict) or cause.get("confidence") not in ("established", "high", "medium", "low", "unknown"):
            problems.append(f"{where}: cause needs classification and confidence (established/high/medium/low/unknown)")
        history = family.get("history")
        if not isinstance(history, list) or not history:
            problems.append(f"{where}: history must record at least the current disposition")
        else:
            for entry in history:
                if not (isinstance(entry, dict) and _DATE_RE.match(str(entry.get("date"))) and entry.get("status") in STATUSES
                        and isinstance(entry.get("note"), str) and entry["note"].strip()):
                    problems.append(f"{where}: every history entry needs date YYYY-MM-DD, status and note")
                    break
            else:
                if history[-1]["status"] != status:
                    problems.append(f"{where}: the last history entry must record the current status")
        if status == "corrected":
            correction = family.get("correction")
            if not (isinstance(correction, dict) and fc.is_sha(str(correction.get("commit")))
                    and str(correction.get("description") or "").strip()):
                problems.append(f"{where}: corrected requires correction.commit (40-hex) and description")
            closure = family.get("closure")
            if not (isinstance(closure, dict) and closure.get("qualification_runs")
                    and str(closure.get("rationale") or "").strip()):
                problems.append(f"{where}: corrected requires closure.qualification_runs and closure.rationale")
        closed_at = (family.get("closure") or {}).get("closed_at") if isinstance(family.get("closure"), dict) else None
        if closed_at is not None:
            try:
                _parse_time(str(closed_at))
            except ValueError:
                problems.append(f"{where}: closure.closed_at must be an ISO-8601 time")
        if status in ("valid-test", "obsolete", "deferred-nonblocking"):
            closure = family.get("closure")
            if not (isinstance(closure, dict) and str(closure.get("rationale") or "").strip()):
                problems.append(f"{where}: {status} requires closure.rationale")
    return problems


def match_family(families: list[dict], observation: dict) -> dict | None:
    """Exact (case, signature) first, then a case with any signature. A spec-file member never claims an
    observation (a family is never inferred from a file name); see ``candidate_families``."""
    exact = wildcard = None
    for family in families:
        for member in family.get("members", []):
            if "spec" in member:
                continue
            if member.get("case_id") != observation["case_id"]:
                continue
            signature_id = member.get("signature_id", "*")
            if signature_id == observation["signature_id"]:
                exact = exact or family
            elif signature_id == "*":
                wildcard = wildcard or family
    return exact or wildcard


# ---------------------------------------------------------------------------
# Reporting.
# ---------------------------------------------------------------------------
def candidate_families(families: list[dict], case_id: str) -> list[str]:
    """Families that name this case's spec file in a carried record: a lead for review, not membership."""
    return sorted(f["id"] for f in families for m in f.get("members", [])
                  if "spec" in m and case_id.startswith(m["spec"] + fc.CASE_SEPARATOR))


def summarize(store: Store) -> dict:
    families = store.families().get("families", [])
    latest_collection = store.collections[-1]["collection_id"] if store.collections else None
    groups: dict[tuple, dict] = {}
    by_family: dict[str, dict] = {}
    for observation in store.observations.values():
        if observation.get("incomplete_execution"):
            continue
        family = match_family(families, observation)
        bucket_key = ("family", family["id"]) if family else ("case", observation["case_id"], observation["signature_id"])
        bucket = groups.setdefault(bucket_key, {"observations": []})
        bucket["observations"].append(observation)
        if family:
            by_family[family["id"]] = family

    def describe(bucket: dict) -> dict:
        obs = sorted(bucket["observations"], key=lambda o: (o["run_created_at"], o["run_id"], o["run_attempt"]))
        executions = sorted({(o["run_id"], o["run_attempt"]) for o in obs})
        branches = sorted({o["head_branch"] for o in obs})
        return {
            "independent_executions": len(executions),
            "distinct_commits": len({o["head_sha"] for o in obs}),
            "branches": branches,
            "first": obs[0]["run_created_at"],
            "latest": obs[-1]["run_created_at"],
            "cases": sorted({o["case_id"] for o in obs}),
            "signatures": sorted({o["signature_id"] for o in obs}),
            "sample_signature": obs[-1]["signature"],
            "runs": [f"{run}/{attempt}" for run, attempt in executions][-12:],
            "new": any(o["collection_id"] == latest_collection for o in obs),
            "toolchains": sorted({json.dumps(o.get("toolchain") or {}, sort_keys=True) for o in obs}),
        }

    summary = {"families": [], "recurring": [], "single": [], "branch_specific": [], "incomplete": [], "collections": []}
    for key, bucket in groups.items():
        entry = describe(bucket)
        if key[0] == "family":
            family = by_family[key[1]]
            entry.update({"family": family["id"], "status": family["status"], "kind": family["kind"],
                          "title": family["title"]})
            entry["observed_after_closure"] = _after_closure(family, entry["latest"])
            summary["families"].append(entry)
            continue
        entry.update({"case_id": key[1], "signature_id": key[2],
                      "candidate_families": candidate_families(families, key[1])})
        non_release = [b for b in entry["branches"] if not RELEASE_BRANCH_RE.match(b)]
        if entry["independent_executions"] >= 2 and len(entry["branches"]) == 1 and non_release:
            summary["branch_specific"].append(entry)
        elif entry["independent_executions"] >= 2:
            summary["recurring"].append(entry)
        else:
            summary["single"].append(entry)
    for family in families:  # reviewed families with no observation in the ledger stay visible
        if family["id"] not in by_family:
            summary["families"].append({"family": family["id"], "status": family["status"], "kind": family["kind"],
                                        "title": family["title"], "independent_executions": 0, "branches": [],
                                        "first": None, "latest": None, "runs": [], "new": False,
                                        "observed_after_closure": False})
    for run in store.runs.values():
        if run["state"] != "complete":
            summary["incomplete"].append({"run": run_key(run["run_id"], run["run_attempt"]), "workflow": run["workflow"],
                                          "branch": run["head_branch"], "state": run["state"], "gaps": run["gaps"][:5]})
    for observation in store.observations.values():
        if observation.get("incomplete_execution"):
            summary["incomplete"].append({"run": run_key(observation["run_id"], observation["run_attempt"]),
                                          "workflow": observation["workflow"], "branch": observation["head_branch"],
                                          "state": "job not completed", "gaps": [observation["signature"]]})
    summary["collections"] = [{k: c.get(k) for k in ("collection_id", "window", "complete", "stopped", "reason",
                                                      "run_attempts_examined", "run_attempts_skipped_already_final",
                                                      "new_observations", "cost")} for c in store.collections[-5:]]
    order = lambda e: (-e["independent_executions"], e.get("latest") or "")  # noqa: E731
    for name in ("recurring", "single", "branch_specific"):
        summary[name].sort(key=order)
    summary["families"].sort(key=lambda e: (e["status"] not in OPEN_STATUSES, -e["independent_executions"], e["family"]))
    return summary


def _after_closure(family: dict, latest: str | None) -> bool:
    """A resolved family observed after it was closed: by closure.closed_at when recorded, else by date."""
    if family["status"] in OPEN_STATUSES or not latest:
        return False
    closed_at = (family.get("closure") or {}).get("closed_at")
    if closed_at:
        return _parse_time(latest) > _parse_time(closed_at)
    return latest[:10] > family["history"][-1]["date"]


def render_markdown(summary: dict) -> str:
    out = ["# Qualification failure ledger report", "",
           "All quoted values are untrusted CI data, rendered inert. Counts are independent full-suite executions "
           "(run/attempt); classifier isolated runs are not counted. Nothing here is a verdict: automatic grouping "
           "surfaces candidates, it does not establish cause or test soundness.", ""]
    out += ["## Collections (latest 5)", ""]
    for c in summary["collections"]:
        window = c.get("window") or {}
        out.append(f"- {inert(c['collection_id'], 60)} window {inert(window.get('since'), 40)}..{inert(window.get('until'), 40)}"
                   f" complete={c['complete']} examined={c['run_attempts_examined']} "
                   f"skipped-final={c['run_attempts_skipped_already_final']} new={c['new_observations']} "
                   f"cost={inert(json.dumps(c['cost'], sort_keys=True), 300)}"
                   + (f" stopped={inert(c['stopped'])}" if c.get("stopped") else ""))
    out += ["", "## Reviewed families", "", "| family | status | kind | executions | branches | latest | new | after closure |",
            "|---|---|---|---|---|---|---|---|"]
    for e in summary["families"]:
        out.append(f"| {inert(e['family'], 80)} | {inert(e['status'], 40)} | {inert(e['kind'], 40)} | {e['independent_executions']} | "
                   f"{inert(', '.join(e['branches']), 160)} | {inert(e['latest'], 30)} | {'yes' if e['new'] else ''} | "
                   f"{'**OBSERVED AFTER CLOSURE**' if e['observed_after_closure'] else ''} |")
    for title, name in (("Unassigned recurring (≥2 independent executions)", "recurring"),
                        ("Branch-specific (all executions on one non-release branch; compatibility candidates)", "branch_specific"),
                        ("Single observations", "single")):
        out += ["", f"## {title}", "", "| case | executions | commits | branches | latest | new | runs | signature |",
                "|---|---|---|---|---|---|---|---|"]
        for e in summary[name]:
            lead = f" (candidate: {inert(', '.join(e['candidate_families']), 120)})" if e.get("candidate_families") else ""
            out.append(f"| {inert(e['case_id'], 160)}{lead} | {e['independent_executions']} | {e['distinct_commits']} | "
                       f"{inert(', '.join(e['branches']), 160)} | {inert(e['latest'], 30)} | {'yes' if e['new'] else ''} | "
                       f"{inert(' '.join(e['runs'][-4:]), 120)} | {inert(e['sample_signature'], 200)} |")
    out += ["", "## Incomplete or unavailable evidence", ""]
    for e in summary["incomplete"]:
        out.append(f"- run {inert(e['run'], 40)} {inert(e['workflow'], 40)} {inert(e['branch'], 80)}: {e['state']}"
                   f" — {inert('; '.join(e['gaps']), 300)}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="failure_ledger.py", description=__doc__.split("\n")[0])
    parser.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER_DIR))
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("collect", help="bounded read-only incremental collection")
    c.add_argument("--since", help="ISO-8601 UTC start; default: the latest published release's publication time")
    c.add_argument("--until", help="ISO-8601 UTC end; default: now")
    c.add_argument("--workflow", action="append", choices=ALLOWED_WORKFLOWS,
                   help=f"repeatable; default {', '.join(CASE_WORKFLOWS)}")
    c.add_argument("--branch", action="append", help="repeatable; default all branches")
    c.add_argument("--reason", default="", help="why this window (recorded with the collection)")
    for name, default in vars(Limits()).items():
        c.add_argument("--" + name.replace("_", "-"), type=int, default=default)
    r = sub.add_parser("report", help="summarize the ledger")
    r.add_argument("--format", choices=("markdown", "json"), default="markdown")
    sub.add_parser("validate", help="validate families.json and stored records")
    return parser


def _validate_time(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = _parse_time(value)
    except ValueError:
        raise SystemExit(f"not an ISO-8601 time: {value!r}") from None
    return parsed.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None, *, opener: Opener | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Store(Path(args.ledger_dir))
    if args.command == "validate":
        problems = validate_families(store.families())
        for row in store.observations.values():
            if row.get("repository") != REPOSITORY:
                problems.append(f"observation {row.get('key')}: repository outside scope")
        for row in store.runs.values():
            if row.get("state") not in RUN_STATES:
                problems.append(f"run {row.get('run_id')}: unknown state")
        for problem in problems:
            print(problem, file=sys.stderr)
        print(f"validate: {len(problems)} problem(s); {len(store.families().get('families', []))} families, "
              f"{len(store.observations)} observations, {len(store.runs)} run attempts")
        return 1 if problems else 0
    if args.command == "report":
        summary = summarize(store)
        print(json.dumps(summary, indent=2, sort_keys=True) if args.format == "json" else render_markdown(summary), end="")
        return 0
    limits = Limits(**{name: getattr(args, name) for name in vars(Limits())})
    client = ReadOnlyGitHub(opener=opener, limits=limits)
    result = collect(client, store, since=_validate_time(args.since), until=_validate_time(args.until),
                     workflows=tuple(args.workflow or CASE_WORKFLOWS), branches=tuple(args.branch or ()),
                     reason=args.reason)
    record = result.record
    print(json.dumps({k: record[k] for k in ("collection_id", "window", "complete", "stopped", "run_attempts_examined",
                                             "run_attempts_skipped_already_final", "new_observations", "cost")},
                     sort_keys=True))
    for gap in result.gaps[:50]:
        print(f"gap: {gap}", file=sys.stderr)
    return 0 if record["complete"] else 3


if __name__ == "__main__":
    sys.exit(main())
