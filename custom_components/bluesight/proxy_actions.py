"""Restart a proxy, disconnect a device, or reload, pause or resume its owner.

The only code in BlueSight that acts on the network. Four surfaces reach it --
the ``bluesight.*`` actions, the Repairs, the card through ``bluesight/actions``
and, through those actions, the phone blueprint -- so every check and every
refusal is written once, here, and they all say the same thing.

Public Home Assistant mechanisms only: a proxy is restarted by pressing its
own ESPHome restart button, one connection is closed by the action BlueSight's
ESPHome component adds where its user turned that on, an owner is reloaded,
unloaded or set up again through the config-entry API. Nothing reaches
into another integration's internals. See
``docs/plans/2026-12-12-v2-proxy-actions-design.md``.

Every refusal is a translated :class:`ServiceValidationError`. Its
``translation_key`` doubles as the Repair flows' abort reason and as the
``reason`` :func:`describe_proxy` and :func:`describe_device` report, so a
surface that only wants to know *whether* it may offer a button asks the very
same checks the action will run.

Each action writes the ledger *before* it acts. The reboot, the unload and the
reload all produce signals a detector watches, and the snapshot they trigger
must already know they were asked for.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .action_ledger import ActionLedger
from .const import DOMAIN
from .device_index import (
    ble_addresses,
    device_entries,
    disconnect_action,
    owner_of_address,
    registry_devices,
    restart_button,
)
from .model import normalize_address

if TYPE_CHECKING:
    from .coordinator import BlueSightCoordinator


def refusal(key: str, **placeholders: object) -> ServiceValidationError:
    """A translated refusal. Public for the Repair flows, which refuse in the
    same words when an issue asks for something they cannot run."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()},
    )


def _check_incident(
    coordinator: BlueSightCoordinator, incident_key: str | None
) -> None:
    """Refuse an action asked for an incident that is no longer open.

    What makes a stale phone button, tapped an hour after the fault cleared
    on its own, do nothing at all.
    """
    if incident_key is None:
        return
    data = coordinator.data
    open_keys = {i.key for i in data.incidents} if data is not None else set()
    if incident_key not in open_keys:
        raise refusal("incident_resolved")


def _proxy_name(coordinator: BlueSightCoordinator, source: str) -> str:
    data = coordinator.data
    names = data.proxy_display_names if data is not None else {}
    return names.get(source, source)


def _restart_entity(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, source: str
) -> str:
    """The restart button to press for ``source``; raises if there is none
    BlueSight may press right now."""
    device_id = coordinator.proxy_device_id_for(source)
    if device_id is None:
        raise refusal("proxy_unknown", source=source)
    proxy = _proxy_name(coordinator, source)
    entities = er.async_entries_for_device(er.async_get(hass), device_id)
    entity_id = restart_button(
        (
            e.entity_id,
            e.device_class or e.original_device_class,
            e.name or e.original_name or "",
            e.unique_id,
        )
        for e in entities
    )
    if entity_id is None:
        raise refusal("no_restart_button", proxy=proxy)
    left = coordinator.ledger.restart_cooldown_left(source)
    if left is not None:
        raise refusal(
            "restart_cooldown", proxy=proxy, minutes=max(1, math.ceil(left / 60))
        )
    # Home Assistant skips an entity that is unavailable or has no state (it is
    # disabled, or ESPHome is not loaded) without raising, so the press would be
    # reported as done and booked as a restart. After the cooldown on purpose: a
    # proxy still coming back from our own restart is unavailable too, and how
    # long to wait is the better answer.
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        raise refusal("restart_unavailable", proxy=proxy)
    return entity_id


