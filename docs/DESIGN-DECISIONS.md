# Design decisions

The trade-offs and rationale behind the HSL3 modules. Useful when a
future maintainer is tempted to "simplify" something and the load-bearing
reasoning isn't obvious from the code alone.

## 1. Local UPnP/SOAP, not the Sonos Cloud Control API

The Sonos Cloud Control API requires:

- An OAuth 2.0 flow with a developer-registered application.
- Token storage + refresh logic.
- Cloud reachability from the HomeServer.
- Compliance with Sonos's developer terms.

The local SOAP API on port 1400 is the same surface every successful
third-party integration uses (Home Assistant, node-sonos, SoCo …). No
rate limits, no cloud dependency, no developer registration. It is
the right primitive for a HomeServer install.

## 2. One LogicModule instance per player, not one global manager

HSL3 instantiates one `LogicModule` per node placed on the canvas.
Building a single-node manager that internally tracks every player
would have meant:

- Re-implementing instance dispatch in our own code (which player did
  this trigger fire on?).
- Losing the Experte's "click a node, see its state" debug
  affordance.
- Confusing wiring: one set of inputs would have to demultiplex by
  player name.

One node per player makes the Experte wiring obvious and gives each
player its own debug section.

## 3. Shared NOTIFY HTTP listener via class-level state

All player instances share **one** HTTP listener thread bound on port
8081. The first instance to call `_ensure_listener_started` binds the
port; subsequent instances reuse the same thread. Each instance
registers itself in the `_instances_by_host` class-level registry so
the listener can route incoming NOTIFY POSTs to the right player.

Alternative considered: one listener per player. Rejected because
every Sonos player accepts only one CALLBACK URL per subscription, but
we need two services (AVTransport + RenderingControl). Multiplying
ports for N players × 2 services becomes a firewall nightmare quickly.
A single port that demultiplexes by URL path is simpler and matches
how `node-sonos-http-api` does it.

## 4. Metadata-free DIDL-Lite, with a fallback ladder

For direct-stream presets (no captured metadata) the
`SetAVTransportURI` envelope this module sends has an **empty**
`<CurrentURIMetaData>` element; presets imported from Sonos Favorites
send their captured DIDL-Lite unchanged (and skip the fallback below,
which would lose the music-service binding). Older Sonos firmware
accepted a rich DIDL-Lite item with a SMAPI cloud-service binding (the
`SA_RINCON65031_` TuneIn handoff used by some third-party
integrations). Sonos firmware from 2024 onwards has tightened SMAPI
gating; the rich form is increasingly unreliable.

If even the empty form is rejected (UPnP error codes 714 / 716 / 402 /
501 / 800), `_action_start_radio` retries once with the raw URI (no
`x-rincon-mp3radio` rewrite). This two-step ladder has been observed
to recover on every Sonos firmware tested so far including the 2024 wave.

## 5. `x-rincon-mp3radio://` URI scheme rewriting

`http://` and `https://` URIs are rewritten to `x-rincon-mp3radio://` before
being sent in `SetAVTransportURI`. This tells the Sonos player to treat
the stream as a continuous radio broadcast (no end-of-file, no auto-next,
correct `streamContent` ICY metadata handling).

It is a property of the player, not a Sonos cloud service, so it
remains stable across firmware generations. The fallback ladder
includes the raw URI to cover any future case where the rewritten
form is rejected.

## 6. Threading + `run_in_context`

`set_output` / `set_timer` / `set_store` must only be called in node
context (SDK rule). On_calc and on_timer run **in** node context, but
HTTP work would block all HSL3 nodes that share the context if done
inline. So:

- Worker threads handle every HTTP request (SOAP, and SUBSCRIBE /
  UNSUBSCRIBE for events), each with a total time limit (section 17).
- Output writes are marshalled back via
  `self.fw.run_in_context(callback, params)` — the SDK guarantees the
  callback runs in node context.
- `_run_safely` wraps every worker function in a try/except that logs
  the exception and writes `LastError`.

This is the pattern shown in the GiraHSL skill's `examples.md` for
HTTP-poller modules. It is the only safe way to do network I/O in
HSL3.

## 7. Volatile state in instance attributes; retentive stores only for what truly persists

The three modules split state differently:

- **Player (LBS 22000)** keeps subscription SIDs, last-known
  outputs, edge-detection history, and the snapshot taken before a
  sound clip plays in **instance attributes** (`self._sid_av`,
  `self._last_state`, `self._active_station`, …). These survive
  between block runs (the LogicModule is instantiated once and
  reused) but reset when the Experte downloads the project. The
  Player keeps only one small retentive store,
  `PersistedActivePreset` (last ActiveStation index + name, so the
  visualisation still shows it after a reboot). Everything else worth
  persisting lives in the Admin.

- **Admin (LBS 22001)** writes players (incl. per-player presets),
  the global preset library (incl. DIDL-Lite metadata for
  cloud-service favorites), group presets, cloud credentials + tokens,
  project-wide Player Defaults, the remote-access settings and what
  the uploaded sounds are as **one** registry, packed into two banks
  of stores (section 21); the sounds' bytes are files. On `on_init`
  the stores reload; every mutation writes back via `_persist`
  (marshalled into node context so HTTP-thread mutations don't trip
  `Hsl3ContextError`).

- **Sound Enhancement (LBS 22002)** keeps everything in instance
  attributes; it has no retentive stores.

Subscription SIDs deliberately are NOT stored — they re-bootstrap
within one Tick of any restart, and a stale SID after a player
reboot would fail HTTP 412 anyway.

## 8. Status polling alongside event push

