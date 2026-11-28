# Native-automation migration plan

*Decision: PHIL9000 stops being an automation runtime. Home Assistant's own
automation platform becomes the runtime; PHIL9000 is the teaching, learning
and guardrail layer that creates and manages native HA automations.*

## Why migrate

- HA already has the execution model PHIL9000 lacks: state triggers,
  conditions, `choose` branches, templates, modes, traces, disabled states.
- PHIL9000's behaviour model (ordered steps → flat action list) cannot express
  common patterns (the toggle-pair / `choose` case that broke the Light Sync).
- Building `choices` into the engine means growing a parallel runtime —
  maintenance forever, and a second place to debug lighting behaviour.
- Native automations are visible and editable in HA's UI, appear in traces
  and logbook as first-class citizens, and HA owns their persistence.

## Target architecture

```text
teach (demo) ─┐
              ├─► LLM (prompt v2: writes native automation YAML)
learn         │        │
(history)  ───┘        ▼
                  validate ──fail──► repair retry (exists)
                      │ok
                      ▼
                 staged revision (panel gating as today)
                      │ Create automation
                      ▼
          HA automation/config collection API (create / update / delete)
                      ▼
      HA runs it; PHIL9000 keeps a registry entry (id + description +
      demo evidence) → the panel card becomes the description & shortcut
```

PHIL9000 keeps: demonstration capture, notes, propose/Refine/staged-revision
gating, the activity feed, observed-entity management (it doubles as the
guardrail whitelist), the analysis log, grounded replies.
PHIL9000 drops: its own detection/execution engine (phased out).

## The programmatic surface

HA's `automation/config` websocket collection (same storage as
`automations.yaml`, atomic):

- **create**: `automation/config` item = `{id, alias, description, trigger,
  condition?, action, mode}` — PHIL9000 sets `alias` from the proposal name,
  `id` = the behaviour id (`rec-…`)
- **update**: re-create with the same `id` (staged refine applies here)
- **delete**: remove by id (Discard-after-Create, user choice)
- **state**: each automation entity exposes `last_triggered` → the panel's
  "last fired"; `state: off` = disabled in HA UI → panel shows it
- **deep link**: `/config/automation/edit/{id}` from the panel card

## The generated automation: LLM writes YAML, PHIL9000 validates

LLM-first (not a structured map) is the point of the migration — the model can
use `choose`, template conditions, time triggers, anything HA supports. Safety
comes from validation, not from the schema being narrow:

1. `yaml.safe_load` — structure must be a mapping with `trigger` + `action`
2. every `entity_id` referenced ∈ observed/recorded set (existing whitelist)
3. every `service` call exists in HA's registry
4. `mode` defaults to `single` unless the demo/notes demand otherwise
5. size and trigger-count caps; no `id`/`alias` collisions
6. failures → the existing repair-retry loop (re-send instructions with the
   failure stated); a failed validation NEVER overwrites a working automation

Grounded replies continue: validation results (entities used, clamp-free but
normalised fields, anything PHIL9000 adjusted) append `[actual: …]` to the
reply text.

## Teaching flow (mostly unchanged in UX)

1. Demonstration capture — unchanged (triggers/actions/notes with timing)
2. Prompt v2 — same demonstration + notes, but the reply is ONE native
   automation written as YAML; the prompt includes a worked `choose` example
   so paired demos (pause→on, play→off) come out as one automation with
   branches instead of a crammed sequence
3. Staged revision — unchanged gating: nothing exists in HA until Create
4. Create automation — validated YAML → collection API → HA automation born;
   the card flips to the shortcut view
5. Refine — fetch the current config (as YAML), stage a revised version,
   Create overwrites the same id (history in HA traces)

## Registry ("description and shortcut")

`behaviours.yaml` keeps its role but its entries become records:

```yaml
- id: rec-5569…        # also the HA automation id
  name: Front Room Light Sync with TV
  description: Turns the big light on when the Apple TV is paused…
  kind: native          # created + managed in HA
  demo:                 # the teaching evidence, unchanged
    triggers: […]
    actions: […]
    notes: …
  created_at: …
```

Drift: if the automation vanishes in HA (user deleted it), the panel marks
the card `missing, automation deleted in HA` (re-check on load). Editing in
HA is *allowed and detected* — PHIL9000 is the origin, not a warden.

## Migration of what exists

- **Confirmed behaviours**: no bulk conversion is needed for the current
  install — the user deletes the one existing (broken) recorded automation
  by hand before the next release, and Phase 1 starts clean; the first
  native automation is created fresh through the new pipeline. A one-time
  conversion pass stays available in Phase 4 for any engine-behaviours that
  exist at that point.
- **Nightly learned candidates**: same pipeline (propose YAML candidates,
  confirm gate unchanged). The nightly keeps using recorded history + the
  ring for pattern discovery.
- **Engine retirement**: after conversion, `detect.py` and the execution path
  stop running (kept dormant for one release, then removed);
  `phil9000_behaviour_detected` events end (HA traces replace the evidence).

## Phases

| Phase | Ships | Content |
|---|---|---|
| 1 | v0.15.x | creation path: adapter + validator + prompt v2 + shortcut card; existing engine untouched |
| 2 | v0.15.x | refine path: staged YAML revisions, same-id overwrite |
| 3 | v0.15.x | nightly candidates as YAML proposals |
| 4 | v0.16 | one-time conversion pass; engine retired |
| 5 | v0.16+ | cleanup (detect.py removal), registry simplification |

Test strategy: the adapter sits behind a seam (collection API mocked in
tests), validators are pure functions, prompt/guardrail tests as today.

## Decisions (confirmed 2026-11-28)

1. **LLM writes the YAML directly.** Maximum expressiveness (`choose`,
   templates, conditions). PHIL9000 guarantees safety through validation
   and the repair-retry loop, not by narrowing the schema.
2. **The staged-revision gate stays.** Propose/Refine stage validated YAML
   only; *Create automation* is the gate that writes into HA via the
   `automation/config` collection. Bad YAML never lands.
3. **The broken Light Sync will be deleted by hand before the next
   release** — Phase 1 starts clean; the first native automation ever
   created through the new pipeline is a fresh recording, not a
   conversion. The Phase 4 conversion pass remains for any
   engine-behaviours that still exist when it ships.
