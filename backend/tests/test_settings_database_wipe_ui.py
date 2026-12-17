"""Data & Maintenance: the terminal Settings page contract.

Event Logging, Backups & Retention and Database Reset Controls in the canonical Settings
grammar -- the operational actions in the card's own right-aligned header rail,
the one setting each card is about as a centred bordered island, the policy
numbers behind the canonical disclosure as compact tuning cells, and every
editable control committed by the canonical field-persistence owner.

Nothing here is a Maintenance invention. Each assertion names the shared
primitive the page reuses, so a lookalike built beside one of them fails.
"""
import re
from pathlib import Path

from i18n_node import english, says


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "frontend" / "static"
RUNTIME = STATIC / "ui-settings-page.js"   # the one Settings owner emits this markup
STYLE = STATIC / "ui-settings-maintenance-wipe.css"
MODAL = STATIC / "ui-settings-modal.js"
MANAGER = STATIC / "ui-settings-backup-manager.js"   # the one Backups manager state owner


def source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def panel() -> str:
    js = source(RUNTIME)
    return js[js.index("  function maintenancePanel(s) {"):js.index("  function panel(name, body)")]


# ── Backups & Retention header rail ────────────────────────────────────────

def test_both_backup_actions_live_in_the_card_header_rail_in_order():
    body = panel()
    # From 780px the rail; below 780px the same two actions in one Backups
    # menu (headerActionsMenu), which clones them.
    rail = body[body.index("action: headerActionsMenu(say('settings.backups.title'), say('settings.backups.menu'),"):body.index("</label>`),")]
    assert rail.index('data-action="backups"') < rail.index('data-action="run-backup"')
    assert rail.index('data-action="run-backup"') < rail.index('data-setting="backup_enabled"')
    # Quiet/secondary for the manager, the existing positive treatment for the act.
    assert '<button class="btn btn-ghost btn-sm" type="button" data-action="backups"' in rail
    # (1.0.14: the words are the catalog's, keyed where they are drawn.)
    assert "${keyed(say('settings.backups.menu'), {'data-menu-label': say('settings.backups.management')})} data-menu-closes>" in rail
    assert [english("settings.backups.menu"), english("settings.backups.management")] == ["Backups", "Backup Management"]
    assert "List Backups" not in source(RUNTIME)
    assert ('class="btn btn-sm dp-settings-run-backup-success" type="button" data-action="run-backup"'
            "${keyed(say('settings.backups.run'))}>") in rail and english("settings.backups.run") == "Run Backup"


def test_run_backup_now_and_the_old_body_action_row_are_gone():
    js = source(RUNTIME)
    assert "Run Backup Now" not in js
    for retired in ("dp-settings-backups-actions", "dp-settings-backup-list\"",
                    "dp-settings-result-list", "dp-settings-result-row",
                    "byId('dp-settings-backup-list')"):
        assert retired not in js, retired
    assert "dp-settings-backups-actions" not in source(STYLE)


def test_backups_retention_header_copy_and_enable_control_are_locked():
    js = source(RUNTIME)
    assert says(js, "Backups & Retention")
    # The event journal has no retention: only backups and snapshots do.
    assert says(js, "Configure automated backups and retention for backups and statistics snapshots.")
    header = js.split("dp-settings-backups-header-toggle", 1)[1].split("</label>", 1)[0]
    # A card-header toggle shows no "Enable" word; its name says what it enables.
    assert 'data-setting="backup_enabled"' in header and "{'aria-label': say('settings.backups.enable')}" in header
    assert english("settings.backups.enable") == "Enable Backups & Retention"
    assert ">Enable<" not in header
    assert "dpBackupsRetentionPolished" not in js


# ── The Backups manager ─────────────────────────────────────────────────────

def test_settings_only_opens_the_one_backups_manager_owner():
    """The Settings page settles its writes and hands over; it holds no backup
    inventory, fetches none and mutates none."""
    js = source(RUNTIME)
    opener = js[js.index("  async function openBackups() {"):js.index("  /* The destructive reset.")]
    assert "await settlePendingWrites();" in opener
    assert "window.DPBackupManager?.open()" in opener
    assert "/admin/backups" not in js
    assert "async function listBackups(" not in js


