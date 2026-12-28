"""LBS 22000 - Sonos Player.

Controls a single Sonos player via the local UPnP/SOAP API on port 1400.
Handles play/pause/stop/next/prev, volume, mute, radio station playback,
status polling, and UPnP event subscription (with NOTIFY callback handling).

Compatible with Sonos firmware 2024+ / 2026: uses metadata-free DIDL-Lite
and the x-rincon-mp3radio direct-broadcast scheme, with a fallback ladder
for players that reject our SetAVTransportURI payload.

Inputs / outputs / store / timer keys must match config.json.
"""

import http.client
import json
import math
import random
import re
import socket
import sys
import types
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer



# ---------------------------------------------------------------------------
# SOAP envelopes (metadata-free for 2024+ firmware compatibility)
# ---------------------------------------------------------------------------

ENV_PLAY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    '<s:Body><u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID><Speed>1</Speed></u:Play></s:Body></s:Envelope>'
)
ENV_PAUSE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Pause xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID></u:Pause></s:Body></s:Envelope>'
)
ENV_STOP = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Stop xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID></u:Stop></s:Body></s:Envelope>'
)
ENV_NEXT = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Next xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID></u:Next></s:Body></s:Envelope>'
)
ENV_PREV = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Previous xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID></u:Previous></s:Body></s:Envelope>'
)
ENV_SET_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel>"
    "<DesiredVolume>{level}</DesiredVolume></u:SetVolume></s:Body></s:Envelope>"
)
# One round trip for VolUp / VolDown, atomic on the speaker (no read-
# modify-write race with the Sonos app); answers with NewVolume.
ENV_SET_RELATIVE_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetRelativeVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel>"
    "<Adjustment>{delta}</Adjustment></u:SetRelativeVolume></s:Body></s:Envelope>"
)
ENV_GET_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel></u:GetVolume></s:Body></s:Envelope>"
)
ENV_SET_MUTE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetMute xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel>"
    "<DesiredMute>{mute}</DesiredMute></u:SetMute></s:Body></s:Envelope>"
)
ENV_GET_MUTE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetMute xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel></u:GetMute></s:Body></s:Envelope>"
)
ENV_GET_TRANSPORT = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetTransportInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetTransportInfo></s:Body></s:Envelope>"
)
ENV_GET_POSITION = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetPositionInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetPositionInfo></s:Body></s:Envelope>"
)
# GetMediaInfo returns CurrentURI / CurrentURIMetaData — what was passed
# to the last SetAVTransportURI call. Distinct from GetPositionInfo's
# TrackURI: for queue playback CurrentURI is x-rincon-queue:..., TrackURI
# is the current queue item. Restoring to the queue (CurrentURI) is what
# resumes playback in the same source after a sound notification.
ENV_GET_MEDIA = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetMediaInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetMediaInfo></s:Body></s:Envelope>"
)
ENV_SEEK_REL_TIME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Seek xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><Unit>REL_TIME</Unit>"
    "<Target>{pos}</Target></u:Seek></s:Body></s:Envelope>"
)
ENV_SEEK_TRACK_NR = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Seek xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><Unit>TRACK_NR</Unit>"
    "<Target>{track}</Target></u:Seek></s:Body></s:Envelope>"
)
# Sonos S2 native announcement. Plays the clip on top of whatever's
# already playing — Sonos handles ducking + automatic resume.
# ClipType=CUSTOM with a StreamUrl tells the player to fetch and play
# our arbitrary audio file. AppId is a reverse-DNS identifier the
# player uses internally to track outstanding clips; the exact string
# doesn't affect playback. Priority=HIGH ensures the clip overrides
# any lower-priority audio.
ENV_LOAD_AUDIO_CLIP = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:LoadAudioClip xmlns:u="urn:schemas-sonos-com:service:AudioClip:1">'
    "<InstanceID>0</InstanceID>"
    "<AppId>com.gira.homeserver-sonos</AppId>"
    "<Name>{name}</Name>"
    "<ClipType>CUSTOM</ClipType>"
    "<Priority>HIGH</Priority>"
    "<StreamUrl>{url}</StreamUrl>"
    "</u:LoadAudioClip></s:Body></s:Envelope>"
)
ENV_SET_URI = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><CurrentURI>{uri}</CurrentURI>"
    "<CurrentURIMetaData>{meta}</CurrentURIMetaData></u:SetAVTransportURI>"
    "</s:Body></s:Envelope>"
)
ENV_SET_PLAY_MODE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetPlayMode xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><NewPlayMode>{mode}</NewPlayMode>"
    "</u:SetPlayMode></s:Body></s:Envelope>"
)
ENV_GET_TRANSPORT_SETTINGS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetTransportSettings xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetTransportSettings></s:Body></s:Envelope>"
)
# CurrentTransportActions is Sonos's "what transport buttons are currently
# available". Comma-separated list — typically "Play, Stop" for a radio
# stream, "Play, Stop, Pause, Seek, Next, Previous" for queue playback.
# Drives the *Allowed outputs so a Gira visualisation can grey out
# buttons that the player would reject right now.
ENV_GET_CURRENT_TRANSPORT_ACTIONS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetCurrentTransportActions xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetCurrentTransportActions></s:Body></s:Envelope>"
)

# BecomeCoordinatorOfStandaloneGroup — ungroups the player from whatever
# zone group it's currently in, making it a standalone coordinator.
ENV_STANDALONE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:BecomeCoordinatorOfStandaloneGroup xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID>"
    "</u:BecomeCoordinatorOfStandaloneGroup></s:Body></s:Envelope>"
)


# Queue management — needed to play containers (Spotify / Apple Music
# playlists, Sonos saved queues). For these, SetAVTransportURI with the
# raw container URI is NOT a valid transport target; Sonos requires:
#   RemoveAllTracksFromQueue → AddURIToQueue → SetAVTransportURI(queue) → Play
ENV_REMOVE_QUEUE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:RemoveAllTracksFromQueue xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:RemoveAllTracksFromQueue></s:Body></s:Envelope>"
)
ENV_ADD_URI = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:AddURIToQueue xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID>"
    "<EnqueuedURI>{uri}</EnqueuedURI>"
    "<EnqueuedURIMetaData>{meta}</EnqueuedURIMetaData>"
    "<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued>"
    "<EnqueueAsNext>0</EnqueueAsNext>"
    "</u:AddURIToQueue></s:Body></s:Envelope>"
)


# Container URI schemes that require queue-and-play (not direct
# SetAVTransportURI). Anything not matching these is treated as a direct
# stream / single-track URI and gets the existing direct-play path.
CONTAINER_URI_PREFIXES = (
    "x-rincon-cpcontainer:",   # Spotify / Apple Music / Amazon playlists & albums
    "file:///jffs/settings/savedqueues.rsq",  # Sonos saved queues (SQ:N)
    "x-rincon-playlist:",      # Internal Sonos playlists
)


def _is_container_uri(uri):
    if not uri:
        return False
    return any(uri.startswith(p) for p in CONTAINER_URI_PREFIXES)


def _is_group_join_uri(uri):
    """``x-rincon:RINCON_xxx`` — the URI scheme that joins a player to
    another player's zone group. Distinct from ``x-rincon-stream:`` /
    ``x-rincon-mp3radio:`` / ``x-rincon-cpcontainer:`` / ``x-rincon-queue:``
    / ``x-rincon-playlist:`` which look similar but mean entirely
    different things — those all start with ``x-rincon-`` (hyphen),
    only the bare ``x-rincon:`` (colon) is the group-join scheme.
    Used by `_action_start_radio` to skip the Play step: slaves inherit
    the master's transport state, calling Play would just error."""
    if not uri:
        return False
    return uri.startswith("x-rincon:") and not uri.startswith("x-rincon-")


# Sonos extends the standard UPnP transport-state alphabet with a
# ZPSTR_-prefixed family (BUFFERING, CONNECTING, PLAYING_TV, …). We
# strip the prefix AND title-case the whole value so the State output
# reads as "Playing" / "Paused" / "Buffering" rather than the raw
# ALL_CAPS shouting. A small explicit map covers the most common
# states so they get nicer forms (PAUSED_PLAYBACK -> "Paused" rather
# than "Paused playback", NO_MEDIA_PRESENT -> "No media", etc.); any
# unknown value falls back to "<First-letter-capital> <rest lower>".
_STATE_FRIENDLY = {
    "PLAYING":          "Playing",
    "PAUSED_PLAYBACK":  "Paused",
    "STOPPED":          "Stopped",
    "TRANSITIONING":    "Transitioning",
    "NO_MEDIA_PRESENT": "No media",
    "BUFFERING":        "Buffering",
    "CONNECTING":       "Connecting",
    "PLAYING_TV":       "Playing TV",
    "PLAYING_LINE_IN":  "Playing line-in",
}


def _normalize_state(raw):
    if not raw:
        return ""
    s = str(raw).strip()
    if s.startswith("ZPSTR_"):
        s = s[len("ZPSTR_"):]
    if s in _STATE_FRIENDLY:
        return _STATE_FRIENDLY[s]
    # Generic ALL_CAPS_WITH_UNDERSCORES -> "Title cased sentence" so
    # any future Sonos state we don't know about still looks friendly.
    return s.replace("_", " ").lower().capitalize()


def _friendly_title(raw):
    """Most track titles are real metadata ("Yesterday", "Hey Jude") and
    we want them through unchanged. But occasionally Sonos leaks a
    transport-state marker (ZPSTR_BUFFERING) into the <dc:title> field
    while a stream is connecting. Translate those the same way the
    State output is translated so the Title output stays readable."""
    if not raw:
        return ""
    s = str(raw).strip()
    if s.startswith("ZPSTR_") or s in _STATE_FRIENDLY:
        return _normalize_state(s)
    return s


# Schemes Sonos sometimes leaks into <dc:title> or <r:streamContent>
# before real ICY metadata arrives. None of these are user-friendly,
# so the LBS treats them as "no title" and falls back to the active
# preset name instead.
_URL_LIKE_TITLE_PREFIXES = (
    "http://",
    "https://",
    "x-rincon-mp3radio:",
    "x-sonosapi-stream:",
    "x-sonosapi-radio:",
    "x-sonosapi-hls:",
    "x-sonos-spotify:",
    "x-sonos-htastream:",
    "x-rincon-stream:",
    "x-rincon-cpcontainer:",
    "x-rincon-playlist:",
    "x-rincon-queue:",
    "x-rincon:",
    "file://",
)


def _is_url_like_title(s):
    """True if the value looks like a URI scheme rather than a
    human-readable title. Some radio streams report their stream
    URL in dc:title / streamContent (especially right after a
    connect, before ICY 'now playing' metadata arrives); the
    visualisation should show the preset name in that case."""
    if not s:
        return False
    lower = str(s).strip().lower()
    return lower.startswith(_URL_LIKE_TITLE_PREFIXES)


# Sonos PlayMode alphabet. We expose only shuffle (bool) + repeat-all
# (bool) on the input side because that's the user-facing pair; on the
# output side we surface ShuffleState / RepeatState the same way. The
# six raw modes Sonos accepts are these — decompose and recompose
# routines below map (shuffle, repeat) <-> raw mode.
_PLAY_MODE_TO_FLAGS = {
    "NORMAL":              (False, False),
    "REPEAT_ALL":          (False, True),
    "REPEAT_ONE":          (False, True),   # surfaced as RepeatState=1
    "SHUFFLE_NOREPEAT":    (True,  False),
    "SHUFFLE":             (True,  True),   # Sonos: shuffle + repeat-all
    "SHUFFLE_REPEAT_ONE":  (True,  True),
}


def play_mode_to_flags(mode):
    if not mode:
        return (False, False)
    return _PLAY_MODE_TO_FLAGS.get(str(mode).strip().upper(), (False, False))


def flags_to_play_mode(shuffle, repeat):
    """Compose a Sonos PlayMode from the two boolean flags we expose."""
    if shuffle and repeat:
        return "SHUFFLE"
    if shuffle:
        return "SHUFFLE_NOREPEAT"
    if repeat:
        return "REPEAT_ALL"
    return "NORMAL"


def parse_transport_actions(raw):
    """Sonos exposes a comma-separated "what transport actions are
    currently allowed" list — like "Play, Stop, Pause, Seek, Next,
    Previous" for queue playback, or just "Play, Stop" for a radio
    stream. Returns a dict with the booleans we surface as the *Allowed
    outputs.

    Shuffle/Repeat are not in the upstream list because they are
    settings rather than transport actions. We approximate "allowed"
    for them as "queue playback is in effect" — i.e. Next is allowed.
    That matches the user expectation: you can't shuffle a radio
    stream, but any queued source is shufflable / repeatable."""
    if raw is None:
        return {
            "play": False, "pause": False, "stop": False,
            "next": False, "prev": False,
            "shuffle": False, "repeat": False,
        }
    tokens = {t.strip().lower() for t in str(raw).split(",") if t.strip()}
    next_allowed = "next" in tokens
    return {
        "play":    "play"     in tokens,
        "pause":   "pause"    in tokens,
        "stop":    "stop"     in tokens,
        "next":    next_allowed,
        "prev":    "previous" in tokens,
        # Shuffle / Repeat make sense only when there's a queue to
        # navigate. Use Next-allowed as the proxy.
        "shuffle": next_allowed,
        "repeat":  next_allowed,
    }


_DEFAULT_ALLOWED = parse_transport_actions(None)


def extract_group_master_uuid(track_uri):
    """When a player is a *member* of a Sonos zone group its current
    transport URI is "x-rincon:RINCON_<master-uuid>". Returns the
    master's UUID, or '' for coordinator / standalone players."""
    if not track_uri:
        return ""
    if track_uri.startswith("x-rincon:"):
        rest = track_uri[len("x-rincon:"):]
        # Strip query / fragment in case Sonos appends one.
        for sep in ("?", "#"):
            i = rest.find(sep)
            if i >= 0:
                rest = rest[:i]
        return rest
    return ""


def _xml_escape(s):
    """Escape a string for inclusion as XML element content. The URI and
    metadata both go inside elements (not attributes) so this is enough."""
    if not s:
        return ""
    return (s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;")
             .replace("'", "&apos;"))


def _admin_modules(spec=None):
    """The Sonos Admin module copies in sys.modules, best first. There is
    normally one. Should there ever be more (an LBS update loaded next
    to the old copy), the copy that knows this player comes first, then
    the one whose block started last. Some lookups used to answer from
    whichever copy came first (tunables, preset numbers) while others
    skipped to a copy that knew the player, so one block could mix two
    registries."""
    found = []
    for mod_name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if "sonos_admin" in mod_name or "hsl3_22001" in mod_name:
            found.append(mod)
    if len(found) < 2:
        return found

    def score(mod):
        knows = 0
        if spec:
            fn = getattr(mod, "get_player_record", None)
            try:
                knows = 1 if callable(fn) and fn(spec) else 0
            except Exception:  # noqa: BLE001
                knows = 0
        try:
            ref = getattr(mod, "_admin_instance_ref", None) or {}
            live = 1 if ref.get("instance") is not None else 0
            at = float(ref.get("at") or 0.0)
        except Exception:  # noqa: BLE001
            live, at = 0, 0.0
        return (knows, live, at)
    found.sort(key=score, reverse=True)     # stable: ties keep load order
    return found


def _admin_player_record(spec):
    """Ask the Admin LBS for the full registry record for a player
    identified by spec (IP / MAC / UUID / custom name). Returns None
    when Admin isn't loaded or doesn't know this player."""
    if not spec:
        return None
    for mod in _admin_modules(spec):
        fn = getattr(mod, "get_player_record", None)
        if callable(fn):
            try:
                rec = fn(spec)
                if rec:
                    return rec
            except Exception:
                pass
    return None


def _lookup_group_via_admin(spec):
    """Ask the Admin LBS for a group preset record. Returns a dict
    {id, name, master, members} or None when Admin isn't loaded or the
    group doesn't exist. Used by LBS 22000 when its GroupPreset input
    fires to look up which players form the group."""
    if spec is None:
        return None
    for mod in _admin_modules(None):
        fn = getattr(mod, "get_group", None)
        if callable(fn):
            try:
                rec = fn(spec)
                if rec:
                    return rec
            except Exception:
                pass
    return None


def _admin_player_tunables(spec):
    """Effective per-player tunables (PollInterval / SubTimeout /
    HttpTimeout / CallbackBase). Layers any per-player overrides on
    top of the project-wide defaults. Falls back to an empty dict
    when the Admin LBS isn't on the canvas — `_reload_config` then
    uses the hard-coded floors (60 / 1800 / 5)."""
    for mod in _admin_modules(spec):
        fn = getattr(mod, "get_player_tunables", None)
        if callable(fn):
            try:
                d = fn(spec)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    return {}


def _admin_player_defaults():
    """Pull the Admin LBS's project-wide player tunable defaults.
    Kept for tests that exercise the global-fallback layer directly;
    runtime configuration goes through ``_admin_player_tunables``."""
    for mod in _admin_modules(None):
        fn = getattr(mod, "get_player_defaults", None)
        if callable(fn):
            try:
                d = fn()
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    return {}


def _admin_alarm_settings(spec, speaker_ip=None, kind="alarm"):
    """The Admin's settings for this player and kind of alarm ("alarm",
    "drill", "test"): ``{"volume", "soundId", "soundIndex", "soundName",
    "url"}`` ("url" of the sound, "" when there is none), or None
    without an Admin. The URL comes from the same Admin copy as the
    settings."""
    for mod in _admin_modules(spec):
        fn = getattr(mod, "get_alarm_settings", None)
        if not callable(fn):
            continue
        try:
            d = fn(spec) if kind == "alarm" else fn(spec, kind)
        except TypeError:
            # An Admin from before drill and test sounds: a drill plays
            # the alarm sound, a test has none.
            try:
                d = fn(spec) if kind == "drill" else None
            except Exception:  # noqa: BLE001
                continue
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(d, dict):
            continue
        d = dict(d)
        rec = _sound_record_from(mod, d["soundIndex"], speaker_ip) \
            if d.get("soundIndex") else None
        d["url"] = (rec or {}).get("url") or ""
        return d
    return None


def _admin_note_block(kind, token, spec, host, uuid, interval):
    """Tell the Admin that this block runs and which speaker its Host
    input names, for the player cards. Every Admin copy is told (there
    is normally one): whichever serves the page then knows. Best effort."""
    for mod in _admin_modules(None):
        fn = getattr(mod, "note_block", None)
        if callable(fn):
            try:
                fn(kind, token, spec, host, uuid, interval)
            except Exception:  # noqa: BLE001 — a report must never break a tick
                pass


def _lookup_station_via_admin(idx_or_name, player_spec=None):
    """If the Sonos Admin LBS is loaded, ask it for the full preset
    record (uri + metadata + name + index + scope). Returns None when
    Admin isn't present or doesn't know the preset. When
    ``player_spec`` is supplied per-player presets (slots 1..10) win
    over global library lookups; global presets shift to indices
    11..(10 + globalCount)."""
    for mod in _admin_modules(player_spec):
        fn = getattr(mod, "get_station", None)
        if callable(fn):
            try:
                try:
                    rec = fn(idx_or_name, player_spec)
                except TypeError:
                    # Older Admin without per-player presets.
                    rec = fn(idx_or_name)
                if rec and rec.get("uri"):
                    return rec
            except Exception:
                pass
    return None


def _sound_record_from(mod, idx_or_name, speaker_ip):
    """``{"name", "url"}`` of a sound in one Admin copy, or None."""
    get_url = getattr(mod, "get_sound_url", None)
    get_rec = getattr(mod, "get_sound", None)
    ref = getattr(mod, "_admin_instance_ref", None)
    if not (callable(get_url) and callable(get_rec) and ref):
        return None
    try:
        inst = ref.get("instance")
        if inst is None:
            return None
        port = getattr(inst, "listener_port", 0) or 0
        lan_ip = _get_local_lan_ip(speaker_ip)
        url = get_url(idx_or_name, lan_ip, port)
        if not url:
            return None
        rec = get_rec(idx_or_name) or {}
        return {"name": rec.get("name", ""), "url": url}
    except Exception:
        return None


def _admin_sound_record(idx_or_name, speaker_ip=None):
    """Resolve a sound index/name into ``{"name", "url"}`` so the
    Player can build a native AudioClip envelope (which carries both
    the StreamUrl and a display Name) without two Admin calls. Returns
    None when Admin isn't loaded, the sound doesn't exist, or the
    Admin HTTP server hasn't bound a port yet."""
    for mod in _admin_modules(None):
        rec = _sound_record_from(mod, idx_or_name, speaker_ip)
        if rec:
            return rec
    return None


def _admin_station_count(player_spec=None):
    """Total number of presets visible to this player. With
    ``player_spec``: PER_PLAYER_PRESET_SLOTS (10) plus the global
    library count. Without: just the global count (legacy). Returns
    0 when Admin isn't loaded so PresetNextPrev surfaces NO_PRESETS
    instead of dividing by zero."""
    for mod in _admin_modules(player_spec):
        fn = getattr(mod, "get_station_count", None)
        if callable(fn):
            try:
                try:
                    n = fn(player_spec)
                except TypeError:
                    n = fn()
                if isinstance(n, int):
                    return n
            except Exception:
                pass
    return 0


def _admin_station_indices(player_spec=None):
    """Sorted list of every CONFIGURED preset index for ``player_spec``.
    Used by PresetNextPrev so the cycle skips empty per-player slots —
    a player with slots 1 + 4 configured cycles 1 → 4 → 11 → 12 → ...
    and back. Returns [] when Admin isn't loaded."""
    for mod in _admin_modules(player_spec):
        fn = getattr(mod, "get_station_indices", None)
        if callable(fn):
            try:
                out = fn(player_spec)
                if isinstance(out, list):
                    return [int(i) for i in out]
            except Exception:
                pass
        # Fallback for older Admin without get_station_indices:
        # synthesize 1..count.
        cnt_fn = getattr(mod, "get_station_count", None)
        if callable(cnt_fn):
            try:
                try:
                    n = cnt_fn(player_spec)
                except TypeError:
                    n = cnt_fn()
                if isinstance(n, int) and n > 0:
                    return list(range(1, n + 1))
            except Exception:
                pass
    return []

SERVICE_PATHS = {
    "AVTransport":      "/MediaRenderer/AVTransport/Control",
    "RenderingControl": "/MediaRenderer/RenderingControl/Control",
    # Sonos S2's native announcement service. Plays a clip "on top of"
    # the current source — the player ducks / pauses music, plays the
    # notification, then resumes automatically. Equivalent to Home
    # Assistant's `play_media announce: true`. Older S1 hardware
    # doesn't expose this service, in which case `_action_play_sound`
    # falls back to the snapshot/restore code path.
    "AudioClip":        "/AudioClip/Control",
}
SERVICE_TYPES = {
    "AVTransport":      "urn:schemas-upnp-org:service:AVTransport:1",
    "RenderingControl": "urn:schemas-upnp-org:service:RenderingControl:1",
    "AudioClip":        "urn:schemas-sonos-com:service:AudioClip:1",
}
EVENT_PATHS = {
    "av": "/MediaRenderer/AVTransport/Event",
    "rc": "/MediaRenderer/RenderingControl/Event",
}
META_REJECT_CODES = {"714", "716", "402", "501", "800"}

# Port for the embedded NOTIFY listener. All instances share one listener
# bound on this port. If the port is unavailable, eventing is silently
# disabled and the module falls back to timer polling.
NOTIFY_PORT_DEFAULT = 8081

# Minimum time LastError stays visible before a healthy poll clears it.
ERROR_HOLD_S = 30

