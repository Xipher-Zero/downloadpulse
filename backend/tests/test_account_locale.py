"""1.0.14: each human account's own interface language (WS2).

Narrow proofs at the owners (``services.account_appearance``,
``/api/account/locale``, the first-paint projection on
``/ui-theme-bootstrap.js``, ``/i18n/<tag>.js`` and ``core.localization``),
through the real authentication boundary on a scratch database with
synthetic accounts:

* English for every account that never chose; a choice is the account's own,
  durable, independent of every other account's, and changes nothing else;
* only admitted tags: English and a target the manifest marks supported
  that has its catalog -- never a planned one; pseudo locales only where test
  locales are enabled; a stored tag that stops being admitted reads as
  English, unrewritten; every human role and no Integration, anonymous or
  caller-named account. The supported targets here are a synthetic catalog
  directory (``STATIC_DIR``, the ``supported`` fixture): test doubles, not
  translations; the repository marks no target supported;
* the open installation's default Admin owns its language (as it owns its
  presentation), across deployment types;
* the first-paint script states the language, with a bounded read and an
  unknown state rather than a guess; the catalog asset is versioned;
* an error the interface shows carries a stable code beside its unchanged
  English detail.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil

import pytest

import core.config as config
import db.database as database
from auth.accounts import DEFAULT_ADMIN_ID
from auth.models import Principal
from auth.sessions import HTTP_SESSION_COOKIE, session_store
from core import localization
from services import account_appearance
from test_account_appearance import NATIVE, live  # noqa: F401  (the shared live installation)

pytestmark = pytest.mark.asyncio

OWN = "/api/account/locale"
SCRIPT = "/ui-theme-bootstrap.js"


async def _stored(account_id: str):
    async with database.get_db() as db:
        row = await db.fetchone("SELECT locale, presentation_mode FROM account_appearance WHERE account_id=?",
                                (str(account_id),))
    return None if row is None else (row["locale"], row["presentation_mode"])


SUPPORTED = ("de", "ar")       # synthetic: supported only inside the ``supported`` fixture


@pytest.fixture
def supported(tmp_path, monkeypatch):
    """A synthetic catalog directory whose manifest marks ``de`` and ``ar``
    supported, each with a one-key catalog made from the current English
    (a test double), and every other target planned, served through
    ``STATIC_DIR`` -- whatever the repository's own manifest admits."""
    source = localization.catalog_dir()
    i18n = tmp_path / "static" / "i18n"
    i18n.mkdir(parents=True)
    shutil.copy(source / "en.json", i18n / "en.json")
    english = json.loads((i18n / "en.json").read_text(encoding="utf-8"))["messages"]
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    for info in manifest["locales"].values():
        if info["status"] == "supported":
            info["status"] = "planned"
    for tag in SUPPORTED:
        manifest["locales"][tag]["status"] = "supported"
        key = "shell.nav.dashboard"
        (i18n / f"{tag}.json").write_text(json.dumps({
            "schema": "downloadpulse-catalog/1", "locale": tag, "messages": {key: f"[{tag}-test] Dashboard"},
            "sources": {key: localization.source_hash(english[key])}}), encoding="utf-8")
    (i18n / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "static"))
    return i18n


