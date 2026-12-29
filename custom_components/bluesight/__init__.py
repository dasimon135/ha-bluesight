"""BlueSight — Home Assistant custom integration.

Makes the connection layer of Home Assistant's Bluetooth stack visible:
GATT slot allocations per ESPHome proxy, deadlocks (core issue #176516),
ghost slots, and pairing storms.

Setup builds the coordinator, stores it on the entry's ``runtime_data``, and
hangs everything else off it: the notifications, the card, the two platforms.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Coroutine
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import CoreState, Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from . import proxy_actions
from .action_ledger import ActionLedger
from .api import async_register_commands
from .const import (
    ATTR_ADDRESS,
    ATTR_INCIDENT_KEY,
    ATTR_SOURCE,
    DATA_LEDGER,
    DOMAIN,
    OPTION_DEFAULTS,
    SERVICE_DISCONNECT_DEVICE,
    SERVICE_FORGET_PROXY,
    SERVICE_PAUSE_OWNER,
    SERVICE_RELOAD_OWNER,
    SERVICE_RESTART_PROXY,
    SERVICE_RESUME_OWNER,
)
from .coordinator import BlueSightCoordinator
from .device_index import looks_like_mac, own_proxy_records
from .events import IncidentEvents
from .frontend import JSModuleRegistration, async_remove_resource, card_fingerprint
from .locale import read_catalogues
from .model import normalize_address
from .notify import NotificationManager
from .proxy_retirement import RetirementIssues, async_retire_proxy
from .remedy_issues import RemedyIssues, remedy_offers, remedy_placeholders
from .rendering import Catalogue
from .saturation_notice import SaturationIssues

FORGET_PROXY_SCHEMA = vol.Schema({vol.Required(ATTR_SOURCE): cv.string})
RESTART_PROXY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_SOURCE): cv.string,
        vol.Optional(ATTR_INCIDENT_KEY): cv.string,
    }
)
DISCONNECT_DEVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_SOURCE): cv.string,
        vol.Required(ATTR_ADDRESS): cv.string,
        vol.Optional(ATTR_INCIDENT_KEY): cv.string,
    }
)
OWNER_INCIDENT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ADDRESS): cv.string,
        vol.Optional(ATTR_INCIDENT_KEY): cv.string,
    }
)
RESUME_OWNER_SCHEMA = vol.Schema({vol.Required(ATTR_ADDRESS): cv.string})

type BlueSightConfigEntry = ConfigEntry[BlueSightCoordinator]

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(
    hass: HomeAssistant, entry: BlueSightConfigEntry
) -> bool:
    """Set up BlueSight from a config entry.

    ``entry.options`` holds only what the options dialog actually saved, so
    every tunable starts from ``OPTION_DEFAULTS`` -- the same table the
    diagnostics dump reports, which is what keeps the two from disagreeing
    about what the integration is running at.
    """
    opts = {**OPTION_DEFAULTS, **entry.data, **entry.options}
    # Read the string catalogues once, off the event loop, and resolve the one
    # language this Home Assistant speaks. Incident details and notifications
    # are rendered from it on every snapshot, so it must never touch the disk
    # again after setup.
    catalogues = await hass.async_add_executor_job(read_catalogues)
    catalogue = Catalogue.for_language(hass.config.language, catalogues)
    coordinator = BlueSightCoordinator(
        hass,
        config_entry=entry,
        **{name: opts[name] for name in OPTION_DEFAULTS},
        catalogue=catalogue,
        ledger=_shared_ledger(hass),
    )
    # "Seen online once, remembered for good" has to outlive the process: the
    # proxies this integration has a device for are the ones it has seen.
    # Before the first snapshot, so that snapshot already reports them.
    coordinator.remember_proxies(
        own_proxy_records(
            dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id),
            DOMAIN,
        )
    )
    await coordinator.async_setup()
    entry.runtime_data = coordinator
    _async_save_store_at_stop(hass, entry, coordinator)
    if hass.state is not CoreState.running:
        # An ESPHome proxy can reconnect minutes after this runs. The offline
        # grace period is patience with the proxy, not with the startup.
        @callback
        def _on_started(_event: Event) -> None:
            coordinator.restart_offline_clock()

        _async_listen_started_once(hass, entry, _on_started)

    # Fire/clear persistent notifications as incidents appear and resolve, and
    # dismiss whatever is still up when the entry unloads, so a removed or
    # reloaded integration leaves no stale notification behind.
    manager = NotificationManager(hass, catalogue)
    # The same list on the bus, as `bluesight_incident` events, so an
    # automation is told an incident opened instead of having to notice.
    events = IncidentEvents(hass)
    # And, for a proxy that has stayed offline, a Repair offering to retire it.
    retirements = RetirementIssues(hass)
    # And, for a proxy that spends half the day with no free slot, a Repair
    # saying so -- not an incident: see `saturation_notice`.
    saturations = SaturationIssues(hass)
    # And, for an incident BlueSight can clear itself, a Repair offering the
    # fix; and for an integration it paused, one recalling the pause.
    remedies = RemedyIssues(hass)

    def _owner_title(entry_id: str) -> str:
        owner = hass.config_entries.async_get_entry(entry_id)
        return owner.title if owner is not None else entry_id
    # Read back by diagnostics, which must be able to say which incidents an
    # automation has been told are open.
    coordinator.incident_events = events

    @callback
    def _publish_incidents() -> None:
        data = coordinator.data

        def _can_disconnect(source: str, address: str) -> bool:
            return proxy_actions.can_disconnect(hass, coordinator, source, address)

        # Once, for both the Repairs and the notifications that point to them.
        offers = remedy_offers(
            data.incidents,
            lambda incident, remedy: remedy_placeholders(
                hass, coordinator, incident, remedy
            ),
            _can_disconnect,
        )
        manager.async_update(data.incidents, offers.keys())
        events.async_update(
            data.incidents, data.device_names, data.proxy_display_names,
            _can_disconnect,
        )
        retirements.async_update(
            data.proxies_health,
            data.proxy_display_names,
            coordinator.offline_seconds(),
        )
        saturations.async_update(
            coordinator.saturation_readings(), data.proxy_display_names
        )
        remedies.async_update(
            offers, coordinator.ledger.paused_entries(), _owner_title
        )

    _publish_incidents()
    entry.async_on_unload(manager.async_shutdown)
    entry.async_on_unload(events.async_shutdown)
    entry.async_on_unload(retirements.async_shutdown)
    entry.async_on_unload(saturations.async_shutdown)
    entry.async_on_unload(remedies.async_shutdown)
    entry.async_on_unload(coordinator.async_add_listener(_publish_incidents))

    # Reload the entry when the user edits options so new tunables take effect.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _async_register_services(hass)
    async_register_commands(hass)
    await _async_setup_card(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _shared_ledger(hass: HomeAssistant) -> ActionLedger:
    """The one ledger of what BlueSight did, kept outside the config entry.

    An options edit reloads the entry and builds a new coordinator. Had the
    ledger gone with the old one, an integration paused at that moment would
    stay unloaded with nothing left to recall the pause or end it. Memory only
    all the same: a Home Assistant restart loads every entry again, which ends
    every pause, so an empty ledger is then the right one.
    """
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_LEDGER not in data:
        data[DATA_LEDGER] = ActionLedger(time.monotonic)
    return data[DATA_LEDGER]


async def _async_end_all_pauses(hass: HomeAssistant) -> None:
    """End every pause BlueSight applied, and drop the ledger.

    For when BlueSight stops for good rather than for a moment: deleted, or
    disabled. Either way nothing is left to recall a pause or offer to end it,
    and the paused integrations would stay down until Home Assistant restarts.
    A plain reload keeps the ledger, and the pauses with it, for the entry to
    find again when it is set up.
    """
    ledger = hass.data.get(DOMAIN, {}).pop(DATA_LEDGER, None)
    if ledger is not None:
        await proxy_actions.async_resume_all(hass, ledger)
    if not hass.data.get(DOMAIN):
        hass.data.pop(DOMAIN, None)


async def async_remove_entry(
    hass: HomeAssistant, entry: BlueSightConfigEntry
) -> None:
    """BlueSight is being deleted: end every pause it applied, and take its
    card off the dashboard resources."""
    await _async_end_all_pauses(hass)
    await async_remove_resource(hass)


async def _async_setup_card(
    hass: HomeAssistant, entry: BlueSightConfigEntry
) -> None:
    """Serve the Lovelace card, then register it as a resource.

    The two halves are deliberately not done together. Serving the file needs
    nothing but the HTTP component, so it happens now. Registering the resource
    needs Lovelace, which is not up until Home Assistant has finished starting
    — a minute or more after the UI is reachable on a large install. Waiting
    for that to serve the file too would leave the dashboard rendering
    "Custom element doesn't exist" in the meantime.
    """
    # The cache key is a digest of the card file, not the version: the file is
    # served with 31 days of max-age, and a deploy that changed the card under
    # an unchanged version kept browsers on the old one. See `card_fingerprint`.
    fingerprint = await hass.async_add_executor_job(card_fingerprint)
    registration = JSModuleRegistration(hass, fingerprint)
    await registration.async_register_path()

    if hass.state is CoreState.running:
        await registration.async_register_resource()
        return

    async def _on_started(_event: Event) -> None:
        await registration.async_register_resource()

    _async_listen_started_once(hass, entry, _on_started)


@callback
def _async_listen_started_once(
    hass: HomeAssistant,
    entry: BlueSightConfigEntry,
    listener: Callable[[Event], Coroutine[Any, Any, None] | None],
) -> None:
    """Call ``listener`` once Home Assistant has started, unless the entry
    unloads first.

    A one-time listener removes itself when it fires. Its remover must then not
    be called again: Home Assistant logs "Unable to remove unknown job
    listener" with a traceback, which the first reload after a start (an
    options edit) did for each of the two listeners registered this way.
    """
    pending = True

    @callback
    def _fired(event: Event) -> None:
        nonlocal pending
        pending = False
        result = listener(event)
        if result is not None:
            entry.async_create_task(hass, result)

    remove = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _fired)

    @callback
    def _remove_if_pending() -> None:
        if pending:
            remove()

    entry.async_on_unload(_remove_if_pending)


@callback
def _async_save_store_at_stop(
    hass: HomeAssistant, entry: BlueSightConfigEntry, coordinator: BlueSightCoordinator
) -> None:
    """Have the coordinator write its store out when Home Assistant stops.

    ``async_listen`` and not ``async_listen_once``: the entry removes the
    listener when it unloads, and a one-time listener that already fired has
    removed itself, which Home Assistant logs as an error.
    """

    @callback
    def _on_stop(_event: Event) -> None:
        coordinator.async_save_before_stop()

    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _on_stop))


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    """Register the integration-level actions (idempotent).

    BlueSight is single-instance, so the action resolves the one loaded entry
    itself rather than taking a target.
    """
    if hass.services.has_service(DOMAIN, SERVICE_FORGET_PROXY):
        return

    async def _forget_proxy(call: ServiceCall) -> None:
        """Stop tracking a proxy, clearing its ``proxy_offline`` incident.

        A retired or replaced proxy is remembered forever, so its offline
        incident can never resolve on its own. This is the escape hatch.
        """
        source = normalize_address(call.data[ATTR_SOURCE])
        if await async_retire_proxy(hass, source):
            return
        # Still a registered scanner: forgotten as before, and seen again by
        # the refresh. Its device stays -- its entities are reporting.
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            entry.runtime_data.forget_proxy(source)
            await entry.runtime_data.async_request_refresh()

    # Admin only, like the actions below: it deletes the proxy's BlueSight
    # device, entities included. An automation still reaches it, since a call
    # without a user is not checked.
    async_register_admin_service(
        hass, DOMAIN, SERVICE_FORGET_PROXY, _forget_proxy, FORGET_PROXY_SCHEMA
    )

    # The actions that act on the network. Admin only: they restart
    # hardware and unload other integrations, which no dashboard user should
    # be able to do from a card they were merely shown. Every check and every
    # refusal lives in `proxy_actions`; these only find the coordinator.
    async def _restart_proxy(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await proxy_actions.async_restart_proxy(
                hass, entry.runtime_data,
                call.data[ATTR_SOURCE], call.data.get(ATTR_INCIDENT_KEY),
            )

    async def _disconnect_device(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await proxy_actions.async_disconnect_device(
                hass, entry.runtime_data,
                call.data[ATTR_SOURCE], call.data[ATTR_ADDRESS],
                call.data.get(ATTR_INCIDENT_KEY),
            )

    async def _reload_owner(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await proxy_actions.async_reload_owner(
                hass, entry.runtime_data,
                call.data[ATTR_ADDRESS], call.data.get(ATTR_INCIDENT_KEY),
            )

    async def _pause_owner(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await proxy_actions.async_pause_owner(
                hass, entry.runtime_data,
                call.data[ATTR_ADDRESS], call.data.get(ATTR_INCIDENT_KEY),
            )

    async def _resume_owner(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await proxy_actions.async_resume_owner(
                hass, entry.runtime_data, call.data[ATTR_ADDRESS]
            )

    for name, handler, schema in (
        (SERVICE_RESTART_PROXY, _restart_proxy, RESTART_PROXY_SCHEMA),
        (SERVICE_DISCONNECT_DEVICE, _disconnect_device, DISCONNECT_DEVICE_SCHEMA),
        (SERVICE_RELOAD_OWNER, _reload_owner, OWNER_INCIDENT_SCHEMA),
        (SERVICE_PAUSE_OWNER, _pause_owner, OWNER_INCIDENT_SCHEMA),
        (SERVICE_RESUME_OWNER, _resume_owner, RESUME_OWNER_SCHEMA),
    ):
        async_register_admin_service(hass, DOMAIN, name, handler, schema)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: BlueSightConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete the device of a proxy that is gone.

    Without this a retired proxy's device, and its five unavailable entities,
    had no Delete button at all. The hub device and a proxy that is still a
    registered scanner are refused.
    """
    coordinator = entry.runtime_data
    sources = [
        value
        for domain, value in device.identifiers
        if domain == DOMAIN and looks_like_mac(value)
    ]
    if not sources:
        return False
    # Every source judged before the verdict is taken: `retire_proxy` forgets
    # as it answers, and a short-circuiting `all()` over the calls themselves
    # would forget the first and then refuse the deletion because of a second.
    retired = [coordinator.retire_proxy(source) for source in sources]
    if not all(retired):
        return False
    await coordinator.async_request_refresh()
    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: BlueSightConfigEntry
) -> None:
    """Reload the entry so edited options are re-read at setup."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: BlueSightConfigEntry
) -> bool:
    """Unload the platforms first, then tear down the coordinator."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    # Disabling sets `disabled_by` and then reloads, which unloads and does not
    # set up again: this unload is the last thing BlueSight runs, so the pauses
    # end here. An options edit or a plain reload has no `disabled_by` and
    # keeps them.
    if entry.disabled_by is not None:
        await _async_end_all_pauses(hass)
    return unloaded