def _disconnect_service(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    source: str,
    *,
    from_snapshot: bool = False,
) -> str:
    """The ESPHome action that closes a connection on ``source``; raises if the
    proxy does not have it.

    ``from_snapshot`` is for the offer, worked out on every snapshot; see
    :meth:`.coordinator.BlueSightCoordinator.proxy_device_id_for`.
    """
    if from_snapshot:
        device_id = coordinator.proxy_device_id_for(source, from_snapshot=True)
    else:
        device_id = coordinator.proxy_device_id_for(source)
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    if device is None:
        raise refusal("proxy_unknown", source=source)
    for entry_id in sorted(device_entries(device)):
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != "esphome":
            continue
        # The node name as ESPHome last reported it, which the action is named
        # after. The entry's title is the friendly name and would not do.
        node = entry.data.get("device_name")
        if node and hass.services.has_service("esphome", disconnect_action(node)):
            return disconnect_action(node)
    raise refusal("disconnect_unsupported", proxy=_proxy_name(coordinator, source))


def _holders(coordinator: BlueSightCoordinator, address: str) -> list[str]:
    """The proxies holding a slot for ``address`` right now, sorted."""
    data = coordinator.data
    return sorted(
        normalize_address(p.source)
        for p in (data.proxies if data is not None else [])
        if address in {normalize_address(a) for a in p.allocated}
    )


def can_disconnect(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, source: str, address: str
) -> bool:
    """Whether closing this connection is the remedy to offer for it.

    No once it was just tried: an incident still open after that needs the
    restart, and :func:`.incident_policy.remedy_for` falls back to it.
    """
    if coordinator.ledger.disconnect_tried(source, address):
        return False
    try:
        _disconnect_service(
            hass, coordinator, normalize_address(source), from_snapshot=True
        )
    except ServiceValidationError:
        return False
    return True


def _send_back_to(
    coordinator: BlueSightCoordinator, source: str, address: str
) -> str:
    """The name of the proxy that closing this connection may send the device
    back to, or ``""`` when it is not worth trying.

    Not when the device is where it usually is, when its usual proxy has no
    free slot or no pairing key for it, nor when this was just tried: Home
    Assistant chose this proxy again, and would once more.
    """
    if coordinator.ledger.disconnect_tried(source, address):
        return ""
    proxies = {normalize_address(p.source): p for p in coordinator.data.proxies}
    usual = proxies[source].usuals.get(address)
    if usual is None or usual["key_missing"]:
        return ""
    target = proxies.get(str(usual["source"]))
    # Absent is not full: an adapter holding nothing may report no allocation.
    if target is not None and target.free <= 0:
        return ""
    return str(usual["name"])


def _owner(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, address: str
) -> ConfigEntry:
    """The config entry that owns the device at ``address``; raises when it
    cannot be told for certain, or when it is BlueSight itself.

    Asked of every registry device declaring the address, not of the one the
    snapshot's index happens to keep: see :func:`.device_index.owner_of_address`
    for why one address can sit on devices of two integrations. A walk of the
    whole registry, which is fine on a person's click and is never done on a
    snapshot.
    """
    entry_id = owner_of_address(
        registry_devices(dr.async_get(hass)), address, dr.CONNECTION_BLUETOOTH
    )
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is None:
        raise refusal("owner_unknown", address=address)
    if entry.domain == DOMAIN:
        raise refusal("owner_is_bluesight", address=address)
    return entry


def _entry_devices(hass: HomeAssistant, entry_id: str) -> list:
    return dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)


def _entry_addresses(hass: HomeAssistant, entry_id: str) -> list[str]:
    """Every BLE address the entry's devices declare, sorted: one integration
    can own several devices, and a pause or a reload stops all of them. Read
    off the devices themselves, so an address the snapshot's index files
    under another integration's device is still quieted."""
    return sorted(
        {
            address
            for device in _entry_devices(hass, entry_id)
            for address in ble_addresses(device, dr.CONNECTION_BLUETOOTH)
        }
    )


async def async_restart_proxy(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    source: str,
    incident_key: str | None = None,
) -> None:
    """Press the restart button of proxy ``source``."""
    source = normalize_address(source)
    _check_incident(coordinator, incident_key)
    entity_id = _restart_entity(hass, coordinator, source)
    # Before the press: the proxy drops off the bus within the second, and the
    # reboot it books must already read as expected.
    coordinator.ledger.record_restart(source)
    try:
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
    except HomeAssistantError:
        # Nothing restarted. Left on record, the entry would hold the cooldown
        # and make a real reboot or outage of this proxy read as expected.
        coordinator.ledger.forget_restart(source)
        raise
    await coordinator.async_request_refresh()