def _withdraw(i18n, *tags):
    """The installation stops supporting these targets: the ``supported``
    fixture's manifest marks them planned again (their catalogs stay)."""
    manifest = json.loads((i18n / "manifest.json").read_text(encoding="utf-8"))
    for tag in tags:
        manifest["locales"][tag]["status"] = "planned"
    (i18n / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


async def _store_raw(account_id: str, tag: str):
    """A stored value written past the admission rule (an older build's)."""
    async with database.get_db() as db:
        await db.execute("INSERT INTO account_appearance(account_id,mode,dark_palette,light_palette,locale,updated_at) "
                         "VALUES(?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET locale=excluded.locale",
                         (str(account_id), "dark", "downloadpulse-dark", "downloadpulse-light", tag, "2026-11-09T00:00:00Z"))
        await db.commit()


def said(shown: str, preference: str | None, default: str = "en") -> dict:
    """What the account language surface answers, written out by hand: the
    language shown, the account's own stored choice and the installation's
    default."""
    return {"locale": shown, "preference": preference, "default": default}


def _projection(script: str) -> dict:
    line = next(line for line in script.splitlines() if line.startswith("window.downloadPulseLocale="))
    return json.loads(line[len("window.downloadPulseLocale=Object.freeze("):-2])


async def test_every_account_is_english_until_it_chooses_and_each_choice_is_its_own(live, supported):
    client, as_ = live.client, live.as_
    for name in ("alice", "bob", "reader", "admin"):
        fresh = await client.get(OWN, headers=as_(name))
        assert fresh.status_code == 200 and fresh.json() == said("en", None)
    assert await _stored(live.people["alice"].id) is None          # a read writes nothing

    chosen = await client.put(OWN, headers=as_("alice"), json={"locale": "de"})
    assert chosen.status_code == 200 and chosen.json() == said("de", "de")
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", None)
    # Another sign-in of the same account -- another browser or device -- reads it.
    again = session_store.create(Principal.password_session(live.people["alice"]), lifetime_seconds=3600)[0]
    assert (await client.get(OWN, headers={"Cookie": f"{HTTP_SESSION_COOKIE}={again}"})).json() == said("de", "de")
    assert await account_appearance.load_locale(live.people["alice"].id) == said("de", "de")
    for name, tag in (("reader", "de"), ("admin", "ar")):
        assert (await client.put(OWN, headers=as_(name), json={"locale": tag})).json() == said(tag, tag)
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("de", "de")


async def test_a_language_choice_changes_the_language_only(live, supported):
    client, as_ = live.client, live.as_
    alice = live.people["alice"].id
    await client.patch("/api/account/appearance", headers=as_("alice"), json={"mode": "light", "light_palette": "nord-light"})
    await client.put("/api/account/presentation", headers=as_("alice"), json={"presentation_mode": "easy"})
    account_before = await localization_account(alice)
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "de"})).status_code == 200
    assert await _stored(alice) == ("de", "easy")
    assert await account_appearance.load(alice) == {"mode": "light", "dark_palette": "downloadpulse-dark",
                                                    "light_palette": "nord-light"}
    assert await localization_account(alice) == account_before
    # A theme or presentation write never touches the language.
    await client.patch("/api/account/appearance", headers=as_("alice"), json={"mode": "dark"})
    await client.put("/api/account/presentation", headers=as_("alice"), json={"presentation_mode": "advanced"})
    assert await _stored(alice) == ("de", "advanced")
    # Concurrent writes of one account converge, each on its own column.
    await asyncio.gather(account_appearance.set_locale(alice, "ar"), account_appearance.set_presentation(alice, "easy"),
                         account_appearance.update(alice, account_appearance.AppearanceUpdate(light_palette="flexoki-light")))
    assert await _stored(alice) == ("ar", "easy")
    assert (await account_appearance.load(alice))["light_palette"] == "flexoki-light"
    # A bob with no record gets the native theme with his language: what he had.
    await client.put(OWN, headers=as_("bob"), json={"locale": "de"})
    assert await account_appearance.load(live.people["bob"].id) == NATIVE


async def localization_account(account_id):
    from auth import accounts

    account = await accounts.get_account(account_id)
    return (account.role, account.active, account.generation, account.display_name, account.email)


@pytest.mark.parametrize("body", [
    {}, {"locale": "xx"}, {"locale": "EN"}, {"locale": "en_US"}, {"locale": "pt"}, {"locale": "en-XA"}, {"locale": "ar-XB"},
    {"locale": "fr"}, {"locale": "ja"}, {"locale": "DE"},
    {"locale": 1}, {"locale": ["de"]}, {"locale": "de", "account_id": DEFAULT_ADMIN_ID},
    {"locale": "de", "presentation_mode": "easy"}, {"locale": None, "account_id": DEFAULT_ADMIN_ID},
    {"locale": "de", "default": "ar"}, {"preference": None}, {"locale": ""},
])
async def test_an_unknown_or_foreign_choice_is_refused_and_changes_nothing(live, supported, body):
    client, as_ = live.client, live.as_
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "ar"})).status_code == 200
    refused = await client.put(OWN, headers=as_("alice"), json=body)
    assert refused.status_code == 422, refused.text
    assert await _stored(live.people["alice"].id) == ("ar", None)
    assert await _stored(DEFAULT_ADMIN_ID) is None


