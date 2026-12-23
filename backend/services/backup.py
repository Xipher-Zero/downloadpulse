"""
DownloadPulse backups: the ONE owner of restore points.

A restore point is one DownloadPulse backup -- the operator never manages its
member files. On disk it is a directory in the configured Backup Folder,
named by its identity (``YYYYmmdd_HHMMSS_<uuid32>``), holding an ownership
manifest, ``config.json``, the SQLite database and an optional avatar. Only
directories carrying that manifest are ever listed, removed, restored or
rotated, so a broad or shared backup root cannot cause unrelated data loss.

Everything that touches restore points lives here: creation (Run Backup, the
scheduler, and the mandatory pre-restore / pre-reset safety backups all use
``create_restore_point``), listing, validation, admission of a saved copy
(Add Backup), the portable single-file copy (Save Backup), removal, retention,
and the staged, journaled state swap a restore performs. Nothing is admitted,
created or swapped in before it has been validated completely.

Retention has two independent authorities: a restore point is removed when it
is older than Backup Retention OR outside the newest Maximum Retained Backups
of the one managed inventory (every kind of restore point counts). Only a
point an in-progress restore or reset holds (``holding``) is spared, and only
until that operation ends. The scheduled backup is due once Backup Interval
has elapsed since the last successful SCHEDULED backup, a durable record kept
beside the live database (never in the Backup Folder, never in a restore
point), so neither a restart nor any other kind of backup moves that clock.

Compatibility is exact: a restore point records ``schema_version`` -- the
fingerprint of its database's schema -- and is usable only while that equals
the fingerprint of the running installation's database. The one exception is
a schema named in ``_UPGRADABLE_SCHEMAS``: the canonical database bootstrap
upgrades a restore's private staged copy of it (never the restore point
itself), and that copy must then equal the running schema before anything is
swapped in.
"""
import asyncio
import collections
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from core.localization import Coded

logger = logging.getLogger("downloadpulse.backup")

