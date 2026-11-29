# Learned automations: Phase 3 + 4 — parity with Recorded

**Goal:** a learned pattern the user accepts becomes a real Home Assistant
automation — same runtime, same card (hit counter, Disable/Enable, Open,
Refine, drift detection), same guardrails as the Recorded ones. The PHIL9000
detection/execution engine retires. This executes the unbuilt remainder of
`docs/native-automations-migration.md` (Phases 3–4), updated for what the
Recorded work actually taught us.

## Where things stand (grounded in code)

- **Recorded (native) path:** demo → LLM writes YAML →
  `automation_validate.validate_native_automation` (whitelist + service
  registry + normalisations + repair retry) → staged on the recording session
  → `record_save` writes through `automation_writer` → `NativeAutomationRecord`
  row (`native_automations.yaml`) with hits, enable/disable, HA deep link, drift.
- **Learned path:** nightly `analysis.async_run_analysis` → `analyser` (JSON
  reply) → `parse_analysis_reply` → engine-shaped `Behaviour` rows in
  `behaviours.yaml`. Confirmation flips a status; `detect.DetectionEngine`
  matches live events and calls services itself. HA never sees any of it.
- Two parity gaps worth naming:
  1. The nightly parser checks entity ids only for *shape* (`"." in id`),
     never against the observed set — a hallucinated entity can become a
     candidate today. The Recorded whitelist closed exactly this hole.
  2. Engine rows (both `llm-` learned and legacy pre-migration `rec-`
     confirmed) are the only automations with no pause, no hits, no traces.

## Design decisions (recommendations baked in; object in review)

### D1 — Deterministic Python compiler for learned patterns (deviation from the migration doc)

The doc's decision #1 ("LLM writes YAML, validation gives safety") was about
*demonstrations*, which vary in shape and need `choose`-level expressiveness.
Learned patterns all have one shape (ordered steps + gaps + weekdays +
window + actions), so the translation is mechanical. We add a pure module
**`pattern_native.py`** that compiles a `Behaviour` to an automation config:

- Trigger on the **last** step (`platform: state`, `to:`; no `to:` for `*`).
- One template condition per earlier step, anchored on the trigger's
  `last_changed`: expected state still held, correct order, and within the
  cumulative gap (`a.state == 'off' and a.last_changed <= t0 and
  (t0 - a.last_changed).total_seconds() <= gap`). This approximates the
  engine's "sequence broke" semantics by requiring the state to still hold at
  fire time — documented in the compiler's docstring as a fidelity note.
