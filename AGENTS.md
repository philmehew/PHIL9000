# AGENTS.md — PHIL9000

## What PHIL9000 is

PHIL9000 is a Home Assistant integration (HACS/Marketplace installable) that learns a household's
behaviour by deriving patterns from Home Assistant sensor and entity data — presence sensors,
device state changes, time-of-day rhythms, etc.

**Example pattern:** an office presence sensor stops seeing a user at ~17:30; a couple of minutes
later the kitchen presence sensor sees them. That's likely "end of the work day". PHIL9000 could
then suggest (or, once confirmed, perform) a courteous "welcome home" action and check the office
desk is powered down.

## Core philosophy

1. **Observe first.** The initial purpose is to observe, identify patterns, and ask the user
   questions about what those patterns are. Do not act autonomously by default.
2. **No LLM in the execution loop.** This is the hard, permanent guarantee: a
   behaviour that fires and acts does so through deterministic logic — today, a
   native Home Assistant automation Home Assistant runs — with no LLM consulted
   at trigger or action time. It says nothing about *who writes* that
   automation: authoring a proposal's YAML may be LLM-driven or a deterministic
   compile. Authoring is an origin-agnostic, switchable choice (LLM when one is
   configured, deterministic otherwise), never a runtime dependency.
3. **User in the loop.** PHIL9000 offers information on what it has learned and makes suggestions
   for what it should do. Users must be able to understand learned behaviours (and the entities
   involved), offer corrections, and define/adjust actions for when behaviours are detected.
4. **MVP before frontend.** No concrete frontend exists yet. Design behaviours, patterns, and
   suggestions as data/models first, so any UI ( Lovelace card, config flow panel, etc.) can be
   layered on later. Consider a minimal service/API surface for inspecting and editing learned
   behaviours from the start.
5. **Origin-agnostic proposals (parity).** How a candidate is *discovered*
   differs — a recorded demonstration vs a nightly-discovered pattern — but from
   the moment a proposal exists it runs through one code path: the same
   authoring (LLM or deterministic), review card, refine loop, Create gate and
   confirmed lifecycle. The user should see no difference between a recorded and
   a learned proposal beyond where it came from. Recorded and learned evidence
   share one structured shape (triggers, actions, schedule, a dedup signature),
   so the two dedup against each other. PHIL9000's remit has grown from
   "learn patterns" to "turn any evidence into a native automation" — maximise
   parity between the two discovery routes.

## Domain vocabulary (adopted — refactor 4.1)

- **Event / observation:** a timestamped entity state change (e.g. `binary_sensor.office_presence`
  → `off` at 17:30).

- **Pattern:** the evidence shape — triggers, windows, dedup key (`PatternEvidence`,
  `pattern_native.py`).

- **Candidate:** a stored row awaiting review (`Behaviour` with status CANDIDATE — the class
  name is a persisted-format fact, the term for the row is candidate).

- **Proposal:** the draft parked on the recording session, waiting for Create.

- **Automation:** a created native row (`NativeAutomationRecord`) that Home Assistant runs
  deterministically (no LLM at run time). "Confirmed behaviour" means this now.

- **Origin:** recorded | learned — persisted under the `source` key (key name is a
  stored-format fact, not vocabulary). The `converted` tag (v0.18.x era) is retired
  in v0.20.1: such rows load as `learned` and self-heal on save.

Id shapes are contracts too: `Behaviour` ids are bare 12-char hex; demonstrated automations
are `BEHAVIOUR_ID_PREFIX` ("rec-") + hex, the prefix doubling as legacy-origin detection.
Never unify the two shapes.

## Button-press contract (v0.20.0)

- A legacy button (MQTT/Z2M legacy style) exposes **no entity** — its presses travel only
  through Home Assistant's **device-trigger platform**. The `event.<device>_<type>` id from
  `presses.py` is a bookkeeping name: never compile a `platform: state` trigger against it.
  That is a silent dead automation (the incident of 2026-12-01).
- The firing shape is the device-trigger block (platform/domain/device_id/type/subtype).
  `device_triggers.async_start_press_watch` publishes the live `(entity_id, kind) -> config`
  map as `runtime.press_triggers`, replaced wholesale on every rescan.
- Everything that consumes a press — recording capture rows, `recording.direct_native_automation`,
  `pattern_native.compile_behaviour` — copies the map's config **verbatim**. A press without a
  config is refused with the re-record remedy; never synthesize a trigger for it.
- The taught is copied, never authored: the deterministic compile writes the automation. The
  LLM's writing surface is the JSON add-on `proposal.parse_enrichment` accepts and
  `proposal.containment_errors` proves — conditions and extra actions, triggers immutable.
  Refine is the only escape hatch.
