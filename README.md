# Gira HomeServer Sonos integration

Native HSL3 logic modules for the Gira HomeServer / FacilityServer that
control Sonos players over the local UPnP/SOAP API. No bridge service,
no external machine, no SSH access required — the integration runs
entirely inside the HomeServer's own logic engine.

Three LBS modules:

| LBS | Name | Role |
| --- | --- | --- |
| **22000** | Sonos Player | One instance per Sonos player. Play / pause / stop / next / prev (both rising-edge and value-toggle inputs), volume, mute, shuffle, repeat, preset stepping through the Admin library, status outputs (discrete Is\* booleans, per-action \*Allowed flags so a Gira tile can grey out buttons the player would reject, Album, AlbumArtURI, active preset name, group info), UPnP event push. On a group member, transport commands go to the group coordinator (as in the Sonos app). |
| **22001** | Sonos Admin | Singleton companion. Web UI at `http://<hs-ip>:8080/` for managing players (by **UUID / MAC / IP / name**), a global preset library (radio / playlists / line-in / Bluetooth, indices 11+), up to 10 per-player preset slots on each player card (indices 1..10), group presets, project-wide Player Defaults, and Sonos Cloud OAuth. Runs periodic + KNX-triggerable SSDP discovery with a structured `DiscoveredPlayers` output. All inside HSL3, no external process. Optional but recommended. |
| **22002** | Sonos Sound Enhancement | **Optional** per-player companion to LBS 22000. Bass, Treble, Loudness, soundbar Night Mode + Dialog Mode, Crossfade, Sleep Timer, soundbar TV input, status LED, battery (Move/Roam), group volume, surround + sub EQ, Trueplay status. Drop one in for any speaker that needs the extras; leave it off elsewhere. Soundbar / portable-only features no-op gracefully on other hardware. |

Compatible with Sonos firmware **2024+ and 2026** and Gira HomeServer
firmware **4.13+** (HSL3 / Python 3.9 logic-module SDK).

## Features

- **Pure HomeServer install.** Import the `.hslz` archives in Experte
  via *Logikbausteine → Importieren*. No bridge, no SSH, no Linux box.
- **Local control only.** Talks to Sonos players directly via SOAP on
  port 1400. No Sonos OAuth required for control, no developer
  registration, no rate limits, no cloud dependency.
- **UPnP event push.** Each player subscribes to AVTransport +
  RenderingControl events; status outputs update in ~1 s when state
  changes externally (Sonos app, AirPlay handoff, volume knob).
- **Firmware-2026 hardening.** Metadata-free SetAVTransportURI, the
  `x-rincon-mp3radio://` direct-broadcast scheme, and an automatic
  fallback ladder for players that reject the first attempt. Container
  URIs (Spotify / Apple / Sonos saved queues) take the queue-and-play
  path so playlists actually play.
- **Web admin UI** (LBS 22001, optional): runs at
  `http://<hs-ip>:8080/` *from inside HSL3* — no external process.
  Manage discovered + manually-added players, browse a player's
  Favorites (FV:2) + audio inputs (AI:) + saved playlists (SQ:), edit
  the global preset library — including join presets that make a
  player follow a master speaker — define group presets, set
  project-wide Player Defaults (PollInterval / SubTimeout /
  HttpTimeout / CallbackBase / Marquee max length), authorize Sonos
  Cloud OAuth.
- **DHCP-resilient player references.** When Admin is present, LBS
  22000's `Host` input accepts UUID / MAC / name / IP. UUID is
  preferred — stable across firmware updates and DHCP renumbering.
  Defense in depth against IP-swap confusion: the Admin SSDP merger
  matches records by UUID/MAC only (never by IP alone, so a lease
  rotation cannot cause one speaker's data to overwrite another's),
  the `resolve_host` lookup prefers UUID over name, and every Player
  block re-verifies its speaker's `<UDN>` against the expected UUID
  whenever the resolved IP changes under it, and every 10 minutes
  besides (two speakers can swap leases unnoticed) — a mismatch writes
  `HOST_IDENTITY_MISMATCH` to `Last error` and takes the player
  offline rather than silently controlling the wrong room.