_BACKUP_DIR_RE = re.compile(r"^\d{8}_\d{6}(?:_[0-9a-f]{8}|_[0-9a-f]{32})?$")
# DB_PATH is configurable, so the database member is any safe bare file name.
_DATABASE_MEMBER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")
_BACKUP_RUN_LOCK = asyncio.Lock()
_MANIFEST_NAME = ".downloadpulse-backup.json"
_MANIFEST_KIND = "downloadpulse-backup"
_CONFIG_MEMBER = "config.json"
_AVATAR_EXTENSIONS = ("png", "jpg", "gif", "webp")
_AVATAR_MEMBERS = frozenset(f"avatar.{ext}" for ext in _AVATAR_EXTENSIONS)
# Private working names inside the Backup Folder and beside live state. None
# of them can match the restore-point pattern, so inventory and retention
# never see them.
_STAGING_PREFIX = ".dp-staging-"
_PACKAGE_PREFIX = ".dp-package-"
_RESTORE_PREFIX = ".dp-restore-"
_JOURNAL_NAME = ".dp-restore-journal.json"
_DISPLACED_PREFIX = "displaced-"
# The scheduled-backup record: operational state beside the live database. It
# matches no restore-point pattern and is no member of any restore point.
_SCHEDULE_NAME = ".dp-backup-schedule.json"
_MAX_SCHEDULE_BYTES = 4096
# A failed scheduled backup is retried after this long (the shortest Backup
# Interval), never immediately and continuously.
_SCHEDULE_RETRY_SECONDS = 3600
_COPY_CHUNK = 1024 * 1024
# Schemas the canonical bootstrap (``db.database.init_db``) upgrades to the
# running one, each exactly as a pinned DownloadPulse build recorded it:
# * the v1.0.13 schema before transfer-owned file-selection intent (6b691ef7),
#   which that bootstrap extends with the intent tables and the event journal;
# * the v1.0.13 schema immediately before the event journal (8b009d04), which
#   it extends with the journal alone -- an empty journal: legacy ``events``
#   rows are kept as they are and never converted into journal history;
# * the v1.0.13 schema immediately before transfers carried an operator queue
#   promotion (52012d4d), which it extends with that one nullable column --
#   no transfer of such a backup holds one;
# * the v1.0.13 schema immediately before accounts (03123a72), which it extends
#   with the account tables and the two default accounts; the backup's own
#   configuration-file credential becomes the default Admin's at start
#   (``auth.accounts.import_legacy_credential``);
# * the v1.0.13 schema immediately before submitter demand and Integration
#   tokens (e77455d5), which it extends with both tables: every transfer it
#   holds gets one ownerless ``legacy`` demand, and it holds no token;
# * the v1.0.13 schema immediately before an account could enter its own email
#   (262a2595), which it extends with ``accounts.email_self_entered`` alone --
#   0 for every account it holds, whose emails all came from identity-provider
#   claims;
# * the v1.0.13 schema immediately before external clients (39affb81), which it
#   extends with the three external-client tables, empty, and
#   ``account_tokens.client_id`` -- each token it holds becomes its own client;
# * the v1.0.13 schema immediately before execution attempts carried the
#   sources their executor reported (4d7c8e45), which it extends with the one
#   nullable ``execution_attempts.contributors`` column -- NULL ("not
#   reported") for every attempt it holds; nothing is reconstructed;
# * the released v1.0.13 schema (34d4e8b2, unchanged on 1.0.14 until account
#   appearance), which it extends with the one ``account_appearance`` table,
#   empty: every account it holds has the native appearance;
# * the 1.0.14 schema immediately before usernames were the account's own
#   (0f2c2825), whose local credentials held them: each credential's name
#   becomes its account's username, every other human account's username is
#   its stored display name made unique, and the credentials keep only their
#   passwords (``auth.accounts._initialize_usernames``);
# * the 1.0.14 schema immediately before the installation's login appearance
#   (be62e8d2), which it extends with the one ``login_appearance`` table,
#   empty: the sign-in page is DownloadPulse Dark until an Admin publishes a
#   login theme, and no account's appearance is read to choose one;
# * the 1.0.14 schema immediately before the transfer-scoped recovery-audit
#   index (523d3c7b), which it extends with that index and its version
#   (``db.database.TRANSFER_AUDIT_INDEX_STEP``) -- no row is added, changed or
#   removed -- both as a fresh installation holds it and as an installation
#   migrated from before 1.0.12 holds it, with the four tables that migration
#   keeps (adc_aria2_owned_gids, downloadpulse_aria2_owned_gids, flexget_runs,
#   saved_searches), which the bootstrap keeps as they are;
# * the 1.0.14 schema immediately before temporary provider quota holds
#   (4180f015), which it extends with the one ``provider_quota_holds`` table,
#   empty: no hold is inferred from a restored transfer's stored errors -- the
#   next refusal states it again -- likewise both as a fresh installation and
#   as one holding those four retained tables;
# * the 1.0.14 schema immediately before an account's Easy / Advanced
#   presentation (574bef2d), which it extends with the one nullable
#   ``account_appearance.presentation_mode`` column -- NULL, Advanced, for
#   every account it holds; every theme stays as recorded -- likewise both as
#   a fresh installation and as one holding those four retained tables;
# * the 1.0.14 schema immediately before an account's interface language
#   (cf0ed370), which it extends with the one nullable
#   ``account_appearance.locale`` column -- NULL, English, for every account
#   it holds; every theme and presentation stays as recorded -- likewise both
#   as a fresh installation and as one holding those four retained tables;
# * the 1.0.14 schema immediately before the setup wizard's lifecycle
#   (40e567fd), which it extends with the ``installation_setup`` and
#   ``account_setup_rerun`` tables, empty: an installation from before the
#   wizard has finished its setup, and no Admin has a rerun -- likewise both
#   as a fresh installation and as one holding those four retained tables;
# * the released v1.0.14 schema, which 1.0.15 extends with the derived
#   original-resource search index (``db.resource_search``: its watermark
#   table and its FTS5 table, both empty until its catch-up rebuilds them
#   from the restored requests; only where the runtime has FTS5 trigram) --
#   no row of the backup is added, changed or removed -- likewise both as a
#   fresh installation and as one holding those four retained tables;
# * the released v1.0.15 schema (unchanged on 1.0.16 until browser trust),
#   which it extends with the three nullable ``account_tokens.trust_*``
#   columns -- NULL, an unsecured connection, for every browser it holds
#   (``auth.browser_trust``; a trust key is never restored, ``scrub_trust``) --
#   likewise both as a fresh installation and as one holding those four
#   retained tables. (Where the runtime lacks FTS5 trigram, v1.0.15's schema
#   is v1.0.14's, above.)
# * the released v1.0.16 schema (5cd47890, unchanged on 1.0.17 until account
#   correspondence), which it extends with the one nullable
#   ``accounts.correspondence`` column, its unique index and its fixed-value
#   trigger -- each account it holds gets a NEW correspondence of its own
#   (``auth.accounts._initialize_correspondence``): a backup from before
#   correspondence existed carries none to preserve -- likewise both as a
#   fresh installation and as one holding those four retained tables.
# * the released v1.0.17 schema (539ec9a7, unchanged on 1.0.18 until member
#   provenance), which it extends with the one nullable
#   ``transfer_requests.producer`` column -- NULL for every request it holds:
#   no provenance is inferred, so a member it holds is an ordinary link to any
#   integration's own member claim (AUDIT-1.0.18 R1-1) -- likewise both as a
#   fresh installation and as one holding those four retained tables;
# * the released v1.0.18 schema (9ce434d6, unchanged on 1.0.19 until the
#   lookup indexes), which it extends with the recorded schema step
#   ``db.database.LOOKUP_INDEX_STEP``: five indexes and the one trigger
#   that records an ended file association from then on. The upgrade itself
#   adds, changes and removes no row of the transfers -- likewise both as a
#   fresh installation and as one holding those four retained tables.
_UPGRADABLE_SCHEMAS = frozenset({
    "sha256:a4d2f83098507bdf25863ca99a69111511929143094b395d67e94da0cf94767d",
    "sha256:4877a1c666288a4fbef8d6b8fdf9c92165cf7c153a246ce3cfbf3dd2727c7078",
    "sha256:8c1f182d8be7c67c4d3b7a471c0878e8dd9304e5b9b2a704a393a7d7cbc7dc1a",
    "sha256:0d67b1b7cd78a1106f9c01b045a6db098d20acc2cd019e33d95493a37ac95134",
    "sha256:f6b9501c65aa76476e587ebc1910854c55952ab0e1021b8f82c7a2e5b596804b",
    "sha256:f8ab9e86390112da984d23b5b49e45c067004b6ef5e35139b1ecf323765b37b1",
    "sha256:353e5b5844c34ab95a18293e0028bfb5d6a26e1939187ff9077e4983b49b1b1f",
    "sha256:c12ccc8158d94390c994fd49ef8a86a4ed4d895839fcf062b8379eae58f44f0e",
    "sha256:937ed58caa1cc42c91d6e47e917e020f8025f27e7ec596aef13d4cc456e76ac6",
    "sha256:c51de6ae14c6185ac650bd1f5f02d93c88ac21b676799494e7418a8022d26239",
    "sha256:fc440366772ce843ce91851b8be5894e1c6b3aff63fb75e873fcfbfee64697a4",
    "sha256:6941fac3b88a35fdaa4d2f2f1f5436b0227c2ef99d4ef22e7567a889231e70b8",
    "sha256:3039fea1b7b3d838b4b9f2784330b1dca7e6baae025abc100e9007fc15898cae",
    "sha256:299d4d4574a6a14a1eeb6efdbc4458d1603ae3b0070c03d03ce9e5f69547f498",
    "sha256:fbee2a0491580d627ba4c8fd18c893d1e6702fcc1677bb385b7a5626b0ec3ca6",
    "sha256:50025f774b496b03d43448bc7f971a7827c0de461624c0ca171ae283cbc6ffdc",
    "sha256:3583a0011b7569c5f4d378a1e6e091ded767b602119d3f2b1e705330bb2bbf93",
    "sha256:d902d0864a8096448f0a750c40c1582c6d45c121c674456c597497bb88ce31a8",
    "sha256:1ac4feef1e70c047d148a7d74d8e44cad0ce107625f99b4118fa0de2007ca9d6",
    "sha256:fbc82a9d04158ac5807eb13ab779000e23a4160dd8273decaad17edc68277a98",
    "sha256:c4d356a4890a2596040d5bfb256c1e7275c547686aa1c1582af60ae9292ce9b4",
    "sha256:97e0b56cf3122e9c11ab01bfa56d25c125cea461f7372a19b129569e4f777f0e",
    "sha256:7951d94cbe30b63e62864e146016fb0aa731ec8498fb3df9894752517525f4ea",
    "sha256:04046f0ae73b92de2ec9ca802174ece8640e4f3fe2c69c2bfbfac9989708a02e",
    "sha256:bea9993873974cbc86681e30170dc264f6f428ff072b183eb560631baa0c23fb",
    "sha256:5436059c1479ad9c88dec31126672492ee6560463be75b80b5129c8a142cceb2",
    "sha256:2eb24136eb42903d6e640d81c2ef10904e5259d94ddb536b4b79c6199833b45b",
    "sha256:042d743e15793a71991bf1905ee2b9793d28482744f00dbf797bdcf92f26cbcf",
    "sha256:23914bfedbe1fc6c3df46c10c78c7156a9137661d1e423c2558aa6708e4a298a",
    "sha256:9bbaf0dab6b6bb7280a252c6804facd2b3bd8c2b6aeeb8d3fad2cc44b15ecdbc",
    "sha256:4e1f2fb479e7eccaa0d2d8f0ddd7aafd83b2f1e73ddad62818211b2ac5c91eeb",
})
_MAX_MANIFEST_BYTES = 64 * 1024
CONTENTS_LABEL = "DP State"

_HEADLINES = {
    "create": "Backup could not be created.",
    "add": "Backup could not be added.",
    "save": "Backup could not be saved.",
    "restore": "Backup could not be restored.",
    "remove": "Backup could not be removed.",
}
INVALID = "The selected file is not a valid DownloadPulse backup."
UNSUPPORTED = "This backup was created by an unsupported version."
MISSING = "The selected backup no longer exists."


