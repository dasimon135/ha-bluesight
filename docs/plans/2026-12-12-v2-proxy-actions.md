# v2 proxy actions Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Let BlueSight restart a proxy, reload the integration that owns a
device, and pause or resume that integration, on request, from four surfaces
(actions, Repairs, the card, a phone blueprint), without its own detectors
mistaking those actions for faults.

**Architecture:** A pure `remedy_for(incident)` in `incident_policy.py` picks
the action; a pure `ActionLedger` remembers what BlueSight did (restarts,
reloads, pauses) and answers "is this reboot expected?" and "which addresses
are quiet?"; a thin HA module `proxy_actions.py` does the acting and is the
only code that does. Services, Repairs, the WebSocket command behind the card
and the blueprint all go through it. Design:
`docs/plans/2026-12-12-v2-proxy-actions-design.md`.

**Tech Stack:** Python 3.14, Home Assistant custom integration, habluetooth,
pytest (pure tests on Windows; HA-fixture tests on CI/Linux), vanilla JS card
tested under Node through `tests/card_harness.js`.

---

## Ground rules for whoever executes this

- Work in a worktree, never in the root checkout:
  `git worktree add .worktrees/v2-actions -b feat/v2-proxy-actions origin/main`
  then cherry-pick the two plan commits from `docs/v2-proxy-actions-design`.
- Run the suite from the repo root with `py -3.14 -m pytest -q -rs`. A bare
  `py` now starts Python 3.15, which has no pytest. Baseline on 2026-12-12:
  `1064 passed, 1 skipped`, the skip being `test_config_flow.py`. Every task
  ends with the full suite green, not just its own file, and with the skip
  list read: more than that one skip means the run proved less than it says.
- The HA-fixture tests (Tasks 6, 7, 8) skip on Windows, since their plugin
  imports the Unix-only `fcntl`. Run them in a Linux container that mirrors
  the CI job in `validate.yml`: Python 3.14 plus Node (the card tests need
  it), `pip install -r requirements_test.txt`, then
  `python -m pytest --override-ini "addopts="`. Do not add
  `-p pytest_homeassistant_custom_component.plugins`: the plugin already
  autoloads once `addopts` is cleared, and pytest aborts with "Plugin already
  registered under a different name".
- `ruff check .` must stay clean (CI runs it).
- Public text (code comments, strings, README, commits) is English. The French
  catalogue (`fr.json`, `incidents.fr.json`) is the only French. Never use the
  em dash character in any new text.
- Comments in this codebase explain *why*, at length where the reason is not
  obvious. Match that; do not add comments that restate the code.
- Every user-visible string goes through a catalogue. `test_catalogue_files.py`
  and `test_card_locale.py` fail on a key present in one language only, on
  mismatched placeholders, and on card English that differs from
  `incidents.en.json`.
- Commit after each task with the message given, ending with:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`

---

### Task 1: `remedy_for`, the one place that maps an incident to an action

**Files:**
- Modify: `custom_components/bluesight/const.py` (append constants)
- Modify: `custom_components/bluesight/incident_policy.py` (append)
- Test: `tests/test_remedy.py` (create)

**Step 1: Write the failing test**

```python
"""Which action fixes which incident, decided once for every surface.

The Repair, the card, the event and the phone blueprint all ask this function;
none of them decides on its own, so they cannot disagree.
"""
from __future__ import annotations

import pytest

from custom_components.bluesight.incident_policy import Remedy, remedy_for
from custom_components.bluesight.model import Incident, IncidentKind

DEV = "aa:bb:cc:dd:ee:01"
P1 = "D0:CF:13:0F:05:5A"
P2 = "D0:CF:13:0E:C9:2A"


def test_a_ghost_slot_restarts_the_proxy_holding_it():
    inc = Incident(IncidentKind.GHOST_SLOT, DEV, [P1])
    assert remedy_for(inc) == Remedy("restart_proxy", P1)


def test_a_deadlock_restarts_one_of_its_proxies_always_the_same_one():
    a = Incident(IncidentKind.DEADLOCK, DEV, [P2, P1])
    b = Incident(IncidentKind.DEADLOCK, DEV, [P1, P2])
    assert remedy_for(a) == remedy_for(b) == Remedy("restart_proxy", P2)


def test_a_stalled_proxy_restarts_itself():
    inc = Incident(IncidentKind.PROXY_STALLED, P1.lower(), [P1])
    assert remedy_for(inc) == Remedy("restart_proxy", P1)


def test_a_storm_pauses_the_owner_and_never_reloads_it():
    inc = Incident(IncidentKind.STORM, DEV, [])
    assert remedy_for(inc) == Remedy("pause_owner", DEV.upper())