- **Designed for months/years of uptime without a restart.** Both the
  Admin HTTP server and the shared NOTIFY listener are
  `ThreadingHTTPServer`s running under a watchdog: concurrent requests
  don't serialise behind one slow upstream speaker, and if the
  `serve_forever` thread itself exits on an FD-exhaustion or OOM blip
  the watchdog rebinds on the same port so active Sonos subscriptions
  keep delivering. Every timer that measures an interval (SSDP scan
  deadlines, UPnP subscription renewal thresholds, media-clip wait
  loops) uses `time.monotonic()`, so NTP steps, DST transitions and
  manual clock changes can't silently expire subscriptions or turn a
  short wait into an hours-long hang. Admin state (players, presets,
  group presets, cloud tokens, defaults, remote-access settings)
  persists to **one** retentive envelope store written in a single
  atomic `set_store` call, so a power cut mid-persist can't leave
  presets pointing at a vanished player; uploaded sounds are kept in a
  separate store so a large clip can never block that write. Debug
  fields `Notify rebinds` and `Notify last crash` surface the
  watchdog's health at a glance. Every call to a speaker has a limit on
  its *total* time and on the size of the answer, so a hung or
  trickling device can't hold a block; commands that waited longer
  than 30 s behind such a speaker are dropped instead of replayed; and
  subscriptions a restarted speaker forgot are renewed by themselves
  (see section 18 of `docs/DESIGN-DECISIONS.md`).
- **Group presets.** Predefine master + members in the Admin UI;
  trigger `GroupPreset` on any Player block to form the group.
  Every speaker is verified by its `<UDN>` before it joins; failures
  show as `GROUP_PARTIAL: <names (reason)>` or
  `GROUP_MASTER_UNREACHABLE: <name>` on `LastError`.
  `Ungroup` breaks the player out again.
- **Global + per-player presets.** Slots 1..10 on each Player block
  are reserved for *per-player* presets configured under the
  player's own card in the Admin UI — every player has its own
  independent set. Global presets start at index 11 and each keeps
  its number (shown and editable as `#` in the Admin UI) — adding or
  renaming a preset never renumbers the others, so a KNX button wired
  to `StartRadio = 14` keeps playing the same preset on every player. `PresetNextPrev` cycles the combined list (configured
  per-player slots first, then globals), skipping empty slots and
  wrapping at both ends. Per-player presets persist across
  HomeServer restarts.
- **KNX-friendly outputs.** ZoneName, Online, State, IsPlaying /
  IsPaused / IsStopped / IsTransitioning, PlayAllowed / PauseAllowed /
  StopAllowed / NextAllowed / PrevAllowed / ShuffleAllowed /
  RepeatAllowed, Volume, Mute, Title, Artist, Album, AlbumArtURI,
  ShuffleState, RepeatState, GroupInfo, IsCoordinator, ActiveStation,
  ActiveStationName, LastError, Subscribed — wire to group addresses with the recommended
  DPTs in [docs/KNX-MAPPING.md](docs/KNX-MAPPING.md).
- **Persistence.** Admin's registries (players, presets, group
  presets, cloud credentials, player defaults) survive HomeServer
  restarts in HSL3 retentive stores: packed, in pieces below the
  10,000 bytes a HomeServer keeps per store, in two banks written in
  turn so a save cut short leaves the one before it whole.
- **Graceful degradation.** If a listener can't bind, modules fall
  back to timer-based status polling and keep working.
- **Join presets.** Create a preset in the Admin UI that joins another
  speaker instead of playing a stream: name it, pick the master from
  the dropdown, and that preset (triggerable via `StartRadio` /
  `StartRadioName` / `PresetNextPrev`) makes this player follow the
  master's playback.
