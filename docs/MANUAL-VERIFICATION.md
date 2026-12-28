# Manual verification checklist

Run through this list against real Sonos hardware when commissioning
the HSL3 modules, after a Sonos firmware update, or after network
changes. The 398 unit tests under `tests/test_logic_modules.py` cover
the pure logic against a stubbed framework; this checklist is for
hardware-in-the-loop validation.

## Pre-flight

- [ ] HomeServer firmware ≥ 4.13 (HSL3 / Python 3.9 supported).
- [ ] All three `.hslz` archives (`22000_sonos_player`,
      `22001_sonos_admin`, `22002_sonos_sound`) imported into Experte via
      *Logikbausteine → Importieren*.
- [ ] One *Sonos Admin* block (LBS 22001) on the logic canvas, with
      E1 `WebBasePath` = `sonos` and E2 `HttpPort` = 8080.
- [ ] One *Sonos Player* block per Sonos speaker (LBS 22000).
- [ ] Optional: one *Sonos Sound Enhancement* block (LBS 22002) per
      speaker that needs the sound extras.
- [ ] Each Player block's `Host` input set to the player's UUID
      (`RINCON_xxx`, preferred), MAC, name, or IPv4. Copy the UUID
      from the Admin web UI by clicking the UUID on the player card.
- [ ] Project downloaded to the HomeServer.

## Admin web UI

- [ ] Open `http://<homeserver-ip>:8080/` (or the port reported on
      the Admin block's `ListenPort` output).
- [ ] **Players** section lists every discovered Sonos. Names match
      the Sonos app. UUIDs visible.
- [ ] *Scan now* triggers an SSDP scan; previously-missing players
      appear within 5–10 s.
- [ ] Manually add a player by IP or MAC; verify it shows in the
      list with `source: manual`.
- [ ] Work is not lost to a refresh: open *Edit* on a group preset
      and tick a member, or pick a master in *Add group preset*, then
      click *Scan now* — the editor and the form keep their state.
      Type into two empty per-player slots and *Add* the first: the
      second keeps its text.
- [ ] Change a preset's **#**, then type in another row's name: the
      table re-sorts only when you leave it, and both changes are
      saved.
- [ ] A double click on *Add preset* adds one preset. Deleting a
      global preset asks for confirmation.
- [ ] On a phone (or a 375 px wide window) every *×*, *Edit* and
      *Add* button in the tables can be reached by scrolling the table
      sideways. The settings sections (Player Defaults, Sonos Cloud,
      Remote access) show each label above its field at full width.
- [ ] The section links under the title jump to each section and stay
      at the top of the window while scrolling (desktop), also through
      `https://<HS>/sonos/`. Every field, drop-down and the file picker
      has the same grey frame and turns green when focused.
- [ ] The title (and the remote login page) shows the black SONOS
      wordmark in front of *Admin*, where the HS start page has
      the Gira logo, also through `https://<HS>/sonos/` before logging
      in. The start-page tile keeps its grey speaker icon.
- [ ] Each player card shows *Player block* / *Sound block* for the
      speakers your project's blocks name (by IP, MAC, name or UUID),
      *no block* for the rest; `no-block` in the filter lists those.
      Below the UUID each block is listed with its Host value as
      typed in Experte.
      Change a block's Host to a typo: within about a poll interval
      its speaker shows *no block* and Diagnostics lists the typo.
      Delete a block and transfer the project: its label goes after
      about three poll intervals (at once when the HS restarts the
      logic).

## Basic connectivity (per Player block)

- [ ] Open the Player block's debug page in Experte. `Notify port`
      shows a numeric value (default 8081). `disabled` means the
      listener couldn't bind — polling-only mode is active.
- [ ] Within ~70 s of download (first Tick at random 5–65 s),
      `Online` is 1 and `ZoneName` matches
      the Sonos app.
- [ ] `State` reports the player's current state (`Playing`, `Paused`,
      `Stopped`).

## Playback control — rising-edge inputs

Trigger the corresponding KNX address (or simulate the input in Experte):

