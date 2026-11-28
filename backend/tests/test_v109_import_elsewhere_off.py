"""1.0.9 (operator, 2026-11-28): Import Downloads Started Elsewhere is off by default,
and off for every installation that held it on unasked.

It was ``import_account_downloads``, on by default from 1.0.5; settings are
saved whole, so every installation that saved a premium service since holds an
"on" nobody chose. The switch is now ``import_started_elsewhere``, off by
default: the old key is no longer read (an unknown option is dropped), so a
stored "on" reads off -- a restored older configuration too -- while a choice
made under the new name is kept. Nothing marks a migration: neither the
database (a restore point's schema identity) nor the configuration changes
shape.
"""
from __future__ import annotations

import copy
import importlib
from types import SimpleNamespace

import pytest

import core.config as config

SERVICES = ("alldebrid", "debridlink", "premiumize", "realdebrid", "torbox")


def _options(service):
    return importlib.import_module(f"providers.{service}.definition").definition.options_model


@pytest.mark.parametrize("service", SERVICES)
def test_the_switch_is_off_by_default_and_a_stored_pre_1_0_9_on_reads_off(service):
    options = _options(service)
    assert options().import_started_elsewhere is False
    assert "import_account_downloads" not in options.model_fields
    # 1.0.5-1.0.8 saved it on, chosen or not: no longer read, and gone from the next save.
    stored = options(**{"import_account_downloads": True})
    assert stored.import_started_elsewhere is False
    assert "import_account_downloads" not in stored.model_dump()
    # Turned on from 1.0.9: kept.
    assert options(import_started_elsewhere=True).import_started_elsewhere is True


@pytest.mark.parametrize("service", SERVICES)
def test_each_provider_is_built_with_the_switch_as_stored(service):
    definition = importlib.import_module(f"providers.{service}.definition").definition
    for chosen in (False, True):
        provider = definition.factory(_options(service)(import_started_elsewhere=chosen), SimpleNamespace(commands=None))
        assert provider.imports_account_inventory is chosen
    provider = definition.factory(_options(service)(**{"import_account_downloads": True}), SimpleNamespace(commands=None))
    assert provider.imports_account_inventory is False


def test_a_pre_1_0_9_configuration_still_validates_strictly_and_reads_off():
    # A restore point's configuration from 1.0.5-1.0.8 (validate_settings_document: nothing translated,
    # clamped or migrated): accepted as it is, the old key dropped, the switch off.
    document = {"integrations": {service: {"options": {"import_account_downloads": True}} for service in SERVICES}}
    settings = config.validate_settings_document(copy.deepcopy(document))
    for service in SERVICES:
        assert settings.integrations[service].options["import_started_elsewhere"] is False
        assert "import_account_downloads" not in settings.integrations[service].options
