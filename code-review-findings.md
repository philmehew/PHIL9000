# PHIL9000 Code Review — Top 10 Findings

Full-repo review (all modules + tests). Findings are ranked by impact: correctness bugs first,
then parity/duplication risks, then robustness/hygiene. Each has file:line references and a
suggested resolution. Smaller findings are collected at the end as a backlog.

---

## 1. `proposal.py` and the whole "unified proposal pipeline" is unwired — the documented parity guarantee is aspirational

Severity: **high (architecture) · Verified: nothing in `custom_components/` imports `proposal`**

- `proposal.py` (`pattern_evidence_from_behaviour`, `pattern_evidence_from_recording`) is imported
  **only by tests** (`tests/test_proposal.py`).
- `models.PatternEvidence` and `models.Proposal` are used only by `analyser.evidence_signature` /
  `evidence_trigger_key` — which themselves have no production callers.
- Meanwhile the parity rule it was supposed to enforce ("recorded and learned evidence share one
  signature space, the two dedup against each other") is implemented ad hoc: real dedup goes
  through `behaviour_signature` (learned.py:215) and the recorded path normalises states
  separately.

**Related inconsistency that proves the risk:** empty-`to_state` handling diverges by path —
`proposal.py:66` maps empty → `*`, `direct_behaviour` (recording.py:1313) keeps `""`, and
`parse_automation_reply` (recording.py:999–1001) *drops* the step entirely. Three different
signatures from the same demonstration.

**Resolve:** decide — either wire the unified pipeline into production dedup, or delete
`proposal.py`, `PatternEvidence`, `Proposal`, `evidence_signature`, `evidence_trigger_key` and the
stale docs (`docs/unified-proposal-pipeline.md`), and keep parity by extracting one
`normalise_press_state(to_state)` helper used by every path (5 call sites: recording.py:1004–1011,
826, 860, 1313, proposal.py:66).

---

## 2. `RecordingSession.from_dict` keeps the OLDEST 100 items; live capture keeps the NEWEST

Severity: **high (data loss) · Verified**

- Capture: `recording.py:163–164` — `del bucket[:-MAX_ITEMS_PER_MODE]` (drops oldest, keeps newest).
- Load: `recording.py:253` — `for item in raw[:MAX_ITEMS_PER_MODE]:` (keeps first/oldest 100).

A session persisted with >100 captures then reloaded (HA restart mid-demonstration, or entry
reload) silently discards the newest rows — exactly the ones the user just demonstrated.

**Resolve:** `raw[-MAX_ITEMS_PER_MODE:]` + a regression test that round-trips an oversized session.

---

## 3. Naive datetimes crash recording load/comparison

Severity: **high (crash on hand-edited/legacy data)**

`RecordedItem.from_dict` (recording.py:118) does `datetime.fromisoformat(str(data["at"]))` with no
timezone guarantee. A file with `at: "2026-11-29T17:30:00"` (no offset — plausible from
hand-editing or legacy rows) yields a naive datetime, then:

- `recording.py:273`: `item.at.astimezone(UTC)` → `ValueError: astimezone() cannot be applied to a naive datetime`
- `recording.py:850`: `item.at >= trigger_item.at` → `TypeError` when mixed with aware items
  (e.g. those created by `refine_session_from_behaviour` via `datetime.now(UTC)`, recording.py:1211).

Same class of issue in `models.Behaviour.from_dict` (models.py:209–210): `time.fromisoformat`
raises on one bad row, taking down the whole store load — unlike the guarded
`RecordingSession.from_dict` (recording.py:233–236).

**Resolve:** one `ensure_utc(dt)` helper applied in both `from_dict`s; guard `Behaviour.from_dict`
time strings the way `RecordingSession.from_dict` guards its fields.

---

## 4. Stuck "running" banner: `async_run_behaviour_refine` failure path never logs a terminal entry

Severity: **high (verified UI bug) · analysis.py:1342–1362**

The success path clears `analysis_running` *before* the terminal `log_run` (the comment at 1342
explains: the last live-pushed entry must carry `running: False` or the panel banner sticks).
But both `except` handlers (1354–1362) log the error **while `running` is still True**, and the
`finally` clears the flag without logging again — exactly the bug the comment warns about. Every
other pass clears the flag inside its error handlers (analysis.py:888–894, 1238–1244).

**Resolve:** clear `runtime.analysis_running = False` before each error `log_run`, or — better —
extract the shared `async with llm_pass(...)` context manager (see finding 8) so the invariant
holds by construction. Add the missing test: failed refine asserts
`analysis_log[-1]["running"] is False`.

---

## 5. Whitelist bypass: template scan only matches single-quoted entity ids

**Severity: high (security/robustness of the hallucination guard)** · automation_validate.py:40–47

```python
_STATE_IN_TEMPLATE_RE = re.compile(r"states?\(\s*'([a-z0-9_]+\.[a-z0-9_]+)'\s*\)")
```

`{{ states("light.secret") == "on" }}` — double quotes, very common LLM output — passes the
whitelist scan entirely; the hallucinated entity is never checked. Same for `_STATE_SUBSCRIPT_RE`
and `_STATE_ATTR_RE`. Also note the entity-id regexes disagree between modules:
`automation_validate.py:22` allows domains starting with a digit, `subscriptions.py:27` requires a
leading letter.

**Resolve:** accept both quote styles (`['"]`) in the three regexes; move one canonical
`is_valid_entity_id` to `const.py` and use it in both modules. Add the missing test
(double-quoted template with a hallucinated entity must be refused).

---

## 6. No concurrency control on YAML persistence + uncancelled debounce timer

Severity: **high (silent data loss / reversion)**

- Every save path does `await hass.async_add_executor_job(runtime.store.save, list(...))` with no
  lock (`websocket_api.py:283, 452, 709`; `__init__.py:188, 204, 216`). Each call snapshots the list
  at call time, so two overlapping saves can write the older snapshot last — silently reverting a
  newer mutation (e.g. `handle_set_notes` racing the nightly analysis persist, or the hit counter
  at `__init__.py:655–667` which also has a lost-increment race on `record.hits += 1`).
- `schedule_event_save` (`__init__.py:251–269`) registers a 30 s debounce but never keeps the
  cancel handle; `async_unload_entry` (500–504) doesn't cancel it. An entry reload inside the
  window makes `_flush` fire against the popped runtime, and the new runtime's in-memory ring
  never sees those rows.
- No save-at-shutdown hook: up to 30 s of presses are lost if HA stops inside the debounce window.

**Resolve:** per-store `asyncio.Lock` (or a dirty-flag + single flush task); store the timer
cancel callback and cancel it in `async_unload_entry`; add a shutdown flush.

---

## 7. Weekday and time-window edge cases silently compile wrong automations

Severity: **medium-high (wrong automations, no crash)**

- **Weekday 0 = Sunday:** `models.Behaviour.from_dict` (models.py:208) never validates
  `weekdays`; `pattern_native.py:161` does `_WEEKDAY_NAMES[day - 1]` — `day=0` → index `-1` →
  silently `"sun"`; `day=8` → `IndexError`. A hand-edited `behaviours.yaml` compiles to the wrong
  day.
- **One-sided time window dropped:** `pattern_native.py:162` and `authoring.py:116` gate on
  `time_start and time_end` — a pattern with only one bound compiles with *no* time condition and
  fires around the clock. The analyser does allow `after`-only proposals.
- **`_normalise_weekdays` over-reaches:** automation_validate.py:107 converts any int under any
  key named `weekday` anywhere in the tree — including legitimate service-call payloads
  (`data: {weekday: 3}`); the walk should be scoped to time triggers/conditions.

**Resolve:** validate/clamp weekdays in `Behaviour.from_dict`; compile a one-sided bound as a
one-sided `after:`/`before:` condition (or refuse with a log); scope the weekday walk.

---

## 8. Three hand-rolled LLM author loops + five duplicated pass harnesses in analysis.py

Severity: **medium (duplication, ~300 removable lines, accidental behavioural drift)**

- The "call agent → `extract_automation_yaml` → repair retry → validate → accept" loop is written
  three times with accidental differences: recording pass has a *second* validation-refusal retry
  (analysis.py:801–855), `_author_pattern_yaml` tolerates the placeholder service
  (947–948, returning the un-normalised `config`), native refine has **no** validation retry and
  doesn't tolerate the placeholder (1187–1214). The identical repair-prompt text is pasted three
  times (804–810, 966–971, 1190–1195).
- All five passes repeat the harness: ai-enabled refusal, `analysis_running` check/set,
  `time.monotonic()`, "Sending …" log, the identical error handling, and the `finally`
  (e.g. 888–899, 1238–1248, 1354–1362). This is why finding 4's invariant broke in exactly one pass.
- Smaller repeats in the same file: identical recorder queries (150–161 vs 213–224), the
  `service_exists` lambda ×5, whitelist assembly ×4, `" ".join(reply.split())[:160]` ×4.
- Action-serialization is also duplicated across the parity boundary:
  `recording.py:832–841` ≡ `pattern_native.py:169–175` (byte-for-byte) — extract one
  `action_to_script_call()`; `_parse_hhmm` is verbatim duplicated (recording.py:946, analyser.py:510);
  `_PLACEHOLDER_SERVICE` and its substring-tolerance check are re-implemented in
  learned.py:51/86 and analysis.py:902/947 (and the substring match can false-positive on any
  error mentioning the service).

**Resolve:** extract `_author_yaml_with_retry(...)` (owning the repair text, retry policy and
placeholder tolerance — one explicit policy instead of three accidents) and an
`async with llm_pass(...)` context manager (fixes finding 4 by construction). Extract
`action_to_script_call`, `report_tolerates_placeholder` (token match, not substring), and a
shared `_parse_hhmm`/parsing module.

---

## 9. Blocking file IO on the event loop + no rollback if the automation reload call fails

**Severity: medium (HA loop stalls; broken-state left behind)** · automation_writer.py

- `async_set_automation` (92–95, 105–106), `async_delete_automation` (125–129) and
  `async_get_item` (138) do sync `open`/`yaml.safe_load`/`safe_dump`/`os.replace` directly in
  async functions — event-loop blocking, and `automations.yaml` can be sizeable. The rest of the
  codebase correctly uses `hass.async_add_executor_job`.
- The item is written to `automations.yaml` *before*
  `hass.services.async_call(..., blocking=True)`; if that call **raises**, the rollback only
  covers the "state is None/unavailable" branch (100–114) — the written item is left in the file
  with no rollback.
- `_read_items` (43–48) crashes on odd shapes: `dict(item)` raises `ValueError` if a hand-edited
  `automations.yaml` holds a mapping or a scalar entry — the whole create/delete/refine path dies
  on one malformed unrelated entry.

**Resolve:** move file IO to the executor; wrap the reload call in try/except with the same
rollback; make `_read_items` skip non-dict entries with a warning.

---

## 10. Unguarded `None` config entry + dead code from the retired detection engine

Severity: **medium (crashes + confusion)**

- `_entry(hass)` (websocket_api.py:152–156) can return `None` and is dereferenced unconditionally
  in `_async_set_mute` (518), `handle_set_observed` (560), `handle_set_domains` (606) — all three
  check `runtime` but never `entry`. Add an `ERR_NOT_FOUND` guard.
- Dead/no-op code from the retired engine:
  - `analysis.py:1163–1164`: `allowed.add(automation_id and "")` — always `""`, adds nothing
    (verified). Delete.
  - `engine.py:35–36`: `rebuild_index()` is an explicit no-op still called at analysis.py:654.
  - `ANALYSIS_REPLY_SCHEMA` (analyser.py:102–109) — test-only; analysis.py:292's docstring
    wrongly claims the reply "is validated against" it.
  - `models.Behaviour.confidence` / `cooldown_seconds` — full prompt/parse/serialise round-trip,
    never consulted at execution time. `const.py` `OPTION_COOLDOWN_DEFAULT` /
    `DEFAULT_COOLDOWN_DEFAULT` are saved by the config flow but never read.
  - `build_recording_prompt`, `RECORD_PROMPT_TEMPLATE`, `RECORD_REFINE_TEMPLATE`,
    `RECORD_REPLY_SCHEMA`, `proposal_to_behaviour`, `direct_behaviour`, `apply_refined_definition`
    (recording.py:293–437, 891, 1132, 1279, 1224) — test-only remnants of the retired JSON flow.
    The one production remnant (`analysis.py:1305–1321`, behaviour refine via
    `parse_automation_reply`) targets engine behaviours that no longer exist after conversion —
    confirm and retire with the rest.
  - `yaml_store.py` `upsert`/`remove` helpers (70–84, 237–247) — test-only, and would block the
    loop if revived.
  - Stale docs: `PLAN.md:70` still describes `phil9000_behaviour_detected`; `README.md:31`
    advertises the detection engine.

---

## Backlog (smaller findings worth batching)

- `merge_event_history` (activity.py:74–75) drops recorder rows for any entity the ring *ever*
  mentions — should intersect by `(entity_id, at)`, not by entity.
- Use `dt_util.utcnow()` instead of `datetime.now(UTC)` (websocket_api.py:91, 885; analysis.py
  ×5; learned.py:232; recording.py:149, 1211) to match recorder timestamps and HA's clock.
- `hass.async_block_till_done()` in websocket handlers (websocket_api.py:529, 576, 610) waits on
  the *whole loop's* work — likely unnecessary and can stall the panel.
- `handle_record_save` name fallback (websocket_api.py:803–807): a deliberate "Recorded routine"
  name is silently overwritten; derived names skip the `[:120]` truncation applied to others.
- `_looks_like_timestamp` (recording.py:82–90) false-positives on basic-format dates
  (`20260101`) — a numeric sensor state gets wildcarded to `*`.
- `convert/automation` template injection: `pattern_native.py:78–79, 149` interpolate `to_state`
  into Jinja without escaping — a state containing `'` or `{{` breaks/alters the template.
- `extract_automation_yaml` (recording.py:594–595) silently takes the first of a multi-automation
  list; log a warning.
- `panel_custom` registration (`__init__.py:484–492`) is deprecated in recent HA — verify target version.
- Five copy-pasted atomic-write blocks in `yaml_store.py` (52–235) — extract `_atomic_yaml_dump`;
  `AnalysisLogStore.save` omits the `version` key the other four write.
- Triplicated subscribe/unregister closures and the duplicate "single loaded entry" resolution
  (websocket_api.py:44–48 vs 152–156 vs 196–201); recording snapshot built twice
  (websocket_api.py:67–79 vs `__init__.py:241–249`).
- `_drop_trigger_duplicates` (automation_validate.py:217→83) mutates the caller's config dict
  in place; `_normalise_weekdays` is correctly pure — make it pure too.
- Placeholder-service tolerance (learned.py:86, analysis.py:947) uses substring matching and
  returns different objects (`compiled.config` vs raw `config`), both bypassing normalisation.
- `async_run_behaviour_refine` in-flight guard is check-then-set with no encapsulation — one
  added `await` in any preamble creates a real race (also analysis.py:432, 740, 1116, 1278).
- Pre-trigger actions bucket to trigger 0 (recording.py:848–852) and can flip `paired` —
  user-demonstrated rhythm silently altered.
- Out-of-order `RecordedItem`s render negative gaps into the LLM prompt (recording.py:274) and
  clamp to 60 s in `direct_behaviour` (1310–1311) — sort `session.triggers` by `at` first.

---

## Suggested test additions alongside fixes

1. Round-trip an oversized recording session (finding 2).
2. Failed refine asserts `analysis_log[-1]["running"] is False` (finding 4).
3. Double-quoted template with hallucinated entity is refused (finding 5).
4. Reload race: mutate + reload entry inside the debounce window; assert no lost rows (finding 6).
5. Out-of-range weekday and one-sided time window in `compile_behaviour` (finding 7).
6. `automations.yaml` with a mapping/scalar entry doesn't kill the writer (finding 9).

---

## Resolution status (implemented)

Every finding was independently re-verified against the code before acting. All
fixes are green: **351 tests pass**, full pre-commit (ruff format/check, mypy,
markdownlint, node) clean, suite order-stable.

| # | Status | What was done |
|---|--------|---------------|
| 1 | ✅ Wired | `proposal.py`/`PatternEvidence`/`evidence_trigger_key` now used in production. Nightly reserves recorded chains (`_reserved_trigger_keys` → `parse_analysis_reply(reserved_trigger_keys=…)`), so it won't re-propose a demonstrated routine. Extracted `normalise_press_state` used by every path, killing the 3-way to_state divergence. Test: `test_nightly_wont_repropose_a_recorded_chain`. |
| 2 | ✅ Fixed | `RecordingSession.from_dict` keeps `raw[-MAX:]` (newest). Test: `test_load_keeps_newest_captures_when_over_cap`. |
| 3 | ✅ Fixed | `ensure_utc` helper applied in `RecordedItem.from_dict` + `started_at`; `Behaviour.from_dict` guards time/weekday fields (`parse_time_or_none`, weekday coercion). Kept `yaml_store.load` fail-loud (silent skip would delete rows on next save) — verified via the existing SETUP_RETRY test. Tests: `test_from_dict_coerces_naive_timestamps_to_utc`, `test_from_dict_coerces_invalid_weekdays`, `test_from_dict_drops_malformed_time_bound`, `test_malformed_time_field_still_loads_via_store`. |
| 4 | ✅ Fixed (by construction) | Originally a direct fix in `async_run_behaviour_refine`; now guaranteed structurally — see #8. Tests: `test_refine_failure_clears_running_banner`, `test_native_refine_failure_clears_running_banner`. |
| 5 | ✅ Fixed | Three template regexes accept `['"]`; `automation_validate` uses `subscriptions.is_valid_entity_id` as the single entity-id definition. Tests: `test_validator_refuses_double_quoted_template_entity`. |
| 6 | ✅ Fixed | `asyncio.Lock` per store (`async_persist_behaviours`/`async_persist_native`) — all `runtime.store.save` callers routed through the lock; debounce cancel handle stored and cancelled in `async_unload_entry`, which now flushes events + behaviours (covers HA stop). Test: `test_unload_flushes_buffered_events`. |
| 7 | ✅ Fixed | Weekdays coerced to 1..7 in `Behaviour.from_dict` and defended in `compile_behaviour`; one-sided windows compile one-sided (`after`/`before` independently); `_normalise_weekdays` scoped to time triggers/conditions only. Tests: `test_one_sided_window_compiles_one_sided`, `test_out_of_range_weekday_is_dropped_at_compile`, `test_validator_leaves_weekday_payload_outside_time_nodes`. |
| 8 | ✅ Done | Full harness landed. All five LLM passes (`async_run_analysis`, `async_run_recording_pass`, `async_run_native_refine`, `async_run_behaviour_refine`, `async_author_learned`) now run under one `async with llm_pass(...)` context manager that owns the re-entry guard, the running flag, timing, the started line and — in a `finally` — exactly one terminal line logged *after* the flag is cleared, then persists the log. Finding #4's clear-before-terminal ordering can no longer be forgotten. Dedup also: shared `_repair_prompt` (was 5 pasted copies), `_automation_yaml_reply` (parse→retry→parse, was duplicated in the proposal + native-refine passes), `_ask_agent` (friendly transport error), and `automation_validate.report_tolerates_placeholder` (one token-accurate rule, was 2 substring checks that could forgive an unrelated error naming the service). Added the missing native-refine failure test before refactoring. Suite + mypy + pre-commit green. |
| 9 | ✅ Fixed | `automation_writer` file IO moved to `async_add_executor_job`; `async_get_item` made truly async (callers awaited); reload wrapped with rollback-on-raise (no second reload, per the ReloadServiceHelper deadlock caveat); `_read_items` skips non-mapping entries. Tests: `test_reader_skips_malformed_entries`, `test_writer_rolls_back_when_reload_raises`. |
| 10 | ✅ Done | Removed dead `allowed.add(automation_id and "")`; added `entry is None` guards in mute/observed/domains handlers; corrected the `ANALYSIS_REPLY_SCHEMA` docstring (it is deliberately NOT HA-validated today — the review's claim there was wrong); stale docs marked (README `main.py`, PLAN.md historical banner). Dead JSON-flow code deleted from `recording.py` after per-symbol verification: `build_recording_prompt`, `RECORD_PROMPT_TEMPLATE`, `RECORD_REFINE_TEMPLATE`, `RECORD_REPLY_SCHEMA`, `direct_behaviour`, `proposal_to_behaviour`, `apply_refined_definition` (+ `_format_known`) — the superseded JSON save path, unused since `handle_record_save` moved to `direct_native_automation`. The RECORDED refine path (`build_behaviour_refine_prompt`, `parse_automation_reply`, `refine_session_from_behaviour`) is **live** (`handle_refine_behaviour`'s legacy-row fallback) and was kept. Dead-only tests deleted (8); the two tests that seeded rows through `proposal_to_behaviour`/`direct_behaviour` were rewritten onto the live `Behaviour(...)` constructor and `direct_native_automation`/`pattern_evidence_from_recording`, preserving their coverage (incl. the press-step exact/wildcard contract). |

## Backlog — since cleared

- **`rebuild_index` no-op** — removed from `BehaviourRegistry` (engine.py) together with its
  only call site in `analysis.py`. Nothing indexed since the live matcher was retired.
- **Cooldown setting** — `OPTION_COOLDOWN_DEFAULT` / `DEFAULT_COOLDOWN_DEFAULT` deleted
  (const.py). The config flow no longer shows the field or saves the key, and the label is
  gone from `strings.json`/`translations`. `Behaviour.cooldown_seconds` per-row is *not*
  dead (drafts/panel use it) and stays. Tests now assert a save never (re)introduces
  `cooldown_default`; the reveal test's typed-before-reveal survivor field is now
  `notify_entity`. (Entries saved earlier keep the stray key in their options — harmless,
  nothing reads it.)
- **`yaml_store` atomic-write duplication** — the five hand-rolled mkstemp/`os.replace`/
  cleanup blocks collapsed into one `_atomic_yaml_dump(path, payload)` helper.
- **`ANALYSIS_REPLY_SCHEMA`** — kept deliberately (user decision): it is the forward-ready
  spec for HA `ai_task` structured output, blocked on Home Assistant's LLM serializer
  handling of the UNSUPPORTED sentinel, with its shape pinned by
  `test_reply_schema_matches_the_parser_contract` so the spec cannot drift. The `agent_id` setting
  description (strings.json/translations) and the `_agent_selector` docstring no longer
  claim HA validates replies against it today — PHIL9000's own parser does.