TARGETS = ("es", "fr", "de", "it", "pt-BR", "nl", "pt-PT", "pl", "tr", "ru", "uk", "id", "hi", "ja", "ko", "zh-Hans", "zh-Hant", "ar", "bg")


async def test_production_admits_english_and_supported_targets_only_never_a_planned_one(live, tmp_path, monkeypatch, config_file):
    client, as_ = live.client, live.as_
    alice = live.people["alice"].id
    # The repository as shipped: English and the 19 activated targets, in the manifest's order.
    assert localization.locale_tags() == ("en", *TARGETS)
    # Each is an account's own choice and the installation's default, read back as saved.
    for tag in TARGETS:
        assert (await client.put(OWN, headers=as_("alice"), json={"locale": tag})).json() == said(tag, tag), tag
    for tag in TARGETS:
        assert (await client.put(DEFAULT, headers=as_("admin"), json={"locale": tag})).json() == {"locale": tag, "configured": tag}, tag
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "en"})).json() == said("en", "en", TARGETS[-1])
    # Never a pseudo locale, an unknown tag or a variant of a known one, on either surface; nothing changes.
    before = config_file.read_bytes()
    for tag in ("en-XA", "ar-XB", "xx", "EN", "DE", "de-DE", "pt", "zh", "ar-SA"):
        assert (await client.put(OWN, headers=as_("alice"), json={"locale": tag})).status_code == 422, tag
        refused = await client.put(DEFAULT, headers=as_("admin"), json={"locale": tag})
        assert refused.status_code == 422 and [item["code"] for item in refused.json()["detail"]] == ["appearance.locale_unknown"], (tag, refused.text)
    assert await _stored(alice) == ("en", None) and config_file.read_bytes() == before
    # Test locales add the pseudo locales and nothing else.
    monkeypatch.setenv(localization.TEST_LOCALES_ENV, "1")
    assert localization.locale_tags() == ("en", *TARGETS, "en-XA", "ar-XB")
    monkeypatch.delenv(localization.TEST_LOCALES_ENV)
    # A planned target is never admitted: the same manifest with de planned again.
    i18n = tmp_path / "static" / "i18n"
    i18n.mkdir(parents=True)
    for name in ("en.json", "de.json"):
        shutil.copy(localization.catalog_dir() / name, i18n / name)
    manifest = json.loads((localization.catalog_dir() / "manifest.json").read_text(encoding="utf-8"))
    manifest["locales"]["de"]["status"] = "planned"
    (i18n / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "static"))
    assert "de" not in localization.locale_tags()
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "de"})).status_code == 422
    # Supported is the manifest's status AND a readable catalog: without the
    # catalog, or with an unreadable one, the target is not admitted.
    manifest["locales"]["de"]["status"] = "supported"
    (i18n / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (i18n / "de.json").unlink()
    assert localization.locale_tags() == ("en",)            # the other targets have no catalog here either
    (i18n / "de.json").write_text("{not json", encoding="utf-8")
    assert localization.locale_tags() == ("en",)
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "de"})).status_code == 422
    (i18n / "de.json").write_text(json.dumps({"locale": "de", "messages": {}, "sources": {}}), encoding="utf-8")
    assert localization.locale_tags() == ("en", "de")
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "de"})).json() == said("de", "de")


async def test_a_stored_tag_that_is_not_admitted_reads_as_english_and_stays_stored(live, supported, monkeypatch):
    client, as_ = live.client, live.as_
    alice, bob = live.people["alice"].id, live.people["bob"].id
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "de"})).json() == said("de", "de")
    await _store_raw(bob, "ja")                     # planned: an older build's value
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", "ja")
    assert _projection((await client.get(SCRIPT, headers=as_("bob"))).text)["locale"] == "en"
    # The installation stops supporting de: alice reads English, her value kept.
    _withdraw(supported, "de")
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("en", "de")
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text) == {
        "owned": True, "locale": "en", "dir": "ltr", "status": "canonical", "catalog": None}
    assert await _stored(alice) == ("de", None) and await _stored(bob) == ("ja", None)