def test_the_backups_manager_is_one_state_owner_in_the_shared_dialog_shell():
    manager = source(MANAGER)
    assert manager.count("window.DPBackupManager = Object.freeze({open});") == 1
    # The ONE canonical dialog owner composes the shell, the close control and
    # the footer; the manager declares its actions and never builds a footer.
    assert "window.DPSettingsModal.open({" in manager
    assert "dismiss: true," in manager and "closeControl: true," in manager
    for label in ("Add Backup", "Save Backup", "Restore Backup"):
        assert says(manager, label), label
    assert "dp-modal-footer" not in manager
    # One inventory reader: every refresh goes through load().
    assert manager.count("request('GET', INVENTORY") == 2  # open() + load()
    # Application terminology, never transport terminology.
    # (The product's own name, DownloadPulse, is not transport terminology.)
    for word in ("Upload", "Download", "Import Backup", "Export Backup", "Server Storage", "Remote Backup"):
        assert word not in manager.replace("DownloadPulse", ""), word
    # Single-checkmark selection, never radio buttons, never multi-select.
    assert 'type="checkbox"' in manager and 'type="radio"' not in manager
    assert "state.selected = state.selected === id ? '' : id;" in manager
    # Bounded and internally scrollable, in the page's own material.
    css = source(STYLE)
    bounds = css.split(".dp-backup-table-wrap {", 1)[1].split("}", 1)[0]
    assert "max-height:" in bounds
    assert "overflow: auto;" in bounds
    assert ".dp-settings-backup-list" not in css


def test_the_shared_dialog_owner_composes_the_dismiss_only_footer_itself():
    """A read-only dialog has nothing to accept. That footer is composed by the
    one dialog owner, never by a client hiding a control it does not own."""
    modal = source(MODAL)
    assert "const dismissOnly = spec.dismiss === true;" in modal
    assert "${dismissOnly ? '' : `<button class=\"btn ${acceptClass}\" type=\"button\" data-modal-accept></button>`}" in modal
    # Every other consumer is untouched: accept still exists and still settles;
    # only a dialog that declares an ``onAccept`` guard may keep itself open.
    assert "if (accept) accept.addEventListener('click', () => { void requestAccept(); });" in modal
    assert "if (typeof spec.onAccept !== 'function') { settle(true); return; }" in modal
    assert "entry.accept && !entry.accept.disabled" in modal


# ── The Backup Folder island ───────────────────────────────────────────────

def test_backup_folder_is_the_centred_bordered_island_with_browse_inside_the_field():
    body = panel()
    island = body[body.index('<div class="dp-settings-backup-folder-island dp-settings-help-slot">'):body.index("${omitted('backup-additional-settings') ? '' : disclosureSection(")]
    assert "directoryField('backup_folder', say('settings.backups.folder')" in island and english("settings.backups.folder") == "Backup Folder"
    assert says(island, "Choose where DownloadPulse stores database and configuration backups.")
    # Title-over-Hint left + control right, centred against it: the shared
    # inline-field grammar. Browse INSIDE the field: the shared embedded action.
    assert "inline: true, embedAction: true" in island
    assert "browseAction: 'browse-backup-folder'" in island
    # Exactly one Browse for this field, and it is the embedded one.
    assert body.count("browse-backup-folder") == 1

    css = source(STYLE)
    geometry = css.split("#view-settings .dp-settings-backup-folder-island {", 1)[1].split("}", 1)[0]
    assert "width: 70%;" in geometry
    assert "margin-inline: auto;" in geometry
    assert "border: 1px solid var(--dp-divider);" in geometry
    assert "border-radius: 12px;" in geometry


def test_the_backup_folder_field_reserves_room_so_the_path_cannot_run_under_browse():
    """`.dp-action-field` composes control and action as SIBLINGS inside one
    field border, so the text physically ends where the button begins. This is
    the universal field language, not a Maintenance rule."""
    language = (STATIC / "ui-universal-language.css").read_text(encoding="utf-8")
    assert ".dp-action-field" in language
    js = source(RUNTIME)
    embedded = js.split("function embeddedActionField(control, action, className", 1)[1].split("}", 1)[0]
    assert 'class="dp-action-field' in embedded


# ── The disclosure and the five policy settings ────────────────────────────

def test_the_disclosure_is_the_canonical_one_with_the_exact_label():
    body = panel()
    assert "disclosureSection(say('settings.backups.additional'), 'backup-retention'," in body
    assert english("settings.backups.additional") == "Additional Backup & Retention Settings"
    js = source(RUNTIME)
    # The ONE disclosure component, exposing expanded/collapsed state.
    section = js.split("function disclosureSection(title, key, body, expanded = false, shortTitle = '')", 1)[1]
    assert "settingsDisclosure(bodyId, open, title, persistKey)" in section.split("\n  }", 1)[0]
    assert 'aria-expanded="${expanded}"' in js


