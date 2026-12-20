# Sonos wire-format reference

Reference for the raw UPnP/SOAP messages LBS 22000 exchanges with the
player. The Python source is the implementation; this doc captures the
on-wire shape so the integrator can verify behaviour with tcpdump or
port the logic elsewhere.

## NOTIFY body format

Sonos UPnP NOTIFY events arrive as XML where the actual values are
nested inside two layers of XML escaping: a `<LastChange>` element
that contains an XML-encoded `<Event>` sub-document. This document
describes the wire format so the integrator can debug or extend the
parsing logic in `hsl3_22000_sonos_player.py` (see `parse_notify`).

The LBS 22000 Sonos Player module already parses every field listed
below. This file is reference documentation, not a configuration
artefact — there is nothing to wire up in Experte.

## AVTransport NOTIFY

Arrives on the listener path `/upnp/<host-spec>/av`, where
`<host-spec>` is the block's URL-encoded `Host` input (typically the
UUID), not the IP. Relevant fields inside the doubly-encoded `<Event>`:

| Element | Value | Maps to LBS output |
| --- | --- | --- |
| `<TransportState val="…">` | `PLAYING` / `PAUSED_PLAYBACK` / `STOPPED` / `TRANSITIONING` | `State` |
| `<CurrentPlayMode val="…">` | `NORMAL` / `REPEAT_ALL` / `SHUFFLE` / … | `ShuffleState`, `RepeatState` |
| `<CurrentTransportActions val="…">` | e.g. `Play, Stop, Pause, Next, Previous` | `PlayAllowed` … `RepeatAllowed` |
| `<CurrentTrackURI val="…">` | Current track URI (`x-rincon-mp3radio://…`; `x-rincon:RINCON_…` on a group member) | `IsCoordinator`, `GroupInfo` (and `Title` fallback) |
| `<CurrentTrackMetaData val="…">` containing `<dc:title>` | Track title | `Title` (overridden by `streamContent` for radio) |
| ... containing `<dc:creator>` | Artist | `Artist` |
| ... containing `<upnp:album>` | Album | `Album` |
| ... containing `<upnp:albumArtURI>` / `<r:albumArtURI>` | Cover art | `AlbumArtURI` |
| ... containing `<r:streamContent>` | Live stream title metadata | `Title` (preferred for radio) |

## RenderingControl NOTIFY

Arrives on the listener path `/upnp/<host-spec>/rc`.

| Element | Value | Maps to LBS output |
| --- | --- | --- |
| `<Volume channel="Master" val="N">` | 0–100 | `Volume` |
| `<Mute channel="Master" val="0\|1">` | mute state | `Mute` |

## Parsing implementation

The LBS uses these regexes against the **already-unescaped inner
document** (so the patterns are simple, not doubly-escaped):

```python
re.search(r'<TransportState\s+val="([^"]+)"', inner)
re.search(r'<CurrentPlayMode\s+val="([^"]+)"', inner)
re.search(r'<CurrentTransportActions\s+val="([^"]*)"', inner)
re.search(r'<Volume\s+channel="Master"\s+val="(\d+)"', inner)
re.search(r'<Mute\s+channel="Master"\s+val="([01])"', inner)
re.search(r'<CurrentTrackURI\s+val="([^"]*)"', inner)
re.search(r'<CurrentTrackMetaData\s+val="([^"]*)"', inner)
# CurrentTrackMetaData is itself encoded DIDL-Lite, decoded again:
re.search(r'<dc:title>([^<]*)</dc:title>',     meta)
re.search(r'<dc:creator>([^<]*)</dc:creator>', meta)
re.search(r'<upnp:album>([^<]*)</upnp:album>', meta)
re.search(r'<upnp:albumArtURI>([^<]*)</upnp:albumArtURI>', meta)  # or <r:albumArtURI>
re.search(r'<r:streamContent>([^<]*)</r:streamContent>', meta)
```

The `unescape_xml` helper applies the standard entity replacements
(`&lt;` → `<`, `&gt;` → `>`, `&quot;` → `"`, `&apos;` → `'`, numeric
references such as `&#39;` / `&#x2019;`, and `&amp;` → `&` last) once
per layer.

## SOAP fault detection

When a control SOAP call fails, the LBS extracts the UPnP error code
from the response body:

```
<errorCode>([0-9]+)</errorCode>
```

The error code is written to the `LastError` output as a string
(e.g. `714`, `701`, `HTTP_500`; `UNREACHABLE` when the player does not
answer). Codes 714 / 716 / 402 / 501 / 800 indicate the player
rejected our metadata format and trigger the metadata-fallback ladder
in `_action_start_radio` (direct-stream presets without captured
metadata only). The ladder is silent: a rejected first attempt is not
written to `LastError`; `RADIO_START_FAILED` appears only when both
attempts fail.