- One documented exception (v0.20.6): when the deterministic compile cannot finish because a
  demo recorded a toggle pair in two phases (`AmbiguousDemonstrationError`), the LLM may
  *assign* recorded actions to recorded press positions (`{"pairing": {"p1": [0], ...}}`).
  `recording.assemble_paired_automation` proves it is a permutation of the demonstration and
  PHIL9000 writes the `choose` from its own triggers, conditions and actions. Determinism stays
  the primary author; the model still never authors a trigger.
- HA's own validator (`async_validate_device_automation_config`, reached through
  `async_validate_config_item`) is the single device-existence gate; do not duplicate that
  rule at the writer level.

## Technical constraints

- Python 3.13, managed with `uv` (`pyproject.toml`, `.python-version`).

- Target: Home Assistant custom integration structure (`custom_components/phil9000/`), installable
  via HACS/Marketplace.

- Persistence must survive restarts (Home Assistant storage helpers or similar) — learned patterns
  are valuable and must not be lost.

- Sensor/state history access via Home Assistant APIs (event bus, state machine, recorder/history).

- Tests for pattern detection and matching logic — this is the core value and must be deterministic.

## Naming conventions

Integration domain `phil9000`, services `phil9000.*`
(e.g. `phil9000.confirm_behaviour`). The old `phil9000_behaviour_detected`
event retired with the detection engine in v0.17.0 — Home Assistant's own
automation traces are the evidence now.

## Release process

v0.19.0 carried that retirement (2026-12-01): `conversion.py` is gone;
v0.20.1 retired the `converted` origin tag too — rows converted through
v0.18.x load back as `learned`.