- [ ] `Play` → playback starts. `IsPlaying` → 1.
- [ ] `Pause` → playback pauses. `IsPaused` → 1.
- [ ] `Stop` → playback stops. `IsStopped` → 1.
- [ ] `Next` / `Prev` → track advance (when current source supports
      it; check `NextAllowed` / `PrevAllowed` first).
- [ ] `MuteToggle` twice → mute inverts then restores.

## Playback control — value toggles

- [ ] Write 1 to `PlayPause` → playback starts. Write 0 → pause.
- [ ] Write 1 to `NextPrev` → next track. Write 0 → previous track.
- [ ] Write 1 to `PresetNextPrev` (with at least 2 presets in the
      Admin library) → next preset starts. Write 0 → previous preset.
      At the last preset, another 1 wraps to the first.

## Volume / Mute

- [ ] Write `15` to `SetVolume` → player at 15 %. `Volume` output reads 15.
- [ ] Trigger `VolUp` (with `VolStep = 5`) → player at 20.
- [ ] Trigger `VolDown` → player at 15.
- [ ] Write 1 to `VolUpDown` → volume rises by `VolStep`. Write 0 →
      volume falls by `VolStep` (DPT 1.007 Step; a DPT 1.008 Up/Down
      object sends 0 for up and must be inverted).
- [ ] Write `150` to `SetVolume` → clamped to 100 (output reads 100).
- [ ] Write 1 to `SetMute` → muted, `Mute` output reads 1.

## Play mode (shuffle / repeat)

- [ ] Write 1 to `SetShuffle` → `ShuffleState` output → 1, Sonos app
      shows shuffle on.
- [ ] Write 1 to `SetRepeat` → `RepeatState` output → 1.
- [ ] Toggle shuffle/repeat from the Sonos app on a phone — the
      respective `*State` outputs update within ~1 s (NOTIFY-driven).

## Presets (global library + per-player slots)

- [ ] Add at least 3 **global** presets in the Admin web UI's "Global
      presets" section: a direct radio stream (paste URL), a Sonos
      Favorite via the *Favorites* button on a player card, and a
      saved playlist via *Playlists*. These occupy indices 11+.
- [ ] Write `11` to `StartRadio` → the global preset shown as `#11`
      in the Admin UI starts within ~3 s. `State` → `Playing`, `Title`
      populates, `ActiveStation` reads 11, `ActiveStationName`
      matches the preset's display name.
- [ ] Write a non-existent index (e.g. `99`) → `LastError` reads
      `PRESET_NOT_FOUND: 99`. No crash, no playback change.
- [ ] Test a playlist preset → the queue-and-play path runs
      (`RemoveAllTracksFromQueue` + `AddURIToQueue` + transport switch
      + `Play`). Playback should start the playlist.
- [ ] Trigger a slow preset (a group-join preset, or a playlist whose
      queue-and-play takes a couple of seconds). The
      `ActiveStationName` output should immediately show
      `Loading: <name>` and then drop the prefix once the player
      switches to the new source.
- [ ] Fast-press `PresetNextPrev` (e.g. 1 / 0 / 1 / 0 within a
      second) while a slow Join preset is mid-dispatch. The player
      should land on the FINAL preset selected, not on an
      intermediate one. `ActiveStationName` matches the final
      preset's name; no leftover `Loading:` prefix. Verifies the
      preset-dispatch generation / version-bail behaviour.

## Per-player presets

- [ ] On a player card in the Admin UI, open *Per-player presets
      (slots 1–10)*. Configure slot 1 (a radio stream) and slot 4 (a
      Spotify / Apple Music playlist). Leave 2, 3, 5..10 empty.
- [ ] Write `1` to `StartRadio` → the slot-1 preset starts.
      `ActiveStation` reads 1, `ActiveStationName` matches slot 1's
      name. Verifies a per-player slot wins over the same index in
      the global library (which now starts at 11).
- [ ] Write `4` to `StartRadio` → slot 4 starts.
- [ ] Write `2` to `StartRadio` (an empty slot) → `LastError =
      PRESET_NOT_FOUND: 2`. The Player must NOT silently fall
      through to a global preset for an empty per-player slot.