def test_all_five_remaining_settings_moved_inside_using_the_compact_cell_treatment():
    body = panel()
    start = body.index("${omitted('backup-additional-settings') ? '' : disclosureSection(")
    disclosure = body[start:body.index("    `, {", start)]
    # The #2 compact treatment from Downloads -> Disk Space & Recovery: the same
    # collection and the same relationship primitive, not a lookalike grid.
    assert "tuningCells(" in disclosure
    assert disclosure.count("tuningGroup(") == 2
    order = [
        "input('backup_interval_hours', say('settings.backups.interval')",
        "input('backup_keep_days', say('settings.backups.keep_days')",
        "input('backup_max_retained', say('settings.backups.max_retained')",
        "input('stats_snapshot_interval_minutes', say('settings.backups.snapshot_interval')",
        "input('stats_snapshot_keep_days', say('settings.backups.snapshot_keep_days')",
    ]
    assert [english(f"settings.backups.{key}") for key in ("interval", "keep_days", "max_retained", "snapshot_interval", "snapshot_keep_days")] == [
        "Backup Interval", "Backup Retention", "Maximum Retained Backups", "Statistics Snapshot Interval", "Statistics Snapshot Retention"]
    positions = [disclosure.index(call) for call in order]
    assert positions == sorted(positions)
    # The backup triple and the snapshot pair are grouped. The event journal
    # is kept indefinitely: no event-log retention setting exists any more.
    first, second = [m.start() for m in re.finditer(r"tuningGroup\(", disclosure)]
    assert first < positions[0] < positions[1] < positions[2] < second < positions[3] < positions[4]
    assert "events_keep_days" not in source(RUNTIME)


def test_the_five_settings_keep_every_unit_range_and_hint_they_had():
    disclosure = panel()
    expected = (
        ("backup_interval_hours", "min: 1, max: 168", "hours",
         "Set how often an automatic backup is created."),
        ("backup_keep_days", "min: 1, max: 365", "days",
         "Delete backup files older than the configured number of days."),
        ("backup_max_retained", "min: 1, max: 365", "backups",
         "Keep at most this many backups. Older excess backups are removed even when they are within the "
         "retention period."),
        ("stats_snapshot_interval_minutes", "min: 0, max: 1440", "minutes",
         "How often DownloadPulse saves a record of download activity and statistics from the previous 24 hours "
         "to its internal database. These snapshots are not sent as reports."),
        ("stats_snapshot_keep_days", "min: 1, max: 365", "days",
         "How many days DownloadPulse keeps its saved statistics snapshots before automatically deleting older "
         "records. Snapshots are stored internally and are not currently viewable in the interface."),
    )
    for key, bounds, unit, hint in expected:
        cell = disclosure.split(f"input('{key}'", 1)[1].split("}),", 1)[0]
        assert "type: 'number'" in cell, key
        assert bounds in cell, key
        assert says(cell, hint), key
        # The unit is carried by the shared number field itself ([-] value unit
        # [+], numberStepper), which is why the title no longer has to repeat it
        # in parentheses.
        assert f"unit: say('settings.unit.{unit}')" in cell and english(f"settings.unit.{unit}") == unit, key
    for verbose in ("(Hours Between Backups)", "(Days to Keep)", "(Minutes Between Snapshots)"):
        assert verbose not in source(RUNTIME), verbose


# ── Event Logging ──────────────────────────────────────────────────────────

