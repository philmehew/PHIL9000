# PHIL9000

A Home Assistant integration that learns a household's behaviour by deriving patterns from
sensor data — observe first, ask questions, and (once you confirm) act with pure Python.

Status: **learned patterns are native automations** — the nightly analysis proposes
candidate patterns, and confirming one (or teaching one by demonstration) compiles
or writes a real Home Assistant automation: Home Assistant runs it, with traces, an
enable switch and a hit counter in PHIL9000's panel. Detection by the bundled engine
retired in v0.17.0 (the migration and design docs were kept during that work and are
part of the git history from v0.17.0 and earlier).

## Layout

Everything ships inside the integration folder, because that is all HACS copies to the
user's `config/`:

- `custom_components/phil9000/` — the integration (refactor 2.x layout).
  - Pure core, **no Home Assistant imports** (guarded by `tests/test_purity.py`):
    `models.py`, `yaml_store.py`, `const.py`, `activity.py`, `subscriptions.py`,
    `pattern_native.py`, `learned.py`, `proposal.py`, `authoring.py`,
    `automation_validate.py`, `presses.py`, `support.py`.
  - Thin HA adapter (HA imports function-local or TYPE_CHECKING-guarded):
    `__init__.py` (setup/unload/services), `runtime.py`, `events.py`,
    `config_flow.py`, `websocket_api.py` + `ws_recording.py` + `ws_native.py`,
    `agent.py`, `history.py`, `analysis_log.py`, `passes.py`, `analysis.py`
    (the façade the panel routes through), `conversion.py`,
    `automation_writer.py`, `device_triggers.py`, `frontend/panel.js`,
    `manifest.json`, `strings.json`, `services.yaml`, `translations/`.
  - `analyser.py`, `recording.py`, `prompts.py` and
    `automation_presentation.py` are also pure: the reply contract, the
    teaching-session model and the prompt/presentation halves.

- `tests/` — pure unit tests (run without Home Assistant) plus adapter smoke tests
  using `pytest-homeassistant-custom-component` (dev-only dependency).

- `main.py` — standalone demo: replays a synthetic week through the `support.replay`
  audit (the deterministic history checker) and prints the real-vs-phantom verdict.

Learned behaviours persist as **YAML** in `<HA config>/phil9000/behaviours.yaml` —
user-editable and versionable. Observation data itself stays in HA's recorder.

## Installing in Home Assistant

1. Add this repository as a HACS custom repository (type: *Integration*), or copy
   `custom_components/phil9000/` into your HA config directory.
2. Restart Home Assistant, then add PHIL9000 under *Settings → Devices & Services* and
   pick the entities to observe.

## Using it

- PHIL9000 observes the entities you selected and tallies matches. **Candidates never act.**

- A **PHIL9000 sidebar panel** shows a live **Recent activity** feed (the last 7 days,
  up to 1000 real
  state changes on observed entities, read from Home Assistant's recorder — HA's single
  central activity log; transitions to/from `unavailable`/`unknown` — restart and
  reconnect bookkeeping — are filtered out), plus learned behaviours with
  confidence, steps, schedule and
  last-fired evidence. From the panel you can confirm, dismiss, reopen, **rename**, edit
  actions, and press **Analyse now** to run the LLM pass immediately (websocket
  commands `phil9000/behaviours`, `phil9000/activity`, `phil9000/subscribe_activity`,
  `phil9000/run_analysis`, `phil9000/set_status`, `phil9000/set_name`,
  `phil9000/set_actions`).