- [ ] On a SECOND Player block (different `Host`), configure slot 1
      with a different preset. Write `1` to `StartRadio` on each
      block in turn — each plays its own slot-1 preset. Verifies
      per-player isolation.
- [ ] `PresetNextPrev`: with slot 1 + slot 4 + globals 11/12 present,
      a forward cycle from index 0 should hit 1 → 4 → 11 → 12 → 1.
      Empty slots 2/3/5..10 must be skipped.
- [ ] Backward `PresetNextPrev` (write 0) from index 1 wraps to the
      last configured index (e.g. 12). From index 4 it steps to 1
      (skipping 3, 2).
- [ ] Configure the same preset NAME on a per-player slot and on the
      global library. `StartRadioName = "<name>"` must trigger the
      per-player slot (verifies the name-resolution precedence).
- [ ] Restart the HomeServer. The per-player slots are still
      configured under each player card (persisted via
      `PersistedRegistry`).

## Track-metadata refresh

- [ ] Start a Spotify track on a player (Artist + Album metadata are
      populated). Then switch to a radio stream (e.g. via a different
      preset). Within one Tick, the `Artist` and `Album` outputs
      should clear — radio streams have no `<dc:creator>`/`<upnp:album>`
      tags so the previous Spotify metadata must not leak.
- [ ] The `Title` output for the radio stream becomes the
      `streamContent` value (the now-playing label from the stream).
