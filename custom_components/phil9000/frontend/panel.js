/**
 * PHIL9000 sidebar panel — recent activity feed, learned proposals with
 * their audited evidence; create / dismiss / reopen, rename, and an
 * "Analyse now" button that runs the LLM pattern analysis.
 *
 * Unified proposal pipeline: a learned candidate and a recorded proposal
 * review through the same card — "what it would do" summary lines plus the
 * exact YAML — and confirmed automations of every origin share one card.
 *
 * Plain JS web component, no build step and no framework. Data flows over
 * the Home Assistant websocket API (phil9000/behaviours, phil9000/activity,
 * phil9000/subscribe_activity, phil9000/analysis_log,
 * phil9000/subscribe_analysis_log, phil9000/run_analysis, phil9000/set_status,
 * phil9000/set_name, phil9000/monitoring,
 * phil9000/set_observed, phil9000/set_domains, phil9000/mute_entity,
 * phil9000/unmute_entity, phil9000/record_status, phil9000/record_mode,
 * phil9000/record_remove, phil9000/record_notes, phil9000/record_clear,
 * phil9000/record_propose, phil9000/record_refine, phil9000/record_save,
 * phil9000/native_delete, phil9000/native_set_enabled,
 * phil9000/subscribe_recording, phil9000/learned_author). Rows refresh through the websocket
 * subscriptions below — the engine's old phil9000_behaviour_detected
 * event retired with Phase 4.
 */

const STATUS_RANK = { confirmed: 0, candidate: 1, dismissed: 2 };
const WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
// Rows kept client-side: matches the backend feed cap. The visible box
// shows ~25 rows and scrolls; the buffer keeps the full window (a week,
// capped) available without re-fetching.
const FEED_MAX = 1000;

// The notes box is one look and one hint across both teaching tabs — the
// recording card and every Learn candidate. Literal lives here only.
const NOTES_HEADING = "Notes for the proposal (auto-saved)";
const NOTES_PLACEHOLDER =
  "What should the LLM add? e.g. weekdays only; wait 5 minutes, then dim the strip…";

const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (ch) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch],
  );

const weekdaySummary = (days) => {
  if (!days || days.length === 0 || days.length === 7) return "every day";
  return days.map((d) => WEEKDAY_NAMES[d - 1] || d).join(", ");
};

const timeWindow = (b) => {
  if (!b.time_start || !b.time_end) return "any time";
  // Pattern times are UTC end to end (the digest the LLM reads and the
  // compiled time condition both are) — say so, people schedule by clock.
  return `${b.time_start.slice(0, 5)}–${b.time_end.slice(0, 5)} UTC`;
};

// "*" is the any-change to_state (input_button helpers, change-only sensors).
const stateLabel = (state) => (state === "*" ? "any change" : esc(state));

const stepSummary = (b) =>
  b.steps
    .map(
      (s, i) =>
        `${i ? " → " : ""}${esc(s.entity_id)} = ${stateLabel(s.to_state)}` +
        (i && s.max_gap_seconds ? ` (≤${Math.round(s.max_gap_seconds / 60)}m)` : ""),
    )
    .join("");

const actionLabel = (a) =>
  `${esc(a.domain)}.${esc(a.service)}${a.entity_id ? ` → ${esc(a.entity_id)}` : ""}` +
  (a.data && Object.keys(a.data).length ? `  ${esc(JSON.stringify(a.data))}` : "");

const formatWhen = (iso) => {
  const date = new Date(iso);
  return isNaN(date) ? iso : date.toLocaleString();
};

const formatClock = (iso) => {
  const date = new Date(iso);
  if (isNaN(date)) return iso;
  const today = new Date().toDateString() === date.toDateString();
  return today ? date.toLocaleTimeString() : date.toLocaleString();
};

const STYLE = `
  <style>
    :host { display: block; padding: 16px; color: var(--primary-text-color);
            font-family: Roboto, sans-serif; }
    header { display: flex; align-items: baseline; gap: 12px; margin-bottom: 4px;
             flex-wrap: wrap; }
    header h1 { font-size: 20px; font-weight: 500; margin: 0; }
    .tabs { display: flex; gap: 6px; }
    button.tab { background: var(--secondary-background-color);
                 color: var(--primary-text-color); }
    button.tab.active { background: var(--primary-color); color: #fff; }
    .tab-page[hidden] { display: none; }
    .meta { color: var(--secondary-text-color); font-size: 12px; margin: 0 0 16px; }
    .meta:empty { display: none; }
    .meta code { font-size: 11px; }
    button, a.secondary { border: none; border-radius: 6px; padding: 6px 14px;
             cursor: pointer; font-size: 13px; background: var(--primary-color);
             color: #fff; text-decoration: none; display: inline-block;
             text-align: center; }
    button.secondary, a.secondary { background: var(--secondary-background-color);
             color: var(--primary-text-color); border: 1px solid var(--divider-color); }
    button.danger { background: #c0392b; }
    button:disabled { opacity: .5; cursor: default; }
    .card { background: var(--card-background-color); border-radius: 10px;
            padding: 14px 16px; margin-bottom: 12px;
            box-shadow: 0 1px 3px rgba(0,0,0,.12); }
    .card h3 { margin: 0 0 2px; font-size: 16px; font-weight: 500; }
    .pill { display: inline-block; font-size: 11px; padding: 2px 8px;
            border-radius: 10px; margin-left: 8px; vertical-align: middle; }
    .pill.confirmed { background: rgba(46,125,50,.15); color: #2e7d32; }
    .pill.candidate { background: rgba(239,108,0,.15); color: #ef6c00; }
    .pill.dismissed { background: rgba(120,120,120,.18); color: #757575; }
    .pill.missing { background: rgba(198,40,40,.14); color: #c62828; }
    .id { font-family: monospace; font-size: 11px; color: var(--secondary-text-color); }
    .steps { font-size: 13px; margin: 6px 0; }
    .lines { font-size: 12px; color: var(--secondary-text-color); margin: 4px 0; }
    .draft-line { font-family: monospace; font-size: 12px; margin: 2px 0; }
    .actions-list { font-size: 12px; margin: 6px 0; padding-left: 0; list-style: none; }
    .actions-list li { font-family: monospace; margin: 2px 0; }
    .row { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
    .error { background: rgba(192,57,43,.12); color: #c0392b; padding: 10px 14px;
             border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
    .note { background: rgba(25,118,210,.10); color: #1976d2; padding: 10px 14px;
            border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
    .warn { background: rgba(230,126,34,.12); color: #e67e22; padding: 10px 14px;
            border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
    .running { background: rgba(96,125,139,.12); color: #607d8b; padding: 10px 14px;
               border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
    .running::before { content: "◌ "; display: inline-block;
               animation: phil-spin 1.2s linear infinite; }
    @keyframes phil-spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
    .section { font-size: 14px; font-weight: 500; margin: 18px 0 8px;
               color: var(--secondary-text-color); text-transform: uppercase;
               letter-spacing: .05em; }
    .act-list { list-style: none; margin: 0; padding: 0; font-size: 13px;
                /* Full-size table: always 25 rows tall (the feed's cap),
                   stable whether the day was quiet or busy. A wrapped row
                   (long entity id) would exceed the budget, so it scrolls. */
                height: calc(25 * 23px); box-sizing: border-box; overflow-y: auto; }
    .act-list li { display: flex; gap: 6px; padding: 3px 0; align-items: baseline;
                   border-bottom: 1px solid var(--divider-color); }
    .act-list li:last-child { border-bottom: none; }
    .act-list .empty { border-bottom: none; }
    .act-time { font-family: monospace; font-size: 12px; color: var(--secondary-text-color);
                flex: 0 0 auto; min-width: 60px; }
    .act-entity { font-family: monospace; font-size: 12px; overflow-wrap: anywhere; }
    .act-change { color: var(--secondary-text-color); }
    /* Rows stay single-line exactly like the Analysis log (same shared
       .act-time style); long entity ids wrap inline within their span. */
    .log-list { list-style: none; margin: 0; padding: 0; font-size: 13px;
                overflow-y: auto; }
    #analysis-log { height: calc(100vh - 200px); min-height: 320px; }
    .log-list li { display: flex; gap: 6px; padding: 3px 0; align-items: baseline;
                   border-bottom: 1px solid var(--divider-color); }
    .log-list li:last-child { border-bottom: none; }
    .log-list .log-msg { flex: 1 1 auto; overflow-wrap: anywhere; }
    .log-list .log-error .log-msg { color: var(--error-color, #db4437); }
    .log-list .empty { border-bottom: none; }
    .section-head { display: flex; align-items: baseline; gap: 12px; }
    .section-head .section { margin-bottom: 0; }
    .section-head button { font-size: 12px; padding: 3px 12px; }
    .section-head input { font-size: 12px; padding: 3px 8px; width: 230px;
      margin-right: -4px; }
    #activity-col { min-width: 320px; }
    .settings-grid { display: flex; gap: 24px; align-items: flex-start;
                     flex-wrap: wrap; }
    .settings-col { flex: 1 1 340px; min-width: 300px; }
    .mute-btn { flex: 0 0 auto; margin-left: auto; padding: 0 9px; font-size: 13px;
                line-height: 1.5; opacity: .65; }
    .mute-btn:hover { opacity: 1; }
    .domain-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
                   gap: 0 12px; }
    .domain-grid .ent-row { font-size: 12px; padding: 2px 0; }
    .entity-search { width: 100%; box-sizing: border-box; padding: 7px 10px;
                     border: 1px solid var(--divider-color); border-radius: 8px;
                     background: var(--card-background-color);
                     color: var(--primary-text-color); font-size: 13px;
                     margin: 8px 0; }
    .ent-list { max-height: 340px; overflow-y: auto; border-top: 1px solid
                var(--divider-color); }
    .ent-row { display: flex; gap: 8px; align-items: center; font-size: 13px;
               padding: 3px 2px; cursor: pointer; }
    .ent-row span { font-family: monospace; overflow-wrap: anywhere; }
    .ent-row input[type="checkbox"] { flex: 0 0 auto; cursor: pointer; }
    .mini-chip { font-size: 10px; padding: 1px 6px; border-radius: 8px;
                 background: var(--divider-color); color: var(--secondary-text-color); }
    .mini-chip.muted { background: rgba(192,57,43,.14); color: #c0392b; }
    .name-input { font-size: 16px; padding: 4px 8px; width: 300px; max-width: 70%;
                  border: 1px solid var(--divider-color); border-radius: 6px;
                  background: var(--card-background-color);
                  color: var(--primary-text-color); }
    .empty { color: var(--secondary-text-color); font-size: 14px; }
    button.armed { background: #c0392b; animation: phil-pulse 1.6s ease-in-out infinite; }
    @keyframes phil-pulse { 50% { opacity: .65; } }
    .rec-card { background: var(--card-background-color); border-radius: 10px;
                padding: 12px 16px; margin-bottom: 12px;
                box-shadow: 0 1px 3px rgba(0,0,0,.12); }
    .rec-card h4 { margin: 0 0 2px; font-size: 15px; font-weight: 500; }
    .rec-heading { font-size: 12px; font-weight: 500; text-transform: uppercase;
                   letter-spacing: .05em; color: var(--secondary-text-color);
                   margin: 10px 0 4px; }
    .rec-heading .clear-all { float: right; background: none; border: none;
                   color: var(--secondary-text-color); cursor: pointer;
                   font-size: 11px; padding: 0 2px; text-transform: none;
                   letter-spacing: 0; }
    .rec-heading .clear-all:hover { color: var(--error-color); }
    .rec-list { list-style: none; margin: 0; padding: 0; font-size: 13px;
                max-height: 190px; overflow-y: auto; }
    .rec-list li { display: flex; gap: 6px; padding: 3px 0;
                   align-items: baseline; border-bottom: 1px solid var(--divider-color); }
    .rec-list li:last-child { border-bottom: none; }
    /* Overflow affordance: a fade plus "more" while rows hide below the
       fold (native scrollbars stay hidden until hover, so they cannot be
       the signal). Hidden once the list is scrolled to its end. */
    .rec-list-wrap { position: relative; }
    .rec-more { position: absolute; left: 0; right: 0; bottom: 0;
                display: flex; justify-content: center; padding: 16px 0 3px;
                font-size: 11px; color: var(--secondary-text-color);
                pointer-events: none;
                background: linear-gradient(to bottom, transparent,
                  var(--card-background-color) 65%); }
    .rec-list-wrap.at-end .rec-more { display: none; }
    .rec-hint { font-size: 12px; color: var(--secondary-text-color); }
    .rec-notes { width: 100%; box-sizing: border-box; min-height: 54px;
                 padding: 7px 10px; border: 1px solid var(--divider-color);
                 border-radius: 8px; background: var(--card-background-color);
                 color: var(--primary-text-color); font-size: 13px; margin: 4px 0;
                 font-family: inherit; }
    .automation-name { width: 100%; box-sizing: border-box; padding: 7px 10px;
                 border: 1px solid var(--divider-color); border-radius: 8px;
                 background: var(--card-background-color);
                 color: var(--primary-text-color); font-size: 13px; margin: 4px 0; }
    .proposal { border: 1px dashed var(--divider-color); border-radius: 8px;
                padding: 10px 12px; margin: 10px 0; font-size: 13px; }
    .proposal-note { margin: 6px 0; padding: 6px 8px; font-size: 12px;
                border-left: 3px solid var(--warning-color, var(--error-color));
                background: var(--secondary-background-color); border-radius: 4px; }
    .refine-row { display: flex; gap: 8px; margin-top: 8px; }
    .yaml { margin-top: 8px; font-size: 12px; }
    .yaml summary { cursor: pointer; color: var(--secondary-text-color); }
    .yaml pre { margin: 6px 0 0; padding: 8px; overflow-x: auto; font-size: 12px;
      background: var(--code-background-color, var(--secondary-background-color));
      border-radius: 6px; }
    .refine-row input { flex: 1; padding: 6px 8px; border: 1px solid var(--divider-color);
                border-radius: 6px; background: var(--card-background-color);
                color: var(--primary-text-color); font-size: 12px; min-width: 0; }
  </style>`;