- Weekdays + time window → one `condition: time` (mon..sun strings;
  midnight-wrap window supported by HA's time condition).
- `cooldown_seconds` → `mode: single` + `max_exceeded: silent` (approximate;
  HA has no native cooldown — accepted).
- Actions → service calls in order. **Default when a candidate has no
  actions:** a `persistent_notification.create` announcing the detection, so
  creating is always safe and visibly proves the pattern fires. (Alternative:
  refuse Create until actions are defined — weaker; the notification is also
  what today's "confirmed, no actions" behaviour approximates.)
- Compiled config still goes through `validate_native_automation` + HA's own
  validator — the same gates as everything else. After creation, native
  Refine lets the LLM take over for anything the compiler cannot express.

This keeps AGENTS.md's architectural rule intact: **LLM for discovery, Python
for execution**, and gives deterministic unit tests for the translation. The
migration doc's decision log gets an amendment entry.

### D2 — Preview at proposal time (no extra LLM cost)

Compilation is cheap and pure, so the panel compiles-on-read: every learned
candidate card shows the same `summarise_automation` preview lines Recorded
proposals show ("what I would create"). The nightly stays one LLM call.

### D3 — Confirm becomes Create (one gate, shared plumbing)

- New admin websocket `phil9000/learned_create`: candidate → compile →
  validate (observed whitelist, service registry) → `async_set_automation`
  with the candidate's id → `NativeAutomationRecord(source="learned")` with
  the pattern stored as evidence in `demo` (steps, window, occurrences at
  creation) → remove the Behaviour from engine + `behaviours.yaml`.
- `phil9000.confirm_behaviour` for `llm-` ids routes to the same path (it
  acts on the compiled, validated draft — the staged-gate philosophy is
  preserved); the panel button relabels to "Create automation".
- Dismiss and real-delete stay as they are.
- The panel's Learned tab shows unconfirmed candidates **plus**
  source-`learned`/`converted` native rows (the native card renders them
  unchanged — hits, pause, Open, Refine, drift are all free); the Recorded
  tab shows `source="recorded"`. `NativeAutomationRecord` gains a lenient
  `source` field (default `recorded`).

### D4 — Nightly protocol changes (small)

- Discovery stays JSON patterns — that format is the learning currency
  (nightly refinement, signature dedupe, dismissed memory).
- `parse_analysis_reply` gains the **observed-entity guardrail**: steps
  referencing entities outside the observed set are dropped (logged like
  every other guardrail drop). Closes gap 1 above.
- Created learned automations are passed into the reply parser as known
  signatures (from the native record's stored pattern), so the nightly can
  neither re-propose nor restate them — the same hard-fixed rule as today.
- When a nightly refinement changes a candidate, its preview is
  recompiled-on-read automatically (D2). No stored draft to keep in sync.

### D5 — Engine's interim role (v0.16.x only)

During Phase 3 the engine keeps doing what only it can do: live occurrence
tallying for **remaining candidates** (feeds "seen N times" and the "noticed
a pattern" nudge). Legacy pre-migration `rec-` confirmed rows continue to
execute exactly as today — Phase 4 owns them. New learned rows never become
engine-CONFIRMED; the status enum survives one more release for legacy rows
and dies in Phase 5.

### D6 — Known translation risk: event entities (button presses)

A state trigger on an `event.*` entity does **not** re-fire on repeated
presses of the same type (no state row; the bus event is the real signal —
this is why PHIL9000 keeps its own ring). The compiler maps press steps to a
`platform: event` trigger (matching entity + event type) instead of a state
trigger; the exact generated shape gets verified against HA's own automation
editor during implementation, with an end-to-end test. (The Recorded prompt
glosses over this; we fix it in the compiler and flag it for the Recorded
prompt in a follow-up issue.)

## Phase 3 — implementation map (v0.16.0)

> **Status: implemented 2026-11-29** (unreleased). All gates green: ruff, mypy,
> 315 tests. The only deviation from the map below: `pattern_evidence()` lives
> inline in `learned.py` rather than `models.py`, next to its only caller.

| File | Change |
|---|---|
| `pattern_native.py` **(new, pure)** | `compile_behaviour(behaviour) -> dict` per D1; fidelity notes + press handling per D6 in docstrings |
| `models.py` | `NativeAutomationRecord.source` field (`recorded\|learned\|converted`, lenient default); helper `pattern_evidence(behaviour) -> dict` for the `demo` field |
| `analyser.py` | `parse_analysis_reply`/`_to_behaviour` accept `allowed_entities` (drop unobserved); accept `known_signatures` from created learned rows |
| `analysis.py` | pass observed set + created signatures into the parser; log drops |
| `websocket_api.py` | `phil9000/learned_create` command (shared impl with the confirm service); `behaviours` payload gains `preview` per candidate (compile-on-read); native rows payload gains `source` |
| `__init__.py` | confirm service: `llm-` ids → create path; engine untouched otherwise |
| `frontend/panel.js` | learned card: preview lines + "Create automation"; tabs filter native rows by `source`; provenance line on learned native cards ("from a learned pattern · seen N times before creating") |
| `services.yaml` / strings | confirm behaviour description updated ("creates the Home Assistant automation") |

### Phase 3 tests

- `test_pattern_native.py` (pure, golden-YAML): 1/2/3-step sequences, gap
  arithmetic and ordering, midnight-wrap window, weekdays, `*` steps,
  event-entity steps, actions, notification default, cooldown→mode single.
- Websocket test: candidate → `learned_create` → automation exists in the HA
  test harness, registry row `source=learned` with pattern evidence, engine
  row removed, second call fails cleanly (idempotent).
- Analysis tests: hallucinated entity dropped from a nightly reply; a created
  learned pattern is not re-proposed.
- Existing native-scenario suites unchanged (the compiler feeds the same
  validated pipeline).

## Phase 4 — conversion + engine retirement (v0.17.0)

> **Status: implemented 2026-11-29 (unreleased).** All gates green: ruff, mypy,
> 318 tests. Deviations from the map below, each deliberate:
>
> - **No native-store marker.** Converted rows leave the engine, so an empty
>   scan is the idempotency guard; leftovers re-warn on every startup, which
>   beats a one-shot marker hiding a row nobody runs. The one-time backup
>   (`behaviours.yaml.pre-conversion.bak`) is still written once.
> - **Scheduled at Home Assistant start** (or immediately on entry reload):
>   the create gate's whitelist expands against the live state machine, which
>   is still empty mid-startup.
> - **"Setup builds the engine empty"** was implemented as *nothing is fed to
>   it*: `DetectionEngine` remains as the row container for candidates and
>   dismissed memory (Phase 5 replaces it). No `on_detect`, no `observe()`
>   call anywhere outside the pure tests.
> - **The confirm service doubles as the conversion retry** for leftover
>   confirmed rows (panel: "Retry conversion"); confirming a dismissed
>   pattern is refused with a reason.
> - The candidate nudge and `last_detections` retired with the live tally —
>   occurrence counts come from the nightly's history digest; HA traces
>   replace the engine's evidence.
>
> Step 0 audit (2026-11-29, test box): the live `behaviours.yaml` held only
> two `llm-` candidates — no `rec-` rows, confirmed rows or dismissed
> memory. The fixtures in `tests/test_conversion.py` cover the shapes that
> audit found plus the ones an older install could have.
>
> The migration doc parked Phase 4 at v0.16; recommend one release later so
> the conversion can soak while the engine is still available as fallback.

**Step 0 — audit the real data first (before writing conversion code):**
read `/config/phil9000/behaviours.yaml` on the test box (needs the SSH
password once) and classify what actually exists — legacy recorded `rec-`
rows, learned `llm-` candidates, confirmed rows, dismissed memory. The
conversion fixtures mirror the real shapes.

**`conversion.py` (new):** `async_run_conversion(hass, runtime) -> report`,
run once at setup when unconverted engine rows exist, idempotent, guarded by
a marker on the native store:

1. Back up `behaviours.yaml` once (`behaviours.yaml.pre-conversion.bak`).
2. **Confirmed rows (both kinds)** → compile → validate → create in HA with
   the same id, `source="converted"`, name/`custom_name`/created_at carried
   over.
3. **Candidates** → stay candidates (they now get Phase 3's preview +
   Create); no HA write.
4. **Dismissed** → stay (nightly memory, never converted).
5. A row that fails validation (entity gone, service gone) **stays as-is**
   with a warning in the analysis log and a panel note — a failed conversion
   must never lose a working behaviour or sink setup.

**Engine retirement (same release):**

- Setup builds the engine empty; `_advance_engine`, the detection callback,
  `_execute_actions`, and `phil9000_behaviour_detected` end.
- Press capture, the event ring, activity feed, subscriptions and recording
  capture all stay — the analysis digest and teaching depend on them.
- `last_detections` and the detection-evidence panel bits go away (HA traces
  replace them; the native card already shows last-fired).
- `phil9000.confirm_behaviour`/`dismiss_behaviour` operate on candidates only.

### Phase 4 tests

- Conversion fixture suite: mixed `rec-` confirmed, `llm-` confirmed,
  candidates, dismissed, broken-row; asserts classification, same-id HA
  creation, backup written, idempotent rerun, engine-off, setup survives a
  failing conversion.
- Live soak on the test box before tagging (AGENTS.md release process).

## Phase 5 (scope note only, not this plan)

Delete `detect.py`, `BehaviourStatus`, the legacy JSON prompts/parsers in
`recording.py`/`analyser.py` that only engine rows use, and simplify
`behaviours.yaml` to "candidates + dismissed memory".

## Release process

Per AGENTS.md: manifest bump, changelog section, commit (mypy hook — confirm
it landed), tag, `gh release create`, HACS reload. Doc updates
(`docs/native-automations-migration.md`: compiler amendment + revised version
table) ship with Phase 3.

## Decisions summary (defaults applied unless review objects)

1. **D1** Deterministic compiler, not LLM-written YAML, for learned patterns — LLM keeps discovery and post-create Refine. *(recommended)*
2. No-actions candidates default to a `persistent_notification` action. *(recommended)*
3. The confirm service promotes to "create the staged automation" rather than dying. *(recommended)*
4. Panel tabs split native rows by `source`. *(recommended)*
5. Releases: Phase 3 = v0.16.0, Phase 4 = v0.17.0. *(recommended)*
6. Cooldown → `mode: single` + `max_exceeded: silent` approximation. *(recommended)*