async def test_pseudo_locales_exist_only_where_test_locales_are_enabled(live, monkeypatch):
    client, as_ = live.client, live.as_
    assert "en-XA" not in localization.locale_tags()
    monkeypatch.setenv(localization.TEST_LOCALES_ENV, "1")
    assert {"en-XA", "ar-XB"} <= set(localization.locale_tags())
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "en-XA"})).json() == said("en-XA", "en-XA")
    monkeypatch.delenv(localization.TEST_LOCALES_ENV)
    # A stored tag the interface no longer knows reads as English, unrewritten.
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("en", "en-XA")
    assert await _stored(live.people["alice"].id) == ("en-XA", None)


async def test_every_human_role_owns_one_and_no_integration_anonymous_or_crossed_session_does(live, supported):
    client, as_ = live.client, live.as_
    for name in ("admin", "alice", "reader"):
        assert (await client.put(OWN, headers=as_(name), json={"locale": "de"})).status_code == 200
    assert (await client.get(OWN, headers=as_("integration"))).status_code == 403
    assert (await client.put(OWN, headers=as_("integration"), json={"locale": "de"})).status_code == 403
    assert (await client.get(OWN)).status_code == 401
    assert (await client.put(OWN, json={"locale": "de"})).status_code == 401
    assert (await client.put(OWN, headers=as_("alice", csrf_of="bob"), json={"locale": "ar"})).status_code == 403
    assert await _stored(live.people["alice"].id) == ("de", None)
    assert await _stored(live.people["bob"].id) is None


async def test_the_open_default_admin_owns_its_language_across_deployment_types(live, supported, monkeypatch):
    client = live.client
    monkeypatch.setattr(config, "_settings", config.AppSettings(deployment_type="standalone"))
    assert (await client.get(OWN)).json() == said("en", None)
    assert (await client.put(OWN, json={"locale": "de"})).json() == said("de", "de")
    assert await _stored(DEFAULT_ADMIN_ID) == ("de", None)
    # Another browser of the open installation reads it at first paint.
    assert _projection((await client.get(SCRIPT)).text)["locale"] == "de"
    monkeypatch.setattr(config, "_settings", config.AppSettings(deployment_type="server"))
    assert (await client.get(OWN)).json() == said("de", "de")
    # With a password on, the open principal owns nothing; the account, signed in, does.
    monkeypatch.setattr(config, "_settings", config.AppSettings(deployment_type="standalone", auth_password_enabled=True))
    assert (await client.get(OWN)).status_code == 401
    assert (await client.get(OWN, headers=live.as_("admin"))).json() == said("de", "de")


async def test_the_first_paint_script_states_the_language_and_an_unanswered_read_as_unknown(live, supported, monkeypatch):
    client, as_ = live.client, live.as_
    english = _projection((await client.get(SCRIPT, headers=as_("bob"))).text)
    assert english == {"owned": True, "locale": "en", "dir": "ltr", "status": "canonical", "catalog": None}
    await client.put(OWN, headers=as_("alice"), json={"locale": "ar"})
    arabic = _projection((await client.get(SCRIPT, headers=as_("alice"))).text)
    # A supported target: stated as chosen, with its versioned catalog to load.
    assert arabic == {"owned": True, "locale": "ar", "dir": "rtl", "status": "supported",
                      "catalog": f"/i18n/ar.js?v={localization.catalog_version('ar')}"}
    monkeypatch.setenv(localization.TEST_LOCALES_ENV, "1")
    await client.put(OWN, headers=as_("bob"), json={"locale": "ar-XB"})
    assert _projection((await client.get(SCRIPT, headers=as_("bob"))).text)["dir"] == "rtl"

    async def stalled(_account_id):
        await asyncio.sleep(5)

    monkeypatch.setattr(account_appearance, "load_locale", stalled)
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text) == {
        "owned": True, "locale": None, "dir": "ltr", "status": "canonical", "catalog": None}


