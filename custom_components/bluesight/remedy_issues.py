"""The Repairs that offer an incident's remedy, and the one that recalls a pause.

The persistent notification says what is wrong; the Repair is where the fix is
offered, behind a confirmation that names everything the action will stop. One
fixable issue per open incident that has a remedy (see
:func:`.incident_policy.remedy_for`), closed when the incident resolves, and
one per integration BlueSight has paused, for as long as the pause lasts: an
unloaded thermostat integration reads as nothing at all in Home Assistant, and
the user must not have to remember why.

The reconcile is pure but for the issue registry. What each Repair says comes
from callables the caller injects, so the HA lookups behind them
(:func:`remedy_placeholders`) stay out of the part the tests drive.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    SERVICE_DISCONNECT_DEVICE,
    SERVICE_PAUSE_OWNER,
    SERVICE_RESTART_PROXY,
)
from .incident_policy import (
    CanDisconnect,
    Remedy,
    cannot_disconnect,
    dedupe_incidents,
    key_slug,
    remedy_for,
)
from .model import Incident, normalize_address
from .proxy_actions import describe_device, describe_proxy

if TYPE_CHECKING:
    from .coordinator import BlueSightCoordinator

REMEDY_PREFIX = "remedy_"
PAUSED_PREFIX = "owner_paused_"

#: Placeholders for one incident's Repair, or None when the action could not
#: run at all and no Repair should be offered.
Placeholders = Callable[[Incident, Remedy], dict[str, str] | None]


@dataclass(frozen=True, slots=True)
class RemedyOffer:
    """A Repair offered for one incident: the action and what it says."""

    remedy: Remedy
    placeholders: dict[str, str]


def remedy_offers(
    incidents: list[Incident],
    placeholders: Placeholders,
    can_disconnect: CanDisconnect = cannot_disconnect,
) -> dict[str, RemedyOffer]:
    """The incidents a Repair is offered for, by incident key.

    The one check both the Repairs and the notification's pointer to them go
    through, computed once per snapshot and handed to each, so a notification
    never points to a Repair that was not raised. Deduplicated as the
    notifications are, so one fault is one Repair.
    """
    offers: dict[str, RemedyOffer] = {}
    for incident in dedupe_incidents(incidents):
        remedy = remedy_for(incident, can_disconnect)
        if remedy is None:
            continue
        said = placeholders(incident, remedy)
        if said is not None:
            offers[incident.key] = RemedyOffer(remedy, said)
    return offers


def remedy_placeholders(
    hass: HomeAssistant,
    coordinator: BlueSightCoordinator,
    incident: Incident,
    remedy: Remedy,
) -> dict[str, str] | None:
    """What the Repair for ``incident`` says, by the checks the action runs.

    None when the action is certain to be refused: a proxy with no restart
    button BlueSight may press, a device with no single owner. A Repair whose
    button can only fail is a second, worse, notification. A restart still in
    its cooldown is offered all the same, since that refusal passes and says
    how long it has left.
    """
    data = coordinator.data
    if remedy.action == SERVICE_RESTART_PROXY:
        described = describe_proxy(hass, coordinator, remedy.target)
        if not described["restart"] and described["reason"] != "restart_cooldown":
            return None
        # The devices a restart drops besides the one this incident is about,
        # which the Repair is offering to help.
        own = any(
            normalize_address(p.source) == remedy.target
            and normalize_address(incident.address)
            in {normalize_address(a) for a in p.allocated}
            for p in data.proxies
        )
        return {
            "proxy": data.proxy_display_names.get(remedy.target, remedy.target),
            "devices": str(max(0, described["devices"] - (1 if own else 0))),
        }
    if remedy.action == SERVICE_DISCONNECT_DEVICE:
        # Only ever the remedy where the proxy has the action: `remedy_for`
        # asked before choosing it.
        return {
            "device": data.device_names.get(remedy.address) or remedy.address,
            "proxy": data.proxy_display_names.get(remedy.target, remedy.target),
        }
    if remedy.action == SERVICE_PAUSE_OWNER:
        described = describe_device(hass, coordinator, remedy.target)
        if described["reason"] or described["paused"]:
            return None
        return {
            "device": data.device_names.get(remedy.target) or remedy.target,
            "owner": described["owner"],
            "devices": str(described["devices"]),
        }
    return None


class RemedyIssues:
    """Raise and clear the remedy Repairs and the pause reminders."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        # Issue id -> the arguments it was raised with, so a standing issue is
        # rewritten only when what it says changes, not on every snapshot.
        self._raised: dict[str, dict] = {}

    @callback
    def async_update(
        self,
        offers: dict[str, RemedyOffer],
        paused: dict[str, list[str]],
        owner_title: Callable[[str], str],
    ) -> None:
        """Reconcile both kinds of issue against the latest snapshot.

        ``offers`` is :func:`remedy_offers`; ``paused`` is
        :meth:`.ActionLedger.paused_entries`; ``owner_title`` names a config
        entry by its id.
        """
        wanted: dict[str, dict] = {}
        for key, offer in offers.items():
            remedy, said = offer.remedy, offer.placeholders
            wanted[f"{REMEDY_PREFIX}{key_slug(key)}"] = {
                "translation_key": f"remedy_{remedy.action}",
                "translation_placeholders": said,
                # Handed to the fix flow: what to do, to what, and for which
                # incident, so a Repair left open after its incident resolved
                # is refused rather than acted on.
                "data": {
                    "action": remedy.action,
                    "target": remedy.target,
                    "incident_key": key,
                    **({"address": remedy.address} if remedy.address else {}),
                    **said,
                },
            }
        for entry_id, addresses in paused.items():
            if not addresses:
                continue
            owner = owner_title(entry_id)
            wanted[f"{PAUSED_PREFIX}{entry_id}"] = {
                "translation_key": "owner_paused",
                "translation_placeholders": {"owner": owner},
                # Resuming acts on an address, as `bluesight.resume_owner` does;
                # any of the entry's addresses leads back to the same entry.
                "data": {"address": addresses[0], "owner": owner},
            }

        for issue_id in sorted(self._raised.keys() - wanted.keys()):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for issue_id, kwargs in wanted.items():
            if self._raised.get(issue_id) == kwargs:
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                **kwargs,
            )
        self._raised = wanted

    @callback
    def async_shutdown(self) -> None:
        """Take every Repair down with the entry that raised it."""
        for issue_id in sorted(self._raised):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._raised = {}
