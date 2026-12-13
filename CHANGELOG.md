# Changelog

## v0.20.7 — 2026-12-13

### Stop the log spam: sensing triggers are never presses, warnings say once

The live box carried ~2000 lines in 72 hours of "PHIL9000 could not attach
device trigger event.weather_station_pressure=pressure". Two bugs, one
incident:

- **A sensor's device-class trigger word-matched "press".** HA core's sensor
  device-trigger platform offers one trigger per sensor *device class*, so a
  weather station enumerates `type="pressure"` — and PRESS_HINTS' "press"
  prefix took it for a button. Attaching it fails every startup AND every
  debounced registry rescan. New rule (AGENTS.md's button-contract sibling):
  `presses.IGNORED_TRIGGER_TYPE_DOMAINS = {sensor, binary_sensor}` vetoes by
  *domain* before the word matcher runs — mirrors
  `IGNORED_TRIGGER_DOMAINS` for the whole-sense side. The hints stay broad;
  real press kinds (mqtt/zha/deconz/bthome/… domains) are unaffected.
- **One warning per failure, per pass.** A per-trigger `_LOGGER.warning` in
  the attach loop repeats on every rescan forever. Failures are now collected
  and logged as ONE warning per pass with the count and every identity, plus
  each exception at debug level for triage.

Fixed the class, not the case (review #7 rule 1): grepped every repeating
warning. `automation_writer._read_items` warned per read of an unchanged
damaged automations.yaml (every create/delete/panel refresh re-reads), and
`yaml_store._lenient_yaml_mapping` likewise across reload-retry setups. Both
now go through one shared helper, `yaml_store.log_once(key, …)`: warn once
per distinct file state (kind + mtime + size), new damage warns again.

Tests: sensing-domain veto end-to-end (test_events), one-line-per-pass over a
rescan (test_events), the pressure word-match pinned in test_presses, and
once-per-file-state for the writer reader (test_automation_native).

## v0.20.6 — 2026-12-11

### An ambiguous demonstration steps down to the model — deterministically first

A recorded demo that pressed both halves of a toggle and *then* made both
changes ("press on, press off, then occupied on, occupied off") cannot be
compiled: every action falls after every press, so the flat build would run
`turn_on` then `turn_off` on either press and the last one always wins.
v0.20.5 made that refusal visible and logged; it still left only "re-record
it".

Now the recorded path steps down — but only over ambiguity:

- The compile raises `AmbiguousDemonstrationError` (still a `ValueError`)
  carrying its own compiled triggers, branch conditions and ordered actions.
- `passes._pair_ambiguous_demonstration` asks the model ONE question:
  `{"pairing": {"p1": [0], "p2": [1]}}` — which recorded action answers which
  recorded press position. No YAML, no triggers.
- `recording.assemble_paired_automation` proves the answer is a permutation of
  the demonstration (every action exactly once, no empty branch, no invented
  press, every branch condition distinct) and PHIL9000 writes the `choose`
  from its own parts. Then the usual enrichment, whitelist, service and HA
  validators run unchanged.
- The staged proposal carries a `note` — *"this demonstration was ambiguous —
  the model paired each recorded action with the press it answers; check the
  branches before Create"* — and the pairing is logged.

Hard refusals stay hard: "press predates device-trigger capture", a demo with
no triggers, the no-AI household and the direct (no-LLM) Create never reach
the model. If the model is unavailable or its pairing fails containment, the
original refusal is returned, so the worst case is exactly v0.20.5.

Also fixed: the `event_type` branch condition built for a paired button-press
demo was one `}` short, so the compiled template was invalid Jinja and HA
refused it at Create. A regression test now asserts the template closes.

## v0.20.5 — 2026-12-09

### A refused Propose is visible, logged, and enums stay out of the stores

A refused Propose used to look like nothing happening. A refusal raised
before the model pass — the demonstration compile gate, the AI preamble —
writes no analysis-log entry, and the panel then discarded the message:
`_refresh()` cleared its error banner on success, and the recording and
learned flows call it *after* their `catch` had just set the banner. The
symptom was a "can take a minute" spinner flash, then nothing at all: no
error, no log, no explanation.

- **The panel shows the refusal.** Clearing the banner is an operation's
  job, done at its start; `_refresh()` never touches it. Every Propose,
  Create, Confirm, Dismiss or Delete that used to fail silently now says
  why it was refused.
- **A refusal is logged.** `PHIL9000 … refused: …` lands in the Home
  Assistant log even when the panel banner is missed, so "nothing
  happened, no logs" cannot recur.
- **Enum state values no longer break the stores.** Home Assistant hands
  state and `event_type` values through as `str` subclasses; the backup
  integration's `event.*` entity publishes
  `CreateBackupState.IN_PROGRESS`. PyYAML cannot represent a subclass
  instance, so one such row made every later events-ring save fail with
  `RepresenterError` — the button-press ring had silently stopped
  persisting. Values are now coerced to plain text at the two ingest
  boundaries (press ingest and state-change ingest).

The compile refusal itself is unchanged: a demonstration must record each
action straight after the press it answers, or the built automation would
run both halves for either press.

## v0.20.4 — 2026-12-05

### Dismissed patterns get their own Learn section

Dismissed patterns used to sit inside **Learned automations**, mixed in with
the automations the nightly actually created. They now have a dedicated
**Dismissed automations** section at the bottom of the Learn tab — the
nightly's memory of what not to re-propose — with Reopen and Delete still on
each card.

## v0.20.3 — 2026-12-03

### Refusal message wording

The compile-time refusal no longer ends "or use Refine": at Propose time no
proposal is staged yet, so there is nothing to refine — Refine edits a
staged draft, which only exists at Create. The remedy is unchanged:
re-record with each action straight after the press it answers. The
validator's Create-time message keeps its own advice.

## v0.20.2 — 2026-12-03

### A two-phase toggle demo is refused, not written wrong

Recording a paired demonstration in two phases — press on, press off, then
arm action capture and toggle the target on and off — grouped both actions
under the last press. The deterministic build fell back to running every
action for every trigger, so either press flipped the target on and then
straight off: the intended "on" state was unreachable, and the automation
looked plausible on the review card.

The build now refuses that shape on both ✨ Propose and direct Create, and the
shared validator refuses it at Create too — so a draft staged before this fix,
or one produced by Refine, cannot slip through either. The remedy is to
re-record it with each action straight after the press it answers. A flat
replay that does not undo itself ("either arrival → desk on") still compiles
exactly as before.

## v0.20.1 — 2026-12-03

### Compatibility diet

The v0.20.0 work left three small tolerance layers for data from PHIL9000's
early days. None of it exists on any known install any more, so it is gone:

- **The `converted` origin is retired.** Automations created from
  PHIL9000's oldest behaviours (v0.18.x-era) now simply appear as *learned*
  — which is what they always were — and their tag self-heals on save.
- **No more draft-less Create.** The old retry path that compiled
  pre-draft rows on the fly is gone: every automation is created from a
  proposal draft you reviewed. A row without one refuses with the
  "press ✨ Propose" instruction instead of being invented at Create time.
- **A typed name is a typed name.** The one corner case where Create could
  still rename your proposal (a pre-v0.19.2 staged draft wearing the
  "Recorded routine" placeholder) now honours the name exactly.

## v0.20.0 — 2026-12-02

### The taught is copied, never authored

- **Legacy buttons finally fire.** A button that exposes no entity — the
  classic MQTT/Zigbee2MQTT style, where presses travel through Home
  Assistant's device-trigger plumbing — used to produce automations that
  could never trigger: PHIL9000 watched the press but wrote a trigger for
  an entity that doesn't exist. Presses are now captured with their real
  firing configuration and **copied verbatim** into the automation, from
  capture through Create. Automations built this way keep working even
  with PHIL9000 unloaded. Automations created from a legacy-button
  demonstration before this release are dead — re-record them (Recording
  now keeps what Home Assistant needs).
- **Proposals are compiled, not written by the model.** ✨ Propose builds
  the automation deterministically from exactly what you demonstrated;
  the model's only job is to **enhance it from your notes** — adding
  when-conditions (weekdays, sunset, "only when Phil is home") and extra
  actions, and optionally a name. It can no longer rewrite, drop or
  invent a trigger.
- **A shaky model can't sink your demonstration.** If the enhancement is
  refused twice, the proposal stages **exactly as demonstrated** with a
  visible warning instead of failing or guessing. Refine after Propose
  remains the way to change the taught triggers and actions themselves —
  your word outranks the recording there.
- **Learned patterns are honest about buttons too.** A nightly-discovered
  pattern that ends on a button press compiles to a trigger that fires;
  one that expects a press *earlier* in the chain is refused with the
  remedy ("a native automation cannot see a past button press — teach
  this via Record") instead of being silently mis-encoded.

## v0.19.2 — 2026-12-01

### The demonstration is the contract

- **Proposals must match what you demonstrated.** A proposed automation
  now has to trigger on **exactly** the entities you recorded and
  reproduce **every** change you actually made. If the authoring model
  drops one of your actions, invents a trigger, or adds an action nobody
  performed, the draft is refused and the model gets one repair — and if
  it still deviates, teaching stops rather than creating something
  PHIL9000 cannot vouch for.
- **Learned candidates are bound the same way:** the pattern's last step
  carries the trigger. A draft that fires on the start of the chain
  instead of the moment you arrived is refused.
- **The rule in one sentence, now shown on the Record tab:** if you want
  a thing to happen, make that thing happen during the recording.
  Anything else you can ask for with Refine after Create.

## v0.19.1 — 2026-12-01

### Automations taught by button presses now actually fire

- **A recorded button press compiles to a trigger that fires.** An
  automation demonstrated on a button (any device reporting as `event.*`)
  could previously come out unable to ever trigger: PHIL9000 matched the
  recorded press kind ("on", "toggle"…) against the entity's state, but an
  event entity's state is a *timestamp* — the press kind lives in its
  `event_type` attribute. Recorded builds now watch the button itself and
  branch on the press kind where it actually lives, so a paired
  demonstration (press on → do this, press off → do that) is one trigger
  with two honest branches.
- **The Create gate refuses trigger shapes that can never fire**:
  `platform: event` addressed by an invented bus-event name, and `to:`
  on an `event.*` trigger. Such a proposal is corrected by the author
  instead of being written to Home Assistant.
- Automations you created from a button demonstration before this
  release carry a dead trigger (pressing the button does nothing).
  Re-record them, or ask PHIL9000 to refine them.

## v0.19.0 — 2026-12-01

### The last bridge to the old engine comes down

- **The startup conversion is retired**, exactly as promised. Through
  v0.18.x, any row that PHIL9000's own (v0.17-retired) engine used to run
  was turned into a real Home Assistant automation at startup. That pass
  has now done its job in the field and is removed.
- **Anything it could not convert still has a path.** Such a row stays in
  the list with its reason, and its card's **Confirm** (or the
  `phil9000.confirm_behaviour` service) still builds the automation from
  it on demand — validated against the household like everything else.
  What is gone is only the automatic sweep at boot.
- Rows converted earlier keep their **"converted from a PHIL9000
  behaviour"** provenance tag; it remains a permanent value, as do the
  `recorded` and `learned` tags.

## v0.18.3 — 2026-12-01

### The nightly no longer re-proposes what your automations already do

- **Existing automations now count as known.** The learning model could
  not see automations you built by hand in Home Assistant, so it
  happily re-proposed patterns those automations already run. A new
  pattern whose steps are entities one existing automation uses
  together is now dropped at discovery, and the Analysis log names the
  automation that covers it:
  *“Dropped candidate ‘Evening Projector Movie Night’: ‘Movie night’
  is an existing automation that already uses the same entities.”*
  One shared entity is not enough — the whole chain has to appear in
  the same automation — and an automation you have disabled covers
  nothing, because it does not run.
- Candidates discovered before this release are untouched; dismiss by
  hand any that your own automations already cover.

## v0.18.2 — 2026-12-01

### One notes box, both tabs

- **A learned candidate's notes box now looks like Record's.** It had the
  same heading and the same save-as-you-type behaviour, but missed the
  styling, so it showed as a small default textbox with a different
  hint. Both tabs now share one heading, one hint and one look.

## v0.18.1 — 2026-12-01

### A Record tab that matches the Learn tab

- **Record now has three sections, like Learn.** What you have
  demonstrated but not yet proposed gets its own heading —
  **Recorded activities** — the counterpart to Learn's "Learned
  activities". An empty session keeps the heading and points at the
  ● Record trigger button instead of the section vanishing. Refining
  an existing automation still shows no such section: there are no
  captures while you are only editing.

## v0.18.0 — 2026-12-01

### Hardening release: eight review rounds and a repository diet

No new behaviour — what you see is what v0.17.0 did, only less able to go
wrong. Every change here came from eight external code reviews or the
refactoring plan they fed.

- **Your data survives restarts better.** The shutdown windows that could
  lose writes or stamp a dying instance's stale state over a fresh one are
  closed: background tasks die with the integration, a stopped instance is
  write-frozen, and the unload flush now covers presses, behaviours *and*
  the analysis log.
- **Bad data can't crash setup.** A damaged or hand-mangled store file
  loads as an empty store with a warning, the panel survives corrupt rows,
  and odd values (falsy triggers, poisoned dicts) are refused rather than
  fatal.
- **One whitelist, honest refusals.** Every gate — propose, record-save,
  refine, Create, learned-create — is now checked against the same
  household entity whitelist through one shared rule, and gate errors
  reach the panel through one mapping, so the answers can't disagree.
- **Templates can't be broken by weird states.** Compiled automations
  embed state values as safe JSON literals — a source name carrying an
  apostrophe no longer corrupts the automation it belongs to.
- **Legacy retired.** The pre-native JSON refine pipeline is gone (refine
  is registry-only), PHIL9000 no longer keeps a private copy of Home
  Assistant's `automations.yaml`, and unused leftovers (a `cooldown`
  field, dead stores, never-wired code) are deleted. The startup
  conversion for ancient engine-run rows still runs; it retires in
  v0.19.0.
- **Invisible but real:** the four biggest modules split into named ones
  (agent, passes, runtime, ws_recording…), and every duplicated rule —
  whitelist, error mapping, YAML shape, id shape, text caps — now lives
  in exactly one place. The test suite can no longer fail because of the
  calendar: date-dependent tests were fixed and a static guard rejects
  new ones at write time.

## v0.17.0 — 2026-11-29

### The detection engine retires — Home Assistant runs everything now

- **Old confirmed behaviours convert themselves.** On startup, any behaviour
  that PHIL9000's own engine used to run becomes a real Home Assistant
  automation — the same kind the Create button builds, tagged as converted.
  `behaviours.yaml` is copied aside first
  (`behaviours.yaml.pre-conversion.bak`), and anything that can't convert
  (its entity is gone, its shape isn't expressible) stays put with the
  reason in the Analysis log — its card offers a retry once you've fixed it.
- **Nothing detects in the background any more.** The engine's live matching,
  action execution, “noticed a pattern” nudges and its `occurrences` tallying
  are gone: every PHIL9000 automation is a Home Assistant automation, with
  HA's traces as the evidence and the panel's hit counter up to date.
- **Confirm means one thing now**: create the automation. Confirming a
  dismissed pattern is refused with an explanation (reopen it instead), and
  the `phil9000.confirm_behaviour` service doubles as the retry for a row
  conversion couldn't take.
- The activity feed, press history and nightly analysis are untouched —
  they were always the learning side, and they're what teaching depends on.

## v0.16.0 — 2026-11-29

### Learned patterns become real Home Assistant automations

- **Confirm is now “Create automation”.** Accepting a learned pattern builds
  a real Home Assistant automation — the same kind teaching by demonstration
  gives you. Home Assistant runs it from then on: traces, an enable switch,
  an editable config in HA’s own UI, and a hit counter back here. The
  `phil9000.confirm_behaviour` service does the same thing.
- **See it before you create it.** Candidate cards show what the automation
  would build, compiled from the pattern as the nightly last refined it.
  A pattern Home Assistant cannot express (one entity expected in two
  different states) says why and offers no button rather than something
  quietly wrong.
- **Learned automations live in the Learn tab**, tagged with their
  provenance — “from a learned pattern · seen 12 times before creating”.
  The Record tab keeps the ones you taught by demonstration.
- **The nightly respects what you’ve created**: a pattern that became an
  automation is never proposed again, and proposals mentioning entities the
  household never observed are dropped — with the reason in the analysis
  log.
- A pattern with no actions yet announces the detection when it fires;
  press Refine afterwards to give it real actions.

## v0.15.8 — 2026-11-29

### Settings behave as labelled, and automations can be paused

- **AI settings are visible when AI is on.** The settings form is back
  to a single page with the LLM fields (agent, prompt, nightly
  analysis) sitting right under the AI switch. With AI off they stay
  hidden and your saved values wait for its return. Flipping AI on
  mid-form reveals them on the same page before anything saves.
- **Disable / Enable on every Recorded automation card.** Pauses the
  automation in Home Assistant — the same switch HA’s own UI flips —
  without deleting anything. Traces survive, the hit counter rests,
  and it’s reversible from either side.

## v0.15.7 — 2026-11-29

### Recorded automations now count their hits

- Each card answers “does it actually happen?”: **“fired 4 times ·
  last fired 2 minutes ago”**, or “has not fired yet”.
- The count is PHIL9000’s own (Home Assistant keeps no total): it grows
  with every run HA reports, persists across restarts, and carries
  through Refines. Existing automations start counting from this
  update — there is no older history to seed from.

## v0.15.6 — 2026-11-29

### Panel papercuts: overflow hints, buttons, and the click that never landed

- **Long capture lists announce themselves**: the heading shows the
  count (“Recorded triggers · 9”) and a fade with a “⌄ more” hint sits
  over hidden rows — it vanishes once you scroll to the end.
- **“Open” is now a real button**, the same style as Refine and
  Delete.
- **Typing notes no longer eats your next click.** Clicking Propose
  after typing blurred the notes box, whose autosave rebuilt the card
  mid-click, so the first click vanished. The autosave now waits for
  the click; Propose and Refine still save notes themselves before
  sending, and tabbing out or leaving the panel still autosaves.

Panel-only: update, then just refresh the browser — no HA restart.

## v0.15.5 — 2026-11-29

### Named automations, and the card keeps its story

- **You name it.** The proposal card has an editable name field
  (pre-filled); the no-AI Create card has one too. What you type wins.
- **When nobody names it, it names itself**: a plain-English name is
  derived from the automation — “Front room appletv paused → turn on
  front room big light” — instead of every recorded routine being
  “Recorded routine”.
- **Home Assistant shows `P9000 - <name>`** so PHIL9000's automations
  stand out in HA's lists; the panel keeps the bare name.
- **Created cards keep their detail**: the summary lines
  (“when paused → light.turn_on …”) are stored as the description, so
  after Create you can still tell what the automation was for.
- “Open in HA” is now just **Open**.

Existing automations keep their old name until you delete and
re-create them (or rename via the new field on a Refine).

## v0.15.4 — 2026-11-29

### Dead choose branches are now impossible

- A proposal that branches on `trigger.to_state == 'paused'` (without
  `.state`) is **refused**. HA's `trigger.to_state` is an object, so
  comparing it to a string is always false: the automation would
  create happily and never run a single action. The refusal message
  tells the model the correct form and the repair retry fixes it on
  the spot.
- This bug came from PHIL9000's own prompt example — the paired
  demonstration snippet taught the wrong shorthand. It now uses
  `trigger.to_state.state ==` and says why.

**Action needed:** any proposal parked from before this update should
be discarded and re-proposed — the staged YAML may contain those dead
branches (the Apple TV one does).

## v0.15.3 — 2026-11-29

### AI settings hide when AI is off; multi-trigger automations run queued

- **Settings form follows the AI switch.** The LLM agent picker, the
  custom prompt and the nightly-analysis settings now live on their own
  “AI settings” step that only appears while AI features are on. With
  AI off, the first form is the whole story. Your saved LLM values are
  kept untouched while AI is off and reappear when it is switched back
  on.
- **Two triggers now always run `queued`.** The prompt has asked for
  this since v0.15.1, but models keep writing `mode: single` anyway —
  and a `single` automation silently drops a second trigger that fires
  while an action is still running (rapid pause/play leaves the light
  wrong). The guardrail now upgrades it itself, with a note in the
  Analysis log. Your parked Apple TV proposal lands `queued` on Create
  without needing a re-propose. A deliberate `restart`/`parallel`, or a
  genuinely single-trigger automation, is left as written.

## v0.15.2 — 2026-11-29

### Readable summaries for shorthand branch conditions

- A proposal whose `choose` branches use HA's shorthand
  (`conditions: "{{ … }}"` — one template instead of a list) no longer
  prints forty “a condition” labels: the string is treated as the one
  condition it is, and recognised branches still read
  “when paused → light.turn_on …”. Cosmetic only — such proposals were
  always valid and Create worked throughout.

## v0.15.1 — 2026-11-29

### The first live proposal now gets through Create

- **Duplicate trigger keys are fixed on the way in.** The first live
  proposal (an Apple TV light toggle) carried both `trigger:` and
  `platform:` on every trigger — Home Assistant refuses that combination.
  The guardrail did its job (nothing was written, the refusal showed
  verbatim), but PHIL9000 now normalises the duplicate itself, with a note
  in the Analysis log. A proposal you have already parked needs no
  re-propose: Create re-checks and cleans it.
- **Branches are named in the summary.** Two-way automations read as
  “when paused → light.turn_on …” instead of “when a condition → …”;
  only genuinely opaque conditions stay unnamed.
- **Multi-trigger automations ask for `mode: queued`**, so a second trigger
  arriving while the first run is still busy is no longer silently dropped.

## v0.15.0 — 2026-11-28

### Created automations are real Home Assistant automations now

- **Create automation writes to Home Assistant itself.** The automation
  lands in `automations.yaml` and is live immediately — no restart — as a
  normal automation entity you can see, toggle, edit and trace in HA's own
  Automations page. PHIL9000 stays the teacher and guardrail; HA's engine
  runs everything.
- **The model writes native YAML.** Propose and Refine answer with a real
  HA automation definition. The proposal card shows a plain-English summary
  of what will run, plus the exact YAML behind a "YAML Home Assistant will
  run" fold. Create is still the only moment anything is written.
- **Guardrails on every proposal.** Entities must be ones you demonstrated
  or PHIL9000 observed (checked inside templates too), service calls must
  exist, weekday numbers are corrected to HA's day names, HA's own schema
  validator gets the final say — and if HA still can't build the result,
  the item is rolled back out instead of left broken. A refusal states the
  exact reason and path.
- **The Recorded automations list is now a control surface for the real
  things:** on/off/missing-in-HA badge, last fired, **Open in HA** (jumps
  to HA's editor), **Refine** (stages a revision — Create applies it to the
  same automation, which runs unchanged until then) and **Delete** (removes
  it from HA and forgets it here).
- Old engine-recorded rows (from before this release) still list, each with
  a Delete button — the broken Light Sync can finally go.

## v0.14.15 — 2026-11-28

### Replies detail the automation as actually stored

- **The model's reply is grounded in the stored definition.** The reply
  travels as the word of record (recording-card proposal, the
  created-automation note, Analysis-log quotes), but it described the
  model's *request* — a guardrail could silently correct it (live case:
  "I have updated the cooldown … to 10 seconds" while 30 s is the real
  minimum). When guardrail corrections or refused extras exist, the reply
  now gains an **[actual: …]** suffix stating the stored reality; clean
  replies pass through untouched.
- **Clamp corrections surface in the Analysis log** like every other
  guardrail: "cooldown_seconds 10 is outside the allowed 30–86400 s, kept
  30" — before, clamping was the only silent one.

## v0.14.14 — 2026-11-28

### Stuck banner + frozen proposal card fixed; focused revision card

- **Fixed: the "Analysis running…" banner stuck after a staged refine.** The
  terminal log entries went out with running=true (the panel keys its
  status off exactly that); both refine paths now reset the run flag
  before their final entries, matching the nightly convention.
- **Fixed: the parked proposal's Create/Refine/Discard buttons stayed
  disabled** — the full panel refresh never re-rendered the recording
  card, so it kept its busy-time render. The card is now part of every
  render and always reflects the live state.
- **Refining a created automation shows a focused card**: the parked
  revision with its "Revises the live automation …" hint and the
  decision row only — no capture lists and no notes box. The teaching
  view (capture lists, notes) returns the moment a new trigger or action
  recording starts.

## v0.14.13 — 2026-11-28

### Refine as a reviewable revision; refine box on demand

- **Refining a created recorded automation now stages a revision instead of
  applying it.** A live automation only changes when you confirm: refine
  parks the revised definition on the recording card (with a "Revises the
  live automation …" hint), the automation keeps running unchanged, and
  **Create automation** applies it in place — identity, status, detection
  history and your rename survive. **Discard** throws the revision away.
  You can keep refining the revision from the card; the same guardrails
  apply (only the automation's own step entities are allowed), and the
  JSON reformat retry covers stubborn replies.
- **The refine box appears only when you press Refine** — for the pending
  proposal in the recording card and for created automations in the list
  — with a **Send** button (Enter sends, Escape closes).
- **Fixed: Create automation now refreshes the behaviour list
  immediately**, so the created automation appears in Recorded automations
  right away instead of after the next background refresh.
- Refining a second automation while the card holds work refuses with
  "the recording card already holds work" (re-refining the same one
  overwrites its parking).

## v0.14.12 — 2026-11-28

### Refine button wording

- The proposal card's **Refine automation** button is now just **Refine**
  (the refine input's placeholder wording follows).

## v0.14.11 — 2026-11-28

### Proposals appear only after Create

- **Recorded automations lists created automations only.** A proposal still
  being decided no longer appears there before you act on it — it lives
  only in the recording card (Refine / Create / Discard) until **Create
  automation** lands it as confirmed. The stale "also listed below" hint
  in the proposal card is gone with it.
- The proposal card's buttons are reordered: **[✔ Create automation]
  [Refine automation] [Discard]** — Create first.

## v0.14.10 — 2026-11-28

### Proposals survive HA's ai_task "expert" persona

- **Fixed: "the agent reply was not JSON" on Propose.** HA's ai_task service
  injects a hard-coded system message ("You are a Home Assistant expert…")
  into every agent call, under which small models abandon the JSON
  instruction and write a chatty analysis instead. Reproduced against the
  live agent — the identical prompt without that system line returned clean
  JSON, so the persona was the sole trigger.
- Every prompt we send — Propose, refine and nightly analysis — now opens
  with an output rule that overrides the persona: exactly one JSON object,
  first character `{`. Verified 3/3 clean replies against the live agent.
- One-shot reformat retry: when a reply carries no JSON, the full original
  instructions are re-sent with the failure stated (which also recovers
  truncated JSON tails); the retry and its outcome appear in the Analysis
  log, and only a second failure raises the old evidence-carrying error.

## v0.14.9 — 2026-11-28

### Fixed: deleting a capture hid the notes box

- Every recording response now carries the **llm_available flag** the
  panel's card needs: the panel swaps its whole snapshot with server
  responses, and four of them (capture removal, mode switch, notes save,
  discard) were missing the flag — so deleting a captured activity flipped
  the card to the simplified no-LLM variant and the notes box vanished.
- The panel now also rejects partial snapshots defensively, so a future
  response gap cannot clear the flag either.

## v0.14.8 — 2026-11-28

### Feed marker cleanup + duplicated notes panel fix

- The **●/⚡ capture markers** are gone from Recent activity: the feed and
  the recording card live on different tabs now, so the marks were never
  visible during recording — the capture list in the Record tab is the
  authoritative view. With them, the empty marker placeholder that pushed
  every feed timestamp 22px off the panel edge is gone too: feed rows start
  **flush, identical to the Analysis log**.
- **Fixed: the recording card showed two identical notes panels.** An old
  unconditional render block survived a refactor alongside the new
  llm-available branch; only one notes textarea renders now.

## v0.14.7 — 2026-11-28

### Activity feed is a pure activity log

- The **●/⚡ capture markers** are gone from Recent activity: the feed and
  the recording card live on different tabs now, so the marks were never
  visible during recording — the capture list in the Record tab is the
  authoritative view.
- Feed rows now **start flush**, identical to the Analysis log: the empty
  marker placeholder that pushed every timestamp 22px off the panel edge
  is removed.

## v0.14.6 — 2026-11-28

### Feed rows match the Analysis log; tighter timestamp spacing

- **Recent activity rows render single-line exactly like the Analysis
  log** — same timestamp style and position, long entity ids wrapping
  within their span. The previous narrow-screen wrap (which shifted the
  timestamp's surroundings on phones) is gone.
- The row gap — the space between the timestamp and its text — is tightened
  from 10px to **6px** on the activity feed, the Analysis log and the
  Recorded triggers/actions lists.

## v0.14.5 — 2026-11-28

### Clean feed rows on narrow screens

- **Recent activity** rows now **wrap gracefully** in the phone app:
  mark, time and entity on the first line(s), with the state change on its
  own full-width line beneath — no more big gaps around the timestamp.
- Timestamps take their **natural width** (60px floor for alignment): today's
  rows are tight, while older rows now show their full date+time instead of
  overflowing the previous fixed slot.

## v0.14.4 — 2026-11-28

### Settings columns swapped

- **Domains** (with **Entities** beneath) is now the **left** panel of the
  Settings tab and the **Analysis log** the **right** one — the settings
  come first both visually and on a phone, where the left column renders
  above the right.

## v0.14.3 — 2026-11-28

### Settings layout polish

- **Analysis log** is now the **left half-width panel** of the Settings
  tab, with **Domains** in the right panel and **Entities** stacked beneath
  it.
- The log panel fills **a full screen's height** (minus the header) on any
  display and **scrolls independently**, so long histories no longer
  stretch the page — newest entries still arrive at the top.

## v0.14.2 — 2026-11-28

### Tabs beside the title; Settings side-by-side

- The **Record / Learn / Settings** tabs now sit directly after the
  **PHIL9000** title instead of pushed to the far right.
- In **Settings**, **Domains** and **Entities** render as two panels side
  by side (stacking automatically on narrow screens); the **Analysis log**
  stays full-width below.

## v0.14.1 — 2026-11-28

### Header tidied; observing count explained in Settings

- The header no longer shows a status line — it appears only for
  **read-only** (non-admin) users, since that changes what actions are
  possible.
- **"Observing N entities"** moved to the top of the **Settings** tab,
  right beside what it counts, with a one-line explanation (what the feed,
  Record and the LLM analysis see; tick to widen, untick to mute).
- The behaviours YAML storage location is no longer displayed.

## v0.14.0 — 2026-11-28

### Three-tab panel: Record / Learn / Settings

- **Record** is the teaching workspace: the Record trigger/action buttons
  (the armed one reads **⏹ Stop recording**; the other switches modes), the
  recording card (captures, notes, proposal, Refine/Create) and
  **Recorded automations**.
- **Learn** is the discovery workspace: **Analyse now** at the top, the
  **Recent activity** feed (pause + filter) and **Learned automations** —
  nightly-analysis proposals, confirmed or dismissed.
- **Settings** holds what both functions share: **Domains**, **Entities**
  (observe/mute) and the **Analysis log**.
- Record buttons sit beside the **PHIL9000** title again. Automations stay
  listed in their tab after confirmation or dismissal — this panel remains
  their management home; nothing is migrated into HA's regular automation
  system.
- Hidden tabs keep refreshing in the background, so switching tabs is
  always current, and half-typed renames or action-editor drafts survive
  tab switches.

## v0.13.0 — 2026-11-28

### AI master switch + Record flow polish (phone-friendly)

- **An "AI features" master switch in the settings** (the first field,
  default on). Off = pure-matching PHIL9000: the nightly run skips itself,
  *Analyse now* refuses with a pointer back to the setting, and the Record
  card simplifies itself — no notes, no Propose, just **Create automation**
  built mechanically from the demonstration. On: analysis and the full
  notes → Propose → Refine → Create flow, driven by the household's agent.
  The panel follows the switch on the next interaction — no restart.
- **Households with no LLM route at all** (no configured agent and no agent
  integration; HA's built-in intent matcher doesn't count) get the same
  simplified Record card automatically, so teaching works without a model.
- **The Record buttons moved to their own row under the panel title** and
  now adapt to the state: while a capture is armed, both read **⏹ Stop
  recording** and either press ends it — captured rows, notes and any
  proposal survive. The floating header Stop button is gone.
- **One action row per flow state**: before a proposal it reads
  [✨ Propose automation] [Discard]; once a proposal exists it becomes
  [Refine automation] [✔ Create automation] [Discard] — the separate
  Refine button beside the message box and the Create line inside the
  proposal card are gone.
- **The no-LLM "Save as-is" button is gone from the UI** — every recording
  goes through the LLM wherever the household has one; the mechanical
  conversion lives on behind the simplified card and the
  `phil9000.record_save` API (`direct: true`).

## v0.12.1 — 2026-11-28

### Smarter proposal buttons

The Record card learned to adapt to where you are in the flow:

- **Propose → Refine.** Once a proposal exists, the ✨ Propose automation
  button becomes **Refine automation**: it applies the message typed in the
  card above (Enter works too). The separate Refine button beside the input
  is gone.
- **Create sits with Refine.** ✔ Create automation moved onto that same row,
  right of Refine automation, instead of its own line inside the proposal
  card.
- **Save as-is only appears before a proposal exists.** It creates the
  behaviour straight from the recording with no LLM; after a proposal has
  been generated it would only discard your refinements, so the row becomes
  [Refine automation] [✔ Create automation] [Discard].

## v0.12.0 — 2026-11-28

### Recorded proposals behave exactly like analysis proposals

- **Proposals surface in the behaviour list.** Until now a recorded proposal
  lived only inside the Record card; pressing Create was the only way it
  appeared. Now every successful Propose (and Refine) also materializes a
  **pending candidate behaviour** — confirmed or dismissed right there, and
  refines rewrite the same candidate in place (discarding the demonstration
  removes it, confirming it anywhere completes the recording). Recorded and
  nightly proposals now have one lifecycle: pending → confirmed/dismissed.
- **Newest proposals first.** Behaviours were ordered by status then
  confidence; candidates now sort by creation time, so the newest proposal —
  nightly or recorded — sits at the top. (Behaviours gained a `created_at`
  stamp, set for both nightly and recorded proposals.)
- **The submission is logged.** The Analysis log now records
  "Sending the demonstration (N chars) to <agent>" alongside the existing
  started/finished/failed lines — a slow proposal is never mysterious.
- **Fixed: Propose could be swallowed by the notes auto-save** (v0.11.1).
  Clicking Propose right after typing notes made the auto-save's server push
  rebuild the recording card between mousedown and mouseup, so the click
  never landed — the notes saved, the proposal never ran. Focus-out saves
  within the panel are now deferred past the click; leaving the page still
  saves immediately.

## v0.11.1 — 2026-11-28

### Record notes auto-save — no "Save notes" button any more

Notes were only persisted when you pressed **Save notes**, so notes typed
and then sent straight to **✨ Propose automation** were silently ignored
by the model (the server reads notes off the session, not the message).
The textarea now saves itself:

- on **focus-out** (clicking or tabbing away — including onto any button,
  since focus leaves the textarea before a click lands);
- before **Propose/Refine** runs, as a belt-on-the-autosave guarantee;
- best-effort when the **panel unmounts** (navigating away keeps them; a
  browser reload at that exact moment still drops an unfocused draft).

Saves are change-detected, so idle focus changes cost nothing. The
redundant **Save notes** button is gone; the heading now reads "Notes for
the proposal (auto-saved)".

## v0.11.0 — 2026-11-28

### Record fixes: sensor-proof action capture + clear-all

- **Action-mode capture now respects what a demonstration can be.** Live
  testing filled the Recorded actions list with sensor data: while the user
  demonstrated real devices, every chatty sensor and presence change was
  captured too (action mode deliberately also captures *unobserved*
  entities, but until now that widened the net to every domain). Sensing-only
  domains — sensor, binary_sensor, device_tracker, person, event presses,
  sun/weather/update and friends — are never replayable actions, so they are
  now skipped (allow-by-default remains for unknown domains, and trigger
  capture is untouched: sensing is what triggers are made of).
  `state_to_action` gained the same guard so sessions recorded before this
  release cannot direct-save into nonexistent services.
- **Clear all, per bucket.** The Recorded triggers and Recorded actions
  headings gained a *clear all* button (with confirm), and
  `phil9000/record_clear` accepts an optional `kind` to empty one capture
  list without disarming the session — much faster than pruning row by row
  after a noisy recording.

## v0.10.1 — 2026-11-28

### Fix: virtual `button.*` entities are no longer observed as presses

v0.10.0 attached to every press-shaped device trigger, but Home Assistant
core's button integration exposes a `pressed` trigger for every `button.*`
entity (update-install, identify, restart…) — and attaches it as a raw state
trigger with no to-condition, so every button entity's state restore after a
restart fired a fake press. On the test household that meant 213 attached
"buttons" and a startup wave of bogus `…_pressed` rows in the events ring.
Triggers owned by the `button` domain are now skipped entirely (physical
presses arrive via the integration domains — mqtt, zha, deconz — never
`button`), mirroring the long-standing rule that the button domain is
unobservable in the state path. Delete `phil9000/events_ring.yaml` once to
clear the bogus rows v0.10.0 recorded.

## v0.10.0 — 2026-11-28

### Every button is now visible — including legacy device-trigger remotes

- Remotes that deliver presses through Home Assistant's **device-trigger
  platform** rather than event entities (MQTT/Zigbee2MQTT remotes paired
  before event entities existed, older ZHA/deconz devices) are now observed
  with **zero per-device setup**: at startup PHIL9000 enumerates device
  triggers and attaches to every press-like one — exactly the mechanism
  automations use — and rescans (debounced) when devices or entities come
  and go. A press arrives as `event.<device>_action` (MQTT-style, one
  identity per remote, subtype as the event type) or
  `event.<device>_<button>` (button-per-subtype platforms), flowing into
  the same ring, feed, Record and detection pipeline as native event
  entities. Devices that expose real event entities are skipped, so
  enabling that option cleanly retires the synthesized name.
- Only human-action triggers attach (`action`, `*_press`, `*_tap`, `shake`,
  `rotate`, `gesture`, …); state-shaped triggers (`turned_on`,
  `changed_states`) never duplicate plain state changes. Naming and
  filtering live in the pure module `presses.py`.
- The **analysis agent picker** now prefers task agents: when any
  `ai_task.*` entity exists the options form lists only those (HA validates
  the reply against PHIL9000's schema before we parse it); conversation
  agents appear only when no task agent exists, and a previously saved
  conversation agent always stays selectable.

## v0.9.1 — 2026-11-28

### Helper domains tell each other apart

- The panel checklist renders only the part before the parentheses of a
  domain label (the hint is a hover tooltip), so `input_boolean`,
  `input_button` and `input_select` all appeared as three identical
  "Helpers" rows. They are now **Helper toggles**, **Helper buttons** and
  **Helper dropdowns**; a new test asserts display labels stay unique
  across the observable domains.

## v0.9.0 — 2026-11-28

### Buttons and remotes are real triggers (event-entity support)

- PHIL9000 now listens to Home Assistant's **event bus**: firings of *event
  entities* (Zigbee2MQTT/ZHA/Shelly buttons, doorbells) never touch the state
  machine, and the `event` domain is now observable ("Buttons & remotes (press
  events)", off by default — camera motion/wake-word producers make it a poor
  default). Each firing joins the live feed as `🔘 fired toggle`, the detection
  engine, **Record** capture and the LLM digest. Event types repeat by design,
  so steps are exact (`event.remote = toggle`) and single/double/hold are
  distinct triggers for free.
- Event firings don't live in HA's states recorder, so PHIL9000 keeps its own
  rolling history (`phil9000/events_ring.yaml`, last 1000 firings, atomic save,
  lenient load): the feed and the digest read it, and it survives restarts.
  The state-changed path now ignores `event.*` entities — they mirror the last
  type as state but write no row at all for repeat presses, so the bus listener
  owns that domain exclusively (no doubling, no thinning).
- The **analysis context** now folds presses into the digest as ordinary
  entity lines, the prompt explains them ("a press is a deliberate human
  action… a press followed by device changes is the user teaching by hand"),
  and the "constant state = refresh spam" squash never touches event entities:
  five `toggle`s are five presses. A household whose only history is presses
  can now be analysed at all.
- Muting is the selectivity control: filtering happens at read time, so
  muting a chatty producer (a Frigate camera's motion events) hides the ring
  history it left behind too, exactly like a muted state entity.
- New observable domain **input_button** (helper buttons whose state is the
  last press time) and **any-change steps**: the detection engine accepts
  `to_state: "*"`, and the Record flow wildcards press timestamps
  automatically (a captured timestamp could never recur). A helper recorded
  as an *action* replays as `input_button.press`. The device `button` domain
  remains deliberately unobservable — pressing it changes no state.
- The **Record trigger / Record action / Stop** buttons moved into the top
  header row after *Analyse now* (they were crowded next to the feed title);
  the row wraps on narrow windows.

## v0.8.0 — 2026-11-28

### Record: teach a rule by demonstration

- New **Record** flow in the panel: **● Record trigger** captures what should set the
  automation off (observed entities, i.e. feed content), **● Record action** captures
  the change to replay later — deliberately *not* limited to observed entities, so the
  lamp you switch need not be a monitored sensor. Availability bookkeeping and
  attribute-only churn are never captured, and captures never leak past the
  subscription filter into the detection engine.
- Captured items appear under **Recorded triggers** / **Recorded actions** headings
  above the feed (with ●/⚡ markers on the feed rows themselves); each can be removed
  with ×, and free-form **notes** give the model context for the proposal.
- **✨ Propose automation** turns the demonstration into a full definition via the
  configured ai_task/conversation agent: gaps with slack around the observed rhythm,
  schedule only when the demo/notes justify it, and recorded state changes converted to
  service calls enriched from the notes. **Refine** iterates by chat. Guardrails:
  steps may only use recorded trigger entities (hallucinated steps dropped with visible
  reasons), and the proposal is shown before anything is created.
- **✔ Create automation** saves the result as a CONFIRMED behaviour (confidence 1.0,
  `rec-` id): you taught it explicitly, so it skips the candidate phase and runs on the
  existing pure-Python detection/action engine from the next event. **Save as-is (no
  LLM)** maps simple on/off (and cover/lock/media) transitions directly.
- The session persists to `phil9000/recording.yaml` (lenient load — a damaged file is
  an empty session, never a failed setup) and streams live to every open panel via
  `phil9000/subscribe_recording`. Proposal progress and guardrail drops land in the
  Analysis log; the single-flight guard covers analysis and proposals together.
- New pure module `recording.py` (session model, prompts, parser) keeps the LLM
  boundary deterministic and HA-free, per the project's architecture.

## v0.7.3 — 2026-11-28

### No more silent guardrail drops — and the model stops restating dismissed patterns

- Reproducing a live run showed the last "no new convincing patterns" was
  the parser silently eating what the model proposed: a 1-step pattern
  (needs 2+ steps) vanished without trace, and two *restatements of
  dismissed behaviours* sneaked past the exact-signature check (same
  steps, trivially different weekdays). Every rejected proposal now
  carries a visible reason in the analysis log ("Dropped candidate 'X':
  needs 2 or more steps…", "…restates the dismissed 'Y'"), and an empty
  result logs the reply head — a run that eats everything is now
  distinguishable from a model that proposed nothing.
- A proposal whose step sequence matches a dismissed behaviour is dropped
  as a restatement, regardless of shifted times or weekdays.
- The prompt now explicitly tells the model that the known-behaviours
  list is *not* a hint of what to find: dismissed patterns are dead
  ends, and it must look for what is not in the list. Verified against a
  live local LLM: with the dismissed list present, the old wording
  produced restatements and nothing new; the new wording produces the
  household's real routines (work session start ~08:45, evening cinema,
  late-night wind-down).

## v0.7.2 — 2026-11-28

### Fix: ai_task runs crashed on Home Assistant's merged LLM serializer

- The first ai_task attempt passed PHIL9000's reply schema through
  HA's structured output. On HA 2026.11 this dies instantly with
  *"AI task agent call failed: '_Unsupported' object is not subscriptable"*:
  the merged LLM custom serializer in `helpers/llm.py` only checks
  `is not None`, so it forwards probatio's `UNSUPPORTED` defer-sentinel
  into `to_openapi`, which treats it as a dict.
- The analysis now runs without the `structure` parameter: the reply
  comes back as text and PHIL9000's own parser — which enforces the
  identical contract — validates it. All the ai_task route's benefits
  (dedicated subentry, no voice-assistant prompt, own max-tokens, no
  tool injection) are unchanged. The schema stays in the code,
  probatio-compatible, ready to be re-wired once Home Assistant fixes
  the sentinel handling.

## v0.7.1 — 2026-11-28

### Panel JS can no longer go stale in the browser

- The panel script is now served as `panel.js?v=<version>`, so every
  release gives the browser a different URL. Before this, a browser tab
  opened before an update could keep running the previous release's
  panel code indefinitely (the static path already sent no-cache headers,
  but a live tab never re-fetches a script it has already loaded).

## v0.7.0 — 2026-11-28

### AI task agents: the recommended route to the LLM

- PHIL9000's agent option now accepts an **AI task entity** (`ai_task.*`),
  Home Assistant's purpose-built route for "LLM returns structured data".
  The reply arrives validated against a JSON schema describing the exact
  proposal contract (updates with ids, new patterns with 2+ steps, weekday
  and time windows) — no voice-assistant system prompt, tool set or word
  limit can silently mangle it, and PHIL9000's own guardrails still run on
  whatever comes back.
- Why this route exists: a real install spent months reporting "no new
  convincing patterns" because its conversation agent was the household's
  **voice assistant** — a one-sentence-plain-text system prompt and a
  500-token cap. The model produced the right JSON and had it truncated
  mid-object every single run.
- Conversation agents keep working as the fallback (blank = the default
  conversation agent), and all the v0.6.1 failure visibility applies to
  both routes.

## v0.6.1 — 2026-11-28

### Analysis runs fail loudly instead of pretending nothing was found

- Debugging a real install revealed the root cause of weeks of
  "no new convincing patterns" replies: the agent entry had no model
  configured, so the LLM server rejected every request instantly — and
  PHIL9000 treated the agent's error reply as an empty result. A reply
  that isn't JSON at all (an error message, chatty prose) or is empty
  (a reasoning model spending its whole max-tokens budget on hidden
  thinking) now fails the run with the evidence, e.g. *"the conversation
  agent's reply was not JSON (starts: "Sorry, I couldn't…") — check the
  agent's model and max-tokens settings"*.
- The "Sending the summary…" log line now includes the prompt size for
  easier diagnosis.

### The summary now fits what LLMs actually accept

- A whole-domain week (466 entities, 39k state changes) produced a
  **225k-token** prompt — beyond what local LLM servers will serve, and
  enough to starve any reasoning model's output budget. The digest is
  now capped per entity at 60 events (most recent kept), constant-state
  entities are compressed to their last report per day (a constant state
  repeated past the cap — one real entity reported 'off' 5,700 times —
  is dropped outright), and the whole summary self-compresses under a
  100k-character budget. The same real week now yields ~68k tokens with
  all rhythm-bearing entities intact.

## v0.6.0 — 2026-11-28

### Smarter, more creative pattern analysis

- The LLM prompt is rewritten after a deep dive into a real week of
  recorder history. The old prompt reliably found nothing: it described
  an existing PIR-light automation as a "pattern", invented steps using
  entities that don't exist, and returned "no new convincing patterns"
  for every genuinely human rhythm in the data (work-day start ~08:50
  and end ~18:00 in the garden office, nightly cinema ~22:30, bedtime
  wind-down ~21:45, weekday wake-up ~07:15).
- The new prompt asks for household routines rather than device
  automations: repeating daily rhythms, room-to-room movement, wind-down
  chains, weekday/weekend differences — and explicitly ignores
  sensor→light echoes, timer-refreshed states, motion floodlights and
  constant entities. Steps may be hours apart (`max_gap_seconds`
  default was silently forcing everything to 5-minute links), and the
  LLM is nudged to make plausible, argued proposals instead of silence,
  since you confirm or dismiss each candidate.
- **If you set a custom prompt in the integration options, clear it** —
  a stored copy of the old template overrides the built-in one.

### Live analysis status in the panel

- Clicking "Analyse now" now shows a grey "Analysis running…" banner
  (with spinner) for the whole run — also for runs started elsewhere
  (the service, the nightly job, another tab), not just your own click.
- Clicking while a run is in flight is now unmistakable: an amber
  "Skipped — another analysis run is already in progress" instead of a
  blue note that read exactly like a result.
- Every analysis-log entry carries the run state; the log fetch returns
  the live `running` flag so a freshly opened panel shows it too.

### Activities panel tidy-up

- Removed the "history: 1000 of x observed entities…" status line from
  the Recent activity header — the entity count is already visible in
  the Entities panel.

## v0.5.17 — 2026-11-23

### Settings form: prompt label split into label + helper text

- The field label above the prompt textarea carried the full placeholder
  explanation, which — given the multiline layout — looked like a stray
  message box. It is now just "Custom LLM prompt (blank = built-in)",
  with "Placeholders in curly braces: summary (required), known, cap."
  rendered as helper text below the field (HA's `data_descriptions`).

## v0.5.16 — 2026-11-23

### Fix: formatjs MISSING_VALUE toast on the settings form

- Home Assistant renders config-flow strings through formatjs (ICU), so
  the literal `{summary}` in the custom-prompt field label was parsed as a
  substitution variable and raised "intl string context variable 'summary'
  was not provided" as a UI toast.
- The label and both prompt validation errors are reworded to describe the
  placeholders without literal braces. The prompt itself is unchanged:
  `{summary}`, `{known}` and `{cap}` keep working exactly as before.

## v0.5.15 — 2026-11-23

### Wider search box in the Activities panel

- The filter input grows from 160px to 230px so longer state names
  (`unavailable`, `playing` with an entity prefix) are not cut off.

## v0.5.14 — 2026-11-23

### Search box in the Activities panel

- A filter box next to the Pause button narrows the loaded feed
  (up to 1000 rows) live, as you type — no backend round-trips.
- Terms are whitespace-separated and each must appear in the entity ID,
  the old state, or the new state: `appletv` filters by entity,
  `appletv playing` further narrows to transitions involving `playing`,
  and `off` alone shows every off-transition across all entities.
- Live events keep flowing through the active filter, and an empty
  match shows which query ran over how many rows.

## v0.5.13 — 2026-11-23

### Feed is now "last 1000": 7-day lookback window

- With the noise filters in place, few homes produce 1000 genuine changes
  in 3 hours, so the window was starving the feed. The lookback is now
  **7 days** and the 1000-row cap does the bounding.
- Still one indexed recorder read per panel open (same-state rows are
  excluded in SQL), and the payload stays capped at 1000 rows.
- The status line shows the window in days (`last 7d`) when ≥ 24 hours.

## v0.5.12 — 2026-11-23

### Filter "off → off" rows (same state on both ends)

- At startup HA writes each restored entity state as a fresh recorder row
  even when nothing changed, and the significant-changes query keeps those
  rows — so the backfill derived the previous state from the row before and
  showed fake `off → off` changes (always-on sensors like Amazon presence
  detectors were the worst offenders).
- `activity.is_feed_noise` now also drops rows whose old and new state are
  equal, covering both the recorder backfill and live pushes (live already
  skipped these; the rule is now uniform).

## v0.5.11 — 2026-11-23

### Filter "— → state" rows (no previous state)

- Rows where the previous state is blank — e.g.
  `media_player.office_airplay_2 — → idle` — are no longer shown. They are
  an entity's first entry in the window (newly-discovered devices, entities
  re-appearing after a restart): nothing changed, we just started watching.
- The single feed rule (`activity.is_feed_noise`) now covers availability
  transitions **and** missing previous states, applied to both the recorder
  backfill and live pushes. Side effect by design: each entity's earliest
  row in the window is its first real transition, not its starting state.

## v0.5.10 — 2026-11-23

### Activity feed now hides availability noise in both directions

- v0.5.9 dropped `unavailable/unknown → state` recoveries but kept
  `state → unavailable` — which turned out to be the other half of the same
  restart story (integrations mark entities unavailable as the old instance
  tears down), leaving the feed full of `on → unavailable` walls.
- Now **any** transition to or from `unavailable`/`unknown` is filtered from
  the feed (backfill and live push), so it shows household state only.
  Behaviour detection is unchanged: the engine still sees every change, and
  HA's device/service pages remain the place for offline diagnostics.

## v0.5.9 — 2026-11-23

### Restart-noise filter for the activity feed

- Transitions **out of** `unavailable`/`unknown` are no longer shown. Every
  HA restart (and every device reconnect) marks restored entities
  unavailable, then pushes their first real state — so the feed and the
  recorder backfill filled with `unavailable → on` walls that looked like
  activity but weren't.
- Transitions **into** `unavailable` stay: a device going offline is real
  signal.
- One shared rule (`activity.is_recovery`) covers both the recorder
  backfill and the live panel push. Behaviour **detection is unchanged** —
  the engine still sees every state change; only the feed display filters.
- The `history: …` status text is now right-justified to the right edge of
  the activity column.

## v0.5.8 — 2026-11-23

### Panel polish + a "sending to the LLM" log line

- The `history: …` status text now sits **inline to the right of the
  Pause button** instead of its own line under the heading.
- A new Analysis log entry appears **before the prompt is sent to the
  conversation agent** — `Sending the summary to <agent> — LLM analysis
  can take a few minutes; results appear here when it replies` — so a
  long wait during a run is explained while it happens, not after.
  Pushed live to open panels like every other log line.

## v0.5.7 — 2026-11-23

### Removed the Refresh button

- The panel is push-based: behaviours, monitoring and the activity feed
  all update live, and observation changes now re-fetch immediately — the
  button's only remaining role was re-syncing after out-of-band service
  calls, for which a page reload is the honest equivalent.
- Frontend-only change: after updating, a browser refresh suffices
  (no HA restart).

## v0.5.6 — 2026-11-23

### Fix: activity feed now follows observation changes

- Changing observed **domains** or **entities** (and muting from the feed)
  re-fetches the history in **replace** mode: the table now shows exactly
  the new observed set's 3-hour window. Previously the fetch *merged* into
  the old list, so rows for entities you had just stopped observing stayed
  on screen and the panel looked unrefreshed.
- The Pause buffer is cleared on observation changes too (it could
  re-inject rows for un-observed entities on resume).
- The header **Refresh** button keeps merge mode (re-sync without losing
  uncommitted live rows) — unchanged behaviour.

## v0.5.5 — 2026-11-23

### Activity feed diagnostics

- The Recent activity card now shows a persistent status line:
  **`history: N of M observed entities, last 3h (cap 1000)`** — plus the
  observed entity list when it's short — so an empty or thin feed is
  self-explanatory (query failed vs. genuinely few changes vs. few
  observed entities) without reading server logs.
- A failed history query now shows **`history query failed: <reason>`**
  in red, instead of the hint vanishing on the first live row.

## v0.5.4 — 2026-11-23

### Fix: activity feed (and analysis history) silently empty since v0.4.8

- v0.4.8's "batched recorder query" passed a **list** of entity ids to
  `recorder.history.state_changes_during_period`, which in current Home
  Assistant only accepts a **single** entity id — every call raised
  `AttributeError`, and the broad except swallowed it, so the initial feed
  load (and the analysis history read) returned **nothing**. Live rows kept
  working (they come from the event bus), which masked it.
- Both call sites now use `get_significant_states`, the real batch API.
- Recorder read failures are no longer swallowed: they surface as a visible
  `AnalysisUnavailableError` (the panel shows the reason) and log a warning.
- New end-to-end tests run against a real sqlite recorder and prove rows
  flow; they fail on the broken code.

## v0.5.3 — 2026-11-23

### Full-size, scrollable activity history

- The Recent activity feed now covers the **last 3 hours**, capped at
  **1000 rows** — not just the newest 25 events. The box keeps its fixed
  ~25-row visible height and **scrolls** through the rest, and the buffer
  survives Pause up to 1000 rows. Re-opening the panel shows the full
  window again, read from the recorder.
- Data budget: the 3-hour window keeps the single recorder query trivial;
  1000 rows ≈ 150 KB of JSON over the websocket — cheap on anything that
  runs Home Assistant. Anything older lives in HA's Logbook.

## v0.5.2 — 2026-11-23

### Panel polish

- The **Recent activity** table is always full size — 25 rows tall (the
  feed's cap) — instead of shrinking to the number of events. The layout is
  stable whether the day was quiet or busy; a wrapped row (long entity id)
  scrolls rather than stretching the card.

## v0.5.1 — 2026-11-23

### Panel polish + custom LLM prompt

- The **Recent activity** card is always rendered — while loading and when
  no events have been observed yet — with the hint ("No state changes
  observed yet…", or a recorder error) shown *inside* the card, instead of
  the area collapsing to a bare line of text.

- **Custom LLM prompt** (integration settings, just under the conversation
  agent): a multi-line field pre-filled with the built-in template. Tweak
  the wording, add household context, or change the output style — it must
  contain `{summary}` (where the entity history goes) and may use `{known}`
  and `{cap}`; stray braces and missing placeholders are rejected with a
  form error; clearing the field restores the built-in template. Safety is
  unchanged: the reply parser enforces the candidate-only protocol
  regardless of what the prompt says.

## v0.5.0 — 2026-11-23

### Review backlog: engine efficiency, debounced saves, shadow-DOM panel

- **The detection engine pre-filters events.** It now keeps an index of the
  entities appearing in any behaviour's steps; events for everything else
  (most of a whole-domain subscription) are skipped before the engine or
  the occurrence bookkeeping runs — no semantics change, but O(behaviours)
  work only happens for relevant events. The index rebuilds after LLM
  refinements so new entities are covered immediately.
- **behaviours.yaml writes are debounced** (30s): a noisy candidate used to
  rewrite the file on every match. Explicit user actions still save
  immediately; at worst 30s of occurrence counters are lost on a hard crash.
- **A breaking event can restart a sequence**: an event that arrives with
  the wrong state for the next step used to just cancel the match, unlike
  the gap-timeout branch which retries the same event against the first
  step. Both paths now behave the same.
- **The activity feed keeps live rows on first load**: rows pushed between
  subscribing and the recorder's (asynchronous) commit were silently
  overwritten by the initial fetch; they're now merged in, deduped and
  re-sorted newest-first.
- **The "Skipped: analysis already in progress" log line is persisted**
  like every other log line, instead of living only until the next run.
- **`Observation.attributes` is gone**: the full attribute dict was copied
  per event and shipped in every detection event payload, but nothing ever
  read it.
- **The panel renders in a shadow root**: its styles (button, .card, …)
  previously leaked into the whole Home Assistant document — and HA's could
  bleed in. CSS is now fully encapsulated; HA theme variables still inherit
  through the shadow boundary.

## v0.4.9 — 2026-11-23

### Admin-only amendments

- Confirmed behaviours run service calls with the integration's authority,
  so anything that **amends** PHIL9000 now requires an **admin** user:
  confirming/dismissing/renaming, editing actions, subscriptions and
  per-entity mutes, and running the LLM analysis (websocket commands reject
  with `unauthorized`; the services raise `Unauthorized`).
- Reads stay open to everyone — the panel, activity feed, analysis log and
  monitoring view work for non-admin users, who now see a **read-only**
  panel: change buttons and checkboxes are disabled and the header notes
  the admin requirement.
- Automations calling the services without a user (internal calls) are
  unaffected.

## v0.4.8 — 2026-11-23

### Code review round: efficiency, leak and dead-code fixes

- **Recorder reads are batched**: the activity feed and the analysis run
  queried HA's history once *per entity* — with whole-domain subscriptions
  that meant hundreds of database round-trips per panel load. Both now make
  a single query for the whole observed list.
- **Panel subscriptions no longer leak**: HA keeps one websocket connection,
  so every visit to the sidebar panel used to add another set of live
  subscriptions that kept firing on the detached panel forever. Subscriptions
  are now dropped in `disconnectedCallback`.
- **The action editor survives background refreshes**: a behaviour detected
  mid-editing used to re-render the card list and wipe whatever you were
  typing. Editor inputs are now harvested before any re-render, and the
  rename box keeps its typed text.
- **Hung agent calls time out** after 10 minutes instead of holding the
  in-flight guard until Home Assistant restarts.
- **The options update listener reloads via a fire-and-forget task** per
  HA's documented pattern, instead of awaiting a reload from inside the
  listener.
- **14 copies of the websocket "not loaded" guard** collapsed into one
  `_require()` helper; the dead legacy `parse_proposals()` API and the
  unused `CONF_ENTITY_IDS` constant are removed (tests now exercise the
  same pipeline through `parse_analysis_reply`).

## v0.4.7 — 2026-11-23

### Panel inset

- The panel content no longer sits flush against the sidebar edge. The
  intended 16 px padding was declared with `:host`, which only matches
  inside a shadow root — the panel renders in the light DOM, so it never
  applied. Styled by element tag instead; the whole panel now has the
  usual Home Assistant inset.

## v0.4.6 — 2026-11-22

### Analysis log panel

- A new **Analysis log** card sits under Recent activity and narrates every
  LLM run: `Run started (manual/nightly/service)` → `Collected 312 state
  changes from 14 entities, 7-day window, 3 known behaviours` →
  `Finished in 8s — refined Dad clocks off; proposed Evening handoff`, or
  why a run failed (`Run failed: no recorded history…`, shown in red). Rows
  stream in live while a run is in flight, and the last 50 lines persist
  across restarts in `.phil9000/analysis_log.yaml` — so you can see what
  the nightly run did this morning.
- New websocket commands: `phil9000/analysis_log` (fetch, newest first) and
  `phil9000/subscribe_analysis_log` (live pushes).

## v0.4.5 — 2026-11-22

### Compact domain checklist with hover hints

- Domain names in the panel's Domains card drop their bracketed examples
  ("Binary sensors (motion, doors, presence)" → **Binary sensors**), which
  was breaking the grid layout. The examples survive as a **hover tooltip**
  on each row. New pure helper `domain_label_parts()` splits label from
  hint; `phil9000/monitoring`'s `domain_options` now carry both fields.
  The setup wizard's checklist keeps the full labels — it has the room.

## v0.4.4 — 2026-11-22

### Side-by-side management panels; settings-only integration form

- The panel now lays out in two columns: **Recent activity** on the left,
  with **Domains** and **Entities** cards stacked to its right (they drop
  underneath on narrow screens). The "Monitoring" section heading is gone —
  the two cards are self-explanatory.

- The integration settings (options flow) no longer show the domain
  checklist: observation is managed **entirely** from the panel, and the
  form now holds only the analysis/notify/cooldown settings. Saving it
  cannot touch subscription data at all.

## v0.4.3 — 2026-11-22

### Entity management fully in the panel

- The Monitoring section gained the **domain subscription checklist** (tick
  whole domains on/off, live, no reload) above the searchable entity list.
  The old domain chips row is gone — the checklist is the display now.
  New `phil9000/set_domains` command.

- The integration options form dropped its "extra entities" and "never
  observe" fields — per-entity management belongs in the panel now. The
  form keeps the domain checklist and the analysis/notify settings, and
  saving it **preserves** explicit entity ids and mutes made from the
  panel instead of overwriting them.

## v0.4.2 — 2026-11-22

### Pause the feed, manage entities with checkboxes

- **Pause / Resume** beside the Recent activity title: while paused, live
  rows buffer instead of scrolling the list out from under you (the button
  shows how many are waiting); rows stay clickable, so muting a chatty
  entity mid-stream finally works. Resume prepends the buffered rows.

- **Entity browser** in the Monitoring section: a search box plus a
  scrollable checkbox list of every entity — tick to observe (unmute, or
  add as an explicit entity if its domain isn't subscribed), untick to mute.
  `added`/`muted` chips explain each state. New `phil9000/set_observed`
  command; unobserved entities untick to nothing (no phantom mutes).

- The integration options' extra-entity and exclusion fields are now
  **searchable multi-select lists** (with free-text entry for ids that have
  no state yet) instead of an entity dropdown that only ever picked one.

- The Recent activity card is capped at half the panel width so long entity
  ids stop pushing the ⊘ button around on wide screens.

## v0.4.1 — 2026-11-22

### Mute noisy entities, right from the feed

- **⊘ on every activity row** mutes that entity: it lands in the integration's
  exclusion list (persisted, also visible in the options flow) and stops being
  observed immediately — no more feed rows, behaviour steps or LLM digest lines
  for it. Exactly the "I don't need every voltage change on the heater" case.

- **Monitoring section** in the panel: the watched domains, extra entities and
  a live count, plus every **muted entity with an Unmute button**. Add or
  remove whole domains still happens in the integration options.

- Mutes (and any entity-selection change from the options flow) apply **in
  place**: the config entry is no longer reloaded for data-only changes, so
  open panels keep their live subscription streaming through a mute. Options
  changes still reload, since they can alter the nightly analysis schedule.

- New websocket commands: `phil9000/monitoring`, `phil9000/mute_entity`,
  `phil9000/unmute_entity`; exclusion ids are validated by a pure
  `is_valid_entity_id` helper; `phil9000/behaviours` and `phil9000/activity`
  now read the runtime's live subscription model.

## v0.4.0 — 2026-11-22

### See what PHIL9000 sees, and refine until accepted

- **Recent activity feed** in the panel: the newest 25 real state changes on
  observed entities, read from Home Assistant's recorder (the single central
  activity log) and live-appended while the panel is open. Attribute-only state
  changes are no longer observed at all — they can't match a step and used to
  flood chatty sensors into everything.

- **Analyse now button** in the panel runs the LLM pattern analysis on demand
  (same path as `phil9000.run_analysis`), with a result banner and a
  one-run-at-a-time guard.

- **Refinement protocol**: the analyser now receives the current behaviour list
  (with ids and occurrence counts) and replies `{"updates": [...], "new": [...]}`
  — candidates get their gaps, windows and descriptions firmed up as evidence
  accumulates, instead of only new patterns being possible.

- **Accepted behaviours are hard-fixed**: only candidates can be refined. The
  parser drops any update naming a confirmed or dismissed behaviour, and a
  refinement that would collide with another behaviour's signature. Variants of
  confirmed patterns come back as new candidates.

- **Rename in the panel** (`phil9000/set_name`): user-given names set
  `custom_name`, which LLM refinements then preserve. The YAML schema accepts
  `custom_name` (defaults to false).

- New websocket commands: `phil9000/activity`, `phil9000/subscribe_activity`,
  `phil9000/run_analysis`, `phil9000/set_name`. New pure module `activity.py`
  holds the feed-merging rules; `README.md` gained a "Testing what PHIL9000
  sees" walkthrough.

## v0.3.2 — 2026-11-22

- Brand icon refined: the eye now has a round silver bezel (was a copper
  oval) and its reflections sit across the upper third of the lens, as on
  the real HAL dome.

- Sidebar panel icon changed from `mdi:eye` to `mdi:eye-circle`.

- Fixed the hi-res brand image filename: Home Assistant looks for
  `brand/icon@2x.png`.

## v0.3.1 — 2026-11-22

- Added brand images (`brand/icon.png`, `brand/icon@2x.png`): a HAL 9000
  panel with a green eye, shown on the Home Assistant integration cards
  (HA ≥ 2026.3 picks these up automatically).

- Sidebar panel icon changed from `mdi:brain` to `mdi:eye`, echoing the logo.

## v0.3.0 — 2026-11-22

### Observing by entity type

- Setup is now a short checklist of entity *types* (domains) with sensible
  defaults pre-ticked (binary sensors, device trackers, people, lights,
  switches) instead of an unworkable entity dropdown.

- Whole-domain subscriptions cover entities added later, and skip hidden,
  disabled and diagnostic/config entities automatically.

- The integration's options refine a domain subscription per device: *also
  observe these individual entities* and *never observe these entities*.

- The sidebar panel count and LLM history analysis expand domain
  subscriptions to the concrete entities observed right now.

- Existing per-entity selections keep working (fully backwards compatible);
  they appear in the options' individual-entity field.

## v0.2.0 — 2026-11-22

### Entity selection

- Setup and options now use Home Assistant's searchable entity picker (type to
  filter, selected entities shown as chips) instead of an unsearchable list of
  every entity in the system.

- Candidates are prefiltered to observation-worthy domains (presence, activity
  and controllable-device signals); hidden, disabled and diagnostic/config
  entities (firmware sensors, config buttons, ...) are left out.

- Entities already selected are always kept visible in the options picker, even
  if they would no longer pass the filter.

## v0.1.0 — 2026-11-21

Initial MVP release.

### Learning loop

- Subscribes to user-selected entities and matches a live stream of state changes
  against known behaviours with a deterministic, pure-Python detection engine
  (sequential steps, max gaps, weekday and time-window constraints, per-behaviour
  cooldowns).

- Candidates are observed, tallied and nudged to you — they never fire events or
  actions. Confidence grows with occurrences (`1 - 1/(n+1)`); nothing auto-promotes.

### Acting

- Confirmed behaviours fire `phil9000_behaviour_detected` and execute their actions
  as ordered Home Assistant service calls (failures are isolated and logged).

- `phil9000.confirm_behaviour` / `phil9000.dismiss_behaviour` services with
  immediate YAML persistence.

### Discovery (optional, off by default)

- `phil9000.run_analysis` and a nightly job summarise recorder history and ask the
  household's Assist conversation agent for recurring patterns.

- Proposals are schema-validated, arrive as action-free candidates, never re-propose
  known or dismissed patterns, and are idempotent across runs.

### Interface

- Sidebar panel (plain JS, no build step): behaviours with confidence, steps,
  schedule and last-fired evidence; confirm / dismiss / reopen; inline action editor.

- Websocket commands: `phil9000/behaviours`, `phil9000/set_status`, `phil9000/set_actions`.

- Config flow for entity selection; options flow for entities, conversation agent,
  notify entity, default cooldown, and analysis settings.

### Storage & robustness

- Behaviours persist as user-editable YAML under `<config>/phil9000/behaviours.yaml`
  (atomic writes). Corrupt files trigger setup-retry instead of silent data loss.

- Core domain logic is importable and testable without Home Assistant, enforced by
  a purity guard test.

### Known limitations

- All times are UTC (detection windows included).

- Richer history visualisation and multi-user disambiguation are not in the MVP.