async def async_disconnect_device(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    source: str,
    address: str,
    incident_key: str | None = None,
) -> None:
    """Close the connection proxy ``source`` holds to ``address``.

    Every other device on the proxy keeps its connection. Nothing keeps this
    one away either: the integration that owns it is free to reconnect.
    """
    source = normalize_address(source)
    address = normalize_address(address)
    _check_incident(coordinator, incident_key)
    action = _disconnect_service(hass, coordinator, source)
    if source not in _holders(coordinator, address):
        raise refusal(
            "device_not_on_proxy",
            address=address, proxy=_proxy_name(coordinator, source),
        )
    coordinator.ledger.record_disconnect(source, address)
    try:
        await hass.services.async_call(
            "esphome", action, {"address": address}, blocking=True
        )
    except HomeAssistantError as err:
        # Never reached the proxy: neither a reason to look away from the
        # device, nor an attempt that makes a restart the next thing to offer.
        coordinator.ledger.forget_disconnect(source, address)
        raise refusal(
            "disconnect_failed", proxy=_proxy_name(coordinator, source)
        ) from err
    # No refresh, unlike the others. The action returns before the link is
    # down, so a snapshot taken here would still see the slot held, just after
    # an attempt, and offer a restart for a moment. The release itself pushes
    # a snapshot.


async def async_reload_owner(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    address: str,
    incident_key: str | None = None,
) -> None:
    """Reload the integration that owns the device at ``address``."""
    address = normalize_address(address)
    _check_incident(coordinator, incident_key)
    entry = _owner(hass, coordinator, address)
    if coordinator.ledger.entry_paused(entry.entry_id):
        # A reload would set a paused integration up again behind the ledger's
        # back, leaving a pause on record for an integration that is running.
        raise refusal("owner_paused", owner=entry.title)
    for a in _entry_addresses(hass, entry.entry_id):
        coordinator.ledger.record_reload(a)
    await hass.config_entries.async_reload(entry.entry_id)
    await coordinator.async_request_refresh()


async def async_pause_owner(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    address: str,
    incident_key: str | None = None,
) -> None:
    """Unload the integration that owns the device at ``address``.

    An unload, never ``async_set_disabled_by``: a disable survives a Home
    Assistant restart, and the design wants a pause that cannot be forgotten
    for good. Setup loads every entry again at start.
    """
    address = normalize_address(address)
    _check_incident(coordinator, incident_key)
    entry = _owner(hass, coordinator, address)
    if coordinator.ledger.entry_paused(entry.entry_id):
        raise refusal("owner_paused", owner=entry.title)
    addresses = _entry_addresses(hass, entry.entry_id)
    coordinator.ledger.pause(entry.entry_id, addresses)
    try:
        unloaded = await hass.config_entries.async_unload(entry.entry_id)
    except HomeAssistantError as err:
        # Home Assistant raises instead of answering False for an entry it is
        # still setting up (OperationNotAllowed), which is exactly what an
        # integration retrying its connection in a storm is.
        coordinator.ledger.resume(entry.entry_id)
        raise refusal("pause_failed", owner=entry.title) from err
    if not unloaded:
        coordinator.ledger.resume(entry.entry_id)
        raise refusal("pause_failed", owner=entry.title)
    # The storm that led here was the reason for the pause; left in the window
    # it would keep the incident, and its Repair offering a pause, open on a
    # device that is no longer even trying. Only once the unload went through:
    # a pause that failed leaves the storm as it was.
    for a in addresses:
        coordinator.storm_window.forget(a)
    await coordinator.async_request_refresh()


async def async_resume_owner(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, address: str
) -> None:
    """Set up again the integration BlueSight paused for ``address``."""
    address = normalize_address(address)
    entry = _owner(hass, coordinator, address)
    if not coordinator.ledger.entry_paused(entry.entry_id):
        raise refusal("owner_not_paused", owner=entry.title)
    addresses = await _async_end_pause(hass, coordinator.ledger, entry.entry_id)
    # Start from an empty window: whatever was booked while paused is about
    # the pause, not about the device.
    for a in addresses:
        coordinator.storm_window.forget(a)
    await coordinator.async_request_refresh()