class BackupRejected(Coded, Exception):
    """An operator-facing refusal. ``message`` is safe to show as-is.

    Its code is its facts (WS3e): ``backup.<action>``, and with a detail
    ``backup.<action>_detail`` whose ``detail`` is the detail's own code
    (``detail_code``, named where it is raised; ``error.backup.detail.*``)."""

    def __init__(self, action: str, detail: str = "", *, reason: str = "invalid", detail_code: str = ""):
        self.action = action
        self.detail = detail
        self.reason = reason
        self.message = " ".join(part for part in (_HEADLINES.get(action, "Backup failed."), detail) if part)
        # The detail as a parameter of a wrapping refusal (a failed restore).
        self.detail_said = {"$t": f"error.backup.detail.{detail_code}", "$v": {}} if detail and detail_code else None
        named = action if action in _HEADLINES else "failed"
        if detail and not detail_code:
            code, params = None, {}
        elif detail:
            code, params = f"backup.{named}_detail", {"detail": self.detail_said}
        else:
            code, params = f"backup.{named}", {}
        super().__init__(self.message, code=code, params=params)


def _invalid(action: str) -> BackupRejected:
    return BackupRejected(action, INVALID if action == "add" else "The backup is not a valid DownloadPulse backup.",
                          detail_code="invalid_file" if action == "add" else "invalid")


def _no_space() -> BackupRejected:
    return BackupRejected("add", "There is not enough free space in the Backup Folder for this backup.",
                          reason="space", detail_code="space")


def _unsupported(action: str) -> BackupRejected:
    return BackupRejected(action, UNSUPPORTED, reason="unsupported", detail_code="unsupported")


NO_USABLE_ADMIN = ("It holds no enabled Admin account that could sign in with its authentication settings, "
                   "so restoring it would lock DownloadPulse.")


def _check_usable_admin(database: Path, config: Path, action: str) -> None:
    """A restore replaces every account and authentication setting with the
    backup's, and must not leave an installation no Admin can sign in to --
    including the Admin performing the restore, whose sessions end with it."""
    from auth.accounts import restored_state_has_usable_admin

    try:
        document = json.loads(config.read_text(encoding="utf-8"))
        with closing(_open_frozen(database)) as conn:
            usable = restored_state_has_usable_admin(conn, document)
    except (OSError, ValueError, sqlite3.Error):
        raise _invalid(action) from None
    if not usable:
        raise BackupRejected(action, NO_USABLE_ADMIN, reason="no_usable_admin", detail_code="no_usable_admin")


