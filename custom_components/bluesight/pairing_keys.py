"""Which proxy holds a pairing key for which device, for the card's grid.

Pure: one snapshot in, plain dicts out, no Home Assistant.

Facts only, in three states. ``reported`` is what keeps the third apart: a
proxy that is offline, or has no ESPHome component, says nothing about its
keys, and reading that as "no key" would be an accusation nobody measured.
"""
from __future__ import annotations

from .coordinator_data import BlueSightData
from .model import normalize_address


def pairing_keys(data: BlueSightData | None) -> dict[str, list[dict[str, object]]]:
    """Every proxy, and every device that has a key on at least one of them.

    A device with no key anywhere is left out: it may well need none, and
    nothing here can tell that from having lost them all.
    """
    if data is None:
        return {"proxies": [], "devices": []}
    keys = {
        normalize_address(t.source): {normalize_address(a) for a in t.bonds}
        for t in data.telemetry
        if t.bonds is not None
    }
    # A scanner that can hold no connection has no use for a key, so it gets a
    # column only when it reports some all the same.
    fallback = {
        source: health.name
        for health in data.proxies_health
        if (source := normalize_address(health.source)) in keys or health.connectable
    }
    names = {
        source: data.proxy_display_names.get(source) or fallback.get(source) or source
        for source in fallback.keys() | keys.keys()
    }
    sources = sorted(names, key=lambda source: (names[source].casefold(), source))

    held: dict[str, list[str]] = {}
    for proxy in data.proxies:
        for address in proxy.allocated:
            held.setdefault(normalize_address(address), []).append(
                normalize_address(proxy.source)
            )

    def rank(address: str) -> tuple[bool, str, str]:
        name = data.device_names.get(address)
        return (name is None, (name or address).casefold(), address)

    return {
        "proxies": [
            {"source": source, "name": names[source], "reported": source in keys}
            for source in sources
        ],
        "devices": [
            {
                "address": address,
                "name": data.device_names.get(address, ""),
                # Unnamed and unknown are different facts; see `DeviceRef`.
                "known": address in data.device_names,
                "keys": [s for s in sources if address in keys.get(s, ())],
                "held": sorted(held.get(address, [])),
            }
            for address in sorted(set().union(*keys.values()), key=rank)
        ],
    }