async def _async_end_pause(
    hass: HomeAssistant, ledger: ActionLedger, entry_id: str
) -> list[str]:
    """Set a paused entry up again and forget the pause; its addresses.

    Set up only if it is still unloaded. Someone may have reloaded it from its
    own page meanwhile, and setting up a loaded entry raises: the pause is then
    over already and only needs forgetting. An entry deleted meanwhile has
    nothing left to set up either.
    """
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is not None and entry.state is ConfigEntryState.NOT_LOADED:
        await hass.config_entries.async_setup(entry_id)
    return ledger.resume(entry_id) or []


async def async_resume_all(hass: HomeAssistant, ledger: ActionLedger) -> None:
    """End every pause BlueSight applied. For BlueSight's own removal.

    With BlueSight gone nothing would recall a pause or offer to end it, and
    the paused integrations would stay down until Home Assistant restarts.
    """
    for entry_id in sorted(ledger.paused_entries()):
        await _async_end_pause(hass, ledger, entry_id)


def describe_paused(hass: HomeAssistant, ledger: ActionLedger) -> list[dict[str, Any]]:
    """The integrations BlueSight has paused, for the card, sorted by name.

    A paused device holds no slot, so the card has no tile of it to offer
    Resume from; this list is what it offers it from instead. ``address`` is
    any one of the entry's addresses, which is what ``resume_owner`` takes. An
    entry deleted while paused is left out: nothing is left to set up, and a
    Resume shown for it could only be refused.
    """
    paused = []
    for entry_id, addresses in ledger.paused_entries().items():
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or not addresses:
            continue
        paused.append(
            {
                "owner": entry.title,
                "address": addresses[0],
                "devices": len(_entry_devices(hass, entry_id)),
            }
        )
    return sorted(paused, key=lambda p: (p["owner"], p["address"]))


def describe_proxy(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, source: str
) -> dict[str, Any]:
    """What the card may offer for a proxy, by the checks the action runs.

    ``reason`` is the refusal a restart would meet right now, ``""`` if none;
    ``devices`` is how many slots the proxy holds, which is how many devices a
    restart drops.
    """
    source = normalize_address(source)
    reason = ""
    try:
        _restart_entity(hass, coordinator, source)
    except ServiceValidationError as err:
        reason = err.translation_key or ""
    data = coordinator.data
    held = next(
        (
            len(p.allocated)
            for p in (data.proxies if data is not None else [])
            if normalize_address(p.source) == source
        ),
        0,
    )
    return {"restart": reason == "", "reason": reason, "devices": held}


def describe_device(
    hass: HomeAssistant, coordinator: BlueSightCoordinator, address: str
) -> dict[str, Any]:
    """What the card may offer for a device: who owns it, whether BlueSight
    paused that owner, how many devices the owner covers, and the proxies
    whose connection to it BlueSight can close. ``send_back`` names the proxy
    the device is usually on, where closing that connection may return it there.

    The last does not depend on the owner: a device no integration here owns
    can still be holding a slot."""
    address = normalize_address(address)
    disconnect = []
    for source in _holders(coordinator, address):
        try:
            _disconnect_service(hass, coordinator, source)
        except ServiceValidationError:
            continue
        disconnect.append(
            {
                "source": source,
                "proxy": _proxy_name(coordinator, source),
                "send_back": _send_back_to(coordinator, source, address),
            }
        )
    try:
        entry = _owner(hass, coordinator, address)
    except ServiceValidationError as err:
        return {
            "owner": "",
            "paused": False,
            "devices": 0,
            "reason": err.translation_key or "",
            "disconnect": disconnect,
        }
    return {
        "owner": entry.title,
        "paused": coordinator.ledger.entry_paused(entry.entry_id),
        "devices": len(_entry_devices(hass, entry.entry_id)),
        "reason": "",
        "disconnect": disconnect,
    }