@pytest.mark.parametrize(
    "kind",
    [IncidentKind.BOND_LOST, IncidentKind.PROXY_OFFLINE, IncidentKind.PROXY_REBOOT_STORM],
)
def test_kinds_with_no_safe_action_get_none(kind):
    assert remedy_for(Incident(kind, DEV, [P1])) is None


def test_a_slot_incident_naming_no_proxy_gets_none():
    assert remedy_for(Incident(IncidentKind.GHOST_SLOT, DEV, [])) is None


def test_every_kind_is_decided():
    """A new kind must be added here on purpose, not fall through by accident."""
    for kind in IncidentKind:
        remedy_for(Incident(kind, DEV, [P1]))  # must not raise
```

**Step 2: Run it, expect an ImportError**

Run: `py -3.14 -m pytest tests/test_remedy.py -q`
Expected: FAIL, `cannot import name 'Remedy'`.

**Step 3: Implement**

Append to `const.py`:

```python
#: The actions BlueSight can take on request. Also the values of an event's
#: ``remedy`` field, so an automation can call ``bluesight.<remedy>`` directly.
SERVICE_RESTART_PROXY = "restart_proxy"
SERVICE_RELOAD_OWNER = "reload_owner"
SERVICE_PAUSE_OWNER = "pause_owner"
SERVICE_RESUME_OWNER = "resume_owner"
ATTR_ADDRESS = "address"
ATTR_INCIDENT_KEY = "incident_key"
```

Append to `incident_policy.py` (add `from dataclasses import dataclass` and
the two `SERVICE_*` imports at the top):

```python
@dataclass(frozen=True, slots=True)
class Remedy:
    """An action that clears an incident, and what it acts on.

    ``target`` is a proxy source for ``restart_proxy`` and a device address for
    ``pause_owner``, normalized either way.
    """

    action: str
    target: str


def remedy_for(incident: Incident) -> Remedy | None:
    """The one action BlueSight offers for ``incident``, or None.

    Every surface asks this and none decides on its own. The mapping, and why:

    * ``GHOST_SLOT``, ``DEADLOCK``: the slot is stuck on a proxy and a restart
      is the only public way to free it. A deadlock names two proxies; the
      first in sorted order is restarted, so two surfaces offer the same one.
    * ``PROXY_STALLED``: the proxy itself has stopped hearing anything.
    * ``STORM``: pause the owner. Never reload it: a reload starts new pairing
      attempts and keeps a thermostat that is refusing them blocked.
    * ``BOND_LOST``: the cure is a re-pair through one proxy, which only the
      owning integration can run. Nothing to press.
    * ``PROXY_OFFLINE``: the proxy cannot hear a restart.
    * ``PROXY_REBOOT_STORM``: restarts are the symptom.
    """
    kind = incident.kind
    if kind in (IncidentKind.GHOST_SLOT, IncidentKind.DEADLOCK):
        if not incident.sources:
            return None
        source = sorted(normalize_address(s) for s in incident.sources)[0]
        return Remedy(SERVICE_RESTART_PROXY, source)
    if kind is IncidentKind.PROXY_STALLED:
        return Remedy(SERVICE_RESTART_PROXY, normalize_address(incident.address))
    if kind is IncidentKind.STORM:
        return Remedy(SERVICE_PAUSE_OWNER, normalize_address(incident.address))
    return None
```

Note: `test_a_deadlock...` expects `P2` (`D0:CF:13:0E...` sorts before
`D0:CF:13:0F...`). Check that the sort gives that before trusting the test.

**Step 4: Run the file, then the suite**

Run: `py -3.14 -m pytest tests/test_remedy.py -q` then `py -3.14 -m pytest -q`
Expected: all pass.

**Step 5: Commit**

```bash
git add custom_components/bluesight/const.py custom_components/bluesight/incident_policy.py tests/test_remedy.py
git commit -m "feat: decide one remedy per incident kind"
```

---

### Task 2: the remedy on the `bluesight_incident` event

**Files:**
- Modify: `custom_components/bluesight/incident_policy.py` (`event_payload`)
- Modify: `tests/test_events.py` (the exact-dict assertion near the top)

**Step 1: Update the existing exact-payload test, add two**

In `test_the_payload_carries_the_fields_already_apart`, add to the expected
dict (the ghost incident's proxy is `PROXY`):

```python
        "remedy": "restart_proxy",
        "remedy_target": PROXY,
```

Then append:

```python
def test_a_storm_offers_the_pause_of_its_owner():
    payload = event_payload("opened", _storm(), {}, {})
    assert (payload["remedy"], payload["remedy_target"]) == ("pause_owner", ADDR)


def test_an_incident_with_no_remedy_says_so_with_empty_strings():
    """Empty, not absent: a field that comes and goes is a second shape for
    every template to handle."""
    inc = Incident(IncidentKind.PROXY_OFFLINE, PROXY, [PROXY])
    payload = event_payload("opened", inc, {}, {})
    assert (payload["remedy"], payload["remedy_target"]) == ("", "")
