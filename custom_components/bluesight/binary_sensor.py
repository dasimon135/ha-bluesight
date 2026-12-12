"""Global incident binary sensor for BlueSight.

A single ``binary_sensor.bluesight_incident`` that reports a PROBLEM whenever
the coordinator has any open incidents, whether slot-layer (deadlock, ghost
slot, storm) or proxy-health (offline, stalled, reboot storm). The full
incident list is exposed as state attributes for at-a-glance triage.
"""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BlueSightConfigEntry
from .const import DOMAIN
from .coordinator import BlueSightCoordinator
from .model import ProxyHealth, normalize_address


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BlueSightConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the global incident sensor plus a per-proxy online sensor.

    The online sensors follow the same dynamic-add pattern as the slot
    sensors: a proxy can surface via its slot snapshot *or* its health
    snapshot, so newly-seen sources are drawn from the union of both.
    """
    coordinator = entry.runtime_data
    async_add_entities([IncidentBinarySensor(coordinator)])

    known_sources: set[str] = set()

    @callback
    def _add_new_proxies() -> None:
        new_entities: list[BinarySensorEntity] = []
        sources = {p.source for p in coordinator.data.proxies} | {
            h.source for h in coordinator.data.proxies_health
        }
        for source in sources:
            if source in known_sources:
                continue
            known_sources.add(source)
            new_entities.append(ProxyOnlineBinarySensor(coordinator, source))
        # Forget what the snapshots no longer mention. A proxy that is merely
        # offline stays in the health snapshot, so this only drops a *retired*
        # one -- whose device, and with it every entity below, Home Assistant
        # has just deleted. Without this the source stayed remembered forever
        # and a proxy that came back got no entities until the next reload.
        known_sources.intersection_update(sources)
        if new_entities:
            async_add_entities(new_entities)

    _add_new_proxies()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_proxies))


class IncidentBinarySensor(
    CoordinatorEntity[BlueSightCoordinator], BinarySensorEntity
):
    """On whenever the coordinator is tracking one or more incidents."""

    _attr_has_entity_name = True
    _attr_translation_key = "incident"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:bluetooth-alert"

    def __init__(self, coordinator: BlueSightCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_incident"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "service")},
            name="BlueSight",
        )

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data.incidents)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        incidents = self.coordinator.data.incidents
        names = self.coordinator.data.device_names
        proxy_names = self.coordinator.data.proxy_display_names
        return {
            "incident_count": len(incidents),
            # Ghost-slot verdicts are biased toward "alive" when the availability
            # lookup has failed; surface that so a degraded signal is never read
            # as a clean bill of health.
            "availability_degraded": self.coordinator.data.availability_degraded,
            "incidents": [
                {
                    "kind": incident.kind.value,
                    "address": incident.address,
                    # What Home Assistant calls this device, published *beside*
                    # the address and never instead of it. The address is the
                    # correlation key, and it is all there is for a peripheral
                    # the registry cannot account for -- which is itself a
                    # diagnostic, so an unknown device gets "" and lets the
                    # reader fall back to the address rather than be shown a
                    # confident wrong name.
                    "device_name": names.get(normalize_address(incident.address), ""),
                    "sources": incident.sources,
                    # The same names the detail sentence uses, so the card
                    # cannot label one proxy two ways in a single badge. Falls
                    # back to the source address per entry, never to a blank:
                    # this list is what identifies *where*.
                    "source_names": [
                        proxy_names.get(source, source)
                        for source in incident.sources
                    ],
                    "detail": incident.detail,
                }
                for incident in incidents
            ],
            # What BlueSight has paused. A paused device holds no slot and so
            # has no tile on the card; this is where the card finds it to
            # offer Resume. Always present, empty when nothing is paused.
            "paused": self.coordinator.paused_owners(),
        }


class ProxyOnlineBinarySensor(
    CoordinatorEntity[BlueSightCoordinator], BinarySensorEntity
):
    """On while a proxy is a current BLE scanner (per its health snapshot)."""

    _attr_has_entity_name = True
    _attr_translation_key = "online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: BlueSightCoordinator, source: str) -> None:
        super().__init__(coordinator)
        self._source = source
        self._attr_unique_id = f"{source}_online"
        health = self._health
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, source)},
            name=health.name if health is not None else source,
        )

    @property
    def _health(self) -> ProxyHealth | None:
        """Return this source's health snapshot, or None if it is gone."""
        for health in self.coordinator.data.proxies_health:
            if health.source == self._source:
                return health
        return None

    @property
    def available(self) -> bool:
        """Unavailable once the proxy drops out of the health snapshot."""
        return super().available and self._health is not None

    @property
    def is_on(self) -> bool | None:
        health = self._health
        return health.online if health is not None else None
