"""Serve and register the BlueSight Lovelace card from the integration.

HACS installs BlueSight as an *integration*, so it copies
``custom_components/bluesight/`` and nothing else. Shipping the card inside
that directory is therefore what makes HACS deliver it: the two manual steps
the docs used to require (copy into ``config/www/``, declare the resource)
disappear, and so does their silent failure mode — nothing crashed, the card
simply never appeared.

Two things happen here:

1. The card file is served over HTTP, always.
2. In storage-mode Lovelace (the default) the resource is registered too, so
   the card is usable with no user action at all. YAML-mode Lovelace owns its
   resource list from configuration, so we must not write to it; the served
   path means one documented line resolves.

Home Assistant imports stay inside the method that needs them, mirroring
``adapter.py``: it keeps the registration logic unit-testable off-Linux.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: URL prefix the card is served under.
URL_BASE = "/bluesight"

#: The card file, living in a Python-free ``www`` subdirectory. The static
#: path serves a whole directory, so pointing it at the package directory
#: would publish this module's source over HTTP.
CARD_FILENAME = "bluesight-card.js"
CARD_DIR = Path(__file__).parent / "www"


def card_fingerprint(path: Path | None = None) -> str:
    """Short digest of the card file: the cache key of its resource URL.

    The directory is served with 31 days of ``max-age``, so the URL has to
    change whenever the card does. The version did not: a deploy between two
    releases changed the file under the same ``?v=``, and a browser that had
    loaded the card once kept running the old one, hard refresh or not. A
    digest of the content is a URL no browser can already be holding. Reads
    the file, so call it off the event loop.
    """
    path = path or CARD_DIR / CARD_FILENAME
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _resource_mode(lovelace: Any) -> str:
    """How Lovelace stores its resources: "storage" when we may write to them.

    `resource_mode` first: where both exist, `mode` is how the dashboards are
    stored, which is a different question. `mode` alone is an older core.
    Default to "yaml" when neither is readable: not writing is the safe failure.
    """
    return getattr(lovelace, "resource_mode", getattr(lovelace, "mode", "yaml"))


async def _async_ensure_loaded(resources: Any) -> None:
    """Read the resource store if nothing has yet, as during startup."""
    if not getattr(resources, "loaded", True):
        await resources.async_load()
        resources.loaded = True


async def async_remove_resource(hass: Any) -> None:
    """Remove the card from the Lovelace resources, for when BlueSight goes.

    Only the URL this integration serves, which stops resolving with it. A
    ``/local`` copy is the user's own file and still loads. Never raises: a
    leftover resource must not stop BlueSight from being deleted.
    """
    lovelace = hass.data.get("lovelace")
    if lovelace is None or _resource_mode(lovelace) != "storage":
        return
    resources = getattr(lovelace, "resources", None)
    if resources is None:
        return
    try:
        await _async_ensure_loaded(resources)
        for item in list(resources.async_items() or []):
            url = str(item.get("url", "")).split("?", 1)[0]
            if url == f"{URL_BASE}/{CARD_FILENAME}":
                await resources.async_delete_item(item["id"])
                _LOGGER.debug("Removed Lovelace resource %s", item["url"])
    # Deliberately broad, as when registering.
    except Exception:
        _LOGGER.warning(
            "Could not remove the BlueSight card from the Lovelace resources; "
            "delete %s/%s there by hand",
            URL_BASE,
            CARD_FILENAME,
            exc_info=True,
        )


class JSModuleRegistration:
    """Serve the card, and register it as a Lovelace resource when we may."""

    def __init__(self, hass: Any, version: str) -> None:
        """``version`` is the cache key of the resource URL: in practice
        :func:`card_fingerprint`, which moves with the file."""
        self.hass = hass
        self.version = version

    @property
    def lovelace(self) -> Any:
        """Read Lovelace lazily.

        Serving the file happens at entry setup, long before Lovelace is
        loaded; reading this in ``__init__`` would latch ``None`` and make the
        later resource registration a no-op.
        """
        return self.hass.data.get("lovelace")

    @property
    def url(self) -> str:
        """Versioned URL of the card.

        The query string is a cache-buster: browsers hold onto Lovelace
        modules, so an upgrade that reused the URL would keep serving the
        previous card until a hard refresh.
        """
        return f"{URL_BASE}/{CARD_FILENAME}?v={self.version}"

    async def async_register_resource(self) -> None:
        """Register the Lovelace resource, if we may.

        Split from serving the file because only this half needs Lovelace, and
        Lovelace is not up until Home Assistant has finished starting. On a
        large install that is a minute or two after the UI is reachable —
        during which the card would 404 if the file waited too.
        """
        lovelace = self.lovelace
        if lovelace is None:
            _LOGGER.debug("Lovelace not loaded; card served but not registered")
            return

        mode = _resource_mode(lovelace)
        if mode != "storage":
            _LOGGER.debug("Lovelace in %s mode; resource left to the user", mode)
            return

        await self._async_register_module(lovelace)

    async def async_register_path(self) -> None:
        """Serve the card directory over HTTP."""
        from homeassistant.components.http import StaticPathConfig

        try:
            await self.hass.http.async_register_static_paths(
                [StaticPathConfig(URL_BASE, CARD_DIR, True)]
            )
        except RuntimeError:
            # Already registered: the entry is being reloaded, which is normal.
            _LOGGER.debug("Static path %s already registered", URL_BASE)

    async def _async_register_module(self, lovelace: Any) -> None:
        """Create or refresh our entry in the Lovelace resource collection.

        Never raises: a card that fails to register must not take the
        Bluetooth diagnostics down with it.
        """
        resources = getattr(lovelace, "resources", None)
        if resources is None:
            return

        try:
            # Listing an unread store would report it empty, and duplicate a
            # resource the user already has.
            await _async_ensure_loaded(resources)

            existing = self._find_existing(resources.async_items() or [])
            if existing is None:
                await resources.async_create_item(
                    {"res_type": "module", "url": self.url}
                )
                _LOGGER.debug("Registered Lovelace resource %s", self.url)
                return

            if existing.get("url") != self.url:
                await resources.async_update_item(
                    existing["id"], {"res_type": "module", "url": self.url}
                )
                _LOGGER.debug("Updated Lovelace resource to %s", self.url)
        # Deliberately broad: the card is cosmetic, the diagnostics are not.
        except Exception:
            _LOGGER.warning(
                "Could not register the BlueSight card as a Lovelace resource; "
                "add %s manually if you want the card",
                self.url,
                exc_info=True,
            )

    def _find_existing(self, items: list[dict]) -> dict | None:
        """Return our resource among ``items``, ignoring the version suffix.

        Also matches a hand-added ``/local/bluesight-card.js`` from the old
        install instructions. Adopting that entry rather than adding a second
        one matters: two resources would load the module twice and the second
        ``customElements.define("bluesight-card", ...)`` would throw.
        """
        for item in items:
            url = str(item.get("url", ""))
            base = url.split("?", 1)[0]
            if base in (f"{URL_BASE}/{CARD_FILENAME}", f"/local/{CARD_FILENAME}"):
                return item
        return None
