# Pairing step-down — deterministic first, AI only when it can't finish

> **Status: implemented in v0.20.6.** This amends one point of the v0.20.0
> decision in AGENTS.md ("the taught is copied, never authored"): the LLM
> gains the job of *assigning* recorded actions to recorded presses when the
> deterministic compile cannot, and never authors a trigger.

## The problem

A recorded demonstration is compiled deterministically
(`recording.direct_native_automation`). Its only signal for "which action
answers which press" is time: an action belongs to the most recent trigger
recorded before it.

That fails on a shape people naturally produce — press the button on, press it
off, *then* toggle what they wanted controlled. Both actions land after both
presses, so the flat build would run both for either press and the last one
always wins. `flat_toggle_conflict` refuses the build instead of writing that
automation (`recording.py`).

Refusing is right. The dead end is not: a refusal happens **before** the model
pass, so there is no staged proposal and therefore no Refine — the one place
model authorship still exists. The user's only remedy is to re-record, and
nothing in the UI told them the rule they broke.

Observed live (2026-12-09, `event.beehive_button_action` presses at 17:23:21 /
17:23:22, `input_boolean.beehive_occupied` toggles at 17:23:56 / 17:23:58):
the demo is unambiguous to the human (their note says exactly which press
answers which action) and cannot be compiled.

## The decision

**Deterministic stays the primary author. When it refuses over ambiguity — not
over impossibility — the model is asked to resolve the pairing, and PHIL9000
still writes the YAML.**

```text
today:   compile ──ok──────▶ enrichment ──▶ validate ──▶ stage
                 └──refused──▶ dead end (the refusal message)

wanted:  compile ──ok──────▶ enrichment ──▶ validate ──▶ stage
                 └──ambiguous──▶ model assigns actions to presses
                                 ──▶ assemble (compiler-side)
                                 ──▶ validate ──▶ stage (with a note)
                 └──impossible──▶ refusal, unchanged
```

The learned path already steps between authoring routes and marks the result
loudly (`authoring.decide_authoring_mode`, `AUTHORED_FALLBACK`). This gives the
recorded path the same idea, in the order that suits a demonstration.

## Scope

| compile refusal | step down? | why |
| --- | --- | --- |
| `flat_toggle_conflict` (opposing services, one entity) | **yes** | the triggers and actions are all real; only their pairing is unknown |
| `press predates device-trigger capture` | no | there is no device-trigger config to copy, so anything authored is the dead-trigger automation AGENTS.md documents as a past incident |
| `no triggers captured` | no | nothing was demonstrated |
| `no actions that can be replayed` (direct build only) | no | nothing to replay; the notes path already covers the describable case |

With AI disabled or no route (`_pass_preamble`), the refusal stands — the
fallback is not an AI-on switch. The Create-time direct build
(`record_save(direct=True)`) keeps its refusal for the same reason: it is the
no-LLM path by definition.

## Design

### 1. Ambiguity is a distinct outcome, not a string

`flat_toggle_conflict` returns a description string today and the build raises
a bare `ValueError`. Introduce `AmbiguousDemonstrationError(ValueError)`,
raised by the ambiguity branch only, carrying the parts the assembler needs:

- `triggers` — the compiled trigger block, ids included (device-trigger
  configs copied verbatim),
- `branch_conditions` — the compiler's own per-trigger condition, which only
  the `paired` path uses today,
- `actions` — the ordered compiled action entries, index = recorded order,
- `positions` — the compiled trigger id per recorded press position.

Subclassing `ValueError` keeps every existing handler sane if the new error
ever escapes uncaught. `passes._propose_enriched_skeleton` catches it *before*
its current `except ValueError → AnalysisUnavailableError` mapping and routes
to the fallback.

### 2. The model's writing surface: an assignment, nothing else

One model turn, JSON only, the same shape discipline as the enrichment add-on:

```json
{"pairing": {"p1": [0], "p2": [1]}}
```

Keys are the recorded press positions `p1..pN` in capture order — not trigger
ids, because an event entity's presses deliberately share one compiled trigger,
so the position is the only key that names a single press. Values are indices
into the ordered recorded actions. The prompt gives the model:

- the presses with their positional names, compiled trigger ids and pressed
  kinds (`subtype` / `event_type`) — so "the on press" is identifiable,
- the recorded actions with their suggested service calls and the state change
  each reproduces,
- the user's notes (the sentence that disambiguates, when they wrote one),
- the rule being asked of it: assign **every** recorded action to the press it
  answers; add nothing; drop nothing.

A malformed reply gets the existing one repair retry
(`_call_agent_with_json_repair`), then the fallback fails.

### 3. Assembly stays compiler-side

The model never writes YAML. Given `(press position → action indices)`, PHIL9000
builds the `choose` from the parts the compile already produced:

```yaml
triggers:  # the compiled block, verbatim, ids preserved
actions:
  - choose:
      - conditions: <compiler's condition for that trigger>
        sequence: <that trigger's assigned recorded actions, in order>
```

Branch conditions come from the compile, never from the model — for a
device-trigger press that is the `trigger.id` condition, for a state trigger
the recorded `to_state` condition. This is what keeps the pairing decision a
*choice between demonstrated facts* rather than a new automation.

The result passes the Create-time validator untouched:
`automation_validate` refuses only **flat** opposing pairs
(`flat_toggle_conflict`) and already points at `choose` as the remedy.

### 4. The containment proof

The fallback stages nothing unless all of these hold. They are the recorded-path
analogue of `proposal.containment_errors`, and they are checked before any
validator runs:

1. Every key is a recorded press position `p1..pN`; no invented key, none
   missing.
2. The values partition `0..n-1` exactly once each — no action dropped, none
   duplicated.
3. No empty branch.
4. The assembled triggers are the compiled triggers, verbatim (device-trigger
   configs included).
5. Every assembled action is the recorded action's own compiled entry.
6. Every branch condition is the compile's condition for that press, and two
   presses can never share one condition (that would be the same press recorded
   twice — indistinguishable, so the step-down refuses).
7. Then, unchanged: entity whitelist, `validate_native_automation` (service
   existence), and `_ha_item_refusal` (HA's own validator).

### 5. Loud, and never worse than the refusal

- On success the staged proposal carries `note` (the existing key, already
  rendered by the panel as a warning line, and the same surface the
  twice-refused-enrichment case uses): *"this demonstration was ambiguous —
  the model paired each recorded action with the press it answers; check the
  branches before Create."*
- The assignment is logged (`PHIL9000 recording proposal: the model paired …`)
  alongside the refusal logging added in v0.20.5, so the outcome is auditable
  whether the panel is seen or not.
- If the model is unavailable, its reply is unusable after the repair retry, or
  the pairing fails any containment rule, the outcome is **today's refusal
  message, verbatim** — the re-record remedy stands.

## Guarantees preserved

- **No LLM in the execution loop.** Unchanged: this is authoring only, and the
  automation HA runs is still the deterministic contract.
- **Triggers are never authored.** The model cannot add, rename or invent one;
  device-trigger configs are copied by the compiler and proven (rule 4).
- **Nothing demonstrated is lost or duplicated** (rule 2), and nothing outside
  the demonstration is introduced (rules 5–6).
- **The worst case is the status quo** — the refusal — at the cost of one extra
  model turn, only when a compile already failed.

## Tests

Boundary tests per the repo's habit of testing one step past the fix:

- **Happy path.** The live two-phase toggle demo + a correct pairing → stages a
  `choose`; assert verbatim trigger configs, compiler-derived conditions, action
  multiset equality, the proposal `note`, and that the staged config passes
  `validate_native_automation` and HA's validator unchanged.
- **Refusals, one per containment rule:** an action dropped; an action
  duplicated; an invented press position; an empty branch; a non-JSON reply
  (exercising the repair retry, then refusal). Each asserts the session is
  untouched and the original refusal message is returned.
- **Hard refusals are not stepped down:** the press-predates-device-trigger
  demo asserts the agent was **never called** (call count 0) and the refusal
  stands.
- **No AI route:** AI disabled → refusal, no fallback attempt; the direct
  Create path → refusal, unchanged.
- **Shape boundaries:** 3 presses × 3 actions; 2 presses × 3 actions (one
  branch with two recorded actions, in recorded order).
- **Idempotence:** pressing Propose twice stages the same config and does not
  double-apply.

## Decisions applied

1. **Automatic, not opt-in** — that is the step-down; the note and the log make
   it visible.
2. **The model may not drop or add an action.** The assignment must be a
   permutation of the demonstration.
3. **No-LLM paths keep the refusal.** The direct Create build and a household
   with AI disabled never reach the step-down, so the re-record remedy stands.
4. **One extra model turn** on a refusal is accepted: a refusal today costs the
   user a whole re-record.

## Rollout (done in v0.20.6)

1. `AmbiguousDemonstrationError` + `assemble_paired_automation` in
   `recording.py`; the pairing turn in `passes._pair_ambiguous_demonstration`.
2. No card change: the `note` warning line already exists.
3. CHANGELOG + manifest bump; the AGENTS.md button-press contract now records
   that the LLM may assign demonstrated actions to demonstrated presses, and
   still may never author a trigger.

A latent bug surfaced while testing the paired event build: the `event_type`
branch condition was one `}` short (`_event_type_condition`), so the paired
button-press build produced a template HA's validator refuses at Create. Fixed
with a regression test that asserts the template closes.