- [ ] At the moment of switching to a radio preset, the
      `streamContent` may not have arrived yet — Sonos sometimes
      leaks the raw stream URL into `dc:title` / `streamContent`
      for a few seconds. The Title output should NOT show a URL;
      it should fall back to the active preset name (e.g. "BBC
      Radio 1"). Once ICY metadata arrives the Title updates to
      the real now-playing label.

## Group presets

- [ ] In the Admin web UI's *Group presets* section, define a group:
      pick a master + at least one member.
- [ ] On any Player block (master or member), write the group's index
      to `GroupPreset` → audio plays on all group members within ~3 s
      with the master as coordinator. `IsCoordinator` is 1 on the
      master and 0 on the slaves; `GroupInfo` on the slaves shows
      the master's Zone Name.
- [ ] Write 1 to `Ungroup` on a slave → slave drops out of the group.
      The master keeps playing.
- [ ] Form a group with an unknown player id (edit the Admin record
      out-of-band, then trigger the preset) → `LastError = GROUP_PARTIAL: <member-id> (no IP)`.
- [ ] Unplug one member, then trigger the group preset → the other
      members join; `LastError = GROUP_PARTIAL: <name> (not reachable)`.
      With the master unplugged nothing is sent and
      `LastError = GROUP_MASTER_UNREACHABLE: <name>`.
- [ ] Trigger a group preset whose master is currently a member of
      another group → the master leaves that group first (keeps
      playing) and the members join it.
- [ ] While a player is a group member, press Pause / Next / Shuffle
      on its block → the command goes to the coordinator and the whole
      group pauses / skips (as in the Sonos app), no `LastError`.

## HomeServer start page tile

- [ ] With E1 = `sonos` and the Admin listening on the E2 port (no
      PORT MISMATCH on its debug page), open `https://<HS>/` → under *Configurations*
      the tile *Manage Sonos Favorites* appears (debug page: *HS start
      page tile* = `port 18080`).
- [ ] Click it → `http://<HS>:18080/playlist.html` redirects to
      `https://<HS>/sonos/` (login page) when a remote-access password
      is set; without a password to the Admin UI on its own port.
- [ ] After updating from an older version: log in via
      `https://<HS>/sonos/`, reload, open a second tab — the session
      holds (the cookie path is now `/sonos/` when the HS keeps the
      prefix). Then *Log out* → the login page comes back.
- [ ] Type a wrong password 3× via the HS, then look at *Remote access*
      on the LAN page: "3 failed login(s) in the last 15 min". The
      debug page's last forwarded request shows whether the HS sends
      `X-Forwarded-For` (without it every remote client counts as one).
- [ ] `http://<HS>:8080//example.com/` gives "no such route" or the
      login page, never the admin page.

## Discovery, sounds and persistence

- [ ] A Sonos Sub, surround speakers or a Boost/Bridge are not added
      as players by a discovery scan; an existing record for such a
      device shows "not playable on its own".
- [ ] Upload a non-audio file (e.g. a .txt renamed to .mp3) under
      Sounds → refused. A real MP3/WAV is accepted and its type comes
      from the content, not the file name.
- [ ] `curl -I http://<HS>:8080/sounds/<id>/<file>` → 200 with
      `Accept-Ranges: bytes`; `curl -r 0-99 …` → 206 with 100 bytes.
- [ ] Reboot the HomeServer without changing anything → all players,
      presets, group presets and sounds are still there (the first save
      after a reboot does not rewrite unchanged stores).
- [ ] Corrupt envelope (only reproducible with a hand-edited store):
      the Admin page shows a red banner and LastError
      `PERSIST_CORRUPT` until a change is made in the UI. A scan error
      in between does not hide it.
- [ ] Two Sonos Admin blocks in one project (test project only): after
      two discovery ticks `LastError = DUPLICATE_ADMIN` and the page
      shows a banner. Remove one; after a project upload the warning
      does not come back.
- [ ] Delete the Admin block, upload the project and open the page
      that is still served: after 3 × AutoDiscoverInterval (at least
      15 min) it shows "The Sonos Admin block is not running" and a
      change is refused (503) instead of silently lost.

## Player tunables (Admin-managed)

- [ ] In the Admin web UI's *Player Defaults* section, change
      `Status poll interval` to e.g. 30 s. Within ~60 s every Player
      block honours the new poll cadence (visible on the debug page's
      "Status polls" counter, which now increments roughly every
      30 s).
- [ ] Expand *Advanced overrides* on a single player card. Set
      `Status poll (s)` = 10. That speaker's Player block now polls
      every 10 s while the rest stay at the project default.
- [ ] Clear the override (empty input). The player reverts to the
      project default within one on_calc cycle.

## Marquee (long text scrolling)

- [ ] In the Admin web UI's *Player Defaults*, set `Max text length`
      to 15. Save. Within ~60 s, every Player block now scrolls any
      long Title / Artist / Album / GroupInfo / ActiveStationName /
      ZoneName / LastError value through a 15-character window at
      1 char/second.
- [ ] Play a track whose title is short (e.g. "Yesterday"). The
      `Title` output stays static — no scrolling needed.
- [ ] Play a track with a long title (e.g. "Bohemian Rhapsody
      Remastered 2011"). Watch the `Title` output: it should shift
      one character every second, looping with a three-space gap
      between repetitions.
- [ ] Trigger a different preset. The scroll position resets to 0
      so the new title is shown from its first character.
- [ ] On a single player card open *Advanced overrides* and set
      `Max text length` = 30. That player now scrolls only texts
      longer than 30 chars; the rest of the system stays at 15.
- [ ] Set that player's override to `0` while the project default
      is 15: that player stops scrolling, the others keep scrolling.
- [ ] Clear the override (empty input). The player reverts to the
      project default.
- [ ] Set the project default to 0. Marquee disables; all text
      outputs emit at their full length.

## Sound Enhancement companion (LBS 22002)

Optional per-player block. Skip this section if you didn't drop an
LBS 22002 onto the canvas.

- [ ] On a Player block's matching LBS 22002, `Online` is 1 within
      ~70 s of download. Same Host value as the LBS 22000 — UUID
      preferred.
- [ ] Write -5 to `SetBass`. Bass output reads -5 within one Tick.
      The Sonos app's EQ panel shows -5 too.
- [ ] Write 11 to `SetBass`. The block clamps to 10 and dispatches
      that. `Bass` output reads 10.
- [ ] Write 1 to `SetTreble`, 1 to `SetLoudness`, 1 to `SetCrossfade`.
      Each output mirrors. Sonos app reflects the changes.
- [ ] On a non-soundbar speaker (Move / One / Five / Connect:Amp):
      write 1 to `SetNightMode`. `LastError` reads
      `NIGHTMODE_UNSUPPORTED`. `NightMode` output stays at 0.
- [ ] On a Beam / Arc / Playbar: write 1 to `SetNightMode` /
      `SetDialogMode`. Outputs mirror.
- [ ] Write 5 to `SetSleepTimer` (5 min). `SleepTimerRemaining`
      output starts ~300 and counts down on each Tick.
- [ ] Write 0 to `SetSleepTimer`. `SleepTimerRemaining` drops to 0.
- [ ] Write 1 to `SetLED`. The status LED on the speaker lights up.
      `LED` output reads 1. Write 0 → LED off, output reads 0.
- [ ] On a Move/Roam: `BatteryPercent` reads the current level (0-100)
      within ~60 s, `BatteryCharging` flips to 1 when plugged in.
      On a mains-only speaker: both stay at 0.
- [ ] On a soundbar (Beam/Arc/Playbar): write 1 to `SetTVMode`.
      The TV input engages; `TVMode` output → 1 within one Tick.
      Trigger a music preset on LBS 22000 to return to music.
- [ ] On a non-soundbar: write 1 to `SetTVMode` → `LastError` reads
      `NO_HT_STREAM`. No URI change.
- [ ] On a soundbar with surround pair: write 1 to `SetSurroundEnable`,
      then a value to `SetSurroundLevel` (-15..15). Both outputs mirror.
- [ ] On a player with paired Sub: write 1 to `SetSubEnable` and
      a value to `SetSubGain`. Outputs mirror.
- [ ] On the **group coordinator** speaker: write 50 to
      `SetGroupVolume`. The whole group's volume scales to ~50 %
      proportionally. `GroupVolume` output reads 50.
- [ ] On a **slave** speaker in a group: write 50 to `SetGroupVolume`
      → `LastError` reads `GROUP_NOT_COORDINATOR`. No volume change.
- [ ] On a player with a Trueplay calibration: write 0 to `SetTrueplay`
      → calibration is no longer applied, `Trueplay` output reads 0
      and `TrueplayAvailable` stays at 1 (the profile still exists).
      Write 1 → calibration re-applied, `Trueplay` reads 1.

## Sounds / announcements

- [ ] Upload a short audio clip (e.g. doorbell.wav, 1–3 s) via the
      Admin UI's *Sounds* section. The Sounds table shows it with
      index 1.
- [ ] Start playing some music on a player. Write 1 to `PlaySound`
      → on Sonos S2 hardware, the music ducks, the clip plays, the
      music resumes automatically. No interruption of the source.
- [ ] On S1 hardware (no AudioClip service): the snapshot/restore
      fallback fires — the music briefly stops, the clip plays, the
      music resumes from where it was paused. Slightly less smooth
      than S2.
- [ ] Write an out-of-range PlaySound index → `LastError =
      SOUND_NOT_FOUND: <n>`. No SOAP traffic.

## Status (NOTIFY-driven)

- [ ] With playback running, change the volume on the player itself
      (or via the Sonos app). Within ~1 s the `Volume` output reflects
      the new value.
- [ ] Pause from the Sonos app. Within ~1 s `IsPlaying` → 0 and
      `IsPaused` → 1.
- [ ] Change tracks externally; `Title` / `Artist` / `Album` /
      `AlbumArtURI` update.

## Transport-actions feedback

- [ ] During radio playback: `PlayAllowed` = 1, `StopAllowed` = 1,
      everything else = 0. Confirms Sonos doesn't support pause/seek
      on the stream.
- [ ] During queue / playlist playback: every `*Allowed` = 1.
- [ ] After power-off of the speaker: all `*Allowed` flags drop to 0
      within one Tick (`Online` also drops to 0).

## Status (poll fallback)

- [ ] Block the listener port temporarily (firewall the HomeServer:
      8081). `Subscribed` should drop to 0. The state outputs still
      update every status-poll interval (Admin → *Player Defaults*,
      default 60 s) via the Tick poll. This
      proves the graceful-degradation path.

## Resilience

- [ ] Power off the Sonos player. Within one PollInterval (default
      60 s) `Online` drops to 0. `LastError` stays empty until a
      command is sent; that command then sets `UNREACHABLE`. No crash.
- [ ] Power the player back on. Within ~60 s `Online` returns to 1,
      `Subscribed` returns to 1.
      The block subscribes afresh on the first successful poll after
      the outage (a rebooted speaker forgets its subscriptions), so
      `Notifies received` starts counting again right away instead of
      after the next renewal (~25 min).
- [ ] Reboot the HomeServer. After firmware comes up, the Admin
      restores the registries from retentive stores (players, presets,
      group presets, sounds, cloud creds, defaults). The Player block
      re-bootstraps and outputs populate within one Tick.
- [ ] DHCP renumber: change a player's IP (or wait for a lease
      renewal). `Host` set to a UUID/MAC keeps working — the registry
      re-resolves on every Tick.
- [ ] IP-swap safety: with two players A and B on DHCP, force a
      renumber where B takes A's old IP (reserve A's new lease in
      the router, unplug A, wait, plug A back in). Within one SSDP
      cycle both Player blocks still control their own speaker — A's
      block follows A to its new IP, B's block stays with B at its
      new IP. If the mismatch catches mid-cycle, the affected
      Player's `Last error` reads `HOST_IDENTITY_MISMATCH` and
      `Online` drops to 0 for one Tick, then recovers once the Admin
      registry's next scan completes. `Host` set to a UUID gives the
      cleanest recovery.
      The Sound Enhancement block (LBS 22002) runs the same UDN check
      before every command, so EQ / Night Mode never lands in the
      wrong room either.