- **Buttons and remotes are real triggers.** Tick the **Buttons & remotes (press
  events)** domain (off by default) and PHIL9000 listens for Home Assistant *event
  entities* — Zigbee2MQTT/ZHA/Shelly buttons, doorbells — whose presses never touch
  the state machine. Each firing appears in the feed as `🔘 fired toggle`, is
  recordable as a trigger step (the event type is the step's state, so single/double/
  hold are distinct triggers), and reaches the nightly LLM digest too. Event firings
  don't live in HA's states recorder, so PHIL9000 keeps its own rolling history
  (`phil9000/events_ring.yaml`, last 1000 firings) for the feed and the digest.
  Chatty producer (a camera's motion events, a wake word)? Mute its entity with ⊘ —
  muting hides the history it left behind as well.
  **Legacy device-trigger buttons work too, with no setup at all**: remotes that
  deliver presses through HA's device-trigger platform instead of event entities
  (MQTT/Zigbee2MQTT remotes paired before event entities existed, older ZHA/deconz)
  are attached at startup exactly the way automations attach to them, and each press
  arrives as `event.<device>_action` (MQTT-style) or `event.<device>_<button>` —
  same feed, same Record capture, same engine. Nothing per-button to configure;
  enabling an integration's native event entities simply retires the synthesized
  name. Only press-like triggers are attached (no `turned_on`/`changed_states`
  duplication of plain state changes, and virtual `button.*` entities — update
  install, identify — are never treated as presses).

- **Noisy entity? Mute it.** Every activity row has a ⊘ button: the entity is added to
  the integration's exclusion list (persisted), stops being observed immediately — no
  feed rows, no behaviour steps, no LLM digest lines — and the change applies *in
  place*, without a config-entry reload, so the live feed keeps streaming. Use
  **Pause** next to the feed title when rows scroll past too fast: live rows buffer
  (the button counts them) until you hit **Resume**.

- **Domains and Entities panels**, side by side to the right of the activity feed:
  a **domain subscription checklist** (tick whole entity types on/off, live, no reload)
  and a searchable list of *every* entity with a checkbox (tick to observe: unmute or
  add explicitly; untick to mute). `added` and `muted` chips show why each entity is in
  its current state. Observation is managed **entirely from the panel** — the
  integration settings only hold the analysis/notify options.
  (`phil9000/monitoring`, `phil9000/set_observed`, `phil9000/set_domains`,
  `phil9000/mute_entity`, `phil9000/unmute_entity`)

- When a candidate pattern is first seen you also get a nudge (via the `notify` entity
  from the options, otherwise a persistent notification) with the pattern and its id.

- You can also confirm or dismiss from *Developer Tools → Actions* (or a script):
  `phil9000.confirm_behaviour` / `phil9000.dismiss_behaviour` with `behaviour_id`.

- **Admin-only changes.** PHIL9000 automations run with the integration's
  authority, so anything that amends PHIL9000 — confirm/dismiss/rename,
  editing actions, subscriptions and mutes,
  running the LLM analysis — requires an **admin** user. Everyone else gets a read-only
  panel (feeds, behaviours and monitoring stay visible; the change controls are
  disabled) and an `unauthorized` error if they try from a script. Automations calling
  the services internally (no user) are unaffected.

- Confirmed patterns **become real Home Assistant automations** (the same kind teaching
  by demonstration gives you): deterministic compiled Python, no LLM in the running
  automation. HA owns execution — traces, enable/disable, editing in HA's UI.

- **Optional pattern discovery**: enable *nightly pattern analysis* in the integration
  options (off by default), press **Analyse now**, or call `phil9000.run_analysis`.
  Every AI feature hangs off the options' **AI features** master switch: off means
  pure-matching PHIL9000 — analysis stops and the Record card simplifies to a
  no-LLM Create button; on, the household's agent drives analysis and
  Propose/Refine.
  PHIL9000 summarises the rolling recorder history and the current behaviour list and
  asks the household's Assist conversation agent to do two things: *refine* existing
  candidates (tighter windows, corrected steps, sharper descriptions) and propose new
  patterns. Everything is schema-validated; proposals arrive as candidates with **no
  actions**.

- **Custom LLM prompt**: the integration settings include a *Custom LLM prompt* field
  (just under the conversation agent) pre-filled with the built-in template — tweak
  the wording, add household context, or change the output style. It must contain
  `{summary}` (where the entity history goes) and may use `{known}` (current
  behaviours) and `{cap}`; clear it to restore the built-in. Safety never depends on
  the prompt: the reply parser enforces the candidate-only protocol no matter what
  the prompt asked for.

- **Analysis log** under the activity feed: every LLM run reports itself — who
  triggered it (panel button, service, nightly schedule), how much history it
  collected, what it refined or proposed, how long it took, and why it failed when
  it can't run. Rows stream in live while a run is in flight and the last 50 lines
  survive restarts (`.phil9000/analysis_log.yaml`).
  (`phil9000/analysis_log`, `phil9000/subscribe_analysis_log`)

- **Record — teach a rule by demonstration.** Press **● Record trigger** by the feed
  title and do the thing (motion, a switch, a door — anything the feed sees); press
  **● Record action** and then change what the automation should replay later (the
  target device does *not* need to be observed — but capture only keeps things a
  replay makes sense for: actuators like lights, switches, media players, covers…
  sensing-only domains — temperature, motion, presence, button presses — are never
  demonstrated *actions* and stay out of the list). Captured rows appear under
  **Recorded triggers** / **Recorded actions**
  headings, marked with ●/⚡ in the feed itself; remove anything irrelevant with ×,
  sweep a whole list with **clear all**, and add **notes** the model should know
  ("weekdays only", "dim it to 30% warm"). Then
  **✨ Propose automation** asks the LLM to generalise the demonstration into a full
  automation (steps, gaps, schedule, service calls enriched from your notes) — the
  submission and result land in the **Analysis log** exactly like a nightly run,
  and the proposal appears among the **pending proposals in the behaviour list
  (newest first)**, so confirm or dismiss it there; refine it
  through the chat box ("actually, only weekdays") until it's right, and **✔ Create
  automation** — or confirming the listed candidate — lands it as a *confirmed*
  behaviour detected and executed by the same
  deterministic Python engine, editable like any other behaviour. Households
  **with an LLM agent get the full process: notes, Propose, refine conversation**;
  with **no LLM route at all** (no configured agent, no agent integration) the
  Record card simplifies itself — no notes, no Propose — and **✔ Create
  automation** builds exactly what was demonstrated, mechanically. The
  recording survives restarts (`phil9000/recording.yaml`).
  Helper **input buttons** work as triggers: their state is the last press time, so
  recorded press steps become **any-change** steps (`to_state: "*"` in the YAML, shown
  as "any change" in the panel) that match every future press — and a helper recorded
  as an *action* replays as `input_button.press`. (The device `button` domain is
  deliberately not observable: pressing it changes no state, so no pipeline could see
  it — map physical buttons to an `input_button` helper to record them.)
  (`phil9000/record_status`, `phil9000/record_mode`, `phil9000/record_remove`,
  `phil9000/record_notes`, `phil9000/record_clear`, `phil9000/record_propose`,
  `phil9000/record_refine`, `phil9000/record_save`, `phil9000/subscribe_recording`)

- **Accepted behaviours are hard-fixed**: the LLM may only refine candidates. Once you
  confirm (or dismiss) a behaviour, analysis passes leave it alone; genuinely different
  variants come back as new candidates. Names you set in the panel are also kept
  (`custom_name` in the YAML).

- Anything you confirm, dismiss, rename or learn survives restarts.

## Testing what PHIL9000 sees

To verify the integration is actually getting inputs:

1. Enable debug logging and reload PHIL9000:

   ```yaml
   logger:
     logs:
       custom_components.phil9000: debug
   ```

   Startup logs `PHIL9000 observing N entities (M domains), K behaviours loaded`;
   N should match what you configured (noise entities — disabled, hidden,
   diagnostic/config-category — are skipped for whole-domain subscriptions).

2. Open the **PHIL9000 panel**. Toggle a sensor (or use *Developer Tools → States →
   Set State*) and the change should appear in **Recent activity** within a second,
   as `entity  old → new` with a local timestamp.

3. What counts as an activity: a state change on an observed entity (not excluded).
   Attribute-only changes are ignored — they can never match a behaviour step and
   would flood the feed. Removing an entity is ignored.

4. Live events no longer run anything directly (the detection engine retired in
   v0.17.0). Once you create an automation from a pattern, Home Assistant fires it —
   watch the run under the automation's *Traces*, and its hit counter on the
   PHIL9000 panel card.

If the feed stays empty: the panel shows a hint. Common causes are the recorder being
unavailable, its retention purged (default ~10 days), or a `recorder: exclude:` filter
hiding the observed entities from history.

## Example behaviour

The seed pattern, in full, as it lives in `behaviours.yaml`. Add your own candidates by
hand (status `candidate` = observe and tally only), or let the analyser propose them:

```yaml
version: 1
behaviours:
  - id: end_of_work_day
    name: End of work day
    description: You left the office and appeared in the kitchen shortly after.
    steps:
      - entity_id: binary_sensor.office_presence
        to_state: "off"
      - entity_id: binary_sensor.kitchen_presence
        to_state: "on"
        max_gap_seconds: 300     # this step within 5 min of the previous one
    actions:                     # run in order, only when status is confirmed
      - domain: tts
        service: speak
        entity_id: tts.home_assistant_cloud
        data:
          message: Welcome home — the office is all powered down.
    weekdays: [1, 2, 3, 4, 5]    # ISO numbers, 1 = Monday; omit for every day
    time_start: "16:00:00"       # window for the FIRST step (see UTC note)
    time_end: "19:00:00"
    status: candidate            # candidate | confirmed | dismissed
    cooldown_seconds: 3600       # minimum seconds between firings
    confidence: 0.0              # managed by PHIL9000 (1 - 1/(occurrences+1))
    occurrences: 0               # managed by PHIL9000
    custom_name: false           # true once you rename it; LLM refinements keep the name
```

## Gotchas

- **Times are UTC everywhere.** State timestamps, detection windows and the analyser
  prompt all use UTC. A `time_start: "17:30"` that means "5:30pm local" needs converting
  for your timezone (local-time windows are a planned follow-up).

- A corrupt `behaviours.yaml` puts the integration into setup-retry (visible in
  *Settings → Devices & Services*) rather than silently starting empty — fix or restore
  the file, then retry.

- The entity pickers only list entities that currently exist in HA.

- Suggestions nudge once per candidate per HA run; the panel and YAML remain the
  long-term record.

## Development

```bash
uv sync
uv run pytest        # full suite: pure core + HA-harness tests
uv run ruff check .  # lint
uv run python main.py  # replay a synthetic evening and watch detection fire
```

## Philosophy

- **Observe first.** PHIL9000 proposes patterns; it never acts autonomously by default.

- **LLM for discovery, Python for execution.** Pattern *detection* and action execution
  are deterministic Python; the LLM (via Home Assistant Assist) only proposes candidates.

- **You stay in the loop.** Every learned behaviour can be inspected, corrected, confirmed,
  or dismissed.