# Alarm input. While it is 1 the speaker is checked this often (an event
# from the speaker triggers a check sooner). Right after the alarm sound
# was started a STOPPED is "still loading", not "the clip ended", for
# ALARM_START_GRACE_S. After the alarm, volume and mute are put back:
# tried every 5 s for a minute, then once a minute, for up to a day.
ALARM_CHECK_S = 5
ALARM_START_GRACE_S = 4.0
ALARM_TRANSITION_MAX_S = 10.0  # TRANSITIONING longer than this: start the sound again
ALARM_RESTORE_FAST_TRIES = 12
ALARM_RESTORE_SLOW_S = 60
ALARM_RESTORE_GIVE_UP_S = 24 * 3600
ALARM_PASS_STUCK_S = 120       # a check this old no longer blocks the next
ALARM_VOLUME_DEFAULT = 60      # no Admin on the canvas
ALARM_VOLUME_RETRY_S = 60      # a volume the speaker keeps lower: set again this often
ALARM_META_MAX = 5000          # metadata kept to put the old source back
# A store keeps only its first 10,000 bytes across a restart on a
# HomeServer (cut short without an error): PersistedAlarm stays below.
ALARM_STORE_MAX = 9000
# The three alarm inputs, most important first: a real alarm always wins
# over a drill, a drill over a test message.
ALARM_INPUTS = ((1, "Alarm", "alarm"), (2, "AlarmDrill", "drill"), (3, "AlarmTest", "test"))
ALARM_KINDS = dict((mode, kind) for mode, _key, kind in ALARM_INPUTS)
# After an episode with only test messages the music that was playing
# continues; after an alarm or a drill (also one during a test) the
# speaker stays silent.
ALARM_RESUME_MODE = 3
# A speaker left silent after an alarm or drill plays its music on at a
# 1 on AlarmResume, this long after the alarm ended (memory only).
ALARM_RESUME_KEEP_S = 24 * 3600
# Commands the block ignores while the alarm is on.
_ALARM_LOCKED_INPUTS = (
    "Play", "Pause", "PlayPause", "Stop", "Next", "Prev", "NextPrev",
    "SetVolume", "VolUp", "VolDown", "VolUpDown", "SetMute", "MuteToggle",
    "SetShuffle", "SetRepeat", "StartRadio", "StartRadioName",
    "PresetNextPrev", "GroupPreset", "GroupPresetName", "Ungroup",
    "PlaySound", "AlarmResume",
)


def _slot(slots, key):
    """``slots[key]`` or None: an input or timer this build added is not
    in what an older caller (or a test) passes in."""
    try:
        return slots[key]
    except Exception:  # noqa: BLE001 — KeyError, or the SDK's own error
        return None


def _uri_path(uri):
    """Path of an http URL ("/sounds/snd_1/x.wav"); the value itself for
    anything else. The speaker may spell scheme / host differently from
    what was sent."""
    m = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*(/.*)$", uri or "")
    return m.group(1) if m else (uri or "")


def _is_admin_sound_uri(uri):
    """True for a clip from the Admin's Sounds library (the alarm sound,
    or a PlaySound clip)."""
    return bool(re.match(r"^https?://[^/]+/sounds/", uri or "", re.I))


def _restorable_source(uri):
    """True when ``uri`` may be put back after the alarm without
    sound coming out of the speaker: not a group join (it would join a
    group that may be playing) and not a live input (TV, line-in start
    playing by themselves)."""
    if not uri or _is_group_join_uri(uri) or _is_admin_sound_uri(uri):
        return False
    return not uri.startswith(("x-sonos-htastream:", "x-rincon-stream:"))


# ---------------------------------------------------------------------------
# Pure helpers (no framework calls — safely testable in isolation)
# ---------------------------------------------------------------------------

def normalize_radio_uri(uri):
    """Rewrite http(s):// to x-rincon-mp3radio:// for firmware-resilient
    direct-broadcast playback. Other schemes pass through unchanged."""
    if not uri:
        return uri
    if uri.startswith("http://"):
        return "x-rincon-mp3radio://" + uri[len("http://"):]
    if uri.startswith("https://"):
        return "x-rincon-mp3radio://" + uri[len("https://"):]
    return uri


_NUM_ENTITY = re.compile(r"&#(x[0-9A-Fa-f]{1,6}|[0-9]{1,7});")


def _num_entity_char(m):
    ref = m.group(1)
    try:
        cp = int(ref[1:], 16) if ref[0] in "xX" else int(ref)
        return chr(cp) if 0 < cp <= 0x10FFFF else m.group(0)
    except ValueError:
        return m.group(0)


def _number(value):
    """An input value as a float, or None for NaN, infinity or a
    non-number. A DPT 14 telegram can carry NaN or infinity, and int()
    of them raised in on_calc - for VolStep on every later telegram."""
    try:
        f = float(value if value is not None else 0)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _xml_text(resp):
    """Body of an XML answer as text. A Sonos sends UTF-8, but the
    device description comes as text/xml without a charset, which
    requests decodes as Latin-1: "K\u00fcche" turned into "K\u00c3\u00bcche"."""
    try:
        ctype = (resp.headers.get("Content-Type") or "").lower()
    except Exception:  # noqa: BLE001
        ctype = ""
    if "charset" not in ctype:
        try:
            raw = resp.content
            if isinstance(raw, bytes):
                return raw.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
    return resp.text


# ---------------------------------------------------------------------------
# HTTP to the speakers: a total deadline per call
# ---------------------------------------------------------------------------
# requests' timeout applies to each read only: a device that sent its
# answer - or just its headers - a byte a second held the call, and the
# poll, the command queue or the scan behind it, for as long as it liked.
# Calls to the speakers therefore use http.client, and one watchdog
# thread cuts the connection of a call that runs past its deadline.

HTTP_MAX_BYTES = 2 * 1024 * 1024   # a SOAP answer is a few KB to ~100 KB


class _HttpAnswer(object):
    """The parts of a requests.Response the callers use."""
    __slots__ = ("status_code", "headers", "content")

    def __init__(self, status_code, headers, content):
        self.status_code = status_code
        self.headers = headers          # case-insensitive .get()
        self.content = content

    @property
    def text(self):
        # A Sonos sends UTF-8, often without a charset in Content-Type.
        ctype = (self.headers.get("Content-Type") or "").lower()
        m = re.search(r'charset\s*=\s*"?([a-z0-9._-]+)', ctype)
        try:
            return self.content.decode(m.group(1) if m else "utf-8", "replace")
        except LookupError:
            return self.content.decode("utf-8", "replace")


class _HttpWatchdog(object):
    """Cuts the connection of every call past its deadline. One thread
    for all calls of this module copy; it ends after a minute without
    calls and is started again by the next one."""
    IDLE_EXIT_S = 60.0

    def __init__(self):
        self._cv = threading.Condition()
        self._calls = {}        # token -> (deadline, socket)
        self._cut = set()
        self._seq = 0
        self._thread = None
        self.cut_count = 0

    def watch(self, sock, deadline):
        # The socket, not the HTTPConnection: http.client drops
        # conn.sock once the answer has no length (read until close).
        with self._cv:
            self._seq += 1
            token = self._seq
            self._calls[token] = (deadline, sock)
            if self._thread is None or not self._thread.is_alive():
                t = threading.Thread(
                    target=self._loop, name="sonos-http-deadline", daemon=True)
                try:
                    t.start()
                    self._thread = t    # the loop waits for _cv until here
                except RuntimeError:
                    # No thread now: this call keeps its per-read
                    # timeout only; the next call tries again.
                    pass
            self._cv.notify()
            return token

    def done(self, token):
        """Forget the call; True when it was cut."""
        with self._cv:
            self._calls.pop(token, None)
            self._cv.notify()       # may be idle now
            if token in self._cut:
                self._cut.discard(token)
                return True
            return False

    def _loop(self):
        while True:
            expired = []
            with self._cv:
                now = time.monotonic()
                for token, (deadline, sock) in list(self._calls.items()):
                    if deadline <= now:
                        del self._calls[token]
                        self._cut.add(token)
                        expired.append(sock)
                if not expired:
                    if self._calls:
                        wait = min(d for d, _s in self._calls.values()) - now
                        self._cv.wait(max(0.01, wait))
                        continue
                    if not self._cv.wait(self.IDLE_EXIT_S) and not self._calls:
                        self._thread = None     # a minute without calls
                        return
                    continue
            for sock in expired:
                self.cut_count += 1
                try:
                    # Wakes the reading thread: its recv returns. A
                    # socket already closed raises (its fd is -1).
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:  # noqa: BLE001 - this thread must not die
                    pass


_http_watchdog = _HttpWatchdog()


def _http(method, url, body=None, headers=None, timeout=5.0, deadline_s=None,
          max_bytes=HTTP_MAX_BYTES):
    """One HTTP call to a device on the LAN. Returns an _HttpAnswer, or
    None when it failed, took longer than ``deadline_s`` in total
    (connect, headers and body; default 2 x timeout + 1 s) or was
    larger than ``max_bytes``. ``timeout``: seconds, or a (connect,
    read) pair as in requests."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port or 80
    except ValueError:
        return None
    if parts.scheme != "http" or not host:
        return None
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    if isinstance(timeout, (tuple, list)):
        connect_t, read_t = float(timeout[0]), float(timeout[1])
    else:
        connect_t = read_t = float(timeout)
    if deadline_s is None:
        deadline_s = connect_t + 2.0 * read_t + 1.0
    deadline = time.monotonic() + deadline_s
    conn = http.client.HTTPConnection(host, port, timeout=connect_t)
    try:
        conn.connect()          # bounded by its own (single) timeout
    except (OSError, http.client.HTTPException, ValueError):
        conn.close()
        return None
    conn.sock.settimeout(read_t)
    token = _http_watchdog.watch(conn.sock, deadline)
    answer = None
    try:
        sent = {"Connection": "close"}
        sent.update(headers or {})
        conn.request(method, path, body=body, headers=sent)
        resp = conn.getresponse()
        chunks, total = [], 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        content = _inflate_capped(b"".join(chunks),
                                  (resp.msg.get("Content-Encoding") or "").strip().lower(),
                                  max_bytes)
        if content is not None:
            answer = _HttpAnswer(resp.status, resp.msg, content)
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None
    finally:
        cut = _http_watchdog.done(token)
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return None if cut else answer


def _inflate_capped(raw, encoding, limit):
    """``raw`` as sent (Content-Encoding ``encoding``) decoded, or None
    when it is not readable or inflates past ``limit`` bytes."""
    if encoding in ("", "identity"):
        return raw
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return None
    # 47 = auto-detect a gzip or zlib header; -15 = raw deflate.
    for wbits in ((47,) if encoding != "deflate" else (47, -15)):
        try:
            out = zlib.decompressobj(wbits).decompress(raw, limit + 1)
        except zlib.error:
            continue
        return out if len(out) <= limit else None
    return None


def unescape_xml(s):
    if s is None:
        return ""
    s = (s.replace("&lt;", "<")
          .replace("&gt;", ">")
          .replace("&quot;", '"')
          .replace("&apos;", "'"))
    if "&#" in s:
        # Numeric references (&#39; in ICY stream titles, &#x2019; ...).
        s = _NUM_ENTITY.sub(_num_entity_char, s)
    return s.replace("&amp;", "&")


def extract_response_field(body, field):
    m = re.search(r"<{f}>([^<]*)</{f}>".format(f=re.escape(field)), body)
    return m.group(1) if m else None


def extract_soap_fault_code(body):
    m = re.search(r"<errorCode>(\d+)</errorCode>", body)
    return m.group(1) if m else None


def parse_notify(body):
    """Pull state/volume/mute/title/etc out of a Sonos LastChange envelope."""
    if not body:
        return {}
    # str.find, not a lazy regex: "<LastChange>" repeated without a
    # closing tag made ([\s\S]*?)</LastChange> rescan the rest of the
    # body from every occurrence; re holds the GIL, so that stalled
    # every logic module on the HomeServer for many seconds.
    start = body.find("<LastChange>")
    if start < 0:
        return {}
    end = body.find("</LastChange>", start)
    if end < 0:
        return {}
    inner = unescape_xml(body[start + len("<LastChange>"):end])
    out = {}
    t = re.search(r'<TransportState\s+val="([^"]+)"', inner)
    if t:
        out["state"] = t.group(1)
    pm = re.search(r'<CurrentPlayMode\s+val="([^"]+)"', inner)
    if pm:
        out["playMode"] = pm.group(1)
    ta = re.search(r'<CurrentTransportActions\s+val="([^"]*)"', inner)
    if ta:
        out["transportActions"] = unescape_xml(ta.group(1))
    v = re.search(r'<Volume\s+channel="Master"\s+val="(\d+)"', inner)
    if v:
        out["volume"] = int(v.group(1))
    mu = re.search(r'<Mute\s+channel="Master"\s+val="([01])"', inner)
    if mu:
        out["mute"] = mu.group(1) == "1"
    u = re.search(r'<CurrentTrackURI\s+val="([^"]*)"', inner)
    if u:
        out["trackUri"] = unescape_xml(u.group(1))
    md = re.search(r'<CurrentTrackMetaData\s+val="([^"]*)"', inner)
    if md:
        meta = unescape_xml(md.group(1))
        # Default every metadata-derived key to empty before pulling
        # individual fields. Radio streams legitimately have no
        # <dc:creator> / <upnp:album>; treating "tag absent" as
        # "value is empty" lets the caller blank stale Artist /
        # Album outputs when the track changes from a Spotify track
        # (which has those tags) to a radio stream (which doesn't).
        out["title"] = ""
        out["artist"] = ""
        out["album"] = ""
        out["albumArtURI"] = ""
        out["streamContent"] = ""
        t = re.search(r"<dc:title>([^<]*)</dc:title>", meta)
        if t:
            out["title"] = unescape_xml(t.group(1))
        a = re.search(r"<dc:creator>([^<]*)</dc:creator>", meta)
        if a:
            out["artist"] = unescape_xml(a.group(1))
        al = re.search(r"<upnp:album>([^<]*)</upnp:album>", meta)
        if al:
            out["album"] = unescape_xml(al.group(1))
        aa = re.search(r"<upnp:albumArtURI>([^<]*)</upnp:albumArtURI>", meta) \
             or re.search(r"<r:albumArtURI>([^<]*)</r:albumArtURI>", meta)
        if aa:
            out["albumArtURI"] = unescape_xml(aa.group(1))
        sc = re.search(r"<r:streamContent>([^<]*)</r:streamContent>", meta)
        if sc:
            out["streamContent"] = unescape_xml(sc.group(1))
    return out


def to_str(value):
    """Decode an HSL3 input value that may arrive as bytes or str."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("iso-8859-15")
        except Exception:
            return value.decode("utf-8", errors="replace")
    return str(value)


def to_iso_bytes(value):
    """Encode a Python string for an HSL3 string output."""
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return str(value).encode("iso-8859-15", "replace")


def _is_ip_literal(value):
    if not value:
        return False
    parts = str(value).split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(p) <= 255 for p in parts)
    except ValueError:
        return False


def resolve_host_spec(spec):
    """Map a Host input value to a usable IP address.

    Accepts an IPv4 literal (used as-is), a MAC address, a player name, or
    a Sonos UUID. The latter three are resolved by asking the Sonos Admin
    LBS (22001) via its module-level `resolve_host` function — found via
    sys.modules to avoid a hard import dependency. If no Admin module is
    loaded, only IP literals work (the old behaviour). Returns '' when
    resolution fails; the caller treats that as offline.
    """
    if not spec:
        return ""
    spec = str(spec).strip()
    if _is_ip_literal(spec):
        return spec
    # Try every loaded module whose name looks like the admin module.
    # LBS 22001 = Sonos Admin (combined Discover + Admin since v1.0).
    for mod in _admin_modules(spec):
        resolver = getattr(mod, "resolve_host", None)
        if callable(resolver):
            try:
                resolved = resolver(spec)
                if resolved:
                    return resolved
            except Exception:
                pass
    return ""


# ---------------------------------------------------------------------------
# Shared NOTIFY HTTP listener (class-level)
# ---------------------------------------------------------------------------

# One token per execution of this file. Servers live in a process-wide
# namespace (below) so a newer copy of the module - an LBS update loaded
# without a HomeServer restart - can stop the ones an older copy left
# running instead of sitting next to them on a fallback port.
_MODULE_TOKEN = object()


def _shared_servers():
    """role -> (module token, server), kept in sys.modules so it
    outlives a re-execution of this file."""
    ns = sys.modules.get("_sonos_lbs_shared")
    if ns is None:
        ns = sys.modules.setdefault("_sonos_lbs_shared",
                                    types.ModuleType("_sonos_lbs_shared"))
    servers = getattr(ns, "servers", None)
    if servers is None:
        servers = ns.servers = {}
    return servers


def _retire_foreign_server(role):
    """Stop a server of ``role`` that an older copy of this module left
    running: it runs the old code against the old copy's data, and it
    holds the port the new copy should be on. Returns True when one was
    stopped."""
    servers = _shared_servers()
    entry = servers.get(role)
    if not entry or entry[0] is _MODULE_TOKEN:
        return False
    servers.pop(role, None)
    srv = entry[1]

    def stop():
        try:
            srv.shutdown()      # waits for the accept loop (<= 0.5 s)
        except Exception:  # noqa: BLE001
            pass
    t = threading.Thread(target=stop, name="sonos-retire", daemon=True)
    t.start()
    t.join(2.0)
    try:
        srv.server_close()
    except Exception:  # noqa: BLE001
        pass
    return True


def _register_server(role, server):
    _shared_servers()[role] = (_MODULE_TOKEN, server)


_listener_lock = threading.Lock()
_listener_started = False
_listener_port = None
# Handles to the running listener so the watchdog can tell live from
# dead and tear a dead one down cleanly before rebinding. The listener
# is CLASS-LEVEL (one per LogicModule) so a crash takes down event
# delivery for EVERY player in the project at once — this is why we
# need a watchdog here even more than for the admin HTTP server.
_listener_server = None
_listener_thread = None
_listener_logger = None
_listener_rebinds = 0
_listener_last_crash = ""
# Maps the player's *routing key* (raw Host input — typically a UUID like
# RINCON_xxx) to its LogicModule instance. Using the spec rather than the
# resolved IP keeps event delivery working across DHCP renumbering: the
# subscription URL embeds the spec, the listener routes by the spec, and
# the IP can change underneath without the listener's mapping going stale.
_instances_by_host = {}
_UNSET = object()
# Real AVTransport / RenderingControl events are a few KB (long
# metadata ~100 KB at most). Python reserves the whole Content-Length
# as soon as the read starts, so this cap times the handler cap below
# bounds the listener's memory.
NOTIFY_MAX_BODY = 256 * 1024