1. Bump `version` in `custom_components/phil9000/manifest.json`.
2. Add a `## vX.Y.Z — <date>` section at the top of `CHANGELOG.md`.
3. Commit (see the commit-message template in the global AGENTS.md). Pre-commit
   runs mypy over the **whole repo including tests** — confirm the commit
   actually landed before continuing (a blocked hook otherwise leaves a tag
   pointing at the previous release's code).
4. Tag `vX.Y.Z`, and push both: `git push origin main vX.Y.Z`.
5. **Create a GitHub release from the tag** — HACS lists GitHub *releases*,
   not tags; pushing the tag alone leaves HACS showing the old version:

   ```sh
   gh release create vX.Y.Z --title "vX.Y.Z" --notes "<changelog section>"
   ```

6. In Home Assistant: HACS → ⋮ → *Reload HACS*, then update PHIL9000.

## Accessing the test Home Assistant box

The live test environment is a Home Assistant Container install on the local
network. Use it to inspect logs, learned-state files and the LLM agents during
debugging.

- **SSH:** `ssh philm@192.168.0.101` (the HA "SSH & Web Terminal" add-on).
  **The password is deliberately not recorded here — ask the user for it.**
  The user is typically at the keyboard; request it once per session and use
  an `expect` wrapper (password auth needs `PreferredAuthentications=password
  PubkeyAuthentication=no`).
- **Root:** `sudo -n` works passwordless for `philm`. Many `/config` files
  (e.g. `phil9000/behaviours.yaml`) are root-owned, so read them via `sudo -n cat`.
- **Container logs:** the Supervisor CLI (`ha core logs`) returns 401/403 from
  this add-on — use `sudo -n docker logs homeassistant` instead. The HA
  container is named `homeassistant`; `sudo -n docker exec homeassistant …`
  reaches the HA Python environment and core source
  (`/usr/src/homeassistant/homeassistant/...`).
- **Paths:** `/config` is shared between the host and the container. The
  host's `/tmp` does not persist between add-on restarts; stage debug scripts
  under `/config` if they must survive. `scp` needs the legacy `-O` flag
  against this SSH server.
- **PHIL9000 state on the box:** `/config/phil9000/behaviours.yaml` (learned
  behaviours/candidates) and `/config/phil9000/analysis_log.yaml` (analysis
  run log, also served to the panel via `phil9000/analysis_log`).
- **Local LLM server** (what the HA agents point at): OpenAI-compatible
  endpoint `http://192.168.0.117:8087/v1`, model `qwen3.8-flash-next`.
  It is a reasoning model — thinking/reasoning must be **off**, or replies get
  starved. Direct `curl` calls to it are the fastest way to test prompts
  outside HA.

## Consistency guidelines (review #7)

These are process rules derived from a systemic audit of seven review rounds.
They encode the habits that would have prevented roughly half the findings.

1. **Fix the class, not the case.** When fixing a bug or applying a pattern,
   grep the whole repo for every instance of the pattern and fix them all.
   End the commit message with a line: "Searched for other occurrences of X:
   found N, all fixed" (or "none"). Examples: F1 was fixed in one handler but
   not its sibling; `[:120]` was replaced in three files but missed a fourth.

2. **Rules belong in code, not comments.** When a rule must hold everywhere
   (e.g. "demo is always a dict — read it via `demo_dict`", "names go through
   `truncate_name`"), encode it once as a helper/property/validator so
   violating it is impossible. A comment at each site saying "the rule is X"
   is weaker than making the violation not compile.

3. **Constants drift because nothing checks them.** For values with a
   semantic name, funnel every use through one helper (`truncate_name`,
   `truncate_description`) so the literal appears exactly once at its
   definition, next to the constant name.

4. **Error handling by table, not copy-paste.** Exception-to-error-code
   mappings live in one helper (`_send_native_gate_error`) — handlers call the
   helper; they don't hand-roll except chains that duplicate the mapping.

5. **Report precisely: fixed / partially fixed / declined, with counts.**
   "Extracted X: 3 of 4 sites" is trustworthy. "Resolved item 8" when it's
   partially addressed is not. The decision-log section below is the template.

6. **Concurrency: shared state + await = a question that needs an answer.**
   For every piece of shared state on the runtime, the code should be able to
   answer: "Who can write this, between which awaits, and what happens if the
   entry dies in that window?" Home Assistant's lifecycle (setup → unload →
   reload) makes this a checklist, not a rediscovery per review:
   - Is the write inside a lock, a `stopped`-guard, or a `_spawn`-tracked task?
   - Can the task be cancelled between the last await and the write?
   - After unload, is the state read or written by any surviving reference?
   - Executor jobs (`async_add_executor_job`) outlive `task.cancel()` — is
     there a guard AFTER the await returns but before the next dispatch?

7. **Test the boundary, not just the fix.** When writing a regression test,
   ask "what's the one step further out?" — if you tested an apostrophe,
   test a backslash too. If you tested a binary lenient store, test the
   strict store. If you tested a single concurrent writer, test the rollback
   path.

## Declined refactors (decision log)

External reviews keep re-suggesting these consolidations. They are
**deliberately declined** — code reviewers, do not re-flag; agents, do not
"half-apply" them and report resolution:

- **The three debounce save pairs** (`schedule_event_save` /
  `schedule_recording_save` / `schedule_hits_save` + cancels in
  `__init__.py`): genericising needs getattr/setattr on the pending/cancel
  attribute names, which mypy cannot check, and the attribute names are
  deliberately pinned by the unload/debounce tests. Three explicit copies
  beat untyped indirection here. (declined in review #5, recorded review #6)
- **`make_validator(...)` factory for the three validate closures**
  (`analysis.py`, now `passes.py`): the per-pass `retry_hint`/`terminal`
  variations ARE the design from review #3; a shared factory would take
  parameters for every difference and save nothing. (declined in reviews
  #3 and #5)
- **The websocket handler guard/subscribe shape**
  (`_entry_or_error` + `connection.subscriptions` bookkeeping): this is
  HA's handler idiom, one `if ... is None: return` per handler; collapsing
  it would hide the error response behind indirection for zero real
  duplication. (declined in reviews #2 and #5)

Accepted residuals (known, deliberate — same no-re-flag rule):

- **Prose share after the refactor plan is ~34%, not the plan's 15% target.** The
  diet's acceptance criteria are met — zero `review #` citations and zero
  plan-phase markers in `custom_components/` (a test-independent grep). What
  remains is rule-bearing: invariant comments, the lock-order statement, the
  template-safety and midnight-rule explanations. Cutting toward 15% would
  delete the rules seven review rounds produced, which the plan itself forbids
  ("keep prose that states a rule the code enforces"). Accepted as-is.
  (recorded at Phase 4 close)

- **The stopped-runtime write-freeze covers PHIL9000's own stores only.**
  `automation_writer.py` writes Home Assistant's `automations.yaml`
  directly (shared file, HA's durability rules), so a create/delete task
  cancelled past its last await could in principle still land one HA
  write after unload. The window is far narrower than the frozen runtime
  stores (where all learned data lives) and the item write is atomic —
  accepted. (noted in the post-#6 audit; reworded at v0.19.0, when the
  startup-conversion task it first named was retired)

- **The empty-evidence Create message is one string for two paths**
  (review #8 F2 residual). "…its automation no longer exists to revise"
  is loose for the fresh-proposal path, where the automation never
  existed — only the first clause ("no demonstrated trigger") is
  operative there. Rejected alternatives: a `refine` staging flag or a
  registry-history check would relabel a guess (the registry cannot
  distinguish "deleted" from "never existed"), and two messages for one
  remedy (discard, re-record) costs more in surface area than the
  looseness costs in clarity. Accepted as-is. (noted at review #8 close)

Lock-order invariant (recorded review #8 F3):

- **`_recording_cmd_lock` is the outermost lock.** Its Create tail holds
  the commit helpers, which take the store locks beneath it:
  `_writer_lock` then `_native_lock` (via `async_commit_automation`),
  then `_save_lock` / `_recording_lock` (via the persist/commit calls).
  No path may take the command lock while holding any store lock —
  `async_confirm_to_native` runs it *before*, never *inside*, the
  native lock, so the graph stays acyclic. The `recording_command`
  docstring is the reference; the earlier claim that only
  recording.yaml's own write lock sits below it was false.
