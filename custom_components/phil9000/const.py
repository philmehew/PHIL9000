"""Constants for PHIL9000.

Pure module — must not import Home Assistant (guarded by tests/test_purity.py).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

DOMAIN = "phil9000"

# The integration's version, straight from the manifest: stamping it on the
# panel JS URL (?v=…) means a browser can never keep serving a panel from a
# previous release after an update.
VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]

# Services
SERVICE_CONFIRM_BEHAVIOUR = "confirm_behaviour"
SERVICE_DISMISS_BEHAVIOUR = "dismiss_behaviour"
SERVICE_RUN_ANALYSIS = "run_analysis"

# Entity domains worth observing (config-flow picker). Chosen to cover
# presence, activity and controllable-device signals while leaving out
# system/utility domains that would bury the list (update, firmware, sun...).
# The ``button`` domain is deliberately absent: pressing a button entity never
# changes its state (it stays "unknown"; the press is a button.press event on
# the bus), so a state-change pipeline could not observe it. Presses arrive via
# the observable ``event`` domain (event entities: buttons, remotes, timers)
# and through the ``input_button`` helper — whose state is the last press time.
OBSERVABLE_DOMAINS = frozenset(
    {
        "appliance",
        "binary_sensor",
        "climate",
        "cover",
        "device_tracker",
        "event",
        "fan",
        "humidifier",
        "input_boolean",
        "input_button",
        "input_select",
        "light",
        "lock",
        "media_player",
        "person",
        "sensor",
        "switch",
    }
)

# Preselected in the config flow: the signals most households want first.
DEFAULT_OBSERVABLE_DOMAINS = frozenset(
    {"binary_sensor", "device_tracker", "light", "person", "switch"}
)

# Human labels for the domain picker (value -> label).
OBSERVABLE_DOMAIN_LABELS = {
    "appliance": "Appliances",
    "binary_sensor": "Binary sensors (motion, doors, presence)",
    "climate": "Climate",
    "cover": "Covers (blinds, garage)",
    "device_tracker": "Device trackers (phones, tags)",
    "event": "Buttons & remotes (press events)",
    "fan": "Fans",
    "humidifier": "Humidifiers",
    "input_boolean": "Helper toggles (on/off switches)",
    "input_button": "Helper buttons (presses)",
    "input_select": "Helper dropdowns (menus)",
    "light": "Lights",
    "lock": "Locks",
    "media_player": "Media players",
    "person": "People",
    "sensor": "Sensors (temperature, power, ...)",
    "switch": "Switches",
}

_LABEL_HINT_RE = re.compile(r"^(.*?)\s*\(([^)]*)\)$")


def domain_label_parts(domain: str) -> tuple[str, str]:
    """Split a domain label into display text and its parenthesized hint.

    ``"Binary sensors (motion, doors, presence)"`` → ``("Binary sensors",
    "motion, doors, presence")``. Compact labels suit checklists; the hint
    belongs in a tooltip. Labels without a bracketed part return it whole
    with an empty hint.
    """
    full = OBSERVABLE_DOMAIN_LABELS.get(domain, domain)
    match = _LABEL_HINT_RE.match(full)
    return (match.group(1), match.group(2)) if match else (full, "")


# Config entry data
CONF_ENTITIES = "entities"
# Entry data: domains and/or entity ids to observe; excluded drops entities
# from whole-domain subscriptions ("never observe these").
CONF_EXCLUDE_ENTITIES = "exclude_entities"

# Config entry options
OPTION_AGENT_ID = "agent_id"
# Master switch for every AI feature: nightly/manual analysis and the Record
# proposal flow. Defaults to True so entries saved before this option exist
# keep their current (AI-enabled) behaviour.
OPTION_AI_ENABLED = "ai_enabled"
OPTION_NOTIFY_ENTITY = "notify_entity"
OPTION_ANALYSIS_ENABLED = "analysis_enabled"
OPTION_ANALYSIS_DAYS = "analysis_days"
# Full override of the LLM prompt template ({summary}, {known}, {cap}).
# Blank = the built-in template in analyser.py.
OPTION_CUSTOM_PROMPT = "custom_prompt"

# Behaviour definitions live in <HA config>/phil9000/behaviours.yaml
CONFIG_DIR = DOMAIN
BEHAVIOURS_FILE = "behaviours.yaml"

# Registry of automations PHIL9000 created natively in HA.
NATIVE_AUTOMATIONS_FILE = "native_automations.yaml"

# Ring buffer of recent analysis runs shown in the panel (newest last).
ANALYSIS_LOG_FILE = "analysis_log.yaml"
ANALYSIS_LOG_LIMIT = 50
# The recording in progress (triggers/actions/notes/proposal), so an HA
# restart mid-recording does not lose the user's demonstration.
RECORDING_FILE = "recording.yaml"
# Rolling buffer of button/remote event firings. Events are not state
# changes, so the states recorder never holds them; PHIL9000 keeps its own
# recent history for the activity feed, detection evidence and LLM digest.
EVENT_RING_FILE = "events_ring.yaml"
EVENT_RING_LIMIT = 1000
# Occurrence-counter saves are debounced: a noisy candidate can bump
# counters on every match, and behaviours.yaml need not rewrite that often.
SAVE_DEBOUNCE_SECONDS = 30

# hass.data flag: static assets + sidebar panel registered this run
UI_REGISTERED_FLAG = f"{DOMAIN}_ui_registered"
# hass.data flag: static path registered this run (the panel step may still
# have failed — HA rejects re-registering a duplicate path, so the retry
# must know the path step is already done; review #5 F10)
UI_STATIC_FLAG = f"{DOMAIN}_ui_static"
# Static URL for the panel JS (served from custom_components/phil9000/frontend)
STATIC_URL_PATH = f"/{DOMAIN}_static"
PANEL_URL_PATH = DOMAIN
PANEL_WEBCOMPONENT = "phil9000-panel"

# Service and websocket payload keys
ATTR_BEHAVIOUR_ID = "behaviour_id"

# Shared user-facing text and tables that must agree across modules.

# ISO weekday names: index = weekday() - 1, Monday first. The pattern
# compiler, the validator's weekday normalisation and the authoring prompt
# all read this one tuple — a learned window must compile the way it was
# prompted and validated.
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def weekday_name(day: object) -> str | None:
    """ISO weekday number (Mon=1 … Sun=7) as the lower-case name above, or
    None when out of range. The one guarded mapping the compiler and the
    validator share (their outputs must agree with each other and with the
    prompt); a hand-built 0/8 or bool is dropped, never mis-indexed.
    """
    if isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 7:
        return WEEKDAY_NAMES[day - 1]
    return None


# The one default a pattern step waits between steps — BehaviourStep's
# dataclass default, the analysis reply parser and the prompt all read it.
DEFAULT_STEP_GAP_SECONDS = 300

# Default re-trigger guard for proposals and stored behaviours; the same
# extraction shape DEFAULT_STEP_GAP_SECONDS got (review #8 F10) — the 3600
# literal used to sit at four sites across three modules.
DEFAULT_COOLDOWN_SECONDS = 3600

# Shared length caps: display names, descriptions and quoted model replies
# are truncated to the same widths wherever they are stored or shown.
NAME_LIMIT = 120
DESCRIPTION_LIMIT = 500
# The free-form notes boxes on the record and refine cards (the panel's
# own input limit — validation, not output truncation, but pinned here
# so panel and validators cannot drift, review #8 F10).
NOTES_LIMIT = 2000


def truncate_name(text: str) -> str:
    """Strip and cap a display name. Use everywhere — the [:120] literal
    must appear only here, so a future edit cannot drift it (review #7, rule 3).

    Behaviour note (review #7 verification): some former call sites truncated
    without stripping first (pattern_native title/message, analyser name);
    consolidating through this helper added .strip() at those sites. Display
    strings should never carry leading/trailing whitespace, so the change is
    deliberate — flagged here per rule 5.
    """
    return text.strip()[:NAME_LIMIT]


def truncate_description(text: str) -> str:
    """Strip and cap a description. Same no-drift rule as truncate_name."""
    return text.strip()[:DESCRIPTION_LIMIT]


REPLY_LIMIT = 500
# How much of a model reply is quoted back in not-YAML/not-JSON errors.
REPLY_HEAD_LIMIT = 160
# How much of the previous reply the repair prompt restates (review #8 F10).
REPAIR_PREVIOUS_LIMIT = 800
# Cap for a recording proposal's reply once the [actual: …] grounding tail
# is appended — a wider budget than a plain reply, deliberately its own
# constant rather than a REPLY_LIMIT multiple (review #8 F10).
GROUNDING_REPLY_LIMIT = 900

# The stand-in action a placeholder automation calls until the user refines
# it into real ones; the validator tolerates the service not existing.
PLACEHOLDER_SERVICE = "persistent_notification.create"

# How much of a summarise_automation() join is kept as a fallback description
# when the proposal carries none (the one truncation literal outside the
# truncate_* helpers — named so it is never a naked number in review).
SUMMARY_FALLBACK_LIMIT = 300

# The placeholder name for a recorded proposal whose model chose none. It is
# never compared as a sentinel once staged: the staged proposal carries an
# explicit name_defaulted marker, so a user genuinely naming their routine
# "Recorded routine" keeps it through Create (review #8 F5).
RECORDED_ROUTINE_FALLBACK = "Recorded routine"

# When the nightly analysis runs (household-local time).
NIGHTLY_HOUR = 3
NIGHTLY_MINUTE = 30

# The tail shared by the agent-configuration errors (empty/non-JSON/non-YAML
# replies): one wording wherever the model itself is misconfigured.
AGENT_TUNING_HINT = "check the agent's model and max-tokens settings"

# The runtime is gone (entry unloaded) — service handlers and the websocket
# API answer with this exact string.
NOT_LOADED = "PHIL9000 is not loaded"

# Shown on a preview whose compiled automation only announces (no actions
# yet): the compiler's note and the panel's preview derive the same line.
NO_ACTIONS_NOTE = (
    "no actions are defined yet — it announces the detection instead; "
    "press Refine after creating to give it real actions"
)
