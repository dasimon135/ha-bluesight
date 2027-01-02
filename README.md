# BlueSight — Home Assistant integration

[![Release](https://img.shields.io/github/v/release/dasimon135/ha-bluesight)](https://github.com/dasimon135/ha-bluesight/releases)
[![Validate](https://github.com/dasimon135/ha-bluesight/actions/workflows/validate.yml/badge.svg)](https://github.com/dasimon135/ha-bluesight/actions/workflows/validate.yml)
[![Marketplace Default](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![License](https://img.shields.io/github/license/dasimon135/ha-bluesight)](LICENSE)

When a Bluetooth device in Home Assistant goes `unavailable` for no visible
reason, this tells you why.

Every ESPHome Bluetooth proxy can hold only a handful of Bluetooth connections
at once — three, usually. Home Assistant does not show you how many are in use
or which device is holding each one, so when they run out, devices simply stop
working and nothing says so. **BlueSight shows you those connections**, names
the device holding each one, and flags the three ways they go wrong.

> **What it does on its own:** nothing. BlueSight reads, and acts only when
> you ask it to: it can restart a proxy, or reload or pause the integration that
> owns a device, from a Repair, the card, an action or a phone notification. It
> never touches a pairing. It needs no firmware reflash (an optional ESPHome
> component adds more, including closing a single connection) and installs from the Marketplace like any other integration.

![The BlueSight card in its rings layout: five Bluetooth proxies as rings of connection slots, coloured by how well each device is heard, then the devices as tiles](https://raw.githubusercontent.com/dasimon135/ha-bluesight/main/docs/images/card_en.png)

*Five proxies, twelve slots. Each ring is a proxy and each segment a slot,
coloured by how well the device holding it is heard; the grey arc is the share
of the day the proxy had no free slot. Under the rings, the device that keeps
changing proxy comes first, outlined in amber. "No incidents" is the normal
reading: the card stays quiet until something is genuinely wrong. This is the
`layout: rings` view with example names; the default view is a row per slot,
described under [Dashboard](#dashboard).*

Tap a device to see which proxy held it, hour by hour:

![A device's detail: its signal, how many times it connected and changed proxy in 24 hours, a bar showing which proxy held it, and the Reload and Pause buttons](https://raw.githubusercontent.com/dasimon135/ha-bluesight/main/docs/images/card_detail_en.png)

Tap a ring for the other side of it, which devices held a slot on that proxy:

![A proxy's detail: how full it is, one bar per device that held a slot on it over the last 24 hours, and the Restart proxy button](https://raw.githubusercontent.com/dasimon135/ha-bluesight/main/docs/images/card_proxy_en.png)

*The buttons at the bottom are shown to admins only, and ask for a second
click before they run. See [Fixing from BlueSight](#fixing-from-bluesight).*

## Will this be useful to me?

**If you run ESPHome Bluetooth proxies**, and especially several of them, yes.
The more Bluetooth devices you have, the more often you meet the problems below.

**If your Bluetooth devices never misbehave**, it is a dashboard that says
everything is fine. That is a reasonable thing to own, but it is not urgent.

**It requires nothing new.** No hardware, no reflash, no configuration file. It
reads what Home Assistant and your proxies already know.

## The three failures it catches

Home Assistant already shows you what each proxy can *hear* — the Advertisement
Monitor added in 2025.2 does that well. What no tool shows is what each proxy is
*connected to*, and that is where these live:

- **A device that hogs every proxy.** One misbehaving device takes a connection
  on every proxy and never gives it back. The shared pool runs dry and unrelated
  devices go `unavailable` with no error anywhere. This is a real, documented
  failure — Home Assistant core issue
  [#176516](https://github.com/home-assistant/core/issues/176516) — and the only
  method offered in that thread is to turn on debug logs and read them by hand.
- **A connection held by something already dead.** The proxy still counts a
  device as connected while every one of that device's entities has gone
  `unavailable`. The slot is spent on nothing.
- **A device that keeps failing to pair.** It retries over and over in a tight
  burst, churning connections and destabilising the proxy for everything else.

## What it shows

Three detectors, running over the exact per-proxy slot allocations Home
Assistant already tracks internally:

| Detector | Fires when |
| --- | --- |
| **Deadlock** (`#176516`) | the same device address is allocated on **two or more distinct** proxies at once — a BLE peripheral can only be connected to one central, so the extra allocations are stale duplicates spending slots across the pool. |
| **Ghost slot** | an address is in a proxy's allocated list while its Home Assistant device is dead — the device is found in the registry (by MAC in `connections` or `identifiers`) and **all** its entities are `unavailable`. Availability is judged from entity state, not advertising: a connected device stops advertising, so advertisement presence would false-positive every healthy persistent connection. A device with no registry entry cannot be judged this way and is treated as alive — unless the proxy holding it runs the optional [ESPHome component](#measured-evidence-optional-esphome-component), which measures the connection's idle time directly instead. See [Known limitations](#known-limitations). |
| **Pairing storm** | a device's slot is released, over and over, while its Home Assistant device is unavailable — beyond the configured threshold inside the storm window. A best-effort heuristic on its own; on a proxy running the optional [ESPHome component](#measured-evidence-optional-esphome-component) the same window is fed real SMP-failure counts instead — see [Known limitations](#known-limitations). |

It surfaces the state as:

- **Per-proxy sensors** — `sensor.<proxy>_slots_used` and
  `sensor.<proxy>_slots_free`, with the total, free count, the list of
  allocated device addresses, and those same addresses resolved to Home
  Assistant devices as attributes.
- **A global incident binary sensor** — `binary_sensor.bluesight_incident`
  (device class `problem`), `on` whenever any incident is open, with the full
  incident list in its attributes.
- **Persistent notifications** — a human-readable alert is raised (and cleared)
  as incidents open and resolve.
- **A Lovelace card**: an optional custom card with three layouts (a row per
  slot, a ring per proxy, or the whole fleet on one line), a live incident feed
  and a per-device detail, plus a zero-JavaScript native-card fallback. See
  [Dashboard](#dashboard).

Detection is **read-only**. BlueSight never frees a slot on its own, forces an
unbond, or reflashes anything. The few things it can do, restart a proxy, close
one connection, or reload or pause an integration, it does only when a person asks: see
[Fixing from BlueSight](#fixing-from-bluesight).

### Which proxy, and why

Home Assistant picks the route to a device itself: by signal, minus penalties
for a proxy that is busy connecting, that has failed before, or that is down to
its last slot — and a proxy with **no** free slot is out of the running whatever
it hears. So a device can end up connected through the far side of the house,
and until now nothing said so.

Each entry of `allocated_devices` carries a `path`: what the proxy holding the
slot heard the device at, a `quality` band for that signal, and (only when
another proxy heard it *clearly* better) which one, at what signal, and whether
that proxy was full at the time. The card draws it under the device's name:

```
Madoka salon
● -82 dBm · fair · Proxy Salon heard it at -54, but was full
```

The band is `good` at -70 dBm and above, `fair` down to -85, `weak` below. Those
two lines are ours, not habluetooth's (it defines no notion of a good signal),
and they only pick the word and the dot's colour.

That last clause is the point: it turns an odd-looking route into an explained
one. **The reading is taken as the slot appears, or not at all** — a connected
device stops advertising, and every scanner forgets it minutes later, so there
is nothing to read afterwards. A slot already held when Home Assistant started
therefore has no `path`, and never will until it reconnects.

"Clearly better" is habluetooth's own margin (16 dB), not a threshold of ours:
signal wanders by several dB between two advertisements, and below that the
Bluetooth stack does not act on the difference either. **Nothing is judged from
this** — no incident is raised, for the reason [saturation](#saturation-is-measured-and-only-a-repair-judges-it)
raises none: what counts as a bad route is not knowable from one fleet.

### How often each device connects

A device that keeps reconnecting is the early form of most of what BlueSight
detects, but the storm window counts only *failures*, over a few minutes.
BlueSight now also counts every slot each device takes over the last 24 hours,
and how many of those went through a different proxy than the connection
before:

- each `allocated_devices` entry carries `history`: `{connections,
  proxy_changes}`, or `null` for a slot held since Home Assistant started;
- `sensor.bluesight_connections_24h` totals the fleet's connections and lists
  the 20 busiest devices in its `devices` attribute (kept out of the recorder,
  since it changes with every connection);
- the card adds a line from a device's second connection on:
  `12 connections in 24 h · 2 proxy changes`.

A connection here is a slot appearing, so a failed attempt counts too. Nothing
is judged from it: a sensor that wakes every five minutes connects 288 times a
day by design. The count lives in memory and starts again with Home Assistant;
`observed_s` says how much of the day it covers.

### A device away from its usual proxy

After a restart, or a proxy that was away for a moment, a device can land on
another proxy and stay there. It works, so no incident is raised, while the
proxy beside it sits empty and a busier one spends a slot on it.

BlueSight adds up the time each proxy holds each device, over seven days. A
proxy that held a device at least 70 % of the time, over at least 24 hours held
in total, is its usual one. When the device has been on another for ten minutes
and its usual proxy is online:

- its `allocated_devices` entry carries `usual`: `{source, name, key_missing}`,
  and `null` the rest of the time;
- the card adds a line: `Usually on AtomeMesh`;
- the device's detail offers *Send back to AtomeMesh* where the proxy holding it
  [can close a connection](#fixing-from-bluesight) and the usual one has a free
  slot. It closes the connection, and **Home Assistant then chooses the proxy**,
  which may be the same one again: the button then stays away for 30 minutes.

`key_missing` is true when the proxy holding the device has a pairing key for it
and the usual one reports that it has none. Going back would mean pairing again,
so the line says so and the button is not offered. It takes the ESPHome component
on both proxies to know; without it, `key_missing` stays false.

Nothing is said during a device's first 24 hours held, nor for one that only
connects for a few seconds at a time. A device you moved for good is pointed out
for a few days, until the balance tips.

## Proxy health

The v1 detectors watch what flows *through* the proxies. v1.2 adds a layer that
watches the **proxies themselves**. BlueSight reads the `habluetooth` scanner
registry Home Assistant already maintains — so this needs **zero user config** —
and raises three more incidents:

| Incident | Fires when |
| --- | --- |
| **Proxy offline** | a proxy that was online is no longer a registered scanner — it dropped off the bus. Check its power and Wi-Fi. |
| **Proxy stalled** | a proxy is still online but has not seen any Bluetooth advertisement for a while. It is up but deaf; power-cycle it. |
| **Proxy reboot storm** | a proxy registers and unregisters over and over inside the reboot window. Check its power supply or brownouts. |

It surfaces per-proxy health as two extra entities on each proxy device:

- `binary_sensor.<proxy>_online` (device class `connectivity`) — `on` while the
  proxy is a registered scanner, `off` the moment it is not. There is no grace
  period here: the sensor reports the fact, the **proxy offline** incident
  applies the patience — so an OTA update is a brief `off` and no alert.
- `sensor.<proxy>_last_device_seen` — seconds since the last advertisement that
  proxy heard, the signal behind the stalled detector.

Three new options tune it: the **stalled threshold** (how long a proxy may go
without an advertisement before it is flagged), the **reboot window**, and the
**reboot threshold** (register/unregister cycles within that window that trip a
reboot storm).

RAM, Wi-Fi signal, and uptime telemetry are **not** part of BlueSight at all.
They need per-proxy instrumentation, and when that instrumentation arrived in
0.6.0 it deliberately carried none of them: they describe the health of a *node*,
not of the connection layer, nothing in BlueSight would consume them, and ESPHome
already exposes all three directly if you want them on a dashboard.

## Measured evidence (optional ESPHome component)

Everything above runs on what Home Assistant already knows. Two things it does
not know, and cannot: **why a pairing failed** — the reason is raised as a
`BleakError` to whichever integration owns the connection and never becomes
state — and **what is in a proxy's bond store**, which lives in that proxy's NVS
flash and is not exposed over the ESPHome API at all.

An optional ESPHome component closes both gaps. It is a passive observer on the
proxy's BLE event stream that opens no connection and writes no bond. Unless you
turn on its [disconnect action](docs/esphome-component.md#closing-one-connection-on-request),
it only observes, and it publishes three text
sensors of raw facts: SMP failure counts, the bond list, and per-connection idle
time. It reaches no verdicts; the integration does, which is why a retune is an
options change and not a reflash. Two diagnoses become possible:

| Incident | Fires when |
| --- | --- |
| **Bond lost** | a device's pairing keeps failing on a proxy whose own bond store holds no entry for it. The remedy is exact, and is the whole reason this diagnosis is worth firmware: **re-pair through that specific proxy**. Bonds are stored per proxy, so pairing through whichever proxy Home Assistant happens to pick next will not fix it. |
| **Ghost slot, by idle time** | a slot **Home Assistant holds on that proxy** goes without GATT traffic for longer than the idle threshold, for a device Home Assistant does not manage. The entity-based ghost detector cannot judge such a device and treats it as alive; measured silence is the only way to see it at all. Only addresses habluetooth reports as allocated are judged, so a connection the node opened for itself — an ESPHome `ble_client:` link — is reported by the sensor and never mistaken for a stuck slot. It raises an ordinary `ghost_slot` incident — a new source of evidence, not a new kind. |

The bond list is also shown as it is: the card, or the popup of the one-line
card, ends with a folded *Pairing keys* section, which proxy holds a key for
which device. See [the card's page](docs/card.md).

It also upgrades storm detection from the heuristic to counted SMP failures —
**per proxy, never globally**. A real fleet is mixed, so it degrades proxy by
proxy: a flashed proxy contributes measurements while an unflashed one keeps
contributing inferred failures, into the same window and the same storm concept.
`Incident.evidence` records which was used.

**You do not need any of this.** BlueSight works with no firmware change, every
detector above keeps exactly its previous behaviour on a proxy that does not run
the component, and adding it to one proxy does not change how the others are
judged. Installation, the wire format, the two new diagnoses and how to verify
it is working are in **[docs/esphome-component.md](docs/esphome-component.md)**.

## Requirements

- **Home Assistant ≥ 2025.7** — the slot-allocation API arrived in 2025.2, but
  the proxy-health layer also needs `habluetooth`'s scanner-registration
  callbacks, which landed later. On an older release the integration fails to
  set up rather than degrading.
- **One or more ESPHome Bluetooth proxies** (or local adapters) that expose
  connection slots. With a single adapter you still get slot visibility and
  ghost/storm detection; the deadlock detector is most meaningful across
  multiple proxies.

## Installation

BlueSight is in the Marketplace (HACS before Home Assistant 2026.11), so
there is no custom repository to add. This button opens it there on your own Home
Assistant:

[![Open the BlueSight repository in the Home Assistant Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dasimon135&repository=ha-bluesight&category=integration)

1. Install **BlueSight** from that page. If the button does not reach your
   instance, open **Settings → Marketplace** and search for **BlueSight** instead.
2. Restart Home Assistant if it asks for it.
3. Go to **Settings → Devices & Services → Add Integration** and add
   **BlueSight**. It is single-instance and needs no configuration to start.

### Options

Open the integration's **Configure** dialog to tune:

| Option | Default | Meaning |
| --- | --- | --- |
| Storm window | 300 s | sliding window over which failed connections are counted (min 30 s). |
| Storm threshold | 5 | failed connections within the window that trip a storm incident (min 2). |
| Poll interval | 30 s | how often the coordinator refreshes its slot snapshot (min 5 s). |
| Stalled threshold | 180 s | how long a proxy may go without seeing any advertisement before it is flagged as stalled. |
| Reboot window | 600 s | sliding window over which proxy register/unregister cycles are counted. |
| Reboot threshold | 3 | reboots within the window that trip a reboot-storm incident. |
| Offline grace | 90 s | how long a proxy may be missing before it is reported offline. A proxy drops off the bus for ~20-30 s on every OTA update; 0 reports the first missing snapshot. |
| Idle-slot threshold | 1800 s | how long a held GATT connection may go without traffic before the slot is reported stuck (min 60 s). Needs the [BlueSight ESPHome component](docs/esphome-component.md) on the proxy. Set it above your quietest device: a working Daikin BRC1H thermostat here measured 430 s of GATT silence, and a lighting mesh nobody touches overnight is silent for hours. No one value fits every network — see [choosing a value](docs/esphome-component.md#choosing-idle_threshold_s). |

### Actions

| Action | What it does |
| --- | --- |
| `bluesight.restart_proxy` | Presses the restart button of a proxy (fields: `source`, and optionally `incident_key`). Every device it serves loses its connection while it reboots, for well under a minute. Refused within 10 minutes of the last restart BlueSight asked for, and when the proxy has no single restart button. **Admin only.** |
| `bluesight.disconnect_device` | Closes the connection one proxy holds to one device (fields: `source`, `address`, and optionally `incident_key`). The other devices on the proxy keep theirs, and the device's integration is free to reconnect. Needs the [BlueSight ESPHome component](docs/esphome-component.md#closing-one-connection-on-request) on that proxy with `disconnect_action: true`; refused otherwise. **Admin only.** |
| `bluesight.reload_owner` | Reloads the integration that owns a Bluetooth device (fields: `address`, optionally `incident_key`). **Admin only.** |
| `bluesight.pause_owner` | Unloads that integration, so it stops trying to connect (fields: `address`, optionally `incident_key`). Every device it owns stops with it. A Home Assistant restart resumes it, so a pause cannot be forgotten for good. **Admin only.** |
| `bluesight.resume_owner` | Sets an integration BlueSight paused up again (field: `address`). **Admin only.** |
| `bluesight.forget_proxy` | Stops tracking a proxy that is gone (field: `source`, its MAC): clears any open **proxy offline** incident and deletes the proxy's BlueSight device. A proxy seen online once is remembered for good — across restarts, from that device — so this is how you retire or replace one without leaving a permanent alert. Deleting the device from its page does the same. A proxy that is still a registered scanner cannot be retired either way. **Admin only.** |

### Repairs

**Proxy offline** has two causes with opposite remedies: the proxy is down, or
it is gone for good. The notification speaks to the first. Once a proxy has
stayed offline for **an hour**, a Repair asks about the second — *was it
retired?* — and its one button does what `bluesight.forget_proxy` does, by
name, without you having to find a MAC address. Do nothing and it clears itself
the moment the proxy comes back. An hour, and not the offline grace period,
so that an OTA update or a router reboot never asks anyone that question.

**A proxy that is often full** gets a Repair too, and that one is not an
incident: nothing is pushed and the incident sensor stays quiet. It appears
once a proxy, online and watched for at least 12 hours, has had no free slot
for **half** of the observed day, and goes away below a quarter. A proxy that is
full on purpose, dedicated to a few devices that hold permanent connections,
is a real case: ignore the Repair and it stays ignored. See
[saturation](#saturation-is-measured-and-only-a-repair-judges-it) for where the
line comes from.

**An incident BlueSight can fix** gets a Repair offering the fix: close a stuck
connection or restart the proxy holding it, or pause the integration behind a pairing storm. Its
confirmation names what will stop, and it closes when the incident resolves.
**A paused integration** gets one too, for as long as the pause lasts, with a
button to resume it. See [Fixing from BlueSight](#fixing-from-bluesight).

That hour is counted in wall time and survives restarts: BlueSight remembers
when it last saw each proxy. The **proxy offline** incident is judged on a
separate clock that *does* restart with Home Assistant, on purpose, because a
proxy taking two minutes to reconnect after a reboot is not offline in any
useful sense. The two questions are different, so they are timed differently.

### Events

`bluesight_incident` is fired once when an incident opens and once when it
resolves, so an automation is told instead of having to watch
`binary_sensor.bluesight_incident` and work out what changed in its attributes.

| Field | |
| --- | --- |
| `action` | `opened` or `resolved` |
| `kind` | `deadlock`, `ghost_slot`, `storm`, `bond_lost`, `proxy_offline`, `proxy_stalled`, `proxy_reboot_storm` |
| `address` | the device's address — or the proxy's, for the three `proxy_*` kinds |
| `device_name` | what Home Assistant calls that device, `""` if it cannot name it |
| `sources`, `source_names` | the proxies involved, as addresses and as the names you gave them |
| `detail` | the same sentence the incident sensor publishes, in the installation's language |
| `evidence` | `smp` when a proxy measured it, `heuristic` when it was inferred |
| `key` | the incident's identity: it stays the same while the numbers in `detail` move |
| `initial` | `true` when the incident was already open before BlueSight started looking |
| `remedy` | the action BlueSight offers for it, `restart_proxy`, `disconnect_device` or `pause_owner`, or `""` when there is none (see [Fixing from BlueSight](#fixing-from-bluesight)) |
| `remedy_target` | what that action acts on: the proxy's `source` for a restart or a disconnect (the device to disconnect is the event's `address`), the device's `address` for a pause; `""` when there is no remedy |

```yaml
triggers:
  - trigger: event
    event_type: bluesight_incident
    event_data:
      action: opened
      kind: bond_lost
actions:
  - action: notify.mobile_app_phone
    data:
      title: "{{ trigger.event.data.device_name or trigger.event.data.address }}"
      message: "{{ trigger.event.data.detail }}"
```

The precedence rules apply first, exactly as for the notifications: a missing
pairing key is one event, not a `bond_lost` and the `storm` it causes. A
`resolved` event carries the incident as it was last seen, including the
`initial` flag it opened with.

Reloading the integration resolves nothing and fires nothing. The incidents
still open afterwards are reported as `opened` again, because to the new run
they are, and **that is what `initial` is for**: a restart, or an options edit,
re-announces every open incident, and without the flag an automation would
notify again each time for a fault that never stopped. Match on it if you only
want the news:

```yaml
    event_data:
      action: opened
      initial: false
```

### Fixing from BlueSight

BlueSight can restart a proxy, close one connection, and reload, pause or resume the integration that
owns a device. **Nothing runs on its own.** Every action is asked for by a
person, from one of four places that all go through the same actions and
so refuse for the same reasons:

- a **Repair**, raised for an incident with a fix, which names everything the
  action will stop before you confirm;
- the **card**: a proxy's detail offers *Restart proxy*, a device's detail
  *Reload* and *Pause*, and *Disconnect from* the proxy holding it where that
  proxy can, or *Send back to* [its usual proxy](#a-device-away-from-its-usual-proxy). A paused device holds no slot and so has no tile: what
  BlueSight paused is listed under the incidents instead, each with *Resume*.
  A first click turns the button into *Confirm?*, the second does it. Shown to
  admins only;
- the [actions](#actions), from an automation or a script;
- a **phone notification**, with the blueprint below.

Which fix for which incident:

| Incident | Fix offered | Why |
| --- | --- | --- |
| `ghost_slot` | close that connection, or restart the proxy holding the slot | closing it leaves the proxy's other devices alone, but needs the ESPHome component; a restart works without it |
| `deadlock` | the same, on one of its two proxies, always the same one | freeing either side ends the duplicate |
| `proxy_stalled` | restart that proxy | it has stopped hearing anything |
| `storm` | pause the owning integration, never reload it | a reload starts new pairing attempts and keeps a refusing device blocked |
| `bond_lost` | none | the cure is a re-pair through that proxy, which only the owning integration can run |
| `proxy_offline` | none | the proxy cannot hear a restart |
| `proxy_reboot_storm` | none | restarts are the symptom |

**Closing one connection needs the ESPHome component**, with its
[`disconnect_action`](docs/esphome-component.md#closing-one-connection-on-request)
turned on. If the incident is still open after a disconnect, the fix offered for
the next 30 minutes is the restart.

**Restarting needs a restart button on the proxy.** BlueSight presses the
proxy's own ESPHome `restart` button, so the proxy's configuration needs one:

```yaml
button:
  - platform: restart
    name: Restart
```

ESPHome gives its *safe mode* and *factory reset* buttons the same `restart`
class. BlueSight never presses those: a factory reset wipes the proxy's pairing
keys. A proxy with no plain restart button, or with more than one, is refused
rather than guessed at, and gets no Repair. The same goes while the button is
unavailable, on a proxy that is offline for instance.

**What keeps it safe:**

- BlueSight restarts a given proxy at most once every 10 minutes, so a looping
  automation cannot keep it down.
- An action that names an incident (`incident_key`) does nothing once that
  incident has resolved, which is what makes a late tap on an old notification
  harmless.
- An integration that owns several devices is paused as a whole, and the Repair
  says how many. One that is shared or ambiguous is refused, never guessed.
- A pause is an unload, not a disable: a Home Assistant restart ends it.
  Deleting BlueSight ends every pause it applied.
- BlueSight does not read its own actions back as faults. The reboot it asked
  for raises no **reboot storm** and no **proxy offline**, and a disconnected,
  reloaded or paused device raises no storm or ghost slot.

**On your phone.** The blueprint
[`incident_actionable.yaml`](blueprints/automation/bluesight/incident_actionable.yaml)
sends new incidents to a phone running the Companion app, with a *Restart
proxy* or *Disconnect device* button when that is the fix. A pause is never one tap from a phone: its
button opens Settings > Repairs instead, where what it stops is listed. An
incident is sent only once it has stayed open for the *Hold-off* (2 minutes by
default, 0 to send at once): a slot can look stuck for a few seconds and clear
by itself, and a button for an incident already gone only teaches you to
ignore the button.

[![Import the blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fdasimon135%2Fha-bluesight%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fbluesight%2Fincident_actionable.yaml)

### Diagnostics

The integration's **⋮ → Download diagnostics** dumps the exact slot
allocations, per-proxy health, every open incident, and the current contents of
the storm and reboot windows. Attach it to a bug report. BLE addresses are *not*
redacted — they are the subject of the report, and a redacted dump cannot show
that the same address is held on two proxies.

If you run the [ESPHome component](docs/esphome-component.md), the dump's
`telemetry` section is where you check that it is actually being read:
`reporting` holds each proxy's raw reading (`absent` and `reporting` are stated
per signal, so "no telemetry" never looks like "nothing to report"), and
`silent_sources` names the proxies that sent nothing at all.

The dump also lists every BlueSight Repair and whether it was ignored
(`repairs`), the incident keys announced open on the bus (`open_event_keys`),
the readings the saturation Repair is judged on (`saturation`), and each
device's connections over the day (`connection_history`).

## Entities

| Entity | Type | State | Key attributes |
| --- | --- | --- | --- |
| `sensor.<proxy>_slots_used` | sensor | slots allocated on that proxy | `total`, `free`, `allocated` (list of MACs), `allocated_devices` (list of `{address, name, device_id, path, history}`, same slots in the same order, kept out of the recorder), `source` |
| `sensor.<proxy>_slots_free` | sensor | slots still free on that proxy | — |
| `binary_sensor.<proxy>_online` | binary_sensor (`connectivity`) | `on` while the proxy is a registered scanner | — |
| `sensor.<proxy>_last_device_seen` | sensor (`duration`, seconds) | seconds since that proxy last heard an advertisement; for an offline proxy, since it was last seen online, across restarts | `device_count`, `connectable`, `online` |
| `sensor.<proxy>_saturation_24h` | sensor (`%`) | share of the last 24h that proxy spent with **no free slot** | `longest_saturated_s`, `episodes`, `observed_s`, `window_s`, `source` |
| `sensor.bluesight_connections_24h` | sensor | slots taken across the fleet over the last 24h | `devices` (the 20 busiest: `{address, name, connections, proxy_changes, proxies, hourly}`, where `hourly` is 24 counts, oldest hour first), `observed_s`, `window_s` |
| `binary_sensor.bluesight_incident` | binary_sensor (`problem`) | `on` when any incident is open | `incident_count`, `availability_degraded`, `incidents` (list of `{kind, address, device_name, sources, source_names, detail}`, where `device_name` is what Home Assistant calls the peripheral — `""` when it cannot name it — and `source_names` the proxies named the way the detail sentence names them; `kind` ∈ `deadlock` / `ghost_slot` / `storm` / `bond_lost` / `proxy_offline` / `proxy_stalled` / `proxy_reboot_storm`) |

### Saturation is measured, and only a Repair judges it

`sensor.<proxy>_saturation_24h` raises no incident. A proxy dedicated to three
permanent connections is saturated *by design*, so the measurement was published
for weeks before any line was drawn on it, the way `idle_threshold_s` went from
an argued 300s to a measured 1800s.

The one line drawn since comes from nine weeks of this sensor on one fleet of
four proxies. Ordinary weeks averaged under 2 % of the day full; the two real
episodes on two proxies, one of them lasting five weeks, averaged 35 to 61 %. Half the day sits clearly between the
two, and that is where the [Repair](#repairs) appears. One fleet is still one
fleet, which is why it is a Repair you can ignore rather than an alert.

It is still the most useful number here when nothing is wrong. A proxy sitting
near 100% while its neighbours idle is why a device will go `unavailable` with
no error days from now: the next connection that needs that proxy will not get
in. Nothing else in Home Assistant can see this, because it needs per-proxy
slot accounting.

Read the attributes alongside the percentage. Ten one-second squeezes and one
ten-minute lockout give the same ratio and mean nothing alike —
`longest_saturated_s` and `episodes` are what separate them, and `observed_s`
says how much evidence any of it rests on (the window is in memory, so it
restarts with Home Assistant; the sensor's own recorder history does not).

`paused` lists the integrations BlueSight has paused, as `{owner, address,
devices}`, empty when there are none: `address` is what `bluesight.resume_owner`
takes.

`availability_degraded` turns `true` if the device/entity registry lookup behind
ghost-slot detection ever fails. Ghost verdicts are biased toward "alive", so a
degraded signal means *absence of ghost incidents proves nothing* — it is
surfaced here rather than only in the log.

Each proxy is registered as its own Home Assistant device carrying its two slot
sensors; the incident binary sensor and the connections sensor live on a single
**BlueSight** service device.

## Dashboard

BlueSight ships an optional custom Lovelace card plus a native-card fallback
you can paste with no custom JavaScript. Both read the entities above. Full
setup — resource registration, the `custom:bluesight-card` config, and the
native fallback YAML — is in **[docs/card.md](docs/card.md)**.

> The card draws one row per connection slot, naming the device that holds it.
> On a large fleet that gets tall: `show_devices: false` puts the pips back on
> a single line and drops the names. See
> [docs/card.md](docs/card.md#show_devices-false--the-squares-on-one-line).

> **`layout: tile` is the whole fleet on one line** — a coloured dot, the slots
> in use, the open incidents — and tapping it opens the full card in a popup.
> Green means nothing is wrong, amber and red are the incident feed's own
> colours, and grey means the diagnostic itself is not answering. For a
> dashboard where BlueSight is something you check rather than something you
> watch. See [docs/card.md](docs/card.md#layout-tile--the-whole-fleet-on-one-line).

> **`layout: rings` draws each proxy as a ring of slots**: one segment per
> slot, coloured by how well the device in it is heard, with the share of the
> day the proxy was full around it. A strip above sums the fleet up, and the
> devices follow as tiles with the ones to look at first on top, each with its
> day as a row of bars. Tap one to see which proxy held it, hour by hour; tap a ring to see which devices held a slot on that proxy. For a
> fleet where the question is *what needs a look*, not *who holds slot two*. See [docs/card.md](docs/card.md#layout-rings-a-ring-per-proxy).

> The detail is not an entity: the card asks for it when you tap, over
> read-only WebSocket commands, `bluesight/device_timeline` and
> `bluesight/proxy_timeline` (and `bluesight/pairing_keys` for the
> *Pairing keys* section), plus `bluesight/actions` for an admin, which says
> which [fixes](#fixing-from-bluesight) the detail may offer. The timeline changes
> with every connection in the house and would otherwise be pushed to every open
> dashboard. That is why the integration depends on `websocket_api`. Stays are
> recorded from 0.11.0 on, so the timeline fills over the first 24 hours.

> Since 0.4.0 the card ships **inside the integration**, so the Marketplace delivers it
> along with everything else and the integration serves and registers it
> itself — no copying, no resource to declare. YAML-mode dashboards still
> declare the resource by hand, since Home Assistant does not let an
> integration write to a YAML-managed resource list; that one line is in
> [docs/card.md](docs/card.md).

## Languages

Incident details, persistent notifications, the custom Lovelace card and the
entity names are translated. **English and French** ship today; anything else falls back to
English, key by key, so a partial translation is never worse than no
translation. Adding a language is one JSON file and no code — see
**[docs/translations.md](docs/translations.md)**.

Which language a surface speaks depends on *whose* it is:

| Surface | Language it uses |
| --- | --- |
| The `detail` field on each incident, persistent notifications, and entity names (`Slots Used`, `Online`, …) | the **installation's** — `hass.config.language` |
| The custom Lovelace card | the **viewer's** — their Home Assistant profile language |

So two people can read one dashboard in two languages at the same time. The
card is the only surface that varies per person, and deliberately so: `detail`
is a published attribute that user automations format their own push
notifications from, so it is rendered once, in the installation's language, and
the card prints it as it arrives rather than re-translating it.

Incident `kind` values (`deadlock`, `ghost_slot`, …) are machine identifiers and
are never translated — only the labels the card puts on them.

One consequence of translated entity names is Home Assistant's, not BlueSight's:
on an install in one of some forty languages, French among them, a **newly
created** entity gets its id from the translated name —
`sensor.proxy_salon_slots_utilises` rather than `..._slots_used`. Entities that
already exist keep the id they have. The card does not care either way: it finds
a proxy's entities through the entity registry, by what they are, and only falls
back to the `_slots_used` suffix on a Home Assistant too old to offer one. If you
list entities by hand with `proxies:`, use whatever ids your install gave them.

## How it works

BlueSight is deliberately split into pure logic and a thin Home Assistant
shell:

- **Pure logic** (`model.py`, `detector.py`, `window.py`, `storm_signal.py`,
  `availability.py`, `incident_policy.py`, `rendering.py`, `saturation.py`,
  `history.py`, `path.py`) takes plain snapshots
  of proxy slot state plus the rolling event windows and returns incidents,
  and turns the keys and parameters those incidents carry into prose. It imports
  no Home Assistant code and is unit-tested on its own.
- **`locale.py`** is the only other Home Assistant-free module, and the only one
  that touches the filesystem: it reads the string catalogues that
  `rendering.py` renders from. They live under the card's `www` tree, so the
  backend reads the very same files the card fetches over HTTP — one source of
  truth for both halves.
- **`adapter.py`** is the *only* module that touches the `habluetooth` manager
  (`async_current_allocations()` / `async_register_allocation_callback()` for
  slots, `async_current_scanners()` /
  `async_register_scanner_registration_callback()` for proxy health). All
  version-sensitive, semi-internal access is isolated here behind a stable
  interface, so the rest of the code never sees HA internals. This is the
  isolation the design calls out as `_internals`/adapter containment.
- **The coordinator** (`coordinator.py`) subscribes to the `habluetooth`
  allocation callback, maintains the sliding window, runs the detectors, and
  drives the entities and notifications.

Because the slot data comes from `habluetooth`'s structured allocation API, slot
visibility is **exact, not inferred** — precisely the data `#176516` lacks — and
the deadlock detector is an exact intersection of allocated lists across
proxies.

## Roadmap

- **v1 — detect + advise (shipped).** Read-only. Slots, deadlock, ghost, and
  storm detection; entities, notifications, and the card.
- **v1.2 — proxy health (shipped, 0.2.0).** Offline, stalled, and reboot-storm
  detection from the scanner registry; per-proxy online / last-seen entities.
- **0.3.0 — audit pass (shipped).** A rebuilt storm signal, an offline grace
  period and a `forget_proxy` action, diagnostics, and stable proxy naming.
- **0.4.0 — the card ships with the integration (shipped).** HACS delivers the
  Lovelace card, and the integration serves it and registers its dashboard
  resource itself — replacing two manual steps that failed silently.
- **0.5.0 — internationalisation (shipped).** Incident details, persistent
  notifications and the card follow the user's language; English and French
  ship. The backend renders in the installation's language, the card in the
  viewer's profile language.
- **0.6.0 — measured evidence, and who holds each slot (shipped).** An optional
  ESPHome component publishes what the Home Assistant API cannot see — SMP
  (pairing) failures and the proxy's own bond store — which upgrades storm
  detection from heuristic to measurement and adds two diagnoses: **bond lost**,
  and ghost slots judged by measured idle time for devices Home Assistant does
  not manage. Evidence is replaced **per proxy**, so a mixed fleet improves proxy
  by proxy and an unflashed proxy is judged exactly as it was before. The card
  gained a slot rack that names the device holding each slot. Two items from the
  v1.5 sketch did **not** ship: connection-reject counts, which remain a possible
  addition, and BLE RAM, which is node health rather than connection-layer
  evidence and which ESPHome already exposes on its own.
- **0.7.0 to 0.12.0: pressure, reach and reading (shipped).** The saturation
  measurement (0.7), the one-line `tile` layout (0.8), incident
  events and the retirement Repair (0.9), signal quality and reconnection
  counts per device (0.10), and the `rings` layout with device tiles and a
  per-device timeline (0.11), and a per-proxy one, opened by tapping a ring
  (0.12). Release notes are on the
  [releases page](https://github.com/dasimon135/ha-bluesight/releases).
- **v2: self-healing, partly shipped (0.13.0, 0.14.0).** Fixes on request through public
  Home Assistant mechanisms only: restart a proxy, reload, pause or resume the
  integration that owns a device, from a Repair, the card, an action or a phone.
  Then, in 0.14.0, a finer one through the optional ESPHome component: closing
  one connection on one proxy. Still to come: removing a pairing key on one proxy,
  whose mechanism is not decided yet. Nothing will run without a person asking.
- **0.15.0: the usual proxy (shipped).** BlueSight learns which proxy usually
  holds each device, says when one has settled elsewhere, and offers to send it
  back. See
  [A device away from its usual proxy](#a-device-away-from-its-usual-proxy).
- **0.16.0: pairing keys (shipped).** The card shows which proxy holds a pairing
  key for which device, on proxies that run the ESPHome component. Display only.
  See [the card's page](docs/card.md).

## Known limitations

BlueSight is honest about its edges:

- **Storm detection is a best-effort heuristic on any proxy that does not
  measure it.** With HA-only data there are no raw SMP-failure counters, so
  BlueSight infers a failed connection from the only thing it can observe: a slot
  **released** while the device it belonged to is unavailable. A healthy poll
  cycle also releases its slot, but leaves its entities available, so it is not
  counted. It is a useful early warning, not a precise SMP tally. The optional
  [ESPHome component](docs/esphome-component.md) replaces it with a counted one —
  but **per proxy**, so on a mixed fleet the heuristic and every edge below are
  still live on each proxy that does not run it, and the integration keeps
  working with no proxy running it at all. Wherever the heuristic is what is
  available, it also inherits the ghost-slot limitation below: a device Home
  Assistant does not manage can never be judged as failing.
- **Ghost detection judges HA-managed devices from entity state, and everything
  else only where a proxy measures it.** Availability comes from the device's
  Home Assistant entities, so a slot held for a device that has no registry entry
  (an unmanaged BLE peripheral HA does not track) is treated as alive rather than
  flagged. This is deliberate — the alternative, advertisement presence,
  false-positives every healthy persistent connection. The optional
  [ESPHome component](docs/esphome-component.md) removes that blind spot on the
  proxies that run it, because it sees the connection itself and can measure how
  long it has been silent — for the slots Home Assistant holds there, which is
  the subset it judges; on a proxy without it, an unmanaged device is still
  never flagged. Measured silence is not proof either — a legitimately quiet link
  looks identical to a stuck one — which is why the idle threshold is a tunable
  with a floor rather than a constant. See
  [docs/esphome-component.md](docs/esphome-component.md).
- **The measured path has edges of its own.** On a proxy that counts SMP
  failures, those counts are the *only* thing feeding the storm window for the
  devices it holds — a released slot is no longer read as a failure there,
  because the same failed pairing would otherwise be counted twice. The price is
  that a connection which fails before pairing is ever attempted (a timeout, a
  device out of range) is not a storm event on that proxy: it is a **pairing**
  storm that is measured, and only that. A device using a resolvable
  private address is reported by the bond store, and by the pairing-failure
  event, under its *identity* address — which may not be the address habluetooth
  knows it by. The two then fail to correlate and **bond lost** simply does not
  fire: a false negative, never a false positive. And a proxy whose bond store is
  too large to fit in a Home Assistant entity state leaves the list unpublished
  rather than truncating it, because a truncated list reads as "unbonded", which
  is exactly what **bond lost** fires on. Both are detailed in
  [docs/esphome-component.md](docs/esphome-component.md).
- **The custom card needs a browser to eyeball.** The entities and notifications
  work headless, but the pip/feed visualisation is a dashboard card you have to
  look at.
- **Internal-API coupling is contained, not eliminated.** BlueSight rides the
  semi-public `habluetooth` allocation API. That coupling is isolated to
  `adapter.py`, so an upstream change touches one module — but a sufficiently
  large `habluetooth` change could still require an adapter update.
- **Plurals only distinguish one from many.** The string catalogue has a
  singular and a plural form per counted message, which is all English and
  French need. Languages with richer plural rules — Polish, Russian, Arabic and
  others — cannot be translated correctly until the renderer learns their
  categories. Adding such a language is a code change, not just a catalogue.

## Support

Open an issue here for anything about this integration — a bug, a question, or a
feature request. Forum threads are for general discussion and user-to-user help;
nothing raised there is tracked, and it can be lost. An issue cannot.

Before you open one, read [Known limitations](#known-limitations). Several of the behaviours
reported as bugs are heuristics working as designed, and the section says which.

To get a useful answer on the first exchange, include:

- your Home Assistant version and the version of this integration;
- the adapters and ESPHome proxies involved — board, ESPHome version, and how
  many of each;
- the diagnostics download (Settings → Devices & services → BlueSight → **⋮** →
  *Download diagnostics*);
- a debug log, plus what you did, what you expected, and what happened instead.

### Staying informed

New versions are announced here first. A short note may follow in the forum
thread, but this page is the only complete record. To hear about one:

- **the Marketplace already offers you the update**, release notes included — nothing to do;
- subscribe to `https://github.com/dasimon135/ha-bluesight/releases.atom` in any
  RSS reader, or inside Home Assistant through the `feedreader` integration;
- or use **Watch → Custom → Releases** on this repository.

### How replies are written

Some triage replies here are drafted by an agent that reads this repository's
README and source, then posts a single comment: an answer, a request for the
missing information, or a diagnosis. Those comments say so on their last line.

Three things that never happen:

- **No reply is posted without me running it.** Nothing is triggered
  automatically by opening an issue. I start each triage myself and read what
  goes out.
- **The agent never changes code.** No commits, no branches, no pull requests.
  A proposed fix appears as a diff inside the comment and nothing more.
- **Nothing is posted anywhere by a tool.** On
  [community.home-assistant.io](https://community.home-assistant.io), on the
  HACF forum and everywhere else, every reply is posted by me, in my own name,
  after I have read it. The agent has no account there and never sends a word.

If a triage reply is wrong or misses the point, say so in the thread. I read
every issue myself and I would rather know.

## License

[MIT](LICENSE) © 2026 David Simon.
