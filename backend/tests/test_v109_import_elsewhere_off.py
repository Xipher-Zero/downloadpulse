"""1.0.9 (operator, 2026-11-28): Import Downloads Started Elsewhere is off by default,
and off once for every installation that held it on (``db.migrations.v109_import_elsewhere_off``).

A real database made current by the 1.0.12 migration (its ``schema_migrations``
ledger) and a real configuration file: the switch is turned off where it is on,
on the first start only; a choice made after it is kept.
"""
from __future__ import annotations

import importlib
import json
import sqlite3

import pytest

import core.config as config
import db.database as database
from db.migrations import v109_import_elsewhere_off as step
from db.migrations import v112

SERVICES = ("alldebrid", "debridlink", "premiumize", "realdebrid", "torbox")


@pytest.mark.parametrize("service", SERVICES)
def test_the_switch_is_off_by_default_for_every_premium_service(service):
    options = importlib.import_module(f"providers.{service}.definition").definition.options_model
    assert options().import_account_downloads is False


@pytest.fixture
def installation(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "downloadpulse.db")
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    before = config.get_settings()

    def configure(integrations: dict):
        path.write_text(json.dumps({"integrations": integrations}), encoding="utf-8")
        config.apply_settings(config.load_settings())
        return path

    yield configure
    config.apply_settings(before)


def _saved(path) -> dict:
    stored = json.loads(path.read_text(encoding="utf-8"))["integrations"]
    return {service: stored[service]["options"]["import_account_downloads"] for service in stored if service in SERVICES}


@pytest.mark.asyncio
async def test_on_is_turned_off_once_and_a_later_choice_is_kept(installation):
    path = installation({
        "alldebrid": {"options": {"import_account_downloads": True}},
        "realdebrid": {"options": {"import_account_downloads": True}},
        "torbox": {"options": {"import_account_downloads": False}},
    })
    await v112.migrate()
    assert await step.migrate() == ["alldebrid", "realdebrid"]
    saved = _saved(path)
    assert saved["alldebrid"] is False and saved["realdebrid"] is False and saved["torbox"] is False
    assert config.get_settings().integrations["alldebrid"].options["import_account_downloads"] is False
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT 1 FROM schema_migrations WHERE version=?", (step.STEP,)).fetchone() == (1,)
    # The person turns it on again: the next start keeps it.
    settings = config.get_settings()
    settings.integrations["alldebrid"].options = {**settings.integrations["alldebrid"].options,
                                                   "import_account_downloads": True}
    config.save_settings(settings)
    assert await step.migrate() == []
    assert _saved(path)["alldebrid"] is True


@pytest.mark.asyncio
async def test_nothing_on_records_the_step_and_changes_nothing(installation):
    path = installation({"premiumize": {"options": {"import_account_downloads": False}}})
    await v112.migrate()
    before = path.read_text(encoding="utf-8")
    assert await step.migrate() == []
    assert path.read_text(encoding="utf-8") == before
    with sqlite3.connect(database.DB_PATH) as db:
        assert db.execute("SELECT 1 FROM schema_migrations WHERE version=?", (step.STEP,)).fetchone() == (1,)


@pytest.mark.asyncio
async def test_a_database_without_the_ledger_is_left_alone(installation, tmp_path):
    path = installation({"alldebrid": {"options": {"import_account_downloads": True}}})
    sqlite3.connect(database.DB_PATH).close()                 # no 1.0.12 migration yet: no ledger
    assert await step.migrate() == []
    assert _saved(path)["alldebrid"] is True