async def test_the_catalog_asset_is_the_catalog_versioned_by_its_content(live):
    client, as_ = live.client, live.as_
    served = await client.get("/i18n/en.js", headers=as_("reader"))
    assert served.status_code == 200 and served.headers["content-type"].startswith("application/javascript")
    tag, messages = re.fullmatch(r'window\.DPI18nCatalog\("([\w-]+)",(\{.*\})\);', served.text, re.S).groups()
    assert tag == "en" and json.loads(messages) == localization.catalog("en")
    etag = served.headers["etag"]
    assert etag == f'"{localization.catalog_version("en")}"'
    assert (await client.get("/i18n/en.js", headers={**as_("reader"), "If-None-Match": etag})).status_code == 304
    # Every target's catalog (WS5-A1 German; since WS5-D every target, Arabic included) is delivered
    # alike; whether an account may hold the language is the manifest's status
    # (test_production_admits_english_and_supported_targets_only_never_a_planned_one).
    german = await client.get("/i18n/de.js", headers=as_("reader"))
    assert german.status_code == 200 and german.text.startswith('window.DPI18nCatalog("de",')
    arabic = await client.get("/i18n/ar.js", headers=as_("reader"))
    assert arabic.status_code == 200 and arabic.text.startswith('window.DPI18nCatalog("ar",')
    assert (await client.get("/i18n/xx.js", headers=as_("reader"))).status_code == 404
    assert (await client.get("/i18n/en.js")).status_code == 401


async def test_an_error_the_interface_shows_keeps_its_english_detail_and_adds_its_code(live):
    client, as_ = live.client, live.as_
    refused = await client.put("/api/account/display-name", headers=as_("alice"), json={"display_name": " "})
    assert refused.status_code == 409
    assert refused.json() == {"detail": "A display name is required", "code": "account.display_name_required", "params": {}}
    wrong = await client.put("/api/account/password", headers=as_("alice"),
                             json={"current_password": "not-alice", "new_password": "a-new-password-1"})
    assert wrong.status_code == 409 and wrong.json()["code"] == "account.current_password_incorrect"
    assert wrong.json()["detail"] == "The current password is not correct"
    short = await client.put("/api/account/password", headers=as_("alice"),
                             json={"current_password": "alice-secret", "new_password": "x"})
    assert short.json()["code"] == "account.password_too_short" and short.json()["params"]["minimum"] >= 8
    invalid = await client.put("/api/account/email", headers=as_("alice"), json={"email": "nope", "expected": ""})
    assert invalid.status_code == 422 and invalid.json() == {"detail": "Enter a valid email address",
                                                             "code": "account.email_invalid", "params": {}}
    # Every code it can carry is a message in the English catalog.
    for code in ("account.display_name_required", "account.current_password_incorrect", "account.password_too_short",
                 "account.email_invalid"):
        assert f"error.{code}" in localization.catalog("en")


def _served(response) -> tuple[str, dict, dict]:
    tag, messages, info = re.fullmatch(r'window\.DPI18nCatalog\("([\w-]+)",(\{.*?\})(?:,(\{.*\}))?\);',
                                       response.text, re.S).groups()
    return tag, json.loads(messages), json.loads(info) if info else {}