@dataclass(frozen=True)
class RestorePoint:
    id: str
    path: Path
    size_bytes: int

    @property
    def created_at(self) -> str:
        stamp = datetime.strptime(self.id[:15], "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
        return stamp.isoformat()

    def public(self) -> dict:
        return {"id": self.id, "created_at": self.created_at, "size_bytes": self.size_bytes,
                "contents": CONTENTS_LABEL}


def _chmod_private(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def scrub_trust(conn: sqlite3.Connection) -> None:
    """No connected browser's trust key in any copy of the database
    (AUDIT-1.0.16 AC-01 P1): every backup is readable by anyone the
    installation lets manage backups -- on the desktop application, any
    account on the computer -- so the key that secures a browser's connection
    never enters one, not even wrapped (B2: the wrapping key itself is never in
    a backup), and none in a restored copy is ever believed. Its epoch stays: a
    connection restored from a backup is still a SECURED one whose key
    DownloadPulse no longer holds (``browser_trust.TrustUnavailable``), refused
    everything sensitive until its person secures it again in the extension --
    never an unsecured one."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(account_tokens)")}
    if "trust_key" in columns:
        conn.execute("UPDATE account_tokens SET trust_key=NULL WHERE trust_key IS NOT NULL")
        conn.commit()


def _sqlite_backup(source: Path, destination: Path) -> None:
    """The live database copied to ``destination`` without any browser trust:
    copied first into a private scratch file beside the live database (the
    data root, never the Backup Folder, whose permissions an Admin chooses),
    scrubbed there with ``secure_delete`` so the old values are overwritten,
    then written to ``destination`` by ``VACUUM INTO``, which builds a fresh
    file from live rows only (AUDIT-1.0.16 AC-01 P1)."""
    scratch = source.parent / f".backup-scrub-{uuid.uuid4().hex}"
    try:
        with closing(_open_live(source)) as src:
            with closing(sqlite3.connect(str(scratch), timeout=30)) as private:
                _chmod_private(scratch, 0o600)
                src.backup(private)
                private.execute("PRAGMA secure_delete=ON")
                scrub_trust(private)
                private.execute("PRAGMA journal_mode=DELETE")
                private.execute("VACUUM INTO ?", (str(destination),))
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{scratch}{suffix}").unlink(missing_ok=True)
    with closing(sqlite3.connect(str(destination), timeout=30)) as dst:
        # A backup's database is one self-contained file: in rollback
        # journal mode an ordinary read of it creates no sidecar. The live
        # schema owner (init_db) returns a restored copy to WAL at start.
        dst.execute("PRAGMA journal_mode=DELETE")
    _chmod_private(destination, 0o600)


def _cfg():
    try:
        from core.config import get_settings
        return get_settings()
    except Exception as exc:
        logger.warning("backup: could not read config: %s", exc)
        return None


def _folder() -> Path:
    from db.database import DB_PATH
    cfg = _cfg()
    default = DB_PATH.parent / "backups"     # AppSettings.backup_folder's default
    return Path(getattr(cfg, "backup_folder", default) or default)


# ── schema identity ─────────────────────────────────────────────────────────

def _fingerprint(conn: sqlite3.Connection) -> str:
    """Schema identity: every (table, column) pair plus the DownloadPulse schema
    markers, so two databases match only when the running installation would
    start on either without any migration."""
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    pairs = []
    for table in tables:
        quoted = table.replace('"', '""')
        pairs.extend(f"{table}.{row[1]}" for row in conn.execute(f'PRAGMA table_info("{quoted}")'))
    markers = sorted(str(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")) \
        if "schema_migrations" in tables else []
    identity = "\n".join(sorted(pairs)) + "\n--markers--\n" + "\n".join(markers)
    return "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _open_frozen(path: Path) -> sqlite3.Connection:
    """Read a quiescent database file without creating any sidecar beside it."""
    return sqlite3.connect(f"file:{quote(str(path))}?immutable=1", uri=True)


def _open_live(path: Path) -> sqlite3.Connection:
    """Open the live database only if it exists: a path it is missing from
    (displaced by an unresolved restore) is never recreated empty."""
    return sqlite3.connect(f"file:{quote(str(path))}?mode=rw", uri=True, timeout=30)


def _defined_objects(conn: sqlite3.Connection) -> list[tuple]:
    """The schema objects the fingerprint does not name -- every explicitly
    defined index, trigger and view, exactly as SQLite holds them. Tables and
    their own constraints are left to the fingerprint: a table an upgrade
    altered legitimately keeps a different definition text."""
    return sorted(conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE type IN ('index', 'trigger', 'view') AND sql IS NOT NULL"))


def _check_defined_objects(staged: Path, action: str) -> None:
    """A staged database restores only with exactly the running database's
    indexes, triggers and views: one it does not create (or lacks) would
    change how the restored state behaves although its fingerprint matches."""
    from db.database import DB_PATH

    try:
        with closing(_open_frozen(staged)) as restored, closing(_open_live(DB_PATH)) as live:
            live.execute("PRAGMA query_only=1")
            same = _defined_objects(restored) == _defined_objects(live)
    except sqlite3.Error:
        raise _invalid(action) from None
    if not same:
        raise _invalid(action)


def schema_version(db_path: Path) -> str:
    """The exact schema identity of a live (possibly WAL) database."""
    with closing(_open_live(db_path)) as conn:
        conn.execute("PRAGMA query_only=1")
        return _fingerprint(conn)


async def journal_backup(event_type: str, message: str, point_id: str, detail: str | None = None) -> bool:
    """A backup operation that has already succeeded, recorded after the fact
    through the journal's standalone path (a restore point is files, not a
    database transition). The event is not inside the restore point it names."""
    from db.event_journal import JournalEvent, record_now

    return await record_now(JournalEvent("administration", event_type, "info", message, "backup",
                                         subject_id=point_id, detail=detail))


# ── validation ──────────────────────────────────────────────────────────────

def _read_manifest(directory: Path, action: str) -> dict:
    path = directory / _MANIFEST_NAME
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _invalid(action) from None
    if not isinstance(payload, dict) or payload.get("kind") != _MANIFEST_KIND:
        raise _invalid(action)
    return payload


def _manifest_facts(manifest: dict, action: str) -> dict:
    """The one reading of a manifest: its identity, its database member and
    the schema identity it records (``None`` when it records none).

    Manifests written before restore points carried ``database`` and
    ``schema_version`` (earlier v1.0.13 backups) are read by what the restore
    point itself holds: the database is its one member that is neither the
    configuration nor an avatar, and compatibility is decided from that
    database's own schema, exactly as for any restore point."""
    if not isinstance(manifest.get("timestamp"), str) or not _BACKUP_DIR_RE.fullmatch(manifest["timestamp"]):
        raise _invalid(action)
    recorded = manifest.get("schema_version")
    if recorded is not None and (not isinstance(recorded, str) or not recorded):
        raise _invalid(action)
    database = manifest.get("database")
    if database is None:
        files = manifest.get("files")
        if not isinstance(files, list):
            raise _invalid(action)
        candidates = [name for name in files if name not in {_CONFIG_MEMBER, *_AVATAR_MEMBERS}]
        database = candidates[0] if len(candidates) == 1 else None
    if (not isinstance(database, str) or not _DATABASE_MEMBER_RE.fullmatch(database)
            or database == _CONFIG_MEMBER or database in _AVATAR_MEMBERS):
        raise _invalid(action)
    return {**manifest, "database": database, "schema_version": recorded}


def _allowed_members(manifest: dict) -> frozenset[str]:
    """The member names a (read) manifest can legitimately own."""
    return frozenset({_MANIFEST_NAME, _CONFIG_MEMBER, manifest["database"], *_AVATAR_MEMBERS})


def _check_database(path: Path, recorded: str | None, live: str, action: str, *, upgradable: bool = False) -> None:
    try:
        with closing(_open_frozen(path)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise _invalid(action)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"schema_migrations", "torrents"} <= tables:
                raise _invalid(action)
            if conn.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone() is None:
                raise _invalid(action)
            actual = _fingerprint(conn)
    except sqlite3.Error:
        raise _invalid(action) from None
    if recorded is not None and actual != recorded:
        raise _invalid(action)
    if actual != live and not (upgradable and actual in _UPGRADABLE_SCHEMAS):
        raise _unsupported(action)


def _check_config(path: Path, action: str) -> None:
    from core.config import LegacySettingsDocument, validate_settings_document

    try:
        validate_settings_document(json.loads(path.read_text(encoding="utf-8")))
    except LegacySettingsDocument:
        raise _unsupported(action) from None
    except Exception:
        raise _invalid(action) from None


def _validate_directory(directory: Path, live_schema: str, action: str) -> dict:
    """Validate one complete restore point; returns its manifest."""
    manifest = _manifest_facts(_read_manifest(directory, action), action)
    allowed = _allowed_members(manifest)
    names = set()
    for entry in directory.iterdir():
        if entry.is_symlink() or not entry.is_file():
            raise _invalid(action)
        names.add(entry.name)
    database = manifest["database"]
    if not names <= allowed or not {_MANIFEST_NAME, _CONFIG_MEMBER, database} <= names:
        raise _invalid(action)
    if len(names & _AVATAR_MEMBERS) > 1:
        raise _invalid(action)
    if sorted(manifest.get("files") or []) != sorted(names - {_MANIFEST_NAME}):
        raise _invalid(action)
    if manifest.get("errors"):
        raise _invalid(action)
    # A restore point may hold an upgradable schema; restoring it upgrades only
    # the staged copy (``stage_restore``), which must then match exactly.
    _check_database(directory / database, manifest["schema_version"], live_schema, action, upgradable=True)
    _check_config(directory / _CONFIG_MEMBER, action)
    return manifest


# ── inventory ───────────────────────────────────────────────────────────────

def _managed_backup_dir(path: Path) -> bool:
    """Return True only for directories explicitly owned by this backup service."""
    if path.is_symlink() or not path.is_dir() or not _BACKUP_DIR_RE.fullmatch(path.name):
        return False
    manifest = path / _MANIFEST_NAME
    if not manifest.is_file():
        return False
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("kind") == _MANIFEST_KIND


def _restore_point(path: Path) -> RestorePoint:
    size = sum(entry.stat().st_size for entry in path.iterdir() if entry.is_file())
    return RestorePoint(path.name, path, size)


def list_restore_points() -> list[RestorePoint]:
    """Every DownloadPulse restore point in the Backup Folder, newest first."""
    folder = _folder()
    if not folder.is_dir():
        return []
    points = []
    for entry in sorted(folder.iterdir(), key=lambda item: item.name, reverse=True):
        if not _managed_backup_dir(entry):
            continue
        try:
            points.append(_restore_point(entry))
        except OSError as exc:
            logger.debug("Backup listing skipped %s: %s", entry.name, exc)
    return points


def restore_point(point_id: str, action: str = "restore") -> RestorePoint:
    if not isinstance(point_id, str) or not _BACKUP_DIR_RE.fullmatch(point_id):
        raise BackupRejected(action, MISSING, reason="not_found", detail_code="missing")
    path = _folder() / point_id
    if not _managed_backup_dir(path):
        raise BackupRejected(action, MISSING, reason="not_found", detail_code="missing")
    return _restore_point(path)


def remove_restore_point(point_id: str) -> None:
    """Remove exactly one restore point. Retention settings are never touched."""
    point = restore_point(point_id, "remove")
    try:
        shutil.rmtree(point.path)
    except OSError as exc:
        logger.warning("Could not remove backup %s: %s", point.id, exc)
        raise BackupRejected("remove") from None
    logger.info("Backup removed: %s", point.id)


# ── creation + retention ────────────────────────────────────────────────────

def _discard_private_residue(folder: Path) -> None:
    """Remove staging left by an interrupted run (callers hold the run lock),
    and Save Backup copies whose delivery was abandoned a day ago or more."""
    stale = datetime.now(timezone.utc).timestamp() - 86400
    for entry in folder.iterdir():
        if entry.is_symlink():
            continue
        if entry.name.startswith(_STAGING_PREFIX) and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.name.startswith(_PACKAGE_PREFIX) and entry.is_file():
            try:
                if entry.stat().st_mtime < stale:
                    entry.unlink()
            except OSError:
                pass


def _prepare_folder() -> Path:
    folder = _folder()
    folder.mkdir(parents=True, exist_ok=True)
    _chmod_private(folder, 0o700)
    _discard_private_residue(folder)
    return folder


def _write_manifest(directory: Path, payload: dict) -> None:
    manifest = directory / _MANIFEST_NAME
    manifest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    _chmod_private(manifest, 0o600)


def _copy_private(source: Path, target: Path) -> None:
    shutil.copy2(source, target)
    _chmod_private(target, 0o600)


async def create_restore_point() -> RestorePoint:
    """THE creation of a restore point from current DownloadPulse state.

    Run Backup, the scheduler, and the mandatory pre-restore and pre-reset
    safety backups all come here. The restore point is assembled privately,
    validated exactly as Add Backup would validate it, and only then renamed
    into place, so an incomplete backup is never visible. Raises
    ``BackupRejected`` on any failure."""
    async with _BACKUP_RUN_LOCK:
        return await _create_locked()


def _new_point_id() -> str:
    return f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex}"