class _BoundedNotifyServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on concurrent handler threads.
    The listener is shared by every Player block in the HomeServer's
    Python process: a device that opens connections and trickles them
    (or a burst far beyond what 200 speakers send) must not be able to
    spawn threads until that process runs out of memory. Above the cap
    the accept loop waits briefly, then drops the connection; the
    speaker retries or the next poll catches up."""
    daemon_threads = True
    MAX_HANDLERS = 64
    # A group of 100 speakers changing track sends 100 NOTIFYs at
    # once; the default listen backlog (5) drops most of them.
    request_queue_size = 128
    # One address may hold this many handlers at once: a device that
    # trickles a byte every 29 s on 64 connections otherwise kept every
    # handler busy and no speaker's event got through. A speaker sends
    # its events one after the other.
    PER_IP_MAX = 8

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(self.MAX_HANDLERS)
        self._per_ip = {}
        self._per_ip_lock = threading.Lock()
        self.dropped = 0
        self.dropped_per_ip = 0
        super().__init__(*a, **kw)

    def _take_ip(self, ip):
        with self._per_ip_lock:
            n = self._per_ip.get(ip, 0)
            if n >= self.PER_IP_MAX:
                return False
            self._per_ip[ip] = n + 1
            return True

    def _give_ip(self, ip):
        with self._per_ip_lock:
            n = self._per_ip.get(ip, 0) - 1
            if n > 0:
                self._per_ip[ip] = n
            else:
                self._per_ip.pop(ip, None)

    def process_request(self, request, client_address):
        ip = (client_address[0] if client_address else "") or ""
        if not self._take_ip(ip):
            self.dropped_per_ip += 1
            self.shutdown_request(request)
            return
        if not self._slots.acquire(timeout=2.0):
            self._give_ip(ip)
            self.dropped += 1
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            self._give_ip(ip)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
            self._give_ip((client_address[0] if client_address else "") or "")

    def handle_error(self, request, client_address):
        return  # speakers hang up all the time; nothing worth printing


class _NotifyHandler(BaseHTTPRequestHandler):
    """Handles NOTIFY callbacks. URL format: /upnp/<routing-key>/<service>."""

    # Socket timeout per connection. The stdlib default (None) lets a
    # client that disappears mid-request (sleeping phone, dropped Wi-Fi,
    # port scanner) hold a handler thread forever; over months those
    # pile up. 30 s is far above any real request on the LAN.
    timeout = 30

    def do_NOTIFY(self):  # noqa: N802 — UPnP uses this method name
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            # Real Sonos events are a few KB (queue/metadata ~100 KB at
            # most). A bogus or hostile Content-Length must not make the
            # listener allocate/await gigabytes.
            if length < 0 or length > NOTIFY_MAX_BODY:
                self.send_response(413)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                return
            body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
            parts = self.path.strip("/").split("/")
            # Expect ["upnp", "<routing-key>", "<service>"]
            if len(parts) >= 3 and parts[0] == "upnp":
                # The key may contain characters that the subscriber URL-
                # encoded (e.g. colons in a MAC). Decode before lookup.
                host = urllib.parse.unquote(parts[1])
                service = parts[2]
                instance = _instances_by_host.get(host)
                if instance is not None:
                    src = self.client_address[0] if self.client_address else ""
                    instance._dispatch_notify(service, body,
                                              self.headers.get("SID", ""), src)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception:
            # Never let the listener thread die on a malformed callback.
            try:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception:
                pass

    def log_message(self, format, *args):  # silence stderr noise
        return


def _notify_serve_until_dead(server):
    """Wrap serve_forever so any exception that escapes BaseHTTPServer
    (FD exhaustion in accept(), OOM in a worker, anything else the stdlib
    doesn't catch) is recorded instead of causing a silent thread exit.
    The watchdog in _ensure_listener_alive then rebinds."""
    global _listener_last_crash
    try:
        server.serve_forever()
    except Exception as exc:  # noqa: BLE001
        _listener_last_crash = "{}: {}".format(type(exc).__name__, str(exc)[:120])
        if _listener_logger is not None:
            try:
                _listener_logger.error(
                    "Sonos NOTIFY listener crashed: %s: %s",
                    type(exc).__name__, exc,
                )
            except Exception:
                pass


def _ensure_listener_started(preferred_port, logger=None):
    """Start the shared NOTIFY listener if not already running. Returns the
    bound port number, or None if binding failed. Idempotent — a live
    listener is left alone, a dead one gets re-bound on the same port so
    event delivery recovers without a HomeServer reboot.

    The listener is CLASS-LEVEL (shared across every LogicModule in the
    project). BaseHTTPServer can silently exit its serve loop on certain
    socket errors — same failure mode we fixed for the admin HTTP
    server. Without this watchdog every speaker in the project would
    stop receiving NOTIFY events the moment that happened, and only a
    HomeServer restart would bring them back. That's exactly the
    months-without-restart regression we're defending against.
    """
    global _listener_started, _listener_port, _listener_server
    global _listener_thread, _listener_logger, _listener_rebinds
    with _listener_lock:
        if logger is not None:
            _listener_logger = logger
        # Fast path: already up and the thread is still alive.
        if _listener_started and _listener_thread is not None \
                and _listener_thread.is_alive():
            return _listener_port
        # Thread died under us (or was never started). Tear down whatever
        # is left of the old server socket so we don't leak the FD.
        if _listener_server is not None:
            was_crash = _listener_started  # distinguishes rebind from first-start
            try:
                _listener_server.shutdown()
            except Exception:
                pass
            try:
                _listener_server.server_close()
            except Exception:
                pass
            _listener_server = None
            _listener_thread = None
            if was_crash:
                _listener_rebinds += 1
                if _listener_logger is not None:
                    try:
                        _listener_logger.warning(
                            "Sonos NOTIFY listener thread died — "
                            "rebinding (rebind #%d)", _listener_rebinds,
                        )
                    except Exception:
                        pass
        if not _listener_started:
            # An older copy of this module may still hold 8081.
            _retire_foreign_server("player_notify")
        # Prefer the port we were running on so existing Sonos
        # subscriptions still deliver to the right URL after a rebind.
        if _listener_port:
            candidates = [_listener_port, preferred_port,
                          preferred_port + 1, preferred_port + 2, 0]
        else:
            candidates = [preferred_port, preferred_port + 1,
                          preferred_port + 2, 0]
        for port in candidates:
            try:
                # ThreadingHTTPServer: Sonos fires NOTIFYs in parallel —
                # with a single-threaded HTTPServer a slow callback
                # (big queue-update, OS-blocked thread) queues all
                # other callbacks behind it, and if the Sonos device
                # doesn't get a 200 back inside its own timeout it
                # drops the subscription server-side. Events then stop
                # for THAT speaker while the thread is still "alive",
                # so the watchdog doesn't catch it. Threading makes
                # each callback independent.
                server = _BoundedNotifyServer(("0.0.0.0", port), _NotifyHandler)
            except OSError:
                continue
            actual_port = server.server_address[1]
            t = threading.Thread(
                target=_notify_serve_until_dead,
                args=(server,),
                name="sonos-notify-listener",
                daemon=True,
            )
            t.start()
            _listener_started = True
            _listener_port = actual_port
            _listener_server = server
            _listener_thread = t
            _register_server("player_notify", server)
            return actual_port
        return None


def _ensure_listener_alive(preferred_port, logger=None):
    """Called from every player's tick. Fast path returns immediately
    when the listener thread is alive; otherwise rebinds. Same contract
    as _ensure_listener_started but intended for periodic health checks
    rather than one-shot startup."""
    return _ensure_listener_started(preferred_port, logger=logger)


def _get_local_lan_ip(target=None):
    """Best-effort LAN IP detection without resolving hostnames.

    With ``target`` (the speaker's IP) this is the HomeServer address
    the speaker can reach back to — right on a HomeServer with two
    network ports, and on an isolated LAN without default gateway,
    where routing towards 8.8.8.8 fails. No packet is sent: a UDP
    connect only selects the route. Returns 127.0.0.1 if everything
    fails — events will not work but control still does."""
    for dest in ((target, 1400), ("8.8.8.8", 80)):
        if not dest[0]:
            continue
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(dest)
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    return ip
            finally:
                s.close()
        except (OSError, ValueError):
            continue
    return "127.0.0.1"


# ===========================================================================
# Mandatory class
# ===========================================================================

class _SerialRunner:
    """Runs one block's commands strictly in arrival order on a single
    worker thread.

    One thread per command (the old model) let a slider's 30 -> 35 -> 40
    reach the speaker in network-timing order (final volume 35), let
    three quick VolUp presses all read the same "20" and set "22", and
    let threads pile up behind an unreachable speaker for months.

    - ``key``: a newer command with the same key replaces a still-
      pending one and moves to the back (a slider only sends its last
      position, and order relative to other commands is preserved).
    - ``merge``: an (amount, make_fn) pair. When the last command in
      line is still waiting and has the same key, the amount is added
      to it instead of queuing another one (three VolUp telegrams while
      the speaker answers become one +6 call). Only the last one in
      line, so the order relative to other commands stays as given.
    - At most MAX_PENDING commands wait; beyond that the oldest is
      dropped (an offline speaker can't absorb a flood anyway).
    - A command that waited longer than MAX_WAIT_S is dropped instead
      of run: after a speaker hung for a minute, twenty stale presses
      (pause, volume) used to be carried out one after the other.
    - The worker exits after IDLE_EXIT_S without work and is restarted
      on the next command, so idle blocks hold no thread.
    """

    MAX_PENDING = 20
    MAX_WAIT_S = 30.0
    IDLE_EXIT_S = 60.0

    def __init__(self, run, name, on_drop=None, on_stale=None):
        self._run = run
        self._name = name
        self._on_drop = on_drop
        # Called on the worker thread (not in node context) for each
        # command dropped as stale; on_drop runs in submit (on_calc).
        self._on_stale = on_stale
        self._cv = threading.Condition()
        self._q = []          # [(key, fn, merge bucket or None, queued at)]
        self._thread = None
        self.dropped = 0

    def submit(self, fn, key=None, merge=None):
        dropped = False
        with self._cv:
            bucket = None
            if merge is not None:
                if self._q and self._q[-1][0] == key and self._q[-1][2] is not None:
                    self._q[-1][2][0] += merge[0]
                    # The newest press counts for how long it waited.
                    self._q[-1] = self._q[-1][:3] + (time.monotonic(),)
                    return
                bucket = [merge[0]]
                fn = merge[1](bucket)
            elif key is not None:
                self._q = [item for item in self._q if item[0] != key]
            if len(self._q) >= self.MAX_PENDING:
                self._q.pop(0)
                self.dropped += 1
                dropped = True
            self._q.append((key, fn, bucket, time.monotonic()))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._loop, name=self._name, daemon=True)
                self._thread.start()
            self._cv.notify()
        if dropped and self._on_drop is not None:
            try:
                self._on_drop()
            except Exception:
                pass

    def pending(self):
        with self._cv:
            return len(self._q)

    def clear(self):
        """Drop every command still waiting (the one running finishes)."""
        with self._cv:
            self._q = []

    def _loop(self):
        me = threading.current_thread()
        while True:
            with self._cv:
                deadline = time.monotonic() + self.IDLE_EXIT_S
                while not self._q:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if self._thread is me:
                            self._thread = None
                        return
                    self._cv.wait(remaining)
                _key, fn, _bucket, queued_at = self._q.pop(0)
                stale = time.monotonic() - queued_at > self.MAX_WAIT_S
                if stale:
                    self.dropped += 1
            if stale:
                if self._on_stale is not None:
                    try:
                        self._on_stale()
                    except Exception:
                        pass
                continue
            try:
                self._run(fn)
            except Exception:
                pass  # _run is _run_safely; never let the worker die


class LogicModule:

    def __init__(self, hsl3):
        self.fw = hsl3
        self.logger = hsl3.get_logger()
        self.debug = None
        # Identifies this block in the Admin's list of running blocks.
        self._block_token = "%012x" % random.getrandbits(48)

        # Per-instance state — survives across on_calc / on_timer cycles.
        self._host_spec = ""
        self._host = ""
        self._sid_av = ""
        self._sid_rc = ""
        self._sub_av_exp = 0.0
        self._sub_rc_exp = 0.0
        # Renew at the next tick although the expiry is not near (speaker
        # back after an outage, or a change no event reported). A flag,
        # not a zeroed expiry: a 5xx answer to that renewal must still
        # see the real expiry and keep the subscription.
        self._renew_av_now = False
        self._renew_rc_now = False
        self._last_state = ""
        self._last_volume = -1
        self._last_mute = None
        self._last_title = ""
        self._last_artist = ""
        self._last_album = ""
        self._last_album_art = ""
        self._last_zone_name = ""
        self._last_shuffle = False
        self._last_repeat = False
        self._last_group_master = ""  # raw RINCON_xxx master UUID; "" when coordinator
        # Transport-actions snapshot drives the *Allowed outputs (PlayAllowed,
        # PauseAllowed, …). Starts all-false so a not-yet-polled player shows
        # every button as unavailable rather than incorrectly allowing them.
        self._last_allowed = dict(_DEFAULT_ALLOWED)
        self._uuid = ""           # Sonos RINCON UUID — needed to build queue URI
        # Identity verification state. self._last_verified_host holds
        # the IP that we last confirmed (via device_description.xml's
        # <UDN>) actually belongs to the player this instance is bound
        # to. _tick_work re-verifies whenever self._host changes under
        # it so a DHCP IP-swap can't cause the block to start acting on
        # a different speaker. See _verify_host_identity.
        self._last_verified_host = ""
        self._verified_at = 0.0
        self._unresolved_ticks = 0
        # Events alive? When the last event of each subscription came
        # in, and what the previous poll saw (see _check_events_alive).
        self._notify_av_at = 0.0
        self._notify_rc_at = 0.0
        self._prev_poll = None
        self._error_at = 0.0  # monotonic time LastError was last set; 0 = clear
        # Preset-dispatch generation counter. on_calc bumps it for
        # each new preset request (StartRadio / StartRadioName /
        # PresetNextPrev); the worker captures the value at dispatch
        # time and bails if a newer request has overtaken it. The
        # lock serialises preset workers so two SOAP sequences never
        # interleave — important when a slow-to-complete Join preset
        # is followed by a rapid Next press to a different preset.
        self._preset_version = 0
        self._preset_lock = threading.Lock()
        # Ordered command execution (see _SerialRunner) + a guard so a
        # slow poll (speaker hanging on every request) can't stack ticks.
        self._serial = _SerialRunner(
            self._run_safely, "sonos-player-cmd",
            on_drop=self._note_cmd_dropped,
            # Stale drops happen on the worker thread: outputs and the
            # debug page only from node context.
            on_stale=lambda: self.fw.run_in_context(self._note_cmd_dropped, ()))
        self._tick_lock = threading.Lock()
        # Per poll thread: .active while a tick runs, .cut once one of
        # its calls to this speaker got no answer in time (see _soap).
        self._poll_tls = threading.local()
        # S1 sound fallback (snapshot → clip → restore). _sound_gen
        # identifies the newest clip; _sound_snapshot is the state from
        # BEFORE the first of a run of back-to-back clips, so a second
        # clip doesn't snapshot (and later "restore") the first clip.
        self._sound_gen = 0
        self._sound_snapshot = None
        self._sound_snapshot_ver = 0
        self._sound_lock = threading.Lock()
        # One sound worker per block; the newest PlaySound request waits
        # in _sound_request (latest wins) - see _request_sound.
        self._sound_request = None
        self._sound_worker_busy = False
        # Marquee scroll state for the long text outputs. Keyed by
        # output name. Each entry has the full text, the current
        # scroll position, and the last view actually emitted (SBC
        # at the marquee level). Zero max length means "no scrolling,
        # emit the full text" — see _publish_text.
        self._max_text_length = 0
        self._marquee_armed = False
        self._marquee_state = {
            key: {"text": "", "pos": 0, "last_view": None}
            for key in (
                "Title", "Artist", "Album",
                "ActiveStationName", "ZoneName",
                "GroupInfo", "LastError",
            )
        }
        self._active_station = 0
        self._active_station_name = ""
        # Cleared on the first SOAP fault for SetRelativeVolume.
        self._relative_volume_ok = True
        # S1 clip fallback: how long a STOPPED right after Play is taken
        # for "still buffering" rather than "clip finished".
        self._clip_start_grace_s = 8.0
        self._online = False
        self._poll_interval_s = 60
        self._renew_threshold_s = 300  # renew when < this remaining
        self._sub_timeout_s = 1800
        self._http_timeout_s = 5
        self._vol_step = 2
        self._out_cache = {}
        self._peer_cache = {}      # other speaker ip -> (uuid, verified at)
        self._peer_lock = threading.Lock()
        # Requested-but-unconfirmed values (echo suppression must compare
        # against what we asked for, not what the speaker last reported).
        self._want_volume = None
        self._want_mute = None
        self._want_shuffle = None
        self._want_repeat = None
        # Last time NOTIFY / a command result updated transport state;
        # a poll that started earlier must not overwrite it.
        self._state_event_at = 0.0
        # PresetNextPrev presses not yet applied (+n / -n) and the
        # preset they count from.
        self._pending_steps = 0
        self._step_base = 0
        self._step_burst = False
        # A preset job got past its first check (posted "Loading", may
        # have sent SOAP) since the current burst began.
        self._burst_touched = False
        self._callback_base = ""
        self._callback_auto = True     # derived from LAN IP + listener port
        self._sub_callback_base = ""   # callback the current SIDs deliver to
        self._reachable = None         # last tick's poll result (worker side)
        self._notify_port = NOTIFY_PORT_DEFAULT
        # Alarm inputs (see _alarm_input). _alarm_flags is what each of
        # Alarm, AlarmDrill and AlarmTest asks for, _alarm_mode the one
        # that wins (0 = none, see ALARM_INPUTS) and _alarm_on whether
        # there is one; _alarm_gen changes with every switch so a check
        # that began before it knows it is out of date. _alarm_restore is
        # the speaker's state from before (volume, mute, source, playing,
        # track and position), also in the PersistedAlarm store, until it
        # has been put back. _alarm_worst is the most important mode since
        # that state was kept (lowest number; 0 = none): only after test
        # messages alone does the music continue (ALARM_RESUME_MODE).
        self._alarm_flags = dict((mode, False) for mode in ALARM_KINDS)
        self._alarm_mode = 0
        self._alarm_worst = 0
        # (state from before, monotonic time it was left silent): what a
        # 1 on AlarmResume plays on; _alarm_resume_wanted: AlarmResume
        # came while the speaker was still being put back.
        self._alarm_resumable = None
        self._alarm_resume_wanted = False
        self._alarm_on = False
        self._alarm_gen = 0
        self._alarm_restore = None
        self._alarm_lock = threading.Lock()
        self._alarm_token = None         # the check that runs now
        self._alarm_busy_since = 0.0     # monotonic; 0 = no check runs
        self._alarm_again = False        # check once more when it ends
        self._alarm_confirmed = False    # AlarmActive is 1
        self._alarm_note = ""            # LastError written for this alarm
        self._alarm_timer_armed = False
        self._alarm_restore_tries = 0
        self._alarm_restore_since = 0.0
        # Worker side, each tagged with the alarm it belongs to.
        self._alarm_ungrouped = -1       # gen whose first check left the group
        self._alarm_started = (-1, 0.0, 0)   # (gen, monotonic, starts unseen)
        self._alarm_vol_kept = (-1, None, 0.0)   # (gen, volume the speaker kept, when)
        self._alarm_transition = (-1, 0.0)       # (gen, TRANSITIONING since)

    # ----- HSL3 entry points -----------------------------------------------

    def on_init(self, inputs, store):
        self.debug = self.fw.create_debug_section()
        self.debug.set("Notifies received", 0)
        self.debug.set("Status polls", 0)
        self.debug.set("Subscribe attempts", 0)
        self.debug.set("Last error", "-")
        self.debug.set("Commands dropped", 0)
        self.debug.set("Ticks skipped", 0)

        self._reload_config(inputs)
        # Restore the last-known active preset from the retentive store
        # so the visualisation still shows what the speaker was playing
        # before the HomeServer reboot. The store carries a small JSON
        # object {"idx": N, "name": "..."} so the index AND the display
        # name both come back without having to re-resolve through Admin
        # (which may still be initialising). The outputs are published
        # immediately; a stale entry simply gets overwritten by the
        # first preset trigger or the next NOTIFY.
        self._restore_active_preset(store)
        # A restart during an alarm: the state from before it.
        self._load_alarm_state(store)
        # Register under the spec (raw Host input) — typically a UUID — so
        # the NOTIFY routing key stays stable across IP changes.
        self._register_route()

        # Start the NOTIFY listener (idempotent — only first call binds).
        # Debug key is "Notify port" (not "Listener port") so it doesn't
        # collide with the Admin block's HTTP listener key in the shared
        # sonos_bridge debug section — the HS web UI merges debug values
        # across instances by key.
        bound = _ensure_listener_started(self._notify_port, logger=self.logger)
        if bound is not None:
            self._notify_port = bound
            self.debug.set("Notify port", float(bound))
        else:
            self.logger.warning("Could not bind NOTIFY listener; eventing disabled")
            # debug.set only accepts int/float/str — never bytes.
            self.debug.set("Notify port", "disabled")

        # Best-effort synchronous ZoneName from the Admin registry so the
        # output isn't blank for the first 5 s until the Tick HTTP fetch
        # completes. Admin lookup is just dict access — safe in node
        # context. If Admin isn't loaded the output stays empty until the
        # tick worker runs the HTTP fallback.
        rec = _admin_player_record(self._host_spec)
        if rec and rec.get("zoneName"):
            self._last_zone_name = rec["zoneName"]
            self._publish_text("ZoneName", self._last_zone_name)

        # First tick after a short delay so HS finishes initialising,
        # spread at random over up to a minute: with 100+ Player blocks
        # all starting at boot, a fixed delay made every block poll and
        # subscribe in the same second — and, with equal intervals,
        # again every interval from then on.
        self.fw.set_timer("Tick", 5 + random.randint(0, min(60, self._poll_interval_s)))
        self._report_block()
        # Marquee timer: armed only while some text actually scrolls
        # (_ensure_marquee), not 1/s per block for nothing.
        self._marquee_armed = False
        self._ensure_marquee()

        # Alarm still on when the HomeServer starts: sound right away.
        # Off with a state left to put back (the alarm ended while the
        # HomeServer was down): put it back.
        for mode, key, _kind in ALARM_INPUTS:
            slot = _slot(inputs, key)
            self._alarm_flags[mode] = slot is not None and bool(_number(slot.value))
        if any(self._alarm_flags.values()):
            self._alarm_apply()
        elif self._alarm_restore is not None:
            self._alarm_restore_since = time.monotonic()
            self._debug_alarm("restoring")
            self._arm_alarm_timer()
            self._alarm_kick()

    def on_calc(self, inputs):
        prev_spec = self._host_spec
        self._reload_config(inputs)
        if self._host_spec != prev_spec:
            # Re-register under the new routing key (the new spec value).
            if prev_spec and _instances_by_host.get(prev_spec) is self:
                _instances_by_host.pop(prev_spec, None)
            self._register_route()
            # Invalidate everything learned about the old speaker:
            # subscriptions, its UUID (the identity gate would reject
            # the new one forever; playlist presets would target the
            # old queue), the verified IP and its now/playing state.
            self._drop_subscriptions()
            self._uuid = ""
            self._last_verified_host = ""
            self._reachable = None
            self._sub_callback_base = ""
            self._want_volume = self._want_mute = None
            self._want_shuffle = self._want_repeat = None
            self._last_volume = -1
            self._last_mute = None
            self._last_shuffle = self._last_repeat = False
            self._pending_steps = 0
            self._step_burst = False
            self._last_title = self._last_artist = self._last_album = ""
            self._last_album_art = ""
            self._last_group_master = ""
            self._relative_volume_ok = True
            with self._peer_lock:
                self._peer_cache.clear()
            # Commands still waiting were meant for the old speaker.
            self._serial.clear()
            self._alarm_host_changed()

        # Before the Host check: an alarm that comes in while the speaker
        # cannot be found yet still starts as soon as it can. All three
        # first, then one switch (two inputs can change at once).
        alarm_changed = False
        for mode, key, _kind in ALARM_INPUTS:
            slot = _slot(inputs, key)
            if slot is not None and slot.changed:
                self._alarm_flags[mode] = bool(_number(slot.value))
                alarm_changed = True
        if alarm_changed:
            self._alarm_apply()

        if not self._host:
            self._write_error("NO_HOST_CONFIGURED")
            return

        if self._alarm_on:
            # The speaker belongs to the alarm until the input is 0
            # again: no command may stop the sound or turn it down.
            if inputs["Resubscribe"].changed and inputs["Resubscribe"].value != 0:
                self._resubscribe_now()
            ignored = sum(1 for k in _ALARM_LOCKED_INPUTS
                          if getattr(_slot(inputs, k), "changed", False))
            if ignored and self.debug is not None:
                self.debug.inc("Commands ignored (alarm)", ignored)
            return

        resume = _slot(inputs, "AlarmResume")
        if resume is not None and resume.changed and _number(resume.value):
            self._alarm_resume_request()

        # Edge-triggered controls.
        if inputs["Play"].changed and inputs["Play"].value != 0:
            self._run_control_threaded(self._action_play)
        if inputs["Pause"].changed and inputs["Pause"].value != 0:
            self._run_control_threaded(self._action_pause)
        if inputs["Stop"].changed and inputs["Stop"].value != 0:
            self._run_control_threaded(self._action_stop)
        if inputs["Next"].changed and inputs["Next"].value != 0:
            self._run_control_threaded(self._action_next)
        if inputs["Prev"].changed and inputs["Prev"].value != 0:
            self._run_control_threaded(self._action_previous)

        # SetVolume / SetMute / SetShuffle / SetRepeat are commonly
        # wired to the same KNX group address as their matching status
        # output (Volume / Mute / ShuffleState / RepeatState) — Gira
        # QuadClient slider widgets do this by default. Suppress the
        # SOAP dispatch when the requested value already matches the
        # last known player state; that's the echo from our own
        # output write rather than a real user request. Combined with
        # the SBC guard on the output side this fully breaks the
        # feedback loop.
        if inputs["SetVolume"].changed:
            # Rounded: DPT 5.001 delivers 32.94 for the 33 this block
            # sent out; truncated it came back as a command for 32.
            num = _number(inputs["SetVolume"].value)
            level = max(0, min(100, int(round(num)))) if num is not None else None
            ref = self._want_volume if self._want_volume is not None else self._last_volume
            if level is not None and level != ref:
                self._want_volume = level
                self._run_wanted("volume", level, lambda v=level: self._action_set_volume(v))

        if inputs["VolUp"].changed and inputs["VolUp"].value != 0:
            self._run_merged("volstep", +self._vol_step, self._volume_step_job)
        if inputs["VolDown"].changed and inputs["VolDown"].value != 0:
            self._run_merged("volstep", -self._vol_step, self._volume_step_job)
        # One 1-bit group address for both directions (DPT 1.007 "Step":
        # 1 = louder, 0 = quieter; note DPT 1.008 Up/Down is the other
        # way round: 0 = up). Each write dispatches
        # one step of size VolStep. Saves the integrator a pair of helper
        # logic blocks that would otherwise route Up to VolUp and Down to
        # VolDown.
        if inputs["VolUpDown"].changed:
            delta = +self._vol_step if inputs["VolUpDown"].value else -self._vol_step
            self._run_merged("volstep", delta, self._volume_step_job)

        if inputs["SetMute"].changed:
            mute = inputs["SetMute"].value != 0
            # Loop suppression — see SetVolume comment above.
            ref = self._want_mute if self._want_mute is not None else self._last_mute
            if ref is None or bool(ref) != mute:
                self._want_mute = mute
                self._run_wanted("mute", mute, lambda m=mute: self._action_set_mute(m))
        if inputs["MuteToggle"].changed and inputs["MuteToggle"].value != 0:
            self._run_merged("mutetoggle", 1, self._mute_toggle_job)

        # Shuffle / Repeat-All — two booleans the user sets independently
        # but Sonos exposes only as a combined PlayMode enum. We compose
        # the new mode from the latest desired (shuffle, repeat) pair,
        # taking the current internal state for the input that didn't
        # change this cycle so toggling one doesn't accidentally reset
        # the other.
        if inputs["SetShuffle"].changed or inputs["SetRepeat"].changed:
            # Compose from the REQUESTED flags: SetShuffle=1 then
            # SetRepeat=1 while the first is in flight must not send
            # REPEAT_ALL with shuffle off.
            cur_shuffle = (self._want_shuffle if self._want_shuffle is not None
                           else bool(self._last_shuffle))
            cur_repeat = (self._want_repeat if self._want_repeat is not None
                          else bool(self._last_repeat))
            new_shuffle = (bool(inputs["SetShuffle"].value)
                           if inputs["SetShuffle"].changed else cur_shuffle)
            new_repeat = (bool(inputs["SetRepeat"].value)
                          if inputs["SetRepeat"].changed else cur_repeat)
            # Loop suppression — same idea as SetVolume above.
            if new_shuffle != cur_shuffle or new_repeat != cur_repeat:
                self._want_shuffle, self._want_repeat = new_shuffle, new_repeat
                self._run_wanted(
                    "playmode", (new_shuffle, new_repeat),
                    lambda s=new_shuffle, r=new_repeat: self._action_set_play_mode(s, r))

        # Start a radio station from the admin's central library OR from
        # the per-player StationNUri inputs. Two routes:
        #   - StartRadio     (number) selects by preset number
        #   - StartRadioName (string) selects by name (case-insensitive)
        # Every preset dispatch bumps the version BEFORE the worker
        # is spawned, so even rapid fire (PresetNextPrev mashed) gives
        # each dispatch a strictly-monotonic generation tag. The
        # worker bails if its tag is no longer the latest.
        if inputs["StartRadio"].changed:
            idx = int(_number(inputs["StartRadio"].value) or 0)
            if idx > 0:
                self._pending_steps = 0
                self._step_burst = False
                v = self._bump_preset_version()
                self._run_control_threaded(
                    lambda i=idx, ver=v: self._action_start_radio(i, version=ver),
                    key="preset",
                )
        if inputs["StartRadioName"].changed:
            name = to_str(inputs["StartRadioName"].value).strip()
            if name:
                self._pending_steps = 0
                self._step_burst = False
                v = self._bump_preset_version()
                self._run_control_threaded(
                    lambda n=name, ver=v: self._action_start_radio(n, version=ver),
                    key="preset",
                )

        # Group presets — dispatch by index or name.
        if inputs["GroupPreset"].changed:
            idx = int(_number(inputs["GroupPreset"].value) or 0)
            if idx > 0:
                self._run_control_threaded(lambda i=idx: self._action_group_form(i))
        if inputs["GroupPresetName"].changed:
            gname = to_str(inputs["GroupPresetName"].value).strip()
            if gname:
                self._run_control_threaded(lambda g=gname: self._action_group_form(g))

        # Ungroup — make THIS player a standalone coordinator.
        if inputs["Ungroup"].changed and inputs["Ungroup"].value != 0:
            self._run_control_threaded(self._action_ungroup)

        if inputs["Resubscribe"].changed and inputs["Resubscribe"].value != 0:
            self._resubscribe_now()

        # Value-driven toggles. Unlike the rising-edge Play / Pause /
        # Next / Prev / StartRadio inputs above, these dispatch on
        # *any* change of value — pattern-matched to a single KNX 1-bit
        # group address. Each value carries its own action so the input
        # works equally well for "0 = pause / 1 = play" buttons in a
        # visualisation and for two-state KNX switches.
        if inputs["PlayPause"].changed and not self._is_playing_echo(inputs["PlayPause"].value):
            if inputs["PlayPause"].value:
                self._run_control_threaded(self._action_play)
            else:
                self._run_control_threaded(self._action_pause)
        if inputs["NextPrev"].changed:
            if inputs["NextPrev"].value:
                self._run_control_threaded(self._action_next)
            else:
                self._run_control_threaded(self._action_previous)
        if inputs["PresetNextPrev"].changed:
            direction = 1 if inputs["PresetNextPrev"].value else -1
            # Quick presses coalesce into one worker run; count them so
            # 3× Next moves three presets, counted from where the burst
            # started.
            if not self._step_burst:
                # First press of a burst: count from the preset that is
                # active now (later presses would see the "Loading"
                # one). The flag, not the count, marks the burst —
                # Next + Prev sums to 0 while the burst is still open.
                self._step_burst = True
                self._step_base = self._active_station
                self._burst_touched = False
            self._pending_steps += direction
            v = self._bump_preset_version()
            self._run_control_threaded(
                lambda n=self._pending_steps, b=self._step_base, ver=v:
                    self._action_step_preset(n, version=ver, base=b),
                key="preset",
            )

        # PlaySound — write the number of a sound in the
        # Admin library. Sound playback snapshots the current state,
        # plays the clip via Sonos's standard SetAVTransportURI + Play,
        # then restores whatever was playing before (preset / queue /
        # radio, position, volume, mute, transport state).
        if inputs["PlaySound"].changed:
            idx = int(_number(inputs["PlaySound"].value) or 0)
            if idx > 0:
                self._request_sound(idx)

    def on_timer(self, timer):
        if timer["Tick"].changed:
            # Re-arm first: if anything below raised, a Tick that was
            # never re-armed would stop polling for good.
            self.fw.set_timer("Tick", self._poll_interval_s)
            # Pick up Admin changes (poll interval, manual callback URL,
            # marquee length) and an Admin that initialised after this
            # block — a Player without input telegrams never runs
            # on_calc again.
            armed = self._poll_interval_s
            try:
                self._reload_tunables(compute_auto=False)
            except Exception:  # noqa: BLE001 — keep the poll loop alive
                pass
            if self._poll_interval_s != armed:
                self.fw.set_timer("Tick", self._poll_interval_s)
            self._report_block()
            self._ensure_marquee()      # marquee length may have changed
            self._run_detached(self._tick_guarded)
        if timer["Marquee"].changed:
            # 1 Hz scroll for any text output that exceeds the
            # configured max length. Runs in node context.
            self._marquee_armed = False
            self._marquee_tick()
            self._ensure_marquee()
        alarm = _slot(timer, "Alarm")
        if alarm is not None and alarm.changed:
            self._alarm_timer_armed = False
            self._alarm_on_timer()

    # ----- Public API used by the shared NOTIFY listener -------------------

    def _dispatch_notify(self, service, body, sid="", src_ip=None):
        """Called from the listener thread when a NOTIFY arrives for this host."""
        # Only events of the subscription we hold. Others — made with a
        # speaker that has since lost this IP, replaced by a
        # resubscribe, or not from a speaker at all (anything on the
        # network can POST to the listener; the routing key is no
        # secret) — would put another room's or made-up state on the
        # outputs. While a SUBSCRIBE is in flight there is no SID yet;
        # its initial event may arrive before the response is read:
        # then only the speaker's own address is accepted.
        own = {"av": self._sid_av, "rc": self._sid_rc}.get(service, "")
        sid = (sid or "").strip()
        if own:
            ok = sid == own
        else:
            ok = src_ip is None or (bool(src_ip) and src_ip == self._host)
        if not ok:
            if self.debug is not None:
                self.fw.run_in_context(self._note_foreign_notify, ())
            return
        if service == "av":
            self._notify_av_at = time.monotonic()
        elif service == "rc":
            self._notify_rc_at = time.monotonic()
        parsed = parse_notify(body)
        if not parsed:
            return
        self.fw.run_in_context(self._apply_notify_parsed, (parsed,))

    def _register_route(self):
        """Route NOTIFYs for our Host spec to this instance. Two Player
        blocks with the same Host share one routing key: only the last
        one would get events (the other runs on polls). Noted on the
        debug page rather than LastError: after a project reload the
        previous instance of this very block can still be registered."""
        if not self._host_spec:
            return
        other = _instances_by_host.get(self._host_spec)
        if (other is not None and other is not self
                and getattr(other, "_host_spec", None) == self._host_spec
                and self.debug is not None):
            try:
                self.debug.set("Duplicate Host", str(self._host_spec))
            except Exception:
                pass
        _instances_by_host[self._host_spec] = self

    def _note_foreign_notify(self):
        if self.debug is not None:
            self.debug.inc("Notifies ignored (old SID)")

    def _apply_notify_parsed(self, parsed):
        """Runs in node context — safe to call set_output."""
        if self.debug is not None:
            self.debug.inc("Notifies received")
        self._online = True
        self._state_event_at = time.monotonic()
        if "state" in parsed:
            self._last_state = _normalize_state(parsed["state"])
        if "playMode" in parsed:
            self._last_shuffle, self._last_repeat = play_mode_to_flags(parsed["playMode"])
        if "volume" in parsed:
            self._last_volume = parsed["volume"]
        if "mute" in parsed:
            self._last_mute = parsed["mute"]
        self._settle_wants()
        # parse_notify guarantees that when a CurrentTrackMetaData
        # block was found, the title / artist / album / albumArtURI
        # keys are all present (possibly empty). Always overwrite
        # so the previous track's Artist doesn't leak when going
        # from a Spotify track (rich metadata) to a radio stream
        # (no <dc:creator>/<upnp:album>). _resolve_title picks the
        # best label between streamContent (radio "now playing"),
        # dc:title, and the active preset name — rejecting any
        # URL-shaped value Sonos may have leaked.
        if "title" in parsed or "streamContent" in parsed:
            self._last_title = self._resolve_title(
                parsed.get("title", ""),
                parsed.get("streamContent", ""),
                parsed.get("trackUri"),
            )
        if "artist" in parsed:
            self._last_artist = parsed["artist"]
        if "album" in parsed:
            self._last_album = parsed["album"]
        if "albumArtURI" in parsed:
            self._last_album_art = self._absolute_album_art(parsed["albumArtURI"])
        if "trackUri" in parsed:
            self._last_group_master = extract_group_master_uuid(parsed["trackUri"])
        if "transportActions" in parsed:
            self._last_allowed = parse_transport_actions(parsed["transportActions"])
        self._publish_outputs()
        if self._alarm_on:
            # The clip ended, someone paused or turned it down: check now
            # rather than at the next Alarm timer.
            self._alarm_kick()

    # ----- Config / input reading ------------------------------------------

    def _reload_config(self, inputs):
        self._host_spec = to_str(inputs["Host"].value).strip()
        # Resolve the spec (IP, MAC, name, UUID) to a current IP via the
        # admin registry. Falls back to using the spec literally if it
        # looks like an IP (admin not present).
        resolved = resolve_host_spec(self._host_spec)
        self._host = resolved or (self._host_spec if _is_ip_literal(self._host_spec) else "")
        self._vol_step = max(1, min(100, int(_number(inputs["VolStep"].value) or 2)))
        self._reload_tunables()

    def _report_block(self):
        """For the Admin's player cards: this block runs, for this speaker."""
        _admin_note_block("player", self._block_token, self._host_spec,
                          self._host, self._uuid, self._poll_interval_s)

    def _reload_tunables(self, compute_auto=True):
        # Tunables (PollInterval / SubTimeout / HttpTimeout /
        # CallbackBase) live entirely in the Admin: a project-wide
        # default plus an optional per-player override stored on the
        # player record. The Player block has no inputs for them —
        # the integrator edits the values in the Admin web UI.
        tunables = _admin_player_tunables(self._host_spec)
        self._poll_interval_s = max(10, int(tunables.get("pollInterval") or 60))
        self._http_timeout_s  = max(2,  int(tunables.get("httpTimeout")  or 5))
        # Renewal is checked on the poll tick only, so a subscription
        # must outlive two ticks and be renewed one tick early; with a
        # long PollInterval (or a short SubTimeout) it otherwise lapsed
        # between ticks and events were missing part of the time.
        tick = self._poll_interval_s + 2 * self._http_timeout_s + 10
        self._sub_timeout_s   = max(60, int(tunables.get("subTimeout") or 1800),
                                    2 * tick + 60)
        self._renew_threshold_s = max(30, self._sub_timeout_s // 6, tick)
        self._max_text_length = max(0, int(tunables.get("marqueeMaxLength") or 0))
        cb = (tunables.get("callbackBase") or "").strip().rstrip("/")
        was_auto = self._callback_auto
        self._callback_auto = not cb
        if not cb:
            if not compute_auto and was_auto and self._callback_base:
                return      # the tick keeps the auto URL current
            cb = "http://{}:{}".format(_get_local_lan_ip(self._host), self._notify_port)
        self._callback_base = cb

    # ----- Action wrappers -------------------------------------------------

    def _bump_preset_version(self):
        """Increment and return the preset-dispatch generation counter.
        Called from on_calc (node context) before spawning a worker;
        the worker captures the returned value and treats any later
        bump as a signal that its request has been superseded."""
        self._preset_version += 1
        return self._preset_version

    def _preset_still_current(self, version):
        """True when the worker still holds the latest preset
        intention. Workers call this before every SOAP and before
        every state-mutating output so a fast Next-press sequence
        doesn't leave the integration with a stale ActiveStationName
        or a Join half-applied on top of a now-stale preset."""
        return version is None or version == self._preset_version

    def _run_control_threaded(self, fn, key=None):
        """Queue a control action for the block's command worker, so
        on_calc never blocks on HTTP and commands reach the speaker in
        the order they were given. ``key`` coalesces value commands
        (volume, mute, play mode, preset): only the newest pending one
        is sent."""
        self._serial.submit(fn, key)

    def _run_merged(self, key, amount, make_fn):
        """Queue an additive command (volume step, mute toggle); see
        _SerialRunner ``merge``. make_fn(bucket) returns the command,
        which reads bucket[0] (the summed amount) when it runs."""
        self._serial.submit(None, key=key, merge=(amount, make_fn))

    def _volume_step_job(self, bucket):
        return lambda: self._action_adjust_volume(bucket[0])

    def _mute_toggle_job(self, bucket):
        # Two toggles that waited together cancel out.
        return lambda: self._action_toggle_mute() if bucket[0] % 2 else None

    def _run_detached(self, fn):
        """Own thread, outside the command order — for work that may
        take minutes (S1 sound clip wait) or must not wait behind
        commands (poll tick, resubscribe)."""
        t = threading.Thread(target=self._run_safely, args=(fn,), daemon=True)
        t.start()

    def _resubscribe_now(self):
        # The old subscriptions are cancelled on the speaker first:
        # dropping them only here left each press one more pair
        # sending events into the void until they expired.
        old = (self._sid_av, self._sid_rc)
        self._drop_subscriptions()
        self._run_detached(lambda o=old: self._resubscribe_guarded(o))

    def _resubscribe_guarded(self, old=("", "")):
        # Shares the tick's lock: a tick renewing at the same moment
        # would otherwise create a second pair of subscriptions, one of
        # which is then orphaned on the speaker.
        if not self._tick_lock.acquire(timeout=60):
            return      # the next tick subscribes (SIDs are cleared)
        try:
            # Also whatever the tick holds now: a renewal that was in
            # flight when the button was pressed put the old SID back
            # (or the tick made a fresh pair after the clear). Cancelled
            # only for the old ones would leave a SID here that the
            # speaker no longer knows - no events for up to 25 minutes.
            current = (self._sid_av, self._sid_rc)
            self._drop_subscriptions()
            for short, a, b in zip(("av", "rc"), old, current):
                for sid in {a, b}:
                    if sid:
                        self._upnp("UNSUBSCRIBE", EVENT_PATHS[short], {"SID": sid})
            self._maintain_subscriptions()
        finally:
            self._tick_lock.release()

    def _tick_guarded(self):
        if not self._tick_lock.acquire(blocking=False):
            # Previous poll still busy (speaker hanging); skip this one
            # instead of stacking another thread on top of it.
            self.fw.run_in_context(self._note_tick_skipped, ())
            return
        self._poll_tls.active, self._poll_tls.cut = True, False
        try:
            self._tick_work()
        finally:
            self._poll_tls.active = False
            self._tick_lock.release()

    def _run_wanted(self, key, value, fn):
        """Queue a SetVolume / SetMute / play-mode command whose value is
        remembered as "wanted" until confirmed. Whatever happens to it
        (success, SOAP fault, offline speaker) the marker is resolved
        afterwards — a marker left behind suppressed every later input
        with the same value."""
        def run():
            try:
                fn()
            finally:
                self.fw.run_in_context(self._want_done, (key, value))
        self._run_control_threaded(run, key=key)

    def _want_done(self, key, value):
        """Command for ``key`` finished. If its value is still the wanted
        one it was not confirmed (failed): drop the marker and re-send
        the speaker's real value so a slider sharing the group address
        jumps back to the truth instead of showing the rejected value."""
        if key == "volume" and self._want_volume == value:
            self._want_volume = None
            self._republish("Volume")
        elif key == "mute" and self._want_mute == value:
            self._want_mute = None
            self._republish("Mute")
        elif key == "playmode" and (self._want_shuffle, self._want_repeat) == tuple(value):
            self._want_shuffle = self._want_repeat = None
            self._republish("ShuffleState", "RepeatState")

    def _settle_wants(self):
        """An event / poll that reports exactly the wanted value confirms
        it (the command's own result may still be on its way)."""
        if self._want_volume is not None and self._want_volume == self._last_volume:
            self._want_volume = None
        if self._want_mute is not None and self._last_mute is not None \
                and self._want_mute == bool(self._last_mute):
            self._want_mute = None
        if self._want_shuffle is not None and \
                (self._want_shuffle, self._want_repeat) == (bool(self._last_shuffle),
                                                             bool(self._last_repeat)):
            self._want_shuffle = self._want_repeat = None

    def _republish(self, *keys):
        for k in keys:
            self._out_cache.pop(k, None)
        self._publish_outputs()

    def _note_cmd_dropped(self):
        # The queue overflowed (speaker unreachable for a while): any
        # wanted value may belong to a dropped command. Forget them and
        # show the speaker's real values again.
        if (self._want_volume, self._want_mute, self._want_shuffle) != (None, None, None):
            self._want_volume = self._want_mute = None
            self._want_shuffle = self._want_repeat = None
            self._republish("Volume", "Mute", "ShuffleState", "RepeatState")
        self._pending_steps = 0
        self._step_burst = False
        if self.debug is not None:
            try:
                self.debug.set("Commands dropped", int(self._serial.dropped))
            except Exception:
                pass

    def _note_tick_skipped(self):
        if self.debug is not None:
            try:
                self.debug.inc("Ticks skipped")
            except Exception:
                pass

    def _run_safely(self, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — log everything
            try:
                self.logger.exception("Control action failed: %s", exc)
            except Exception:
                pass
            self.fw.run_in_context(self._write_error, ("EXCEPTION: {}".format(exc),))

    # ----- HTTP / SOAP -----------------------------------------------------

    def _soap(self, service, action, envelope, host=None):
        # host lets an action address another speaker (group members)
        # without touching self._host, which other worker threads read.
        if host is None:
            target = self._host
            # Identity gate for every command, not just the tick: on_calc
            # re-resolves self._host, so a KNX press right after a DHCP
            # swap would otherwise reach the wrong room before the next
            # tick notices.
            if not self._gate_host(target):
                if self._host == target:
                    self._host = ""
                return False, "", "HOST_IDENTITY_MISMATCH"
        else:
            target = host
        poll = host is None and getattr(self._poll_tls, "active", False)
        if poll and self._poll_tls.cut:
            # This poll already waited out a time limit on this speaker:
            # don't wait out one more for every remaining read.
            return False, "", "UNREACHABLE"
        url = "http://{}:1400{}".format(target, SERVICE_PATHS[service])
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": '"{}#{}"'.format(SERVICE_TYPES[service], action),
        }
        resp = _http("POST", url, envelope.encode("utf-8"), headers,
                     timeout=self._http_timeout_s)
        if resp is None:
            if poll:
                self._poll_tls.cut = True
            return False, "", "UNREACHABLE"
        body = _xml_text(resp)
        if 200 <= resp.status_code < 300:
            return True, body, ""
        code = extract_soap_fault_code(body) or "HTTP_{}".format(resp.status_code)
        return False, body, code

    def _upnp(self, method, path, headers):
        """SUBSCRIBE / UNSUBSCRIBE (custom HTTP methods)."""
        url = "http://{}:1400{}".format(self._host, path)
        resp = _http(method, url, None, headers, timeout=self._http_timeout_s)
        if resp is None:
            return None, {}
        return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}

    # ----- Other speakers (group coordinator, group members) ---------------

    def _peer_ok(self, ip, uuid):
        """True when ``ip`` currently is the speaker ``uuid``. Addresses
        of other speakers come from the Admin registry, which only a
        discovery scan refreshes; after a DHCP swap a stale entry would
        point at another room. Results are cached for 5 minutes."""
        if not ip or not uuid:
            return False
        now = time.monotonic()
        with self._peer_lock:
            hit = self._peer_cache.get(ip)
        if hit and hit[0] == uuid and now - hit[1] < 300:
            return True
        xml = self._fetch_device_xml(ip)
        m = re.search(r"<UDN>uuid:([A-Za-z0-9_-]+)</UDN>", xml or "")
        # Up to 16 checks run side by side (_verify_peers): every
        # access to the shared cache under the lock.
        with self._peer_lock:
            if not m or m.group(1) != uuid:
                self._peer_cache.pop(ip, None)
                return False
            if ip not in self._peer_cache and len(self._peer_cache) >= 256:
                # Drop the oldest entry (a full clear made a big group
                # re-check every speaker on the next press).
                cache = self._peer_cache
                del cache[min(cache, key=lambda k: cache[k][1])]
            self._peer_cache[ip] = (uuid, now)
        return True

    PARALLEL_MAX = 16

    def _parallel(self, fn, items, default=None):
        """{item: fn(item)}, calls running side by side on at most
        PARALLEL_MAX threads (this one included) — a "whole school"
        group of 150 rooms must not start 150 threads at once. An item
        that raised, or had not finished when the deadline passed,
        maps to ``default``."""
        items = list(dict.fromkeys(items))
        res = {}
        lock = threading.Lock()
        todo = list(items)

        def worker():
            while True:
                with lock:
                    if not todo:
                        return
                    item = todo.pop(0)
                try:
                    val = fn(item)
                except Exception:  # noqa: BLE001
                    val = default
                with lock:
                    res[item] = val
        n = min(self.PARALLEL_MAX, len(items))
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(n - 1)]
        for t in threads:
            t.start()
        if n:
            worker()
        rounds = -(-len(items) // max(1, n))
        deadline = time.monotonic() + rounds * (self._http_timeout_s + 1) + 2
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        with lock:
            todo[:] = []        # stragglers past the deadline take no more
            return {i: res.get(i, default) for i in items}

    def _verify_peers(self, pairs):
        """Set of the (ip, uuid) pairs that pass _peer_ok, checked in
        parallel."""
        todo = [p for p in pairs if p[0] and p[1]]
        res = self._parallel(lambda p: self._peer_ok(*p), todo, default=False)
        return {p for p, good in res.items() if good}

    def _coordinator_host(self):
        """IP of the group coordinator when this player is a group
        member, else None (= this player). Play / Pause / Next / play
        mode on a member are refused by Sonos ("not coordinator"), so
        they must go to the coordinator — pressing Pause in the kitchen
        pauses the group it is in, as in the Sonos app."""
        master = self._last_group_master
        if not master:
            return None
        rec = _admin_player_record(master) or {}
        ip = rec.get("ip") or ""
        if ip and ip != self._host and self._peer_ok(ip, master):
            return ip
        return None

    def _transport(self, action, envelope):
        coord = self._coordinator_host()
        if coord:
            return self._soap("AVTransport", action, envelope, host=coord)
        return self._soap("AVTransport", action, envelope)

    # ----- Control actions (run in worker threads) --------------------------

    def _action_play(self):
        ok, _body, err = self._transport("Play", ENV_PLAY)
        if ok:
            self.fw.run_in_context(self._mark_state, ("PLAYING",))
        else:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_pause(self):
        ok, _body, err = self._transport("Pause", ENV_PAUSE)
        if ok:
            self.fw.run_in_context(self._mark_state, ("PAUSED_PLAYBACK",))
        else:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_stop(self):
        ok, _body, err = self._transport("Stop", ENV_STOP)
        if ok:
            self.fw.run_in_context(self._mark_state, ("STOPPED",))
        else:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_next(self):
        ok, _body, err = self._transport("Next", ENV_NEXT)
        if not ok:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_previous(self):
        ok, _body, err = self._transport("Previous", ENV_PREV)
        if not ok:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_set_volume(self, level):
        level = max(0, min(100, int(level)))
        ok, _body, err = self._soap(
            "RenderingControl", "SetVolume", ENV_SET_VOLUME.format(level=level)
        )
        if ok:
            self.fw.run_in_context(self._mark_volume, (level,))
        else:
            self.fw.run_in_context(self._write_error, (err,))

    def _get_volume_blocking(self):
        ok, body, _err = self._soap("RenderingControl", "GetVolume", ENV_GET_VOLUME)
        if not ok:
            return None
        raw = extract_response_field(body, "CurrentVolume")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _action_adjust_volume(self, delta):
        delta = int(delta)
        if delta == 0:
            return      # merged steps that cancelled out
        if self._relative_volume_ok:
            ok, body, err = self._soap(
                "RenderingControl", "SetRelativeVolume",
                ENV_SET_RELATIVE_VOLUME.format(delta=delta))
            if ok:
                try:
                    new = int(extract_response_field(body, "NewVolume"))
                except (TypeError, ValueError):
                    new = None
                if new is not None:
                    self.fw.run_in_context(self._mark_volume, (max(0, min(100, new)),))
                return
            if not (err or "").isdigit():
                # Offline, wrong speaker, HTTP error: not a verdict on
                # SetRelativeVolume.
                self.fw.run_in_context(self._write_error, (err or "SET_VOLUME_FAILED",))
                return
            # SOAP fault: firmware without SetRelativeVolume. Use the
            # two-step path from now on.
            self._relative_volume_ok = False
        current = self._get_volume_blocking()
        if current is None:
            self.fw.run_in_context(self._write_error, ("GET_VOLUME_FAILED",))
            return
        self._action_set_volume(current + delta)

    def _action_set_mute(self, mute):
        ok, _body, err = self._soap(
            "RenderingControl", "SetMute", ENV_SET_MUTE.format(mute="1" if mute else "0")
        )
        if ok:
            self.fw.run_in_context(self._mark_mute, (bool(mute),))
        else:
            self.fw.run_in_context(self._write_error, (err,))

    def _action_toggle_mute(self):
        ok, body, err = self._soap("RenderingControl", "GetMute", ENV_GET_MUTE)
        if not ok:
            self.fw.run_in_context(self._write_error, (err,))
            return
        current = extract_response_field(body, "CurrentMute") == "1"
        self._action_set_mute(not current)

    def _action_set_play_mode(self, shuffle, repeat):
        mode = flags_to_play_mode(bool(shuffle), bool(repeat))
        envelope = ENV_SET_PLAY_MODE.format(mode=mode)
        ok, _body, err = self._transport("SetPlayMode", envelope)
        if ok:
            self.fw.run_in_context(self._mark_play_mode, (bool(shuffle), bool(repeat)))
        else:
            self.fw.run_in_context(self._write_error, (err or "SET_PLAY_MODE_FAILED",))

    def _get_play_mode_blocking(self):
        """Read CurrentPlayMode from GetTransportSettings. Returns the
        raw mode string ("NORMAL" / "REPEAT_ALL" / …) or None on failure."""
        ok, body, _err = self._soap(
            "AVTransport", "GetTransportSettings", ENV_GET_TRANSPORT_SETTINGS
        )
        if not ok:
            return None
        return extract_response_field(body, "PlayMode")

    def _get_transport_actions_blocking(self):
        """Read CurrentTransportActions. Returns the raw comma-separated
        string ("Play, Stop, Pause, Seek, Next, Previous") or None on
        failure."""
        ok, body, _err = self._soap(
            "AVTransport", "GetCurrentTransportActions",
            ENV_GET_CURRENT_TRANSPORT_ACTIONS,
        )
        if not ok:
            return None
        return extract_response_field(body, "Actions")

    def _play_via_queue(self, uri, metadata, active_idx, active_name="", version=None):
        """Queue-and-play path for container URIs (playlist / album /
        Sonos saved queue). The standard Sonos sequence is:

            RemoveAllTracksFromQueue       (start with an empty queue)
            AddURIToQueue(uri, metadata)   (load the container)
            SetAVTransportURI(queue_uri)   (switch transport to queue)
            Play

        queue_uri is "x-rincon-queue:<this-player's-UUID>#0" — Sonos
        won't accept a relative form, so we need the player's UUID.
        Cached in self._uuid (fetched from Admin or device XML).

        ``version`` is the preset-dispatch generation tag — this
        method is multi-SOAP so a fast preset-switching sequence
        could otherwise leave the queue half-built. We check the
        tag before each SOAP and bail when superseded; the next
        action's _play_via_queue (or whichever branch fires) will
        rebuild the queue from scratch."""
        uuid = self._resolve_uuid()
        if not uuid:
            if self._preset_still_current(version):
                self.fw.run_in_context(self._write_error, ("PLAYLIST_NO_UUID",))
            return

        # If this player is currently a slave (its transport follows
        # another player via x-rincon:UUID), queue operations are
        # either rejected or silently no-op — the slave doesn't own
        # the playing queue. Detach first via
        # BecomeCoordinatorOfStandaloneGroup so the queue dance below
        # operates on this player's own (empty) queue and the
        # subsequent SetAVTransportURI(x-rincon-queue:UUID#0) switch
        # actually plays. Idempotent on non-slaves, so safe to call
        # unconditionally; we gate on _last_group_master only to skip
        # the wasted SOAP when we're already standalone.
        if self._last_group_master:
            self._soap(
                "AVTransport", "BecomeCoordinatorOfStandaloneGroup",
                ENV_STANDALONE,
            )
            # Optimistic clear so a chained second action this cycle
            # doesn't try to detach again. The next NOTIFY confirms.
            self._left_group()
            if not self._preset_still_current(version):
                return

        # Step 1: clear the existing queue. Best-effort — some Sonos
        # firmware variants return an empty 200 even on a previously
        # empty queue, so we don't treat a 'fault' here as fatal.
        self._soap("AVTransport", "RemoveAllTracksFromQueue", ENV_REMOVE_QUEUE)
        if not self._preset_still_current(version):
            return

        # Step 2: enqueue the container with its metadata. For
        # cloud-service containers (cpcontainer) the metadata carries the
        # music-service binding — without it Sonos can't resolve the URI.
        env_add = ENV_ADD_URI \
            .replace("{uri}", _xml_escape(uri)) \
            .replace("{meta}", _xml_escape(metadata))
        ok, _b, err = self._soap("AVTransport", "AddURIToQueue", env_add)
        if not self._preset_still_current(version):
            return
        if not ok:
            self.fw.run_in_context(self._write_error, (err or "ADD_QUEUE_FAILED",))
            return

        # Step 3: switch transport to the player's queue.
        queue_uri = "x-rincon-queue:{}#0".format(uuid)
        env_switch = ENV_SET_URI \
            .replace("{uri}", _xml_escape(queue_uri)) \
            .replace("{meta}", "")
        ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", env_switch)
        if not self._preset_still_current(version):
            return
        if not ok:
            self.fw.run_in_context(self._write_error, (err or "QUEUE_TRANSPORT_FAILED",))
            return

        # Step 4: play.
        ok, _b, err = self._soap("AVTransport", "Play", ENV_PLAY)
        if not self._preset_still_current(version):
            return
        if not ok:
            self.fw.run_in_context(self._write_error, (err or "PLAY_FAILED",))
            return
        self.fw.run_in_context(self._mark_active_station, (active_idx, active_name))

    # ----- Group preset actions --------------------------------------------

    def _action_group_form(self, spec):
        """Form a Sonos zone group from a predefined preset. The Admin
        block holds the master + members list; we resolve every player
        to an IP and the master to a UUID, then issue
        SetAVTransportURI(x-rincon:<master-uuid>) on each member. The
        master needs no action — its current content becomes the group's
        content. Members joining stop their own playback and mirror the
        master."""
        group = _lookup_group_via_admin(spec)
        if not group:
            self.fw.run_in_context(self._write_error, ("GROUP_NOT_FOUND: {}".format(spec),))
            return
        master_id = group.get("master") or ""
        members = group.get("members") or []
        master_rec = _admin_player_record(master_id)
        if not master_rec:
            self.fw.run_in_context(self._write_error, ("GROUP_MASTER_UNKNOWN: {}".format(master_id),))
            return
        master_uuid = master_rec.get("uuid", "")
        if not master_uuid:
            self.fw.run_in_context(self._write_error, ("GROUP_MASTER_NO_UUID",))
            return
        master_ip = master_rec.get("ip") or ""
        member_recs = [(m, _admin_player_record(m)) for m in members]
        # Verify master and members at the same time: each check is an
        # HTTP round trip (up to the timeout for a speaker that is
        # off), and done one by one they added up before the first
        # member even joined.
        verified = self._verify_peers(
            [(master_ip, master_uuid)]
            + [((r or {}).get("ip") or "", (r or {}).get("uuid", ""))
               for _m, r in member_recs])
        if (master_ip, master_uuid) not in verified:
            self.fw.run_in_context(self._write_error, (
                "GROUP_MASTER_UNREACHABLE: {}".format(
                    master_rec.get("zoneName") or master_rec.get("name") or master_id),))
            return
        # A master that is itself a member of another group can't take
        # members (and a group led by one of our own members would be
        # circular): make it standalone first, keeping what it plays.
        ok, body, _err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA,
                                    host=master_ip)
        if ok and (extract_response_field(body, "CurrentURI") or "").startswith("x-rincon:"):
            ok, _b, _err = self._soap("AVTransport", "BecomeCoordinatorOfStandaloneGroup",
                                      ENV_STANDALONE, host=master_ip)
            if ok and master_ip == self._host:
                self._left_group()
        join_uri = "x-rincon:{}".format(master_uuid)
        env_join = ENV_SET_URI.replace("{uri}", _xml_escape(join_uri)).replace("{meta}", "")
        failed = []
        joins = []
        for member_id, mrec in member_recs:
            label = (mrec or {}).get("zoneName") or (mrec or {}).get("name") or member_id
            if not mrec or not mrec.get("ip"):
                failed.append("{} (no IP)".format(label))
                continue
            if (mrec["ip"], mrec.get("uuid", "")) not in verified:
                # Unreachable, or the address now belongs to another
                # speaker: never pull a wrong room into the group.
                failed.append("{} (not reachable)".format(label))
                continue
            joins.append((label, mrec["ip"]))
        # Each member joins on its own; send them all at once so the
        # rooms come in together instead of one after the other.
        results = self._parallel(
            lambda ip: self._soap("AVTransport", "SetAVTransportURI",
                                  env_join, host=ip),
            [ip for _l, ip in joins], default=(False, "", "TIMEOUT"))
        # A SOAP fault may be the coordinator busy with the other
        # joins: one more try for those (side by side again).
        retry = [ip for _l, ip in joins
                 if not results[ip][0]
                 and results[ip][2] not in ("UNREACHABLE", "HOST_IDENTITY_MISMATCH")]
        if retry:
            results.update(self._parallel(
                lambda ip: self._soap("AVTransport", "SetAVTransportURI",
                                      env_join, host=ip),
                retry, default=(False, "", "TIMEOUT")))
        for label, ip in joins:
            ok, _b, err = results[ip]
            if not ok:
                failed.append("{} ({})".format(label, err or "error"))
        if failed:
            self.fw.run_in_context(
                self._write_error,
                ("GROUP_PARTIAL: " + ", ".join(failed),),
            )

    def _action_ungroup(self):
        """Break THIS player out of whatever zone group it's in. Sonos's
        BecomeCoordinatorOfStandaloneGroup detaches the player from the
        current group. If the player is already standalone it's a no-op."""
        ok, _b, err = self._soap(
            "AVTransport", "BecomeCoordinatorOfStandaloneGroup", ENV_STANDALONE
        )
        if ok:
            self._left_group()
        else:
            self.fw.run_in_context(self._write_error, (err or "UNGROUP_FAILED",))

    def _left_group(self):
        """This player just stopped being a group member by our own
        command. Forget the coordinator now: until the next event (or
        poll) a Pause pressed here would otherwise still go to the old
        coordinator and pause the rooms we just left."""
        if self._last_group_master:
            self._last_group_master = ""
            self.fw.run_in_context(self._publish_group_state, ())

    def _publish_group_state(self):
        self._publish_text("GroupInfo", self._group_info_string())
        self._set_out("IsCoordinator", 0 if self._last_group_master else 1)

    def _action_start_radio(self, spec, version=None):
        """Start a preset identified either by a positive integer
        (preset number from the Admin library) OR by the
        preset name (case-insensitive lookup in the same library).

        The Admin block (LBS 22001) MUST be on the canvas for preset
        playback to work — its registry is the single source of truth
        for URIs and the DIDL-Lite metadata required for Sonos cloud
        favorites (TuneIn, Spotify, …). Errors surface as
        PRESET_NOT_FOUND on the LastError output.

        ``version`` is the preset-dispatch generation tag captured by
        on_calc. The lock serialises overlapping presets so two SOAP
        sequences never interleave; the version check at every SOAP
        boundary causes a superseded action to bail without firing
        more SOAP or writing stale outputs.
        """
        # Serialise overlapping preset workers. A second PresetNextPrev
        # press while a slow Join is still mid-dispatch waits here
        # until the join finishes; the version check below then makes
        # the older worker (held back by the lock OR the newer one
        # that overtook it via on_calc's version bump) bail before
        # touching SOAP again.
        with self._preset_lock:
            if not self._preset_still_current(version):
                return  # overtaken by a newer preset request
            self._burst_touched = True
            # Preset lookup is scoped to THIS player: per-player slots
            # (1..10) win over the global library, and global presets
            # start at index 11 (uniform across every player). The
            # admin module performs the routing — see get_station() in
            # LBS 22001. PRESET_NOT_FOUND surfaces when neither the
            # player's own slots nor the global library carry a match.
            admin_rec = _lookup_station_via_admin(spec, self._host_spec)
            if not admin_rec or not admin_rec.get("uri"):
                if self._preset_still_current(version):
                    self.fw.run_in_context(
                        self._write_error,
                        ("PRESET_NOT_FOUND: {}".format(spec),),
                    )
                return
            uri = admin_rec["uri"]
            metadata = admin_rec.get("metadata") or ""
            # ``index`` and ``name`` come from Admin's get_station so
            # the ActiveStation + ActiveStationName outputs are stable
            # whether the caller used the numeric index or the preset
            # name.
            active_idx = int(admin_rec.get("index") or 0)
            active_name = admin_rec.get("name", "") or ""
            # Optimistic feedback: post "Loading: <name>" before the
            # SOAP dispatch starts so the visualisation moves
            # immediately when the integrator triggers PresetNextPrev.
            # Preset playback involves multi-step SOAP (join URIs do
            # per-member calls, queue playback does Remove + Add +
            # SwitchTransport + Play), and without this hook
            # ActiveStationName would otherwise only update after the
            # whole dispatch completed.
            self.fw.run_in_context(self._mark_active_station_loading,
                                   (active_idx, active_name))
            if not self._preset_still_current(version):
                return

            # Group-join preset: the URI is "x-rincon:RINCON_<master>".
            # Sending it via SetAVTransportURI makes this player a
            # slave of the master's zone group; the slave then auto-
            # inherits the master's transport state, so we deliberately
            # DON'T issue Play afterwards.
            if _is_group_join_uri(uri):
                envelope = ENV_SET_URI.replace("{uri}", _xml_escape(uri)) \
                                      .replace("{meta}", "")
                ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", envelope)
                if not self._preset_still_current(version):
                    return
                if ok:
                    # Optimistic update — the AVTransport NOTIFY
                    # confirming the slave state can take up to a
                    # second. If the user immediately triggers a
                    # playlist preset after this join,
                    # _play_via_queue would otherwise see
                    # _last_group_master still empty and skip the
                    # standalone-detach step (and the queue dance
                    # would silently fail because the slave doesn't
                    # own its transport). Update the state now from
                    # the URI's master UUID so the next action sees
                    # the truth.
                    self._last_group_master = uri[len("x-rincon:"):]
                    self.fw.run_in_context(self._mark_active_station, (active_idx, active_name))
                else:
                    self.fw.run_in_context(self._write_error, (err or "JOIN_FAILED",))
                return

            # Containers (Spotify/Apple playlists, Sonos saved queues,
            # …) cannot be SetAVTransportURI'd directly — they must be
            # added to the player's queue first, then the transport
            # switches to the queue URI. Branch here.
            if _is_container_uri(uri):
                self._play_via_queue(uri, metadata, active_idx, active_name,
                                     version=version)
                return

            if metadata:
                # Cloud-bound favorite: the music-service binding
                # (TuneIn, Spotify…) lives inside the metadata. Do NOT
                # try the empty-metadata fallback — Sonos would lose
                # the service binding.
                envelope = ENV_SET_URI.replace("{uri}", _xml_escape(uri)) \
                                      .replace("{meta}", _xml_escape(metadata))
                ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", envelope)
                if ok:
                    self._left_group()   # a new source takes it out of a group
                if not self._preset_still_current(version):
                    return
                if ok:
                    play_ok, _b2, play_err = self._soap("AVTransport", "Play", ENV_PLAY)
                    if not self._preset_still_current(version):
                        return
                    if play_ok:
                        self.fw.run_in_context(self._mark_active_station, (active_idx, active_name))
                    else:
                        self.fw.run_in_context(self._write_error, (play_err,))
                    return
                self.fw.run_in_context(self._write_error, (err or "RADIO_START_FAILED",))
                return

            # Direct stream (manual URI): the original firmware-2026-
            # resilient fallback ladder — empty metadata first, then
            # raw URI.
            for candidate in (normalize_radio_uri(uri), uri):
                envelope = ENV_SET_URI.replace("{uri}", _xml_escape(candidate)) \
                                      .replace("{meta}", "")
                ok, _body, err = self._soap("AVTransport", "SetAVTransportURI", envelope)
                if ok:
                    self._left_group()
                if not self._preset_still_current(version):
                    return
                if ok:
                    play_ok, _b, play_err = self._soap("AVTransport", "Play", ENV_PLAY)
                    if not self._preset_still_current(version):
                        return
                    if play_ok:
                        self.fw.run_in_context(self._mark_active_station, (active_idx, active_name))
                    else:
                        self.fw.run_in_context(self._write_error, (play_err,))
                    return
                if err not in META_REJECT_CODES:
                    break
            self.fw.run_in_context(self._write_error, ("RADIO_START_FAILED",))

    def _action_step_preset(self, direction, version=None, base=None):
        """Step one position through this player's preset list and
        start the resulting preset. ``direction`` is +1 (next) or -1
        (prev). The cycle covers every CONFIGURED per-player slot
        (1..10) and every global preset (11..(10+globalCount)) in
        ascending order; empty per-player slots are skipped. Wraps at
        both ends so a single 1-bit KNX address cycles through the
        full combined list. NO_PRESETS surfaces on LastError when
        nothing is configured at all.

        ``version`` is the generation tag captured by on_calc; passed
        through to _action_start_radio so a fast Next-press sequence
        only commits the final preset rather than racing through
        every intermediate one.

        ``direction`` may be larger than 1 when several presses were
        coalesced into one queued command; ``base`` is the preset the
        burst started from."""
        try:
            self._step_preset(direction, version, base)
        finally:
            # Also on NO_PRESETS / superseded: a counter left non-zero
            # would make the first press after fixing the presets jump
            # by every press made meanwhile.
            self.fw.run_in_context(self._steps_done, (version,))

    def _step_preset(self, direction, version, base):
        if not self._preset_still_current(version):
            return  # superseded between dispatch and worker start
        if direction == 0:
            # Next + Prev cancelled out. If nothing reached the speaker
            # yet, leave it alone (no re-buffering). But an earlier job
            # of the burst may have stopped half-way (URI loaded but no
            # Play, or a playlist queue already cleared): then start
            # the preset the burst began from again.
            if self._burst_touched and base:
                self._action_start_radio(base, version=version)
            return
        indices = _admin_station_indices(self._host_spec)
        if not indices:
            self.fw.run_in_context(self._write_error, ("NO_PRESETS",))
            return
        current = self._active_station if base is None else base
        try:
            pos = indices.index(int(current))
        except ValueError:
            # Current preset isn't in the list (e.g. just cleared, or
            # the player has never started a preset yet). Treat as
            # "before the first" so Next lands on indices[0] and Prev
            # on indices[-1].
            pos = -1 if direction > 0 else 0
        next_idx = indices[(pos + direction) % len(indices)]
        self._action_start_radio(next_idx, version=version)

    def _steps_done(self, version):
        # Only the newest burst resets the counter; a press that came
        # in meanwhile has its own (larger) count queued.
        if version is None or version == self._preset_version:
            self._pending_steps = 0
            self._step_burst = False

    # ----- Sound notifications ---------------------------------------------

    def _request_sound(self, idx):
        """Play sound ``idx`` on this block's sound worker. Detached:
        the S1 fallback waits up to 2 min for the clip to end, and
        buttons must keep working meanwhile. Latest wins: a request made
        while the worker is busy replaces any other waiting one and
        cuts the clip that plays short (60 presses of a doorbell used
        to start 60 threads that each sent their clip)."""
        with self._sound_lock:
            self._sound_request = idx
            if self._sound_worker_busy:
                return
            self._sound_worker_busy = True
        try:
            self._run_detached(self._sound_worker)
        except Exception:
            # No thread could be started: do not leave PlaySound dead.
            with self._sound_lock:
                self._sound_worker_busy = False
            raise

    def _sound_worker(self):
        # _sound_lock is held only for a few assignments: on_calc takes
        # it in _request_sound, and all logic modules share one process.
        finished = False
        try:
            while True:
                leftover = None
                with self._sound_lock:
                    idx, self._sound_request = self._sound_request, None
                    if idx is None:
                        leftover = self._sound_snapshot
                        if leftover is None:
                            self._sound_worker_busy = False
                            finished = True
                            return
                        ver = self._sound_snapshot_ver
                if idx is not None:
                    self._action_play_sound(idx)
                    continue
                # A clip left its restore to a newer request that then
                # did not play (unknown sound, speaker gone): restore now,
                # unless a preset was started meanwhile.
                if self._preset_still_current(ver):
                    self._restore_transport(
                        leftover, abort=lambda: self._sound_request is not None)
                with self._sound_lock:
                    if self._sound_snapshot is leftover and self._sound_request is None:
                        self._sound_snapshot = None
        finally:
            if not finished:
                # Raised: hand a waiting request on to a new worker, or
                # mark the worker idle. (A clean exit already did that
                # under the lock; doing it again here could start a
                # second worker next to one _request_sound just started.)
                with self._sound_lock:
                    hand_on = self._sound_request is not None
                    if not hand_on:
                        self._sound_worker_busy = False
                if hand_on:
                    try:
                        self._run_detached(self._sound_worker)
                    except Exception:  # noqa: BLE001
                        with self._sound_lock:
                            self._sound_worker_busy = False

    def _action_play_sound(self, spec):
        """Play a notification clip from the Admin sounds library —
        equivalent to Home Assistant's Sonos ``announce: true``.

        Modern Sonos firmware (S2) exposes a native announcement
        service (``AudioClip.LoadAudioClip``) that plays the clip on
        top of whatever is playing and resumes automatically when the
        clip ends — no snapshot needed, no audible interruption. This
        is the primary path.

        Older S1 hardware doesn't have the AudioClip service and
        returns a SOAP fault. In that case we fall back to the
        snapshot/restore pattern: capture CurrentURI + metadata +
        position + transport state + Volume + Mute, play the clip via
        ``SetAVTransportURI`` + ``Play``, poll ``TransportState`` until
        ``STOPPED``, then restore everything.

        Runs in the worker thread spawned by `_run_control_threaded` so
        the polling loop in the fallback path never blocks node context.
        """
        sound = _admin_sound_record(spec, self._host)
        if not sound or not sound.get("url"):
            self.fw.run_in_context(
                self._write_error,
                ("SOUND_NOT_FOUND: {}".format(spec),),
            )
            return
        url = sound["url"]
        name = sound.get("name") or "clip"

        # Primary path — native Sonos announcement. AudioClip absent on
        # S1 hardware returns HTTP 404 or a SOAP fault; both surface as
        # ok=False from _soap, triggering the fallback below.
        env_clip = ENV_LOAD_AUDIO_CLIP \
            .replace("{name}", _xml_escape(name)) \
            .replace("{url}",  _xml_escape(url))
        ok, _b, err = self._soap("AudioClip", "LoadAudioClip", env_clip)
        if ok:
            # The service handles ducking + auto-resume — we're done.
            self.fw.run_in_context(self._note_sound_path, ("AudioClip",))
            return
        if err in ("UNREACHABLE", "HOST_IDENTITY_MISMATCH"):
            # Not an S1 speaker answering "no AudioClip" — there is no
            # speaker (or the wrong one). The fallback would only burn
            # five more timeouts, or snapshot another room.
            self.fw.run_in_context(self._write_error, (err,))
            return

        # Shown on the debug page: which way the last sound went (and
        # why AudioClip was refused), to check a speaker on site.
        self.fw.run_in_context(self._note_sound_path,
                               ("snapshot/restore ({})".format(err or "error"),))
        # Fallback for S1 / older firmware: snapshot, play, restore.
        # A preset started while the clip plays (KNX button, Next/Prev)
        # bumps _preset_version; the restore must then NOT put the old
        # source back on top of the user's newer choice.
        preset_ver = self._preset_version
        with self._sound_lock:
            self._sound_gen += 1
            gen = self._sound_gen
            snapshot = self._sound_snapshot
        if snapshot is None:
            # Five SOAP calls: not while holding the lock on_calc takes
            # for the next PlaySound press. Only this block's single
            # sound worker snapshots, so nobody else sets it meanwhile.
            snapshot = self._snapshot_transport()
            with self._sound_lock:
                if self._sound_snapshot is None:
                    self._sound_snapshot = snapshot
                    self._sound_snapshot_ver = preset_ver
                snapshot = self._sound_snapshot

        def superseded():
            return (gen != self._sound_gen
                    or self._sound_request is not None
                    or not self._preset_still_current(preset_ver))

        # A newer request or preset may already have come in while the
        # snapshot was taken: send nothing for this clip then.
        ok, err = False, ""
        if not superseded():
            env_set = ENV_SET_URI.replace("{uri}", _xml_escape(url)).replace("{meta}", "")
            ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", env_set)
            if ok and not superseded():
                ok, _b, err = self._soap("AVTransport", "Play", ENV_PLAY)
                if not ok:
                    err = err or "SOUND_PLAY_FAILED"
            elif not ok:
                err = err or "SOUND_SETURI_FAILED"
        if not ok:
            if err:
                self.fw.run_in_context(self._write_error, (err,))
        elif not superseded():
            # Sonos transitions to STOPPED at end-of-file for
            # SetAVTransportURI'd clips.
            self._wait_until_stopped(timeout_s=120, abort=superseded)
        self._finish_sound(gen, preset_ver, snapshot)

    def _finish_sound(self, gen, preset_ver, snapshot):
        """Restore the pre-clip state — unless a newer clip took over
        (it inherits the snapshot and restores when IT ends) or a
        preset was started meanwhile (the user's newer choice wins)."""
        with self._sound_lock:
            if gen != self._sound_gen or self._sound_request is not None:
                # A newer clip takes over and reuses the snapshot (if
                # it never plays, the sound worker restores it).
                return
        if self._preset_still_current(preset_ver):
            # The snapshot stays set while restoring: a clip that comes
            # in meanwhile reuses it instead of snapshotting the half-
            # restored speaker (stopped, maybe still on this clip), and
            # this restore stops at the next step.
            self._restore_transport(snapshot, abort=lambda: gen != self._sound_gen)
        with self._sound_lock:
            if gen == self._sound_gen:
                self._sound_snapshot = None

    def _snapshot_transport(self):
        """Capture everything `_restore_transport` needs to put the
        player back into the source it was using. All fields default to
        safe empty values so a player that's idle restores to idle."""
        snap = {
            "currentUri": "", "currentUriMeta": "",
            "trackUri": "", "relTime": "0:00:00", "track": 0,
            "state": "STOPPED", "volume": None, "mute": None,
        }
        ok, body, _err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA)
        if ok:
            # The SOAP response carries these XML-escaped; store them
            # raw, because _restore_transport escapes them again when
            # building SetAVTransportURI. Keeping the escaped form gave
            # "&amp;amp;" in the restored URI and "&amp;lt;DIDL" as
            # metadata, which the speaker rejects (radio never resumed
            # after a doorbell sound).
            snap["currentUri"] = unescape_xml(
                extract_response_field(body, "CurrentURI") or "")
            snap["currentUriMeta"] = unescape_xml(
                extract_response_field(body, "CurrentURIMetaData") or "")
        ok, body, _err = self._soap("AVTransport", "GetPositionInfo", ENV_GET_POSITION)
        if ok:
            snap["trackUri"] = unescape_xml(
                extract_response_field(body, "TrackURI") or "")
            snap["relTime"]  = extract_response_field(body, "RelTime")  or "0:00:00"
            try:
                snap["track"] = int(extract_response_field(body, "Track") or 0)
            except ValueError:
                snap["track"] = 0
        ok, body, _err = self._soap("AVTransport", "GetTransportInfo", ENV_GET_TRANSPORT)
        if ok:
            snap["state"] = extract_response_field(body, "CurrentTransportState") or "STOPPED"
        v = self._get_volume_blocking()
        if v is not None:
            snap["volume"] = v
        ok, body, _err = self._soap("RenderingControl", "GetMute", ENV_GET_MUTE)
        if ok:
            snap["mute"] = (extract_response_field(body, "CurrentMute") == "1")
        return snap

    def _wait_until_stopped(self, timeout_s=120, poll_interval_s=1.0, abort=None):
        """Poll TransportState until the clip ends or the timeout
        expires. The clip's actual length is unknown to us — Sonos
        flips to STOPPED at EOF for direct SetAVTransportURI sources,
        which is the unambiguous signal that playback finished."""
        # Monotonic clock: a wall-clock step (NTP sync, DST, user
        # setting the HS time) must not turn a 2-minute wait into
        # either an instant return or a 25-hour hang.
        start = time.monotonic()
        deadline = start + timeout_s
        # Right after Play the speaker can still report STOPPED while
        # it buffers the clip; accepting that would restore the old
        # source before the clip was heard. Only a STOPPED after the
        # clip was seen running counts — or after a grace period, for a
        # clip that failed to start at all.
        seen_running = False
        grace_s = self._clip_start_grace_s
        while time.monotonic() < deadline:
            if abort is not None and abort():
                return
            ok, body, _err = self._soap(
                "AVTransport", "GetTransportInfo", ENV_GET_TRANSPORT
            )
            if not ok:
                # Network blip — keep trying until the timeout.
                time.sleep(poll_interval_s)
                continue
            state = extract_response_field(body, "CurrentTransportState") or ""
            if state == "STOPPED":
                if seen_running or time.monotonic() - start >= grace_s:
                    return
            elif state:
                seen_running = True
            time.sleep(poll_interval_s)

    def _restore_transport(self, snap, abort=None):
        """Re-establish the player's pre-sound state. Best-effort: each
        step is independent and a failure doesn't abort the others.
        Volume / Mute are restored even when there was nothing playing
        so the next manual playback inherits the user's level.
        ``abort()`` true (a newer clip started) stops between steps."""
        stop = abort or (lambda: False)

        def soap(service, action, env):
            if stop():
                return False, "", "ABORTED"
            return self._soap(service, action, env)
        # Restore CurrentURI (queue, radio, file, or whatever it was).
        if snap.get("currentUri"):
            env = ENV_SET_URI \
                .replace("{uri}",  _xml_escape(snap["currentUri"])) \
                .replace("{meta}", _xml_escape(snap.get("currentUriMeta") or ""))
            soap("AVTransport", "SetAVTransportURI", env)

        # Queue playback: the clip replaced the transport, so the
        # queue restarts at track 1 — go back to the track that was
        # playing before seeking within it.
        track = snap.get("track") or 0
        if (track > 1 and (snap.get("currentUri") or "").startswith("x-rincon-queue:")):
            soap("AVTransport", "Seek", ENV_SEEK_TRACK_NR.format(track=track))

        # Seek back to where playback was. Radio streams reject Seek
        # with UPnP error 711 ("transport is not seekable") — that's
        # expected and harmless; we ignore the return code.
        rel = snap.get("relTime") or "0:00:00"
        if rel and rel != "0:00:00" and rel != "NOT_IMPLEMENTED":
            soap("AVTransport", "Seek", ENV_SEEK_REL_TIME.format(pos=rel))

        # Restore Volume + Mute.
        if snap.get("volume") is not None:
            soap(
                "RenderingControl", "SetVolume",
                ENV_SET_VOLUME.format(level=int(snap["volume"])),
            )
        if snap.get("mute") is not None:
            soap(
                "RenderingControl", "SetMute",
                ENV_SET_MUTE.format(mute="1" if snap["mute"] else "0"),
            )

        # Resume playback only if the snapshot was actively playing.
        # Paused / Stopped snapshots stay in their original state.
        if snap.get("state") == "PLAYING":
            soap("AVTransport", "Play", ENV_PLAY)

    # ----- Alarm ------------------------------------------------------------
    #
    # While the Alarm input is 1 the speaker plays the Admin's alarm sound
    # over and over: out of its group, unmuted, at the alarm volume, and
    # every other command to this block is ignored. Checks run on their
    # own thread (never behind the command queue), one at a time, every
    # ALARM_CHECK_S and whenever the speaker sends an event; each check
    # puts right whatever is not as it should be (the clip ended, someone
    # paused it in the app, turned it down, grouped the room). When the
    # input is 0 again the sound stops, the source from before is put
    # back without playing, and volume and mute return to what they were.

    _ALARM_DOWN = ("UNREACHABLE", "HOST_IDENTITY_MISMATCH")

    def _alarm_input(self, value, mode=1):
        """One alarm input was written (node context): Alarm (mode 1),
        AlarmDrill (2) or AlarmTest (3)."""
        self._alarm_flags[mode] = bool(_number(value))
        self._alarm_apply()

    def _alarm_apply(self):
        """Switch to whatever the alarm inputs ask for now (node context).
        From one kind to another (a test, then the real alarm) the sound
        changes but the state kept from before stays."""
        want = min([m for m, on in self._alarm_flags.items() if on] or [0])
        if want == self._alarm_mode:
            if want:
                self._alarm_kick()      # 1 again: check right away
            return
        self._alarm_mode = want
        on = self._alarm_on = bool(want)
        self._alarm_gen += 1
        self._alarm_note = ""
        self._alarm_confirmed = False
        self._alarm_restore_tries = 0
        self._set_out("AlarmActive", 0)
        if on:
            self._alarm_resumable = None
            self._alarm_resume_wanted = False
            worst = min(self._alarm_worst or want, want)
            if worst != self._alarm_worst:
                self._alarm_worst = worst
                if self._alarm_restore is not None:
                    self._persist_alarm()   # a restart must not resume after an alarm
            # Nothing under way may land on top of the alarm: commands
            # still queued, a preset half-way, a sound clip whose restore
            # would put the music back.
            self._serial.clear()
            self._want_volume = self._want_mute = None
            self._want_shuffle = self._want_repeat = None
            self._bump_preset_version()
            self._pending_steps = 0
            self._step_burst = False
            with self._sound_lock:
                self._sound_request = None
                self._sound_gen += 1
            self._debug_alarm(self._alarm_label())
        else:
            self._alarm_restore_since = time.monotonic()
            self._debug_alarm("restoring" if self._alarm_restore is not None else "off")
        try:
            self.logger.warning("Alarm %s for %s", self._alarm_label() if on else "off",
                                self._host_spec or "-")
        except Exception:  # noqa: BLE001
            pass
        self._arm_alarm_timer()
        self._alarm_kick()

    def _alarm_host_changed(self):
        """The Host input names another speaker now (node context): the
        state kept from before the alarm belongs to the old one."""
        if self._alarm_restore is not None:
            self._alarm_restore = None
            self._persist_alarm()
            if not self._alarm_on:
                self._debug_alarm("off")
        self._alarm_worst = self._alarm_mode
        if self._alarm_on:
            self._alarm_gen += 1
            self._alarm_note = ""
            self._alarm_confirmed = False
            self._set_out("AlarmActive", 0)
            self._alarm_kick()

    def _alarm_kick(self):
        """Check the speaker now (node context). A check that still runs
        is not doubled: it runs once more when it ends."""
        if not self._alarm_on and self._alarm_restore is None:
            return
        now = time.monotonic()
        token = object()
        with self._alarm_lock:
            if self._alarm_busy_since and now - self._alarm_busy_since < ALARM_PASS_STUCK_S:
                self._alarm_again = True
                return
            self._alarm_busy_since = now
            self._alarm_token = token
            self._alarm_again = False
        gen, mode = self._alarm_gen, self._alarm_mode
        try:
            self._run_detached(lambda: self._alarm_pass(gen, mode, token))
        except Exception:  # noqa: BLE001 — no thread now: the timer tries again
            with self._alarm_lock:
                if self._alarm_token is token:
                    self._alarm_token = None
                    self._alarm_busy_since = 0.0

    def _alarm_pass(self, gen, mode, token):
        try:
            if mode:
                self._alarm_enforce(gen, mode)
            else:
                self._alarm_finish(gen)
        finally:
            self.fw.run_in_context(self._alarm_pass_done, (token,))

    def _alarm_pass_done(self, token):
        with self._alarm_lock:
            if self._alarm_token is not token:
                return          # a newer check took over from this stuck one
            self._alarm_token = None
            self._alarm_busy_since = 0.0
            again, self._alarm_again = self._alarm_again, False
        if again:
            self._alarm_kick()

    def _arm_alarm_timer(self):
        """Keep the Alarm timer running while there is something to do
        (node context)."""
        if self._alarm_timer_armed:
            return
        if self._alarm_on:
            delay = ALARM_CHECK_S
        elif self._alarm_restore is not None:
            delay = (5 if self._alarm_restore_tries < ALARM_RESTORE_FAST_TRIES
                     else ALARM_RESTORE_SLOW_S)
        else:
            return
        self._alarm_timer_armed = True
        self.fw.set_timer("Alarm", delay)

    def _alarm_on_timer(self):
        if not self._alarm_on and self._alarm_restore is not None:
            self._alarm_restore_tries += 1
            if time.monotonic() - self._alarm_restore_since > ALARM_RESTORE_GIVE_UP_S:
                # A day without an answer: the speaker is gone or was
                # replaced. Stop trying (and stop writing the store).
                self._alarm_restore = None
                self._alarm_worst = 0
                self._persist_alarm()
                self._debug_alarm("off (volume not restored)")
                self._write_error("ALARM_RESTORE_FAILED")
                return
        self._arm_alarm_timer()
        self._alarm_kick()

    def _alarm_host(self):
        """The speaker's address, resolved now if the block has none yet
        (an alarm at start-up must not wait for the first poll)."""
        if not self._host and self._host_spec:
            resolved = resolve_host_spec(self._host_spec)
            if resolved or _is_ip_literal(self._host_spec):
                self._host = resolved or self._host_spec
        return bool(self._host)

    def _alarm_enforce(self, gen, mode=1):
        """One check while an alarm input is on (worker thread); mode
        says which (ALARM_INPUTS)."""
        def current():
            return gen == self._alarm_gen and self._alarm_on

        if not current():
            return
        if not self._alarm_host():
            self.fw.run_in_context(self._alarm_report, (gen, "down", "NO_HOST_CONFIGURED"))
            return
        cfg = _admin_alarm_settings(self._host_spec, self._host,
                                    ALARM_KINDS.get(mode, "alarm")) or {}
        try:
            volume = max(1, min(100, int(cfg.get("volume") or ALARM_VOLUME_DEFAULT)))
        except (TypeError, ValueError):
            volume = ALARM_VOLUME_DEFAULT
        url, note = cfg.get("url") or "", ""
        if cfg.get("soundIndex"):
            if not url:
                note = "ALARM_SOUND_NOT_FOUND"
            elif cfg.get("fallback"):
                # The chosen sound's file is gone: the Admin's built-in
                # slow whoop plays, and LastError says why.
                note = "ALARM_SOUND_NOT_FOUND"
        else:
            # No Admin, no alarm sound chosen, or the chosen one is gone:
            # the speaker is only stopped and muted.
            note = "ALARM_SOUND_NOT_FOUND" if cfg.get("soundId") else "ALARM_NO_SOUND"

        ok, body, err = self._soap("RenderingControl", "GetVolume", ENV_GET_VOLUME)
        if not ok and err in self._ALARM_DOWN:
            self.fw.run_in_context(self._alarm_report, (gen, "down", err))
            return
        try:
            vol = int(extract_response_field(body, "CurrentVolume")) if ok else None
        except (TypeError, ValueError):
            vol = None
        ok, body, _err = self._soap("RenderingControl", "GetMute", ENV_GET_MUTE)
        mute = (extract_response_field(body, "CurrentMute") == "1") if ok else None
        ok, body, _err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA)
        uri = unescape_xml(extract_response_field(body, "CurrentURI") or "") if ok else ""
        if self._alarm_restore is None:
            # What to put back afterwards: read before anything changes.
            meta = unescape_xml(extract_response_field(body, "CurrentURIMetaData") or "") if ok else ""
            ok_t, body_t, _e = self._soap("AVTransport", "GetTransportInfo", ENV_GET_TRANSPORT)
            was = (extract_response_field(body_t, "CurrentTransportState") or "") if ok_t else ""
            ok_p, body_p, _e = self._soap("AVTransport", "GetPositionInfo", ENV_GET_POSITION)
            try:
                track = int(extract_response_field(body_p, "Track") or 0) if ok_p else 0
            except ValueError:
                track = 0
            rel = (extract_response_field(body_p, "RelTime") or "") if ok_p else ""
            self.fw.run_in_context(self._alarm_keep_restore, ({
                "spec": self._host_spec, "volume": vol, "mute": mute,
                "uri": uri[:2048], "meta": meta if len(meta) <= ALARM_META_MAX else "",
                "state": was[:32], "track": max(0, track), "rel": rel[:16],
            },))
        if not current():
            return
        fixed = False       # something had to be put right in this check

        # Out of its group: always at the first check (a coordinator too:
        # its members carry on with their own source), later only when
        # something put it back into one.
        was_member = bool(self._last_group_master) or _is_group_join_uri(uri)
        if self._alarm_ungrouped != gen or was_member:
            ok, _b, err = self._soap("AVTransport", "BecomeCoordinatorOfStandaloneGroup",
                                     ENV_STANDALONE)
            if ok:
                self._left_group()
            if ok or err not in self._ALARM_DOWN:
                self._alarm_ungrouped = gen
            fixed = fixed or was_member

        ok, body, err = self._soap("AVTransport", "GetTransportInfo", ENV_GET_TRANSPORT)
        if not ok and err in self._ALARM_DOWN:
            self.fw.run_in_context(self._alarm_report, (gen, "down", err))
            return
        state = (extract_response_field(body, "CurrentTransportState") or "") if ok else ""
        if not current():
            return
        if url:
            sg, since, unseen = self._alarm_started
            if sg != gen:
                since, unseen = 0.0, 0
            same = _uri_path(uri) == _uri_path(url)
            now = time.monotonic()
            tg, t_since = self._alarm_transition
            if state != "TRANSITIONING" or tg != gen:
                t_since = now
            self._alarm_transition = (gen, t_since)
            if same and state == "PLAYING":
                unseen = 0
            elif same and (now - since < ALARM_START_GRACE_S
                           or (state == "TRANSITIONING" and now - t_since < ALARM_TRANSITION_MAX_S)):
                fixed = True    # just started, or still loading the file
            else:
                fixed = True
                env = ENV_SET_URI.replace("{uri}", _xml_escape(url)).replace("{meta}", "")
                ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", env)
                if ok and current():
                    ok, _b, err = self._soap("AVTransport", "Play", ENV_PLAY)
                    if ok:
                        self.fw.run_in_context(self._mark_state, ("TRANSITIONING",))
                since, unseen = now, unseen + 1
                if not ok and not note:
                    note = "ALARM_PLAY_FAILED: {}".format(err or "?")
                elif unseen >= 3 and not note:
                    # Started three times, never heard playing: the
                    # speaker cannot load the file (firewall, VLAN?).
                    note = "ALARM_SOUND_NOT_PLAYING"
            self._alarm_started = (gen, since, unseen)
        elif state in ("PLAYING", "TRANSITIONING"):
            fixed = True
            ok, _b, _err = self._soap("AVTransport", "Stop", ENV_STOP)
            if ok:
                self.fw.run_in_context(self._mark_state, ("STOPPED",))

        if not current():
            return
        want_mute = not url
        if mute is None or mute != want_mute:
            fixed = True
            ok, _b, _err = self._soap("RenderingControl", "SetMute",
                                      ENV_SET_MUTE.format(mute="1" if want_mute else "0"))
            if ok:
                self.fw.run_in_context(self._mark_mute, (want_mute,))
        if url and vol is not None and vol != volume:
            kg, kept, when = self._alarm_vol_kept
            # The speaker may keep a lower volume (volume limit in the
            # Sonos app, fixed line-out): then set it once a minute, not
            # every check.
            if kg != gen or vol != kept or time.monotonic() - when > ALARM_VOLUME_RETRY_S:
                fixed = True
                ok, _b, _err = self._soap("RenderingControl", "SetVolume",
                                          ENV_SET_VOLUME.format(level=volume))
                kept = (self._get_volume_blocking() if ok else None)
                kept = vol if kept is None else kept
                self._alarm_vol_kept = (gen, kept, time.monotonic())
                self.fw.run_in_context(self._mark_volume, (kept,))
        self.fw.run_in_context(self._alarm_report,
                               (gen, "fixing" if fixed else "ok", note))

    def _alarm_report(self, gen, status, note):
        """Result of a check (node context): "ok" = the speaker plays the
        alarm (or is silent and muted without an alarm sound), "fixing" =
        something was put right, "down" = no answer."""
        if gen != self._alarm_gen or not self._alarm_on:
            return
        if note and note != self._alarm_note:
            self._alarm_note = note
            self._write_error(note)
        if status == "ok" and not self._alarm_confirmed:
            self._alarm_confirmed = True
            self._set_out("AlarmActive", 1)
            self._debug_alarm(self._alarm_label() + (" ({})".format(note) if note else ""))
        elif status == "down" and self._alarm_confirmed:
            self._alarm_confirmed = False
            self._set_out("AlarmActive", 0)
            self._debug_alarm(self._alarm_label() + ", speaker not answering")

    def _alarm_keep_restore(self, snap):
        """The state from before the alarm (node context). Only the first
        one counts: a second alarm before the first was put back must
        not save the alarm volume as "the old volume"."""
        if self._alarm_restore is not None:
            return
        self._alarm_restore = snap
        self._persist_alarm()
        if not self._alarm_on:
            # Switched off before this arrived: put it back now.
            self._alarm_restore_since = time.monotonic()
            with self._alarm_lock:
                self._alarm_again = True
            self._debug_alarm("restoring")
            self._arm_alarm_timer()

    def _alarm_finish(self, gen):
        """Put back what the alarm changed (worker thread)."""
        snap = self._alarm_restore
        if snap is None or gen != self._alarm_gen or self._alarm_on:
            return
        if not self._alarm_host():
            return

        def current():
            return gen == self._alarm_gen and not self._alarm_on

        # Only test messages since the state was kept, the Admin's "play on
        # after an alarm or drill", or AlarmResume pressed meanwhile: the
        # music goes on.
        worst = self._alarm_worst
        resume = worst == ALARM_RESUME_MODE or self._alarm_resume_wanted
        if not resume and worst:
            cfg = _admin_alarm_settings(self._host_spec, self._host,
                                        ALARM_KINDS.get(worst, "alarm")) or {}
            resume = cfg.get("after") == "resume"
        ok, body, err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA)
        if not ok and err in self._ALARM_DOWN:
            return
        uri = unescape_xml(extract_response_field(body, "CurrentURI") or "") if ok else ""
        playable = False
        if resume:
            if not current():
                return
            done, playable = self._alarm_resume_source(snap, uri, ok)
            if not done:
                return
        # Source not known (the speaker answered with an error): it may
        # be the alarm sound, so it is stopped all the same.
        elif (_is_admin_sound_uri(uri) or not ok) and current():
            # The alarm sound is the source: stop it, and give the
            # speaker its old source back without playing it (or its own,
            # maybe empty, queue): Play pressed on the speaker later must
            # not bring the alarm sound back.
            ok, _b, err = self._soap("AVTransport", "Stop", ENV_STOP)
            if not ok and err in self._ALARM_DOWN:
                return
            back = snap.get("uri") or ""
            done = False
            if _restorable_source(back):
                env = (ENV_SET_URI.replace("{uri}", _xml_escape(back))
                       .replace("{meta}", _xml_escape(snap.get("meta") or "")))
                done, _b, err = self._soap("AVTransport", "SetAVTransportURI", env)
                if not done and err in self._ALARM_DOWN:
                    return
            uuid = "" if done else self._resolve_uuid()
            if uuid and current():
                env = (ENV_SET_URI.replace("{uri}", _xml_escape("x-rincon-queue:{}#0".format(uuid)))
                       .replace("{meta}", ""))
                self._soap("AVTransport", "SetAVTransportURI", env)
            self.fw.run_in_context(self._mark_state, ("STOPPED",))
        if snap.get("volume") is not None and current():
            level = max(0, min(100, int(snap["volume"])))
            ok, _b, err = self._soap("RenderingControl", "SetVolume",
                                     ENV_SET_VOLUME.format(level=level))
            if not ok and err in self._ALARM_DOWN:
                return
            if ok:
                self.fw.run_in_context(self._mark_volume, (level,))
        if snap.get("mute") is not None and current():
            m = bool(snap["mute"])
            ok, _b, err = self._soap("RenderingControl", "SetMute",
                                     ENV_SET_MUTE.format(mute="1" if m else "0"))
            if not ok and err in self._ALARM_DOWN:
                return
            if ok:
                self.fw.run_in_context(self._mark_mute, (m,))
        if playable and current() and snap.get("state") in ("PLAYING", "TRANSITIONING"):
            # Last, at the old volume: play what was playing.
            ok, _b, err = self._soap("AVTransport", "Play", ENV_PLAY)
            if not ok and err in self._ALARM_DOWN:
                return
            if ok:
                self.fw.run_in_context(self._mark_state, ("TRANSITIONING",))
        if current():
            self.fw.run_in_context(self._alarm_restored, (gen, None if resume else snap))

    def _alarm_resume_request(self):
        """A 1 on AlarmResume (node context): play on what was playing
        before the last alarm or drill that left the speaker silent."""
        if self._alarm_restore is not None:
            # Still being put back: play on when that is done.
            self._alarm_resume_wanted = True
            self._alarm_kick()
            return
        kept, self._alarm_resumable = self._alarm_resumable, None
        if not kept or time.monotonic() - kept[1] > ALARM_RESUME_KEEP_S:
            self._debug_alarm("off (nothing to play on)")
            return
        snap = kept[0]
        self._run_detached(lambda: self._alarm_resume_later(snap))

    def _alarm_resume_later(self, snap):
        """Worker: the source from before the alarm back (track and
        position, the group) and Play, as after a test message. Volume
        and mute were put back when the alarm ended."""
        if self._alarm_on or not self._alarm_host():
            return
        ok, body, err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA)
        if not ok and err in self._ALARM_DOWN:
            self.fw.run_in_context(self._write_error, (err,))
            return
        uri = unescape_xml(extract_response_field(body, "CurrentURI") or "") if ok else ""
        done, playable = self._alarm_resume_source(snap, uri, ok)
        if done and playable and not self._alarm_on and snap.get("state") in ("PLAYING", "TRANSITIONING"):
            ok, _b, _err = self._soap("AVTransport", "Play", ENV_PLAY)
            if ok:
                self.fw.run_in_context(self._mark_state, ("TRANSITIONING",))
        if done:
            self.fw.run_in_context(self._debug_alarm, ("off (played on)",))

    def _alarm_resume_source(self, snap, uri, uri_known):
        """After test messages (worker thread): the source from before
        back, with the track and position in a queue; a group member
        back into its group. Not played yet: that comes after volume and
        mute. (done, playable): done False when the speaker did not
        answer (try again later), playable when Play may follow."""
        back = snap.get("uri") or ""
        if _is_admin_sound_uri(back):
            back = ""           # a clip (doorbell) was playing: not again
        if back and uri_known and uri == back:
            # Still its source (a test without a sound: only stopped).
            if _is_group_join_uri(back):
                return True, False
            self._alarm_seek_back(snap, back)
            return True, True
        if not back:
            if _is_admin_sound_uri(uri) or not uri_known:
                ok, _b, err = self._soap("AVTransport", "Stop", ENV_STOP)
                if not ok and err in self._ALARM_DOWN:
                    return False, False
                self.fw.run_in_context(self._mark_state, ("STOPPED",))
            return True, False
        env = (ENV_SET_URI.replace("{uri}", _xml_escape(back))
               .replace("{meta}", _xml_escape(snap.get("meta") or "")))
        ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", env)
        if not ok:
            if err in self._ALARM_DOWN:
                return False, False
            # Refused (the group's coordinator is gone, a service logged
            # out): the speaker's own queue, so no test sound stays on.
            uuid = self._resolve_uuid()
            if uuid:
                env = (ENV_SET_URI.replace("{uri}", _xml_escape("x-rincon-queue:{}#0".format(uuid)))
                       .replace("{meta}", ""))
                self._soap("AVTransport", "SetAVTransportURI", env)
            self.fw.run_in_context(self._mark_state, ("STOPPED",))
            return True, False
        if _is_group_join_uri(back):
            return True, False      # back in the group: it plays what the group plays
        self._alarm_seek_back(snap, back)
        self.fw.run_in_context(self._mark_state, ("STOPPED",))
        return True, True

    def _alarm_seek_back(self, snap, back):
        """The track and position from before, in a queue (worker)."""
        if not back.startswith("x-rincon-queue:"):
            return              # radio, TV, line-in: nothing to seek
        track = snap.get("track") or 0
        if track > 1:
            self._soap("AVTransport", "Seek", ENV_SEEK_TRACK_NR.format(track=track))
        rel = snap.get("rel") or ""
        if rel and rel not in ("0:00:00", "NOT_IMPLEMENTED"):
            self._soap("AVTransport", "Seek", ENV_SEEK_REL_TIME.format(pos=rel))

    def _alarm_restored(self, gen, silent_snap=None):
        if gen != self._alarm_gen or self._alarm_on:
            return          # on again meanwhile: keep the state from before
        self._alarm_restore = None
        self._alarm_restore_tries = 0
        self._alarm_worst = 0
        self._alarm_resume_wanted = False
        # Left silent: what AlarmResume can play on (if it was playing).
        self._alarm_resumable = None
        if silent_snap and silent_snap.get("state") in ("PLAYING", "TRANSITIONING"):
            self._alarm_resumable = (dict(silent_snap), time.monotonic())
        self._persist_alarm()
        self._debug_alarm("off")

    def _persist_alarm(self):
        """PersistedAlarm = the state from before the alarm, "" when there
        is none (node context). JSON escapes everything to ASCII."""
        try:
            payload = ""
            if self._alarm_restore is not None:
                kept = dict(self._alarm_restore, worst=self._alarm_worst)
                payload = json.dumps(kept, separators=(",", ":"))
                for drop in ("meta", "uri"):
                    # JSON escapes non-ASCII six-fold: drop what is
                    # least needed until it fits (a source without its
                    # metadata may not come back; volume and mute do).
                    if len(payload) <= ALARM_STORE_MAX:
                        break
                    kept[drop] = ""
                    payload = json.dumps(kept, separators=(",", ":"))
            self.fw.set_store("PersistedAlarm", payload.encode("ascii", "replace"))
        except Exception:  # noqa: BLE001 — best effort, like the preset store
            pass

    def _load_alarm_state(self, store):
        try:
            raw = store["PersistedAlarm"].value
        except Exception:  # noqa: BLE001 — store missing (older config)
            return
        if isinstance(raw, bytes):
            raw = raw.decode("iso-8859-15", "replace")
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = None
        if not isinstance(data, dict) or data.get("spec") != self._host_spec:
            # Unreadable, or kept for the speaker this block named before.
            self._persist_alarm()
            return

        def level(v):
            try:
                return max(0, min(100, int(v)))
            except (TypeError, ValueError):
                return None
        mute = data.get("mute")
        uri, meta = data.get("uri"), data.get("meta")
        state, rel = data.get("state"), data.get("rel")
        try:
            track = max(0, min(100000, int(data.get("track") or 0)))
        except (TypeError, ValueError, OverflowError):
            track = 0
        self._alarm_restore = {
            "spec": self._host_spec,
            "volume": level(data.get("volume")),
            "mute": mute if isinstance(mute, bool) else None,
            "uri": uri[:2048] if isinstance(uri, str) else "",
            "meta": meta[:ALARM_META_MAX] if isinstance(meta, str) else "",
            "state": state[:32] if isinstance(state, str) else "",
            "track": track,
            "rel": rel[:16] if isinstance(rel, str) else "",
        }
        # Kept by an older version (no "worst"): as after an alarm, silent.
        worst = data.get("worst")
        self._alarm_worst = worst if worst in ALARM_KINDS else min(ALARM_KINDS)

    def _alarm_label(self):
        """"on" for the alarm, "drill" or "test" for the others."""
        return {2: "drill", 3: "test"}.get(self._alarm_mode, "on")

    def _debug_alarm(self, text):
        if self.debug is not None:
            try:
                self.debug.set("Alarm", str(text))
            except Exception:  # noqa: BLE001
                pass

    # ----- Periodic tick ----------------------------------------------------

    def _fetch_device_xml(self, host=None):
        """One-shot GET of the player's UPnP device description. Cached
        only at the call site (callers cache the parsed result). Runs in
        a worker thread — never call from node context."""
        host = host or self._host
        if not host:
            return ""
        resp = _http("GET", "http://{}:1400/xml/device_description.xml".format(host),
                     timeout=self._http_timeout_s, max_bytes=256 * 1024)
        if resp is None or resp.status_code != 200:
            return ""
        return _xml_text(resp)

    def _fetch_zone_name(self):
        """Return the player's Sonos Zone Name ("Living Room"). Tries the
        Admin registry first (cheap, no HTTP); falls back to fetching
        device_description.xml when Admin isn't present. Returns '' on
        all errors so an offline player just blanks the output."""
        rec = _admin_player_record(self._host_spec) or _admin_player_record(self._host)
        if rec and rec.get("zoneName"):
            return rec["zoneName"]
        xml = self._fetch_device_xml()
        m = re.search(r"<roomName>([^<]+)</roomName>", xml) if xml else None
        return unescape_xml(m.group(1)).strip() if m else ""

    def _resolve_uuid(self):
        """Return the player's RINCON UUID — required when building the
        queue URI for playlist playback. Admin registry first (cheap),
        falls back to <UDN>uuid:RINCON_xxx</UDN> from the device XML.
        The Admin record is asked every time (a dict lookup): a
        speaker replaced under the same name / IP has a new UUID there,
        and a cached old one made every playlist preset fail
        (x-rincon-queue:<old>#0) until a restart."""
        rec = _admin_player_record(self._host_spec) or _admin_player_record(self._host)
        if rec and rec.get("uuid"):
            self._uuid = rec["uuid"]
            return self._uuid
        if self._uuid:
            return self._uuid
        xml = self._fetch_device_xml()
        if xml:
            m = re.search(r"<UDN>uuid:([A-Za-z0-9_-]+)</UDN>", xml)
            if m:
                self._uuid = m.group(1)
        return self._uuid

    def _verify_host_identity(self, host=None):
        """Confirm the resolved IP (``host``, default self._host) still
        belongs to the speaker this instance is bound to.

        Returns True when the identity is confirmed OR when there is
        nothing to compare against (no cached UUID anywhere); None when
        the check could not run (speaker didn't answer) — the caller
        proceeds but must not treat the IP as verified; False only on a
        POSITIVE mismatch — the device answered with a UDN that doesn't
        match the UUID we expect for self._host_spec. That means DHCP
        has given this IP to a different Sonos speaker; the caller
        clears self._host so the next tick re-resolves via the admin
        registry (which matches by UUID/MAC, not IP) instead of
        silently controlling the wrong room.
        """
        expected = ""
        rec = _admin_player_record(self._host_spec)
        if rec and rec.get("uuid"):
            expected = rec["uuid"]
        elif self._uuid:
            expected = self._uuid
        elif self._host_spec and self._host_spec.upper().startswith("RINCON_"):
            expected = self._host_spec
        if not expected:
            return True  # Nothing to compare against — trust the resolver.
        xml = self._fetch_device_xml(host)
        if not xml:
            # Transient network failure — don't falsely accuse, but don't
            # vouch for the IP either; the next call checks again.
            return None
        m = re.search(r"<UDN>uuid:([A-Za-z0-9_-]+)</UDN>", xml)
        if not m:
            return None  # Non-Sonos reply or truncated — don't guess.
        return m.group(1) == expected

    # A verified address is checked again after this long: another
    # speaker can take it over without the old one ever going offline
    # (two speakers swapping DHCP leases while neither is noticed).
    REVERIFY_S = 600.0

    def _gate_host(self, host):
        """Run the identity check for ``host`` unless it is already
        verified. Returns False only on a positive mismatch."""
        return self._check_host(host) is not False

    def _check_host(self, host):
        """True = verified (now or recently) or nothing to compare,
        False = another speaker answers at ``host``, None = it could
        not be checked (no answer to the device description)."""
        if not host:
            return True
        now = time.monotonic()
        if host == self._last_verified_host \
                and now - self._verified_at < self.REVERIFY_S:
            return True
        result = self._verify_host_identity(host)
        if result is True:
            self._last_verified_host = host
            self._verified_at = now
        return result

    def _tick_work(self):
        # Keep the shared NOTIFY listener alive. It's class-level, so a
        # single crash blinds EVERY player in the project to events
        # until the HomeServer restarts — months-without-restart class
        # of bug. This fast-pathed watchdog costs one is_alive() call
        # in steady state and rebinds (on the same port, so existing
        # Sonos subscriptions keep delivering) when the thread died.
        try:
            rebound = _ensure_listener_alive(self._notify_port,
                                             logger=self.logger)
            if rebound is not None and rebound != self._notify_port:
                self._notify_port = rebound
            # Surface counters so the integrator can see in the debug
            # page whether rebinds are happening.
            if _listener_rebinds or _listener_last_crash:
                self.fw.run_in_context(self._publish_listener_health, ())
        except Exception:
            # The watchdog must never cause a tick to fail — if the
            # rebind itself threw, the next tick tries again.
            pass

        # Re-resolve the host on each tick so DHCP renumbering is picked up
        # automatically when the admin registry refreshes.
        if self._host_spec:
            resolved = resolve_host_spec(self._host_spec)
            if resolved and resolved != self._host:
                # Resolver handed us a different IP than last tick.
                # Treat the new IP as unverified until the UDN check
                # below confirms it.
                self._host = resolved
                self._last_verified_host = ""
            elif resolved:
                self._host = resolved
            if resolved:
                self._unresolved_ticks = 0
            elif self._host and _admin_modules(self._host_spec):
                # The Admin no longer has an address for this name /
                # UUID / MAC: the speaker was removed or renamed, or
                # another speaker took its address. Polling the old
                # address showed whatever stands there now as Online.
                # Twice in a row, so a registry being reloaded does not
                # make it flicker.
                self._unresolved_ticks += 1
                if self._unresolved_ticks >= 2:
                    self._host = ""
                    self._last_verified_host = ""
                    self.fw.run_in_context(self._write_error, ("NO_HOST_CONFIGURED",))
        if not self._host:
            self._go_offline()
            return
        # Keep the auto callback URL current: a listener that had to
        # rebind on another port, or a HomeServer that got a new IP,
        # would otherwise leave every subscription delivering into
        # the void while renewals keep "succeeding". After the host
        # is resolved: the route towards the speaker picks the
        # interface (no host yet gave the default route or 127.0.0.1).
        if self._callback_auto:
            try:
                ip = _get_local_lan_ip(self._host)
                if ip:
                    self._callback_base = "http://{}:{}".format(ip, self._notify_port)
            except Exception:  # noqa: BLE001
                pass

        # Identity gate. We only pay for device_description.xml when
        # the IP has actually changed since the last confirmed check,
        # so steady-state cost is zero. A positive mismatch takes the
        # player offline this tick; next tick re-resolves cleanly.
        verdict = self._check_host(self._host)
        if verdict is False:
            self.fw.run_in_context(
                self._write_error, ("HOST_IDENTITY_MISMATCH",))
            self._host = ""
            self._last_verified_host = ""
            self._go_offline()
            return
        if verdict is None:
            # The device description got no answer: this poll failed.
            # Going on to GetTransportInfo waited out a second deadline
            # (with the zone name a third) before Online dropped.
            ok = False
        else:
            # Status poll fallback (cheap on LAN).
            poll_started = time.monotonic()
            ok, body, _err = self._soap("AVTransport", "GetTransportInfo", ENV_GET_TRANSPORT)
        if ok:
            # Refresh the player's Sonos Zone Name (Admin registry, or one
            # GET); also picks up renames made in the Sonos app. Only
            # once the speaker answered.
            zone = self._fetch_zone_name()
            if zone and zone != self._last_zone_name:
                self._last_zone_name = zone
                self.fw.run_in_context(self._publish_zone_name, ())
            state = extract_response_field(body, "CurrentTransportState")
            vol = self._get_volume_blocking()
            mute_ok, mute_body, _err = self._soap("RenderingControl", "GetMute", ENV_GET_MUTE)
            mute = (extract_response_field(mute_body, "CurrentMute") == "1") if mute_ok else None
            play_mode = self._get_play_mode_blocking()
            actions = self._get_transport_actions_blocking()
            pos_ok, pos_body, _err = self._soap("AVTransport", "GetPositionInfo", ENV_GET_POSITION)
            title = artist = album = album_art = stream_content = ""
            # None = position unknown this poll: keep the last track
            # and group information instead of blanking it.
            track_uri = None
            if pos_ok:
                track_uri = extract_response_field(pos_body, "TrackURI") or ""
                meta_raw = extract_response_field(pos_body, "TrackMetaData") or ""
                meta = unescape_xml(meta_raw)
                t = re.search(r"<dc:title>([^<]*)</dc:title>", meta)
                if t:
                    title = unescape_xml(t.group(1))
                a = re.search(r"<dc:creator>([^<]*)</dc:creator>", meta)
                if a:
                    artist = unescape_xml(a.group(1))
                al = re.search(r"<upnp:album>([^<]*)</upnp:album>", meta)
                if al:
                    album = unescape_xml(al.group(1))
                aa = (re.search(r"<upnp:albumArtURI>([^<]*)</upnp:albumArtURI>", meta)
                      or re.search(r"<r:albumArtURI>([^<]*)</r:albumArtURI>", meta))
                if aa:
                    album_art = unescape_xml(aa.group(1))
                # Keep dc:title and streamContent separate — the LBS
                # picks the best one (and rejects URL-leaks) in
                # _resolve_title at the apply step.
                sc = re.search(r"<r:streamContent>([^<]*)</r:streamContent>", meta)
                if sc:
                    stream_content = unescape_xml(sc.group(1))
            if getattr(self._poll_tls, "cut", False):
                # The speaker answered GetTransportInfo and then hung:
                # the rest of the poll was skipped (see _soap). Offline,
                # instead of Online = 1 through a minute and more of
                # cut-off reads and renewals.
                ok = False
        if ok:
            self.fw.run_in_context(
                self._apply_status_poll,
                (True, state, vol, mute, title, artist, album, album_art,
                 play_mode, track_uri, actions, stream_content, poll_started),
            )
            self._check_events_alive(
                state, vol, mute, poll_started,
                track=None if track_uri is None else (track_uri, title, stream_content))
        else:
            self.fw.run_in_context(
                self._apply_status_poll,
                (False, None, None, None, "", "", "", "", None, "", None, ""),
            )

        was_reachable = self._reachable
        self._reachable = bool(ok)
        if not ok:
            # While a speaker is gone its IP can be handed to another
            # speaker; re-check the UDN before trusting that IP again.
            self._last_verified_host = ""
        if not ok:
            # SUBSCRIBE against an unreachable speaker only burns
            # timeouts; the next successful poll takes care of it.
            return
        if was_reachable is False:
            # Back after being unreachable: it may have rebooted and
            # forgotten our subscriptions, while our SIDs look valid for
            # up to SubTimeout. Renew right away: a rebooted speaker
            # answers 412 and gets a fresh SUBSCRIBE, after a short
            # dropout the same SID is kept (no orphaned second pair
            # left sending events until it expires).
            self._renew_av_now = self._renew_rc_now = True
        self._maintain_subscriptions()

    def _check_events_alive(self, state, vol, mute, now, track=None):
        """A speaker that rebooted between two polls has forgotten our
        subscriptions, yet they look valid here until their renewal is
        due (up to half an hour): the room ran on polls only. When the
        poll sees a change that no event reported since the previous
        poll, renew that subscription now - a rebooted speaker answers
        412 and gets a fresh SUBSCRIBE; otherwise it costs one renewal."""
        prev, self._prev_poll = self._prev_poll, (now, state, vol, mute, track)
        if prev is None:
            return
        since = prev[0]

        def changed(a, b):
            return a is not None and b is not None and a != b and a != -1 and b != -1
        # A new track or stream title counts too: a playing speaker
        # rarely changes state, and a quiet room never its volume.
        if self._sid_av and (changed(state, prev[1]) or changed(track, prev[4])) \
                and self._notify_av_at < since:
            self._renew_av_now = True
        if self._sid_rc and (changed(vol, prev[2]) or changed(mute, prev[3])) \
                and self._notify_rc_at < since:
            self._renew_rc_now = True

    def _go_offline(self):
        """No usable speaker this tick (unresolvable Host, identity
        mismatch): show it as offline instead of leaving Online and
        Subscribed at their last values indefinitely. The
        SIDs belong to whatever speaker they were made with — drop them
        so its events can't keep arriving under our routing key."""
        self._reachable = False
        self._drop_subscriptions()
        self.fw.run_in_context(
            self._apply_status_poll,
            (False, None, None, None, "", "", "", "", None, "", None, ""),
        )

    def _drop_subscriptions(self):
        self._sid_av = ""
        self._sid_rc = ""
        self._sub_av_exp = 0.0
        self._sub_rc_exp = 0.0
        self._renew_av_now = False
        self._renew_rc_now = False

    def _maintain_subscriptions(self):
        if not self._callback_base or not self._host_spec:
            return
        # Monotonic clock here is critical for long-term stability:
        # the renewal deadline math (self._sub_*_exp - now) drives
        # every subscription refresh. If wall-clock stepped backward
        # by an hour (NTP sync after a bad RTC boot, DST on a HS
        # misconfigured with a floating-tz, or an integrator setting
        # the time by hand), the deadline suddenly looks far in the
        # future for the next hour of real time. Meanwhile the Sonos
        # device's own 300-second subscription timer keeps counting
        # forward and silently drops our subscription — NOTIFY events
        # stop arriving until wall-clock catches up to the old
        # timestamp. Using time.monotonic() for both the deadline and
        # the comparison makes renewal behavior immune to wall-clock
        # steps in either direction.
        if self._callback_base != self._sub_callback_base:
            # Renewals keep the callback a SID was created with, so a
            # changed callback URL needs brand-new subscriptions.
            if self._sub_callback_base:
                self._drop_subscriptions()
            self._sub_callback_base = self._callback_base
        now = time.monotonic()
        # URL-encode the routing key (typically a UUID; may also be a MAC
        # with colons). The NotifyHandler URL-decodes before lookup.
        rk = urllib.parse.quote(self._host_spec, safe="")
        cb_av = "{}/upnp/{}/av".format(self._callback_base, rk)
        cb_rc = "{}/upnp/{}/rc".format(self._callback_base, rk)

        if not self._sid_av or self._renew_av_now \
                or (self._sub_av_exp - now) < self._renew_threshold_s:
            self._subscribe_or_renew("av", "AVTransport", cb_av)
        if not self._sid_rc or self._renew_rc_now \
                or (self._sub_rc_exp - now) < self._renew_threshold_s:
            self._subscribe_or_renew("rc", "RenderingControl", cb_rc)

    def _subscribe_or_renew(self, short, service_name, callback_url):
        path = EVENT_PATHS[short]
        sid_attr = "_sid_" + short
        exp_attr = "_sub_" + short + "_exp"
        existing_sid = getattr(self, sid_attr)

        if existing_sid:
            # Renew with existing SID.
            status, headers = self._upnp(
                "SUBSCRIBE", path,
                {"SID": existing_sid, "TIMEOUT": "Second-{}".format(self._sub_timeout_s)},
            )
            if status is None:
                # No answer: keep the SID and try again next tick. A
                # fresh SUBSCRIBE now would leave the old one running
                # on the speaker if it was only a short dropout.
                return
            setattr(self, "_renew_" + short + "_now", False)
            if status >= 500 and getattr(self, exp_attr) > time.monotonic():
                # The speaker is busy, not saying the SID is unknown:
                # keep it and renew again next tick. A fresh SUBSCRIBE
                # here left one more live subscription on the speaker
                # for every failed renewal.
                return
            if status >= 400:
                # 412: the speaker no longer knows the SID (rebooted,
                # expired) - or it kept failing until the SID expired.
                setattr(self, sid_attr, "")
                setattr(self, exp_attr, 0.0)
                existing_sid = ""
                if status < 500:
                    # A restarted speaker forgot the other one as well;
                    # in a quiet room no poll would ever show it.
                    other = "rc" if short == "av" else "av"
                    if getattr(self, "_sid_" + other):
                        setattr(self, "_renew_" + other + "_now", True)
            else:
                new_sid = headers.get("sid", existing_sid)
                granted = self._sub_timeout_s
                m = re.search(r"Second-(\d+)", headers.get("timeout", ""))
                if m:
                    granted = int(m.group(1))
                setattr(self, sid_attr, new_sid)
                # Monotonic — paired with the time.monotonic() in
                # _maintain_subscriptions and _publish_sub_state. Do
                # NOT mix with time.time() anywhere these fields are
                # compared, or the deadline arithmetic goes wrong on
                # wall-clock steps.
                setattr(self, exp_attr, time.monotonic() + granted)
                self.fw.run_in_context(self._publish_sub_state, ())
                return

        # Initial SUBSCRIBE.
        if self.debug is not None:
            self.fw.run_in_context(self._inc_debug, ("Subscribe attempts",))
        status, headers = self._upnp(
            "SUBSCRIBE", path,
            {
                "CALLBACK": "<{}>".format(callback_url),
                "NT": "upnp:event",
                "TIMEOUT": "Second-{}".format(self._sub_timeout_s),
            },
        )
        if status is None or status >= 400:
            self.fw.run_in_context(self._write_error, ("SUBSCRIBE_FAILED",))
            return
        new_sid = headers.get("sid", "")
        granted = self._sub_timeout_s
        m = re.search(r"Second-(\d+)", headers.get("timeout", ""))
        if m:
            granted = int(m.group(1))
        setattr(self, sid_attr, new_sid)
        setattr(self, exp_attr, time.monotonic() + granted)
        self.fw.run_in_context(self._publish_sub_state, ())

    # ----- Output marshalling (runs in node context) -----------------------

    # Separator string inserted between repetitions when a marquee
    # cycles past the end of the source text. Three spaces is the
    # usual convention — wide enough to read where one repetition
    # ends and the next begins.
    _MARQUEE_SEP = "   "

    @classmethod
    def _compute_marquee_view(cls, text, pos, max_len):
        """Pure helper: return the substring of length max_len
        starting at scroll position ``pos``. The source string is
        looped via ``text + sep + text + sep`` so slicing past the
        end wraps cleanly. Texts at or below max_len return as-is."""
        if not text or max_len <= 0:
            return text or ""
        if len(text) <= max_len:
            return text
        cycled = text + cls._MARQUEE_SEP
        n = len(cycled)
        pos = pos % n
        # Double-buffer for cheap wrap-around slicing.
        return (cycled + cycled)[pos:pos + max_len]

    def _publish_text(self, key, full_text):
        """Emit a text output, applying marquee scroll when the text
        exceeds ``self._max_text_length`` and the integrator has
        opted in via the Admin's Player Defaults / Advanced overrides.
        Idempotent at the view level — if the (possibly scrolled)
        view didn't change since the last write, the KNX broadcast
        is suppressed."""
        if full_text is None:
            full_text = ""
        state = self._marquee_state.get(key)
        if state is None:
            # Output not registered for marquee — write directly.
            self._set_out(key, to_iso_bytes(full_text))
            return
        if state["text"] != full_text:
            # Underlying content changed — restart the scroll cycle
            # so the visualisation always reads from the beginning.
            state["text"] = full_text
            state["pos"] = 0
            self._ensure_marquee()
        view = self._compute_marquee_view(
            full_text, state["pos"], self._max_text_length
        )
        if view == state["last_view"]:
            return  # SBC at the view level.
        state["last_view"] = view
        self._set_out(key, to_iso_bytes(view))

    def _note_sound_path(self, text):
        if self.debug is not None:
            self.debug.set("Sound path", str(text))

    def _marquee_needed(self):
        max_len = self._max_text_length
        if max_len <= 0:
            return False
        return any(len(st.get("text") or "") > max_len
                   for st in self._marquee_state.values())

    def _ensure_marquee(self):
        """Arm the 1 s scroll timer when a text needs scrolling and it
        is not armed yet. Node context only. Also re-arms a timer that
        should have fired long ago, so a lost timer cannot stop the
        scrolling for good."""
        now = time.monotonic()
        stale = now - getattr(self, "_marquee_armed_at", 0.0) > 30
        if (not getattr(self, "_marquee_armed", False) or stale) \
                and self._marquee_needed():
            self._marquee_armed = True
            self._marquee_armed_at = now
            self.fw.set_timer("Marquee", 1)

    def _marquee_tick(self):
        """Advance the scroll position one character for every text
        output whose underlying value exceeds the configured max
        length, and re-emit each one's new view. No-op when marquee
        is disabled or every text fits."""
        max_len = self._max_text_length
        if max_len <= 0:
            return
        for key, state in self._marquee_state.items():
            text = state.get("text") or ""
            if len(text) <= max_len:
                continue
            state["pos"] += 1
            view = self._compute_marquee_view(text, state["pos"], max_len)
            if view == state["last_view"]:
                continue
            state["last_view"] = view
            self._set_out(key, to_iso_bytes(view))

    def _absolute_album_art(self, uri):
        """Sonos returns album-art URIs as relative paths (/getaa?...).
        Prepend http://<host>:1400 so the integrator can drop the URI
        straight into a Gira visualisation tile."""
        if not uri:
            return ""
        if uri.startswith("http://") or uri.startswith("https://"):
            return uri
        if uri.startswith("/") and self._host:
            return "http://{}:1400{}".format(self._host, uri)
        return uri

    def _group_info_string(self):
        """Human-friendly group info string.
        - Coordinator / standalone: empty (use IsCoordinator=1 as signal)
        - Slave: master's ZoneName when admin knows it, else the raw UUID.
        """
        if not self._last_group_master:
            return ""
        rec = _admin_player_record(self._last_group_master)
        if rec and rec.get("zoneName"):
            return rec["zoneName"]
        return self._last_group_master

    def _resolve_title(self, dc_title, stream_content, track_uri=None):
        """Pick the best human-readable title from the metadata Sonos
        reports. streamContent is the ICY 'now playing' label radio
        stations send, so it wins when available; dc:title is the
        track title for queue playback. Either can legitimately be
        empty, AND either can legitimately contain a stream URL
        before the real metadata arrives. URL-shaped values get
        rejected and we fall back to the active preset name (without
        the "Loading: " prefix). Final fallback is empty string."""
        for candidate in (stream_content, dc_title):
            if candidate and not _is_url_like_title(candidate):
                return _friendly_title(candidate)
        uri = track_uri or ""
        # Inputs without metadata: name the source rather than show
        # the last preset, which is no longer what is playing.
        if uri.startswith("x-sonos-htastream:"):
            return "TV"
        if uri.startswith("x-rincon-stream:"):
            return "Line-In"
        if uri.startswith("x-rincon:"):
            # Group member: it plays the coordinator's content, not
            # this player's last preset.
            return ""
        name = self._active_station_name or ""
        if name.startswith("Loading: "):
            name = name[len("Loading: "):]
        return name

    def _set_out(self, key, value):
        """set_output with send-by-change. Every NOTIFY and poll calls
        _publish_outputs, which used to rewrite ~25 outputs each time:
        a volume drag in the Sonos app then meant 25 telegrams per
        event per player, and re-sending an unchanged Volume while a
        SetVolume was in flight made KNX sliders snap back."""
        if self._out_cache.get(key, _UNSET) == value:
            return
        self._out_cache[key] = value
        if key == "IsPlaying":
            sent = self.__dict__.setdefault("_is_playing_sent", [])
            sent.append((value, time.monotonic()))
            del sent[:-8]
        self.fw.set_output(key, value)

    def _is_playing_echo(self, value):
        """True when a PlayPause telegram is the echo of our own
        IsPlaying output (a visualisation toggle shares one group
        address for both). IsPlaying drops to 0 for a moment at every
        track change (TRANSITIONING); taken as a command, that 0 paused
        the player at the end of each song."""
        # Every IsPlaying value sent comes back once, in order. Compare
        # with the oldest one not back yet: at a track change 1 -> 0 -> 1
        # can both be sent before the echo of the 0 arrives, and the
        # current value (1) would take that 0 for a real Pause.
        sent = self.__dict__.setdefault("_is_playing_sent", [])
        now = time.monotonic()
        while sent and now - sent[0][1] > 2.0:
            sent.pop(0)
        if sent and sent[0][0] == (1 if value else 0):
            sent.pop(0)
            return True
        return False

    def _publish_outputs(self):
        self._set_out("Online", 1 if self._online else 0)
        # State stays a direct write — it's a short enumerable string
        # ("Playing" / "Paused" / …) that wouldn't usefully scroll.
        self._set_out("State", to_iso_bytes(self._last_state))
        # Discrete state booleans — exactly one is 1 at any time when
        # we have a known state (all 0 when state hasn't been read yet).
        self._publish_state_flags()
        self._publish_allowed_flags()
        # While a requested value is still on its way, the speaker can
        # report intermediate values (0 -> 5 -> 0: the 5 lands first).
        # Publishing them would echo back over a shared group address
        # as new requests and start an endless 5/0 loop — hold the
        # output until the wanted value is confirmed or given up.
        if self._last_volume >= 0 and self._want_volume is None:
            self._set_out("Volume", float(self._last_volume))
        if self._last_mute is not None and self._want_mute is None:
            self._set_out("Mute", 1 if self._last_mute else 0)
        # Long-text outputs route through _publish_text so they can
        # scroll marquee-style when the integrator has opted in via
        # the Admin's marqueeMaxLength setting.
        self._publish_text("Title", self._last_title)
        self._publish_text("Artist", self._last_artist)
        self._publish_text("Album", self._last_album)
        self._set_out("AlbumArtURI", to_iso_bytes(self._last_album_art))
        if self._want_shuffle is None:
            self._set_out("ShuffleState", 1 if self._last_shuffle else 0)
            self._set_out("RepeatState", 1 if self._last_repeat else 0)
        self._publish_text("GroupInfo", self._group_info_string())
        self._set_out("IsCoordinator", 0 if self._last_group_master else 1)
        self._set_out("ActiveStation", float(self._active_station))
        self._publish_text("ActiveStationName", self._active_station_name)
        self._publish_text("ZoneName", self._last_zone_name)

    def _publish_state_flags(self):
        s = self._last_state
        self._set_out("IsPlaying", 1 if s == "Playing" else 0)
        self._set_out("IsPaused", 1 if s == "Paused" else 0)
        self._set_out("IsStopped", 1 if s == "Stopped" else 0)
        self._set_out("IsTransitioning", 1 if s == "Transitioning" else 0)

    def _publish_allowed_flags(self):
        a = self._last_allowed
        self._set_out("PlayAllowed",    1 if a["play"]    else 0)
        self._set_out("PauseAllowed",   1 if a["pause"]   else 0)
        self._set_out("StopAllowed",    1 if a["stop"]    else 0)
        self._set_out("NextAllowed",    1 if a["next"]    else 0)
        self._set_out("PrevAllowed",    1 if a["prev"]    else 0)
        self._set_out("ShuffleAllowed", 1 if a["shuffle"] else 0)
        self._set_out("RepeatAllowed",  1 if a["repeat"]  else 0)

    def _publish_zone_name(self):
        self._publish_text("ZoneName", self._last_zone_name)

    def _publish_listener_health(self):
        if self.debug is None:
            return
        if _listener_rebinds:
            self.debug.set("Notify rebinds", int(_listener_rebinds))
        if _listener_last_crash:
            self.debug.set("Notify last crash", _listener_last_crash)

    def _publish_sub_state(self):
        # Monotonic — the _sub_*_exp fields are stored on the monotonic
        # clock; comparing them against time.time() would produce
        # nonsense readings on a HomeServer whose wall clock has
        # stepped away from monotonic (every NTP sync does this a
        # little, every DST change a lot).
        now = time.monotonic()
        subscribed = bool(self._sid_av and self._sid_rc
                          and self._sub_av_exp > now and self._sub_rc_exp > now)
        self._set_out("Subscribed", 1 if subscribed else 0)
        if self.debug is not None:
            self.debug.set("Subscription av exp", float(max(0, self._sub_av_exp - now)))
            self.debug.set("Subscription rc exp", float(max(0, self._sub_rc_exp - now)))

    def _apply_status_poll(self, online, state, volume, mute, title, artist,
                           album="", album_art="", play_mode=None, track_uri="",
                           actions=None, stream_content="", started_at=None):
        if self.debug is not None:
            self.debug.inc("Status polls")
            self.debug.timestamp("Last poll")
        self._online = online
        if online:
            self._clear_error_if_stale()
        if (online and started_at is not None
                and self._state_event_at > started_at):
            # A NOTIFY or command result arrived while this poll's ~7
            # requests were in flight; its values are newer. Applying
            # the poll would put e.g. the old volume on KNX with no
            # further event to correct it.
            self._publish_outputs()
            self._publish_sub_state()
            return
        if state:
            self._last_state = _normalize_state(state)
        if volume is not None:
            self._last_volume = volume
        if mute is not None:
            self._last_mute = mute
        # Track metadata: always overwrite when we got an online poll
        # back, regardless of whether the individual field was empty.
        # Radio streams have no <dc:creator>/<upnp:album>, so a stale
        # Artist / Album from the previous Spotify track would
        # otherwise stay on the output. An offline poll (online=False
        # passes empty strings) keeps the last known values so a
        # transient network glitch doesn't blank the display.
        # track_uri None means GetPositionInfo failed while the
        # speaker was otherwise reachable: one dropped request must not
        # blank Title/Artist or make a group member look standalone.
        pos_known = track_uri is not None
        if track_uri is None:
            track_uri = ""
        if online and pos_known:
            self._last_title = self._resolve_title(title, stream_content, track_uri)
            self._last_artist = artist
            self._last_album = album
            self._last_album_art = self._absolute_album_art(album_art)
        if play_mode:
            self._last_shuffle, self._last_repeat = play_mode_to_flags(play_mode)
        self._settle_wants()
        if pos_known and (track_uri or online):
            # Refresh group membership only when we actually had a poll;
            # offline players keep their last known state.
            self._last_group_master = extract_group_master_uuid(track_uri)
        if actions is not None:
            self._last_allowed = parse_transport_actions(actions)
        elif not online:
            # Lost contact — every transport action becomes unavailable
            # so the visualisation greys out instead of inviting clicks
            # that would just write to LastError.
            self._last_allowed = dict(_DEFAULT_ALLOWED)
        self._publish_outputs()
        self._publish_sub_state()

    def _mark_state(self, state):
        self._state_event_at = time.monotonic()
        new = _normalize_state(state)
        if new == self._last_state:
            return
        self._last_state = new
        self._set_out("State", to_iso_bytes(self._last_state))
        self._publish_state_flags()

    def _mark_play_mode(self, shuffle, repeat):
        s = bool(shuffle)
        r = bool(repeat)
        self._state_event_at = time.monotonic()
        self._last_shuffle, self._last_repeat = s, r
        if self._want_shuffle is not None:
            if (self._want_shuffle, self._want_repeat) != (s, r):
                return          # intermediate result; see _publish_outputs
            self._want_shuffle = self._want_repeat = None
        self._set_out("ShuffleState", 1 if s else 0)
        self._set_out("RepeatState", 1 if r else 0)

    def _mark_volume(self, level):
        # Send-by-change. Without this guard, every NOTIFY / poll
        # re-broadcasts the same value to the KNX bus, which then
        # echoes back to a SetVolume input wired to the same GA and
        # we never stop dispatching SOAP. See on_calc's matching
        # input-side suppression which catches the same echo on the
        # other end.
        level = int(level)
        self._state_event_at = time.monotonic()
        self._last_volume = level
        if self._want_volume is not None:
            if self._want_volume != level:
                return          # intermediate result; see _publish_outputs
            self._want_volume = None
        self._set_out("Volume", float(level))

    def _mark_mute(self, mute):
        m = bool(mute)
        self._state_event_at = time.monotonic()
        self._last_mute = m
        if self._want_mute is not None:
            if self._want_mute != m:
                return          # intermediate result; see _publish_outputs
            self._want_mute = None
        self._set_out("Mute", 1 if m else 0)

    def _mark_active_station(self, idx, name=""):
        """Update the ActiveStation + ActiveStationName outputs after a
        successful preset start. ``idx`` is the preset number
        position in the Admin library (0 = unknown); ``name`` is the
        preset's display name. Also persists the pair to the retentive
        store so the choice survives a HomeServer restart."""
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = 0
        self._active_station = idx
        self._active_station_name = name or ""
        self._set_out("ActiveStation", float(idx))
        self._publish_text("ActiveStationName", self._active_station_name)
        self._persist_active_preset()

    def _persist_active_preset(self):
        """Write the current ActiveStation + ActiveStationName to the
        PersistedActivePreset retentive store. Called from node context
        (every _mark_active_station path) so set_store is legal here.
        Silently swallows the rare serialization / store failure rather
        than surfacing it on LastError — persistence is best-effort
        polish, not control-critical."""
        try:
            payload = json.dumps({
                "idx":  int(self._active_station or 0),
                "name": (self._active_station_name or "")[:1000],   # a store keeps 10,000 bytes
            }, separators=(",", ":"))
            self.fw.set_store(
                "PersistedActivePreset",
                payload.encode("iso-8859-15", "replace"),
            )
        except Exception:
            pass

    def _restore_active_preset(self, store):
        """Read PersistedActivePreset back at on_init and republish the
        outputs so the visualisation shows the last-known preset
        immediately, before any SOAP poll or NOTIFY arrives. Bad / empty
        / missing stores leave the defaults in place."""
        try:
            raw = store["PersistedActivePreset"].value
        except Exception:
            return
        if isinstance(raw, bytes):
            try:
                raw = raw.decode("iso-8859-15", errors="replace")
            except Exception:
                return
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        try:
            idx = int(data.get("idx") or 0)
        except (TypeError, ValueError):
            idx = 0
        name = data.get("name") or ""
        if not isinstance(name, str):
            return
        if idx <= 0 and not name:
            return
        self._active_station = idx
        self._active_station_name = name
        # Publish via the same path a fresh dispatch uses so marquee /
        # SBC bookkeeping stays consistent.
        self._set_out("ActiveStation", float(idx))
        self._publish_text("ActiveStationName", name)

    def _mark_active_station_loading(self, idx, name):
        """Optimistic in-flight update for the ActiveStationName output.
        Called the moment the integrator triggers a preset, before any
        SOAP completes. Prefixed with "Loading: " so the visualisation
        can show the change-in-progress; the prefix is dropped on
        success via _mark_active_station. On failure the prefix stays
        until the next preset is started — LastError carries the why."""
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = 0
        self._active_station = idx
        label = "Loading: " + (name or "")
        self._active_station_name = label
        self._set_out("ActiveStation", float(idx))
        self._publish_text("ActiveStationName", label)

    def _write_error(self, code):
        if self.debug is not None:
            # debug.set only accepts int/float/str — never bytes. Earlier
            # builds passed iso-8859-15 bytes here and threw ValueError on
            # every error write, which the HomeServer surfaced as a noisy
            # exception counter in the debug page.
            self.debug.set("Last error", str(code))
        self._error_at = time.monotonic()
        self._publish_text("LastError", str(code))

    def _clear_error_if_stale(self):
        """LastError is "empty when healthy": a successful poll clears it,
        but only once it has been visible for ERROR_HOLD_S so a KNX
        visualisation actually gets to show a failed command."""
        if self._error_at and time.monotonic() - self._error_at >= ERROR_HOLD_S:
            self._error_at = 0.0
            if self.debug is not None:
                self.debug.set("Last error", "-")
            self._publish_text("LastError", "")

    def _inc_debug(self, key):
        if self.debug is not None:
            self.debug.inc(key)
