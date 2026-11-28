"""DownloadPulse 1.0.9: Import Downloads Started Elsewhere is off, once, for every
premium service (operator, 2026-11-28).

1.0.5 added the switch (``import_account_downloads``) on by default, so every
installation that saved a premium service's settings since then holds it on,
and a stored "on" can't be told from a chosen one. It should never have been on
unasked: this turns it off once, on the first start of 1.0.9, for every premium
service that holds it on. Anyone who wants it turns it on again in that
service's Additional Settings, and that choice is kept (the step is recorded in
the database's ``schema_migrations`` ledger and never runs again).

Run at startup before the application starts (``application.lifetime``), after
the 1.0.12 migration has made the ledger: nothing is running yet, so the saved
settings are all there is to change. The settings are saved before the step is
recorded, so an interrupted run only repeats it.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("downloadpulse.migrations")

STEP = "1.0.9-import-elsewhere-off"
OPTION = "import_account_downloads"
SERVICES = ("alldebrid", "debridlink", "premiumize", "realdebrid", "torbox")


async def migrate() -> list[str]:
    """Turn the switch off where it is on, once. Answers the services changed."""
    from core.config import apply_settings, get_settings, save_settings
    from db.database import get_db

    async with get_db() as db:
        ledger = await (await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'")).fetchone()
        if not ledger:
            return []
        if await (await db.execute("SELECT 1 FROM schema_migrations WHERE version=?", (STEP,))).fetchone():
            return []
    settings = get_settings()
    changed = []
    for service in SERVICES:
        entry = settings.integrations.get(service)
        if entry is not None and (entry.options or {}).get(OPTION) is True:
            entry.options = {**entry.options, OPTION: False}
            changed.append(service)
    if changed:
        save_settings(settings)
        apply_settings(settings)
        logger.warning("1.0.9: Import Downloads Started Elsewhere is now off for %s (it was on by default); "
                       "turn it on again in that service's Additional Settings to keep importing",
                       ", ".join(changed))
    async with get_db() as db:
        await db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(?)", (STEP,))
        await db.commit()
    return changed
