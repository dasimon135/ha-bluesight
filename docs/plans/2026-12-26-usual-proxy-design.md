# A device away from its usual proxy: design

Validated 2026-12-25. No firmware change.

## The need

Home Assistant picks the proxy for each connection. After a restart, or a proxy
flash, a device can land on another one and stay there. On the maintainer's
fleet a Bluetooth mesh box did so on 2026-12-25: it took a third slot on a proxy
known to drop links at three, while the proxy installed for it sat empty.
Nothing said so. Closing the connection (0.14.0) sent it back in 30 seconds.

Measured there over 24 h, the five devices that stay connected spent 80 to
100 % of the time on one proxy. "Usual" can therefore be learned, not asked for.

## Learning

- `usual_proxy.py`, pure, injected clock, like `history.py`.
- Seconds held, per device and proxy, in one-day buckets, for seven days. A
  device misplaced for half a day must not redefine what is usual, which is
  what the existing 24 h history would allow.
- A proxy is usual when it held the device at least **70 %** of the time, over
  at least **24 h held in total**. Below either, nothing is said. Devices that
  connect for seconds never reach the second figure.
- Saved with the other windows, as ages. Downtime counts for nobody.
- A retired proxy is forgotten.

## Saying it

- After **10 minutes** on another proxy, if the usual one is online, the device
  carries `usual` in `allocated_devices`: `source`, `name`, `key_missing`. It is
  `None` otherwise, and always present.
- The card shows one line: "Usually on {proxy}".
- Not an incident: no notification, no Repair, no event, no option. A device can
  work perfectly well on another proxy.
- No share or duration is published. Either would change at every snapshot, and
  the recorder would write a row each time.

## Sending it back

- "Send back to {proxy}" calls the existing `bluesight.disconnect_device` on the
  proxy holding the device. Home Assistant chooses the next proxy, so the
  documentation promises a new choice, not the return.
- It replaces "Disconnect from {proxy}" for that connection: both would close
  the same link.
- Offered only when the holding proxy can close a connection, the usual one has
  a free slot, and this was not tried in the last 30 minutes (the ledger already
  keeps that). After a try, the plain Disconnect is back.
- Not offered when the holding proxy has a pairing key for the device and the
  usual one reports that it has none: going back would mean pairing again. The
  line then says so. A proxy that reports no key list is not evidence.

## Limits

- A device moved for good is pointed out for a few days, until the balance tips.
- Nothing is said for the first 24 hours held.
- The 10 minutes start again when Home Assistant restarts.

## Not in scope

Choosing the usual proxy by hand, moving a device automatically, and a table of
pairing keys per proxy. The first can be added on top without changing this.
