# PHIL9000 Refactoring Plan

**Date:** 2026-11-30 · **State:** Phases 1–4 DONE. Phase 2 (`259d98b`…`a164b7f`):
analysis.py → agent/history/analysis_log/passes/errors, the package root →
runtime/events, websocket_api → ws_recording/ws_native, recording → prompts/
automation_presentation, test_integration → test_events/test_teardown; all
verbatim moves with re-exports; 1.7 folded into passes.py with the phase close.
Phase 3 (`2a3d001`…`59b890f`): staging lock helper, pass preamble, tuning hint,
`mint_id`/`summary_fallback`/`PREVIEW_LINES`, `dump_yaml_string`, the whitelist
extraction and the not-loaded phrasing — each now single-definition. Phase 4:
vocabulary adopted (see AGENTS.md), zero `review #` citations and zero
plan-phase markers left in `custom_components/`; prose share ~34% — the 15%
target is declined, reason recorded in AGENTS.md's accepted residuals.
Deviations: 1.8 executed before 1.4 (parse_automation_reply is legacy-refine
machinery); 1.7 deferred out of Phase 1 and folded into passes.py.
**Objective:** high-quality, reusable, robust code — without over-engineering.

This plan is evidence-based. Every item cites file:line findings from a full audit
(duplication, dead code, god-file seams, over-engineering, inconsistencies) done on the
current tree at commit `6435bd1` (post review #8, v0.17.0).

---

## Where the bloat actually is

The codebase has already been through eight review rounds, so micro-duplication is
mostly fixed. What remains is different — and deleting it matters more than
re-arranging it:

1. **The retired detection engine still has five living vestiges.** `engine.py`,
   `seed.py`, `Behaviour.cooldown_seconds`, the legacy JSON refine pipeline
   (~250 lines), and `BehaviourRegistry` naming — all survive the thing they
   existed to serve.
2. **Test-only "features".** `RecordingSession.conversation`/`add_turn`/`is_empty`,
   two of three `proposal.py` functions, `analyser.evidence_signature`, and
   `PatternEvidence`'s supersets are production-dead.
3. **A write-only copy of Home Assistant's own data.** `NativeAutomationRecord.config`
   duplicates `automations.yaml` into `native_automations.yaml` on every create/refine
   and is never read — pure drift risk, contradicting the documented invariant that
   HA's file is the source of truth (`models.py:313`).
4. **Four god files carry ~53% of the integration** (raw 5,043 of 9,554
   lines; 54% of code-only lines — the first audit draft said 42%, which
   understated it) (`analysis.py` 1489,
   `__init__.py` 1211, `websocket_api.py` 1201, `recording.py` 1142), each mixing
   4–8 responsibilities.
5. **Copy-paste mass in the four LLM passes** in `analysis.py`: the
   stage-under-command-lock block is verbatim ×3; the pass preamble
   (agent lookup, call fallback, AI-disabled raise, "Sending…" log) is near-verbatim ×5.
6. **Prose archaeology.** ~25% of integration lines are docstrings/comments, and a
   large share narrates review history ("review #8 F4", "Phase 4 retired…") instead
   of describing current behaviour.

---

## Guiding principles

- **Delete > split > consolidate > rename.** Cheapest and safest first.
- **No new abstractions.** This plan removes layers; it adds none (the one
  "new" module boundary per split is a move, not a framework).
- **Declined refactors stay declined.** The three debounce save pairs, the
  `make_validator` factory, and the websocket handler guard shape are not
  re-opened (AGENTS.md decision log).
- **Each phase ships green.** Full test suite + mypy after every phase; one
  commit per coherent chunk, following the commit template.
- **Behaviour-preserving unless explicitly marked.** The only user-visible
  changes are Phase 1 deletions of things nothing uses.

---

## Phase 0 — One decision to make first

**How long does pre-v0.17 legacy support live?**

The legacy machinery (`conversion.py` startup migration, the JSON behaviour-refine
pipeline in `recording.py`/`analysis.py`, legacy reply formats in `analyser.py`) serves
installs that still have pre-v0.17 CONFIRMED rows. v0.17.0 shipped 2026-11-29.

- **Option A (recommended): deprecate with a deadline.** Keep `conversion.py` and
  refuse-not-crash legacy parsing until v0.19.0; delete the JSON refine pipeline
  (~250 lines in `recording.py` + the `analysis.py:1397` entry) in Phase 1 anyway —
  it serves only rows the startup conversion *permanently failed* to convert, and
  those keep their "retry conversion" card instead.
- **Option B: delete now.** v0.17 is one day old; assume no external install is
  stranded mid-migration. Removes `conversion.py` (135 lines), its `__init__.py`
  scheduling (~30 lines), and the JSON refine path.

Everything below assumes Option A; Option B only enlarges Phase 1.

---

## Phase 1 — Deletion (pure removal, ~350–600 prod lines, zero behaviour change for anything used)

Every item here is verified production-dead (definition has no production caller —
only tests, or write-only). Deleted code gets its tests deleted in the same commit.
Two items are **user-visible for legacy data only** and marked as such: 1.1
(pre-v0.17 persisted conversations) and 1.8 (legacy-row refine goes away; the
retry-conversion card stays).

| # | Item | Evidence | Est. |
|---|------|----------|------|
| 1.1 | `RecordingSession.add_turn`, `conversation`, `is_empty` — nothing in production ever *writes* `conversation`, so no LLM pass has ever seen it. The field IS read in production (`holds_work`, `recording.py:280`) and persisted (to_dict/from_dict), but can only be non-empty in pre-v0.17 `recording.yaml` files. Removal also drops: the `holds_work` term, `MAX_CONVERSATION_TURNS`, and both persistence keys. **User-visible (legacy sessions only): a restored old conversation no longer blocks the refine passes** | `add_turn`/`is_empty`: only callers `test_recording.py:209,245,252,352`; no production writer anywhere | −60 |
| 1.2 | `proposal.pattern_evidence_from_behaviour`, `pattern_evidence_from_recording`, `analyser.evidence_signature` — the "shared tight dedup identity" (E2) is aspirational; production dedup runs through `evidence_trigger_key`/`trigger_key_for_steps`. **The parity tests in `test_proposal.py:102,123,129` encode core philosophy #5 ("recorded and learned dedup against each other") through the dead functions — re-express them against the live key functions, do not just delete them** | `proposal.py:34,56`, `analyser.py:529`; prod path is `analysis.py:725`, `analyser.py:496` | −90 |
| 1.3 | `NativeAutomationRecord.config` — write-only copy of HA's `automations.yaml`; keep a tolerant load (extra key in old files is ignored) but stop writing it | `learned.py:187`, `models.py:354,374`; only reader is a deep-copy test | −25 + shrinks every stored file |
| 1.4 | `Behaviour.cooldown_seconds` — nothing enforces it since the engine retired (`pattern_native.py:32` says so itself). Stop prompting for it and clamping it; keep tolerating it on load for old rows. Note: `DEFAULT_COOLDOWN_SECONDS` was *named* in review #8 F10 — naming is what exposed it as dead weight, this item deletes the thing F10 pinned; the commit should say so. Sweep prompt prose too: `analyser.py:186`'s "3600" is step-gap semantics (leave it) | `models.py:212,263,291`, `recording.py:1016–1036,1075`, `const.py:178` | −40 |
| 1.5 | `seed.py` → move `end_of_work_day()` into `tests/helpers.py`, which exists for exactly this; update `main.py` demo import and `test_purity.py:25` | `seed.py:1–31` — zero production imports | −31 prod |
| 1.6 | `engine.py` / `BehaviourRegistry` — a 3-method dict wrapper kept alive by its own docstring. Fold: `runtime.engine.behaviours` → a `behaviours: dict[str, Behaviour]` field on `Phil9000Runtime` (mechanical call-site rename) | `engine.py:1–33`; callers use `.behaviours` everywhere anyway | −33 |
| 1.7 | `notifier.py` — **deferred to Phase 2.1** (was: inline into `analysis.py` now). Inlining grows the file the split immediately shrinks; fold it during the split into whichever new module owns `async_notify`'s caller. The −40 was docstring-only anyway, so nothing is lost by waiting | `notifier.py:1–40`; one caller `analysis.py:896` | −40 (later) |
| 1.8 | Legacy JSON refine pipeline (Option A scope): `RECORDED_REFINE_TEMPLATE`, `build_behaviour_refine_prompt`, `refine_session_from_behaviour`, `behaviour_definition_json`, `parse_automation_reply`'s JSON-proposal path, `analysis.async_run_behaviour_refine`. **User-visible: legacy rows lose free-text refine.** Verified: the retry path for conversion-failed rows is the Confirm card (`panel.js:1626`, "restart to retry, or Confirm to retry right now") — it is independent of this pipeline. **Panel carve-out (exception to the no-panel.js guardrail):** `panel.js:1675` renders the refine box for `rec-` engine rows and `_refinedNote` has a legacy reply-string branch — remove both, and make `handle_refine_behaviour`'s non-registry branch answer ERR_NOT_FOUND ("legacy rows are converted or deleted, not refined") instead of calling the dead path | `recording.py:374–387,861–871,898–1108`; `analysis.py:1397–1489`; `websocket_api.py:1152` | −250 |
| 1.9 | `Observation.to_dict` — no production caller (feed rows are hand-built dicts) | `models.py:102–108`; feed built at `__init__.py:942` | −7 |

**Acceptance:** suite green, mypy green, `test_purity` updated for moved/removed
modules. Commit each 1.x as its own commit with the
"Searched for other occurrences…" trailer.

---

## Phase 2 — Structural splits (moves, not rewrites)

Move code **verbatim** first; consolidate in Phase 3 once it has a new home.
`__init__.py`'s public surface (`Phil9000Runtime`, `async_setup_entry`, …) is
re-exported so imports and tests keep working.

### 2.1 `analysis.py` (1489) → five modules along its natural seams

| New module | Contents (current lines) |
|---|---|
| `agent.py` | Agent transport: `async_call_agent`, `_async_call_ai_task_agent`, `_ask_agent`, `_call_agent_with_json_repair`, `_negotiate_automation`, `llm_route_available`, `ai_enabled` (427–501, 104–278, 397–425) |
| `history.py` | Recorder reads: `_fetch_significant_states`, `async_collect_history`, `async_fetch_activity` (279–385) |
| `analysis_log.py` | The log subsystem: `log_run`, `_LlmPass`, `llm_pass` — self-contained lifecycle that `__init__` and `websocket_api` both touch (514–609) |
| `passes.py` | The four LLM passes: `async_run_analysis`, `async_run_recording_pass`, `async_run_native_refine`, (+ refine entry until Phase 1.8 removes one) (612–1083, 1262–1394) |
| `analysis.py` (residual) | Orchestration glue the panel/services call: `async_author_learned`, `_draft_via_switch` stays or joins `authoring.py` (1086–1259) |

### 2.2 `__init__.py` (1211) → three modules

- `runtime.py` (~440 lines): `Phil9000Runtime` + its persistence/mutation/lock
  methods (93–531). The lock-order invariant (AGENTS.md) moves with it, unchanged.
- `events.py` (~170 lines): the ingest handlers and fan-out — `_event_handler`,
  `_ingest_press`, `_event_bus_handler`, `_hit_counter_handler`,
  `_handle_trigger_press`, `_push_activity_row`, `_publish_activity`,
  `_capture_recording` (875–1109).
- `__init__.py` (residual ~250): setup, unload choreography, services, nightly
  scheduling, panel registration.

### 2.3 `websocket_api.py` (1201) → split `async_setup`'s 26 handlers by the families it already comments

- `ws_recording.py`: the recording session commands (639–977) — and `handle_record_save`
  (~165 lines, the Create gate) is the one handler that gets its own module boundary.
- `ws_native.py`: native-automation + learned create/author + refine (965–1158).
- `websocket_api.py` (residual): behaviours listing/preview, monitoring/mute/observed
  config, the three live subscriptions, shared preamble helpers (61–204).

### 2.4 `recording.py` (1142) → three modules

- `recording.py` (residual ~450): session model, capture rules, `state_to_action`,
  `direct_native_automation`.
- `prompts.py` (~200): the prompt templates and builders (353–543, 861–871 until
  Phase 1.8).
- `automation_presentation.py` (~220): `summarise_automation`,
  `suggest_native_name`, `_summarise_trigger`, `_summarise_script_action` — panel
  presentation consumed by `websocket_api`/`analysis`/`learned`; it is everyone's
  dependency, which is how `recording.py` grew.
- (`extract_automation_yaml` + reply parsing stay with the passes' side or join
  `prompts.py` — judge at move time; keep it one decision.)

### 2.5 Tests follow the split

- `test_integration.py` (1343) splits along its own section comments:
  `test_events.py` (feed/presses/device triggers, ~630–900 → joins existing
  `test_presses.py` or a new file), `test_teardown.py` (unload/stop-flush/
  background-task/lock concurrency, ~894–1308), leaving `test_integration.py`
  the true cross-module smoke tests.
- `tests/helpers.py` absorbs `seed.py` (Phase 1.5).

**Acceptance:** every move commit is diff-reviewable (git moves + import fixes),
suite green, no public import breaks (re-exports where tests/panel rely on paths),
`test_purity` module list updated.

---

## Phase 3 — Consolidation (now that copies share a home)

Apply the project's own review-#7 rules to the copies found in the audit. Each
helper lands next to the code it serves — in the new modules, not a "utils" drawer.

| # | Consolidation | Evidence | Rule |
|---|---|---|---|
| 3.1 | One `_stage_under_command_lock(runtime, session, seen, proposal, id)` helper — kills the verbatim ×3 staging block and its identical error string | `analysis.py:1064–1076, 1380–1389, 1473–1482` | 1, 4 |
| 3.2 | One pass-preamble helper: agent-id lookup, `call` fallback, AI-disabled raise (with the per-pass verb), busy-skip, and the "Sending the … to {agent}" log (one definition of the `'the default conversation agent'` fallback) | `analysis.py:780–799, 977–996, 1106–1107, 1318–1331, 1446–1453`; raises at 634, 935, 1200, 1282, 1419 | 1, 3 |
| 3.3 | Use `AGENT_TUNING_HINT` at the two hand-rolled sites (one currently drops the reasoning-model explanation) | `const.py:239` vs `analysis.py:798, 1460` | 3 |
| 3.4 | One `mint_id()` helper pinning `{BEHAVIOUR_ID_PREFIX}{uuid4().hex[:12]}`; one `summary_fallback(config)` for the `"; ".join(summarise_automation(...))[:SUMMARY_FALLBACK_LIMIT]` ×3; give the `[:6]` preview cap a constant. Nuance: `models.py:244` mints a **bare** `hex[:12]` (no prefix) — the helper must keep both shapes or leave that site alone; id shapes are a persisted-format contract, do not "helpfully" unify them | `websocket_api.py:820,823,840`, `analysis.py:1054,1077`, `learned.py:236`, `recording.py:56`, `models.py:244` | 3 |
| 3.5 | One `dump_yaml_string(obj) -> str` in `yaml_store.py` owning the prompt/display YAML shape (`sort_keys=False, allow_unicode=True`), used by the three prompt sites and by `atomic_yaml_dump` (which writes to a file handle — the first audit draft said "route prompt dumps through atomic_yaml_dump", literally impossible since those sites need strings). Rule-1 sweep adds a fourth site the draft missed: `websocket_api.py:148` `preview_yaml` | `analysis.py:158,1258`, `recording.py:504`, `websocket_api.py:148` vs `yaml_store.py:32` | 4 |
| 3.6 | Fold the per-caller whitelist assembly into the one `build_allowed_entities` funnel: one `demonstrated + observed` builder, callers pass the session | `websocket_api.py:859,894`, `analysis.py:966,1311`, `learned.py:71` | 1 |
| 3.7 | Fix the two "not loaded" phrasings (`NOT_LOADED` vs `"PHIL9000 is not set up"`) and make the empty-evidence Create refusal route through `_send_native_gate_error` like its siblings (or record it as a second accepted residual in AGENTS.md) | `websocket_api.py:190` vs `const.py:243`; `websocket_api.py:881–888` | 4 |

**Not done (deliberately):** no generic "LLMPass framework" — the four passes keep
their differences explicit; the helpers only own what was verbatim. This is the
over-engineering guardrail of the whole plan.

---

## Phase 4 — Vocabulary and prose

### 4.1 One term per concept (audit finding 5.3)

Adopt this mapping and align names where it is a mechanical rename (no data-format
changes — persisted shapes keep their keys):

- **pattern** — the evidence shape (`triggers`/dedup key)
- **candidate** — a stored row awaiting review (was behaviour/candidate/draft)
- **automation** — a created native row (was native automation/recorded/learned row)
- **proposal** — the parked draft on the recording session
- **origin** — recorded | learned | converted (replaces `source` prose)

`BEHAVIOUR_ID_PREFIX = "rec-"` and id-shape-based origin detection stay as
persisted-format facts; the plan documents them in `models.py` as legacy-id contract.

### 4.2 Prose diet (~400–500 lines)

- Docstrings describe **current behaviour and invariants only**. Review citations
  ("review #8 F4", "Phase 4 retired…"), historical narrative, and rejected-alternative
  arguments move out of the code: the durable ones already live in AGENTS.md's
  decision log; the rest is git history.
- Keep prose that states a rule the code enforces or a caller must know. Keep the
  lock-order invariant, the midnight rule, the write-freeze policy — each is
  load-bearing.
- Target: integration prose share from ~25% to ~15%. A comment that exists to stop
  the next reviewer re-litigating a *declined* refactor moves to the decision log.

**Acceptance:** no behavioural change; `grep -i "review #"` over
`custom_components/` returns zero hits.

---

## What this plan does NOT do (over-engineering guardrails)

- No new frameworks, registries, dependency-injection, or config layering.
- **Phase 2 circular-import rule:** new leaf modules (`runtime.py`, `events.py`,
  `agent.py`, …) never import `__init__.py` — types the handlers need move to or
  stay in the leaf layer; `__init__.py` re-exports outward only. Import cycles are
  the classic way an HA integration fails at setup, not at test time.
- No merging of the declined refactors (debounce pairs, validate-closure factory,
  websocket guard shape) — AGENTS.md decision log stands.
- No rewrite of the concurrency design: locks, write-freeze and task tracking are
  test-pinned and move *as-is* (only their addresses change).
- No test framework change; `tests/helpers.py` gains the fixture factory, nothing else.
- No frontend (`panel.js`, 1735 lines) work in this plan — it deserves its own audit;
  splitting it out here would make this plan unfinishable.

---

## Impact estimate

| | Before | After (Option A) |
|---|---|---|
| Integration prod lines | ~9,550 | ~8,500–8,700 (−9–11%) |
| Files > 900 lines | 4 | 0 (largest ≈ 450–500) |
| Production-dead lines | ~550 | 0 |
| Stored-file bloat | `config` copy per automation row | gone |
| Prose share | ~25% | ~15% |

Robustness improves most where it is cheapest: every deleted write-only copy and
every duplicated block is a place the copies could silently drift apart.

---

## Suggested order of work

1. Phase 1 commits (1.1→1.6, 1.8→1.9; 1.7 deferred to 2.1), each independently
   shippable — do these first regardless of anything else in this plan.
2. Phase 2 splits, one file per commit family, `analysis.py` first (the others
   import it), then `__init__.py`, then `websocket_api.py`, then `recording.py`,
   then tests.
3. Phase 3 consolidation inside the new modules.
4. Phase 4 vocabulary + prose.
5. Ship as v0.18.0 ("the slimming") with a CHANGELOG note that legacy JSON refine
   is gone and pre-v0.17 conversion retires in v0.19.0.