## Status-poll responses

Every `Tick` (every `PollInterval`) also polls, alongside the NOTIFYs —
this bridges lost events and detects offline players. The response
bodies use the same field names as a normal SOAP response — these are
simple, single-layer XML:

| Service / action | Response field | Maps to LBS output |
| --- | --- | --- |
| AVTransport#GetTransportInfo | `<CurrentTransportState>` | `State` |
| RenderingControl#GetVolume   | `<CurrentVolume>` | `Volume` |
| RenderingControl#GetMute     | `<CurrentMute>` | `Mute` |
| AVTransport#GetTransportSettings | `<PlayMode>` | `ShuffleState`, `RepeatState` |
| AVTransport#GetCurrentTransportActions | `<Actions>` | `PlayAllowed` … `RepeatAllowed` |
| AVTransport#GetPositionInfo  | `<TrackURI>` | `IsCoordinator`, `GroupInfo` |
| AVTransport#GetPositionInfo  | `<TrackMetaData>` containing `<dc:title>`, `<dc:creator>`, `<upnp:album>`, `<upnp:albumArtURI>`, `<r:streamContent>` | `Title`, `Artist`, `Album`, `AlbumArtURI` |

## UPnP eventing — raw SUBSCRIBE / RENEW

These are NOT SOAP envelopes — they are HTTP requests with the custom
method `SUBSCRIBE` and no body. Documented here so raw traffic captured
with tcpdump can be matched against `_maintain_subscriptions` /
`_subscribe_or_renew` in
`projects/sonos_player_hsl3/hsl3_22000_sonos_player.py`.

`<callbackBase>` is the Admin's *CallbackBase* setting, or by default
`http://<HS LAN IP>:<notify port>` (port 8081 unless taken).
`<host-spec>` is the block's URL-encoded `Host` input (typically the
UUID). `<SubTimeout>` is the Admin's *SubTimeout* setting (default 1800),
raised to at least 2 × tick + 60 s, where tick = PollInterval +
2 × HttpTimeout + 10 s, so a subscription always outlives two ticks.

----------------------------------------------------------------
1) Initial SUBSCRIBE — AVTransport
----------------------------------------------------------------

Host:    <player IP>
Port:    1400
Method:  SUBSCRIBE
Path:    /MediaRenderer/AVTransport/Event
Headers:
  CALLBACK: <<callbackBase>/upnp/<host-spec>/av>
  NT:       upnp:event
  TIMEOUT:  Second-<SubTimeout>

Body: (empty)

Response will contain:
  SID:     uuid:RINCON_XXX...
  TIMEOUT: Second-1800

The `SID` header is kept in the instance attribute `_sid_av`; the
granted `TIMEOUT` sets the expiry.

----------------------------------------------------------------
2) Initial SUBSCRIBE — RenderingControl
----------------------------------------------------------------

Same as above, but:
  Path: /MediaRenderer/RenderingControl/Event
  CALLBACK: <<callbackBase>/upnp/<host-spec>/rc>

SID kept in `_sid_rc`.

----------------------------------------------------------------
3) RENEW (on a Tick, shortly before expiry)
----------------------------------------------------------------

Sent on the next Tick once less than max(30 s, SubTimeout / 6, tick)
remains (tick = PollInterval + 2 × HttpTimeout + 10 s) — with the
defaults (1800 / 60 / 5) that is roughly every 25 minutes. Same
Host/Port/Path as the initial SUBSCRIBE for the matching service, but
instead of CALLBACK + NT:

  SID:     <_sid_av>    (or _sid_rc)
  TIMEOUT: Second-<SubTimeout>

Body: (empty)

If renewal fails — HTTP 412 "Precondition Failed" (SID expired, e.g.
after a player reboot), any other status >= 400, or no answer — the SID
is discarded and the initial SUBSCRIBE (step 1 or 2) is sent instead.
A changed callback URL also forces fresh subscriptions.

----------------------------------------------------------------
UNSUBSCRIBE
----------------------------------------------------------------

The module never sends UNSUBSCRIBE. SIDs it no longer uses (Host
changed, player unreachable, callback changed) are dropped locally and
left to expire on the speaker; NOTIFYs still arriving for an old SID
are ignored.

----------------------------------------------------------------
Notes
----------------------------------------------------------------

- The CALLBACK URL must be reachable from the Sonos player's network.
  If the HomeServer is on a different VLAN or has firewall restrictions,
  the module keeps working on status polling alone.
- Sonos players accept multiple subscriptions per service; this is fine.
- TIMEOUT can be anywhere between Second-1 and Second-86400. 1800 (30 min)
  is the conventional value.
- After a player reboot, all SIDs are invalid. The module re-subscribes
  automatically on the first successful poll after the player was
  unreachable, and on the first failed renew.
