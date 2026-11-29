# One proposal pipeline — maximum recorded/learned parity

**Goal (user direction 2026-11-29):** a proposal is a proposal. How it was
*discovered* (a recorded demonstration vs a nightly-discovered pattern) is the
ONLY thing that differs; from the moment a proposal exists it runs through one
authoring path, one review card, one refine loop, one Create gate and one
confirmed lifecycle. The end user sees no difference beyond provenance. We are
optimising for *maximum parity*, not incremental alignment.

**Remit note:** PHIL9000 grew from "learn patterns" to "turn any evidence into a
native Home Assistant automation". Recording was built after learning and is now
the more mature path; the two are converging on Recording's shape. This doc
supersedes the v0.18.0 framing in the Phase 5 history below and holds that
release — the work becomes one parity program, not a standalone ship.

**Decisions this version locks in (were open before):**

- Learned gets the explicit **"✨ Propose automation"** step (like Recording) —
  authoring on-demand rather than every night, and room to add detail at
  propose time. This is the target *timing*; the authoring *mode* switch (E3/E4)
  already governs every authoring site, including the nightly meanwhile.
- **Unified evidence shape**: a recorded demonstration and a learned pattern
  carry the SAME structured data (ordered triggers, actions, schedule, and a
  dedup signature). Recorded evidence is enhanced to carry the signature +
  schedule so **recorded and learned dedup against each other**.
- **Authoring switch on `llm_available`**: no LLM configured → deterministic
  build (the only option); LLM configured → LLM by default, with deterministic
  as an explicit alternative, selectable per proposal at the Propose step.
- **LLM failure falls back to deterministic, loudly** — never silently.
- **Hold v0.18.0.** The uncommitted Phase 5 work folds into this program.

## The pipeline (discovery is the only fork)

```text
discovery (the ONLY origin-specific step)
  recorded:  human demonstrates  → captures triggers/actions/notes
  learned:   nightly sees pattern → pattern steps/gaps/window (+ audit)
        │  both produce Proposal{origin, evidence: PatternEvidence}
        ▼
  ───────────────── one origin-blind path ─────────────────
  Propose   author draft:  LLM (default when available) | deterministic
                           LLM pass → validate → repair → validate
                           fail → deterministic fallback, FLAGGED
  Review    one proposal card (summary + YAML), per-proposal authoring choice
  Refine    edit the draft through the native-refine mechanism (LLM)
  Create    validate → write to HA → registry row  (async_commit_automation)
  Lifecycle hits / enable / Open / drift / delete / confirmed card — already shared
```

Nothing below the discovery fork reads `origin` except to draw a provenance line
and (for learned) drive the nightly's keep-learning behaviour.

## Decisions

### E1 — `PatternEvidence`: one shared, dedup-driven schema (extensible)

One common schema for both origins — but a **superset**, not a
lowest-common-denominator: it carries whatever either origin needs for effective
dedup, and each origin fills the fields it has while the shared pipeline reads
only the common keys. Extend it as dedup needs grow; never branch the pipeline
per origin.

Fields (shared type, filled per origin):

- `triggers`: ordered `BehaviourStep`s (entity, to_state, max_gap_seconds). A
  recorded demo's captured triggers become steps (last = trigger, earlier =
  ordered conditions — what `compile_behaviour` assumes); a learned pattern's
  steps fill it directly.