Even though UPnP events deliver state changes in ~1 s, the `Tick`
timer also issues a SOAP status poll. Reasons:

- Recovery if NOTIFYs were lost (network glitch, listener restart).
- Heartbeat: a player that doesn't respond to the poll is marked
  `Online = 0`, which the bridge could not detect from absence of
  NOTIFYs alone.
- Initial population: between block start and the first NOTIFY there
  may be a gap; the poll fills outputs immediately.

The cost is low (6 SOAP calls — plus a device-description fetch when
no Admin supplies the zone name — every `PollInterval` per player) and
the operational gain is substantial.

## 9. Admin-managed preset library, not per-player URI inputs

An earlier revision shipped eight `StationNUri` inputs per Player
block. It worked but had three sharp edges:

- **Eight is arbitrary**. Real installations have ~3 presets for the
  bathroom radio, ~15 for the living room, none in the bedroom. A
  fixed slot count is the wrong shape.
- **Editing presets meant editing the project**. A new radio URL
  required opening Experte, finding every player block that should
  expose it, and re-downloading.
- **Cloud-service URIs (TuneIn / Spotify / Apple Music) don't survive
  a bare URI**. They need DIDL-Lite metadata with the music-service
  binding (`<desc id="cdudn">SA_RINCON…</desc>`) — there's no way to
  paste that into an Experte string input.

The Admin module's preset library solves all three: one centralised
list across every Player block, edited via the web UI without
re-downloading the project, with the full DIDL-Lite metadata
captured when the integrator imports a Sonos Favorite. LBS 22000's
`StartRadio` / `StartRadioName` look it up via `sys.modules` —
zero coupling, optional dependency (the Player works standalone but
without preset capability).

For radio-stream presets the metadata-fallback ladder still applies
(`x-rincon-mp3radio://` rewrite + retry on UPnP error codes 714 /
716 / 402 / 501 / 800), so the preset library doesn't lose
direct-stream robustness.

## 10. Group presets — pre-define, don't ad-hoc

Sonos exposes zone-group joining via
`SetAVTransportURI(x-rincon:<master-uuid>)`. Modelling that as live
inputs on every Player block (master-uuid + join/leave) would have
required mirroring `ZoneGroupTopology` and a join/leave control
surface KNX doesn't naturally express.

Instead, the Admin holds named group presets (master + members,
typed and validated against the player registry). LBS 22000's
`GroupPreset` / `GroupPresetName` triggers the dispatch; `Ungroup`
breaks this player out via `BecomeCoordinatorOfStandaloneGroup`.
This puts the multi-room control surface in the same place as the
multi-room *definition*, and a "kitchen + bathroom" group becomes
a single KNX address — not a multi-block scene logic.

Registry addresses can be stale after a DHCP swap, so the dispatch
verifies the master and every member by its `<UDN>` before sending
anything — a wrong room is never pulled into the group. The checks
run in parallel, so a five-room group costs about one round trip, not
five. A master that
is itself a member of another group is made standalone first.
Failures surface as `GROUP_PARTIAL: <name (reason)>, …` or
`GROUP_MASTER_UNREACHABLE: <name>` (then nothing is sent). Once
grouped, transport and play-mode commands (Play / Pause / Stop / Next
/ Previous, shuffle / repeat) on a member are sent to the coordinator,
as in the Sonos app; volume and mute stay on the member.

Member status surfaces back via the `IsCoordinator` + `GroupInfo`
outputs (derived from `CurrentTrackURI` starting with `x-rincon:`),
so visualisations can show "Living Room: following Kitchen" without
the LBS needing a separate ZoneGroupTopology subscription.

## 11. Notification announcements via Sonos's native AudioClip