class Phil9000Panel extends HTMLElement {
  constructor() {
    super();
    // Shadow DOM: the panel's styles (button, .card, .error ...) would
    // otherwise leak into the whole Home Assistant document, and HA's own
    // styles could bleed in. Custom properties still inherit through the
    // shadow boundary, so HA themes keep working.
    this.shadow = this.attachShadow({ mode: "open" });
    this._initialized = false;
  }

  set hass(hass) {
    this._hass = hass;
    if (this._initialized) return;
    this._initialized = true;
    this._behaviours = null;
    this._nativeAutomations = null;
    this._meta = { path: "", observed_entities: [] };
    // The banner error. Rule: an OPERATION clears it when it starts; a data
    // refresh never does. _refresh() runs after a failed command, so clearing
    // there wiped the message before it rendered and every refusal looked like
    // "nothing happened" (the flash-and-nothing bug).
    this._error = null;
    this._busy = false;
    this._llmAvailable = false; // authoring switch, from the behaviours payload
    this._windowDays = 7; // audit window, for the "seen N times" line
    this._authoringId = null; // candidate id whose draft is being authored now
    this._renaming = null; // behaviour_id while its name input is open
    this._activity = [];
    this._activityFilter = ""; // live filter over the loaded feed rows
    this._activityHint = "";
    this._paused = false; // live rows buffer while the user inspects the feed
    this._pending = [];
    this._analysing = false;
    this._analysisNote = null;
    this._noteKind = "note"; // banner class for the note: "note" or "warn"
    this._analysisLog = null; // entries from phil9000/analysis_log (newest first)
    this._monitoring = null;
    this._entityFilter = "";
    // Recording (teach-by-demonstration): session snapshot, in-flight LLM
    // proposal flag, and the text the user has typed into the notes/refine
    // boxes but not yet sent (so live pushes don't wipe it).
    this._recording = null;
    this._proposing = false;
    this._notesDraft = null;
    // Per-candidate notes typed before Propose, keyed by behaviour id, kept out
    // of the DOM so live pushes don't wipe them mid-edit (the learned
    // counterpart of _notesDraft; saved via phil9000/set_notes on blur).
    this._learnedNotesDrafts = {};
    // The Create-automation name the user typed (proposal or direct card);
    // kept out of the DOM so live pushes don't wipe it mid-edit.
    this._nameDraft = null;
    this._refineDraft = "";
    // The refine box is revealed by pressing Refine — for the pending
    // proposal in the recording card and for already-created recorded
    // automations in the list (per-card drafts, so live re-renders never
    // wipe typed text).
    this._refineOpen = false;
    this._refiningId = null;
    this._behRefineDrafts = {};
    this._refinedNote = null;
    // Interface split: "record" (teach by demonstration), "learn" (nightly
    // analysis proposals) and "settings" (what to observe, analysis log) —
    // automations of each kind are managed in their own tab, confirmed or
    // not.
    this._tab = "record";
    // Confirmed behaviours execute service calls, so amending them (and
    // subscriptions/analysis) is admin-only on the backend; reflect that.
    this._readOnly = hass.user && hass.user.is_admin === false;

    this.shadow.innerHTML = `${STYLE}<header><h1>PHIL9000</h1>
      <div class="tabs">
        <button class="tab active" data-act="tab-record">Record</button>
        <button class="tab" data-act="tab-learn">Learn</button>
        <button class="tab" data-act="tab-live">Live</button>
        <button class="tab" data-act="tab-settings">Settings</button>
      </div></header>
      <p class="meta"></p><div id="banner"></div>
      <div id="tab-record" class="tab-page">        <div class="row">
          <button data-act="record-arm" data-mode="trigger" ${this._readOnly ? "disabled" : ""}
            title="Capture the state changes that should trigger the automation">● Record trigger</button>
          <button data-act="record-arm" data-mode="action" ${this._readOnly ? "disabled" : ""}
            title="Capture the changes the automation should replay">● Record action</button>
        </div>
        <div id="recording"></div>
        <h2 class="section">Proposed automations</h2><div id="body-record-proposed"><p class="empty">Nothing proposed yet — record a demonstration and press ✨ Propose.</p></div>
        <h2 class="section">Recorded automations</h2><div id="body-record"><p class="empty">Loading…</p></div>
      </div>
      <div id="tab-learn" class="tab-page" hidden>
        <div class="row"><button data-act="analyse" ${this._analysing || this._readOnly ? "disabled" : ""}>Analyse now</button></div>
        <h2 class="section">Learned activities</h2><div id="body-learn-activities"><p class="empty">Loading…</p></div>
        <h2 class="section">Proposed automations</h2><div id="body-learn-proposed"><p class="empty">No automations proposed yet — press ✨ Propose on a learned activity above.</p></div>
        <h2 class="section">Learned automations</h2><div id="body-learn-created"><p class="empty">No learned automations yet — Create one from a proposed pattern.</p></div>
        <h2 class="section">Dismissed automations</h2><div id="body-learn-dismissed"><p class="empty">No dismissed patterns — anything you dismiss lands here so the nightly never re-proposes it.</p></div>
      </div>
      <div id="tab-live" class="tab-page" hidden>
        <div class="section-head"><h2 class="section">Live activity</h2>
          <input class="activity-search" type="search" placeholder="Filter — entity or state…" />
          <button class="secondary" data-act="pause">Pause</button></div>
        <div id="activity"><div class="card"><ul class="act-list">
          <li class="empty">Loading…</li>
        </ul></div></div>
      </div>
      <div id="tab-settings" class="tab-page" hidden>
        <p class="meta" id="observe-note"></p>
        <div class="settings-grid">
          <div class="settings-col">
            <h2 class="section">Domains</h2>
            <div class="card"><div class="domain-grid" id="domain-list">
              <p class="empty">Loading…</p>
            </div></div>
            <h2 class="section">Entities</h2>
            <div class="card">
              <input class="entity-search" placeholder="Search — tick to observe, untick to mute…" />
              <div class="ent-list" id="entity-list"><p class="empty">Loading…</p></div>
            </div>
          </div>
          <div class="settings-col">
            <h2 class="section">Analysis log</h2>
            <div class="card"><ul class="log-list" id="analysis-log">
              <li class="empty">Loading…</li>
            </ul></div>
          </div>
        </div>
      </div>`;
    this.shadow.addEventListener("click", (ev) => this._onClick(ev));
    // scroll does not bubble; capture it so the recording lists can toggle
    // their "more below" hint as the user reaches the end.
    this.shadow.addEventListener(
      "scroll",
      (ev) => {
        if (ev.target && ev.target.classList && ev.target.classList.contains("rec-list"))
          this._markMore(ev.target);
      },
      true,
    );
    this.shadow.addEventListener("input", (ev) => {
      if (ev.target.classList.contains("entity-search")) {
        this._entityFilter = ev.target.value.trim().toLowerCase();
        this._renderEntityList();
      }
      if (ev.target.classList.contains("activity-search")) {
        this._activityFilter = ev.target.value.trim().toLowerCase();
        this._renderActivity();
      }
      if (ev.target.id === "rec-notes") this._notesDraft = ev.target.value;
      if (ev.target.classList.contains("learned-notes"))
        this._learnedNotesDrafts[ev.target.dataset.id] = ev.target.value;
      if (ev.target.classList.contains("automation-name")) this._nameDraft = ev.target.value;
      if (ev.target.classList.contains("refine-input")) this._refineDraft = ev.target.value;
      if (ev.target.classList.contains("beh-refine-input") && this._refiningId)
        this._behRefineDrafts[this._refiningId] = ev.target.value;
    });
    // Notes are saved as you go: clicking/tabbing out of the textarea
    // commits them (blur does not bubble; focusout does — the shadow tree
    // listens on itself). The flush must NOT run synchronously while the
    // focus target is still inside the card: the server push that follows
    // would rebuild the recording card between mousedown and mouseup and
    // swallow the click (live report: Propose did nothing). When focus
    // leaves the page entirely there is no click to protect, so flush now;
    // otherwise defer past the click. The old "Save notes" button became
    // redundant.
    this.shadow.addEventListener("focusout", (ev) => {
      const isRec = ev.target.id === "rec-notes";
      const isLearned =
        ev.target.classList && ev.target.classList.contains("learned-notes");
      if (!isRec && !isLearned) return;
      const id = ev.target.dataset ? ev.target.dataset.id : null;
      const flush = () => (isRec ? this._flushNotes() : this._flushLearnedNotes(id));
      // Live bug: typing notes then clicking Propose did nothing the first
      // time. focusout fires on the button's mousedown; the flush's server
      // push rebuilt the card before mouseup, so no click event ever fired.
      // Focus landing on any control means a click may be in flight — skip
      // this flush. Controls that need the notes (Propose/Refine) flush them
      // themselves before sending; the draft survives re-renders regardless.
      if (ev.relatedTarget && ev.relatedTarget.closest && ev.relatedTarget.closest("button, a"))
        return;
      if (ev.relatedTarget === null) flush();
      else setTimeout(flush, 0);
    });
    this.shadow.addEventListener("change", (ev) => {
      const box = ev.target.closest("input[data-act='set-observed']");
      if (box) {
        this._setObserved(box.dataset.entity, box.checked);
        return;
      }
      if (ev.target.closest("input[data-act='set-domain']")) this._setDomains();
    });
    this.shadow.addEventListener("keydown", (ev) => {
      if (ev.target.classList.contains("name-input")) {
        if (ev.key === "Enter") ev.target.closest(".card").querySelector('[data-act="save-name"]').click();
        if (ev.key === "Escape") {
          this._renaming = null;
          this._render();
        }
      }
      if (ev.target.classList.contains("refine-input") && ev.key === "Enter") {
        const btn = this.shadow.querySelector('[data-act="rec-refine"]');
        if (btn && !btn.disabled) btn.click();
      }
      if (ev.target.classList.contains("beh-refine-input")) {
        const btn = ev.target.closest(".card").querySelector('[data-act="beh-refine-send"]');
        if (ev.key === "Enter" && btn && !btn.disabled) btn.click();
        if (ev.key === "Escape") {
          this._refiningId = null;
          this._render();
        }
      }
    });

    // HA's frontend keeps one websocket connection, so subscriptions made
    // here must be dropped when the panel unmounts — otherwise every visit
    // to the panel adds another set of live callbacks that never stop firing.
    this._unsubscribes = [];
    const track = (promise) => {
      promise.catch(() => {}); // a failed subscribe must not leak as unhandled
      this._unsubscribes.push(promise);
    };
    track(
      hass.connection.subscribeMessage(
        (row) => {
          if (this._paused) {
            this._pending.unshift(row);
            this._pending = this._pending.slice(0, FEED_MAX);
            this._updatePauseBtn();
            return;
          }
          this._activity.unshift(row);
          this._activity = this._activity.slice(0, FEED_MAX);
          this._activityHint = "";
          this._renderActivity();
        },
        { type: "phil9000/subscribe_activity" },
      ),
    );
    track(
      hass.connection.subscribeMessage(
        (entry) => {
          this._analysisLog = [entry, ...(this._analysisLog || [])].slice(0, 50);
          // Every entry carries the post-event run state, so a run started
          // elsewhere (service, nightly, another tab) disables the button and
          // shows the running status here too.
          this._analysing = !!entry.running;
          this._renderAnalysisLog();
          this._renderBanner();
          this._updateAnalyseBtn();
        },
        { type: "phil9000/subscribe_analysis_log" },
      ),
    );
    track(
      hass.connection.subscribeMessage(
        (session) => {
          // One full recording snapshot per change (mode, capture, removal,
          // notes, proposal) — also delivered when another panel acts.
          this._recording = session;
          this._renderRecording();
          this._renderActivity();
        },
        { type: "phil9000/subscribe_recording" },
      ),
    );
    this._refresh();
    this._reloadActivity();
    this._loadAnalysisLog();
    this._loadMonitoring();
    this._loadRecording();
  }