```

**Step 2: Run, expect the first test to fail on the missing keys**

Run: `py -3.14 -m pytest tests/test_events.py -q`

**Step 3: Implement**

In `event_payload`, compute `remedy = remedy_for(incident)` and add:

```python
        "remedy": remedy.action if remedy else "",
        "remedy_target": remedy.target if remedy else "",
```

Extend its docstring: the two fields name the action BlueSight would offer for
this incident (see `remedy_for`), so a phone automation can offer the same
button the Repair does.

**Step 4: Run the suite.** Expected: green. If another test asserts the exact
payload (grep `"initial": False` in `tests/`), add the two keys there too.

**Step 5: Commit** `feat: carry the remedy on the incident event`

---

### Task 3: `ActionLedger`, what BlueSight did and when

**Files:**
- Create: `custom_components/bluesight/action_ledger.py`
- Modify: `custom_components/bluesight/window.py` (add `forget`)
- Test: `tests/test_action_ledger.py`, `tests/test_window.py` (append; create
  if absent, check with `ls tests | grep window`)

**Step 1: Failing tests**

```python
"""What BlueSight did, so its detectors do not read it back as a fault."""
from __future__ import annotations

from custom_components.bluesight.action_ledger import (
    EXPECTED_REBOOT_S,
    RELOAD_QUIET_S,
    RESTART_COOLDOWN_S,
    ActionLedger,
)

P = "D0:CF:13:0F:05:5A"
DEV = "AA:BB:CC:DD:EE:01"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_restart_makes_the_next_reboot_expected_for_five_minutes():
    clock = Clock()
    ledger = ActionLedger(clock)
    assert not ledger.reboot_expected(P)
    ledger.record_restart(P.lower())
    assert ledger.reboot_expected(P)
    clock.now += EXPECTED_REBOOT_S + 1
    assert not ledger.reboot_expected(P)


def test_a_second_restart_inside_the_cooldown_is_refused_with_the_first_time():
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_restart(P)
    clock.now += 60
    assert ledger.restart_blocked_since(P) == 1000.0
    clock.now = 1000.0 + RESTART_COOLDOWN_S + 1
    assert ledger.restart_blocked_since(P) is None


def test_a_reload_quiets_the_address_for_two_minutes():
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_reload(DEV.lower())
    assert ledger.quiet_addresses() == {DEV}
    clock.now += RELOAD_QUIET_S + 1
    assert ledger.quiet_addresses() == set()


def test_a_paused_entry_quiets_all_its_addresses_until_resumed():
    ledger = ActionLedger(Clock())
    ledger.pause("entry1", [DEV, "AA:BB:CC:DD:EE:02"])
    assert ledger.entry_paused("entry1")
    assert ledger.quiet_addresses() == {DEV, "AA:BB:CC:DD:EE:02"}
    assert ledger.resume("entry1") == [DEV, "AA:BB:CC:DD:EE:02"]
    assert not ledger.entry_paused("entry1")
    assert ledger.quiet_addresses() == set()


def test_resuming_an_entry_that_is_not_paused_returns_none():
    assert ActionLedger(Clock()).resume("nope") is None
```

For the window:

```python
def test_forget_drops_an_address_and_its_events():
    clock = [0.0]
    window = FailureWindow(300, 3, clock=lambda: clock[0])
    for _ in range(5):
        window.record("AA")
    window.forget("AA")
    assert window.count("AA") == 0
    assert "AA" not in window.addresses()
    window.forget("never-seen")  # must not raise
```

**Step 2: Run, expect ImportError / AttributeError.**

**Step 3: Implement**

`window.py`, in `FailureWindow`:

```python
    def forget(self, address: str) -> None:
        """Drop every event for ``address``.

        For a device BlueSight has just paused: its open storm was the reason
        for the pause, and leaving the failures in the window would keep the
        incident, and its Repair offering a pause, open on a device that is no
        longer even trying.
        """
        self._events.pop(address, None)