- **Sounds library.** Upload notification clips (doorbell, alarm, TTS
  recordings) via the Admin UI. The Player block's `PlaySound` input
  invokes Sonos's native `AudioClip.LoadAudioClip` service on S2
  firmware — same path Home Assistant's `announce: true` uses — so the
  player ducks the music, plays the clip, and resumes automatically.
  On S1 hardware (no AudioClip service) it falls back to a snapshot /
  play / restore cycle. Library starts empty; drop in any MP3 / WAV /
  AAC / M4A / OGG / FLAC (checked by file content) up to 1 MB per
  clip, 3 MB in total, kept as files on the HomeServer's disk, a copy
  in each of three places (a sound with no copy left, e.g. after a
  firmware update, says so; *Upload again* on its row restores it with
  its number). A slow
  whoop is built in (#900): the alarm plays it when the chosen sound's
  file is missing.
- **Evacuation alarm.** One KNX group address on the `Alarm` input of
  every Player block: while it is 1 every speaker leaves its group, is
  unmuted and plays the alarm sound (e.g. the slow whoop in
  `sounds/slow-whoop-nen2575.mp3`) at the alarm volume, over and over;
  whatever someone changes in the Sonos app is put right within a few
  seconds. At 0 volume, mute and source go back as they were, without
  playing. `AlarmActive` confirms it per room. `AlarmDrill` and
  `AlarmTest` do the same with a drill or test sound; the alarm always
  wins. After a test message alone the music goes on where it was; after an
  alarm or drill it does too when the Admin says so, or at a 1 on
  `AlarmResume` (a button). Ready-made spoken versions, Dutch or Dutch then English, are in
  `sounds/`. An extra on
  top of a certified evacuation system (NEN 2575 / EN 54), not a
  replacement.
- **Admin via the HomeServer's own HTTPS address.** The Admin block
  declares the HSL3 `base_path` / `destination_port` inputs, so the
  HomeServer forwards `https://<HS>/sonos/` to it (same address and
  certificate as the HS; E1 `WebBasePath` = `sonos`, E2 `HttpPort` =
  8080; the trailing slash is required). Those URLs are not behind the
  HS login, so they stay locked until you set a password in the Admin
  UI; LAN access on port 8080 is unchanged. See `docs/HOMESERVER-TILE.md`.
- **Tile on the HomeServer start page.** The HS start page has a
  built-in *Manage Sonos Favorites* tile that appears when `HEAD /sonos/`
  (through the HS forwarding) answers 501; the Admin answers the probe
  that way and redirects the tile's fixed link (port 18080) to
  `https://<HS>/sonos/` once a password is set, or else to the LAN page.
- **Optional sound-tuning companion (LBS 22002).** Per-player,
  additive — leave it off when you don't need the extras. 16 inputs
  / 20 outputs covering Bass, Treble, Loudness, soundbar Night Mode
  + Dialog Mode, Crossfade, Sleep Timer, soundbar TV input,
  status LED, battery + charging (Move/Roam), proportional group
  volume, surround channels + sub gain, Trueplay status. Each
  hardware-specific knob (soundbar EQ, portable battery, coordinator
  group volume) fails gracefully on the wrong hardware with a tagged
  LastError so the integrator can spot misconfigured wiring instantly.
- **No tunables on the Player blocks.** `PollInterval`, `SubTimeout`,
  `HttpTimeout`, `CallbackBase` and the marquee max length (scrolling
  of long text outputs, 0 = off) live entirely in the Admin web UI:
  project-wide *Player Defaults* plus optional per-player *Advanced
  overrides* on each player card. One place to tune, no input wires
  to maintain.
- **425 unit tests** with a stubbed `Hsl3Framework`, runnable in CI.

## Repository layout

```
.
├── README.md                    this file
├── requirements.txt             runtime deps (just `requests`, bundled by Gira; Admin cloud sign-in only)
├── docs/                        design / wire-format / commissioning reference
├── help/                        EN + DE help pages and SDK style.css
│   ├── en/log22000.html         English help, F1 in Experte
│   ├── en/log22001.html
│   ├── en/log22002.html
│   ├── de/log22000.html
│   ├── de/log22001.html
│   ├── de/log22002.html
│   └── style.css                SDK stylesheet
├── projects/
│   ├── sonos_player_hsl3/       LBS 22000 source: config.json + hsl3_22000_*.py
│   ├── sonos_admin_hsl3/        LBS 22001 source: config.json + hsl3_22001_*.py
│   └── sonos_sound_hsl3/        LBS 22002 source: config.json + hsl3_22002_*.py
├── scripts/
│   ├── build_hslz.py            packager → dist/*.hslz
│   ├── make_slow_whoop.py       writes the whoop files in sounds/ (--speech adds a message)
│   └── make_spoken_message.py   alarm / drill / test text to speech, Dutch or English (Piper, Chatterbox)
├── sounds/                      to upload under Sounds
│   ├── slow-whoop-nen2575.mp3           evacuation tone
│   ├── slow-whoop-nen2575-spoken-nl.mp3 whoop + spoken evacuation message
│   ├── slow-whoop-nen2575-drill-nl.mp3  whoop + "dit is een oefening"
│   ├── test-message-nl.mp3              gong + "dit is een test"
│   └── *-nl-en.mp3                      the same three, Dutch then English
├── tests/
│   └── test_logic_modules.py    472 unit tests with a stubbed framework
└── dist/
    ├── 22000_sonos_player.hslz  deployable archive (committed)
    ├── 22001_sonos_admin.hslz
    └── 22002_sonos_sound.hslz
```

## Quick start

1. **Import the .hslz files in Experte.** *Logikbausteine →
   Importieren* → pick the three archives from `dist/` (Sound
   Enhancement 22002 is optional). The blocks appear under
   **Multimedia → Sonos**.

2. **(Recommended) Add the Admin block.** Drop a *Sonos Admin* block
   onto the canvas. Download. Browse to `http://<hs-ip>:8080/` —
   discover players, add players manually, browse Favorites, build
   the preset library, define group presets, set defaults.

3. **Add a *Sonos Player* block per player.** Set `Host` to the
   player's UUID (copy from the Admin UI by clicking the UUID on the
   card). Wire control inputs to KNX group addresses. Wire status
   outputs using the DPTs in [docs/KNX-MAPPING.md](docs/KNX-MAPPING.md).