For doorbells / alarms / TTS, the Sonos S2 firmware exposes
`AudioClip.LoadAudioClip` at `/AudioClip/Control` (service
`urn:schemas-sonos-com:service:AudioClip:1`). It plays a clip on top
of the current source — the player ducks the music, plays the clip,
and resumes automatically. Same path Home Assistant's `announce:
true` uses.

The implementation tries this first. Older S1 hardware (no AudioClip
service) returns a SOAP fault, at which point we fall back to the
snapshot/restore pattern: `GetMediaInfo` + `GetPositionInfo` +
`GetTransportInfo` + `GetVolume` + `GetMute` → play the clip → poll
for `STOPPED` → `SetAVTransportURI` back + `Seek` + restore Volume
+ Mute + (re-)`Play`. Strictly worse — there's an audible gap —
but functional on every Sonos generation.

The sound bytes are served by the Admin's HTTP listener at
`/sounds/<id>/<filename>`. No external file hosting needed.

## 12. No external dependencies beyond the standard library

The GiraHSL skill documents `requests`, `websockets`, `beautifulsoup4`,
`pytz`, `python-dateutil`, and `pymodbus` as bundled on the HomeServer.
Everything that talks to the speakers uses Python's own `http.client`
(see section 17: `requests` has no total time limit). Only the Admin's
optional Sonos Cloud sign-in still uses `requests`. This keeps the
dependency footprint minimal and the modules portable across firmware
revisions.

## 13. Speed — fewer round trips, no keep-alive

- `VolUp` / `VolDown` / `VolUpDown` send one `SetRelativeVolume`; the
  answer carries the new volume, so no `GetVolume` first. A player that
  rejects the action (older firmware) is remembered and gets the old
  GetVolume + SetVolume pair from then on.
- Additive commands are merged in the block's command queue: volume
  steps (VolUp / VolDown / VolUpDown) that arrive while an earlier
  command is still running are added up into one `SetRelativeVolume`
  (a held rocker sends +2 +2 +2, the speaker gets +6; +2 −2 sends
  nothing). Mute toggles merge the same way (two cancel out). They only
  merge with the last command in line, so a SetVolume given in between
  keeps its place.
- Group forming verifies all speakers in parallel and then sends the
  join to all members at once (see above); a member that answers with a
  SOAP fault gets one more try on its own.
- UPnP has no way to bundle different actions into one request, so
  sequences such as SetAVTransportURI + Play for a preset stay two
  calls; they were already down to the minimum.
- The admin page (about 60 KB) is sent with an `ETag` and
  `Cache-Control: no-cache`: a reload costs one small `304`. On direct
  LAN connections it is also gzipped (about a quarter of the size).
  Through the HS forwarding (`/sonos/`) it is sent uncompressed for
  now, because it is not verified that the HS passes `Content-Encoding`
  through; a dropped header would show the page as garbage.
- HTTP keep-alive towards the players is
  deliberately not used. It would save about 1 ms per command, but if a
  player writes headers and body in separate packets, Nagle plus
  delayed ACK can add about 40 ms instead, and an idle socket the player
  closed gives an extra failure path. Each command opens a fresh
  connection.

## 14. Own commands update the cached state at once

Where the module itself changes something the next event would report
anyway, it updates its own view right away instead of waiting for that
event (or, without events, for the next poll):

- Ungroup, a radio / playlist preset on a group member, and a master
  made standalone clear the remembered coordinator, so a Pause pressed
  right after goes to this speaker and not to the group it just left.
- On a Host change, commands still queued for the old speaker are
  dropped (Player and Sound), together with everything learned about it.
  In the Sound block a poll or command still running for the old room
  stops at its next request and its results are discarded (host
  generation), and the quick re-poll for the new room is retried when
  that old poll was still busy.
- Sleep timer and crossfade (Sound) read the group membership right
  before they are sent: "ungroup the bedroom + sleep timer" in one
  scene must not stop the group the bedroom just left.
- A setting the speaker refuses (night mode on a One, no Sub, no
  battery) shows 0 instead of the value of the speaker the Host named
  before. A group volume read without a fresh snapshot (rooms at 0) is
  neither shown nor used as echo reference.
- The UUID for queue / TV-input URIs is taken from the Admin record each
  time: a speaker replaced under the same name has a new one there.
- Percentages from a DPT 5.001 group address (32.94 for 33) are rounded,
  not truncated — the echo of the block's own Volume output no longer
  comes back as a command one step lower.
- Event subscriptions are renewed one poll tick early and live at least
  two ticks, whatever PollInterval and SubTimeout are set to. After a
  speaker was unreachable the subscriptions are renewed, not replaced:
  a rebooted speaker answers 412 and gets a fresh SUBSCRIBE, after a
  short dropout the same SID stays (no orphaned second pair).

## 15. Large sites — schools, offices, 100+ speakers

The modules are built to run for months without a restart on a site
with a few hundred speakers, several VLANs and more than one Sonos
household. What that changes:

**Bounded threads and memory.** The NOTIFY listener (shared by all
Player blocks) serves at most 64 connections at a time with a backlog
of 128 and a 256 KB body limit; above that a connection waits 2 s and
is then dropped (the speaker retries, the next poll catches up). The
Admin web server (which also serves `/sounds/` to every speaker of a
school bell at once) has 64 handlers, a backlog of 128 and lets a
request wait 10 s for a free handler. Group forming, member checks and
SSDP device reads run on at most 16 threads, however large the group.

**Polls spread over time.** Player and Sound blocks start their first
poll 5–65 s after startup at random, so 200 blocks do not poll (and
renew their subscriptions) in the same second at boot and every
interval after. The 1 Hz marquee timer only runs while a text really
scrolls. Sound blocks stop asking a speaker for EQ types and battery
data it refused (asked again every 30 polls: a Sub can be added later).

**Discovery across VLANs and households.** SSDP (multicast) does not
leave the subnet. After the scan, the Admin reads the topology
(GetZoneGroupState) of every Sonos household it can reach through the
speakers found now and those already in the registry. One answer lists
every speaker of that household with its current address, room name
and whether it is playable on its own. Speakers the scan did not see
get their new address from there — but only after the speaker at that
address names itself with the same UDN — and new speakers of a
household are added the same way. So in a VLAN without multicast,
adding one speaker by IP is enough; the rest of its household follows
at the next scan. Satellites/Subs are flagged per household; a
household that could not be read does not clear its flags.

The topology is read from the speakers that answered last time first,
then those that answered SSDP just now, then the rest of the registry in
random order, with a short connect timeout — speakers switched off for
the holidays cannot use up the 15 s budget on every scan. Each read is
capped in size (4 MB) and in total time, not only per network read.
A record added by IP while its speaker was off (no UUID yet) is
completed from the topology instead of getting a twin.

**Removed stays removed.** A player removed in the web UI is remembered
(by UUID, persisted, at most 512) and not added again by SSDP or the
topology; adding it by IP brings it back.

**Ports.** When 8080 is taken the Admin falls back to 8090–8092, not
8081–8083: those belong to the Player blocks' NOTIFY listener, and an
Admin on 8081 pushed the listener to a port the firewall may not open.

**Fewer requests per scan.** `ssdp:all` (about 20 replies per
speaker) is only sent when the specific Sonos search got no answer.
A speaker that answers at the address the registry already has is not
described again (room names come from the topology). At most 512
replies are kept per scan.

**Events and replies that cannot be forged cheaply.** A NOTIFY is
only taken when it carries the SID of the block's own subscription;
while a SUBSCRIBE is still in flight, only from the speaker's own
address. The `LOCATION` header of an SSDP reply is ignored: the
description is always read from `http://<replying address>:1400/`, with
a 256 KB size limit.