```

`action_ledger.py`:

```python
"""What BlueSight itself did to the network, and for how long it matters.

No Home Assistant dependency; fully unit-testable with plain pytest.

Every action BlueSight can take produces the signal one of its own detectors
watches. A restart is a reboot and a stretch offline. A pause unloads an
integration, which releases its slots while its entities read unavailable:
word for word what :class:`.storm_signal.ReleaseTracker` counts as a failed
connection. A reload does the same, once. This ledger is how the coordinator
tells its own doing from a fault.

Memory only, on purpose. A Home Assistant restart ends every pause (a pause is
an unload, and setup loads every entry again) and every expected reboot is
long over by the time it is back, so an empty ledger is the right state after
one.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .model import normalize_address

#: How long after BlueSight asks a proxy to restart its reboot is its own doing.
#: An ESP32 is back on the bus in well under a minute; five leaves room for a
#: slow Wi-Fi association without stretching into the next real fault.
EXPECTED_REBOOT_S = 300.0
#: The least time between two restarts of one proxy by BlueSight. What stops a
#: looping automation from keeping a proxy down.
RESTART_COOLDOWN_S = 600.0
#: How long a reloaded device is left out of the detectors. A reload is one
#: release while the entities are briefly unavailable.
RELOAD_QUIET_S = 120.0


class ActionLedger:
    """Restarts, reloads and pauses BlueSight performed."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._restarts: dict[str, float] = {}
        self._reloads: dict[str, float] = {}
        self._paused: dict[str, list[str]] = {}

    def record_restart(self, source: str) -> None:
        self._restarts[normalize_address(source)] = self._clock()

    def restart_blocked_since(self, source: str) -> float | None:
        """When BlueSight last restarted ``source``, if still inside the cooldown."""
        at = self._restarts.get(normalize_address(source))
        if at is None or self._clock() - at > RESTART_COOLDOWN_S:
            return None
        return at

    def reboot_expected(self, source: str) -> bool:
        at = self._restarts.get(normalize_address(source))
        return at is not None and self._clock() - at <= EXPECTED_REBOOT_S

    def record_reload(self, address: str) -> None:
        self._reloads[normalize_address(address)] = self._clock()

    def pause(self, entry_id: str, addresses: Iterable[str]) -> None:
        self._paused[entry_id] = [normalize_address(a) for a in addresses]

    def resume(self, entry_id: str) -> list[str] | None:
        """Forget the pause; return the addresses it covered, or None."""
        return self._paused.pop(entry_id, None)

    def entry_paused(self, entry_id: str) -> bool:
        return entry_id in self._paused

    def paused_entries(self) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self._paused.items()}

    def quiet_addresses(self) -> set[str]:
        """Device addresses the detectors must not judge right now."""
        now = self._clock()
        quiet = {a for a, at in self._reloads.items() if now - at <= RELOAD_QUIET_S}
        for addresses in self._paused.values():
            quiet.update(addresses)
        return quiet
```

**Step 4: Run the two files, then the suite.**

**Step 5: Commit** `feat: remember what BlueSight did so it is not read as a fault`

---

### Task 4: the coordinator consults the ledger

**Files:**
- Modify: `custom_components/bluesight/coordinator.py`
  (`__init__` near line 218, `_record_reboot` at 494, `_snapshot` at 556-760)
- Modify: `tests/test_coordinator_shell.py`
  (`test_record_reboot_schedules_normalized_window_record` at ~497; append)

**Step 1: Tests**

Read `test_record_reboot_schedules_normalized_window_record` and
`test_snapshot_flags_ghost_slot` first: they show how the shell tests build a
coordinator without `hass` and fake the manager. Write, in that style:

- `test_an_expected_reboot_is_not_booked`: `coordinator.ledger.record_restart(SRC)`,
  then `_record_reboot(SRC)`, run the scheduled callable, assert the reboot
  window holds nothing for `SRC`.
- Update the existing reboot test: `call_soon_threadsafe` is now called with
  `coordinator._book_reboot` and the normalized source, and running it records
  into the window.
- `test_a_proxy_restarted_by_bluesight_is_not_reported_offline`: a proxy in
  `_last_online` missing from health for longer than the grace, with a
  recorded restart: no `PROXY_OFFLINE` incident in the snapshot.
- `test_a_quiet_address_release_is_not_a_storm_failure`: copy the ghost-slot
  snapshot test's setup; snapshot once with `DEV` allocated, mark it quiet via
  `ledger.record_reload(DEV)`, snapshot again with `DEV` released and its
  entities unavailable; assert `coordinator.storm_window.count(DEV) == 0`.
- `test_a_quiet_address_held_while_unavailable_is_not_a_ghost`: `DEV`
  allocated, entities unavailable, quiet: no `GHOST_SLOT`.

**Step 2: Run, expect failures (`ledger` missing).**

**Step 3: Implement**

In `__init__`, beside `_release_tracker`:

```python
        # What BlueSight itself did, so a restart or a pause it asked for is
        # not read back as a reboot storm, an offline proxy or a pairing storm.
        # See `action_ledger`.
        self.ledger = ActionLedger(time.monotonic)
```

`_record_reboot` schedules `self._book_reboot` instead of
`self._reboot_window.record`; add:

```python
    @callback
    def _book_reboot(self, source: str) -> None:
        """On the loop: book a reboot unless BlueSight asked for it."""
        if self.ledger.reboot_expected(source):
            return
        self._reboot_window.record(source)
```

In `_snapshot`:

- after `availability = {...}`:

```python
        # Devices BlueSight has just reloaded or paused read unavailable by its
        # own doing; judged as alive so no ghost is raised against them.
        quiet = self.ledger.quiet_addresses()
        for address in quiet & availability.keys():
            availability[address] = True