- [ ] Command order: drag a volume slider quickly from 20 to 60. The
      speaker ends at exactly 60 (commands run in order on one worker
      per block; pending slider values collapse to the newest). Press
      VolUp 5× quickly: the volume rises by exactly 5 × VolStep.
- [ ] Feedback loop with pending commands: wire `Volume` and
      `SetVolume` to the same group address and move the slider
      0 → 40 → 0 quickly. The speaker ends at 0 and the slider stays
      at 0 (the second 0 is sent although the speaker still reported 0
      when it arrived). Same for Mute on → off, and on the Sound block
      for Bass and the on/off switches.
- [ ] Doorbell on an S1 speaker while radio plays: the radio comes
      back after the clip (the saved stream URI is restored
      unchanged).
- [ ] 3 × `PresetNextPrev` = 1 quickly: the player moves three
      presets on, not one.
- [ ] Change the poll interval in the Admin UI (Player Defaults):
      blocks pick it up on their next Tick, without an input telegram.
      The same applies when the Admin block starts after the Player /
      Sound blocks.
- [ ] Rename or remove a player in the Admin so a Player/Sound block's
      `Host` no longer resolves: within two Ticks `Online` drops to 0
      and `LastError` reads `NO_HOST_CONFIGURED` (it used to keep
      polling the last IP and show whatever stands there now). Rename
      it back: the block resumes on the next Tick.