**Web UI.** The player list carries no music-service metadata (it is
kept server side; renaming a preset keeps it), and a filter box finds a
room among hundreds of cards.

What the integrator still has to do on such a site — see
[MANUAL-VERIFICATION.md](MANUAL-VERIFICATION.md) section "Large sites":
DHCP reservations for the speakers, the NOTIFY port (8081) and the
Admin port (8080) open from the speakers' VLANs to the HomeServer,
TCP 1400 from the HomeServer to the speakers, and the speakers in a
network segment that pupils / guests cannot reach (Sonos port 1400
has no authentication).

Not done, on purpose: no lock / conflict detection when two people edit
the Admin UI at the same moment (last save wins, as before), no login
on the LAN (the HomeServer is expected in a protected segment;
remote access via `/sonos/` does need the password).

## 16. Problems stay visible; old code cannot linger

For an install that runs for years, a problem that only goes to the log
is a problem nobody sees.

**Storage.** A failed write of the retentive stores (flash error, or a
registry too large for a bank) sets `LastError = PERSIST_FAILED:
registry|registry too large: ...|sounds` and counts on the debug page.
The next change or scan retries; a good write clears it. A sound whose
file is gone sets `SOUNDS_MISSING` (section 21).

**More than one problem at a time.** The Admin keeps every active
problem by its code and shows the most important one (`PERSIST_CORRUPT`,
`PERSIST_FAILED`, `SOUNDS_MISSING`, `DUPLICATE_ADMIN`, `PORT_BIND_FAILED`,
`DISCOVERY`).
With one slot, a scan error used to overwrite `PERSIST_CORRUPT`, and the
next good scan then cleared `LastError` while saving was still off.

**A block that stopped.** The Admin's web server outlives its block (a
project upload hands it to the new block). If the block is removed or
its start fails, nothing takes it over: the page would keep accepting
changes that are never saved. A block that has not ticked for 3 ×
AutoDiscoverInterval (at least 15 minutes) now has its server refuse
changes with 503 `ADMIN_NOT_RUNNING`, and the page shows a red banner.

**Two Admin blocks.** They share one registry but each saves to its
own store, so at a restart the one that loads last brings back its
older copy. When a second instance has ticked twice since this one
started, `LastError` shows `DUPLICATE_ADMIN` and the page a banner. The
instance a project upload replaced stops ticking, so it does not count.