```

- replace the release-tracker loop:

```python
        for address in self._release_tracker.update(allocated, alive, measured):
            if address in quiet:
                continue
            self._window.record(address)
```

- in the `build_triage_data(...)` call, replace `known_sources=set(self._last_online)` with

```python
            # A proxy BlueSight is restarting is missing by its own request.
            known_sources={
                s for s in self._last_online if not self.ledger.reboot_expected(s)
            },
```

**Step 4: Suite green.** **Step 5: Commit** `feat: keep BlueSight's own actions out of its detectors`

---

### Task 5: finding the restart button and the owner, as pure rules

**Files:**
- Modify: `custom_components/bluesight/device_index.py` (append)
- Test: `tests/test_action_targets.py` (create)

The HA lookups stay in Task 6; the *rules* are pure and tested here.

**Restart button.** Verified on the live proxy `atomebuanderie` on 2026-12-12:
one button, `platform: esphome`, `original_device_class: "restart"`,
`original_name: "Restart"`, unique id `D0:CF:13:0F:05:58/0/button/Restart`.
ESPHome's `safe_mode` and `factory_reset` buttons can carry the same
`restart` device class, and pressing `factory_reset` would wipe the proxy's
bonds. The rule therefore takes buttons of class `restart`, drops any whose
name or unique id mentions `safe` or `factory`, and answers only when exactly
one remains.

```python
def restart_button(entities: Iterable[tuple[str, str | None, str, str]]) -> str | None:
    """The one plain restart button among a proxy's entities, or None.

    ``entities`` are ``(entity_id, device_class, name, unique_id)`` of the
    proxy device's enabled entities, ``device_class`` being the user's override
    or else the original. ESPHome gives ``safe_mode`` and ``factory_reset``
    buttons the same ``restart`` class as the plain restart, and a factory
    reset wipes the proxy's bonds, so those are excluded by name; and anything
    but exactly one candidate is refused, never guessed.
    """
    candidates = [
        entity_id
        for entity_id, device_class, name, unique_id in entities
        if entity_id.startswith("button.")
        and device_class == "restart"
        and not any(
            word in f"{name} {unique_id}".lower() for word in ("safe", "factory")
        )
    ]
    return candidates[0] if len(candidates) == 1 else None


def owner_entry(config_entries: Iterable[str], primary: str | None) -> str | None:
    """The config entry that owns a device, or None if it cannot be told.

    The registry's ``primary_config_entry`` when it has one; otherwise the only
    entry, if there is only one. Two entries and no primary is ambiguous, and
    reloading or pausing the wrong integration is worse than refusing.
    """
    entries = sorted(config_entries)
    if primary and primary in entries:
        return primary
    return entries[0] if len(entries) == 1 else None
```

Tests: one restart button found; safe-mode and factory-reset buttons excluded;
two plain restart buttons -> None; none -> None; a non-button entity of class
restart ignored. Owner: primary wins; single entry; two without primary ->
None; primary not among entries -> falls back to the single-entry rule.

**Commit** `feat: pick a proxy's restart button and a device's owner, never by guess`

---

### Task 6: `proxy_actions.py`, the only code that acts

**Files:**
- Create: `custom_components/bluesight/proxy_actions.py`
- Modify: `custom_components/bluesight/coordinator.py` (two small helpers)
- Test: `tests/test_proxy_actions.py` (HA-fixture: guard with
  `pytest.importorskip("pytest_homeassistant_custom_component.plugins")`
  like `test_config_flow.py`; runs on CI only)

**Coordinator helpers** (public, used here and by the WS command):

```python
    def device_id_for(self, address: str) -> str | None:
        """The registry device of a peripheral address, by the same index the
        snapshot uses."""
        return self._build_device_index().peripherals.get(normalize_address(address))

    def proxy_device_id_for(self, source: str) -> str | None:
        """The registry device of a proxy, by scanner record first."""
        index = self._build_device_index()
        return build_proxy_index(
            self._scanner_device_records(), index.proxies
        ).get(normalize_address(source))
```

**Module.** One function per action, each raising
`ServiceValidationError(translation_domain=DOMAIN, translation_key=..., translation_placeholders=...)`
on refusal, plus `describe()` for the card and the Repairs:

```python
async def async_restart_proxy(hass, coordinator, source, incident_key=None) -> None
async def async_reload_owner(hass, coordinator, address, incident_key=None) -> None
async def async_pause_owner(hass, coordinator, address, incident_key=None) -> None
async def async_resume_owner(hass, coordinator, address) -> None
def describe_proxy(hass, coordinator, source) -> dict   # {"restart": bool, "reason": str, "devices": int}
def describe_device(hass, coordinator, address) -> dict # {"owner": title|"", "paused": bool, "devices": int, "reason": str}
```

Behaviour, each line one test:

