# Pairing keys per proxy: design

Validated 2026-12-29. No firmware change.

## The need

A pairing key belongs to one proxy. A device that needs pairing can only
reconnect through the proxies that hold its key, whatever the others hear. Which
proxies those are is known (the ESPHome component publishes each proxy's list,
and "missing pairing key" is judged from it), but nothing shows it. The question
is asked before moving a proxy, before resetting one, and when a device refuses
to come back.

## The grid

- A folded "Pairing keys" section, last in the `full` and `rings` layouts, on a
  dashboard or in the popup of the one-line card. The one-line card itself has
  no room for it.
- One column per proxy, one row per device that has a key on at least one proxy.
  A device that needs no key has no row: BlueSight cannot tell "needs none" from
  "lost them all", and does not try.
- Three states, never merged: a key, no key, and not reported (offline, or
  without the ESPHome component). An absence of information is not an absence of
  a key.
- The proxy holding the connection now is marked.
- A device Home Assistant does not know shows its address, marked as unknown.
  Often a device that is gone and whose key stayed.
- On a phone the grid scrolls sideways and the device's name stays in place.

## Data

- `pairing_keys.py`, pure: one snapshot in, the grid out.
- `bluesight/pairing_keys` over the WebSocket, read-only, open to any signed-in
  user like the timelines. No entity, no attribute, nothing for the recorder.
- A folded card asks until one proxy reports its keys, at most once a minute,
  because the section is drawn only then and a dashboard left open outlives a
  restart. While unfolded it asks again whenever the
  card repaints, so a device changing proxy moves in the grid.
- A backend without the command, or an error, draws no section.
- A proxy that can hold no connection has no column, unless it reports keys.

## Limits

- A device using a private address can appear under its identity address, which
  Home Assistant may not know it by.

## Not in scope

Any verdict or alert, and deleting a key.