**Two copies of a module.** Should the HomeServer ever load an updated
LBS next to the old copy without a restart, the new copy stops the
web, tile and NOTIFY servers the old copy left running (they ran the
old code against the old copy's data and held 8080 / 8081), and Player
and Sound blocks ask the Admin copy that knows their player, else the
one that started last — every lookup asks the same copy.

**Text from the speaker.** The device description, SOAP answers and
Browse results can come as `text/xml` without a charset; they are
decoded as UTF-8 (a room called "Küche" or a station "Radio Één" came
out garbled).

**Web UI.** A refresh (every 15 s, after a scan or an Add) keeps what
the user is doing: an open group editor (the table is rebuilt and the
editor re-opened with its unsaved choices), the Add group form, text typed
into empty preset slots, unsaved extra host names. A renumbered table is
re-sorted once the focus leaves it. Buttons are disabled while their
request runs (a double click made two presets). Deleting a global preset
asks first. On a phone the tables scroll sideways in their own box, so
every button can be reached. A per-player *Max text length* of 0 turns
the marquee off for that player; an empty field means the project
default. Re-adding an address that an IP-keyed record held before its
speaker moved adds a new player at that address; the old record moves
to the speaker's own id with its presets and group memberships, instead
of being renamed or becoming unreachable.

## 17. Facing the network: nothing on it can stall the HomeServer

All logic modules of a HomeServer share one Python process, and Python's
regular expressions hold the global lock while they run. One slow
pattern on input from the network therefore stops every block, not just
the Sonos ones. The Admin talks to whatever answers SSDP on the LAN, and
anything can connect to its web server and to the NOTIFY listener.

**Parsing.** Topology, Browse results and NOTIFY bodies are taken apart
with `str.find` or patterns that look at each character a bounded number
of times. The earlier lazy patterns (`<item>(.*?)</item>`) rescanned the
rest of the answer from every unclosed tag: a crafted 4 MB topology
answer took hours of CPU, a 256 KB NOTIFY about half a minute.

**Calls to the speakers.** Every HTTP call to a device - SOAP
commands, polls, subscriptions, device descriptions, topology, Browse -
goes through one small helper on `http.client` with a limit on the
*total* time (connect, headers and body; about twice the timeout plus a
second) and on the size of the answer. The `requests` timeout only
limits each single read: a device sending one byte a second held a
poll, a block's command queue or the whole discovery scan for as long
as it kept sending. One shared watchdog thread closes the socket of any
call past its time; it exits when no call is open.

**Sizes.** Answers are capped at 2 MB, device descriptions at 256 KB,
topology and Browse pages at 4 MB. A compressed answer is inflated here
with the same cap on its output, and every request asks for an
uncompressed answer: urllib3 inflated a whole read chunk at once, so
64 KB of "zip bomb" became 64 MB in memory first.

**The web server.**
- Request bodies are refused on their `Content-Length` before anything
  is read: 4 KB for login and logout, 4 MB for a sound upload (base64),
  256 KB for everything else.
- One address can hold at most 16 handlers (the NOTIFY listener: 8). A
  device trickling a byte every 29 s on 64 connections used to keep
  every handler busy indefinitely. Requests forwarded by the HomeServer
  come from its own address and are not limited this way.
- A path starting with `//` is never served. `urlparse()` read
  `//other.site/` as a host name, the admin page came back, and its
  script took `//other.site` as its base path: every API call, typed
  passwords included, went to that site. The page script now accepts
  only a plain path as its base (newer Pythons also collapse `//`
  before the request reaches the admin).
- Wrong passwords are counted per client (the address the HS forwarding
  reports): 10 in 15 minutes lock that client, 30 from all clients
  together lock every login. A single global brake let anybody on the
  internet keep the real administrator out. The LAN page shows the
  pause; a new password ends it.
- The session cookie's path is `/<base path>/` when the browser's URL is
  known to start with it, so it does not travel with requests to the
  HomeServer's other pages. Logout needs JSON like every change.
- The admin page and the login form may not be framed by another site
  (`frame-ancestors 'self'`): on the LAN the page has no login, so a web
  page could otherwise lay it invisibly over its own buttons. The tile
  pages stay embeddable.
- A whole top-level domain (`.nl`) is refused as an extra host name: it
  would let every web site in that domain past the DNS-rebinding guard.

## 18. Recovering by itself

The blocks have to run for months without anybody restarting them. The
following was found by driving them against speakers and registries
that misbehave, and each case now heals without a restart:

- **Stale commands.** A command that waited more than 30 s in a block's
  queue (behind a speaker that hung) is dropped instead of carried out:
  after a minute's hang, twenty presses (pause, volume, next) used to
  run one after the other. The Sound block keeps its queue: it holds at
  most one value per input, and the newest value is still the wanted
  one.
- **Speaker gone from the registry.** When the Admin no longer has an
  address for the Host name / UUID / MAC on two ticks in a row, the
  block goes offline with `NO_HOST_CONFIGURED` instead of polling the
  last address and showing whatever stands there now. A Host given as
  an IP address is never cleared this way.
- **Addresses swapped.** A confirmed address is checked again every
  10 minutes (one device description read): two speakers that swap DHCP
  leases between two polls never look unreachable, so the check after
  an outage did not catch it.
- **Subscriptions.** Resubscribe cancels the old subscriptions on the
  speaker before making new ones; each press used to leave one more
  pair sending events until it expired. It also cancels what a renewal
  running at that moment put back. A renewal answered with a server
  error (5xx: busy) keeps the subscription and tries again on the next
  tick - also when the renewal was forced early (below); only "unknown
  subscription" (412), or failing until it expired, makes a fresh one.
- **Speaker restarted between two polls.** It forgot our subscriptions,
  which looked valid here for up to half an hour: the room ran on polls
  only. When a poll sees a change in state, track, stream title, volume
  or mute that no event reported, that subscription is renewed at once
  (a restarted speaker answers 412 and gets a new one). A 412 on one of
  the two subscriptions renews the other one too: a restarted speaker
  forgot both, and in a quiet room no poll shows a volume change.
- **A poll fails at the first call without an answer.** When the
  identity check is due and the device description gets no answer, the
  poll ends there and the block shows offline. It used to go on to the
  zone name and GetTransportInfo, and wait out two more time limits
  (about 50 s instead of 16 s) before Online dropped. The same holds
  within a poll: once one read of this block's speaker was cut off, the
  poll's remaining reads of it are skipped and the block shows offline.
  A speaker that answered the first read and then hung kept Online at 1
  through five cut-off reads (about 80 s), then again on the next poll.
  Commands and reads of other speakers (the group coordinator) are not
  affected.
- **Sound clips.** One worker per block plays the newest PlaySound
  request; a request made while a clip plays replaces any other waiting
  one and ends the waiting clip early. Sixty doorbell presses used to
  start sixty threads that each sent their clip. If the newest request
  then plays nothing (unknown sound), the source that played before is
  restored. The snapshot of the old source (five calls to the speaker)
  is taken without holding the lock that a new press takes in
  `on_calc`: the second press stalled every logic module for as long as
  the speaker took to answer.
- **Only node context writes outputs.** Commands dropped as stale are
  noted on the outputs and the debug page through `run_in_context`, not
  from the command worker's thread.
- **No thread, no lasting damage.** If the system cannot start a thread
  for a moment, the time-limit watchdog is started again by the next
  call (also when it died), and PlaySound stays usable.
- **NaN and infinity.** A DPT 14 telegram can carry them. They are
  ignored on value inputs (volume, bass, group volume, ...); `int()` of
  them raised in `on_calc` - for VolStep on every later telegram - and
  on Sound inputs they became 0, so a bad telegram on SetGroupVolume
  silenced the room. Number inputs of the Admin fall back to their
  default.

## 19. Which speakers have a block

The player cards show which speakers a Sonos Player (22000) or Sound
Enhancement (22002) block in the project uses. The HomeServer offers no
way to list the blocks of a project, so each block reports itself:

- **The block reports, the Admin does not search.** At start and on
  every poll tick a block calls `note_block()` on the Admin module with
  its Host input, the IP it talks to and the UUID it verified. The block
  already asks the Admin for its settings on every tick, so this adds
  one dictionary update per block per poll and no network traffic.
- **Matched when the page asks.** The Admin matches a block to a speaker
  when the player list is fetched (Host input first, as the block
  resolves it, then the verified UUID, then the IP), so a renamed
  speaker or a changed IP shows correctly at once. Blocks that match no
  speaker are listed under Diagnostics with their Host value.
- **Named by what the integrator typed.** The HomeServer gives a block
  no name or number that its code can read (only a runtime id that can
  change at a restart), so each block is listed on its card by its Host
  input as typed in the project: that is what the integrator can look
  for in Experte. At most ten per card; the label keeps the full count.
- **Memory only, bounded.** Nothing is persisted: after a restart every
  block reports again within one poll. A block counts as running for
  three poll intervals plus two minutes after its last report, so a
  deleted block drops out by itself. At most 2000 entries are kept.
- **Never in the way.** `note_block()` takes a lock of its own, never
  raises, and the block ignores any error from it: a broken or missing
  Admin cannot stop a poll. Each block carries a random token, so two
  blocks on the same speaker count as two (the card warns about that).

## 20. Evacuation alarm

The Player's `Alarm` input lets an evacuation alarm (a KNX group
address from the fire alarm interface) sound on the Sonos speakers:
the slow whoop in the Netherlands (NEN 2575), or any other uploaded
sound. It is an extra on top of a certified system, never instead of
one: the speakers have no backup power and no line monitoring, run on
Wi-Fi and can be switched off. The help and the Admin page say so.

