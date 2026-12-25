"""The fix flows behind BlueSight's Repairs.

Three Repairs are fixable, each one question and one button:

* "was this proxy retired?" -- confirming applies the same retirement the
  ``bluesight.forget_proxy`` action does (see :mod:`.proxy_retirement`); doing
  nothing leaves the proxy tracked, and the Repair clears by itself the moment
  the proxy comes back.
* an incident's remedy -- confirming runs the action
  :func:`.incident_policy.remedy_for` chose (see :mod:`.remedy_issues`).
* a pause BlueSight applied -- confirming resumes the paused integration.

The last two call :mod:`.proxy_actions`, as the ``bluesight.*`` actions do, so
they refuse for the same reasons. A refusal ends the flow with an abort whose
reason is the refusal's own translation key: every refusal has an abort string,
mirroring the ``exceptions`` table.
"""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import ServiceValidationError

from . import proxy_actions
from .const import (
    DOMAIN,
    SERVICE_DISCONNECT_DEVICE,
    SERVICE_PAUSE_OWNER,
    SERVICE_RESTART_PROXY,
)
from .proxy_retirement import async_retire_proxy, source_for_issue
from .remedy_issues import PAUSED_PREFIX, REMEDY_PREFIX


class RetireProxyFlow(RepairsFlow):
    """Ask once, then retire the proxy the issue is about."""

    def __init__(self, source: str, proxy: str) -> None:
        self._source = source
        self._placeholders = {"proxy": proxy, "source": source}

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=self._placeholders,
            )
        if not await async_retire_proxy(self.hass, self._source):
            # It came back between the Repair being raised and the button being
            # pressed. Say so, rather than report a retirement that did not
            # happen; the Repair clears itself on the next snapshot.
            return self.async_abort(
                reason="proxy_online", description_placeholders=self._placeholders
            )
        return self.async_create_entry(data={})


class _ActionFlow(RepairsFlow):
    """Show what the action will stop, then run it on confirmation.

    ``_unavailable`` is the abort reason when BlueSight is not loaded at all.
    Its issues are deleted on unload, so this only covers a flow opened just
    before; the reason given is the one that is then true.
    """

    _unavailable = ""

    def __init__(self, data: dict[str, str]) -> None:
        self._data = data
        self._placeholders = {
            k: v
            for k, v in data.items()
            if k not in ("action", "target", "incident_key")
        }

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=self._placeholders,
            )
        entries = self.hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            return self.async_abort(reason=self._unavailable)
        try:
            await self._act(entries[0].runtime_data)
        except ServiceValidationError as err:
            return self.async_abort(
                reason=err.translation_key or self._unavailable,
                description_placeholders=err.translation_placeholders or {},
            )
        return self.async_create_entry(data={})

    async def _act(self, coordinator) -> None:
        raise NotImplementedError


class RemedyFlow(_ActionFlow):
    """Run the remedy an incident's Repair offers."""

    _unavailable = "incident_resolved"

    async def _act(self, coordinator) -> None:
        action = self._data.get("action")
        target = self._data.get("target", "")
        key = self._data.get("incident_key")
        if action == SERVICE_RESTART_PROXY:
            await proxy_actions.async_restart_proxy(self.hass, coordinator, target, key)
        elif action == SERVICE_DISCONNECT_DEVICE:
            await proxy_actions.async_disconnect_device(
                self.hass, coordinator, target, self._data.get("address", ""), key
            )
        elif action == SERVICE_PAUSE_OWNER:
            await proxy_actions.async_pause_owner(self.hass, coordinator, target, key)
        else:
            # An issue raised by a version that offered an action this one does
            # not know: nothing safe to run.
            raise proxy_actions.refusal("incident_resolved")


class ResumeFlow(_ActionFlow):
    """Resume an integration BlueSight paused."""

    _unavailable = "owner_not_paused"

    async def _act(self, coordinator) -> None:
        await proxy_actions.async_resume_owner(
            self.hass, coordinator, self._data.get("address", "")
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str] | None
) -> RepairsFlow:
    """Called by the Repairs integration when the user opens one of ours."""
    data = data or {}
    if issue_id.startswith(REMEDY_PREFIX):
        return RemedyFlow(data)
    if issue_id.startswith(PAUSED_PREFIX):
        return ResumeFlow(data)
    source = data.get("source") or source_for_issue(issue_id) or ""
    return RetireProxyFlow(source, data.get("proxy") or source)