  disconnectedCallback() {
    // Notes typed but never focused-out are still the user's intent: flush
    // best-effort — the shared websocket usually outlives panel navigation
    // (a browser reload drops it, as everything ephemeral does).
    this._flushNotes();
    (this._unsubscribes || []).forEach((promise) => {
      promise.then((unsub) => unsub && unsub()).catch(() => {});
    });
    this._unsubscribes = [];
  }

  async _reloadActivity(replace) {
    let fetched = [];
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "phil9000/activity",
      });
      fetched = result.items || [];
      this._activityHint = result.hint || "";
    } catch (err) {
      this._activityHint = err.message || String(err);
    }
    if (replace) {
      // The observed set just changed (domains/entities): show exactly the
      // new window, dropping rows for entities no longer observed. Live
      // rows arrive via the subscription as before.
      this._activity = fetched.slice(0, FEED_MAX);
      this._pending = [];
      this._updatePauseBtn();
      this._renderActivity();
      return;
    }
    // Rows pushed live since subscribing may not be committed to the
    // recorder yet (it writes asynchronously): merge them in instead of
    // overwriting, deduped on (at, entity), newest first, capped.
    const seen = new Set(fetched.map((r) => `${r.at}|${r.entity_id}`));
    const liveOnly = (this._activity || []).filter(
      (r) => !seen.has(`${r.at}|${r.entity_id}`),
    );
    this._activity = [...fetched, ...liveOnly]
      .sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0))
      .slice(0, FEED_MAX);
    this._renderActivity();
  }

  _renderActivity() {
    const el = this.shadow.querySelector("#activity");
    if (!el) return;
    const q = this._activityFilter;
    // Each whitespace-separated term must appear in the entity ID or either
    // state — so "appletv playing" finds apple_tv rows that changed to/from
    // playing, and a lone "appletv" behaves as a plain entity filter.
    const rows = q
      ? this._activity.filter((r) =>
          q.split(/\s+/).every((t) =>
            [r.entity_id, r.old_state ?? "", r.new_state ?? ""]
              .join(" ")
              .toLowerCase()
              .includes(t),
          ),
        )
      : this._activity;
    if (rows.length === 0) {
      // The card frame is always present — an empty feed should look like
      // a card with a hint in it, not a collapsed hole in the layout.
      const message = q
        ? `No events for “${esc(q)}” in the last ${this._activity.length} feed rows.`
        : this._activityHint ||
          "No state changes observed yet. Trigger a sensor (or use Developer Tools → " +
            "Set State) and it should appear here within a second.";
      el.innerHTML = `<div class="card"><ul class="act-list">
        <li class="empty">${esc(message)}</li></ul></div>`;
      return;
    }
    // Rows the recording captured used to be marked (● trigger, ⚡ action)
    // here, but the feed and the recording card live on different tabs now:
    // the working capture list in the Record tab is the authoritative view.
    el.innerHTML = `<div class="card"><ul class="act-list">${rows
      .map(
        (row) => `<li>
          <span class="act-time">${esc(formatClock(row.at))}</span>
          <span class="act-entity">${esc(row.entity_id)}</span>
          <span class="act-change">${
            row.event
              ? `🔘 fired <b>${esc(row.new_state)}</b>`
              : `${esc(row.old_state ?? "—")} → <b>${esc(row.new_state)}</b>`
          }</span>
          <button class="secondary mute-btn" data-act="mute" data-entity="${esc(row.entity_id)}"
            ${this._readOnly ? "disabled" : ""}
            title="Mute ${esc(row.entity_id)} — stop observing it (revert in the Entities panel)">⊘</button>
        </li>`,
      )
      .join("")}</ul></div>`;
  }

  async _loadAnalysisLog() {
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "phil9000/analysis_log",
      });
      this._analysisLog = result.entries || [];
      // A run already in flight (service/nightly/another tab) shows its
      // status from the moment the panel opens.
      this._analysing = !!result.running;
    } catch (err) {
      this._analysisLog = [];
    }
    this._renderAnalysisLog();
    this._renderBanner();
    this._updateAnalyseBtn();
  }

  _renderAnalysisLog() {
    const el = this.shadow.querySelector("#analysis-log");
    if (!el) return;
    const entries = this._analysisLog || [];
    if (entries.length === 0) {
      el.innerHTML =
        `<li class="empty">No analysis runs yet — press “Analyse now” above, ` +
        `or wait for the nightly run.</li>`;
      return;
    }
    el.innerHTML = entries
      .map(
        (e) => `<li class="log-${e.level === "error" ? "error" : "info"}">
          <span class="act-time">${esc(formatClock(e.at))}</span>
          <span class="log-msg">${esc(e.message)}</span>
        </li>`,
      )
      .join("");
  }

  _togglePause() {
    this._paused = !this._paused;
    if (!this._paused && this._pending.length) {
      this._activity = [...this._pending, ...this._activity].slice(0, FEED_MAX);
      this._pending = [];
      this._renderActivity();
    }
    this._updatePauseBtn();
  }

  _updatePauseBtn() {
    const btn = this.shadow.querySelector('[data-act="pause"]');
    if (!btn) return;
    btn.textContent = this._paused
      ? `Resume${this._pending.length ? ` (${this._pending.length})` : ""}`
      : "Pause";
  }

  // -- recording (teach a rule by demonstration) -------------------------

  async _loadRecording() {
    try {
      this._recording = await this._hass.connection.sendMessagePromise({
        type: "phil9000/record_status",
      });
    } catch (err) {
      /* keep whatever snapshot we have */
    }
    this._renderRecording();
  }

  async _recordSend(payload) {
    this._busy = true;
    this._renderBanner();
    this._renderRecording();
    try {
      const result = await this._hass.connection.sendMessagePromise(payload);
      if (result && Array.isArray(result.triggers)) this._recording = result;
      this._error = null;
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._busy = false;
    this._renderBanner();
    this._renderRecording();
  }

  _recordArm(mode) {
    const current = this._recording ? this._recording.mode : null;
    // Pressing the armed button stops it; pressing the other one switches
    // the capture straight to that mode (same demonstration, rows kept).
    return this._recordSend({
      type: "phil9000/record_mode",
      mode: current === mode ? "off" : mode,
    });
  }

  _flushNotes() {
    // Persist the notes textarea if it differs from the server snapshot.
    // Fired on focus-out, before Propose/Refine (the server reads notes off
    // the session, not the message) and on panel unload; idempotent.
    if (!this._hass || !this._hass.connection || this._readOnly) return Promise.resolve();
    const el = this.shadow.querySelector("#rec-notes");
    const text = el ? el.value : this._notesDraft;
    if (text === null || text === undefined) return Promise.resolve();
    const saved = (this._recording && this._recording.notes) || "";
    if (text.trim() === saved) return Promise.resolve();
    this._notesDraft = null;
    return this._hass.connection
      .sendMessagePromise({ type: "phil9000/record_notes", notes: text })
      .then((result) => {
        // Only accept a full snapshot: a partial response must not wipe the
        // llm_available flag the card's flow decision depends on.
        if (result && typeof result.llm_available === "boolean") this._recording = result;
      })
      .catch(() => {
        /* next flush or Save-on-blur will retry; nothing catastrophic */
      });
  }

  _flushLearnedNotes(id) {
    // Persist a learned pattern's notes if they differ from the saved row — the
    // learned counterpart of _flushNotes. Fired on focus-out and before Propose
    // (the author reads notes off the stored row, not the message); idempotent.
    if (!id || !this._hass || !this._hass.connection || this._readOnly)
      return Promise.resolve();
    let el = null;
    for (const node of this.shadow.querySelectorAll(".learned-notes"))
      if (node.dataset.id === id) {
        el = node;
        break;
      }
    const text = el ? el.value : this._learnedNotesDrafts[id];
    if (text === null || text === undefined) return Promise.resolve();
    const row = (this._behaviours || []).find((b) => b.id === id);
    const saved = (row && row.notes) || "";
    if (text.trim() === saved) return Promise.resolve();
    delete this._learnedNotesDrafts[id];
    return this._hass.connection
      .sendMessagePromise({ type: "phil9000/set_notes", behaviour_id: id, notes: text })
      .then(() => {
        // Reflect the save locally so a re-render keeps it without refetching.
        if (row) row.notes = text.trim();
      })
      .catch(() => {
        /* next flush or blur will retry; nothing catastrophic */
      });
  }

  async _recordPropose(message) {
    this._proposing = true;
    this._error = null;
    this._renderRecording();
    try {
      // Belt on top of the focus-out autosave: never let typed-but-unfocused
      // notes be silently ignored by the model.
      await this._flushNotes();
      await this._hass.connection.sendMessagePromise(
        message
          ? { type: "phil9000/record_refine", message }
          : { type: "phil9000/record_propose" },
      );
      if (message) this._refineDraft = "";
      else this._nameDraft = null; // a fresh proposal brings its own name
      // The box served its turn: a fresh proposal or an applied refinement
      // both collapse it (on failure it stays open for rewording).
      this._refineOpen = false;
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._proposing = false;
    await this._loadRecording();
    // The pending proposal is deliberately kept out of the Recorded
    // automations list (it is not created until Confirm) — but a refresh is
    // still needed: confirm/discard later mutate the behaviour list.
    await this._refresh();
    this._renderBanner();
  }

  async _authorLearned(id, mode) {
    // Draft (or re-draft) a learned candidate through the shared authoring
    // switch — the learned counterpart of the recorded "✨ Propose automation":
    // "llm" asks the model, "deterministic" compiles from the pattern. Either
    // way the card then previews exactly what Create will write; nothing
    // lands in Home Assistant until Create.
    this._authoringId = id;
    this._error = null;
    this._render();
    try {
      // Belt on top of the focus-out autosave: never let typed-but-unfocused
      // notes be silently ignored by the model (parity with _recordPropose).
      await this._flushLearnedNotes(id);
      await this._hass.connection.sendMessagePromise({
        type: "phil9000/learned_author",
        behaviour_id: id,
        ...(mode ? { mode } : {}),
      });
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._authoringId = null;
    await this._refresh();
  }

  async _recordSave(direct) {
    // With the proposal: confirm it. Without an LLM route (simplified
    // card): direct builds the behaviour mechanically from the recording.
    this._busy = true;
    this._error = null;
    this._renderBanner();
    this._renderRecording();
    try {
      const nameEl = this.shadow.querySelector(".automation-name");
      const typed = nameEl ? nameEl.value.trim() : "";
      const message = { type: "phil9000/record_save", direct };
      if (typed) message.name = typed;
      const res = await this._hass.connection.sendMessagePromise(message);
      this._recording = await this._hass.connection.sendMessagePromise({
        type: "phil9000/record_status",
      });
      this._notesDraft = null;
      this._nameDraft = null;
      this._refineDraft = "";
      this._noteKind = "note";
      // Create is done: the behaviour is CONFIRMED — no further confirm; the
      // fresh list fetch below is what makes it appear in Recorded
      // automations immediately (there is no live behaviours subscription,
      // so re-rendering alone would keep showing the stale list and the new
      // automation seemed lost).
      this._analysisNote = `Automation created in Home Assistant (${res.behaviour_id}) — it appears in Recorded automations below; “Open” edits it there.`;
      await this._refresh();
      // The decision UI is spent: proposal box and card boxes reset.
      this._refineOpen = false;
      this._refiningId = null;
      this._refinedNote = null;
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._busy = false;
    this._render();
  }

  async _refineBehaviour(id) {
    // Apply typed wording to a created recorded automation: one LLM turn;
    // the revised definition lands on the automation in place.
    const input = this.shadow.querySelector("input.beh-refine-input");
    const message = (input ? input.value : "").trim();
    if (!message) return undefined;
    this._busy = true;
    this._error = null;
    this._refinedNote = null;
    this._renderBanner();
    try {
      await this._hass.connection.sendMessagePromise({
        type: "phil9000/refine_behaviour",
        behaviour_id: id,
        message,
      });
      delete this._behRefineDrafts[id];
      this._refiningId = null;
      // The revision is staged on the recording card, not applied: the
      // automation keeps running its current definition until Create.
      // (Refactor 1.8: refine is native-only, so the reply is always the
      // summary-lines array — the legacy reply-string branch is gone.)
      this._refinedNote = {
        id,
        text: "Revised — not applied yet. Press Create automation in the recording card above to apply it.",
      };
      await this._loadRecording();
      await this._refresh();
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._busy = false;
    this._render();
  }

  _recordClear() {
    this._notesDraft = null;
    this._nameDraft = null;
    this._refineDraft = "";
    this._refineOpen = false;
    this._refinedNote = null;
    return this._recordSend({ type: "phil9000/record_clear" });
  }

  _renderRecording() {
    const el = this.shadow.querySelector("#recording");
    if (!el) return;
    const s = this._recording;
    // Record's counterpart to Learn's "Learned activities": what has been
    // demonstrated but not yet proposed. The heading lives here (not in the
    // tab markup) so a parked revision — which holds no captures at all —
    // correctly shows no section, and the empty session says so instead of
    // vanishing.
    const activities = `<h2 class="section">Recorded activities</h2>`;
    const mode = s ? s.mode : null;
    this.shadow.querySelectorAll("[data-act='record-arm']").forEach((btn) => {
      if (btn.dataset.mode === "off") return;
      // Only the ARMED button reads "Stop recording"; the other keeps its
      // label and clicking it switches the capture straight to that mode.
      const armed = !!mode && btn.dataset.mode === mode;
      btn.classList.toggle("armed", armed);
      btn.title = armed
        ? "Stop capturing — captured rows and notes stay"
        : btn.dataset.mode === "trigger"
          ? "Capture the state changes that should trigger the automation"
          : "Capture the changes the automation should replay — switches capture from triggers to actions";
      btn.textContent = armed
        ? "⏹ Stop recording"
        : btn.dataset.mode === "trigger"
          ? "● Record trigger"
          : "● Record action";
    });
    const empty =
      !s ||
      (!mode &&
        !(s.triggers || []).length &&
        !(s.actions || []).length &&
        !s.notes &&
        !s.proposal);
    if (empty) {
      el.innerHTML = `${activities}<p class="empty">Nothing recorded yet — press ● Record trigger, go and do the thing, then press ✨ Propose.</p>`;
      const propEl = this.shadow.querySelector("#body-record-proposed");
      if (propEl)
        propEl.innerHTML = `<p class="empty">Nothing proposed yet — record a demonstration and press ✨ Propose.</p>`;
      return;
    }
    const locked = this._readOnly || this._busy;
    const itemRow = (i, kind) => `<li>
      <span class="act-time">${esc(formatClock(i.at))}</span>
      <span class="act-entity">${esc(i.entity_id)}</span>
      <span class="act-change">${esc(i.from_state ?? "—")} → <b>${esc(i.to_state)}</b></span>
      <button class="danger mute-btn" data-act="rec-remove" data-kind="${kind}"
        data-item="${esc(i.item_id)}" ${locked ? "disabled" : ""}
        title="Remove this recorded ${kind} — it will not be part of the automation">×</button>
    </li>`;
    const list = (items, kind) =>
      (items || []).length
        ? `<div class="rec-list-wrap"><ul class="rec-list">${items
            .map((i) => itemRow(i, kind))
            .join("")}</ul><div class="rec-more">⌄ more</div></div>`
        : `<div class="rec-hint">nothing captured yet</div>`;
    const heading = (label, items, kind) => {
      const n = (items || []).length;
      return `<div class="rec-heading">${label}${n ? ` · ${n}` : ""}${
        (items || []).length && !this._readOnly
          ? `<button class="clear-all" data-act="rec-clear-kind" data-kind="${kind}"
               ${this._busy ? "disabled" : ""}
               title="Remove every recorded ${kind}">clear all</button>`
          : ""
      }</div>`;
    };
    const simple = !(s && s.llm_available);
    // A parked revision edits a LIVE automation: there is no teaching going
    // on, so no capture lists and no notes box — only the proposal and its
    // decision row. Those lists carry meaning while demonstrating (armed,
    // or captures on the session).
    const revising = !!(s && s.proposal_revises);
    const notes = this._notesDraft !== null ? this._notesDraft : s.notes || "";
    const busy = locked || this._proposing;
    // Two homes for parity with Learn: the capture card (what you taught) and
    // the Proposed section (what ✨ produced, awaiting Create). A parked
    // revision has no capture — its proposal is the whole story.
    let cap = "";
    let prop = "";
    if (!revising) {
      cap = `<div class="rec-card">`;
      if (mode === "trigger")
        cap += `<div class="running">Recording triggers — go and do the thing that should set the automation off.</div>`;
      if (mode === "action")
        cap += `<div class="running">Recording actions — now change what the automation should replay later; press the button again to stop.</div>`;
      cap += `${heading("Recorded triggers", s.triggers, "trigger")}${list(s.triggers, "trigger")}`;
      cap += `${heading("Recorded actions", s.actions, "action")}${list(s.actions, "action")}`;
      // An LLM route (configured agent or agent integration) enables the full
      // propose/refine flow; without one the card simplifies: no notes, no
      // proposal — Create automation builds exactly what was demonstrated.
      if (!simple)
        cap += `<div class="rec-heading">${NOTES_HEADING}</div>
      <textarea id="rec-notes" class="rec-notes" ${locked ? "disabled" : ""}
        placeholder="${NOTES_PLACEHOLDER}">${esc(notes)}</textarea>
      <div class="rec-hint">The automation is written from what you recorded, copied exactly —
      your notes only ADD when-conditions and extra actions. If you want a thing to happen,
      make that thing happen during the recording. Anything else can be asked for with
      Refine after Create.</div>`;
      else
        cap += `<div class="rec-hint">No LLM agent configured — Create automation builds what you demonstrated, exactly as shown. Add an agent in PHIL9000's settings for generalised, refined proposals.</div>`;
      if (simple) {
        cap += `<div class="rec-heading">Name (optional)</div>
        <input class="automation-name" value="${esc(this._nameDraft ?? "")}" ${busy ? "disabled" : ""}
          maxlength="120" placeholder="e.g. TV paused → big light on — blank names it from what you recorded" />`;
        cap += `<div class="row">
        <button data-act="rec-save-direct" ${busy ? "disabled" : ""}
          title="Create the behaviour exactly as demonstrated (no LLM configured)">✔ Create automation</button>
        <button class="danger" data-act="rec-clear" ${busy ? "disabled" : ""}>Discard</button>
      </div>`;
      } else if (s.proposal) {
        // A proposal is already staged below; the capture offers a fresh pass.
        cap += `<div class="row">
        <button data-act="rec-propose" ${busy ? "disabled" : ""}
          title="Draft the automation again with the model">✨ Propose again</button>
      </div>`;
      } else {
        cap += `<div class="row">
        <button data-act="rec-propose" ${busy ? "disabled" : ""}
          title="Generalise the demonstration into a full automation with the LLM">✨ Propose automation</button>
        <button class="danger" data-act="rec-clear" ${busy ? "disabled" : ""}>Discard</button>
      </div>`;
      }
      if (this._proposing && !revising)
        cap += `<div class="running">Asking the model — this can take a minute; progress appears in the Analysis log.</div>`;
      cap += `</div>`;
    }
    // The Proposed section: the staged proposal, its preview, and the decision
    // row (Create lands it, Refine rewrites it, Discard drops it).
    if (s.proposal && !simple) {
      prop = this._proposalCard(s.proposal, s.proposal_revises || null);
      prop += `<div class="row">
        <button data-act="rec-save" ${busy ? "disabled" : ""}
          title="Confirm the proposal: detected and executed from now on">✔ Create automation</button>
        <button data-act="rec-refine-open" ${busy ? "disabled" : ""}
          title="Show the box to rewrite the proposal with the model">Refine</button>
        <button class="danger" data-act="rec-clear" ${busy ? "disabled" : ""}>Discard</button>
      </div>`;
      if (this._proposing)
        prop += `<div class="running">Asking the model — this can take a minute; progress appears in the Analysis log.</div>`;
    }
    // A parked revision renders no capture card, so no section either.
    el.innerHTML = cap ? `${activities}${cap}` : "";
    const propEl = this.shadow.querySelector("#body-record-proposed");
    if (propEl)
      propEl.innerHTML = prop || `<p class="empty">Nothing proposed yet — record a demonstration and press ✨ Propose.</p>`;
    // Overflow hints once the DOM exists (sync, before paint).
    el.querySelectorAll(".rec-list").forEach((ul) => this._markMore(ul));
  }

  _markMore(ul) {
    // Hide the fade/"more" hint when the list is not scrolled away from its
    // end (a list that fits is "at end" too, so the hint stays hidden).
    const wrap = ul.parentElement;
    if (!wrap || !wrap.classList.contains("rec-list-wrap")) return;
    const atEnd = ul.scrollHeight - ul.scrollTop - ul.clientHeight < 6;
    wrap.classList.toggle("at-end", atEnd);
  }


  _draftView(lines, notes, yamlText) {
    // One draft renderer for every proposal source (D14): the recorded
    // staged proposal and a learned candidate's stored draft show the same
    // "what it would do" lines plus the exact YAML Home Assistant will run.
    let html = (lines || [])
      .map((line) => `<div class="draft-line">${esc(line)}</div>`)
      .join("");
    for (const note of notes || []) html += `<div class="lines">${esc(note)}</div>`;
    if (yamlText)
      html += `<details class="yaml">
        <summary>YAML Home Assistant will run</summary>
        <pre>${esc(yamlText)}</pre>
      </details>`;
    return html;
  }

  _proposalCard(p, revises) {
    const busy = this._readOnly || this._busy || this._proposing;
    const refineRow = this._refineOpen
      ? `<div class="refine-row">
          <input class="refine-input" value="${esc(this._refineDraft)}" ${busy ? "disabled" : ""}
            placeholder="tell me what to change — e.g. only weekdays, add 5 minutes…" />
          <button data-act="rec-refine" ${busy ? "disabled" : ""}
            title="Send the change request to the model">Send</button>
        </div>`
      : "";
    if (p.native) {
      // The native proposal: deterministic summary lines (not the model's
      // prose) plus the exact YAML Create hands to Home Assistant.
      return `<div class="proposal">
        ${
          revises
            ? `<div class="rec-hint">Revises the live automation “${esc(revises)}” — it keeps running unchanged until you press Create automation.</div>`
            : ""
        }
        <div class="rec-heading">Proposed automation</div>
        <input class="automation-name" value="${esc(this._nameDraft ?? p.name ?? "")}"
          ${busy ? "disabled" : ""} maxlength="120" placeholder="Name for this automation"
          title="Rename it here — Create applies this name in Home Assistant" />
        ${p.description ? `<div class="lines">${esc(p.description)}</div>` : ""}
        ${
          p.note
            ? `<div class="proposal-note">⚠ ${esc(p.note)}</div>`
            : ""
        }
        ${this._draftView(p.summary, [], p.yaml)}
        ${refineRow}
      </div>`;
    }
    const steps = (p.steps || [])
      .map(
        (s, i) =>
          `${i ? " → " : ""}${esc(s.entity_id)} = ${stateLabel(s.to_state)}` +
          (i ? ` (≤${Math.round((s.max_gap_seconds || 300) / 60)}m)` : ""),
      )
      .join("");
    const actions = p.actions || [];
    const window =
      p.time_start && p.time_end ? `${p.time_start}–${p.time_end} UTC` : "any time";
    return `<div class="proposal">
      ${revises
        ? `<div class="rec-hint">Revises the live automation “${esc(revises)}” — it keeps running unchanged until you press Create automation.</div>`
        : ""}
      <div class="rec-heading">Proposed automation</div>
      <h4>${esc(p.name)}</h4>
      ${p.description ? `<div class="lines">${esc(p.description)}</div>` : ""}
      <div class="steps">${steps}</div>
      <div class="lines">${weekdaySummary(p.weekdays)} · ${window} ·
        cooldown ${Math.round((p.cooldown_seconds || 3600) / 60)} min</div>
      ${actions.length ? `<ul class="actions-list">${actions.map((a) => `<li>${actionLabel(a)}</li>`).join("")}</ul>` : `<div class="lines">no actions proposed</div>`}
      ${p.reply ? `<div class="lines">“${esc(p.reply)}”</div>` : ""}
      ${refineRow}
    </div>`;
  }

  _nativeCard(r) {
    // A created native automation: Home Assistant runs it. This card is the
    // shortcut — live state, the HA editor, Refine (stages a revision here)
    // and Delete (removes it there and the registry row here).
    const locked = this._busy || this._readOnly;
    const badge = r.missing
      ? `<span class="pill missing">missing in HA</span>`
      : r.enabled
        ? `<span class="pill confirmed">on</span>`
        : `<span class="pill dismissed">off</span>`;
    const hits = r.hits || 0;
    const hitLine =
      hits === 0
        ? "has not fired yet"
        : `${hits === 1 ? "fired once" : `fired ${hits} times`}${
            r.last_fired ? ` · last fired ${esc(formatWhen(r.last_fired))}` : ""
          }`;
    const origin =
      r.source === "learned"
        ? ` · from a learned pattern${r.origin ? ` · seen ${r.origin} times before creating` : ""}`
        : "";
    const parts = [
      `<div class="card">`,
      `<h3>${esc(r.name)}${badge}</h3>`,
      `<div class="id">${esc(r.id)} · runs in Home Assistant${origin}</div>`,
      r.description ? `<div class="lines">${esc(r.description)}</div>` : "",
      `<div class="lines">${hitLine}</div>`,
    ];
    // E6: the nightly flagged that this learned automation has fired on far
    // fewer chains than the history supports — a nudge to Refine, never an
    // automatic change (Home Assistant still owns the automation).
    if (r.feedback) parts.push(`<div class="warn lines">${esc(r.feedback)}</div>`);
    if (r.missing)
      parts.push(
        `<div class="warn lines">Home Assistant no longer has this automation — deleted or renamed there. Delete forgets the stale row here too.</div>`,
      );
    if (this._refiningId === r.id) {
      const draft = this._behRefineDrafts[r.id] ?? "";
      parts.push(`<div class="refine-row">
        <input class="beh-refine-input" value="${esc(draft)}" ${locked ? "disabled" : ""}
          placeholder="tell me what to change — e.g. only weekdays, also dim the lamp…" />
        <button data-act="beh-refine-send" data-id="${esc(r.id)}" ${locked ? "disabled" : ""}
          title="Send the change request to the model">Send</button>
      </div>`);
    }
    if (this._refinedNote && this._refinedNote.id === r.id)
      parts.push(`<div class="lines">“${esc(this._refinedNote.text)}”</div>`);
    const toggle =
      r.in_ha && !r.missing && r.enabled !== null
        ? `<button class="secondary" data-act="native-toggle" data-id="${esc(r.id)}" ${locked ? "disabled" : ""}
            title="${
              r.enabled
                ? "Pause this automation — Home Assistant stops running it until you enable it again"
                : "Resume this automation — Home Assistant will run it again"
            }">${r.enabled ? "Disable" : "Enable"}</button>`
        : "";
    parts.push(`<div class="row">
      <button class="secondary" data-act="beh-refine" data-id="${esc(r.id)}" ${locked ? "disabled" : ""}
        title="Rewrite the automation with the model — Create applies it">Refine</button>
      ${toggle}
      <a class="secondary" href="/config/automation/edit/${encodeURIComponent(r.id)}"
        target="_blank" rel="noopener" title="Open this automation in Home Assistant">Open</a>
      <button class="danger" data-act="native-delete" data-id="${esc(r.id)}" ${locked ? "disabled" : ""}
        title="Delete the automation in Home Assistant and forget it here">Delete</button>
    </div></div>`);
    return parts.join("");
  }

  async _loadMonitoring() {
    try {
      this._monitoring = await this._hass.connection.sendMessagePromise({
        type: "phil9000/monitoring",
      });
    } catch (err) {
      this._error = err.message || String(err);
      this._monitoring = null;
      this._render();
    }
    this._renderMonitoring();
  }

  _renderMonitoring() {
    const domainList = this.shadow.querySelector("#domain-list");
    if (!domainList) return;
    const m = this._monitoring;
    if (!m) {
      domainList.innerHTML = "";
      const entityList = this.shadow.querySelector("#entity-list");
      if (entityList) entityList.innerHTML = "";
      return;
    }
    const checked = new Set(m.domains || []);
    domainList.innerHTML = (m.domain_options || [])
      .map(
        (d) => `<label class="ent-row" ${d.hint ? `title="${esc(d.hint)}"` : ""}>
          <input type="checkbox" data-act="set-domain" data-domain="${esc(d.value)}"
            ${this._readOnly ? "disabled" : ""}
            ${checked.has(d.value) ? "checked" : ""} />
          <span>${esc(d.label)}</span>
        </label>`,
      )
      .join("");
    this._renderEntityList();
  }

  async _setDomains() {
    this._error = null; // an operation clears the stale banner
    const domains = [...this.shadow.querySelectorAll("input[data-act='set-domain']:checked")].map(
      (box) => box.dataset.domain,
    );
    try {
      await this._hass.connection.sendMessagePromise({
        type: "phil9000/set_domains",
        domains,
      });
    } catch (err) {
      this._error = err.message || String(err);
      this._render();
    }
    this._loadMonitoring();
    this._reloadActivity(true);
  }

  _renderEntityList() {
    const el = this.shadow.querySelector("#entity-list");
    if (!el || !this._monitoring) return;
    const m = this._monitoring;
    const observed = new Set(m.observed || []);
    const explicit = new Set(m.entities || []);
    const muted = new Set(m.muted || []);
    const all = Object.keys(this._hass.states).sort();
    const matches = this._entityFilter
      ? all.filter((e) => e.includes(this._entityFilter))
      : all;
    const shown = matches.slice(0, 300);
    el.innerHTML =
      shown
        .map(
          (e) => `<label class="ent-row">
            <input type="checkbox" data-act="set-observed" data-entity="${esc(e)}"
              ${this._readOnly ? "disabled" : ""}
              ${observed.has(e) ? "checked" : ""} />
            <span>${esc(e)}</span>
            ${explicit.has(e) ? '<code class="mini-chip">added</code>' : ""}
            ${muted.has(e) ? '<code class="mini-chip muted">muted</code>' : ""}
          </label>`,
        )
        .join("") +
      (matches.length > shown.length
        ? `<div class="lines">+${matches.length - shown.length} more — keep typing</div>`
        : "");
  }

  async _setObserved(entityId, observed) {
    this._error = null; // an operation clears the stale banner
    try {
      await this._hass.connection.sendMessagePromise({
        type: "phil9000/set_observed",
        entity_id: entityId,
        observed,
      });
      if (!observed) {
        // The backend stopped observing it; clear its rows from feed + buffer.
        this._activity = this._activity.filter((r) => r.entity_id !== entityId);
        this._pending = this._pending.filter((r) => r.entity_id !== entityId);
        this._renderActivity();
      }
    } catch (err) {
      this._error = err.message || String(err);
      this._render();
    }
    this._loadMonitoring();
    this._reloadActivity(true);
  }

  async _analyse() {
    this._analysing = true;
    this._analysisNote = null;
    this._error = null;
    this._render();
    try {
      const res = await this._hass.connection.sendMessagePromise({
        type: "phil9000/run_analysis",
      });
      const parts = [];
      if (res.refined && res.refined.length) parts.push(`Refined: ${res.refined.join(", ")}`);
      if (res.new && res.new.length) parts.push(`New: ${res.new.join(", ")}`);
      this._noteKind = "note";
      this._analysisNote = parts.length
        ? parts.join(" · ")
        : "No new convincing patterns this time.";
    } catch (err) {
      const msg = err.message || String(err);
      if (msg.includes("already in progress")) {
        // A skip is not an outcome: say so plainly and in a distinct colour,
        // pointing at the run that IS going.
        this._noteKind = "warn";
        this._analysisNote =
          "Skipped — another analysis run is already in progress; " +
          "watch the Analysis log below for its result.";
      } else {
        this._noteKind = "note";
        this._analysisNote = `Analysis failed: ${msg}`;
      }
    }
    this._analysing = false;
    await this._refresh();
  }

  async _refresh() {
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "phil9000/behaviours",
      });
      this._behaviours = result.behaviours;
      this._llmAvailable = !!result.llm_available;
      if (result.window_days) this._windowDays = result.window_days;
      // Native automations: Home Assistant runs them; these rows are the
      // shortcuts (state + entry points), joined server-side.
      this._nativeAutomations = result.native_automations || [];
      this._meta = { path: result.path, observed_entities: result.observed_entities };
      // Deliberately NOT clearing the banner here: a refresh is not an
      // operation. _recordPropose/_authorLearned/_send call this AFTER their
      // catch set the banner, so clearing here swallowed every refusal.
    } catch (err) {
      this._error = err.message || String(err);
    }
    this._render();
  }

  _send(payload) {
    // An operation clears the stale banner up front (see the _error rule).
    this._error = null;
    this._busy = true;
    this._render();
    return this._hass.connection
      .sendMessagePromise(payload)
      .catch((err) => {
        this._error = err.message || String(err);
      })
      .finally(() => {
        this._busy = false;
        this._refresh();
      });
  }

  async _onClick(ev) {
    const btn = ev.target.closest("[data-act]");
    if (!btn || this._busy) return;
    const act = btn.dataset.act;
    const id = btn.dataset.id;
    if (act === "analyse") return this._analyse();
    if (act === "pause") return this._togglePause();
    if (act.startsWith("tab-")) return this._setTab(act.slice(4));
    if (act === "mute") return this._setObserved(btn.dataset.entity, false);
    if (act === "record-arm") return this._recordArm(btn.dataset.mode);
    if (act === "rec-remove")
      return this._recordSend({
        type: "phil9000/record_remove",
        kind: btn.dataset.kind,
        item_id: btn.dataset.item,
      });
    if (act === "rec-propose") return this._recordPropose(null);
    if (act === "rec-refine-open") {
      this._refineOpen = !this._refineOpen;
      this._renderRecording();
      if (this._refineOpen) {
        const input = this.shadow.querySelector(".refine-input");
        if (input) input.focus();
      }
      return undefined;
    }
    if (act === "rec-refine") {
      const input = this.shadow.querySelector(".refine-input");
      const message = input ? input.value.trim() : "";
      if (!message) return undefined;
      return this._recordPropose(message);
    }
    if (act === "rec-save") return this._recordSave(false);
    if (act === "rec-save-direct") return this._recordSave(true);
    if (act === "rec-clear-kind") {
      const label = btn.dataset.kind === "trigger" ? "triggers" : "actions";
      if (!window.confirm(`Remove all recorded ${label}?`)) return undefined;
      return this._recordSend({ type: "phil9000/record_clear", kind: btn.dataset.kind });
    }
    if (act === "rec-clear") {
      if (!window.confirm("Discard the recorded demonstration?")) return undefined;
      return this._recordClear();
    }
    if (act === "beh-refine") {
      // Reveal/collapse the instruction box on that automation's card.
      this._refiningId = this._refiningId === id ? null : id;
      this._render();
      if (this._refiningId) {
        const input = this.shadow.querySelector(`input.beh-refine-input`);
        if (input) input.focus();
      }
      return undefined;
    }
    if (act === "beh-refine-send") return this._refineBehaviour(id);
    if (act === "rename") {
      this._renaming = id;
      return this._render();
    }
    if (act === "cancel-name") {
      this._renaming = null;
      return this._render();
    }
    if (act === "save-name") {
      const input = this.shadow.querySelector(".name-input");
      const name = input ? input.value.trim() : "";
      if (!name) return undefined;
      this._renaming = null;
      return this._send({ type: "phil9000/set_name", behaviour_id: id, name });
    }
    if (act === "confirm") return this._send({ type: "phil9000/set_status", behaviour_id: id, status: "confirmed" });
    if (act === "learned-create") {
      const behaviour = this._behaviours.find((b) => b.id === id);
      if (
        !window.confirm(
          `Create “${behaviour?.name || id}” as a Home Assistant automation? ` +
            "Home Assistant runs it from now on — Refine it afterwards to change the actions.",
        )
      )
        return undefined;
      return this._send({ type: "phil9000/learned_create", behaviour_id: id });
    }
    if (act === "learned-author") return this._authorLearned(id, btn.dataset.mode);
    if (act === "dismiss") return this._send({ type: "phil9000/set_status", behaviour_id: id, status: "dismissed" });
    if (act === "reopen") return this._send({ type: "phil9000/set_status", behaviour_id: id, status: "candidate" });
    if (act === "delete-behaviour") {
      const behaviour = this._behaviours.find((b) => b.id === id);
      if (!window.confirm(`Delete “${behaviour?.name || id}” permanently? This cannot be undone.`)) return undefined;
      return this._send({ type: "phil9000/delete_behaviour", behaviour_id: id });
    }
    if (act === "native-toggle") {
      const row = (this._nativeAutomations || []).find((r) => r.id === id);
      return this._send({
        type: "phil9000/native_set_enabled",
        automation_id: id,
        enabled: row?.enabled === false,
      });
    }
    if (act === "native-delete") {
      const row = (this._nativeAutomations || []).find((r) => r.id === id);
      if (
        !window.confirm(
          `Delete “${row?.name || id}”? Home Assistant stops running it and PHIL9000 forgets it. This cannot be undone.`,
        )
      )
        return undefined;
      return this._send({ type: "phil9000/native_delete", automation_id: id });
    }
    return undefined;
  }

  // Banner: errors (red), the live run status (grey, spinner), and the note
  // from the last analysis (blue) or a skip warning (amber). The running line
  // appears whether the run was started here or elsewhere.
  _renderBanner() {
    const banner = this.shadow.querySelector("#banner");
    if (!banner) return;
    banner.innerHTML =
      (this._error ? `<div class="error">${esc(this._error)}</div>` : "") +
      (this._analysing
        ? `<div class="running">Analysis running… progress appears in the Analysis log below.</div>`
        : "") +
      (this._analysisNote
        ? `<div class="${this._noteKind === "warn" ? "warn" : "note"}">${esc(this._analysisNote)}</div>`
        : "");
  }

  _updateAnalyseBtn() {
    const btn = this.shadow.querySelector('[data-act="analyse"]');
    if (btn) btn.disabled = this._analysing || this._busy || this._readOnly;
  }

  _setTab(tab) {
    // Record, Learn and Settings are separate workspaces; all stay rendered
    // so a hidden-tab refresh (live pushes) keeps every view fresh on switch.
    this._tab = tab;
    for (const name of ["record", "learn", "live", "settings"]) {
      const page = this.shadow.querySelector(`#tab-${name}`);
      if (page) page.hidden = name !== tab;
    }
    this.shadow.querySelectorAll("button.tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.act === `tab-${tab}`);
    });
  }

  _render() {
    this._renderBanner();
    // The recording card is part of every refresh: it renders from state
    // alone, and flows that finish while busy (e.g. parking a refine
    // revision via _refineBehaviour) relied on their busy-time render
    // otherwise — the proposal's buttons stayed disabled forever.
    this._renderRecording();
    const analyseBtn = this.shadow.querySelector('[data-act="analyse"]');
    if (analyseBtn) analyseBtn.disabled = this._analysing || this._busy || this._readOnly;
    const meta = this.shadow.querySelector(".meta");
    // The header no longer narrates: the observing count lives in Settings,
    // and where behaviours are stored is an implementation detail. Only the
    // read-only notice stays up top — it changes what actions are possible.
    meta.innerHTML = this._readOnly
      ? `<b>read-only</b> — sign in as an admin to make changes`
      : "";
    const observeNote = this.shadow.querySelector("#observe-note");
    if (observeNote) {
      const entities = (this._meta.observed_entities || []).length;
      observeNote.innerHTML = `Observing <code>${entities}</code> entities —
        what the feed, Record and the LLM analysis see. Tick domains or entities
        below to widen it, untick to mute.`;
    }

    const bodyRecord = this.shadow.querySelector("#body-record");
    const bodyLearnActivities = this.shadow.querySelector("#body-learn-activities");
    const bodyLearnProposed = this.shadow.querySelector("#body-learn-proposed");
    const bodyLearnCreated = this.shadow.querySelector("#body-learn-created");
    const bodyLearnDismissed = this.shadow.querySelector("#body-learn-dismissed");
    if (!this._behaviours) return;
    // A background refresh (live event, another command) must not wipe what
    // the user is typing: restore the rename box's typed text after the
    // re-render.
    const openNameInput = this.shadow.querySelector(".name-input");
    const typedName = this._renaming && openNameInput ? openNameInput.value : null;
    const sorted = [...this._behaviours].sort(
      (a, b) =>
        STATUS_RANK[a.status] - STATUS_RANK[b.status] ||
        // Proposals read oldest→newest downward; the newest sits on top.
        (a.status === "candidate"
          ? (b.created_at || "").localeCompare(a.created_at || "")
          : b.confidence - a.confidence) ||
        b.occurrences - a.occurrences,
    );
    // Two tabs, two homes: teaching demonstrations (rec- ids) live in the
    // Record tab, nightly-analysis learning lives in Learn. Created native
    // automations head the Record list — Home Assistant runs them and this
    // panel only shortcuts in. Legacy rec- engine rows (pre-migration
    // leftovers) list below until they are deleted.
    const native = this._nativeAutomations || [];
    const nativeRecorded = native.filter((r) => (r.source || "recorded") === "recorded");
    const nativeLearned = native.filter((r) => r.source === "learned");
    const legacyRec = sorted.filter((b) => b.id.startsWith("rec-"));
    bodyRecord.innerHTML =
      nativeRecorded.length || legacyRec.length
        ? nativeRecorded.map((r) => this._nativeCard(r)).join("") +
          legacyRec.map((b) => this._card(b)).join("")
        : `<p class="empty">No recorded automations yet — press ● Record trigger to teach one.</p>`;
    // Learn's sections mirror Record's three, for parity: a discovered
    // pattern (Learned activities) → a drafted proposal awaiting review
    // (Proposed automations) → a created automation (Learned automations). A
    // candidate's stage is decided by whether it has a draft yet: with none it
    // is something the nightly only noticed (or that ✨ Propose has not run on
    // yet), so it shows a notes box and the Propose buttons; with one it is a
    // proposal awaiting Create. Dismissed patterns get their own section at
    // the bottom — the nightly's memory of what not to re-propose — while
    // legacy confirmed leftovers stay beside the created automations.
    const learned = sorted.filter((b) => !b.id.startsWith("rec-"));
    const isDrafted = (b) => b.status === "candidate" && !!(b.preview && b.preview.length);
    const activities = learned.filter((b) => b.status === "candidate" && !isDrafted(b));
    const proposed = learned.filter(isDrafted);
    const settled = learned.filter((b) => b.status === "confirmed");
    const dismissed = learned.filter((b) => b.status === "dismissed");
    this._renderBehaviourList(
      bodyLearnActivities,
      activities,
      "No patterns learned yet. PHIL9000 observes your entities and the nightly analysis suggests patterns here — press Analyse now to look immediately.",
    );
    this._renderBehaviourList(
      bodyLearnProposed,
      proposed,
      "No automations proposed yet — press ✨ Propose (with the model) or Build from what I have (straight from the pattern) on a learned activity above; it appears here to review before Create.",
    );
    this._renderBehaviourList(
      bodyLearnCreated,
      settled,
      "No learned automations yet — Create one from a proposed pattern above.",
      nativeLearned.map((r) => this._nativeCard(r)).join(""),
    );
    this._renderBehaviourList(
      bodyLearnDismissed,
      dismissed,
      "No dismissed patterns — anything you dismiss lands here so the nightly never re-proposes it.",
    );
    if (this._renaming) {
      const input =
        bodyRecord.querySelector(".name-input") ||
        this.shadow.querySelector("#tab-learn .name-input");
      if (input) {
        if (typedName !== null) input.value = typedName;
        input.focus();
        input.select();
      }
    }
  }

  _renderBehaviourList(body, items, emptyHtml, prependHtml = "") {
    // One list renderer for every Learned section: prependHtml (the created
    // native cards) heads the rows, then the engine rows this section owns.
    // Nothing on these lists runs in PHIL9000: confirming creates a Home
    // Assistant automation — which then lives on the native cards — so a
    // row that stays "confirmed" is one the create gate refused.
    body.innerHTML = items.length || prependHtml
      ? prependHtml + items.map((b) => this._card(b)).join("")
      : `<p class="empty">${emptyHtml}</p>`;
  }

  _card(b) {
    const parts = [
      `<div class="card">`,
      this._renaming === b.id
        ? `<h3><input class="name-input" value="${esc(b.name)}" /></h3>`
        : `<h3>${esc(b.name)}<span class="pill ${b.status}">${b.status}</span></h3>`,
      `<div class="id">${esc(b.id)}${b.custom_name ? " · named by you" : ""}</div>`,
      b.description ? `<div class="lines">${esc(b.description)}</div>` : "",
      `<div class="steps">${stepSummary(b)}</div>`,
      `<div class="lines">${weekdaySummary(b.weekdays)} · ${timeWindow(b)}</div>`,
      // E5: the audited support the nightly replay counted — how real this
      // pattern is. Quiet candidates (recent empty runs) say so honestly.
      b.status === "candidate" && b.occurrences > 0
        ? `<div class="lines">seen ${b.occurrences}× in the last ${this._windowDays} days${
            b.empty_runs > 0 ? ` · quiet lately (${b.empty_runs} empty night${b.empty_runs > 1 ? "s" : ""})` : ""
          }</div>`
        : "",
    ];

    // The engine runs nothing. A row still marked confirmed means a create
    // attempt refused it — say so, because right now nothing fires it
    // (the Analysis log holds the reason).
    if (b.status === "confirmed") {
      parts.push(
        `<div class="warn lines">nothing runs this legacy row any more: PHIL9000 could
         not turn it into an automation (see the Analysis log). Fix what it
         references and restart to retry, or Confirm to retry right now.</div>`,
      );
    }

    // The unified proposal view (D14): what Create automation would build —
    // the candidate's stored draft, compiled and validated by the nightly,
    // shown with the exact YAML, same as a recorded proposal. A pattern
    // that cannot be expressed natively says why instead of offering the
    // button.
    const authoring = this._authoringId === b.id;
    const disabled = this._busy || this._readOnly || authoring ? "disabled" : "";
    if (b.status === "candidate") {
      if (b.preview && b.preview.length) {
        parts.push(
          `<div class="rec-heading">Create automation would build</div>`,
          this._draftView(b.preview, b.preview_notes, b.preview_yaml),
        );
      } else {
        // Pre-Propose stage ("Learned activity"): the nightly only noticed
        // this pattern — there is no automation yet. Add notes for the model
        // (the learned counterpart of the recording notes box), then ✨ Propose
        // or Build from what I have authors one and it moves to Proposed.
        const note =
          this._learnedNotesDrafts[b.id] !== undefined
            ? this._learnedNotesDrafts[b.id]
            : b.notes || "";
        parts.push(
          `<div class="rec-heading">${NOTES_HEADING}</div>
           <textarea class="learned-notes rec-notes" data-id="${esc(b.id)}" ${disabled}
             placeholder="${NOTES_PLACEHOLDER}">${esc(note)}</textarea>`,
        );
        if (b.preview_error)
          // Not a failure: the pattern simply has no draft yet.
          parts.push(`<div class="lines">${esc(b.preview_error)}</div>`);
      }
      if (authoring)
        parts.push(
          `<div class="running">Drafting this proposal — a model pass can take a minute; progress appears in the Analysis log.</div>`,
        );
    }

    const locked = this._busy || this._readOnly;
    const buttons = [];
    if (this._renaming === b.id) {
      buttons.push(`<button data-act="save-name" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}>Save name</button>`);
      buttons.push(`<button class="secondary" data-act="cancel-name">Cancel</button>`);
    } else {
      buttons.push(`<button class="secondary" data-act="rename" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}>Rename</button>`);
    }
    if (b.status === "candidate") {
      // The learned proposal step (plan E4): author the automation on demand,
      // with the same LLM / deterministic choice a recorded proposal gets. ✨
      // runs the model (press again to retry after a refused pass); "Build
      // from what I have" compiles straight from the pattern. Either fills the
      // draft shown above, which Create then builds verbatim.
      if (this._llmAvailable)
        buttons.push(`<button data-act="learned-author" data-id="${esc(b.id)}" data-mode="llm" ${disabled}
          title="Draft this pattern into an automation with the model — press again to try again">✨ Propose automation</button>`);
      buttons.push(`<button class="secondary" data-act="learned-author" data-id="${esc(b.id)}" data-mode="deterministic" ${disabled}
        title="Compile an automation straight from the pattern, no model">Build from what I have</button>`);
    }
    if (b.status === "candidate" && !b.preview_error)
      // Confirm means "make it real": the pattern compiles to a native
      // Home Assistant automation (Phase 3 parity with Recorded) — hits,
      // pause, Open and Refine come with it.
      buttons.push(`<button data-act="learned-create" data-id="${esc(b.id)}" ${disabled}
        title="Create a Home Assistant automation from this pattern — you can Refine it afterwards">Create automation</button>`);
    if (b.status === "confirmed")
      // A legacy-row leftover: re-running the create gate is the retry
      // (set_status confirmed goes straight through it).
      buttons.push(`<button data-act="confirm" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}
        title="Try again to create the Home Assistant automation">Retry create</button>`);
    if (b.status !== "dismissed" && !b.id.startsWith("rec-"))
      // Reopen means "back to candidate so the nightly keeps refining it" —
      // meaningless for recorded automations (whose lifecycle is
      // confirm/delete), and the one thing that made rows vanish: a rec-
      // reopen put them back to candidate status.
      buttons.push(`<button class="danger" data-act="dismiss" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}>Dismiss</button>`);
    if (b.status === "dismissed" && !b.id.startsWith("rec-"))
      buttons.push(`<button class="secondary" data-act="reopen" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}>Reopen</button>`);
    buttons.push(`<button class="danger" data-act="delete-behaviour" data-id="${esc(b.id)}" ${locked ? "disabled" : ""}
      title="Remove this behaviour permanently (learning store)">Delete</button>`);
    parts.push(`<div class="row">${buttons.join("")}</div></div>`);
    return parts.join("");
  }
}

if (!customElements.get("phil9000-panel")) {
  customElements.define("phil9000-panel", Phil9000Panel);
}
