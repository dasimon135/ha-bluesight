# BlueSight dashboard

BlueSight ships an optional Lovelace custom card, plus a **native-card
fallback** you can paste with zero custom JavaScript. Both read the same
entities the integration creates:

- `sensor.<proxy>_slots_used` — state = used count; attributes `total`, `free`,
  `allocated` (list of MACs), `allocated_devices` (the same slots in the same
  order, each `{address, name, device_id, path, history}`; `name` is `""` and
  `device_id` is `null` for an address Home Assistant's device registry does
  not know), `source`.
- `sensor.<proxy>_slots_free` — state = free count.
- `binary_sensor.<proxy>_online` — `on` while the proxy is a registered scanner.
- `sensor.<proxy>_last_device_seen` — seconds since that proxy last heard any
  advertisement; attributes `device_count`, `connectable`, `online`.
- `binary_sensor.bluesight_incident` — `on` when incidents exist; attributes
  `incident_count` (int), `availability_degraded` (bool), and `incidents` (list
  of `{kind, address, device_name, sources, source_names, detail}` — where
  `device_name` is what Home Assistant calls the peripheral, `""` when it
  cannot name one, and `source_names` the proxies named the way the `detail`
  sentence names them — `kind` ∈ `deadlock` / `ghost_slot` /
  `storm` / `bond_lost` / `proxy_offline` / `proxy_stalled` /
  `proxy_reboot_storm`), and `paused` (list of `{owner, address, devices}`,
  the integrations BlueSight has paused).

---

## Option A — the custom card (`custom:bluesight-card`)

The custom card auto-discovers every proxy from `hass` (any
`sensor.*_slots_used` that carries a `total` attribute) and renders, per proxy:

- a **`used/total` count** beside the proxy's name,
- a **slot rack** — one row per slot, a pip on the left (filled = used, empty =
  free) and, beside it, the Home Assistant device holding that slot. Free slots
  keep their row, so the rack reads as a gauge at a glance without reading the
  numbers, and each name sits on its own slot's row rather than in a list whose
  order you have to trust:

  ```
  Proxy Buanderie              2/3
  ▣  C3:EB:49:65:67:55
     unknown to Home Assistant
  ▣  Madoka parents
  □
  ```

  An address the device registry cannot account for shows as its raw MAC marked
  **`unknown to Home Assistant`** on the line under it — that is the diagnostic,
  not a rendering defect: something Home Assistant knows nothing about is
  spending one of a handful of connection slots. A device the registry knows but
  nobody has named shows its MAC unmarked. A backend older than 0.6.0 publishes
  no names and the rack draws bare pips,
- a **health line** — how long since that proxy last heard an advertisement and
  how many devices it currently sees,
