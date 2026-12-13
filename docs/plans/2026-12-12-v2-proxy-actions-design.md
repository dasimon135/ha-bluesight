# v2 proxy actions: design

Date: 2026-12-12. Target release: 0.13.0, the first step of the roadmap's
"v2: self-healing".

## Goal

BlueSight tells you what is wrong and what to do about it. This step lets it
do the simple part itself, on request: restart a proxy, reload the integration
that owns a device, or pause that integration while a pairing storm is cleared.

The four situations it has to shorten: a ghost or stuck slot, a device that
stays unreachable, a lost bond, a saturated proxy.

Nothing here runs on its own. Every action is asked for by a person, from a
Repair, the card, an automation or a phone notification.

## Scope: public mechanisms only

Three ways exist to act on a proxy:

| Mechanism | Allows | Cost |
| --- | --- | --- |
| Public Home Assistant entities and APIs | press the proxy's ESPHome `restart` button; reload or unload the owning config entry | no coupling, no reflash |
| The ESPHome integration's API client (`entry.runtime_data.client`) | disconnect one address, unpair, clear the GATT cache | relies on ESPHome integration internals |
| Actions in the BlueSight firmware component | the same as above, on a contract we own | reflash, equipped proxies only |

0.13.0 uses the first row only. Fine-grained actions (drop one link, remove a
bond on a proxy) are a separate piece of work whose mechanism is decided later.

habluetooth's `async_release_connection_slot` is not a remedy: it only clears
Home Assistant's bookkeeping and drops nothing on the proxy.

Saturation has no public remedy. No API lets BlueSight choose the path of a
connection another integration owns, and Home Assistant re-routes on its own
scoring. 0.13.0 offers nothing for it.

## Architecture: one core, four surfaces

A pure, HA-free `remedy_for(incident)` in `incident_policy.py` decides the
action. The `bluesight.*` actions are the only code that acts. Repairs, the
card and the phone blueprint all call those actions, so they always agree.

### Actions

Registered with `async_register_admin_service`: they restart hardware and
unload integrations.

| Action | Field | Effect |
| --- | --- | --- |
| `bluesight.restart_proxy` | `source` (proxy MAC) | presses the ESPHome `restart` button of the same device |
| `bluesight.reload_owner` | `address` (BLE device MAC) | reloads the config entry that owns the device, found through `device_index` |
| `bluesight.pause_owner` | `address` | unloads the owning config entry |
| `bluesight.resume_owner` | `address` | sets the paused entry up again |

Pause is an unload, not a disable. A Home Assistant restart resumes it, so a
thermostat cannot be left paused for good by mistake. A Repair stays open for
as long as the pause lasts.

Every refusal raises a translated `ServiceValidationError`: no restart button
on that proxy, owner not found, owner ambiguous (more than one entry claims the
address), entry already paused, incident already resolved, restart rate limit
hit. Ambiguity is refused, never guessed.

### Incident to remedy

| Incident | Remedy |
| --- | --- |
| `ghost_slot` | `restart_proxy` on the proxy holding the slot |
| `proxy_stalled` | `restart_proxy` |
| `deadlock` | `restart_proxy` on one of the two proxies, until fine-grained actions exist |
| `storm` | `pause_owner`, never `reload_owner`: a reload starts new attempts and keeps a BRC1H blocked |
| `bond_lost` | none automated: the explanation and a pointer to the owner's own pairing |
| `proxy_offline` | none |
| `proxy_reboot_storm` | none: a restart is the symptom, not the cure |

The `bluesight_incident` event gains `remedy` (action name or empty) and its
target, so an automation can offer the right button without redoing the logic.

### Surfaces

**Repairs.** A fixable issue opens only for an incident with a remedy and
closes when the incident resolves. Its flow has two steps, on the model of
`RetireProxyFlow`: what is happening and what the action will do, naming
everything that will stop ("restarting AtomeBuanderie also drops the 3 other
devices it serves"); then the confirmation and the call. The persistent
notification stays, with one added line pointing to Settings > Repairs.

**Card.** The proxy detail dialog gets "Restart proxy". The device detail
dialog gets "Reload", or "Pause" / "Resume" depending on state. Confirmation is
two clicks inside the button itself, never the browser's `confirm()`. Buttons
are hidden for non-admin users. The result or the error shows under the button.

**Phone.** A blueprint in the repository,
`blueprints/automation/bluesight/incident_actionable.yaml`. It listens to
`bluesight_incident` (`action: opened`, `initial: false`), adds a button only
when the event carries a `remedy`, waits for `mobile_app_notification_action`
and calls the matching `bluesight.*` action. BlueSight itself still sends
nothing to a phone. The blueprint never offers a pause for an entry that covers
more than one device: there is no second confirmation on a phone, so that case
goes to the Repair. The README carries the import link.

## Our actions versus our detectors

Each action produces the very signals BlueSight watches.

- **Restart.** The proxy leaves the bus for some tens of seconds and
  `ProxyHealth` books a reboot. The coordinator records every restart it asked
  for (source, time). A reboot seen within 5 minutes of one is expected: it
  counts neither in the reboot-storm window nor towards `proxy_offline`.
- **Pause.** Unloading the owner makes its entities unavailable as its slot is
  released, which is exactly what `ReleaseTracker` counts as a failed
  connection. Paused addresses are excluded from every detector while paused,
  and come back with empty windows on resume.
- **Reload.** One release on a briefly unavailable device, under the storm
  threshold, but excluded for 2 minutes all the same.

## Safeguards

- BlueSight restarts a given proxy at most once every 10 minutes. A second call
  is refused with the time of the first, so a looping automation cannot keep a
  proxy down.
- An action called for an incident that has already resolved does nothing.
- Restart and pause records live in memory, not in a `Store`. A Home Assistant
  restart ends every pause anyway, and starting clean is then correct.

## Testing

- Pure: `remedy_for` for all seven kinds; the expected-reboot window; paused
  addresses excluded from `ReleaseTracker`; the restart rate limit.
- Home Assistant fixtures (CI, Linux): each action on success and on every
  refusal, admin-only registration, the Repair flow, the `remedy` event fields.
- Real hardware, before any release: restart a proxy from the card and see no
  alert; pause then resume a Daikin BRC1H thermostat and see no storm reported;
  run the blueprint on a phone.

## Out of scope

- Disconnecting one address, unpairing or clearing the GATT cache on a proxy.
- Any remedy for saturation.
- Any action taken without a person asking for it.
