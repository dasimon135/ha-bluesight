"""The WebSocket commands the card calls: timelines, pairing keys, actions.

Published on demand rather than on a sensor. A timeline changes with every
connection anywhere in the house, so keeping it in an attribute would push a
fresh copy to every open dashboard each time; the card only needs it for the
one device or proxy a person tapped.

Read-only, and open to any signed-in user, like the state the card already
reads: it says which proxy held a device and when, nothing that is not already
visible on the dashboard.

``bluesight/actions`` is read-only too. It says which actions the card may
offer in a detail, by the same checks the actions run, and whether the user
asking is an admin; acting goes through the admin-only ``bluesight.*``
actions, never through a WebSocket command.
"""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from . import proxy_actions
from .const import DOMAIN

COMMAND = f"{DOMAIN}/device_timeline"
PROXY_COMMAND = f"{DOMAIN}/proxy_timeline"
ACTIONS_COMMAND = f"{DOMAIN}/actions"
KEYS_COMMAND = f"{DOMAIN}/pairing_keys"


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    """Register the card's commands. Safe to call again on a reload."""
    websocket_api.async_register_command(hass, ws_device_timeline)
    websocket_api.async_register_command(hass, ws_proxy_timeline)
    websocket_api.async_register_command(hass, ws_actions)
    websocket_api.async_register_command(hass, ws_pairing_keys)


def _coordinator(hass, connection, msg):
    """The running coordinator, or None after telling the caller there is none."""
    entries = hass.config_entries.async_entries(DOMAIN)
    coordinator = getattr(entries[0], "runtime_data", None) if entries else None
    if coordinator is None:
        connection.send_error(msg["id"], "not_loaded", "BlueSight is not loaded")
    return coordinator


@websocket_api.websocket_command(
    {vol.Required("type"): COMMAND, vol.Required("address"): str}
)
@callback
def ws_device_timeline(hass, connection, msg) -> None:
    """Answer with the device's stays, or say BlueSight is not running."""
    coordinator = _coordinator(hass, connection, msg)
    if coordinator is not None:
        connection.send_result(msg["id"], coordinator.device_timeline(msg["address"]))


@websocket_api.websocket_command(
    {vol.Required("type"): PROXY_COMMAND, vol.Required("source"): str}
)
@callback
def ws_proxy_timeline(hass, connection, msg) -> None:
    """Answer with who held a slot on the proxy, or say BlueSight is not running."""
    coordinator = _coordinator(hass, connection, msg)
    if coordinator is not None:
        connection.send_result(msg["id"], coordinator.proxy_timeline(msg["source"]))


@websocket_api.websocket_command({vol.Required("type"): KEYS_COMMAND})
@callback
def ws_pairing_keys(hass, connection, msg) -> None:
    """Answer with which proxy holds a key for whom, or say BlueSight is not running."""
    coordinator = _coordinator(hass, connection, msg)
    if coordinator is not None:
        connection.send_result(msg["id"], coordinator.pairing_keys())


@websocket_api.websocket_command(
    {
        vol.Required("type"): ACTIONS_COMMAND,
        # One or the other: a proxy's detail asks by source, a device's by
        # address.
        vol.Exclusive("address", "target"): str,
        vol.Exclusive("source", "target"): str,
    }
)
@callback
def ws_actions(hass, connection, msg) -> None:
    """Answer with what a detail may offer, and whether the user is an admin."""
    if "address" not in msg and "source" not in msg:
        connection.send_error(msg["id"], "invalid_format", "address or source required")
        return
    coordinator = _coordinator(hass, connection, msg)
    if coordinator is None:
        return
    if "source" in msg:
        answer = proxy_actions.describe_proxy(hass, coordinator, msg["source"])
    else:
        answer = proxy_actions.describe_device(hass, coordinator, msg["address"])
    connection.send_result(msg["id"], {**answer, "admin": connection.user.is_admin})