- **`offline`** in place of the rack when the proxy's online sensor says it is
  gone (its last known occupants are exactly what you must not believe), and
  **`scan only — no connection slots`** for a passive scanner, which habluetooth
  reports with zero slots and which therefore has no rack — English wording
  shown here; the card is translated, see [Languages](#languages).

The rack costs one row per slot, so a saturated 3-slot proxy is four rows tall
and a large fleet makes a tall card. That is a deliberate trade: free slots keep
their row so the rack reads as a gauge at a glance, and a rack that collapsed its
empty rows would lose exactly the thing you look at it for.

#### `show_devices: false` — the squares, on one line

If the fixed row per slot is the wrong trade for your fleet, `show_devices:
false` puts the pips back on a single horizontal line and draws no names at
all:

```
Proxy Buanderie              2/3
▣ ▣ □
```

Everything else is unchanged — the count, the health line, `offline`, `scan
only — no connection slots`, the incident feed. What you lose is exactly the
names: the tile still says *how many* slots are spent, never *who* is spending
them, so a saturated proxy tells you to go look rather than telling you where.

Worth turning off when the height is the problem and not the answer: eight
proxies of eight slots is 64 rack rows and a card taller than the screen, while
the same fleet is eight lines of squares. In that layout a proxy's tile is a
fixed height whatever its slot count, and the card's masonry size shrinks with
it.

One thing survives on purpose. A proxy reporting **more occupants than it has
slots** — the two numbers reach the sensor from the same habluetooth snapshot
but not from the same field, so they can briefly disagree — draws the extra
squares anyway, in amber, past the end of the row. Dropping them would make the
card silently under-report how many devices hold a connection, which is the one
thing it exists not to do; and with the names off, the amber square is the only
thing left on screen saying the two numbers disagree.

Default: `true` (the rack).

Below that it draws a **coloured incident feed**: red for `deadlock` and
`ghost_slot`, amber for everything else — including `bond_lost` — each badge
carrying the incident kind, the device address, the detail, and the proxies
involved. The rule behind the colours, rather than the list: red is for an
incident that **wastes a scarce resource**, a connection slot held for nothing. A
lost bond holds no slot; it is a device that cannot connect, which is bad and
differently bad. A pairing problem also tends to hit several devices at once, and
a card that turns entirely red stops meaning anything.

It is a single vanilla-JS file — no build step, no dependencies.

#### Signal, and why this proxy

Under a slot's device name, the signal the proxy holding it heard the device
at, with a band and a coloured dot:

```
Madoka salon
● -82 dBm · fair · Proxy Salon heard it at -54, but was full
Plant sensor Tomates
● -99 dBm · weak
```

The bands are **good** at -70 dBm and above, **fair** down to -85, **weak**
below. They are ours, not habluetooth's, and they only choose the word: nothing
detects on them. Hover the line for a reminder that it was measured just before
the connection opened.

The second half, which proxy heard the device clearly better, is drawn only
when the backend names one, which it does only past habluetooth's own 16 dB
switch margin. A route nobody would question gets the signal and nothing more.

"but was full" is the clause worth the pixels. Home Assistant rules a proxy with
no free slot out of the running whatever it hears, so that phrase turns an
odd-looking route into an explained one — and points at saturation rather than
at placement.

The reading is taken as the slot appears and never again: a connected device
stops advertising, and every scanner forgets it minutes later. A slot already
held when Home Assistant started shows no line, and will not until it
reconnects. See the README for the full rule.

#### How often it reconnects

From a device's second connection in a day, one more line:

```
Plant sensor Tomates
● -99 dBm · weak
288 connections in 24 h · 3 proxy changes
```

How many times it took a slot over the last 24 hours, and how many of those went
through a different proxy than the time before. One connection, held, is what a
well-behaved device looks like, so it gets no line. Nothing here is a verdict:
a sensor that wakes every five minutes reconnects all day by design. The count
starts when Home Assistant does, so a slot held since startup shows nothing.

#### Away from its usual proxy

```
Mesh box
● -79 dBm · fair
Usually on AtomeMesh
```

One line when a device has been on another proxy than its usual one for ten
minutes. It is a fact, not a warning: a device can work perfectly well there.
Under `layout: rings` its tile comes right after the ones that keep changing
proxy, and its detail may offer *Send back to AtomeMesh*. See the README for how
the usual proxy is learned.

#### Visual editor and sections

The card has a visual editor (**Edit card**), with the title, the layout, the
names on or off, the tap action and the incident sensor. `proxies:` is not in
it: auto-discovery is the default, and a list written in YAML is left as it is.

In a sections view the one-line layout takes half a section, one row high; the
full card and the rings take the section's width and grow with their content.

#### `layout: tile` — the whole fleet on one line

```yaml
type: custom:bluesight-card
layout: tile
```

```
● BlueSight                              5/12 slots · No incidents
```

A coloured dot, the card's title, how many of the fleet's slots are spent, and
how many incidents are open. **Tapping the line opens the full card in a popup**,
so the rack is one gesture away and costs no room on the page until you ask for
it. Set `tile_tap: more-info` to get Home Assistant's own dialog for the
incident sensor instead. The line is a button to the keyboard as well: Tab
reaches it, Enter or Space opens the popup, Escape closes it and puts the focus
back where it was.

The dot answers *do I need to look*, and nothing else — the tile never says
*where* the problem is. That is the full card's job, one tap below.

| Dot | Meaning |
| --- | --- |
| 🔴 red | An open incident that **wastes a slot**: `deadlock`, `ghost_slot` |
| 🟠 amber | Any other open incident, `bond_lost` included — and an incident that is on with no detail attached |
| 🟢 green | The incident sensor says `off`, and reports its picture complete |
| ⚫ grey | **The diagnostic is not answering**: the sensor is missing, `unavailable`, or reports `availability_degraded` |

Red and amber are the incident feed's own criterion, unchanged (see above).
Grey is the one this card could not do without: a green dot on a fleet whose
diagnostic has stopped reporting would be the single lie a diagnostic card must
never tell. Degradation never hides an incident, though — something seen is a
fact whatever the gaps around it, so an open incident still colours the dot.

The tile reserves one row of dashboard height (`getCardSize()` answers 1), where
the full card grows with the fleet.

#### `layout: rings`, a ring per proxy

```yaml
type: custom:bluesight-card
layout: rings
```

The rack answers *who holds which slot*. The rings answer *how full is each
proxy, and how well are its devices heard*, which is the question a fleet of a
dozen proxies asks.

A strip at the top sums the fleet up: how many proxies, how many slots are
spent, how many devices are heard weakly. Under it each proxy is a ring with
**one segment per slot**:

- a held segment takes the colour of the signal band of the device in it:
  green for good, amber for fair, red for weak, and the theme's info colour
  when no signal was read;
- a free slot is grey, and a device past the end of the rack gets a dashed amber
  segment of its own, as the rack gives it a row;
- the count sits in the middle, and the thin outer arc is the share of the last
  24 hours the proxy had no free slot (the saturation sensor). It is left out
  until the proxy has been observed: unknown is not zero.

Beneath each ring come the proxy's name and "full 42% of the day".

Under the rings, the devices are tiles, **the ones to look at first on top**:

- a device that changed proxy at least `bounce_threshold` times in 24 h
  (default 5) leads, most changes first, with an amber outline and the count
  in bold;
- the rest follow by signal, the weakest band and figure first, then the ones
  with no reading;
- a tile has a badge whose colour and number of bars (three good, two fair, one
  weak) both say the band, the name, `via <proxy> · -83 dBm`, and the device's
  day as one bar per hour, oldest on the left, scaled to its own busiest hour.
  The connections line and the stronger proxy are in the tooltip.

Eight tiles are shown, with a button for the others. The bars come from the
fleet-wide connections sensor, which lists the 20 busiest devices; a quieter
one has no bars, which is also the truth about it. `show_devices: false` drops
the tiles and leaves the rings alone.

`bounce_threshold` is display only. Nothing is raised from it, and a sensor that
wakes every five minutes reconnects all day by design, so the number is yours to
set for your fleet.

**Tap a tile for the device's day.** A popup opens with the signal, three
numbers (connections, proxy changes, proxies used) and a timeline of the last
24 hours: one bar, one colour per proxy, a stay drawn where it began. A stay is
a slot held from the moment it appears to the moment it is released; a gap is a
gap, nothing held the device then, and a stretch BlueSight had not been watching
yet is hatched. A device that moves between proxies all day shows as a mosaic,
which is the question the counter alone cannot answer: *where does it go?*

The timeline is asked for when you tap, through a WebSocket command
(`bluesight/device_timeline`), rather than kept on a sensor: it changes with
every connection in the house and would be pushed to every open dashboard. Two
stays through one proxy less than a minute apart are drawn as one. A device that
reconnects so often that the oldest stays were dropped says so under the line.
The stays are saved with the rest of BlueSight's state, so a restart leaves a
gap and not a hole in the history; a file from before this version simply has
none until the first snapshot.

**Tap a ring for the proxy's day.** The other way round: a popup lists the
devices that held a slot on that proxy over the last 24 hours, longest holders
first, one bar each on a shared axis, so two devices can be read against each
other. It answers what the grey arc cannot: *what is sitting on the proxy that is
always full?* A device Home Assistant cannot name shows its address. At most 12
devices are listed, and the line under them says how many were left out. An
offline proxy can be tapped too: what it held before it dropped is the question
you ask of one. Like the device view, it rests on the stays recorded since 0.11.0,
and asks for them over `bluesight/proxy_timeline` when you tap. A ring is a
button only for a proxy that publishes its `source`, which every proxy BlueSight
creates does.

**Fix it from the detail.** For an admin, a proxy's detail ends with *Restart
proxy*, and a device's with *Reload* and *Pause*. A paused device holds no slot,
so it has no tile to open: what BlueSight paused is listed under the incidents
instead, from the incident sensor's `paused` attribute, each with *Resume*. The first click turns the button into *Confirm?* for five
seconds; the second, within them, runs the action. The result shows under the
buttons: *Done.*, or the reason Home Assistant gives for refusing, such as a
restart less than 10 minutes after the last one. Only what can run is offered:
no button for a proxy without a restart button, or for a device no single
integration owns. Anyone who is not an admin sees no buttons, and the card does
not even ask. See
[Fixing from BlueSight](../README.md#fixing-from-bluesight).

**`popup_layout`** picks what the one-line card's popup shows: `full` (the
default) or `rings`. With `rings`, the popup holds the ring layout, and a tap on
one of its devices or rings **changes that same popup's screen** instead of opening a
second one on top: the detail replaces the list, with a "Back" (Escape goes back
first, then closes).

```yaml
type: custom:bluesight-card
layout: tile
popup_layout: rings
```

**Pairing keys, per proxy.** The `full` and `rings` layouts, on a dashboard or in
the popup of the one-line card, end with a folded *Pairing keys* section: one column per proxy, one row per device that has a key
somewhere. A device that needs pairing can only reconnect through a proxy that
holds its key, so this is what to look at before moving or resetting one. Each
cell is a key, a dash (no key) or a question mark (*not reported*: the proxy is
offline, or does not run the
[ESPHome component](esphome-component.md)), and a green circle marks the proxy
holding the connection now. A dash is not a fault, and a device with no key on
any proxy is not listed, since most devices need none. An address *unknown to
Home Assistant* is often a device you no longer have whose key stayed behind; a
device that uses a private address can also show up that way.

The section appears once at least one proxy reports its keys. It is asked for
over `bluesight/pairing_keys`, and nothing is recorded.

An offline proxy is faded and draws no segments and no devices, because its last
known occupants are the thing you must not believe. The rings flow into as many
columns as the card is wide, so a phone gets two and a wide section more.

Nothing here is a verdict. Like the signal line, the colours only name a band,
and no incident is raised from them. `layout: full` stays the default, so a
stored config means what it always meant.

### Languages

The card is translated: English and French ship, anything else falls back to
English. It renders in the **viewer's** language — the one set on their Home
Assistant user profile — not the installation's, so two people looking at the
same dashboard each read it in their own. Nothing to configure; the card reads
`hass.language` and fetches the matching catalogue.

The one part that does *not* follow the viewer is the incident **detail** line.
That text is a published attribute of `binary_sensor.bluesight_incident`,
rendered once in the installation's language because user automations build
push notifications from it; the card prints it as it arrives. Adding a language
is described in [translations.md](translations.md).

### 1. Nothing to install

The card ships **inside the integration**. The Marketplace copies
`custom_components/bluesight/`, the card lives at
`custom_components/bluesight/frontend/www/bluesight-card.js`, so installing or
updating BlueSight delivers the card too.

On setup the integration serves it at `/bluesight/bluesight-card.js` and — on a
storage-mode dashboard, which is the default — registers the dashboard resource
for you. There is nothing to copy and nothing to declare.

Hard-refresh the browser (Ctrl/Cmd+Shift+R) once after installing, then skip to
step 3.

> **Upgrading from 0.3.x?** You no longer need your hand-placed
> `config/www/bluesight-card.js`. BlueSight rewrites an existing
> `/local/bluesight-card.js` resource to the served path rather than adding a
> second one, so the card keeps working across the upgrade; the leftover file in
> `config/www/` is then dead weight you can delete.

### 2. YAML-mode dashboards only

Home Assistant does not let an integration write to a YAML-managed resource
list, so if your Lovelace is in YAML mode, declare the resource yourself:

```yaml
resources:
  - url: /bluesight/bluesight-card.js
    type: module
```

The file is served either way — only the registration differs. On storage mode
(the default) this step does not apply.

### 3. Add the card

Minimal config — everything is auto-discovered:

```yaml
type: custom:bluesight-card
```

Override form (all keys optional):

```yaml
type: custom:bluesight-card
title: BlueSight                                  # card header text
incident_entity: binary_sensor.bluesight_incident # default shown
show_devices: true                                # false = one row of pips,
                                                  # no names (see above)
proxies:                                            # skip auto-discovery
  - sensor.living_room_proxy_slots_used
  - sensor.garage_proxy_slots_used
```

If no proxies are found the card shows a helpful hint instead of failing.

### Screenshot

The `layout: rings` view, with example names:

![The rings layout](images/card_en.png)

And the detail a tap on a device opens, with *Reload* and *Pause* as an admin sees them:

![A device's detail](images/card_detail_en.png)

The detail a tap on a ring opens, with the devices that held a slot on that proxy and *Restart proxy*:

![A proxy's detail](images/card_proxy_en.png)

---

## Option B — native-card fallback (no custom JavaScript)

This uses only built-in Lovelace cards, so it works even if you never install
the custom card. It gives you most of the value: per-proxy slot and health
tiles, plus a conditional incident panel.

Paste this as a **manual card** (or into raw-config YAML). Replace the example
`sensor.*` entity ids with your own proxy entities (see them under
Developer Tools → States, filter `slots_`).

```yaml
type: vertical-stack
cards:
  # --- Per-proxy slot usage + health ---------------------------------------
  - type: grid
    columns: 2
    square: false
    cards:
      - type: tile
        entity: sensor.living_room_proxy_slots_used
        name: Living room · slots
      - type: tile
        entity: sensor.living_room_proxy_last_device_seen
        name: Living room · last advert
      - type: tile
        entity: sensor.garage_proxy_slots_used
        name: Garage · slots
      - type: tile
        entity: sensor.garage_proxy_last_device_seen
        name: Garage · last advert

  # --- Incident panel: only shown when an incident is active ----------------
  - type: conditional
    conditions:
      - entity: binary_sensor.bluesight_incident
        state: "on"
    card:
      type: markdown
      content: >
        ## ⚠️ BLE incidents:
        {{ state_attr('binary_sensor.bluesight_incident', 'incident_count') }}

        {% for inc in state_attr('binary_sensor.bluesight_incident',
        'incidents') or [] %}
        - **{{ inc.kind | replace('_', ' ') }}** — `{{ inc.address }}`{% if
        inc.detail %} — {{ inc.detail }}{% endif %}
        {% endfor %}

  # --- Optional: a subtle "all clear" panel when there are no incidents -----
  - type: conditional
    conditions:
      - entity: binary_sensor.bluesight_incident
        state: "off"
    card:
      type: markdown
      content: >
        ✅ No BLE incidents.
```

Notes:

- The card list is static, so add one row per proxy you have. (The custom card
  in Option A discovers them automatically; the native fallback cannot, by
  design.) Find your entity ids under Developer Tools → States, filter `slots_`.
- `sensor.<proxy>_slots_used` carries `total`, `free`, `allocated` and
  `allocated_devices` as attributes, so a tile on it already tells you the whole
  slot story; the separate `_slots_free` sensor is there for templates and
  history. A markdown card can iterate `allocated_devices` to name the devices
  holding the slots, exactly as the custom card does — the resolution is done in
  the backend, so the names are simply there to read.
- The markdown card iterates the `incidents` attribute with a Jinja `for` loop
  and guards the empty case with `or []`, so it renders cleanly even mid-update.
- `conditional` cards hide themselves entirely when their condition is false, so
  the incident panel only appears when something is actually wrong.
- The fallback prints the raw `kind` (`ghost slot`) rather than a translated
  label, because a Jinja template has no access to BlueSight's catalogue. The
  `detail` line beside it *is* translated — it arrives already rendered in the
  installation's language.
- On a `sections` dashboard, drop the `vertical-stack` and put each group in its
  own section behind a `heading` card — that is the current Home Assistant
  layout idiom and it reflows better on phones.

---

## Troubleshooting

**"Custom element doesn't exist: bluesight-card".** The module was not loaded.
First check the file is being served: browse to
`http://<your-ha>:8123/bluesight/bluesight-card.js`. You should get the file,
not a 404 — if it 404s, the integration did not finish setting up.

If it is served, the resource is missing. On a YAML-mode dashboard that is
expected: declare it yourself (step 2). On storage mode, check the Home
Assistant log for a `bluesight` warning naming the URL to add by hand, and
verify under Settings → Dashboards → ⋮ → *Resources* (the menu only appears
with *Advanced Mode* enabled in your user profile).

Otherwise the browser cached a failed load — hard-refresh with
Ctrl/Cmd+Shift+R.

**The card renders but an old version of it.** The served URL carries a
digest of the card file as a cache-buster, so any change to the card is a new
URL and busts it by itself, and its catalogues are revalidated on every load.
Reload the dashboard once after an update so it picks up the new URL. If you still have a hand-registered
`/local/bluesight-card.js` from 0.3.x pointing at a stale copy, delete that
resource — the integration serves its own.

**The card is empty / "No BlueSight proxies found".** The card looks for
`sensor.*_slots_used` entities carrying a `total` attribute. If your proxies are
named unusually, list them explicitly with the `proxies:` config key rather than
relying on discovery.

**A proxy shows `scan only — no connection slots`** (or its translation).
That is correct, not a bug: habluetooth registers non-connectable scanners with
zero slots. They can
see advertisements but never hold a connection.

---

## Roadmap

Animated live-migration transitions (showing a slot moving between proxies) are
intentionally out of scope and may arrive in a later release.