- `incident_key` given and not in `{i.key for i in coordinator.data.incidents}`
  -> refuse `incident_resolved`. This is what makes a stale phone button do
  nothing.
- restart: no proxy device -> `proxy_unknown`; `restart_button(...)` is None ->
  `no_restart_button`; `ledger.restart_blocked_since` not None ->
  `restart_cooldown` with placeholder `minutes` (rounded up, remaining);
  otherwise `ledger.record_restart(source)` **before**
  `hass.services.async_call("button", "press", {"entity_id": ...}, blocking=True)`,
  so the reboot that follows is already expected when it is seen.
- reload: no device or `owner_entry` None -> `owner_unknown`; owner is
  BlueSight itself -> `owner_is_bluesight`; entry paused -> `owner_paused`;
  else `ledger.record_reload` for every peripheral address of the entry's
  devices, then `hass.config_entries.async_reload(entry_id)`.
- pause: same owner checks; already paused -> `owner_paused`; collect the
  entry's peripheral addresses, `ledger.pause(entry_id, addresses)`,
  `coordinator.storm_window.forget(a)` for each, then
  `hass.config_entries.async_unload(entry_id)`. If unload returns False,
  `ledger.resume(entry_id)` and refuse `pause_failed`. Never
  `async_set_disabled_by`: a disable survives a restart and the design wants
  a pause that cannot be forgotten.
- resume: owner not paused -> `owner_not_paused`; else
  `hass.config_entries.async_setup(entry_id)`, then `ledger.resume`, then
  `forget` each address again so it starts with an empty window.
- Every success ends with `await coordinator.async_request_refresh()`.

The peripheral addresses of an entry: walk
`dr.async_entries_for_config_entry(registry, entry_id)` and keep, per device,
the addresses `DeviceIndex.peripherals` maps to it (invert the dict once).

Tests (HA fixture): a `MockConfigEntry` for a fake owner domain with one
device carrying a `CONNECTION_BLUETOOTH`; a proxy device with a mocked
`button.press` service registered by the test (`async_mock_service(hass,
"button", "press")`); assert the call, the ledger state, and each refusal's
`translation_key`.

**Commit** `feat: restart a proxy, reload, pause and resume an owner`

---

### Task 7: the four actions, admin only

**Files:**
- Modify: `custom_components/bluesight/__init__.py` (`_async_register_services`)
- Modify: `custom_components/bluesight/services.yaml`
- Modify: `custom_components/bluesight/strings.json`, `translations/en.json`,
  `translations/fr.json` (`services`, new `exceptions` section)
- Test: `tests/test_services.py` (HA fixture)

Register with
`homeassistant.helpers.service.async_register_admin_service(hass, DOMAIN, name, handler, schema)`.
Schemas: `restart_proxy` takes `source` (required) and `incident_key`
(optional); the three owner actions take `address` (required), and
`reload_owner` / `pause_owner` take `incident_key` (optional). Each handler
finds the loaded coordinator the way `_forget_proxy` does and delegates to
`proxy_actions`. Keep the idempotence guard: check
`has_service(DOMAIN, SERVICE_FORGET_PROXY)` as today and register all five
under it.

`services.yaml`: one block per action, `text` selectors, examples.

Strings, English (French alongside, same placeholders):

| key | English |
| --- | --- |
| `services.restart_proxy` | name "Restart proxy"; description: "Press the restart button of a Bluetooth proxy. Every device it serves loses its connection while it reboots. Refused within 10 minutes of the last restart BlueSight asked for." |
| `services.reload_owner` | "Reload the integration that owns a Bluetooth device." |
| `services.pause_owner` | "Unload the integration that owns a Bluetooth device, so it stops trying to connect. A Home Assistant restart resumes it." |
| `services.resume_owner` | "Load again an integration BlueSight paused." |
| `exceptions.incident_resolved.message` | "That incident is already resolved: nothing was done." |
| `exceptions.proxy_unknown.message` | "No Home Assistant device is known for proxy {source}." |
| `exceptions.no_restart_button.message` | "{proxy} has no single restart button BlueSight can press. Add `button: - platform: restart` to its ESPHome configuration." |
| `exceptions.restart_cooldown.message` | "BlueSight restarted {proxy} less than 10 minutes ago. Try again in {minutes} min." |
| `exceptions.owner_unknown.message` | "No single integration owns {address}, so there is nothing safe to reload or pause." |
| `exceptions.owner_is_bluesight.message` | "{address} belongs to BlueSight itself." |
| `exceptions.owner_paused.message` | "{owner} is paused. Resume it first." |
| `exceptions.owner_not_paused.message` | "{owner} is not paused." |
| `exceptions.pause_failed.message` | "{owner} could not be unloaded, so it is still running." |

Tests: a non-admin user gets `Unauthorized`; an admin call reaches
`proxy_actions` (patch it and assert the arguments).