async def test_a_translation_made_from_an_older_english_text_is_withheld_alone_and_its_asset_versioned_anew(live, supported):
    client, as_ = live.client, live.as_
    english_path = supported / "en.json"
    source = json.loads(english_path.read_text(encoding="utf-8"))
    english = source["messages"]
    current = {"shell.nav.dashboard": "[de-test] Dashboard", "shell.nav.settings": "[de-test] Settings"}
    (supported / "de.json").write_text(json.dumps({
        "locale": "de", "messages": current,
        "sources": {key: localization.source_hash(english[key]) for key in current}}), encoding="utf-8")
    target_bytes = (supported / "de.json").read_bytes()

    # 1. Every recorded source matches the English: every translation delivered.
    first = await client.get("/i18n/de.js", headers=as_("reader"))
    assert first.status_code == 200 and _served(first) == ("de", current, {})
    etag = first.headers["etag"]
    assert etag == f'"{localization.catalog_version("de")}"'
    assert (await client.get("/i18n/de.js", headers={**as_("reader"), "If-None-Match": etag})).status_code == 304

    # 2. English changes for one key; the target file does not change.
    english["shell.nav.settings"] = "Settings and preferences"
    english_path.write_text(json.dumps(source), encoding="utf-8")
    assert (supported / "de.json").read_bytes() == target_bytes
    second = await client.get("/i18n/de.js", headers={**as_("reader"), "If-None-Match": etag})
    # 5. The old version is not revalidated: a new body under a new ETag and URL.
    assert second.status_code == 200 and second.headers["etag"] != etag
    # 3. Only that key is withheld, and named stale; the other stays current.
    assert _served(second) == ("de", {"shell.nav.dashboard": "[de-test] Dashboard"}, {"stale": ["shell.nav.settings"]})
    assert localization.delivered("de") == {"messages": {"shell.nav.dashboard": "[de-test] Dashboard"},
                                            "stale": ["shell.nav.settings"]}
    await client.put(OWN, headers=as_("alice"), json={"locale": "de"})
    stated = _projection((await client.get(SCRIPT, headers=as_("alice"))).text)
    assert stated["catalog"] == f"/i18n/de.js?v={second.headers['etag'].strip(chr(34))}"
    # A server-rendered message shows the current English for the stale key.
    assert localization.message("shell.nav.settings", "de") == "Settings and preferences"
    assert localization.message("shell.nav.dashboard", "de") == "[de-test] Dashboard"

    # A malformed target catalog is not delivered: the page stays English.
    (supported / "de.json").write_text('{"locale": "de", "messages": [', encoding="utf-8")
    assert (await client.get("/i18n/de.js", headers=as_("reader"))).status_code == 404
    assert localization.delivered("de") is None and localization.catalog("de") == {}
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("en", "de")
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text)["catalog"] is None


# ── the installation's default language and inheritance (Candidate A) ───────
# The default is ``AppSettings.default_locale`` in the configuration file,
# written only through ``PUT /api/settings/default-locale``. Every expected
# value below is written out by hand: the stored choice, the stored default
# and the language shown are asserted separately.

DEFAULT = "/api/settings/default-locale"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """The configuration file the running settings are saved to, on scratch."""
    path = tmp_path / "config" / "config.json"
    path.parent.mkdir()
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    config.save_settings(config.get_settings())
    return path


def _saved(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


async def test_an_account_without_a_choice_inherits_the_default_and_a_chosen_english_stays_english(
        live, supported, config_file):
    client, as_ = live.client, live.as_
    alice, bob = live.people["alice"].id, live.people["bob"].id
    # Nothing configured anywhere: English, from no stored value at all.
    assert (await client.get(DEFAULT, headers=as_("admin"))).json() == {"locale": "en", "configured": None}
    assert _saved(config_file)["default_locale"] is None
    assert (await client.put(OWN, headers=as_("bob"), json={"locale": "en"})).json() == said("en", "en")

    applied = await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})
    assert applied.status_code == 200 and applied.json() == {"locale": "de", "configured": "de"}
    assert _saved(config_file)["default_locale"] == "de" and config.get_settings().default_locale == "de"
    assert config.load_settings().default_locale == "de"                    # survives a reload
    # alice never chose: she inherits it; bob chose English: he keeps it.
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("de", None, "de")
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", "en", "de")
    assert (await client.get(OWN, headers=as_("reader"))).json() == said("de", None, "de")
    assert await _stored(alice) is None and await _stored(bob) == ("en", None)   # nothing written to accounts
    # The first paint is decided by the same rule, before the page runs.
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text) == {
        "owned": True, "locale": "de", "dir": "ltr", "status": "supported",
        "catalog": f"/i18n/de.js?v={localization.catalog_version('de')}"}
    assert _projection((await client.get(SCRIPT, headers=as_("bob"))).text)["locale"] == "en"

    # A new default reaches the inheriting accounts' next read, and no other.
    assert (await client.put(DEFAULT, headers=as_("admin"), json={"locale": "ar"})).json() == {
        "locale": "ar", "configured": "ar"}
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("ar", None, "ar")
    assert (await client.get(OWN, headers=as_("admin"))).json() == said("ar", None, "ar")   # the Admin inherits too
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", "en", "ar")
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text)["dir"] == "rtl"
    # An explicit English default is English, and is shown as configured.
    assert (await client.put(DEFAULT, headers=as_("admin"), json={"locale": "en"})).json() == {
        "locale": "en", "configured": "en"}
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("en", None, "en")
    assert await _stored(alice) is None and await _stored(bob) == ("en", None)