def test_event_logging_is_the_first_card_with_the_family_chip_and_one_page_size_island():
    body = panel()
    # Easy omits Event Logging and Database Reset Controls (Advanced keeps the order).
    assert "return (omitted('event-logging') ? '' : eventLogging) + backups + (omitted('database-reset') ? '' : reset);" in body
    card = body[body.index("const eventLogging = card(say('settings.events.title'),"):body.index("const backupEnabledId")]
    # The standard Data & Maintenance chipblock, with the Lucide file-text glyph.
    assert "titlePrefix: familyIcon('maintenance', 'file-text')" in card
    assert "headerCenter: say('settings.events.copy')" in card
    assert english("settings.events.copy") == "Configure how many activity log entries are displayed per page."
    # Nothing on the right: no Test, action, toggle or Enable.
    assert "headerAction" not in card and "action:" not in card and "toggle(" not in card
    # Exactly one centred island: the one page-size selector beside the one
    # Recorded Events reading, which is read-only and never persisted.
    # One bounded Settings island (fitIslands stacks it when its row wraps).
    assert card.count('class="dp-settings-event-logging-island dp-settings-island"') == 1 and card.count("selectField(") == 1
    assert ("${input('event_journal_recorded', say('settings.events.recorded'), recordedEventsText(), {\n"
            "          inline: true, commit: false, readonly: true,\n"
            "          hint: say('settings.events.recorded_hint'),") in card
    assert [english("settings.events.recorded"), english("settings.events.recorded_hint")] == [
        "Recorded Events", "Total events retained in the activity journal."]
    assert "event_journal_recorded" not in source(RUNTIME).split("const COMMIT_FIELDS", 1)[1].split("});", 1)[0]
    assert ("selectField('activity_log_page_size', say('settings.events.page_size'), s.activity_log_page_size ?? 100,\n"
            "          [50, 100, 250].map(count => [count, say('settings.events.count', {count})]),\n"
            "          say('settings.events.page_size_hint'),") in card
    assert english("settings.events.page_size") == "Activity Log Page Size"
    assert english("settings.events.page_size_hint") == "Number of events displayed per page in the Activity Log."
    assert english("settings.events.count") == "{count, plural, one {{count} event} other {{count} events}}"
    row = re.search(r"^    activity_log_page_size: \{(.+)\},$", source(RUNTIME), re.M).group(1)
    assert "scope: 'settings-document'" in row and "commit:" not in row  # the changed-blur boundary
    glyph = source(STATIC / "icons" / "lucide" / "file-text.svg")
    assert 'stroke="#6366F1"' in glyph
    # The Backup Folder island's own geometry, extended -- not a second layout.
    css = source(STYLE)
    assert "#view-settings .dp-settings-event-logging-island,\n#view-settings .dp-settings-backup-folder-island {" in css


# ── Database Reset Controls ────────────────────────────────────────────────

def test_database_reset_card_copy_and_operator_order_are_locked():
    js = source(RUNTIME)

    assert says(js, "Database Reset Controls")
    assert says(js, "Configure database safeguards. Perform a destructive database reset when required.")
    assert says(js, "Database Reset is Destructive")
    assert says(js, (
        "Processing is paused automatically for the reset and returned to its previous state afterwards. "
        "A safety backup is always created first; the reset is aborted if it fails."
    ))
    # The safety backup is mandatory: there is no control that could skip it.
    assert "Backup Database Before Reset" not in js
    assert "db_backup_before_wipe" not in js
    assert says(js, "Allow Database Reset")
    assert says(js, "Unlock the database reset action.")
    assert '''data-action="wipe-database"${keyed(say('settings.reset.action'))}>''' in js and english("settings.reset.action") == "Reset Database"
    row = js.split('<div class="dp-settings-database-wipe-row dp-settings-island">', 1)[1]
    assert row.index("'db_wipe_enabled'") < row.index('data-action="wipe-database"')
    assert "Database Destructive Actions" not in js and "dpWipeControlsPolished" not in js


def test_a_deliberate_spacer_separates_the_warning_from_the_controls():
    body = panel()
    caution = body.index('class="dp-settings-caution"')
    spacer = body.index('class="dp-settings-database-reset-spacer"')
    controls = body.index('class="dp-settings-database-wipe-row ')
    assert caution < spacer < controls
    # Layout, not content: nothing for assistive technology to read.
    assert '<div class="dp-settings-database-reset-spacer" aria-hidden="true"></div>' in body
    height = source(STYLE).split("#view-settings .dp-settings-database-reset-spacer {", 1)[1].split("}", 1)[0]
    assert "height:" in height


def test_the_reset_controls_are_one_centred_bordered_island():
    css = source(STYLE)
    island = css.split("#view-settings .dp-settings-database-wipe-row {", 1)[1].split("}", 1)[0]
    assert "display: flex;" in island
    assert "justify-content: center;" in island
    assert "width: max-content;" in island
    assert "margin-inline: auto;" in island
    assert "border: 1px solid var(--dp-divider);" in island
    assert "border-radius: 12px;" in island
    # Never thrown to opposite edges, and never a full-width band.
    assert "space-between" not in island
    assert "max-width: min(100%, 980px);" in island
    # The toggle treatment itself is unchanged.
    toggle = css.split("#view-settings .dp-settings-database-wipe-row > .dp-settings-toggle {", 1)[1].split("}", 1)[0]
    assert "display: flex;" in toggle and "gap: 14px;" in toggle and "width: fit-content;" in toggle
    stack = css.split("#view-settings .dp-settings-database-wipe-row .toggle-info {", 1)[1].split("}", 1)[0]
    assert "flex-direction: column;" in stack and "align-items: flex-start;" in stack
    action = css.split("#view-settings .dp-settings-database-wipe-action .btn {", 1)[1].split("}", 1)[0]
    assert "width: auto;" in action


