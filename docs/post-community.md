# community.home-assistant.io announcement (English)

> **The opening post of the live thread, as it stood on 2026-12-28 (v0.15.0).**
>
> https://community.home-assistant.io/t/bluesight-see-whats-actually-holding-your-bluetooth-proxy-slots/1022461
> (posted 2026-08-24).
>
> Update it by **editing that opening post**, never by replying: a reader lands
> on the opening post, so a correction posted as a reply is one almost nobody
> reads. It is editable again (it was not in the first days, when Discourse's
> edit time limit applied), so copy any change made here back over it, and any
> change made there back here.
>
> It is deliberately short and points to the README, which is the reference.
> It carries no ESPHome snippet, so no version pin to keep current.
>
> The French HACF version is in `post-hacf.md`.

---

> ### 📍 News and support live on GitHub
>
> I maintain this integration alone and unpaid, so everything is tracked in one place: **[report a bug or ask a question](https://github.com/dasimon135/ha-bluesight/issues/new/choose)**.
>
> New features are announced further down this thread, and **the Marketplace offers you every update**, release notes included. Otherwise, the RSS feed `https://github.com/dasimon135/ha-bluesight/releases.atom`, or **Watch → Releases** on the repository.
>
> This thread stays open for user-to-user help. The [README](https://github.com/dasimon135/ha-bluesight#readme) is the reference and stays current — this post does not.

Hi everyone,

I've published a custom integration for a problem that cost me a lot of time and for which I could not find any existing tool.

**Repo:** https://github.com/dasimon135/ha-bluesight

Home Assistant shows you which devices a Bluetooth proxy can *hear*, but not which ones are holding its GATT connection slots. An ESP32 proxy has only three by default. When one gets stuck on a dead device, your other Bluetooth entities go `unavailable` with no error — you restart the proxy at random and it happens again.

BlueSight reads the slot data Home Assistant already tracks internally and turns it into diagnostics: **deadlock** (a device connected to two proxies at once — [core issue #176516](https://github.com/home-assistant/core/issues/176516)), **ghost slot**, **pairing storm**, **missing pairing key**, plus proxy offline/stalled/reboot-storm detection. Everything shows up as sensors plus a notification naming the fix, not just an error code. An optional ESPHome component upgrades the heuristics to measured evidence — details in the [README](https://github.com/dasimon135/ha-bluesight#readme).

**Detection is read-only.** BlueSight can also restart a stuck proxy, reload or pause the integration behind a misbehaving device, or close a single connection if the proxy runs the optional ESPHome component. But only when you ask: from Repairs, the card or a phone notification. Never on its own.

**Requirements:** Home Assistant ≥ 2025.7, one or more ESPHome Bluetooth proxies (or local adapters).

**Installing:** open Settings → Marketplace, search for **BlueSight** and install it. Restart if Home Assistant asks for it, then go to Settings → Devices & Services → Add Integration → BlueSight. The Lovelace card ships with the integration, nothing to add by hand.

Feedback wanted, especially false positives and larger multi-proxy setups I can't test myself. Issues and questions welcome here or on [GitHub](https://github.com/dasimon135/ha-bluesight/issues). 🔵