4. **Download to HomeServer.** The first Tick runs 5–65 s after the
   start (spread at random so 100+ blocks don't all poll at once);
   then the UPnP subscriptions register and status outputs populate.
   After that the status poll runs every PollInterval (default 60 s).

## Build the .hslz from source

The committed archives in `dist/` are ready to import. To rebuild
after editing a `.py` or `config.json` you need the Gira HSL3
generator (closed-source Python 3.9 bytecode shipped with the Experte
SDK):

```sh
GIRA_HSL3_GEN=/path/to/generator3.cpython-39.pyc \
PYTHON39=/path/to/python3.9 \
python3 scripts/build_hslz.py
```

Without the generator the script still produces a spec-compliant
archive shell with help + style.css; drop the `.hsl` into the archive
on a machine that has the SDK.

## Run the tests

```sh
python3 tests/test_logic_modules.py
```

472 tests covering: pure helpers (SOAP fault extraction, NOTIFY parsing,
URI normalisation, play-mode composition, transport-actions parsing,
iso-8859-15 encoding), the
`LogicModule` IO contract (string outputs are bytes, numeric outputs
are float/int), Admin registry CRUD + persistence round-trip, group
preset dispatch, container playback (queue-and-play), and the
Admin-default fallback for Player tunables, and hostile input from the
network (crafted speaker answers, oversized or trickled requests,
login guessing), and recovery from misbehaving speakers (hung or
trickling answers, lost subscriptions, removed or swapped addresses,
NaN telegrams). No HomeServer needed —
the `StubFramework` mirrors the real `Hsl3Framework` surface.

## Documentation

- [docs/KNX-MAPPING.md](docs/KNX-MAPPING.md) — recommended group-address
  layout and DPTs.
- [docs/FEATURE-PARITY.md](docs/FEATURE-PARITY.md) — exhaustive mapping
  of every integration feature to where it lives in the code.
- [docs/DESIGN-DECISIONS.md](docs/DESIGN-DECISIONS.md) — trade-offs and
  rationale behind the implementation.
  Section 15 covers large sites (schools, offices, 100+ speakers,
  several VLANs).
- [docs/MANUAL-VERIFICATION.md](docs/MANUAL-VERIFICATION.md) —
  hardware-in-the-loop commissioning checklist.
- [docs/HOMESERVER-TILE.md](docs/HOMESERVER-TILE.md) — how to surface
  the Admin URL on the HomeServer's start page as a tile.
- [docs/sonos-wire-format.md](docs/sonos-wire-format.md) — UPnP NOTIFY
  payload reference + raw SUBSCRIBE / RENEW format.

## SDK compliance

The modules conform to every rule in the GiraHSL skill:

- Filename `hsl3_<ID>_<name>.py`, mandatory `LogicModule` class,
  constructor takes `hsl3` framework as `self.fw`.
- String outputs encoded as `bytes` with `iso-8859-15`; numeric outputs
  as `float`/`int`; never `str` or `None`.
- `set_output` / `set_timer` / `set_store` only ever called in node
  context. Worker threads use `self.fw.run_in_context(callback, params)`.
- `stores[].type` set on every store entry.
- No `|` or `"` in any label, name, category, or translation —
  verified by the build script's record-5000 field-count check.
- HSLZ archives use the flat-root layout
  (`<ID>_<name>.hsl`, `EN-log<ID>.html`, `DE-log<ID>.html`,
  `style.css`) with the `href="../style.css"` → `href="style.css"`
  rewrite per SDK.

## License

MIT