def test_reset_safety_is_unchanged_and_only_the_stale_apply_copy_moved():
    js = source(RUNTIME)
    wipe = js[js.index("  async function wipeDatabaseClean(button) {"):js.index("  /* Erasing a stored credential")]
    # The action settles pending writes, then reads CANONICAL truth.
    assert "await settlePendingWrites();" in wipe
    assert "if (!state.settings?.db_wipe_enabled) {" in wipe
    # Destructive confirmation and typed phrase remain; the wipe owns its own
    # pause, so the operator is told it happens rather than asked to do it.
    assert "window.DPSettingsModal.confirm({" in wipe
    assert "typedPhrase: 'WIPE'," in wipe
    assert "tone: 'danger'," in wipe
    assert "Processing must be paused" not in wipe
    assert says(wipe, "DownloadPulse pauses processing for the wipe and returns it to its previous state afterwards")
    assert says(wipe, "creates a safety backup first; if the backup fails, nothing is wiped.")
    assert "request('POST', '/admin/database/wipe', {confirm: true}, 60000)" in wipe
    assert "notify(t('settings.reset.done'), 'success');" in wipe and english("settings.reset.done") == "Database wiped. Pre-wipe backup created."
    # The one stale sentence -- and only it -- was corrected.
    assert "Apply" not in wipe
    assert says(wipe, "Turn on 'Allow Database Reset' before resetting the database")


# ── Persistence and operational actions ────────────────────────────────────

def test_every_maintenance_action_settles_pending_writes_before_it_runs():
    js = source(RUNTIME)
    assert "const settlePendingWrites = () => window.DPSettingsPersistence.settle(root());" in js
    for start, end in (
        ("  async function browseDirectory(purpose) {", "  async function runBackup(button) {"),
        ("  async function runBackup(button) {", "  /* The Backups manager belongs to its one state owner"),
        ("  async function openBackups() {", "  /* The destructive reset."),
        ("  async function wipeDatabaseClean(button) {", "  /* Erasing a stored credential"),
    ):
        action = js[js.index(start):js.index(end)]
        assert "await settlePendingWrites();" in action, start
    # Browse reaches the picker through that one settling owner, not directly.
    assert "action === 'browse-backup-folder') void browseDirectory('backup')" in js


def test_the_shared_toggle_composer_declares_its_commit_class():
    """Both reset booleans are rendered by the shared toggle composer, so the
    composer -- not this page -- is what enrols them with the persistence
    owner. A toggle whose key is undeclared still renders exactly as before."""
    js = source(RUNTIME)
    composer = js.split("  function toggle(key, label, detail, value, extraClass = '') {", 1)[1].split("\n  }", 1)[0]
    assert "${commitAttributes(key)}" in composer


def test_download_engine_activity_reuses_the_database_reset_caution():
    """DP 1.0.13 cleanup: the Download Engine Activity warning IS the Database
    Reset caution -- same class, same two-line hierarchy -- and its own rule
    states only placement, never a second warning material."""
    js = source(RUNTIME)
    work = js[js.index("  function executorWorkCard() {"):js.index("  // --- Downloads ---")]
    assert ('<div class="dp-settings-caution dp-executor-work-context">\n'
            "            <b${keyed(say('settings.engine_activity.caution_title'))}>${html(t('settings.engine_activity.caution_title'))}</b>\n"
            "            <span${keyed(say('settings.engine_activity.caution'))}>${html(t('settings.engine_activity.caution'))}</span>\n"
            '          </div>') in work
    assert english("settings.engine_activity.caution_title") == "This is an advanced recovery surface."
    assert english("settings.engine_activity.caution") == \
        "Use Downloads for normal management. These controls are only for troubleshooting or recovery."
    assert "Use Downloads for normal management, and these controls" not in js
    css = source(STATIC / "ui-settings-executor-work.css")
    context = css.split("#view-settings .dp-executor-work-context {", 1)[1].split("}", 1)[0]
    for material in ("border", "background", "color", "font", "padding", "radius"):
        assert material not in context, material