- **The transport, not AudioClip.** `PlaySound` uses the native
  AudioClip announcement, which ducks the music and lets the Sonos
  app's controls stop the clip. The alarm instead replaces the source
  with `SetAVTransportURI` + `Play` of the Admin's `/sounds/` URL: a
  plain WAV over HTTP plays on every Sonos (S1 and S2), and the block
  can see from `GetMediaInfo` / `GetTransportInfo` whether it plays.
- **Enforced, not fired once.** While the input is 1, a check runs
  every `ALARM_CHECK_S` (5 s) and on every event from the speaker. It
  puts right whatever is not as it should be: out of the group (the
  first check always, a coordinator too, so its members carry on by
  themselves), the alarm sound as source and playing (the file ends
  after 32 s and is started again), unmuted, the alarm volume. A start
  gets `ALARM_START_GRACE_S` to load; TRANSITIONING longer than
  `ALARM_TRANSITION_MAX_S` is started again. A speaker that keeps a
  lower volume (volume limit in the Sonos app) is set again once a
  minute, not every check.
- **One check at a time, off the command queue.** A check runs on its
  own thread, never behind commands. A token marks the running one; a
  kick while it runs makes it run once more when it ends, and one stuck
  for `ALARM_PASS_STUCK_S` no longer blocks the next. Each alarm (every
  0 → 1 or 1 → 0) gets a generation number, so a check of an earlier
  alarm changes nothing.
- **Everything else waits.** At 1 the command queue is cleared, a
  preset or group preset under way gives up (its version is bumped),
  and a clip's restore is cancelled. Every other input is ignored and
  counted on the debug page (`Commands ignored (alarm)`), except
  `Resubscribe`.
- **Put back after, without playing.** The first check reads volume,
  mute, source and its metadata before it changes anything; that state
  is kept in the retentive store `PersistedAlarm`, so a HomeServer
  restart in the middle of an alarm still puts the speaker back. At 0
  the sound is stopped and the old source is set again without `Play`;
  a group join, TV or line-in input is not set again (it would join a
  group that may be playing, or play by itself): the speaker gets its
  own queue, so Play on the speaker cannot bring the alarm back. Then
  volume and mute. A speaker that does not answer is tried every 5 s
  for a minute, then every minute, for a day (`ALARM_RESTORE_FAILED`).
  The room is not put back into its group.
- **Visible.** `AlarmActive` is 1 once a check found everything in
  order, and 0 while the speaker does not answer, so a logic block can
  combine the rooms into one "every room sounds" signal. Faults go to
  `LastError` once per alarm: `ALARM_NO_SOUND` (no sound chosen: the
  speaker is stopped and muted instead), `ALARM_SOUND_NOT_FOUND`,
  `ALARM_SOUND_NOT_PLAYING` (three starts, never heard playing: the
  speaker cannot fetch the file), `ALARM_PLAY_FAILED`.
- **The sound.** `scripts/make_slow_whoop.py` makes the slow whoop at
  22.05 kHz and writes it as MP3: a tone rising linearly from 500 to
  1200 Hz in 3.5 s, then 0.5 s of silence, 8 cycles (32 s, 0.25 MB).
  See "Sounds as MP3" below. Sounder tables (Eaton, Siemens, Auer)
  give these values; some give a 3 s rise. Check the current NEN text
  when the exact timing matters. The tone is a square wave, as
  electronic sounders drive their transducer with one: its odd
  harmonics (3rd at 1/3, 5th at 1/5, ...) make the piercing sound
  people know; a pure sine sounded flat next to a real sounder. The
  harmonics are added one by one, faded out between 8 and 10 kHz, so
  nothing folds back above the 11 kHz Nyquist limit and no harmonic
  drops out with a click as the sweep rises. `--wave sine` / `--wave
  saw` write the pure tone or a siren-horn variant; a test checks the
  committed file is what the script writes.
- **Drill and test message.** `AlarmDrill` and `AlarmTest` work like
  `Alarm`, each with its own sound (`drillSoundId`, `testSoundId` in
  the Admin; a drill without one plays the alarm sound, a test without
  one stops and mutes), at the alarm volume. Three inputs, not one
  "installation in test" flag that changes what `Alarm` plays: such a
  flag stuck at 1 would announce a real fire as a test. The order is
  fixed, alarm over drill over test (`ALARM_INPUTS`); switching from
  one to another is a new generation with the new sound, and keeps the
  state from before the first, so a test that becomes an alarm and ends
  still puts the music back. `AlarmActive` does not say which one
  sounds: the inputs do.