- [ ] Admin start with port 8080 still taken: the UI binds 8090,
      8091, 8092 or else a free OS port (`ListenPort` shows which),
      the debug page shows `PORT MISMATCH`, and the registry is still
      loaded (Player blocks keep resolving names). Once 8080 is free
      the Admin moves back to it on its own (checked every discovery
      tick). `PORT_BIND_FAILED` only appears when no port at all can
      be bound. Nothing in the saved registry is lost.
- [ ] Remove a player in the Admin that is master of a group preset:
      the first member becomes master; a group with no members left
      is removed.
- [ ] Unplug a speaker and keep pressing its buttons: the debug page
      shows `Commands dropped` rising once more than 20 commands are
      waiting, and `Ticks skipped` if a poll is still hanging when the
      next one is due — the block never stacks up threads. Plug it back
      in: presses older than 30 s are not carried out afterwards.
- [ ] Press `Resubscribe` five times, then change the volume in the
      Sonos app a few times: on the Player's debug page
      `Notifies ignored (old SID)` stays where it was (the old
      subscriptions were cancelled on the speaker; each press used to
      leave one more pair sending events until it expired).
- [ ] Restart a speaker (power cycle, ~1 min) while its Player block
      keeps running, then change its volume in the Sonos app: within
      about one PollInterval `Notifies received` counts again (the poll
      saw a change no event reported and renewed the subscription).