async def _create_locked(point_id: str | None = None) -> RestorePoint:
    from core.config import CONFIG_PATH, config_write_lock, get_settings, save_settings
    from db.database import DB_PATH

    try:
        folder = _prepare_folder()
    except OSError as exc:
        logger.warning("Backup folder unavailable: %s", exc)
        raise BackupRejected("create") from None
    point_id = point_id or _new_point_id()
    staging = folder / f"{_STAGING_PREFIX}{uuid.uuid4().hex}"
    try:
        staging.mkdir(mode=0o700)
        # One generation: the configuration and the database are captured
        # under the configuration write lock, which every configuration write
        # holds across its own database commit, so no such write can land
        # between the two copies. Transfers are not paused; a configuration
        # write simply waits for the copies.
        async with config_write_lock():
            if not CONFIG_PATH.exists():
                # A configuration that was never persisted is the effective one;
                # the canonical writer records it so the backup is complete.
                save_settings(get_settings())
            _copy_private(CONFIG_PATH, staging / _CONFIG_MEMBER)
            await asyncio.to_thread(_sqlite_backup, DB_PATH, staging / DB_PATH.name)
            files = [_CONFIG_MEMBER, DB_PATH.name]
            for ext in _AVATAR_EXTENSIONS:
                avatar = CONFIG_PATH.parent / f"avatar.{ext}"
                if avatar.exists():
                    _copy_private(avatar, staging / avatar.name)
                    files.append(avatar.name)
                    break
        with closing(_open_frozen(staging / DB_PATH.name)) as conn:
            recorded = _fingerprint(conn)
        _write_manifest(staging, {
            "kind": _MANIFEST_KIND, "timestamp": point_id, "schema_version": recorded,
            "database": DB_PATH.name, "files": files, "errors": [],
        })
        await asyncio.to_thread(_validate_directory, staging, recorded, "create")
        target = folder / point_id
        os.rename(staging, target)
    except BackupRejected:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        logger.warning("Backup failed: %s", type(exc).__name__)
        raise BackupRejected("create") from None
    point = _restore_point(target)
    logger.info("Backup created: %s", point.id)
    return point


async def run_backup() -> dict:
    """Run Backup: honour the enable switch, create one restore point, then
    apply retention. It never touches the scheduled-backup record.

    Creation, retention and the facts the result reports are one run-lock
    hold, so no concurrent backup's retention can remove the point before its
    own result is read; only the journal entry is written after it."""
    cfg = _cfg()
    if not cfg or not getattr(cfg, "backup_enabled", True):
        return {"skipped": True, "reason": "backup disabled"}
    async with _BACKUP_RUN_LOCK:
        point = await _create_locked()
        result = _created(point)
        removed = _retain_locked(cfg, point.path.parent)
    result["rotated"] = sum(removed)
    await _journal_created(point, removed)
    return result


def _retention_detail(removed: tuple[int, int]) -> str | None:
    if not sum(removed):
        return None
    return f"{sum(removed)} older backup(s) removed by retention ({removed[0]} by age, {removed[1]} by count)"


def _created(point: RestorePoint) -> dict:
    """A created restore point's result, read in the same run-lock hold that
    created it (callers hold the lock), before any retention pass."""
    files = sorted(entry.name for entry in point.path.iterdir() if entry.name != _MANIFEST_NAME)
    return {
        "timestamp": point.id,
        "backup_dir": str(point.path),
        "backed_up": files,
        "errors": [],
        "rotated": 0,
        "restore_point": point.public(),
    }


async def _journal_created(point: RestorePoint, removed: tuple[int, int]) -> None:
    await journal_backup("administration.backup_created", "Backup created", point.id, _retention_detail(removed))


# ── the scheduled backup ────────────────────────────────────────────────────

_schedule_retry_at = 0.0


def _schedule_path() -> Path:
    """Beside the live database: persistent application data, independent of
    the Backup Folder, outside every restore point and every restore swap."""
    from db.database import DB_PATH

    return DB_PATH.parent / _SCHEDULE_NAME


def _read_schedule() -> dict | None:
    """The durable record, or None when it is absent or cannot be trusted."""
    path = _schedule_path()
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_SCHEDULE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    last, pending = payload.get("last_scheduled"), payload.get("pending")
    if last is not None and (isinstance(last, bool) or not isinstance(last, (int, float)) or not math.isfinite(last)):
        return None
    if pending is not None and (not isinstance(pending, str) or not _BACKUP_DIR_RE.fullmatch(pending)):
        return None
    return {"last_scheduled": last, "pending": pending}


def _write_schedule(last: float | None, pending: str | None = None) -> None:
    from core.secure_files import atomic_write_json

    atomic_write_json(_schedule_path(), {"last_scheduled": last, "pending": pending})


def _effective_time(path: Path) -> float:
    """A restore point's creation or admission time: the one key age and
    count retention both order by."""
    return path.stat().st_mtime