async def test_clearing_a_choice_returns_only_that_account_to_the_default(live, supported, config_file):
    client, as_ = live.client, live.as_
    alice, bob, reader = (live.people[name].id for name in ("alice", "bob", "reader"))
    await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})
    await client.patch("/api/account/appearance", headers=as_("alice"), json={"mode": "light", "light_palette": "nord-light"})
    await client.put("/api/account/presentation", headers=as_("alice"), json={"presentation_mode": "easy"})
    for name in ("alice", "bob"):
        assert (await client.put(OWN, headers=as_(name), json={"locale": "ar"})).json() == said("ar", "ar", "de")

    cleared = await client.put(OWN, headers=as_("alice"), json={"locale": None})
    assert cleared.status_code == 200 and cleared.json() == said("de", None, "de")
    assert await _stored(alice) == (None, "easy")                  # the choice alone, its row kept
    assert (await account_appearance.load(alice))["light_palette"] == "nord-light"
    assert await _stored(bob) == ("ar", None)                       # another account untouched
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("ar", "ar", "de")
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text)["locale"] == "de"
    assert _saved(config_file)["default_locale"] == "de"            # the default untouched
    # Clearing twice, or with no record at all, is the same state; no row is made.
    assert (await client.put(OWN, headers=as_("alice"), json={"locale": None})).json() == said("de", None, "de")
    assert (await client.put(OWN, headers=as_("reader"), json={"locale": None})).json() == said("de", None, "de")
    assert await _stored(reader) is None


async def test_a_default_that_is_not_admitted_reads_as_english_and_stays_stored(live, supported, config_file, monkeypatch):
    client, as_ = live.client, live.as_
    await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})
    await client.put(OWN, headers=as_("bob"), json={"locale": "ar"})
    # The installation stops supporting de and ar.
    _withdraw(supported, "de", "ar")
    assert (await client.get(DEFAULT, headers=as_("admin"))).json() == {"locale": "en", "configured": "de"}
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("en", None, "en")
    # bob's own choice is withdrawn too: English, never the default, and kept.
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", "ar", "en")
    assert _projection((await client.get(SCRIPT, headers=as_("alice"))).text) == {
        "owned": True, "locale": "en", "dir": "ltr", "status": "canonical", "catalog": None}
    assert _saved(config_file)["default_locale"] == "de" and await _stored(live.people["bob"].id) == ("ar", None)


@pytest.mark.parametrize("body", [
    {}, {"locale": None}, {"locale": ""}, {"locale": "xx"}, {"locale": "DE"}, {"locale": "fr"}, {"locale": "ja"},
    {"locale": "en-XA"}, {"locale": 1}, {"locale": ["de"]}, {"locale": "de", "account_id": DEFAULT_ADMIN_ID},
    {"locale": "de", "log_level": "DEBUG"}, {"configured": "de"},
])
async def test_an_unknown_or_foreign_default_is_refused_and_changes_nothing(live, supported, config_file, body):
    client, as_ = live.client, live.as_
    assert (await client.put(DEFAULT, headers=as_("admin"), json={"locale": "ar"})).status_code == 200
    before, running = config_file.read_bytes(), config.get_settings()
    refused = await client.put(DEFAULT, headers=as_("admin"), json=body)
    assert refused.status_code == 422, refused.text
    assert config_file.read_bytes() == before and config.get_settings() is running
    assert running.default_locale == "ar"


