"""PHIL9000 — learns household behaviour from Home Assistant sensor data.

The pure domain logic (models, YAML store, pattern compiler) lives in this
package with **no Home Assistant imports**: every ``homeassistant.*`` import
here is function-local so the core modules stay importable and testable
without Home Assistant installed. ``tests/test_purity.py`` guards this
boundary. Since Phase 4 this integration does *no* behaviour detection or
execution: live events only feed the activity feed, the event ring and the
teaching session. Automations PHIL9000 created run in Home Assistant itself.

Since refactor 2.2 this module is setup, unload and the service handlers:
the runtime object lives in ``runtime``, the observation ingest handlers
in ``events``. ``Phil9000Runtime`` stays re-exported here so existing
``from . import Phil9000Runtime`` typing anchors keep working.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Coroutine
from functools import partial
from typing import TYPE_CHECKING, Any

from . import analysis, conversion, learned, websocket_api
from .const import (
    ANALYSIS_LOG_FILE,
    ATTR_BEHAVIOUR_ID,
    BEHAVIOURS_FILE,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONFIG_DIR,
    DOMAIN,
    EVENT_RING_FILE,
    NATIVE_AUTOMATIONS_FILE,
    NIGHTLY_HOUR,
    NIGHTLY_MINUTE,
    NOT_LOADED,
    OPTION_ANALYSIS_ENABLED,
    PANEL_URL_PATH,
    PANEL_WEBCOMPONENT,
    RECORDING_FILE,
    SERVICE_CONFIRM_BEHAVIOUR,
    SERVICE_DISMISS_BEHAVIOUR,
    SERVICE_RUN_ANALYSIS,
    STATIC_URL_PATH,
    UI_REGISTERED_FLAG,
    UI_STATIC_FLAG,
    VERSION,
)
from .events import (
    _event_bus_handler,
    _event_handler,
    _handle_trigger_press,
    _hit_counter_handler,
)
from .models import (
    Behaviour,
    BehaviourAction,
    BehaviourStatus,
    BehaviourStep,
    Observation,
)
from .runtime import Phil9000Runtime
from .subscriptions import Subscriptions, registry_is_noise
from .yaml_store import (
    AnalysisLogStore,
    BehaviourStore,
    EventRingStore,
    NativeAutomationStore,
    RecordingStore,
)

__all__ = [
    "Behaviour",
    "BehaviourAction",
    "BehaviourStatus",
    "BehaviourStep",
    "Observation",
    "BehaviourStore",
    "Phil9000Runtime",
]

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event, HomeAssistant, ServiceCall

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:  # noqa: ARG001
    hass.data.setdefault(DOMAIN, {})
    websocket_api.async_setup(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load rows from YAML, run the Phase 4 conversion, watch the event bus."""
    import voluptuous as vol  # function-local: purity guard
    from homeassistant.config_entries import (  # function-local: purity guard
        ConfigEntryNotReady,
    )
    from homeassistant.const import EVENT_STATE_CHANGED  # function-local: purity guard

    store = BehaviourStore(hass.config.path(CONFIG_DIR, BEHAVIOURS_FILE))
    try:
        behaviours = await hass.async_add_executor_job(store.load)
    except Exception as err:
        # Never start up "empty" over a damaged file: the next save would
        # overwrite it. Fail the setup loudly instead and let the user fix
        # or restore the YAML.
        _LOGGER.exception(
            "PHIL9000 could not load %s — fix or restore the file, then retry",
            store.path,
        )
        raise ConfigEntryNotReady(f"{store.path} is invalid: {type(err).__name__}: {err}") from err

    behaviours_by_id = {b.id: b for b in behaviours}  # plain row container

    # Whole-domain subscriptions need every state change, so we listen to all
    # entities and filter through the subscription model (cheap dict/set
    # lookups) instead of a fixed entity list that would miss new entities.
    # The model lives on the runtime so mutes can swap it without a reload.
    subscriptions = Subscriptions(
        entry.data[CONF_ENTITIES], entry.data.get(CONF_EXCLUDE_ENTITIES, ())
    )
    from homeassistant.helpers.entity_registry import (  # function-local: purity guard
        async_get as async_get_entity_registry,
    )

    is_noise = registry_is_noise(async_get_entity_registry(hass))
    # Analysis log: small persisted ring buffer shown under the activity
    # feed. Loaded leniently (never fails setup — it is decoration, not data).
    analysis_log_store = AnalysisLogStore(hass.config.path(CONFIG_DIR, ANALYSIS_LOG_FILE))
    recording_store = RecordingStore(hass.config.path(CONFIG_DIR, RECORDING_FILE))
    event_store = EventRingStore(hass.config.path(CONFIG_DIR, EVENT_RING_FILE))
    native_store = NativeAutomationStore(hass.config.path(CONFIG_DIR, NATIVE_AUTOMATIONS_FILE))
    # The four persisted buffers load in parallel, one executor job each.
    # The lenient three cannot raise; a damaged native registry is the same
    # loud ConfigEntryNotReady (retry, never start "empty" over the file)
    # as damaged behaviours.yaml above — previously a bad root there raised
    # raw AttributeError out of this constructor.
    load_stores: tuple[Any, ...] = (analysis_log_store, recording_store, event_store, native_store)
    results: list[Any] = await asyncio.gather(
        *(hass.async_add_executor_job(store.load) for store in load_stores),
        return_exceptions=True,
    )
    # Report the store that ACTUALLY failed (review #6: the message used to
    # name native_store.path whatever had broken). The lenient stores catch
    # their own damage, so in practice only the native registry can fail —
    # same loud ConfigEntryNotReady as damaged behaviours.yaml above.
    for loaded_store, result in zip(load_stores, results, strict=True):
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            # exc_info=result: the failure was captured, not raised, so the
            # implicit current-exception would be empty.
            _LOGGER.error(
                "PHIL9000 could not load %s — fix or restore the file, then retry",
                loaded_store.path,
                exc_info=result,
            )
            raise ConfigEntryNotReady(
                f"{loaded_store.path} is invalid: {type(result).__name__}: {result}"
            ) from result
    analysis_log_rows, recording_session, event_rows, native_rows = results
    runtime = Phil9000Runtime(
        behaviours=behaviours_by_id,
        store=store,
        subscriptions=subscriptions,
        is_noise=is_noise,
        options_snapshot=dict(entry.options),
        analysis_log=analysis_log_rows,
        analysis_log_store=analysis_log_store,
        recording=recording_session,
        recording_store=recording_store,
        event_rows=event_rows,
        event_store=event_store,
        native_automations=native_rows,
        native_store=native_store,
    )
    hass.data[DOMAIN][entry.entry_id] = runtime

    def _spawn(coro: Coroutine[Any, Any, Any]) -> None:
        """Start a tracked background task (see Phil9000Runtime.background_tasks)."""
        task = hass.async_create_task(coro)
        runtime.background_tasks.add(task)
        task.add_done_callback(runtime.background_tasks.discard)

    unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, _event_handler(hass, runtime))
    entry.async_on_unload(unsub)
    # Event entities (buttons, remotes) fire "event"-type bus messages instead
    # of state changes — listen for them so presses reach the feed, Record
    # and the analysis digest.
    unsub_events = hass.bus.async_listen("event", _event_bus_handler(hass, runtime))
    entry.async_on_unload(unsub_events)
    # Hit counter: HA fires "automation_triggered" every time an automation
    # runs (the entity's registry unique_id is our record id). PHIL9000 owns
    # the count so the panel can show it even though HA exposes no counter.
    unsub_hits = hass.bus.async_listen("automation_triggered", _hit_counter_handler(hass, runtime))
    entry.async_on_unload(unsub_hits)
    # Legacy button devices (MQTT/Z2M remotes, older ZHA/deconz) deliver
    # presses through the device-trigger platform — no bus event, no state
    # change. Attach the way automations do so every button is visible with
    # zero per-device setup (see device_triggers.py and presses.py).
    from .device_triggers import async_start_press_watch  # function-local: purity guard

    stop_press_watch = await async_start_press_watch(
        hass, partial(_handle_trigger_press, hass, runtime)
    )
    entry.async_on_unload(stop_press_watch)

    # Phase 4: hand legacy engine-run rows over to Home Assistant. The create
    # gate's whitelist expands against the live state machine, so a fresh
    # boot must wait for startup to finish; an entry reload runs with the
    # whole household already present and converts immediately.
    async def _convert_legacy_rows() -> None:
        try:
            report = await conversion.async_run_conversion(hass, runtime)
        except Exception:  # noqa: BLE001 — a broken conversion must not sink setup
            _LOGGER.exception("PHIL9000 could not finish the legacy conversion")
        else:
            if report.converted:
                _LOGGER.info(
                    "PHIL9000 converted %d legacy behaviour(s) to Home Assistant automations",
                    len(report.converted),
                )

    if hass.is_running:
        _spawn(_convert_legacy_rows())
    else:
        from homeassistant.const import (  # function-local: purity guard
            EVENT_HOMEASSISTANT_START,
        )
        from homeassistant.core import callback  # function-local: purity guard

        @callback
        def _kick_conversion(_event: Event) -> None:
            _spawn(_convert_legacy_rows())

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _kick_conversion)
        )
    # No LLM route configured (and none installed)? The panel switches to a
    # simplified record flow: no notes, no Propose — Create automation
    # builds exactly what was demonstrated, mechanically. Recomputed on
    # record_status (agent integrations may appear after us), entry data
    # changes, and this initial evaluation.
    runtime.llm_available = analysis.llm_route_available(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    behaviour_id_schema = vol.Schema({vol.Required(ATTR_BEHAVIOUR_ID): str})
    hass.services.async_register(
        DOMAIN,
        SERVICE_CONFIRM_BEHAVIOUR,
        _status_service_handler(hass, entry, BehaviourStatus.CONFIRMED),
        schema=behaviour_id_schema,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DISMISS_BEHAVIOUR,
        _status_service_handler(hass, entry, BehaviourStatus.DISMISSED),
        schema=behaviour_id_schema,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RUN_ANALYSIS,
        _run_analysis_service_handler(hass, entry),
        schema=vol.Schema({}),
    )

    if entry.options.get(OPTION_ANALYSIS_ENABLED, False):
        from homeassistant.core import callback  # function-local: purity guard
        from homeassistant.helpers.event import (  # function-local: purity guard
            async_track_time_change,
        )

        @callback
        def _nightly(now) -> None:  # noqa: ANN001
            _spawn(_async_nightly_analysis(hass, entry, runtime))

        entry.async_on_unload(
            async_track_time_change(
                hass, _nightly, hour=NIGHTLY_HOUR, minute=NIGHTLY_MINUTE, second=0
            )
        )
        _LOGGER.debug("PHIL9000 nightly analysis scheduled (03:30)")

    await _async_ensure_ui(hass)
    if not hass.data.get(UI_REGISTERED_FLAG):
        # http/frontend are not up yet (early startup): register the panel
        # as soon as they load. Unsubscribed when the entry unloads.
        from homeassistant.const import (  # function-local: purity guard
            EVENT_COMPONENT_LOADED,
        )
        from homeassistant.core import callback  # function-local: purity guard

        @callback
        def _component_loaded(event: Event) -> None:
            if event.data.get("component") in ("frontend", "http"):
                _spawn(_async_ensure_ui(hass))

        entry.async_on_unload(hass.bus.async_listen(EVENT_COMPONENT_LOADED, _component_loaded))

    observed = runtime.observed_entities(hass)
    _LOGGER.debug(
        "PHIL9000 observing %d entities (%d domains), %d behaviours loaded",
        len(observed),
        len(subscriptions.domains),
        len(behaviours),
    )
    return True


async def _async_ensure_ui(hass: HomeAssistant) -> bool:
    """Serve the panel JS and add the sidebar panel (once per HA run)."""
    if hass.data.get(UI_REGISTERED_FLAG):
        return True
    if "http" not in hass.config.components or "frontend" not in hass.config.components:
        return False

    from homeassistant.components import (  # function-local: purity guard
        panel_custom,
    )
    from homeassistant.components.http import StaticPathConfig  # local: purity

    # Review #5 F10: one try for BOTH steps meant a panel registration that
    # threw after the static path landed left the path registered with no
    # flag to remember it — every retry re-registered the path, HA rejected
    # the duplicate, and the sidebar panel could never appear without a
    # full restart. Each step is now its own critical step with its own flag.
    if not hass.data.get(UI_STATIC_FLAG):
        try:
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        STATIC_URL_PATH,
                        os.path.join(os.path.dirname(__file__), "frontend"),
                        cache_headers=False,
                    )
                ]
            )
        except Exception:  # noqa: BLE001 — the integration works headless without UI
            _LOGGER.exception("Failed to register the PHIL9000 static paths")
            return False
        hass.data[UI_STATIC_FLAG] = True
    try:
        await panel_custom.async_register_panel(
            hass,
            webcomponent_name=PANEL_WEBCOMPONENT,
            frontend_url_path=PANEL_URL_PATH,
            sidebar_title="PHIL9000",
            sidebar_icon="mdi:eye-circle",
            module_url=f"{STATIC_URL_PATH}/panel.js?v={VERSION}",
            require_admin=False,
        )
    except Exception:  # noqa: BLE001 — the integration works headless without UI
        _LOGGER.exception("Failed to register the PHIL9000 sidebar panel")
        return False
    hass.data[UI_REGISTERED_FLAG] = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime: Phil9000Runtime | None = hass.data[DOMAIN].pop(entry.entry_id, None)
    if runtime is not None:
        # Stop the world first: HA unsubscribes this entry's bus listeners
        # only after async_unload_entry returns, so events still arrive
        # while we flush. Without the flag an arriving press would re-capture
        # into the flushed session and re-arm the save debounce.
        runtime.stopped = True
        # Then stop the background tasks (review #5 F2): a nightly analysis
        # or legacy conversion still running would keep persisting against
        # this popped runtime and could land its write AFTER the flushes
        # below. Cancelling is safe by construction — every store write is
        # atomic (atomic_yaml_dump), so a cancelled save is no write.
        for task in list(runtime.background_tasks):
            task.cancel()
        runtime.background_tasks.clear()
        # Cancel any pending debounce flushes so they cannot fire against
        # this popped runtime, then flush the event ring, the recording
        # session and behaviours ourselves. Entry unload also runs on HA
        # shutdown, so this is the stop-flush. The recording matters most:
        # without this the last captures of a demonstration could die with
        # the dying loop — a crash mid-demonstration must not lose what the
        # user showed it.
        runtime.cancel_event_save()
        runtime.cancel_recording_save()
        runtime.cancel_hits_save()
        # The stop-flush is the one writer a stopped runtime still allows
        # (_async_guarded_save); closing the flag afterwards write-freezes
        # the popped runtime for good, late dispatches included (review #6).
        runtime.unload_flushing = True
        try:
            await runtime.async_flush_events(hass)
            await runtime.async_persist_recording(hass)
            await runtime.async_persist_native(hass)
            await runtime.async_persist_behaviours(hass)
            # The analysis log too (review #8 F4): lines written during the
            # unload window — the skip line, a run finishing in teardown —
            # used to die with the runtime.
            await runtime.async_persist_analysis_log(hass)
        finally:
            runtime.unload_flushing = False
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Pick up config changes with as little disruption as possible.

    Entity selection (domains, explicit ids, mutes) lives entirely in the
    runtime's Subscriptions object, so data-only changes are swapped in
    place: no reload, live panel subscriptions keep streaming, and a mute
    takes effect on the next event. Options changes can alter the nightly
    analysis schedule, so those still reload the entry.
    """
    runtime: Phil9000Runtime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is not None and dict(entry.options) == runtime.options_snapshot:
        runtime.llm_available = analysis.llm_route_available(hass, entry)
        runtime.subscriptions = Subscriptions(
            entry.data.get(CONF_ENTITIES, []), entry.data.get(CONF_EXCLUDE_ENTITIES, ())
        )
        return
    # Fire-and-forget per HA's update-listener pattern: awaiting a reload
    # from inside the listener can re-enter setup while the entry is being
    # updated. The task is tracked, so tests block on it via block_till_done.
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))


# -- confirm / dismiss services -------------------------------------------


async def _async_require_admin(
    hass: HomeAssistant, call: ServiceCall, entry: ConfigEntry
) -> Phil9000Runtime:
    """Shared service-handler preamble: admin gate, then the runtime.

    Confirm/dismiss decide whether PHIL9000 acts; run_analysis rewrites
    candidate definitions. Actions execute with the integration's
    authority, so only admin users may amend. System calls (no user) stay
    allowed for automations. One implementation so the auth rule cannot
    drift between services — and any future service gets it for free.
    """
    from homeassistant.exceptions import (  # function-local: purity guard
        ServiceValidationError,
        Unauthorized,
    )

    user_id = call.context.user_id
    if user_id is not None:
        user = await hass.auth.async_get_user(user_id)
        if user is None or not user.is_admin:
            _LOGGER.warning("Rejected %s call by non-admin user %s", DOMAIN, user_id)
            raise Unauthorized(call.context)
    runtime: Phil9000Runtime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        raise ServiceValidationError(NOT_LOADED)
    return runtime


def _status_service_handler(hass: HomeAssistant, entry: ConfigEntry, status: BehaviourStatus):  # noqa: ANN202
    """Build a confirm/dismiss service handler for this config entry."""

    async def handle(call: ServiceCall) -> None:
        from homeassistant.exceptions import (  # function-local: purity guard
            ServiceValidationError,
        )

        runtime = await _async_require_admin(hass, call, entry)
        behaviour_id = call.data[ATTR_BEHAVIOUR_ID]
        try:
            behaviour = await runtime.async_set_status(hass, behaviour_id, status)
        except learned.LearnedCreateError as err:
            # Confirming a row that cannot become an automation (rejected,
            # or a compile/validation refusal): the reason is the message.
            raise ServiceValidationError(str(err)) from err
        except ValueError as err:
            raise ServiceValidationError(
                f"Unknown behaviour id {behaviour_id!r}. Behaviour ids are listed "
                f"in {hass.config.path(CONFIG_DIR, BEHAVIOURS_FILE)}."
            ) from err
        if status is BehaviourStatus.CONFIRMED:
            # Confirmation creates (or retries creating) the automation and
            # the engine row goes away: Home Assistant runs it from now on.
            _LOGGER.info(
                "Behaviour %r confirmed: created its Home Assistant automation", behaviour.name
            )
        else:
            _LOGGER.info("Behaviour %r is now %s", behaviour.name, behaviour.status.value)

    return handle


# -- LLM analysis (optional, Milestone 5) -------------------------------------


def _run_analysis_service_handler(hass: HomeAssistant, entry: ConfigEntry):  # noqa: ANN202
    """phil9000.run_analysis: on-demand history analysis via the conversation agent."""

    async def handle(call: ServiceCall) -> None:  # noqa: ARG001
        from homeassistant.exceptions import (  # function-local: purity guard
            ServiceValidationError,
        )

        runtime = await _async_require_admin(hass, call, entry)
        try:
            await analysis.async_run_analysis(hass, entry, runtime, trigger="service")
        except analysis.AnalysisUnavailableError as err:
            raise ServiceValidationError(str(err)) from err

    return handle


async def _async_nightly_analysis(
    hass: HomeAssistant, entry: ConfigEntry, runtime: Phil9000Runtime
) -> None:
    if runtime.stopped:  # unloaded between the timer firing and the task starting
        return
    try:
        await analysis.async_run_analysis(hass, entry, runtime, trigger="nightly")
    except analysis.AnalysisUnavailableError as err:
        _LOGGER.warning("Scheduled PHIL9000 analysis skipped: %s", err)