def _last_scheduled(folder: Path, now: float) -> float | None:
    """When the last scheduled backup succeeded (None: never). Callers hold
    the run lock.

    Without a trustworthy record -- an upgrade, or a missing or damaged file --
    it is decided ONCE from the newest managed restore point and recorded, so
    an installation that already has backups does not take another at its
    first start, and later manual, imported or safety backups never move it.
    A run interrupted between its restore point and its record is settled by
    whether that very restore point exists. A record from the future (the
    clock went back) is pulled back to now: one interval later, not never."""
    record = _read_schedule()
    if record is None:
        times = [_effective_time(entry) for entry in _managed_entries(folder)]
        last = min(max(times), now) if times else None
        _write_schedule(last)
        logger.info("Scheduled backup record initialized from %s",
                    "the newest existing backup" if times else "an empty Backup Folder")
        return last
    last, pending = record["last_scheduled"], record["pending"]
    if pending is not None:
        candidate = folder / pending
        if _managed_backup_dir(candidate):
            last = _effective_time(candidate)
        _write_schedule(last)
    if last is not None and last > now:
        last = now
        _write_schedule(last)
    return last


async def run_scheduled_backup() -> RestorePoint | None:
    """The scheduler's pass: apply retention to the existing inventory, and
    create a restore point only when the scheduled backup is enabled and due.

    Due means Backup Interval has elapsed since the last successful scheduled
    backup. The record names the restore point before it is created and is
    settled once it exists, all under the run lock, so a second pass, a
    restart or a crash between the two can never take a second backup for one
    interval -- and a failed backup is never recorded as a success."""
    global _schedule_retry_at
    cfg = _cfg()
    if not cfg:
        return None
    point = None
    async with _BACKUP_RUN_LOCK:
        folder = _folder()
        now = time.time()
        if getattr(cfg, "backup_enabled", True) and now >= _schedule_retry_at:
            interval = max(1, int(getattr(cfg, "backup_interval_hours", 24))) * 3600
            try:
                last = _last_scheduled(folder, now)
                if last is None or now - last >= interval:
                    point_id = _new_point_id()
                    _write_schedule(last, point_id)
                    point = await _create_locked(point_id)
                    try:
                        _write_schedule(now)
                    except OSError as exc:
                        # The record still names this restore point: the next
                        # pass settles it as the success it was.
                        logger.warning("Scheduled backup %s created, record not yet settled: %s",
                                       point.id, type(exc).__name__)
            except (BackupRejected, OSError) as exc:
                _schedule_retry_at = now + _SCHEDULE_RETRY_SECONDS
                logger.warning("Scheduled backup failed; retrying in %d minutes: %s",
                               _SCHEDULE_RETRY_SECONDS // 60, type(exc).__name__)
        removed = _retain_locked(cfg, folder)
    if point is not None:
        await _journal_created(point, removed)
    return point


# ── retention ───────────────────────────────────────────────────────────────

# Restore points an in-progress restore or reset still needs: its source and
# its safety backup. Retention passes over them until that operation ends.
_HELD: collections.Counter = collections.Counter()


@asynccontextmanager
async def holding():
    """Hold restore points for one restore or reset. ``hold(point_id)`` keeps
    that point out of every retention pass until the operation ends, however
    it ends; retention is then reconciled, so a hold is never a permanent
    exemption. (A process that dies holds nothing: startup recovers an
    interrupted restore before the scheduler's first retention pass.)"""
    held = []

    def hold(point_id: str) -> None:
        _HELD[point_id] += 1
        held.append(point_id)

    try:
        yield hold
    finally:
        _HELD.subtract(held)
        for point_id in held:
            if _HELD[point_id] <= 0:
                del _HELD[point_id]
        await apply_retention()


async def apply_retention() -> tuple[int, int]:
    """Apply retention to the existing inventory without creating anything."""
    cfg = _cfg()
    if not cfg:
        return 0, 0
    async with _BACKUP_RUN_LOCK:
        return _retain_locked(cfg, _folder())


def _retain_locked(cfg, folder: Path) -> tuple[int, int]:
    """Callers hold the run lock. Never raises: a restore point that could not
    be removed stays listed and is retried by the next pass."""
    from db.database import DB_PATH

    if (DB_PATH.parent / _JOURNAL_NAME).exists():
        # A state swap is undecided: nothing is pruned until it is resolved.
        return 0, 0
    keep_days = max(1, int(getattr(cfg, "backup_keep_days", 7)))
    max_retained = max(1, int(getattr(cfg, "backup_max_retained", 7)))
    try:
        removed = _rotate_backups(folder, keep_days, max_retained)
    except OSError as exc:
        logger.warning("Backup retention could not read the Backup Folder: %s", type(exc).__name__)
        return 0, 0
    if sum(removed):
        logger.info("Backup retention removed %d backup(s): %d older than %d day(s), %d beyond the newest %d",
                    sum(removed), removed[0], keep_days, removed[1], max_retained)
    return removed


def _managed_entries(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [entry for entry in folder.iterdir() if _managed_backup_dir(entry)]


def _rotate_backups(backup_folder: Path, keep_days: int, max_retained: int) -> tuple[int, int]:
    """Remove managed DownloadPulse restore points older than ``keep_days`` OR
    outside the newest ``max_retained`` -- two independent authorities over
    one inventory, newest first by creation/admission time (identity breaks a
    tie). A held point is never removed; it still occupies its rank. Returns
    (removed by age, removed by count only)."""
    cutoff = time.time() - keep_days * 86400
    ranked = []
    for entry in _managed_entries(backup_folder):
        try:
            ranked.append((_effective_time(entry), entry.name, entry))
        except OSError as exc:
            logger.debug("Backup retention skipped %s: %s", entry.name, exc)
    ranked.sort(reverse=True)
    by_age = by_count = 0
    for rank, (stamp, name, entry) in enumerate(ranked):
        too_old = stamp < cutoff
        if not (too_old or rank >= max_retained) or name in _HELD:
            continue
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            logger.warning("Could not remove backup %s by retention: %s", name, exc)
            continue
        if too_old:
            by_age += 1
        else:
            by_count += 1
        logger.debug("Backup retention removed %s", name)
    return by_age, by_count


# ── the portable unit: Save Backup / Add Backup ─────────────────────────────

def package_name(point_id: str) -> str:
    return f"downloadpulse-backup-{point_id}.zip"


def package_restore_point(point_id: str) -> Path:
    """Save Backup: the selected restore point as ONE portable file.

    The package is exactly the restore point's member files, unchanged, as the
    flat members of a zip. The caller streams it and deletes it."""
    point = restore_point(point_id, "save")
    target = point.path.parent / f"{_PACKAGE_PREFIX}{uuid.uuid4().hex}.zip"
    try:
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for entry in sorted(point.path.iterdir(), key=lambda item: item.name):
                if entry.is_file() and not entry.is_symlink():
                    package.write(entry, arcname=entry.name)
        _chmod_private(target, 0o600)
    except OSError as exc:
        target.unlink(missing_ok=True)
        logger.warning("Could not package backup %s: %s", point.id, exc)
        raise BackupRejected("save") from None
    return target


def _unpack(package: Path, destination: Path) -> None:
    """Copy a package's members into ``destination`` without trusting it.

    Nothing is extracted generically: every member must be a regular file with
    a bare name the manifest can own, and each member's CRC is verified as it
    is copied. There is no size limit of its own -- whatever Save Backup
    produced must be admissible again -- so the bound is the storage it lands
    on: the declared sizes must fit the Backup Folder's free space, and no
    member may yield more bytes than it declares."""
    try:
        archive = zipfile.ZipFile(package)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise _invalid("add") from None
    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if not infos or len(infos) > 8 or len(set(names)) != len(names) or _MANIFEST_NAME not in names:
            raise _invalid("add")
        total = 0
        for info in infos:
            name = info.filename
            mode = info.external_attr >> 16
            if (not name or "/" in name or "\\" in name or name in {".", ".."} or "\x00" in name
                    or info.is_dir() or info.flag_bits & 0x1
                    or stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
                raise _invalid("add")
            total += info.file_size
        manifest_info = archive.getinfo(_MANIFEST_NAME)
        if manifest_info.file_size > _MAX_MANIFEST_BYTES:
            raise _invalid("add")
        try:
            manifest = json.loads(archive.read(manifest_info).decode("utf-8"))
        except (ValueError, zipfile.BadZipFile, OSError):
            raise _invalid("add") from None
        if not isinstance(manifest, dict) or manifest.get("kind") != _MANIFEST_KIND:
            raise _invalid("add")
        if not set(names) <= _allowed_members(_manifest_facts(manifest, "add")):
            raise _invalid("add")
        if total > shutil.disk_usage(destination.parent).free:
            raise _no_space()
        destination.mkdir(mode=0o700)
        for info in infos:
            written = 0
            try:
                with archive.open(info) as source, open(destination / info.filename, "xb") as target:
                    while True:
                        chunk = source.read(_COPY_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size:
                            raise ValueError("member larger than declared")
                        target.write(chunk)
            except (zipfile.BadZipFile, OSError, ValueError, EOFError, RuntimeError):
                raise _invalid("add") from None
            _chmod_private(destination / info.filename, 0o600)


async def add_backup(chunks) -> RestorePoint:
    """Add Backup: validate a saved copy completely, then admit it.

    ``chunks`` is the offered package as an async iterable of bytes, taken
    straight from the request as it arrives. It is written to private staging
    only while it fits the Backup Folder's storage: the ingress budget is the
    free space there when the upload starts, and a chunk that would reach that
    budget -- or the space free at that moment -- is refused before it is
    written. The package is then unpacked member by member, validated exactly
    like every restore point, and only then renamed into the Backup Folder
    under its own identity. A rejected package leaves nothing behind."""
    from db.database import DB_PATH

    async with _BACKUP_RUN_LOCK:
        try:
            folder = _prepare_folder()
        except OSError as exc:
            logger.warning("Backup folder unavailable: %s", exc)
            raise BackupRejected("add") from None
        staging = folder / f"{_STAGING_PREFIX}{uuid.uuid4().hex}"
        try:
            staging.mkdir(mode=0o700)
            upload = staging / "package.zip"
            budget = shutil.disk_usage(staging).free
            written = 0
            with open(upload, "xb") as handle:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written >= budget or len(chunk) >= shutil.disk_usage(staging).free:
                        raise _no_space()
                    handle.write(chunk)
            unpacked = staging / "restore-point"
            await asyncio.to_thread(_unpack, upload, unpacked)
            live = await asyncio.to_thread(schema_version, DB_PATH)
            manifest = await asyncio.to_thread(_validate_directory, unpacked, live, "add")
            target = folder / manifest["timestamp"]
            if target.exists():
                raise BackupRejected("add", "This backup is already in Backups.", reason="duplicate", detail_code="duplicate")
            os.rename(unpacked, target)
        except BackupRejected:
            raise
        except Exception as exc:
            logger.warning("Add Backup failed: %s", type(exc).__name__)
            raise BackupRejected("add") from None
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        point = _restore_point(target)
        cfg = _cfg()
        removed = _retain_locked(cfg, folder) if cfg else (0, 0)
    logger.info("Backup added: %s", point.id)
    await journal_backup("administration.backup_added", "Backup added", point.id, _retention_detail(removed))
    return point


# ── restore: stage, validate, journaled swap ────────────────────────────────

async def validate_restore_point(point_id: str) -> RestorePoint:
    """Validate a restore point for restore without disturbing anything."""
    from db.database import DB_PATH

    point = restore_point(point_id, "restore")
    live = await asyncio.to_thread(schema_version, DB_PATH)
    manifest = await asyncio.to_thread(_validate_directory, point.path, live, "restore")
    await asyncio.to_thread(_check_usable_admin, point.path / manifest["database"],
                            point.path / _CONFIG_MEMBER, "restore")
    return point


def _retire_wal(db_path: Path) -> None:
    """Fold a database's write-ahead log into its main file and remove the
    sidecars, so the file alone is the complete database. Callers guarantee
    no other connection is open."""
    if db_path.exists():
        with closing(sqlite3.connect(str(db_path), timeout=30)) as conn:
            busy, _log, _checkpointed = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise RuntimeError("database is still in use")
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _fsync_directory(path: Path) -> None:
    from core.secure_files import fsync_parent_directory

    fsync_parent_directory(path / ".")


@dataclass
class StagedRestore:
    """A validated restored state waiting beside the live one.

    Every staged file sits in a private directory next to the live file it
    replaces, so each swap step is a same-filesystem rename. ``moves`` is the
    ordered rename plan; the journal records it before the first rename so an
    interrupted swap can always be reversed."""
    point: RestorePoint
    manifest: dict
    live_schema: str
    stage_dirs: tuple[Path, ...]
    database: Path
    config: Path
    avatar: Path | None
    moves: list[tuple[str, str]] = field(default_factory=list)
    # The staged copy was upgraded from the restore point's own schema.
    upgraded: bool = False
    # A failed swap whose reversal failed too: neither state is whole, and the
    # journal and every displaced file are kept for the reversal at startup.
    unresolved: bool = False
    # This restore wrote the journal: only then is the journal its own to drop.
    journaled: bool = False

    def validate(self) -> None:
        # Exact, always: an upgraded copy is checked against the running schema
        # only -- the schema its restore point recorded is the one it left.
        _check_database(self.database, None if self.upgraded else self.manifest["schema_version"],
                        self.live_schema, "restore")
        _check_defined_objects(self.database, "restore")
        _check_config(self.config, "restore")
        _check_usable_admin(self.database, self.config, "restore")

    def _plan(self) -> list[tuple[str, str]]:
        from core.config import CONFIG_PATH
        from db.database import DB_PATH

        db_stage, config_stage = self.stage_dirs[0], self.stage_dirs[-1]
        displace, install = [], []
        live_avatars = [CONFIG_PATH.parent / f"avatar.{ext}" for ext in _AVATAR_EXTENSIONS]
        for live, stage in ((DB_PATH, db_stage), (CONFIG_PATH, config_stage),
                            *((avatar, config_stage) for avatar in live_avatars)):
            if live.exists():
                displace.append((str(live), str(stage / f"{_DISPLACED_PREFIX}{live.name}")))
        install.append((str(self.database), str(DB_PATH)))
        install.append((str(self.config), str(CONFIG_PATH)))
        if self.avatar is not None:
            install.append((str(self.avatar), str(CONFIG_PATH.parent / self.avatar.name)))
        return displace + install

    def activate(self) -> None:
        """The swap. Callers hold database maintenance: no connection is open."""
        from core.secure_files import atomic_write_json
        from db.database import DB_PATH

        journal = DB_PATH.parent / _JOURNAL_NAME
        if journal.exists():
            # An earlier restore is unresolved: its journal is the only record
            # of where the original state is. Nothing is moved, nothing replaced.
            raise BackupRejected("restore", "An earlier restore has not been reversed yet; restart DownloadPulse first.",
                                 reason="unresolved", detail_code="unresolved")
        _retire_wal(DB_PATH)
        self.moves = self._plan()
        atomic_write_json(journal, {
            "moves": self.moves, "stage_dirs": [str(path) for path in self.stage_dirs]})
        self.journaled = True
        done = []
        try:
            for source, target in self.moves:
                os.replace(source, target)
                done.append((source, target))
            for directory in {Path(target).parent for _source, target in self.moves}:
                _fsync_directory(directory)
        except OSError:
            try:
                _reverse(done)
            except OSError:
                self.unresolved = True
                raise
            self._discard()
            raise

    def rollback(self) -> None:
        """Reverse an activated swap. Callers hold database maintenance."""
        from db.database import DB_PATH

        _retire_wal(DB_PATH)
        _reverse(self.moves)
        self._discard()

    def commit(self) -> None:
        """The restored state stands: drop the displaced state and the journal."""
        self._discard()

    def discard(self) -> None:
        """Abandon a staged restore that was never activated (or whose swap
        was fully reversed). An unresolved swap is never discarded."""
        if not self.unresolved:
            self._discard()

    def _discard(self) -> None:
        from db.database import DB_PATH

        # The journal goes first: a journal must never outlive the staged and
        # displaced files its reversal would move back. Only this restore's own.
        if self.journaled:
            (DB_PATH.parent / _JOURNAL_NAME).unlink(missing_ok=True)
        for directory in self.stage_dirs:
            shutil.rmtree(directory, ignore_errors=True)


def _reverse(moves) -> None:
    for source, target in reversed(list(moves)):
        if os.path.lexists(target) and not os.path.lexists(source):
            os.replace(target, source)


def _reversal_conflicts(moves) -> list[str]:
    """The live paths ``_reverse`` would find taken when it comes to put a
    displaced original back, judged without moving anything: the reversal is
    walked in its own order (a restored file moved back to its staging first
    frees the live path for the original). A move that never ran keeps both
    of its paths and is skipped, exactly as the reversal skips it."""
    present = {path for move in moves for path in move if os.path.lexists(path)}
    conflicts = []
    for source, target in reversed(list(moves)):
        if target in present and source not in present:
            present.discard(target)
            present.add(source)
        elif target in present and Path(target).name.startswith(_DISPLACED_PREFIX):
            conflicts.append(source)
    return conflicts


async def stage_restore(point_id: str) -> StagedRestore:
    """Revalidate a restore point and stage its complete state beside the
    live state. The Backup Folder location is not restored state: the staged
    configuration keeps the live one, so every restore point -- the safety
    backup included -- stays in Backups."""
    from core.config import CONFIG_PATH, get_settings
    from db.database import DB_PATH

    point = restore_point(point_id, "restore")
    live = await asyncio.to_thread(schema_version, DB_PATH)
    manifest = await asyncio.to_thread(_validate_directory, point.path, live, "restore")
    token = uuid.uuid4().hex
    db_stage = DB_PATH.parent / f"{_RESTORE_PREFIX}{token}"
    config_stage = CONFIG_PATH.parent / f"{_RESTORE_PREFIX}{token}"
    stage_dirs = (db_stage,) if db_stage == config_stage else (db_stage, config_stage)
    try:
        for directory in stage_dirs:
            directory.mkdir(mode=0o700)
        database = db_stage / f"restored-{DB_PATH.name}"
        await asyncio.to_thread(_copy_private, point.path / manifest["database"], database)
        upgraded = await asyncio.to_thread(_staged_schema, database) != live
        if upgraded:
            # The private copy only, through the one canonical bootstrap.
            from db import database as canonical
            await canonical.init_db(database)
            await asyncio.to_thread(_settle_staged, database)
        # Whatever the restore point holds -- one added from elsewhere too -- no
        # browser trust is restored (``scrub_trust``).
        await asyncio.to_thread(_scrub_staged, database)
        document = json.loads((point.path / _CONFIG_MEMBER).read_text(encoding="utf-8"))
        document["backup_folder"] = get_settings().backup_folder
        config = config_stage / "restored-config.json"
        config.write_text(json.dumps(document, indent=2), encoding="utf-8")
        _chmod_private(config, 0o600)
        avatar = None
        for name in manifest.get("files") or []:
            if name in _AVATAR_MEMBERS:
                avatar = config_stage / name
                _copy_private(point.path / name, avatar)
    except Exception as exc:
        for directory in stage_dirs:
            shutil.rmtree(directory, ignore_errors=True)
        logger.warning("Restore staging failed: %s", type(exc).__name__)
        raise BackupRejected("restore") from None
    return StagedRestore(point, manifest, live, stage_dirs, database, config, avatar, upgraded=upgraded)


def _staged_schema(path: Path) -> str:
    with closing(_open_frozen(path)) as conn:
        return _fingerprint(conn)


def _scrub_staged(path: Path) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        scrub_trust(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _settle_staged(path: Path) -> None:
    """Fold an upgraded staged copy's write-ahead log into the file itself, so
    the one file that is validated and swapped in is complete."""
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def recover_interrupted_restore() -> bool:
    """Process start: reverse a swap whose restored startup never committed,
    and drop staging a restore abandoned before it swapped anything.

    Returns True when the pre-restore state was put back."""
    from core.config import CONFIG_PATH
    from db.database import DB_PATH

    journal = DB_PATH.parent / _JOURNAL_NAME
    reversed_swap = False
    if journal.exists():
        try:
            payload = json.loads(journal.read_text(encoding="utf-8"))
            moves = [(str(source), str(target)) for source, target in payload.get("moves") or []]
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeError("An interrupted restore could not be reversed") from exc
        # A displaced original still waiting to go back whose place is taken
        # when its turn in the reversal comes: something created that path
        # after the swap. Neither file is chosen, moved or deleted -- the
        # journal and every staged file stay, and nothing starts.
        occupied = _reversal_conflicts(moves)
        if occupied:
            logger.critical("An interrupted restore cannot be reversed: %s exist(s) again while the file(s) to put "
                            "back are still in the restore's staging. Nothing was moved or deleted; the journal %s "
                            "lists every move.", ", ".join(occupied), journal)
            raise RuntimeError("An interrupted restore cannot be reversed: a replaced file exists again")
        _retire_wal(DB_PATH)
        _reverse(moves)
        journal.unlink(missing_ok=True)
        reversed_swap = True
        logger.warning("An interrupted restore was reversed; the pre-restore state is active")
    for parent in {DB_PATH.parent, CONFIG_PATH.parent}:
        if parent.is_dir():
            for entry in parent.iterdir():
                if entry.name.startswith(_RESTORE_PREFIX) and entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
    return reversed_swap