- [ ] Press `PlaySound` 20 times quickly: one clip plays (the newest
      request), and on an S1 speaker the radio comes back afterwards.

## Firmware compatibility

If your player is on a newer Sonos firmware:

- [ ] After a successful preset start, `LastError` is empty. The
      metadata-fallback ladder (direct-stream presets) is silent: a
      rejected first attempt (`714` / `716` / `800`) is not shown.
      `RADIO_START_FAILED` appears only when both attempts fail —
      log that for the project notes.
- [ ] Confirm a NOTIFY arrives at least once (the debug page's
      `Notifies received` counter increments above zero).
- [ ] If using `PlaySound`: confirm the native AudioClip path is in
      effect (S2). On S2 there's no audible gap when the clip plays;
      on S1 the music pauses briefly. Log which path your hardware
      takes.

## Multi-player

If running multiple LBS 22000 instances:

- [ ] All instances reach `Online = 1`.
- [ ] Only one NOTIFY listener thread is started (the first
      instance's `Notify port` shows the bound port; subsequent
      instances' debug pages show the same port).
- [ ] State changes on player A do not influence player B's outputs.

## Large sites

Schools, offices, 100+ speakers, several VLANs (background in
DESIGN-DECISIONS section 15).

Network, before commissioning:

- [ ] DHCP reservations for every speaker (not required — the
      registry follows address changes — but it keeps addresses
      predictable for firewall rules and troubleshooting).
- [ ] Speakers in a segment that pupils / guests cannot reach: Sonos
      port 1400 has no authentication.
- [ ] HomeServer → speakers: TCP 1400 allowed.
- [ ] Speakers → HomeServer: TCP 8081 (NOTIFY, see *Notify port* on a
      Player debug page) and TCP 8080 (sounds, see ListenPort A1)
      allowed from every speaker VLAN.
- [ ] Multicast (SSDP, UDP 1900) only needs to work in the
      HomeServer's own subnet.

Checks:

- [ ] Speakers in another VLAN: add one of them by IP in the Admin
      UI, press *Scan now*: the other speakers of that household appear
      (source `ssdp`).
- [ ] Change the address of a speaker in another VLAN (new DHCP
      lease), press *Scan now*: its card shows the new IP; a Player
      block addressed by its UUID / name keeps working.
- [ ] Two Sonos households: the Subs / satellites of both are marked
      "not playable on its own".
- [ ] Player debug pages after a HomeServer restart: the *Status
      polls* counters do not all start in the same second.
- [ ] School bell to all speakers at once: every speaker plays the
      clip (none silent because the sound download was refused).
- [ ] The filter box above the player cards finds a room by name, IP
      or model.

## Evacuation alarm

Background in DESIGN-DECISIONS section 20. Upload
`sounds/slow-whoop-nen2575.mp3` under *Sounds*, choose it in the
*Alarm* section, wire one alarm GA to the `Alarm` input of every Player
block. Test with the alarm GA only (not with the real fire alarm
interface) and tell the people in the building first.

- [ ] Music playing in some rooms, two rooms grouped, one room muted,
      one at volume 5: alarm GA = 1. Within a few seconds every room
      plays the slow whoop at the alarm volume, the grouped rooms each
      on their own, the muted one unmuted. `AlarmActive` = 1 in every
      room.
- [ ] The whoop keeps going after the file's 32 s (a gap of a few
      seconds at most).
- [ ] During the alarm: pause in the Sonos app, turn a room down,
      group two rooms, press Play / Next on a speaker, send a preset
      by KNX. Within a few seconds the alarm is back as it was; the
      KNX command is counted as *Commands ignored (alarm)*.
- [ ] Volume limit set in the Sonos app for one room: that room
      sounds at the limit, LastError stays empty, `AlarmActive` = 1.
- [ ] Pull the power of one speaker during the alarm: its
      `AlarmActive` goes to 0; power back: it sounds again within
      about a minute (boot time) and `AlarmActive` = 1.