- **After a test the music goes on.** A test message is part of normal
  use (an installation being tested), not an evacuation: when only test
  messages sounded since the state was kept (`_alarm_worst` is
  `ALARM_RESUME_MODE`, stored with that state so a restart keeps it),
  the speaker gets its source back, a queue its track and position
  (kept with `GetTransportInfo` / `GetPositionInfo` at the first check,
  before anything changes), a group member its group, and plays again
  if it was playing: Play only after volume and mute are back, so it
  never sounds for a moment at the alarm volume. A clip that was
  playing (a doorbell) is not played again. After an alarm or a drill,
  also one that came during a test, the speaker stays silent as
  before: the building is being evacuated. A state kept by an older
  version has no record of what sounded and counts as an alarm.
- **After an alarm or drill: silent, or play on.** Whether the music
  should come back after a real alarm or a drill is the site's choice:
  the Admin's `alarmAfter` (`silent`, the default, or `resume`) applies
  to both (`get_alarm_settings` returns it as `after`; a test is always
  `resume`). Left silent, a speaker keeps the state from before in
  memory for a day: a 1 on `AlarmResume` (E29, a button on one GA for
  every Player block) plays it on the same way - source, queue track
  and position, group, Play - at the volume it has now (volume and mute
  came back when the alarm ended). Once; ignored while an alarm input
  is on; a new alarm replaces it. Pressed while the speaker is still
  being put back (it did not answer yet), the put-back plays on when it
  gets through. Memory only: not across a restart.