**Commit** `feat: expose the proxy actions as admin-only actions`

---

### Task 8: Repairs that offer the remedy, and the pause reminder

**Files:**
- Create: `custom_components/bluesight/remedy_issues.py`
- Modify: `custom_components/bluesight/repairs.py` (dispatch by issue id)
- Modify: `custom_components/bluesight/__init__.py` (wire in `_publish_incidents`
  and `async_on_unload`, as `RetirementIssues` is)
- Modify: strings + both translations (`issues.remedy_restart_proxy`,
  `issues.remedy_pause_owner`, `issues.owner_paused`)
- Test: `tests/test_remedy_issues.py` (pure reconcile with a fake
  `issue_registry`, as `test_notify.py` fakes `persistent_notification`),
  `tests/test_repairs_flow.py` (HA fixture)

`RemedyIssues.async_update(incidents, describe)`: for each incident in
`dedupe_incidents(incidents)` with a remedy, one fixable issue
`remedy_<slug(incident.key)>` (reuse the slug rule of
`notification_id_for_key`), `translation_key` `remedy_<action>`, data
`{"action", "target", "incident_key", ...placeholders}`. Issues whose incident
is gone are deleted. `async_shutdown` deletes all, as `RetirementIssues` does.

A second reconcile in the same class keeps one fixable issue
`owner_paused_<entry_id>` per entry in `coordinator.ledger.paused_entries()`.

Placeholders come from `proxy_actions.describe_*`:
- restart: `proxy` (display name), `devices` (other devices on it: the
  proxy's allocated count minus the incident's own device, floor 0).
- pause: `device`, `owner` (entry title), `devices` (devices of that entry).

`repairs.py` `async_create_fix_flow`: `proxy_retired_` ids keep
`RetireProxyFlow`; `remedy_` ids get `RemedyFlow`; `owner_paused_` ids get
`ResumeFlow`. Both new flows copy `RetireProxyFlow`'s shape (`init` ->
`confirm`); on submit they call `proxy_actions` and turn a
`ServiceValidationError` into `async_abort(reason=<its translation_key>)`,
so every refusal has an abort string too (add `abort` entries mirroring the
`exceptions` table).

English wording for the confirm steps:

- restart: "Restart {proxy}? It reboots in under a minute. The {devices} other devices it serves lose their connection meanwhile and reconnect on their own."
- pause: "Pause {owner}? It stops trying to reach {device} so the device can recover. {devices} devices belong to it and all of them stop until you resume it, or until Home Assistant restarts. If {device} is a Daikin thermostat, turn its Bluetooth off and on while it is paused."
- resume: "Resume {owner}? It loads again and reconnects its devices."

**Commit** `feat: offer each remedy as a Repair, and remind of a pause`

---

### Task 9: the notification points to the Repair

**Files:**
- Modify: `custom_components/bluesight/incident_policy.py` (`notification_content`)
- Modify: `custom_components/bluesight/frontend/www/locale/incidents.en.json`,
  `incidents.fr.json` (one key)
- Test: `tests/test_notify.py` or `tests/test_notification_content*.py`
  (find the file that asserts message text: `grep -l notification_content tests`)

Add `notify.remedy_hint`: "A fix is offered in Settings > Repairs." /
"Une correction est proposée dans Paramètres > Réparations." Append it to the
message, after a blank line, only when `remedy_for(incident)` is not None.
Tests: a ghost slot message ends with the hint; a bond-lost message does not.

**Commit** `feat: point the notification to the Repair when there is a fix`

---

### Task 10: the `bluesight/actions` command and the card's buttons

**Files:**
- Modify: `custom_components/bluesight/api.py` (one command)
- Modify: `custom_components/bluesight/frontend/www/bluesight-card.js`
  (`_buildDetail` ~1137, `_buildProxyDetail` ~1320, embedded English strings
  at the top of the file, styles)
- Modify: `incidents.en.json`, `incidents.fr.json` (card keys)
- Modify: `tests/card_harness.js` (WS by type, `callService` recorder)
- Test: `tests/test_api.py` (append), `tests/test_card_actions.py` (create)

**Backend.** `bluesight/actions` takes `address` *or* `source` and answers
`describe_device` / `describe_proxy`, plus `"admin": connection.user.is_admin`.

**Harness.** Today `callWS` answers every command with `scenario.ws`. Make it
answer by type when `scenario.wsByType` is given
(`scenario.wsByType[message.type]`), falling back to `scenario.ws`, so existing
scenarios are untouched. Add `callService: (domain, service, data) =>
{ global.__serviceCalls.push({domain, service, data}); return scenario.serviceError ? Promise.reject({message: scenario.serviceError}) : Promise.resolve(); }`
and print `services: global.__serviceCalls`. Add an `actionClick: n` scenario
step that clicks the n-th `.detail-action` button (twice when
`actionConfirm` is set).