async def test_only_an_admin_reads_or_sets_the_default(live, supported, config_file):
    client, as_ = live.client, live.as_
    before = config_file.read_bytes()
    for name in ("alice", "reader", "integration"):
        assert (await client.get(DEFAULT, headers=as_(name))).status_code == 403, name
        assert (await client.put(DEFAULT, headers=as_(name), json={"locale": "de"})).status_code == 403, name
    assert (await client.get(DEFAULT)).status_code == 401
    assert (await client.put(DEFAULT, json={"locale": "de"})).status_code == 401
    assert (await client.put(DEFAULT, headers=as_("admin", csrf_of="alice"), json={"locale": "de"})).status_code == 403
    assert config_file.read_bytes() == before and config.get_settings().default_locale is None
    # No route sets it for one account, and the account route has no default field.
    assert (await client.put(OWN, headers=as_("admin"), json={"locale": "de", "default": "de"})).status_code == 422


async def test_a_failed_save_of_the_default_changes_nothing(live, supported, config_file, monkeypatch):
    client, as_ = live.client, live.as_
    await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})
    before, running = config_file.read_bytes(), config.get_settings()

    def unwritable(_settings):
        raise OSError("read-only file system")

    monkeypatch.setattr(config, "save_settings", unwritable)
    failed = await client.put(DEFAULT, headers=as_("admin"), json={"locale": "ar"})
    assert failed.status_code == 500
    assert config_file.read_bytes() == before and config.get_settings() is running
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("de", None, "de")


async def test_setting_the_default_changes_that_setting_alone(live, supported, config_file):
    client, as_ = live.client, live.as_
    before = _saved(config_file)
    await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})
    after = _saved(config_file)
    assert after.pop("default_locale") == "de" and before.pop("default_locale") is None
    assert after == before
    assert config.get_settings().auth_password_enabled is True          # the running settings kept too


async def test_the_open_default_admin_sets_the_default_and_inherits_it_across_deployment_types(
        live, supported, config_file, monkeypatch):
    client = live.client
    for deployment in ("standalone", "server"):
        monkeypatch.setattr(config, "_settings", config.AppSettings(deployment_type=deployment))
        tag = "de" if deployment == "standalone" else "ar"
        assert (await client.put(DEFAULT, json={"locale": tag})).json() == {"locale": tag, "configured": tag}
        assert config.get_settings().deployment_type == deployment
        assert (await client.get(OWN)).json() == said(tag, None, tag)
        assert _projection((await client.get(SCRIPT)).text)["locale"] == tag
    assert await _stored(DEFAULT_ADMIN_ID) is None


async def test_the_activated_manifest_changes_no_one_and_keeps_each_choice_its_owners(live, config_file):
    """On the repository's own manifest (no fixture): activation alone writes nothing -- a fresh
    account and the default are English and unset -- and with a German default an account's
    explicit French is its own, an account without one inherits, and only an Admin sets it."""
    client, as_ = live.client, live.as_
    alice, bob = live.people["alice"].id, live.people["bob"].id
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("en", None)
    assert (await client.get(DEFAULT, headers=as_("admin"))).json() == {"locale": "en", "configured": None}
    assert await _stored(bob) is None and _saved(config_file)["default_locale"] is None

    assert (await client.put(OWN, headers=as_("alice"), json={"locale": "fr"})).json() == said("fr", "fr")
    assert (await client.put(DEFAULT, headers=as_("admin"), json={"locale": "de"})).json() == {"locale": "de", "configured": "de"}
    assert (await client.get(OWN, headers=as_("alice"))).json() == said("fr", "fr", "de")      # another account's choice: untouched
    assert (await client.get(OWN, headers=as_("bob"))).json() == said("de", None, "de")        # inherits
    assert (await client.get(OWN, headers=as_("admin"))).json() == said("de", None, "de")
    assert _projection((await client.get(SCRIPT, headers=as_("bob"))).text)["catalog"].startswith("/i18n/de.js?v=")
    for name in ("alice", "reader", "integration"):
        assert (await client.put(DEFAULT, headers=as_(name), json={"locale": "ar"})).status_code == 403, name
    assert (await client.put(DEFAULT, json={"locale": "ar"})).status_code == 401
    assert _saved(config_file)["default_locale"] == "de" and await _stored(alice) == ("fr", None) and await _stored(bob) is None