- **Spoken messages.** `make_slow_whoop.py --speech` puts a spoken
  message after three whoops, in one file the Player repeats (whoops,
  0.6 s, the words, 1 s). The words are levelled like a public address
  system: silence trimmed, a compressor (RMS, 10 ms attack, 150 ms
  release) evens out loud and quiet words, then a look-ahead limiter
  takes at most 6 dB off the peaks. Whoop and words are balanced by
  loudness as heard (ITU-R BS.1770, K-weighted and gated), the whoop
  3 LU above the words. Speech is far less dense than a square wave,
  so the whoop in these files is about 10 dB quieter than in the
  whoop-only file: the alarm volume has to be set higher for them. A
  test message gets a two-tone gong (G5, E5) instead of the whoop
  (`--whoops 0 --chime`): it must not sound like an alarm.
  `scripts/make_spoken_message.py` speaks the texts with Piper (offline
  text to speech), sentence by sentence, a little slower than normal,
  0.45 s between sentences. The committed files use the Dutch voice
  `nl_NL-pim-medium` (its data set is CC0), chosen because a speech
  recogniser (Whisper small) made the fewest mistakes on it among the
  CC0 voices alex, pim and ronnie. NEN 2575 sets requirements on
  intelligibility and asks that a test message says it is a test; it
  prescribes no wording. The texts are a common Dutch form ("Attentie,
  attentie. Er is een noodsituatie in het gebouw. Verlaat het gebouw
  onmiddellijk via de dichtstbijzijnde nooduitgang. Gebruik geen lift.
  Volg de aanwijzingen van de BHV op."; the drill says "Dit is een
  oefening"; the test "Dit is een test van het ontruimingsalarm. Er is
  geen noodsituatie. U hoeft niets te doen."). Check them against the
  evacuation plan.
- **Dutch, then English.** For buildings with people who do not speak
  Dutch, `--speech` takes a second recording: the same message in
  English 1.2 s after the Dutch, each language levelled on its own
  (`...-nl-en.mp3`). The alarm in both languages is 42 s, 0.34 MB; all
  seven files together are 1.6 MB. English voice:
  `en_GB-cori-high` (LibriVox recordings, public domain); the English
  text uses "lifts" and "emergency response team" for BHV. Voices with
  a non-commercial data set (Piper's alan, ryan, hfc, semaine) are not
  used.
- **Piper, not Chatterbox.** `make_spoken_message.py --engine
  chatterbox` was tried as a more natural voice: Chatterbox Multilingual
  (Resemble AI, MIT licence), a speech language model that speaks Dutch
  and English with the same voice and can imitate a short recording
  (`--voice`). Listened to next to Piper, the Piper files (Pim, then
  Cori) sounded better: after a short sentence such as "Attentie,
  attentie" Chatterbox goes on with a second or so of breath-like noise
  up to 12 kHz ending in a click, heard as crackle over a loudspeaker,
  and it now and then swallows or doubles a syllable ("Gebruik je een
  lift" for "Gebruik geen lift"). The files in `sounds/` are Piper; the
  option stays in the script, with one seed per sentence (`--seed
  1,3,1`) to redo a sentence that came out wrong, but its output has to
  be listened to sentence by sentence before use.
- **Sounds as MP3, 1 MB per sound, 3 MB together.** Up to 1.1.24 the
  Admin kept all uploaded sounds in one retentive store and wrote it
  again in full (base64, a third larger) after every upload, rename or
  removal, in the node context that every Sonos block of the project
  shares (since 1.1.25 they are files: section 21). After the spoken sounds were
  uploaded as WAV (1.1 to 1.9 MB each; the old limit of 8 MB is an
  11 MB store) on a HomeServer, every Sonos block stood still for
  minutes: the Player blocks stopped reporting to the Admin, their
  outputs stayed at their initial values, and later the Admin page
  said its block was not running. The store writes are the likely
  cause (nothing in the code blocks, also not with 30 simulated
  speakers and the alarm on). So the sounds in `sounds/` are MP3 (64
  kbit/s mono at 44.1 kHz, MPEG-1, which every Sonos plays; the LAME
  header keeps the length exact, so the loop has no extra gap): the
  seven files are 1.6 MB instead of 8.8 MB, with the same loudness
  (within 0.5 LU), no clipping and the same Whisper transcript. The
  Admin takes at most 1 MB per sound (2 minutes of MP3) and 3 MB
  together. A library saved under the old limit still loads in full,
  so an alarm sound never disappears with an update; the Sounds section
  shows it as too large, and uploads are refused until sounds are
  removed. `make_slow_whoop.py` writes MP3 through ffmpeg when the
  name ends in `.mp3` (written to a file, not a pipe: ffmpeg puts the
  LAME header in afterwards); a WAV can be at most 23 s.

## 21. Storage on the HomeServer: stores below 10,000 bytes, sounds as files

**What the HomeServer does.** HSL3 documents no size limit for a store.
The diagnostics module of the owner's Gira-HomeServer-Matter project
measured on the owner's HomeServer (that repository's
docs/SDK-RESEARCH.md, sections 7 and 16; HomeServer-tested):

- a string store keeps only its **first 10,000 bytes** across a restart;
  `set_store` takes a longer value without an error, and the module sees
  the whole value until the restart;
- 24 stores of 9,000 bytes each came back whole, binary-safe;
- a module whose **store list changed** started with empty stores after
  the project transfer (a new version with the same list kept them);
- `/tmp` is an ext4 disk (3.7 GB, not a RAM disk, no clean-up rules)
  where a module (uid 1000) may write, and a file there survived a
  restart and an OS reboot from Expert; what a firmware update does to
  it is not known.

This explains what was seen with 1.1.24: uploaded sounds (one store of
megabytes) were gone after every reboot, and the Player's
`PersistedActivePreset` (A26) was empty after the update that added
`PersistedAlarm` to its store list. It also means that 1.1.24's single
`PersistedRegistry` envelope would have been cut, and lost, as soon as
it passed 10,000 bytes: about twenty speakers.

**The registry in two banks.** Since 1.1.25 the Admin packs its
registry (JSON, then zlib, then base64: ASCII only) and splits it into
pieces of at most 9,000 bytes over its own seven stores, the same list
as always: bank A is `PersistedRegistry`, `PersistedPlayers`,
`PersistedStations`, bank B `PersistedGroups`, `PersistedCloud`,
`PersistedPlayerDefaults`. Every store says what it holds (`SSB1
<generation> <index> <count> ` and its piece); a bank is a header line
(`{"g", "n", "p", "sha256"}`) and the packed registry. A save goes into
the bank that does not hold the newest complete save, so a save the
HomeServer keeps only in part (it writes its stores to flash on its own
schedule) leaves the one before it whole; loading takes the newest bank
whose pieces are all there, unpack to the size the header names and match
the digest. A bank holds 26 KB packed: 150 speakers with three own
presets each, or 300 without, plus 50 stations. A registry that does not
fit is not written (`PERSIST_FAILED: registry too large`) and the last
save stays. The layout of 1.1.24 (one JSON `PersistedRegistry`, the
sounds with their bytes in `PersistedSounds`) and the six-store layout
before it are read once and written into the banks at the first start;
`PersistedSounds` is then emptied. The same approach as the Matter
project's LBS 23001 (`MSB2`), with fewer stores per bank because the
store list may not change.

**Sounds as files.** The bytes of an uploaded sound are files (written
whole or not at all: temporary file, fsync, rename), in the HTTP
thread: an upload no longer holds up the node context that all Sonos
blocks share. 1.1.25 kept them in `/tmp/gira-sonos-admin/sounds`, and on
the owner's HomeServer all of them were gone after a restart, while the
Matter diagnostics' hidden marker directly in `/tmp` had survived one:
what removes what is not known (a start script that empties `/tmp/*`
spares only hidden names). Since 1.1.27 every sound is written, under a
hidden name in a hidden directory, to each of `/var/tmp/.gira-sonos-admin`
(Debian does not empty `/var/tmp` at boot), `/tmp/.gira-sonos-admin` and
`~/.gira-sonos-admin` that takes it; the start reads the first copy whose
size and digest match, writes the others again, and the debug page
shows *Sound files at start*: the copies each directory still had. That
answers which place lasts after the next restart. The registry keeps
each sound's name, number, size and SHA-256. With no good copy left the
sound is **missing**: it stays in the list with its number and its
place in the Alarm section, the page and `LastError` (`SOUNDS_MISSING:
n sounds lost at a restart`) say so, and *Upload again* on its row (or
an upload under the same name) fills it in again. The 1 MB / 3 MB
limits stay (the sounds are held in memory too, and MP3 is plenty).

**The built-in slow whoop.** The Admin makes the slow whoop itself, the
same samples as `scripts/make_slow_whoop.py` (a test checks they are
equal): no file, no store. It is sound #900 (a number uploads never
take or count from), selectable as alarm or drill sound, not as test
sound (a test must not sound like the alarm). Made once, by a thread
15 s after the start or on first use (about a second of CPU on the
HomeServer; 1.4 MB WAV in memory). When the chosen alarm or drill sound
is missing, `get_alarm_settings` gives the whoop instead (`fallback`),
and the Player plays it with `LastError = ALARM_SOUND_NOT_FOUND`: an
alarm never goes silent because a file was lost. A test without its
sound stops and mutes, as before.

**The Player.** Its store list does not change any more either.
`PersistedAlarm` stays below 9,000 bytes: the source's metadata (JSON
escapes non-ASCII six-fold) and then the source are left out of the
store when it would be larger; volume and mute always fit.
`PersistedActivePreset` keeps at most 1,000 characters of the name.