- `actions`: ordered service calls to replay (a demo's captured actions; a
  learned pattern's actions, usually empty → placeholder). Same trigger with a
  different action is a *variant*, not a duplicate — so actions are held here and
  inform dedup, but are not part of the identity signature.
- `weekdays` / `time_start` / `time_end`: schedule (learned has these; recorded
  now also records them when the demo implies a window).
- **Two dedup keys**, both derivable from the above so they can never drift:
  - `signature` (tight) — `triggers + schedule`; exact-duplicate identity.
  - `trigger_key` (loose) — the ordered `(entity, to_state)` sequence ignoring
    gaps/times; catches near-duplicates where the model "restates" a pattern with
    shifted windows (a real behaviour we guard against today).
- Provenance/context the shared schema carries without branching: `origin`,
  `occurrences` (audited, learned), `notes` (demo free text / LLM description),
  `created_at`.

`Proposal = {id, origin, evidence: PatternEvidence, name, description, notes,
draft?: config, authored_by?, status}`.

The pattern is retained as *evidence* for every proposal even once an LLM has
authored richer YAML: it is the dedup keys, the Create gate's deterministic
fallback source, and (for learned) the nightly's keep-learning input. This is
the resolution of the earlier "the pattern is the currency" tension — it stays,
just as evidence rather than as the thing Create compiles.

### E2 — Cross-origin dedup

`behaviour_signature(triggers, weekdays, window)` becomes universal:

- The nightly's `seen` set includes recorded proposals' signatures (pending and
  created), so it will not re-propose what someone demonstrated.
- `record_save` refuses (with a pointer to the existing proposal/automation) a
  demonstration whose signature already exists.
- One signature space, one dismissed memory.

### E3 — Authoring: one switch, per-proposal choice, loud fallback

`author(proposal, mode) -> validated draft`, mode ∈ {`llm`, `deterministic`}:

- `deterministic`: **two pure compilers behind the one `author()` seam**,
  dispatched by *evidence shape*, never by a UI branch:
  - a discovered sequence → `compile_behaviour` (one trigger on the last step,
    earlier steps as gap/order conditions, flat actions);
  - a demonstration → `direct_native_automation` (one trigger per capture,
    per-trigger action buckets, `choose` for toggle-pairs).
  - **Spike finding (2026-11-29), supersedes the earlier "collapse" hope:** a
    recorded demo does *not* reduce to the flat sequence shape. `compile_behaviour`
    reads `Behaviour` (ordered steps → single-trigger automation); a demo is a
    *set of independent triggers each owning its actions* (multi-trigger +
    `choose`). Running a demo through `compile_behaviour` would treat a toggle
    as a temporal sequence and break it. So `PatternEvidence` is the shared
    **dedup / review / LLM-context** view (it unifies cleanly — see E1/E2), but
    the deterministic build keeps two tested compilers. This is still one code
    path at the seam and origin-blind to the user; it is not one literal
    function, and pretending otherwise would cost recorded determinism.
- `llm`: the existing recorded `async_run_recording_pass` machinery, pointed at
  the evidence (demonstration text OR pattern + history digest) → YAML →
  `validate_native_automation` → repair retry.
- Default mode = `llm if runtime.llm_available else deterministic`.
- **Per-proposal override** at the Propose step: "✨ Propose automation" (LLM,
  shown when available) and "Build from what I have" (deterministic, always).
  Both are origin-blind; the card is identical for recorded and learned.
- **Fallback, loudly:** choosing LLM and having it fail validation after repair
  auto-runs `deterministic`, sets `authored_by="deterministic (fallback)"`, logs
  the rejection to the Analysis log, and the card shows
  "The model's proposal was rejected (<reason>) — built from the
  demonstration/pattern directly instead. Press ✨ again to retry the model." A
  deliberate "Build from what I have" shows no warning. The draft is only ever a
  proposal (nothing lands until Create), so the fallback is always safe.

### E4 — Authoring mode is one switch, applied at every authoring site

There is exactly one authoring decision — `analysis._draft_via_switch` (built
on `authoring.decide_authoring_mode`) — and **every** site that authors a
draft routes through it: the nightly draft gate, the on-demand learned Propose
(`async_author_learned` / `phil9000/learned_author`), and the recorded flow.
None hardcodes a mode. With no LLM route everything is deterministic; with a
route it is LLM (loud deterministic fallback). "The nightly is deterministic"
is therefore not a property of the nightly — it is just what the switch
resolves to today, because the test install has no configured model.

The panel button has shipped: a learned candidate card shows **✨ Propose
automation** (mode `llm`, only when `llm_available`) and **Build from what I
have** (mode `deterministic`, always), both calling `phil9000/learned_author`;
Create appears once a draft exists. The card is therefore the same author→
preview→create affordance a recorded proposal offers, just seeded by the
nightly instead of a demonstration.

The on-demand timing has also shipped: **the nightly is now a discoverer
only** — it stores the patterns it finds as evidence and authors *no* draft. A
learned candidate becomes a proposal only when the user presses ✨ Propose (or
Build from what I have), exactly as a recorded demonstration is proposed on
demand. The nightly draft gate (and its "refinement refused / no valid
automation" reverts) was removed: a pattern that cannot be expressed natively
now stays as evidence and refuses at Propose time rather than being silently
eaten at discovery. Killing weak patterns is the Phase C support audit's job,
not the nightly compiler's.

**Notes before proposing (learned parity).** `Behaviour.notes` (serialized,
never part of the signature) is the learned counterpart of the recording notes
box: a card at the "Learned activity" stage shows a notes textarea (auto-saved
via `phil9000/set_notes`, mirroring `record_notes`' flush-on-blur and
flush-before-Propose), and `build_pattern_yaml_prompt` feeds it to the model as
its top-priority brief.

**Panel information architecture (parity).** Both working tabs now read as the
same three stages, with the live feed on its own tab:

- **Record:** capture (triggers/actions/notes/✨ Propose) → **Proposed
  automations** (`#body-record-proposed`, the staged recorded draft + decision
  row, promoted out of the capture card) → **Recorded automations**.
- **Learn:** **Learned activities** (`#body-learn-activities`, candidates with
  no draft yet: notes + ✨ Propose / Build) → **Proposed automations**
  (`#body-learn-proposed`, drafted candidates: preview + Create) → **Learned
  automations** (created `source=learned` + dismissed/legacy leftovers).
- **Live:** the activity feed, moved off the Learn tab so it is neither above
  nor below one source's stages.

A learned candidate's stage is decided purely by whether it has a draft
(`preview` non-empty), so the same `_card` renders both stages and the split is
a filter in `_render`, not new machinery.

`_draft_via_switch` returns `(config, authored_by)` and the caller owns the
in-flight guard and persistence; `async_author_learned` takes the guard and
persists the draft + `Behaviour.draft_authored_by` (surfaced on the card via
`_preview` when it is the loud `"deterministic (fallback)"`).

### E5 — Proposal audit (learned discovery only): phantoms die at the gate

Pure module **`support.py`** (no HA imports; purity-guarded), the retired
engine's matching semantics kept as a *checker*, not a runtime:

- `replay(triggers, weekdays, window, history) -> {occurrences, median_gap,
  time_clusters}` over the `events_by_entity` map the digest is built from — no
  new recorder queries.
- A discovered pattern with `occurrences == 0` is dropped ("not in the recorded
  history"). A window covering under half the found chains is rewritten to the
  audited cluster and logged. (This is *learned discovery*, because only the LLM
  hallucinates patterns; a demonstration is real evidence, so recorded skips it.)
- `occurrences` becomes the audited count and feeds the card ("seen 21 times in
  the last 7 days"). Nightly prompt gains "must occur at least twice".

**SHIPPED (`support.py`).** `replay(steps, weekdays, time_start, time_end,
history) -> Support(occurrences, median_gap_seconds, first_times)` is a batch,
HA-free port of the retired engine's matcher over `events_by_entity`.
`audit(fresh=…, stored_candidates=…, history=…, window_days=…, aging_limit=…)`
runs in the nightly between parse and persist. Key choice: **support is judged
on the step sequence alone, ignoring the LLM's guessed weekdays/window** — so a
real routine the model mis-schedules is never dropped as a phantom; it is
rewritten instead (`_apply_support` replaces a declared window covering under
half the audited `first_times` with the padded `cluster_window()`). Fresh phantoms
(`occurrences == 0`) are dropped ("not in the recorded history"); stored
candidates age (E6) rather than vanish. `Audit.changed` drives persistence so
aging/refresh/rewrite land on disk even when the model proposed nothing.

### E6 — Keep learning after Create (learned only)

- **Aging (SHIPPED):** `Behaviour.empty_runs`; each nightly audit with zero
  support increments it, at `AGING_DISMISS_RUNS = 3` it auto-dismisses with
  "stopped happening" (logged, persisted via `Audit.changed`). A night with
  support resets it to 0 ("recurring again"). Reversible: Reopen clears the
  path. A created row's HA hit count refreshes support (below).
- **Created rows feed back (SHIPPED):** the nightly replays each pattern-origin
  created row's stored `demo["pattern"]` and compares the audited support with
  its live `hits`. When HA clearly fired on fewer chains than the history shows
  (`support ≥ 2`, `missed ≥ 2`, `missed ≥ half`), it sets a persisted
  `NativeAutomationRecord.feedback` ("seen N× in the last M days but fired M —
  press Refine"), logs it once on first surfacing, and shows it on the native
  card. Cleared automatically once hits catch up. Never auto-edits the live
  automation. Deferred — the audit currently ages only CANDIDATE rows; created
  (`source=learned`) feedback is the remaining E6 slice.

### E7 — Retire the parallel learned surface

Most of this surface was already gone by the time E5/E6 landed — the audit
confirmed what was genuinely dead versus still load-bearing, and only the dead
parts were removed:

- ✅ **`detect.py` retired.** The live event matcher was dead (the detector was
  switched off in Phase 4; nothing fed it). Its matcher semantics already live in
  `support.py` (as a *history checker*, not a runtime) with the engine's tests
  ported to `test_support.py`. `DetectionEngine` is replaced by a plain
  `BehaviourRegistry` row container (`engine.py`) exposing only the container ops
  the codebase actually calls (`behaviours`, `add_behaviour`,
  `remove_behaviour`). `main.py`'s live-detect demo is
  rewritten to demo the `support.replay` audit.
- ✅ **`phil9000/set_actions` removed** (websocket command +
  `runtime.async_set_actions`). No UI caller; actions are set through the proposal
  authoring flow now.
- ✅ **`async_run_behaviour_refine`** already had no pattern-text mode — it is
  native-only (guarded to `rec-` ids, produces a native proposal).
- ✅ **`_preview` no longer compiles-on-read** — it reads the stored draft (the
  authoring switch is the single author). Docstring corrected.

- **Kept (load-bearing — not a parallel surface):** `learned_create` (the Create
  button's path for a learned candidate) and the learned `_card`. These are the
  one code path learned proposals take, not a duplicate; deleting them would mean
  the literal single-card merge, which we deliberately did not do — the card's
  three-stage lifecycle (Learned → Proposed → Learned automations) is the parity
  surface, so a learned proposal is *not* a second surface. `BehaviourStatus`
  (`CANDIDATE`/`DISMISSED`) stays as the learning-store vocabulary; `CONFIRMED`
  is read-only legacy for not-yet-converted rows.

`behaviours.yaml` is now a learning store only (evidence, signatures, dismissed
memory, audit), never a review or execution artifact.

## Phases (no version pins until the shape is agreed)

**A — Model + switch.** *(shipped)*

- ✅ `PatternEvidence` + `Proposal` models; a recorded demo is expressed as evidence.
- ✅ `author(proposal, mode)` with the `llm_available` default and per-proposal
  override; deterministic = `compile_behaviour` for both; LLM = recording-pass.
- ✅ Loud deterministic fallback (`authored_by` + card line + Analysis log).
- ✅ Unified dedup on the shared signature (E2).

**B — One card, one refine, one create.** *(shipped)*

- ✅ Single proposal card + authoring controls for both origins; learned gains the
  Propose step; nightly stops pre-authoring (E4).
- ✅ Refine edits the draft via the native mechanism for both origins.
- ✅ `record_save` + `async_commit_automation` are the one Create path.
- ✅ Learned-only surface retired where it was genuinely dead (see E7);
  `learned_create`/learned `_card` kept as the one path, not a duplicate.

**C — Evidence & learning depth.** *(shipped)*

- ✅ `support.py` audit + audited `occurrences` (E5); prompt hardening.
- ✅ Aging (`empty_runs`, `AGING_DISMISS_RUNS=3`) + created-row hit-vs-support
  feedback (`NativeAutomationRecord.feedback`, "press Refine").

**D — Cleanup.** *(shipped)*

- ✅ Finish E7 deletions: `detect.py` → `BehaviourRegistry` (`engine.py`),
  `phil9000/set_actions`, `_preview`/`async_run_behaviour_refine` confirmed
  native-only. `behaviours.yaml` is a pure learning store. Teach-by-demonstration
  is unchanged (already the recorded route).

## Fold-in outcome (the former uncommitted Phase 5 work)

All folded in and shipped — kept for the record:

- **Kept and reused directly:** `async_commit_automation` (shared write/register
  tail), the `source=existing.source` provenance fix, `_draftView`, `_preview`
  reading the stored draft, `prefix_alias`, `Behaviour.draft` (drafts persist —
  now authored at the Propose step, not by the nightly).
- **Reworked:** the nightly *draft gate* in `analysis.py` was removed — authoring
  moved to the per-proposal Propose step; the nightly keeps discovery plus the
  `support.py` audit. The "no proposal draft" refusal became the two authoring
  buttons (✨ Propose / Build from what I have).
- **Tests:** the old draft-gate tests were replaced by authoring-mode tests
  (`test_authoring.py`) — a no-draft proposal is the normal pre-Propose state; the
  Propose step authors it (LLM or deterministic) and LLM failure falls back with
  the flag set.

## Acceptance criteria

- A recorded proposal and a learned proposal use the same card, the same author
  modes, the same Create button, the same refine box; the only visible
  difference is the provenance line.
- One `author()` function, mode-switched; deterministic works for both origins;
  LLM failure falls back to deterministic and says so on the card + log.
- Recorded and learned dedup against each other (shared signature space).
- The confirmed lifecycle is literally the same code for both (already true;
  keep it as the model deletes the learned duplicates).
- No LLM in the runtime loop anywhere (native automations only) — unchanged and
  still absolute.

## Open questions

- Auto-dismiss N: **3 nightly runs (SHIPPED)** — `AGING_DISMISS_RUNS = 3`.
- Window-rewrite threshold: **under half of found chains (SHIPPED)** —
  `inside * 2 < occurrences` in `_apply_support`.
- Per-proposal authoring control: **two buttons (SHIPPED)** — ✨ Propose (llm,
  gated on `llm_available`) and Build from what I have (deterministic).
- Do dismissed rows ever expire to shrink `behaviours.yaml`? Recommend not yet.
