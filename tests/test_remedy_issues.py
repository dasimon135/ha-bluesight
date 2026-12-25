"""The Repairs that offer a remedy, and the one that recalls a pause.

The reconcile is pure but for the issue registry, which is swapped for a
recorder as ``test_proxy_retirement`` does. What each Repair says comes from
callables the caller injects; here they are plain lambdas.
"""
from __future__ import annotations

from custom_components.bluesight import remedy_issues as module
from custom_components.bluesight.incident_policy import key_slug
from custom_components.bluesight.model import Incident, IncidentKind
from custom_components.bluesight.remedy_issues import RemedyIssues, remedy_offers

DEV = "AA:BB:CC:DD:EE:01"
PROXY = "D0:CF:13:0F:05:5A"
OTHER = "D0:CF:13:0E:C9:2A"
GHOST = Incident(IncidentKind.GHOST_SLOT, DEV, [PROXY])
STORM = Incident(IncidentKind.STORM, DEV, [])


class _FakeIssueRegistry:
    class IssueSeverity:
        WARNING = "warning"

    def __init__(self) -> None:
        self.created: dict[str, dict] = {}
        self.deleted: list[str] = []

    def async_create_issue(self, hass, domain, issue_id, **kwargs):
        self.created[issue_id] = {"domain": domain, **kwargs}

    def async_delete_issue(self, hass, domain, issue_id):
        self.deleted.append(issue_id)


def _issues(monkeypatch):
    fake = _FakeIssueRegistry()
    monkeypatch.setattr(module, "ir", fake)
    return RemedyIssues(hass=object()), fake


def _says(incident, remedy):
    return {"proxy": "Atome Buanderie", "devices": "2"}


def _update(issues, incidents, placeholders=_says, paused=None):
    issues.async_update(
        remedy_offers(incidents, placeholders), paused or {}, lambda e: f"Title {e}"
    )


def test_the_offers_are_the_incidents_a_repair_can_be_raised_for():
    """The one check the Repairs and the notification hint share."""
    bond = Incident(IncidentKind.BOND_LOST, DEV, [PROXY])
    other = Incident(IncidentKind.GHOST_SLOT, "AA:BB:CC:DD:EE:09", [OTHER])
    offers = remedy_offers(
        [GHOST, bond, other],
        lambda i, r: None if r.target == OTHER else {"proxy": "P", "devices": "0"},
    )
    assert list(offers) == [GHOST.key]
    assert offers[GHOST.key].remedy.action == "restart_proxy"
    assert offers[GHOST.key].placeholders == {"proxy": "P", "devices": "0"}


def test_an_incident_with_a_remedy_gets_a_fixable_issue(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [GHOST])
    issue = fake.created[f"remedy_{key_slug(GHOST.key)}"]
    assert issue["domain"] == "bluesight"
    assert issue["is_fixable"] is True
    assert issue["translation_key"] == "remedy_restart_proxy"
    assert issue["translation_placeholders"] == {"proxy": "Atome Buanderie", "devices": "2"}
    # The fix flow is handed what to do, to what, and for which incident.
    assert issue["data"] == {
        "action": "restart_proxy",
        "target": PROXY,
        "incident_key": GHOST.key,
        "proxy": "Atome Buanderie",
        "devices": "2",
    }


def test_a_storm_offers_the_pause(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [STORM], lambda i, r: {"device": "Madoka", "owner": "Madoka", "devices": "1"})
    (issue,) = fake.created.values()
    assert issue["translation_key"] == "remedy_pause_owner"
    assert issue["data"]["action"] == "pause_owner"
    assert issue["data"]["target"] == DEV


def test_nothing_is_offered_where_there_is_no_remedy(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [Incident(IncidentKind.BOND_LOST, DEV, [PROXY])])
    assert fake.created == {}


def test_nothing_is_offered_where_the_action_could_not_run(monkeypatch):
    """No restart button, no single owner: a Repair whose button is certain to
    be refused would only be a second, worse, notification."""
    issues, fake = _issues(monkeypatch)
    _update(issues, [GHOST], lambda i, r: None)
    assert fake.created == {}


def test_one_fault_one_repair(monkeypatch):
    """A deadlock supersedes the ghost slot on the same address, as it does
    for the notification."""
    issues, fake = _issues(monkeypatch)
    deadlock = Incident(IncidentKind.DEADLOCK, DEV, [PROXY, OTHER])
    _update(issues, [GHOST, deadlock])
    assert list(fake.created) == [f"remedy_{key_slug(deadlock.key)}"]


def test_a_standing_issue_is_rewritten_only_when_what_it_says_changes(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [GHOST])
    fake.created.clear()
    _update(issues, [GHOST])
    assert fake.created == {}
    _update(issues, [GHOST], lambda i, r: {"proxy": "Atome Buanderie", "devices": "3"})
    assert list(fake.created) == [f"remedy_{key_slug(GHOST.key)}"]


def test_the_issue_goes_with_its_incident(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [GHOST])
    _update(issues, [])
    assert fake.deleted == [f"remedy_{key_slug(GHOST.key)}"]
    _update(issues, [])
    assert fake.deleted == [f"remedy_{key_slug(GHOST.key)}"]


def test_a_pause_is_recalled_until_it_ends(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [], paused={"entry1": [DEV]})
    issue = fake.created["owner_paused_entry1"]
    assert issue["is_fixable"] is True
    assert issue["translation_key"] == "owner_paused"
    assert issue["translation_placeholders"] == {"owner": "Title entry1"}
    # Resuming acts on an address, as the action does.
    assert issue["data"] == {"address": DEV, "owner": "Title entry1"}
    _update(issues, [], paused={})
    assert fake.deleted == ["owner_paused_entry1"]


def test_unloading_takes_every_issue_with_it(monkeypatch):
    issues, fake = _issues(monkeypatch)
    _update(issues, [GHOST], paused={"entry1": [DEV]})
    issues.async_shutdown()
    assert sorted(fake.deleted) == sorted(
        [f"remedy_{key_slug(GHOST.key)}", "owner_paused_entry1"]
    )


def test_a_disconnect_repair_carries_the_device_and_its_proxy(monkeypatch):
    issues, fake = _issues(monkeypatch)
    said = {"device": "Madoka", "proxy": "Atome Buanderie"}
    offers = remedy_offers([GHOST], lambda i, r: said, lambda s, a: True)
    issues.async_update(offers, {}, str)
    (issue,) = fake.created.values()
    assert issue["translation_key"] == "remedy_disconnect_device"
    assert issue["translation_placeholders"] == said
    assert issue["data"] == {
        "action": "disconnect_device", "target": PROXY, "address": DEV,
        "incident_key": GHOST.key, **said,
    }


def test_a_disconnect_that_changed_nothing_turns_the_repair_into_a_restart(monkeypatch):
    issues, fake = _issues(monkeypatch)
    for can in (True, False):
        issues.async_update(
            remedy_offers([GHOST], _says, lambda s, a, can=can: can), {}, str
        )
    (issue,) = fake.created.values()
    assert issue["translation_key"] == "remedy_restart_proxy"
    assert "address" not in issue["data"]