**Card.** After the timeline in both detail builders, add an actions row
filled once `bluesight/actions` answers:

- not admin, or nothing to offer: no row at all.
- proxy: "Restart proxy" when `restart` is true.
- device: "Reload" and "Pause" when it has an owner and is not paused;
  "Resume" when paused.
- First click turns the label into "Confirm?" for 5 seconds; the second click
  within that time calls `hass.callService("bluesight", <action>, {source|address})`.
- Under the row, a `.detail-note`: "Done." on success, the error's `message`
  on failure (Home Assistant already translated it).

Keys (English; French in `incidents.fr.json`): `card.action.restart`,
`card.action.reload`, `card.action.pause`, `card.action.resume`,
`card.action.confirm`, `card.action.done`.

Tests (Node harness): a proxy detail with `{"restart": true, "admin": true}`
shows one button; one click calls nothing and reads "Confirm?"; two clicks
call `bluesight.restart_proxy` with the source; `admin: false` shows no row;
a paused device shows only "Resume"; a service error shows its message.

**Commit** `feat: restart, reload, pause and resume from the card`

---

### Task 11: the phone blueprint

**Files:**
- Create: `blueprints/automation/bluesight/incident_actionable.yaml`
- Test: `tests/test_blueprint.py` (load with `yaml.safe_load` using a loader
  that accepts `!input`; assert the trigger, that the action list calls only
  `bluesight.*` actions named by `remedy`, and that `pause_owner` is never
  offered when the inputs say the owner covers several devices: see below)

Inputs: `notify_device` (a `device` selector filtered on `integration:
mobile_app`), `kinds` (multi-select of incident kinds, default all with a
remedy).

Trigger: `event` `bluesight_incident` with `action: opened`,
`initial: false`. Condition: `trigger.event.data.kind in kinds`.
Action: `device` notify with title/message from the event; when
`trigger.event.data.remedy` is not empty, one action button
`BLUESIGHT_<key slug>` labelled after the remedy. Then `wait_for_trigger` on
`mobile_app_notification_action` with that action id, timeout 1 hour, and call
`bluesight.{{ remedy }}` with `source` or `address` = `remedy_target` and
`incident_key` = `key`.

Several devices per owner: the event does not say how many devices an owner
covers, and the blueprint must not guess. So for `pause_owner` the button opens
the Repairs page (`uri: /config/repairs`) instead of acting. Restart stays
one tap: the cooldown and the resolved-incident check already bound it.

**Commit** `feat: blueprint for an actionable incident notification`

---

### Task 12: documentation

**Files:**
- Modify: `README.md` (Actions table at ~257, Events table at ~289, new
  "Fixing from BlueSight" subsection, Roadmap at ~541)
- Modify: `docs/card.md` if it lists what the detail dialogs show

Content: the four actions and who may call them; the remedy per incident (the
table from the design); the `remedy` / `remedy_target` event fields; the
blueprint import link
(`https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fdasimon135%2Fha-bluesight%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fbluesight%2Fincident_actionable.yaml`);
the restart-button requirement (`button: - platform: restart`) and why safe
mode and factory reset buttons are never pressed; the roadmap moves "v2" from
plan to partly shipped, fine-grained actions left.

`tests/test_docs_pins.py` pins some README facts: run the suite.

**Commit** `docs: the proxy actions, the remedy field and the blueprint`

---

### Task 13: on David's Home Assistant, before any release

Not automatable. Nothing is published before this passes.

1. Deploy: copy `custom_components/bluesight` over
   `\\homeassistant.local\config\custom_components\bluesight`. Any backup goes
   **outside** `custom_components/` (a copy with a `manifest.json` there is
   loaded instead). Ask David before restarting Home Assistant.
2. Card: open the `bluesight-monitor` dashboard, tap the Buanderie ring,
   restart it with two clicks. Expect: it reboots, no `proxy_offline`, no
   `proxy_reboot_storm`, no notification. A second restart within 10 minutes
   is refused with the minutes left.
3. Pause: from a Madoka thermostat's detail, pause, check that only that
   thermostat's entry is unloaded (one entry per thermostat; confirm in
   Settings > Devices), that the `owner_paused` Repair appears, and that no
   storm incident opens over the next 5 minutes. Resume from the Repair.
4. Reload a thermostat from the card: no storm, no ghost.
5. Blueprint: import it, trigger a test by firing a fake event from Developer
   tools (`bluesight_incident` with `action: opened`, `initial: false`,
   `kind: ghost_slot`, `remedy: restart_proxy`, a real `remedy_target` and a
   `key` that is not open): the phone shows the button, tapping it is refused
   as `incident_resolved`. That checks the wiring without restarting anything.
6. Restart Home Assistant once with an entry paused: it must come back loaded.

Record the results in the PR description. Then `/release` for 0.13.0.
