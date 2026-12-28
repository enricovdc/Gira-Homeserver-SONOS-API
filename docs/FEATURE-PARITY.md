# Feature parity audit

Every user-facing function the integration exposes, and where it lives
in the HSL3 modules. Refreshed against the modules shipped in this
repo: **LBS 22000 Sonos Player** v1.1.19 with 29 inputs / 29 outputs
and two retentive stores, **LBS 22001 Sonos Admin** v1.1.27 with 8
inputs / 8 outputs (the registry in two banks of three stores, sounds
as files), and **LBS 22002 Sonos Sound Enhancement** v1.1.11
(optional companion) with 16 inputs / 20 outputs and no persistent
state.

## Sonos control surface (LBS 22000 inputs)

When this player is a member of a group, the transport and play-mode
commands (Play / Pause / Stop / Next / Prev and their toggles,
SetShuffle / SetRepeat) are sent to the group coordinator once its
`<UDN>` is verified — pressing Pause in the kitchen pauses the group,
as in the Sonos app. Volume and mute stay on this player.

| Function | Input | Notes |
| --- | --- | --- |
| Play | `Play` (E2) | Rising edge → `_action_play` |
| Pause | `Pause` (E3) | Rising edge → `_action_pause` |
| Play / Pause toggle (single 1-bit GA) | `PlayPause` (E4) | Value-driven. Writing 1 plays, writing 0 pauses. |
| Stop | `Stop` (E5) | Rising edge → `_action_stop` |
| Next track | `Next` (E6) | Rising edge → `_action_next` |
| Previous track | `Prev` (E7) | Rising edge → `_action_previous` |
| Next / Previous track toggle | `NextPrev` (E8) | Value-driven. Writing 1 = next, writing 0 = previous. |
| Set absolute volume | `SetVolume` (E9) | Numeric 0–100 |
| Volume up by step | `VolUp` (E10) | One `SetRelativeVolume(+VolStep)` call; the player answers with the new volume. Older firmware that rejects it falls back to GetVolume + SetVolume |
| Volume down by step | `VolDown` (E11) | Same, with `-VolStep`. Steps that arrive while the speaker is still busy are added up into one call (+2 +2 +2 → +6) |
| One-GA volume rocker (DPT 1.007 Step) | `VolUpDown` (E12) | Value-driven. 1 = volume up by `VolStep`, 0 = volume down. DPT 1.008 Up/Down is inverted (0 = up). |
| Set mute (state) | `SetMute` (E13) | **Value-driven** 0/1 — pair with a KNX switch GA that carries the desired state. The Mute output mirrors the actual state. |
| Mute toggle (button) | `MuteToggle` (E14) | **Rising-edge only** — each write of 1 reads the current mute state and flips it. For a KNX push button that always sends value 1 on press. Use `SetMute` instead for a regular switch that sends both 0 and 1. |
| Set shuffle on / off | `SetShuffle` (E15) | Composed with `SetRepeat` into Sonos `PlayMode`; changing one input preserves the other |
| Set repeat-all on / off | `SetRepeat` (E16) | REPEAT_ONE surfaces on `RepeatState` but is not exposed as a separate input |
| Start preset by index | `StartRadio` (E17) | Slots 1..10 = per-player presets configured on this player's card in the Admin UI; 11+ = global library entries by their stable number (`#` in the Admin UI). Same global index on every player. |
| Start preset by name | `StartRadioName` (E18) | Case-insensitive. Per-player presets win over a global of the same name. |
| Next / Previous preset toggle | `PresetNextPrev` (E19) | Cycles through the configured per-player slots (skipping empty ones) then every global preset. Wraps at both ends. NO_PRESETS on LastError when nothing is configured. |
| Form group preset by index | `GroupPreset` (E20) | Stable number (`#` in the Admin UI) into the Admin group-preset library; master + members come from the Admin definition |
| Form group preset by name | `GroupPresetName` (E21) | Case-insensitive |
| Break out of current group | `Ungroup` (E22) | Rising edge → `BecomeCoordinatorOfStandaloneGroup` |
| Play notification sound | `PlaySound` (E23) | Equivalent to Home Assistant's Sonos `announce: true`. Plays a clip from the Admin Sounds library. Primary path is `AudioClip.LoadAudioClip` (S2); falls back to snapshot/restore on S1. |
| Force UPnP re-subscribe | `Resubscribe` (E24) | Rising edge clears SIDs + re-subscribes |
| Evacuation alarm | `Alarm` (E26) | 1 = on: `_alarm_input` → checks on their own thread every `ALARM_CHECK_S` (5 s) and on every NOTIFY (`_alarm_enforce`): `BecomeCoordinatorOfStandaloneGroup`, `SetAVTransportURI` + `Play` of the Admin's alarm sound when it is not playing, `SetMute 0`, `SetVolume` to the alarm volume. Every other input is ignored meanwhile. 0 = off: `_alarm_finish` stops the sound, puts the old source back without `Play` (own queue for a group join / TV / line-in), restores volume + mute. |
| Evacuation drill, test message | `AlarmDrill` (E27), `AlarmTest` (E28), `AlarmResume` (E29) | The same, with the drill or test sound (after test messages alone the music goes on: source, queue track and position, group, then Play after volume and mute; after an alarm or drill too when the Admin's `alarmAfter` is `resume`, else at a 1 on `AlarmResume` within a day); `_alarm_apply` picks the input that wins (`ALARM_INPUTS`: alarm, drill, test) and switches the sound with a new generation, keeping the state from before the first. |

## Status / observability (LBS 22000 outputs)

| Function | Output | Notes |
| --- | --- | --- |
| Sonos Zone Name | `ZoneName` (A1) | Refreshed each Tick from `<roomName>`; picks up renames from the Sonos app within one poll interval |
| Player online state | `Online` (A2) | 1 = recently responded |
| Friendly playback state | `State` (A3) | `Playing` / `Paused` / `Stopped` / `Transitioning` / `Buffering` / `Connecting` / `No media` / `Playing TV` / `Playing line-in`. Sonos `ZPSTR_` leaks are normalised. |
| Is playing | `IsPlaying` (A4) | 1 when `State` is `Playing`. Mutually exclusive with other `Is*` flags. |
| Is paused | `IsPaused` (A5) | |
| Is stopped | `IsStopped` (A6) | |
| Is transitioning | `IsTransitioning` (A7) | Brief; Sonos passes through this when starting / changing tracks |
| Play allowed right now | `PlayAllowed` (A8) | 1 when the player will accept a Play. From Sonos's `CurrentTransportActions`. 0 when offline. |
| Pause allowed | `PauseAllowed` (A9) | Typically 0 for live radio streams (cannot be paused) |
| Stop allowed | `StopAllowed` (A10) | |
| Next allowed | `NextAllowed` (A11) | Typically 1 for queue / playlist, 0 for radio |
| Previous allowed | `PrevAllowed` (A12) | |
| Shuffle allowed | `ShuffleAllowed` (A13) | Heuristic: same as `NextAllowed` — there must be a queue to navigate |
| Repeat-all allowed | `RepeatAllowed` (A14) | Same heuristic as `ShuffleAllowed` |
| Current volume | `Volume` (A15) | 0–100 |
| Current mute | `Mute` (A16) | 0/1 |
| Current track title | `Title` (A17) | `streamContent` (the radio "now playing" label) wins; falls back to `dc:title`. URL-shaped values that Sonos sometimes leaks before ICY metadata arrives are rejected — the Title then shows the active preset name (e.g. "BBC Radio 1") rather than the raw stream URL. `ZPSTR_` leaks normalised. |
| Current artist | `Artist` (A18) | |
| Current album | `Album` (A19) | Empty for radio streams |
| Album-art URL | `AlbumArtURI` (A20) | Relative `/getaa?...` paths converted to absolute `http://<player-ip>:1400/getaa?...` so a Gira visualisation tile can use them directly |
| Shuffle state | `ShuffleState` (A21) | 1 when the player is in any SHUFFLE mode; reflects changes made from the Sonos app |
| Repeat state | `RepeatState` (A22) | 1 when REPEAT_ALL or REPEAT_ONE |
| Group master | `GroupInfo` (A23) | Empty when coordinator / standalone; master's Zone Name (resolved via Admin) or RINCON UUID when a slave |
| Is coordinator | `IsCoordinator` (A24) | 1 when this player is the group coordinator or standalone, 0 when slave. Derived from `CurrentTrackURI` starting with `x-rincon:` |
| Active preset index | `ActiveStation` (A25) | 0 = none. 1..10 = the per-player slot last started; 11+ = the global preset's offset index. Stable across name / index / `PresetNextPrev` triggers. |
| Active preset name | `ActiveStationName` (A26) | Preset's display name (per-player or global, whichever matched). Prefixed with `Loading: ` the moment a preset trigger fires — visible during the SOAP dispatch (matters for group-join and queue playback that take a few seconds). Prefix clears on success. |
| Last error code | `LastError` (A27) | UPnP code, `UNREACHABLE`, `HTTP_<n>`, `NO_HOST_CONFIGURED`, `HOST_IDENTITY_MISMATCH`, `PRESET_NOT_FOUND: <spec>`, `NO_PRESETS`, `RADIO_START_FAILED`, `JOIN_FAILED`, `GROUP_NOT_FOUND: <spec>`, `GROUP_MASTER_UNKNOWN: <id>`, `GROUP_MASTER_NO_UUID`, `GROUP_MASTER_UNREACHABLE: <name>`, `GROUP_PARTIAL: <name (reason)>, …`, `SOUND_NOT_FOUND: <spec>`, `ALARM_NO_SOUND`, `ALARM_SOUND_NOT_FOUND`, `ALARM_SOUND_NOT_PLAYING`, `ALARM_PLAY_FAILED: <fault>`, `ALARM_RESTORE_FAILED`, `GET_VOLUME_FAILED`, `SET_PLAY_MODE_FAILED`, `SUBSCRIBE_FAILED`, `EXCEPTION: …` |
| UPnP subscription health | `Subscribed` (A28) | 1 = both AVTransport + RenderingControl subscriptions alive |
| Alarm confirmed | `AlarmActive` (A29) | 1 once a check found the alarm (drill, test) in place; 0 when off or while the speaker does not answer |

## Player configuration (LBS 22000 tunable inputs)

| Function | Input | Default | Notes |
| --- | --- | --- | --- |
| Player host | `Host` (E1) | "" (required) | UUID (preferred) / MAC / name / IPv4. Admin resolves the first three to a current IP. |
| Volume step | `VolStep` (E25) | 2 | Applied by `VolUp` / `VolDown` / `VolUpDown` |

`PollInterval`, `SubTimeout`, `HttpTimeout`, and `CallbackBase` are
**no longer inputs on the Player block**. They live in the Admin
LBS 22001: project-wide values in the *Player Defaults* section,
plus optional per-player overrides in each player card's *Advanced
overrides* collapsible. The Player module resolves the effective
value via `get_player_tunables(spec)` on every `on_calc` — override
on the player record wins; missing fields fall through to the
project default; project default falls through to hard-coded
fallbacks (60 s / 1800 s / 5 s / auto-detected LAN IP).

## Presets (global library + per-player slots)

Two registries cooperate to drive `StartRadio` / `StartRadioName` /
`PresetNextPrev`:

* **Global presets** live in the Admin's `_stations` registry and are
  shared by every Sonos Player block. Each has a stable number from
  **11** up (shown and editable as `#` in the Admin UI; numbers may
  have gaps and never shift when presets are added or renamed), so a
  given global index points at the same preset on every player — wire
  `StartRadio = 14` once, every speaker plays preset #14.
* **Per-player presets** live on each player record (`_players[pid]
  ["presets"]`) and occupy fixed slots **1..10**. Each player has
  its own independent set; slot 1 on the kitchen speaker is
  unrelated to slot 1 on the office speaker. Slots may be sparse
  (slot 2 + slot 7 only, nothing else) — `PresetNextPrev` skips
  empties.

| Function | Location | Notes |
| --- | --- | --- |
| Maintain the global preset library | LBS 22001 Admin web UI ("Global presets" section) | One source of truth across every player. Captures URI + DIDL-Lite metadata + type tag (radio / playlist / source / track). |
| Maintain per-player presets | LBS 22001 Admin web UI, "Per-player presets" pane on each player card | Up to 10 slots per player. Slots survive across HomeServer restarts via the `PersistedRegistry` envelope. |
| Import a player's Favorites | Admin UI "Favorites" button on a player card | Browses FV:2 (Sonos Favorites), AI: (audio inputs — Line-In on Connect:Amp / Bluetooth on Era 100 / TV on Beam …), and SQ: (saved Sonos playlists). Adds the picked item to the **global** library. |
| Start preset by index | LBS 22000 input `StartRadio` | 1..10 → this player's slot; 11+ → global preset with number `idx` |
| Start preset by name | LBS 22000 input `StartRadioName` | Case-insensitive. Per-player names win over a global of the same name. |
| Direct-stream presets | `_action_start_radio` direct-play path | `x-rincon-mp3radio://` rewrite + metadata-rejection fallback ladder (UPnP error codes 714/716/402/501/800) |
| Cloud-service presets (TuneIn / Spotify / Apple) | `_action_start_radio` cloud path | Preserves the music-service binding from the captured `<r:resMD>` metadata — without it Sonos can't resolve the URI |
| Container playback (playlists, saved queues, albums) | `_play_via_queue` | `RemoveAllTracksFromQueue` → `AddURIToQueue` → `SetAVTransportURI(x-rincon-queue:<uuid>#0)` → `Play`. Routed by `_is_container_uri` |
| Cross-LBS station lookup | `get_station(idx_or_name, player_spec)` / `get_station_indices(player_spec)` / `get_station_count(player_spec)` module-level helpers in the Admin | LBS 22000 calls via `sys.modules` lookup, passing `self._host_spec`. Returns the full record incl. metadata and a `scope` field ("player" or "global"). |
| Group-join preset | Preset record with `uri="x-rincon:RINCON_<master>"` and `type="join"` | Admin UI offers a dedicated "Add join preset" form with a master dropdown so the integrator never types the URI by hand. The Player's `_is_group_join_uri` detects the bare `x-rincon:` scheme and dispatches `SetAVTransportURI` without a subsequent `Play` — slaves auto-inherit the master's transport state. Triggered like any other preset via `StartRadio` / `StartRadioName` / `PresetNextPrev`. |

## Sounds (notification clips)

| Function | Location | Notes |
| --- | --- | --- |
| Upload an audio file | Admin web UI "Sounds" section, `POST /api/sounds` | Accepts MP3 / WAV / AAC / M4A / OGG / FLAC, checked by file content (the MIME type the browser claims is ignored; anything else is rejected), up to `MAX_SOUND_BYTES` (1 MB) per clip and `MAX_SOUNDS_TOTAL_BYTES` (3 MB) in total; the page shows how much is used. A library saved under the old 8 MB limit is kept, uploads wait until it is below 3 MB. Body is base64-encoded so the upload survives the existing JSON HTTP API. |
| List sounds | `GET /api/sounds` | Returns `[{id, name, filename, size, mime, index}]` — `data_b64` is never echoed back to keep listing payloads small. |
| Rename / delete | `PATCH` / `DELETE /api/sounds/{id}` | Standard CRUD. |
| Serve audio to Sonos | `GET` / `HEAD /sounds/{id}/{filename}` | Public route (on the LAN) the Sonos player fetches when LBS 22000 plays the clip. `Content-Type` comes from the content-checked audio type so decoders pick the right codec; supports `HEAD` and single byte ranges (`206` / `416`). |
| Trigger from KNX / Player block | LBS 22000 input `PlaySound` (E23) | Writes the sound's number (`#`) → `_action_play_sound` → tries native `AudioClip.LoadAudioClip` first → falls back to snapshot/play/restore on failure. |
| Native announcement (S2) | `AudioClip.LoadAudioClip` SOAP at `/AudioClip/Control` | Service `urn:schemas-sonos-com:service:AudioClip:1`. `ClipType=CUSTOM` + `StreamUrl` makes Sonos fetch the audio and play it on top of the current source — ducking + auto-resume handled by the player firmware. The same service Home Assistant's `announce: true` uses on modern hardware. |
| Cross-LBS URL resolution | `get_sound_url` module-level helper | Returns `http://<hs-ip>:<admin-port>/sounds/<id>/<filename>` using the Admin's bound port. |
| Alarm sound | Admin web UI "Alarm" section, `PUT /api/player-defaults {alarmSoundId, drillSoundId, testSoundId, alarmVolume}`; per player `alarmVolume` in the Advanced overrides | `get_alarm_settings(spec, kind)` gives the Player the sound and volume for "alarm", "drill" (none: the alarm sound) or "test" (none: no sound). Played through the transport (`SetAVTransportURI`), not AudioClip, so the music is not ducked under it but replaced. Removing the sound clears the choice. `scripts/make_slow_whoop.py` writes `sounds/slow-whoop-nen2575.mp3` (500 → 1200 Hz in 3.5 s, 0.5 s silence, 8 cycles; MP3 64 kbit/s through ffmpeg, a name ending in `.wav` for a WAV; square wave like an electronic sounder, `--wave sine` / `saw` for other variants); `--speech` adds a spoken message after three whoops (`--whoops 0 --chime`: a gong instead, for a test). `scripts/make_spoken_message.py` speaks the alarm, drill and test texts in Dutch or English (`--lang`) with Piper or Chatterbox (`--engine`): `sounds/slow-whoop-nen2575-spoken-nl.mp3`, `-drill-nl.mp3`, `test-message-nl.mp3`, and the same with `-nl-en` (`--speech` twice: Dutch, then English). |
| Fallback for S1 / older firmware | `_snapshot_transport` + `_wait_until_stopped` + `_restore_transport` | Captures CurrentURI + metadata, RelTime, TransportState, Volume, Mute. After the clip ends restores via SetAVTransportURI → Seek(REL_TIME) → SetVolume → SetMute → Play (only if the snapshot was PLAYING). Radio-stream Seek rejection (UPnP 711) is ignored — radio resumes "from now" rather than the original timestamp. |

## Sound Enhancement (LBS 22002, optional)

Per-player companion that adds the sound-tuning controls not worth
carrying on every Player block. Polling-only — no UPnP subscriptions.
The Host input takes the same UUID/MAC/name/IP as the matching LBS
22000; resolution goes through the Admin registry.

| Function | LBS 22002 input | Output | Notes |
| --- | --- | --- | --- |
| Bass | `SetBass` (E2) | `Bass` (A2) | -10..+10, clamped at the input boundary. Issues `RenderingControl#SetBass`. |
| Treble | `SetTreble` (E3) | `Treble` (A3) | -10..+10, same clamping. `RenderingControl#SetTreble`. |
| Loudness | `SetLoudness` (E4) | `Loudness` (A4) | 0/1. `RenderingControl#SetLoudness` with `Channel=Master`. |
| Soundbar Night Mode | `SetNightMode` (E5) | `NightMode` (A5) | `RenderingControl#SetEQ` with `EQType=NightMode`. Non-soundbars surface `NIGHTMODE_UNSUPPORTED` on `LastError`. |
| Soundbar Dialog Mode | `SetDialogMode` (E6) | `DialogMode` (A6) | `RenderingControl#SetEQ` with `EQType=DialogLevel`. `DIALOGMODE_UNSUPPORTED` on non-soundbars. |
| Crossfade | `SetCrossfade` (E7) | `Crossfade` (A7) | `AVTransport#SetCrossfadeMode`. A group setting: on a group member (CurrentURI `x-rincon:`) it is read from and sent to the coordinator, whose address is checked against its UDN. |
| Sleep timer | `SetSleepTimer` (E8) | `SleepTimerRemaining` (A8) | Minutes in (0 cancels); `AVTransport#ConfigureSleepTimer` with `NewSleepTimerDuration=HH:MM:SS`. Output is the remaining seconds polled via `GetRemainingSleepTimerDuration`. Like crossfade, sent to / read from the coordinator on a group member. |
| Soundbar TV input | `SetTVMode` (E9) | `TVMode` (A9) | Rising edge dispatches `SetAVTransportURI(x-sonos-htastream:<UUID>:spdif) + Play`. Reverse is "trigger a music preset on LBS 22000". Polled via `GetMediaInfo`. UUID looked up via the Admin registry. |
| Status LED | `SetLED` (E10) | `LED` (A10) | `DeviceProperties#SetLEDState` / `GetLEDState` — accepts the literal strings "On" / "Off". |
| Battery (Move / Roam) | n/a | `BatteryPercent` (A11), `BatteryCharging` (A12) | Plain HTTP `GET /status/batterystatus` on the player; parses `<Data name="Level">` and `<Data name="PowerSource">`. 0 / 0 on mains-only hardware. |
| Group volume | `SetGroupVolume` (E11) | `GroupVolume` (A13) | `GroupRenderingControl#SetGroupVolume` / `GetGroupVolume`. Single GA controls the whole zone proportionally. Coordinator-only — slaves surface `GROUP_NOT_COORDINATOR` on LastError when UPnP returns error 701. A `SnapshotGroupVolume` is taken first so the room balance is kept, except while the speaker's own volume reads 0 (then the earlier snapshot is kept, so rooms return at their old ratios). |
| Surround enable | `SetSurroundEnable` (E12) | `SurroundEnable` (A14) | `RenderingControl#SetEQ` with `EQType=SurroundEnable`. Soundbar+surround-pair only. `SURROUND_UNSUPPORTED` on hardware without surrounds. |
| Surround level | `SetSurroundLevel` (E13) | `SurroundLevel` (A15) | Same SetEQ, `EQType=SurroundLevel`. Clamped -15..+15. |
| Sub enable | `SetSubEnable` (E14) | `SubEnable` (A16) | `SetEQ` `EQType=SubEnable`. `SUB_UNSUPPORTED` when no Sub is paired. |
| Sub gain | `SetSubGain` (E15) | `SubGain` (A17) | `SetEQ` `EQType=SubGain`. Clamped -15..+15. |
| Trueplay applied | `SetTrueplay` (E16) | `Trueplay` (A18), `TrueplayAvailable` (A19) | `RenderingControl#SetRoomCalibrationStatus` / `GetRoomCalibrationStatus`. Only toggles application; calibration itself is iOS-only. `TrueplayAvailable` is 1 when a profile exists. |
| Reachability | n/a | `Online` (A1) | 1 when at least one SOAP call in the latest Tick succeeded. |
| Error | n/a | `LastError` (A20) | UPnP code / `NIGHTMODE_UNSUPPORTED` / `DIALOGMODE_UNSUPPORTED` / `SURROUND_UNSUPPORTED` / `SUB_UNSUPPORTED` / `GROUP_NOT_COORDINATOR` / `TV_NO_UUID` / `NO_HT_STREAM` / `TRUEPLAY_UNAVAILABLE` / `UNREACHABLE` / `HTTP_<n>` / `EXCEPTION: …`. |

Like LBS 22000, this block has **no tunable inputs**. `PollInterval`
and `HttpTimeout` come from the Admin's Player Defaults + per-player
overrides via the same `get_player_tunables(spec)` lookup.

## Group presets

| Function | Location | Notes |
| --- | --- | --- |
| Define group presets | Admin web UI "Group presets" section | Master + members; master auto-stripped from members list |
| Form a group | LBS 22000 input `GroupPreset` / `GroupPresetName` | Resolves the master to a RINCON UUID and verifies master and each member by `<UDN>` before sending (all speakers checked in parallel); a master that is itself a group member is made standalone first; then issues `SetAVTransportURI(x-rincon:<master-uuid>)` on all members at once (a member that answers with a SOAP fault gets one more try on its own) |
| Break out of a group | LBS 22000 input `Ungroup` | `BecomeCoordinatorOfStandaloneGroup` on this player only; other members keep playing on the master |
| Partial-failure reporting | `_action_group_form` | `GROUP_PARTIAL: <names + reason>` on `LastError` when some members were unresolvable, unreachable, answered with another UDN or rejected the SOAP; `GROUP_MASTER_UNREACHABLE: <name>` when the master can't be verified (nothing is sent) |
| Cross-LBS group lookup | `get_group` module-level helper in the Admin | Returns `{id, name, master, members}` by index or name |

## Discovery (LBS 22001)

| Function | Location | Notes |
| --- | --- | --- |
| Periodic SSDP scan | `_run_discovery` via `on_timer` | Tunable via `AutoDiscoverInterval` input (default 300 s, floor 60 s) |
| On-demand SSDP scan | `TriggerDiscovery` input or web UI "Scan now" button | Rising edge / POST `/api/players/discover` |
| Multi-target SSDP (2024+ firmware safe) | `_ssdp_scan` in `hsl3_22001_sonos_admin.py` | ZonePlayer + SpeakerGroup (`ssdp:all` only when they get no answer), filtered by `SERVER` / `USN`; plus a topology read per Sonos household for speakers in other VLANs |
| ARP-based MAC ↔ IP resolution | `_resolve_mac_for_ip`, `_resolve_ip_for_mac` | Reads `/proc/net/arp`. Used so a manually-added MAC keeps tracking the current DHCP IP. |
| Result list | `DiscoveredPlayers` output | Newline-separated `ip;uuid;model`. Raw scan — still lists Subs / satellites that are not added as players |
| Result count | `LastDiscoveryCount` output | |
| Registry merge | `scan_and_merge` | Matches records by UUID / MAC only (never by IP); refreshes IP / MAC / model / zone name (Sonos room name), never the custom `name`; skips hidden devices (Sub, surrounds, second speaker of a stereo pair, Boost / Bridge — read via `ZoneGroupTopology`); clears a stale record's IP when another speaker now holds it |
| Persistence across HS restart | Retentive stores (see below) | The first discovery after a restart merges on top of the restored registry instead of starting blank |

## UPnP event push (no polling)

| Function | Location | Notes |
| --- | --- | --- |
| Initial SUBSCRIBE | `_subscribe_or_renew` called from `_maintain_subscriptions` | First Tick after `on_init` issues subscriptions for AVTransport + RenderingControl |
| Auto-renew before timeout | Same | Renews when `(exp - now) < renew_threshold_s` (= max(30 s, `SubTimeout / 6`, PollInterval + 2·HttpTimeout + 10 s)); SubTimeout is raised to at least 2 × that tick + 60 s |
| Re-bootstrap on a failed renew (412 after player reboot, other ≥400, no answer) | Same | Discards SID, falls through to initial SUBSCRIBE. Subscriptions are also redone when a player becomes reachable again |
| NOTIFY listener | Shared class-level HTTP server, default port 8081 | `_ensure_listener_started`; falls back to 8082, 8083, then an OS-assigned port; only if all fail it disables event push and continues polling-only |
| NOTIFY routing by player | `_instances_by_host` registry keyed on the raw Host spec (typically a UUID) | DHCP renumbering doesn't break routing — the spec stays stable |
| Parse `LastChange` envelope | `parse_notify` | Doubly-XML-decoded; extracts state, play mode, volume, mute, title, artist, album, album-art, stream content, track URI |
| Group-membership derivation | `extract_group_master_uuid` | Reads `CurrentTrackURI`; `x-rincon:RINCON_xxx` = slave (UUID = master) |
| Status poll fallback | `_tick_work` runs every `PollInterval` seconds | Bridges over missed NOTIFYs and detects offline players. Also runs `GetTransportSettings` to refresh `ShuffleState` / `RepeatState`. |

## Persistence (retentive stores)

| Store | Holds | Survives HS restart |
| --- | --- | --- |
| Bank A `PersistedRegistry`, `PersistedPlayers`, `PersistedStations`; bank B `PersistedGroups`, `PersistedCloud`, `PersistedPlayerDefaults` (LBS 22001) | The registry - players (incl. per-player presets), global preset library (incl. DIDL-Lite metadata + type tag), group presets, Sonos Cloud credentials + tokens, Player Defaults, remote-access password hash + extra host names, what the uploaded sounds are (name, number, size, SHA-256) - packed (zlib, base64) in pieces of at most 9,000 bytes; the banks are written in turn (DESIGN-DECISIONS section 21) | yes |
| `PersistedSounds` (LBS 22001) | Emptied: held the sounds up to 1.1.24 (read once and moved into files) | - |
| Files `.snd-<id>` in `/var/tmp/.gira-sonos-admin`, `/tmp/.gira-sonos-admin`, `~/.gira-sonos-admin` (LBS 22001) | The bytes of each uploaded sound, a copy in each directory, checked against size and SHA-256 at start; a lost copy is made again from another, with none left the sound shows as missing (*Upload again*) | yes (restart and OS reboot; a firmware update not known) |
| `PersistedActivePreset` (LBS 22000) | Last ActiveStation index + name, republished at start-up | yes |
| `PersistedAlarm` (LBS 22000) | The speaker's volume, mute and source from before an alarm, until they are put back; empty otherwise | yes |

A store keeps only 10,000 bytes across a restart on a HomeServer, and a
changed store list empties a module's stores at the transfer: the store
lists never change, every value stays below 9,000 bytes. The layouts of
1.1.24 (one JSON `PersistedRegistry`, `PersistedSounds`) and before are
read once and written into the banks at the first start.

Writes go through `_persist()` after every mutation, marshalled into
node context via `run_in_context` so the HTTP-handler thread doesn't
trigger `Hsl3ContextError`. Malformed legacy stores are tolerated
(empty registries). When neither bank holds a complete save, nothing is
loaded and nothing overwritten: `LastError` shows `PERSIST_CORRUPT`
until the first change in the UI saves again.

## Error handling

| Function | Location | Notes |
| --- | --- | --- |
| `UNREACHABLE` mapping | `_soap` gets no answer within the total time limit (refused, timed out, cut off, too large) | Written to `LastError` |
| SOAP fault parsing | `extract_soap_fault_code` pulls `<errorCode>` | UPnP code written as `LastError` |
| Metadata rejection fallback | `_action_start_radio` retries on codes 714 / 716 / 402 / 501 / 800 | Cloud-bound presets skip the fallback (the music-service binding would be lost) |
| Worker-thread exceptions | `_run_safely` wraps every action | Logs + writes `LastError = EXCEPTION: …` |
| Listener thread crashes | `_NotifyHandler.do_NOTIFY` catches and returns 500 | Listener never dies on a malformed callback |
| Persistence serialisation errors | `_persist` `try` / `except (TypeError, ValueError)` | Logs and skips the persist for that cycle; never blocks the web UI |

## Web admin UI (LBS 22001)

The Admin module brings a runtime web UI into HSL3 without an external
process. Python's `http.server` runs on a daemon thread inside the HSL3
process, using the standard `http.server` / `threading` / `socket`
primitives.

| Function | API route | Implementation |
| --- | --- | --- |
| Listening port report | output `ListenPort` | `_start_server` binds preferred → range → ephemeral |
| Project info | `GET /api/info` | `api_info` |
| List players | `GET /api/players` | `api_list_players` |
| Add player by IP and/or MAC | `POST /api/players` | `api_add_player` |
| Edit a player's name / IP / MAC | `PATCH /api/players/{id}` | `api_update_player` |
| Remove a player | `DELETE /api/players/{id}` | `api_remove_player` |
| Trigger SSDP scan | `POST /api/players/discover` | `api_discover_now` |
| Browse a player's Favorites + AI: + SQ: | `GET /api/players/{id}/favorites` | `api_player_favorites` |
| Browse a player's saved playlists | `GET /api/players/{id}/playlists` | `api_player_playlists` |
| List global preset library | `GET /api/stations` | `api_list_stations` |
| Add / edit / remove a global preset | `POST` / `PATCH` / `DELETE /api/stations[/{id}]` | `api_add_station` / `api_update_station` / `api_remove_station` |
| List a player's per-player presets | `GET /api/players/{id}/presets` | `api_list_player_presets` |
| Upsert a per-player preset at a slot | `PUT /api/players/{id}/presets/{slot}` | `api_set_player_preset` (slot is 1..10) |
| Clear a per-player preset slot | `DELETE /api/players/{id}/presets/{slot}` | `api_remove_player_preset` |
| List group presets | `GET /api/groups` | `api_list_groups` |
| Add / edit / remove a group preset | `POST` / `PATCH` / `DELETE /api/groups[/{id}]` | `api_add_group` / `api_update_group` / `api_remove_group` |
| Get player defaults | `GET /api/player-defaults` | `api_get_player_defaults` |
| Set player defaults | `PUT /api/player-defaults` | `api_set_player_defaults`. Lower-bound clamping mirrors the Player module's. |
| List notification sounds | `GET /api/sounds` | `api_list_sounds` |
| Upload / rename / delete a sound | `POST` / `PATCH` / `DELETE /api/sounds[/{id}]` | `api_add_sound` / `api_update_sound` / `api_remove_sound`. Audio payload as base64 in the request body. |
| Public sound delivery | `GET` / `HEAD /sounds/{id}/{filename}` | Streams the raw bytes with the content-checked audio type so Sonos picks the right decoder; byte ranges supported. |
| Sonos Cloud credentials | `GET` / `PUT /api/cloud` | `api_get_cloud` / `api_set_cloud`. `clientSecret` never echoed back to UI. |
| OAuth authorize flow | `GET /oauth/start` | 302 to Sonos with the configured `client_id` + redirect URI |
| OAuth callback + token exchange | `GET /oauth/callback` | POSTs to the Sonos token endpoint, stores access + refresh tokens |
| HS start-page tile probe | `HEAD /sonos/` (or `/`) | Answers `501` with `Server: SonosAdmin/…` before the login gate, which makes the HS start page's built-in *Manage Sonos Favorites* tile appear; see [docs/HOMESERVER-TILE.md](HOMESERVER-TILE.md) |
| HS start-page tile link | Redirect listener on port 18080 | `302` to `https://<HS>/<base path>/` when a base path and password are set and E2 equals the listen port, else to the LAN page `http://<HS>:<port>/` |
| Standalone tile page for manual embedding | `GET /tile.html`, `/tile.fragment`, `/icon.svg` | Inline SVG icon + a link to the Admin URL |
| Remote-access login | `POST /login` / `POST /logout` | Password + session cookie for requests through the HS forwarding |
| Remote-access settings | `GET` / `PUT /api/remote-access` | Set / clear the password, extra host names; shows forwarding status |
| Cross-LBS host resolution | n/a (module-level) | `resolve_host(spec)`; LBS 22000 calls it via `sys.modules` lookup. Accepts IP / MAC / UUID / name. |

## What is intentionally NOT in HSL3 (and why)

- **Auth on the LAN web UI** — LAN access on port 8080 has no login
  (it only answers local host names, as a DNS-rebinding guard). Remote
  access goes through the HomeServer's own HTTPS forwarding (E1
  `WebBasePath`, E2 `HttpPort`) and needs the Admin password; it stays
  locked until one is set.
- **Server-Sent Events stream** — superseded by KNX outputs (the
  consumer the HomeServer is built for) and the Admin web UI's
  periodic polling.
- **Outbound webhook to a HS inbound URL** — not needed. The HSL3
  module *is* the HomeServer; it writes outputs directly.

If any of these becomes useful again, they can be added without
changing LBS 22000 / 22001 / 22002.