- [ ] Alarm GA = 0: the sound stops everywhere, volume and mute are
      as before, nothing plays. Play in the Sonos app plays the old
      radio / playlist, not the whoop. The grouped rooms stay apart.
- [ ] Restart the HomeServer with the alarm GA at 1 (GA read at
      start or retentive): the whoop starts again right after the
      start. Set it to 0: volume and mute go back to the values from
      before the alarm.
- [ ] Alarm section set to *None*: alarm GA = 1 stops and mutes every
      room; LastError `ALARM_NO_SOUND`. GA = 0: mute back as before.
- [ ] Speakers in a VLAN that cannot reach TCP 8080 on the HomeServer:
      LastError `ALARM_SOUND_NOT_PLAYING` within about 15 s.
- [ ] Spoken message (`slow-whoop-nen2575-spoken-nl.mp3` as alarm
      sound): understood in the largest hall, a stairwell and a
      corridor with people in it; alarm volume raised until it is (the
      whoop in this file is quieter than in the whoop-only file).
- [ ] Drill sound and test sound chosen, `AlarmTest` = 1: gong and
      test message everywhere, no whoop. Then `Alarm` = 1 as well: the
      alarm sound within a second or two. `Alarm` = 0: back to the test
      message. `AlarmTest` = 0: volume and mute as before the test,
      silent (an alarm came in between).
- [ ] Music playing (a playlist half-way a track, a radio station, two
      rooms grouped), `AlarmTest` = 1, then 0 with no alarm or drill in
      between: within a second or two the playlist goes on at the same
      track and about the same position, the radio plays, the group is
      back, at the old volume (never a moment at the alarm volume). A
      room that was paused stays paused.
- [ ] `AlarmDrill` = 1 with no drill sound chosen: the alarm sound.
- [ ] Music playing (a playlist half-way, a radio station, a group),
      `Alarm` = 1, then 0: silent. `AlarmResume` = 1 on the shared GA:
      the playlist at the same track and position, the radio, the group
      back, at the volume the rooms have now. Then *After an alarm or
      drill* set to play on: the same happens by itself when `Alarm`
      goes back to 0.
- [ ] Every speaker model in the building plays the MP3 alarm sounds
      (64 kbit/s mono, 44.1 kHz), and the loop has no extra gap.
- [ ] After the update to Admin 1.1.25: the debug page shows *Saved
      state* "save 1 in bank B" (the layout before was read and written
      into the banks once); players, presets and alarm settings are all
      there. Restart the HomeServer from Expert: still all there, and
      *Saved state* names the same save.
- [ ] Sounds uploaded, HomeServer restarted from Expert: every sound is
      still in the list and plays. Note the debug page's *Sound files at
      start* (copies found in `/var/tmp`, `/tmp`, home): it shows which
      place lasts. After a firmware update: the sounds are there, or the
      list says *file lost* and LastError `SOUNDS_MISSING`; *Upload
      again* on the row fills it in with its number.
- [ ] With the alarm sound's file lost (or chosen and then the file
      removed by hand on a test system): `Alarm` = 1 plays the built-in
      slow whoop everywhere, Player LastError `ALARM_SOUND_NOT_FOUND`.
- [ ] Uploading the seven sounds one after the other: Player blocks keep
      answering (a volume change from KNX arrives within a second) and
      the Admin shows every Player block; *Sounds* shows "Library: 1.52 MB
      of 3.00 MB".
- [ ] Dutch then English (`...-nl-en.mp3`): both languages understood
      in the same places; the English starts about a second after the
      Dutch ends, and the whoop comes back after the English.

## Sonos Cloud (optional)

- [ ] In the Admin UI's *Sonos Cloud* section, paste a developer
      `client_id` + `client_secret` + your HomeServer's reachable
      redirect base URL.
- [ ] Click *Authorize with Sonos* → browser redirects to Sonos →
      successful login → callback completes → `CloudAuthorized`
      output goes to 1.
- [ ] Reboot the HomeServer; `CloudAuthorized` remains 1 (token
      survives via the retentive store).
