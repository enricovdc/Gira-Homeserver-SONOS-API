"""LBS 22001 - Sonos Admin.

Singleton (one instance per HomeServer) that starts a small HTTP server
on port 8080 and serves a single-page web UI for managing the Sonos
integration:

  - Discovered + manually-added players (identified by IP and/or MAC).
  - A library of playable presets (radio stations, favorites,
    playlists, Sonos saved queues, and line-in sources).
  - Sonos Cloud Control API OAuth credentials and token capture.

It runs both periodic and KNX-triggerable SSDP discovery, exposes the
latest scan result on a structured output (newline-separated
``ip;uuid;model`` list), and maintains a class-level **player registry**
that LBS 22000 (Sonos Player) consults whenever its ``Host`` input is a
friendly name or a MAC address instead of a literal IP. This makes the
configured player references survive DHCP renumbering on networks that
don't reserve addresses.

Backward compatibility: LBS 22000 still works standalone. If no Admin
instance is on the canvas, ``Host`` must be an IP, exactly as before.
When Admin is present and a player's IP changes, the next ARP refresh
picks it up and LBS 22000's next tick uses the new IP.

This module supersedes the previously-separate LBS 22001 Sonos Discover
and LBS 22002 Sonos Admin nodes. Discover's KNX-friendly outputs
(``Result``, ``Count``, ``Error``) are present here as
``DiscoveredPlayers``, ``LastDiscoveryCount`` and ``LastError``; its
``Trigger`` input is the existing ``TriggerDiscovery``; its ``Timeout``
input is the new ``DiscoveryTimeout``.
"""

import base64
import hashlib
import html as _html
import http.client
import json
import math
import os
import random
import re
import socket
import sys
import threading
import time
import types
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests


ADMIN_PORT_DEFAULT = 8080
# Fallbacks when E2 / 8080 is taken. Not 8081-8083: those are the
# Player blocks' NOTIFY listener ports, and an Admin sitting on 8081
# pushed the listener to 8082 — closed on sites that open only 8081
# from the speaker VLANs.
ADMIN_PORT_FALLBACKS = (8090, 8091, 8092)
# The HomeServer's own start page (/main-site/hs.js) has a built-in
# "Manage Sonos Favorites" tile. It sends HEAD /sonos/ through the HS
# forwarding and shows the tile when the answer is 501 with "Sonos" in
# the Server header; the tile then links to the fixed address
# http://<HS>:18080/playlist.html. We answer that probe and redirect
# that address to the admin UI (https://<HS>/sonos/ when the HS
# forwarding is usable, else the LAN page).
HS_TILE_PORT = 18080
HS_TILE_PATH = "/playlist.html"

# Periodic SSDP refresh + ARP-table reload cadence.
DEFAULT_AUTO_DISCOVER_S = 300
ARP_PATH = "/proc/net/arp"

SSDP_HOST = "239.255.255.250"
SSDP_PORT = 1900
SSDP_TARGETS = [
    "urn:schemas-upnp-org:device:ZonePlayer:1",
    "urn:smartspeaker-audio:service:SpeakerGroup:1",
]
# Asked only when the targets above got no answer: every speaker
# replies about 20 times to ssdp:all, which with 100+ speakers floods
# the receive buffer and loses replies.
SSDP_FALLBACK_TARGET = "ssdp:all"
SSDP_MAX_FOUND = 512          # replies kept per scan (spoofed floods)
DESCRIPTION_MAX_BYTES = 256 * 1024
TOPOLOGY_MAX_BYTES = 4 * 1024 * 1024   # a 300-speaker household is ~1 MB
BROWSE_MAX_BYTES = 4 * 1024 * 1024     # one Browse page (<= 100 entries)
DISCOVERY_WORKERS = 16
IGNORED_MAX = 512

# Sonos Cloud Control API OAuth endpoints. The LBS only collects + stores
# tokens; actual cloud API calls are out of scope for this module and
# happen elsewhere if a future LBS needs the fallback.
SONOS_AUTHORIZE_URL = "https://api.sonos.com/login/v3/oauth"
SONOS_TOKEN_URL = "https://api.sonos.com/login/v3/oauth/access"


# ---------------------------------------------------------------------------
# Shared registry — class-level so LBS 22000 can read it without explicit
# inter-instance wiring. Guarded by a single lock.
# ---------------------------------------------------------------------------

# Per-player preset slots are a fixed-size sparse list. Slots 1..10 are
# reserved for the player's own presets (configured under each player
# card); global presets occupy indices 11..(10 + len(_stations)) so the
# index of any given global preset is identical across every player —
# wiring StartRadio = 14 to a KNX button picks the same global preset
# regardless of which player block receives it. Per-player slots can be
# sparse: a player with only slots 1 + 4 configured leaves 2/3/5/.../10
# empty (lookups return None, PresetNextPrev skips them).
PER_PLAYER_PRESET_SLOTS = 10

_registry_lock = threading.RLock()
_players = {}     # id(str) -> {"id","name","ip","mac","uuid","model","source",
                  #              "presets": [{slot,name,uri,metadata,type}, ...] }
_stations = {}    # id(str) -> {"id","name","uri","metadata"}  (global presets)
_groups = {}      # id(str) -> {"id","name","master","members"} (master/members are player ids)
_sounds = {}      # id(str) -> {"id","name","filename","source","size",
                  #              "_data" (raw bytes, excluded from JSON)}
_cloud = {
    "clientId": "",
    "clientSecret": "",
    "redirectBase": "",
    "accessToken": "",
    "refreshToken": "",
    "expiresAt": 0,
}
# Defaults the Sonos Player block falls back to when its own tunable
# inputs are left at the init value (0 / empty). Persisted across HS
# restarts via the PersistedPlayerDefaults store. Edited from the
# Admin web UI's "Player Defaults" section.
_player_defaults = {
    "pollInterval":      60,    # seconds
    "subTimeout":        1800,  # seconds
    "httpTimeout":       5,     # seconds
    "callbackBase":      "",    # empty = auto-detect from LAN IP
    # 0 = text outputs (Title, Artist, Album, ActiveStationName,
    # ZoneName, GroupInfo, LastError) emit their full value as-is.
    # Non-zero = anything longer than this character count scrolls
    # marquee-style at 1 char/second so a visualisation tile with a
    # narrow text field still shows the whole content.
    "marqueeMaxLength":  0,
    # What a Player block plays while its Alarm input is 1: the id of
    # a sound in the Sounds library ("" = none: the speakers are only
    # stopped and muted) and the volume it plays at. A player card can
    # set its own alarm volume (see get_alarm_settings). AlarmDrill
    # plays the drill sound ("" = the alarm sound), AlarmTest the test
    # sound ("" = none), at the same volume.
    "alarmSoundId":      "",
    "alarmVolume":       60,
    "drillSoundId":      "",
    "testSoundId":       "",
    # After an alarm or a drill: "silent" (the music stays off; a
    # Player block's AlarmResume input plays it on) or "resume" (the
    # music that was playing goes on, as after a test message).
    "alarmAfter":        "silent",
}
ALARM_AFTER = ("silent", "resume")
# The sound settings, by the kind of alarm a Player block asks for.
ALARM_SOUND_KEYS = (("alarm", "alarmSoundId"), ("drill", "drillSoundId"),
                    ("test", "testSoundId"))
ALARM_VOLUME_DEFAULT = 60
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


_admin_instance_ref = {"instance": None}   # Wrapped in dict so swap is atomic.
# id(instance) -> {"t": its last two Tick times, "limit": how long its
# entry stays without a tick}; finds a second Admin block.
_admin_beats = {}
# Stores of the pre-envelope layout; read once for migration only.
_LEGACY_STORES = ("PersistedPlayers", "PersistedStations", "PersistedGroups",
                  "PersistedCloud", "PersistedPlayerDefaults")


# ---------------------------------------------------------------------------
# Remote access through the HomeServer's own HTTPS forwarding.
#
# HSL3 inputs of type ``base_path`` (string) and ``destination_port``
# (number) make the HomeServer forward https://<HS>/<base_path>/… to
# this block's HTTP port, with the HS's own address and certificate.
# Those forwarded URLs are NOT behind the HomeServer login — and a HS
# is often reachable from the internet — so every request that comes
# in through that forwarding needs the Admin's own password. Direct
# LAN access on http://<HS>:8080/ is unchanged.
# ---------------------------------------------------------------------------

WEB_BASE_PATH_DEFAULT = "sonos"
SESSION_COOKIE = "sonos_admin_session"
SESSION_TTL_S = 30 * 24 * 3600
MAX_SESSIONS = 32
LOGIN_FAIL_WINDOW_S = 900
LOGIN_FAIL_MAX = 10          # per client (address the HS forwards for)
LOGIN_FAIL_MAX_GLOBAL = 30   # all clients together: the brute-force cap
LOGIN_FAIL_DELAY_S = 1.0
PW_MIN_LEN = 8
PBKDF2_ITERATIONS = 60000
# Headers a reverse proxy adds; their presence marks a forwarded request.
_FORWARD_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host",
                    "X-Forwarded-Proto", "Forwarded", "X-Real-IP")

_web_access = {"pwHash": "", "salt": "", "hosts": ""}   # persisted in the envelope
_ignored = {}     # uuid -> removed at (epoch): not re-added by scans
# Host names a LAN browser may use for the admin page without being
# listed explicitly (DNS-rebinding guard, see host_allowed()).
_LOCAL_HOST_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".fritz.box",
                        ".internal", ".localdomain", ".intranet")
_blocked_host = {"host": "", "at": ""}
# OAuth "state" values handed out by /oauth/start: token -> monotonic
# expiry. Single use; a callback without a matching one is refused
# (otherwise any page could log this Admin into an attacker's Sonos
# account by sending the browser to /oauth/callback?code=...).
_oauth_states = {}
OAUTH_STATE_TTL_S = 900


def _cloud_authorized():
    """Token present and not expired (Sonos access tokens last ~24 h and
    nothing refreshes them yet). Caller may hold _registry_lock (RLock)."""
    with _registry_lock:
        if not _cloud.get("accessToken"):
            return False
        try:
            exp = float(_cloud.get("expiresAt") or 0)
        except (TypeError, ValueError):
            exp = 0
    return exp <= 0 or exp > time.time()


def new_oauth_state():
    import os
    token = os.urandom(16).hex()
    now = time.monotonic()
    with _auth_lock:
        for k in [k for k, exp in _oauth_states.items() if exp < now]:
            del _oauth_states[k]
        while len(_oauth_states) >= 8:
            del _oauth_states[min(_oauth_states, key=_oauth_states.get)]
        _oauth_states[token] = now + OAUTH_STATE_TTL_S
    return token


def oauth_state_valid(token, consume=False):
    if not token:
        return False
    with _auth_lock:
        exp = _oauth_states.get(token)
        ok = exp is not None and exp >= time.monotonic()
        if consume and exp is not None:
            del _oauth_states[token]
    return ok
_auth_lock = threading.Lock()
_scan_lock = threading.Lock()   # one SSDP discovery scan at a time
_sessions = {}         # token -> monotonic expiry (in memory: reboot = log in again)
_login_failures = []   # (monotonic time, client) of recent failed logins


def _normalize_base_path(value):
    """'/Sonos/ ' -> 'Sonos'. Only URL-path-safe characters survive."""
    s = value.decode("iso-8859-15", "replace") if isinstance(value, bytes) else str(value or "")
    s = s.strip().strip("/").strip()
    return re.sub(r"[^A-Za-z0-9._~/-]", "", s)


def _host_name(header):
    """'Name.Example:8080' -> 'name.example'; '[fe80::1]:80' -> 'fe80::1'."""
    h = (header or "").strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h[1:]
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def _parse_host_list(text):
    out = []
    for part in re.split(r"[\s,;]+", str(text or "")):
        part = part.strip().lower().rstrip(".")
        if part.startswith(".") and part.count(".") < 2:
            # ".nl" would let every .nl web site past the DNS-rebinding
            # guard: a domain entry needs at least two labels.
            continue
        if part and re.match(r"^\.?[a-z0-9-]+(\.[a-z0-9-]+)*$", part):
            out.append(part)
    return out


def host_allowed(header):
    """DNS-rebinding guard for requests straight from the LAN.

    A web page from anywhere can make its own domain resolve to the
    HomeServer's IP; the victim's browser then treats this admin page
    as same-origin with the attacker's site and lets its script read
    and change everything (the LAN page has no login). The browser
    still sends the attacker's name in Host, so only names that are
    plainly local are accepted: IP literals, single-label names,
    localhost, typical home/office suffixes, and whatever the user
    listed in the admin UI. An entry starting with a dot allows the
    whole domain ('.example.nl')."""
    if header is None:
        return True          # HTTP/1.0 client without Host: not a browser
    h = _host_name(header)
    if not h:
        return True
    if _is_ip(h) or ":" in h or h == "localhost" or "." not in h:
        return True
    if h.endswith(_LOCAL_HOST_SUFFIXES):
        return True
    with _registry_lock:
        extra = _parse_host_list(_web_access.get("hosts", ""))
    for e in extra:
        if h == e.lstrip(".") or (e.startswith(".") and h.endswith(e)):
            return True
    return False


def _hash_password(password, salt_hex):
    import hashlib
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex),
        PBKDF2_ITERATIONS,
    ).hex()


def remote_password_set():
    with _registry_lock:
        return bool(_web_access.get("pwHash"))


def set_remote_password(password):
    """Set (or with "" clear) the remote-access password. Every
    existing session is dropped either way."""
    import os
    if password:
        if len(password) < PW_MIN_LEN:
            raise ValueError("password must be at least {} characters".format(PW_MIN_LEN))
        salt = os.urandom(16).hex()
        pw_hash = _hash_password(password, salt)
    else:
        salt, pw_hash = "", ""
    with _auth_lock:
        # A new password ends a lock-out: the admin on the LAN can let
        # remote users in again at once.
        del _login_failures[:]
    with _registry_lock:
        _web_access["salt"] = salt
        _web_access["pwHash"] = pw_hash
    with _auth_lock:
        _sessions.clear()


def check_remote_password(password, client=""):
    """Constant-time password check with two brakes inside
    LOGIN_FAIL_WINDOW_S: LOGIN_FAIL_MAX failures from one ``client``
    lock that client out, LOGIN_FAIL_MAX_GLOBAL failures from all of
    them together lock every login. With one global brake only,
    anybody on the internet could keep the real admin out for good by
    typing ten wrong passwords every quarter of an hour. Returns
    "ok", "bad" or "locked"."""
    import hmac
    now = time.monotonic()
    entry = (now, client or "")
    with _auth_lock:
        _login_failures[:] = [f for f in _login_failures
                              if now - f[0] < LOGIN_FAIL_WINDOW_S]
        if len(_login_failures) >= LOGIN_FAIL_MAX_GLOBAL:
            return "locked"
        if sum(1 for f in _login_failures if f[1] == entry[1]) >= LOGIN_FAIL_MAX:
            return "locked"
        # Count the attempt BEFORE the (slow) hash: otherwise many
        # parallel requests all pass the check above and the brake
        # only kicks in after they have been tried.
        _login_failures.append(entry)
    with _registry_lock:
        salt = _web_access.get("salt") or ""
        stored = _web_access.get("pwHash") or ""
    ok = False
    if stored and salt and isinstance(password, str) and password:
        try:
            ok = hmac.compare_digest(_hash_password(password, salt), stored)
        except ValueError:
            ok = False
    if not ok:
        return "bad"
    with _auth_lock:
        try:
            _login_failures.remove(entry)
        except ValueError:
            pass
    return "ok"


def login_lock_state():
    """(failed logins in the window, seconds until every login works
    again; 0 when the global brake is not on)."""
    now = time.monotonic()
    with _auth_lock:
        recent = [f[0] for f in _login_failures if now - f[0] < LOGIN_FAIL_WINDOW_S]
    locked_for = 0
    if len(recent) >= LOGIN_FAIL_MAX_GLOBAL:
        recent.sort()
        oldest_needed = recent[len(recent) - LOGIN_FAIL_MAX_GLOBAL]
        locked_for = max(1, int(LOGIN_FAIL_WINDOW_S - (now - oldest_needed)))
    return len(recent), locked_for


def new_session():
    import secrets
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _auth_lock:
        for t, exp in list(_sessions.items()):
            if exp <= now:
                del _sessions[t]
        while len(_sessions) >= MAX_SESSIONS:
            # Drop the session closest to expiry (= the oldest).
            del _sessions[min(_sessions, key=_sessions.get)]
        _sessions[token] = now + SESSION_TTL_S
    return token


def session_valid(token):
    if not token:
        return False
    with _auth_lock:
        exp = _sessions.get(token)
        if exp is None:
            return False
        if exp <= time.monotonic():
            del _sessions[token]
            return False
        return True


def drop_session(token):
    with _auth_lock:
        _sessions.pop(token, None)


def get_player_defaults():
    """Return a snapshot copy of the project-wide player tunable
    defaults. LBS 22000 + LBS 22002 layer per-player overrides on
    top of these (see ``get_player_tunables``)."""
    with _registry_lock:
        return dict(_player_defaults)


def get_player_tunables(spec):
    """Effective tunables for the player identified by ``spec``
    (IP / MAC / UUID / name). Per-player overrides stored on the
    player record win; missing or 0-valued overrides fall through
    to the project-wide defaults. Always returns a complete dict —
    never raises. The Player and Sound Enhancement LBS read their
    PollInterval / SubTimeout / HttpTimeout / CallbackBase from
    here so the integrator doesn't have to wire those inputs."""
    out = dict(_player_defaults)
    rec = get_player_record(spec) or {}
    # Numeric overrides — 0 / negative / unparseable means "no
    # override", fall through to the project default.
    for key in ("pollInterval", "subTimeout", "httpTimeout", "marqueeMaxLength"):
        try:
            v = int(rec.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            out[key] = v
    # Max text length: an explicit 0 on the player switches the marquee
    # off for that player even when the project default turns it on.
    if rec.get("marqueeMaxLength") == 0:
        out["marqueeMaxLength"] = 0
    # Callback URL — empty string also means "no override".
    cb = rec.get("callbackBase")
    if isinstance(cb, str) and cb.strip():
        out["callbackBase"] = cb.strip().rstrip("/")
    return out


def _alarm_volume(value, default=ALARM_VOLUME_DEFAULT):
    """1..100, or ``default`` for anything that is not a positive number."""
    try:
        v = int(value or 0)
    except (TypeError, ValueError):
        v = 0
    return max(1, min(100, v)) if v > 0 else default


def get_alarm_settings(spec=None, kind="alarm"):
    """What the Sonos Player block for ``spec`` does while its Alarm
    (kind "alarm"), AlarmDrill ("drill") or AlarmTest ("test") input is
    1: ``{"volume", "soundId", "soundIndex", "soundName", "fallback",
    "after"}``.
    ``soundIndex`` is 0 when no sound is chosen (``soundId`` "") or the
    chosen one no longer exists (``soundId`` set). A drill without a
    sound of its own plays the alarm sound; a test without one has
    none. An alarm volume on the player record wins over the
    project-wide one, for all three. Never raises."""
    try:
        with _registry_lock:
            vol = _alarm_volume(_player_defaults.get("alarmVolume"))
            rec = (get_player_record(spec) if spec else None) or {}
            vol = _alarm_volume(rec.get("alarmVolume"), vol)
            key = dict(ALARM_SOUND_KEYS).get(kind, "alarmSoundId")
            sid = _player_defaults.get(key) or ""
            if not sid and kind == "drill":
                sid = _player_defaults.get("alarmSoundId") or ""
            snd = _sounds.get(sid) if sid else None
            fallback = False
            if sid and (snd is None or snd.get("missing")):
                if kind in ("alarm", "drill"):
                    # The chosen sound is gone (its file lost at a restart):
                    # the built-in slow whoop, never silence.
                    _ensure_builtin_sounds()
                    snd, fallback = _sounds.get(BUILTIN_WHOOP_ID), True
                else:
                    snd = None          # a test: no whoop that sounds like the alarm
            return {
                "volume":     vol,
                "soundId":    sid if isinstance(sid, str) else "",
                "soundIndex": int(snd.get("num") or 0) if snd else 0,
                "soundName":  (snd.get("name") or "") if snd else "",
                "fallback":   fallback,
                # What happens afterwards: a test message always lets the
                # music go on; an alarm or a drill as the Admin says.
                "after":      "resume" if kind == "test" or
                              _player_defaults.get("alarmAfter") == "resume" else "silent",
            }
    except Exception:  # noqa: BLE001 — an alarm must never fail on this
        return {"volume": ALARM_VOLUME_DEFAULT, "soundId": "",
                "soundIndex": 0, "soundName": "", "fallback": False, "after": "silent"}


def _norm_mac(mac):
    """Normalize a MAC address to lower-case colon form. Returns '' on input
    that is not a MAC."""
    if not mac:
        return ""
    s = re.sub(r"[^0-9A-Fa-f]", "", str(mac)).lower()
    if len(s) != 12:
        return ""
    return ":".join(s[i:i + 2] for i in range(0, 12, 2))


def _is_ip(value):
    if not value:
        return False
    parts = str(value).split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(p) <= 255 for p in parts)
    except ValueError:
        return False


def _player_id(rec):
    """Stable id: prefer MAC (survives DHCP), fall back to IP."""
    return rec.get("mac") or rec.get("ip") or rec.get("uuid") or "unknown"


def _read_arp_table():
    """Return {ip: mac} from /proc/net/arp. Empty on platforms without it
    (or when the file is unreadable). Skips incomplete entries (flags 0x0)."""
    out = {}
    try:
        with open(ARP_PATH) as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for line in lines[1:]:
        cols = line.split()
        if len(cols) < 6:
            continue
        ip, _hwtype, flags, mac, _mask, _dev = cols[:6]
        if flags == "0x0":   # not yet resolved
            continue
        norm = _norm_mac(mac)
        if norm and _is_ip(ip):
            out[ip] = norm
    return out


def _resolve_mac_for_ip(ip):
    """Best-effort: poke the ARP cache by opening a TCP connection (RST is
    fine) then re-read /proc/net/arp. Returns '' if the MAC isn't visible."""
    if not _is_ip(ip):
        return ""
    table = _read_arp_table()
    if ip in table:
        return table[ip]
    # Force a cache entry by attempting a quick TCP connect.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        s.connect_ex((ip, 1400))
    except OSError:
        pass
    finally:
        s.close()
    return _read_arp_table().get(ip, "")


def _resolve_ip_for_mac(mac):
    """Look up the current IP for a known MAC via /proc/net/arp."""
    norm = _norm_mac(mac)
    if not norm:
        return ""
    for ip, m in _read_arp_table().items():
        if m == norm:
            return ip
    return ""


def _get_local_lan_ip():
    """Best-effort LAN IP of the HomeServer running this module —
    used to build the Admin URL printed on the debug page and on
    the embeddable tile fragment. Avoids DNS / hostname lookups so
    a misconfigured /etc/hosts can't return 127.0.0.1. Falls back
    to "" when the UDP probe trick isn't available (the caller
    substitutes a hostname placeholder)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # No packet is actually sent for a UDP connect — Linux
            # simply picks the source address it would use to reach
            # the given destination. 8.8.8.8 is convenient (always
            # routed via the default gateway).
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Resolution function called by LBS 22000 when its Host input doesn't look
# like an IP. Exported via module globals so the player module can grab it
# without explicit imports across LBS boundaries.
# ---------------------------------------------------------------------------

def resolve_host(spec):
    """Map a Host-input value to a current IP. Accepts:

      192.168.1.50         → returned unchanged (already an IP)
      00:0e:58:ab:cd:ef    → looked up via ARP, returns current IP or ''
      livingroom           → looked up by name in the player registry
      RINCON_xxx           → looked up by uuid

    Returns '' on resolution failure (caller treats as offline).
    """
    if not spec:
        return ""
    spec = str(spec).strip()
    if _is_ip(spec):
        return spec
    norm = _norm_mac(spec)
    with _registry_lock:
        if norm:
            for rec in _players.values():
                if rec.get("mac") == norm:
                    return rec.get("ip") or _resolve_ip_for_mac(norm)
            # MAC not in registry yet — try ARP anyway.
            return _resolve_ip_for_mac(norm)
        # Resolution priority: UUID > custom name. UUID is the only
        # identifier Sonos itself guarantees stable across firmware
        # updates, factory resets and DHCP renumbers, so a UUID match
        # must always win — otherwise an integrator who typed a UUID
        # in the Host input could still end up pointing at a different
        # device if a stale record happened to carry a matching name.
        for rec in _players.values():
            if rec.get("uuid") == spec:
                return rec.get("ip", "")
        lower = spec.lower()
        for rec in _players.values():
            if rec.get("name", "").lower() == lower:
                return rec.get("ip", "")
    return ""


def _rekey_player(old_id):
    """Move the record under ``old_id`` to an id of its own (its UUID,
    else its MAC, else a fresh one) and point group presets at it.
    Caller holds _registry_lock. Returns the new id."""
    rec = _players.pop(old_id)
    new_id = rec.get("uuid") or rec.get("mac") or ""
    if not new_id or new_id in _players:
        new_id = _new_id("p_", _players)
    rec["id"] = new_id
    _players[new_id] = rec
    for g in _groups.values():
        if g.get("master") == old_id:
            g["master"] = new_id
        members = g.get("members") or []
        if old_id in members:
            g["members"] = [new_id if m == old_id else m for m in members]
    return new_id


def _same_speaker(rec, uuid, mac, ip):
    """Could ``rec`` be the speaker identified by uuid / mac / ip?
    The strongest identity both sides know decides."""
    if uuid and rec.get("uuid"):
        return rec.get("uuid") == uuid
    if mac and rec.get("mac"):
        return _norm_mac(rec.get("mac") or "") == mac
    return not rec.get("ip") or not ip or rec.get("ip") == ip


def _new_id(prefix, registry):
    """Unique record id. A bare millisecond timestamp collides when two
    requests land in the same ms on the threaded HTTP server — the
    second add would silently overwrite the first. Call under
    _registry_lock so the check-then-insert is atomic."""
    base = prefix + str(int(time.time() * 1000))
    rid = base
    n = 1
    while rid in registry:
        rid = "{}_{}".format(base, n)
        n += 1
    return rid


def _assign_nums(registry):
    """Give every record a stable ``num`` — the number a KNX button sends.
    Caller holds _registry_lock. Numbers never change once assigned, so
    adding "100% NL" can't shift what StartRadio=13 plays. Records that
    lack one get numbers after the highest in use, in alphabetical order:
    a library saved before numbers existed keeps exactly the alphabetical
    numbering it had."""
    used = set()
    missing = []
    # A built-in record (the slow whoop) has a fixed number that no other
    # record takes and that does not count as "the highest in use".
    reserved = set(r.get("num") for r in registry.values() if r.get("source") == "builtin")
    for rec in registry.values():
        if rec.get("source") == "builtin":
            continue
        n = rec.get("num")
        if type(n) is int and n >= 1 and n not in used and n not in reserved:
            used.add(n)
        else:
            missing.append(rec)
    nxt = max(used) if used else 0
    for rec in sorted(missing, key=lambda r: (r.get("name") or "").lower()):
        nxt += 1
        while nxt in reserved:
            nxt += 1
        rec["num"] = nxt


def _by_num(registry):
    """Records sorted by their stable number. Caller holds _registry_lock."""
    _assign_nums(registry)
    return sorted(registry.values(), key=lambda r: r["num"])


def _find_num(registry, n):
    _assign_nums(registry)
    for rec in registry.values():
        if rec["num"] == n:
            return rec
    return None


def _max_num(registry):
    _assign_nums(registry)
    return max((r["num"] for r in registry.values() if r.get("source") != "builtin"), default=0)


def _set_num(registry, rec, value, shown_offset=0):
    """Renumber ``rec`` (from the admin UI). Caller holds _registry_lock.
    ``shown_offset``: what the UI adds to ``num`` (global presets are
    shown from 11), so an error names the number the user typed."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("number must be a whole number")
    if not 1 <= n <= 9999:
        raise ValueError("number out of range")
    for other in registry.values():
        if other is not rec and other.get("num") == n:
            raise ValueError("number {} is already used by '{}'".format(
                n + shown_offset, other.get("name", "")))
    rec["num"] = n


def get_group(index_or_name):
    """Return a group preset by its stable number or by name
    (case-insensitive). The record is a dict:

        {
          "id":       <internal id>,
          "name":     <group label>,
          "master":   <player-id of the coordinator>,
          "members":  [<player-id>, <player-id>, ...]   (excludes master)
        }

    LBS 22000 calls this when a Player block's GroupPreset input fires;
    it then resolves each player-id to a current IP / UUID via
    get_player_record() and issues the SetAVTransportURI sequence."""
    if index_or_name is None:
        return None
    key = str(index_or_name).strip()
    if not key:
        return None
    with _registry_lock:
        if key.isdigit():
            rec = _find_num(_groups, int(key))
            return dict(rec) if rec else None
        for rec in _groups.values():
            if rec["name"].lower() == key.lower():
                return dict(rec)
    return None


def get_player_record(spec):
    """Return the full registry record for a player identified by IP,
    MAC, UUID, or custom name (case-insensitive). Returns ``None`` when
    Admin doesn't know the player yet. LBS 22000 calls this to surface
    ``zoneName``, ``model`` and other discovery-derived metadata on its
    outputs."""
    if not spec:
        return None
    spec = str(spec).strip()
    if not spec:
        return None
    norm = _norm_mac(spec)
    with _registry_lock:
        # Registry id first (what the UI, presets and groups store).
        rec = _players.get(spec)
        if rec is not None:
            return dict(rec)
        if _is_ip(spec):
            for rec in _players.values():
                if rec.get("ip") == spec:
                    return dict(rec)
            return None
        if norm:
            for rec in _players.values():
                if rec.get("mac") == norm:
                    return dict(rec)
            return None
        # UUID before name, same priority as resolve_host.
        for rec in _players.values():
            if rec.get("uuid") == spec:
                return dict(rec)
        lower = spec.lower()
        for rec in _players.values():
            if rec.get("name", "").lower() == lower:
                return dict(rec)
    return None


# ---------------------------------------------------------------------------
# Running blocks per speaker. Every Sonos Player (22000) and Sound
# Enhancement (22002) block reports itself at start and on each poll tick
# (note_block), so the player cards can show which speakers have a block
# in the project. Memory only: after a HomeServer restart the blocks report
# again within one poll, and a removed block drops out after a few missed
# polls. Bounded: one entry per block, at most BLOCKS_MAX.
# ---------------------------------------------------------------------------

BLOCK_KINDS = ("player", "sound")
BLOCKS_MAX = 2000
_blocks_lock = threading.Lock()
_blocks = {}      # "kind:token" -> {"kind","spec","host","uuid","seen","interval"}


def _block_alive_s(interval):
    """How long a block counts as running after its last report: three
    missed polls plus slack for a slow tick (offline speaker timeouts)."""
    return 3 * interval + 120


def note_block(kind, token, spec="", host="", uuid="", interval=60):
    """A Player or Sound block reports that it runs and which speaker its
    Host input names. Called in node context on every poll tick: a dict
    update under a lock of its own, never raises."""
    try:
        if kind not in BLOCK_KINDS:
            return False
        token = str(token or "")[:64]
        if not token:
            return False
        try:
            interval = int(interval)
        except (TypeError, ValueError, OverflowError):
            interval = 60
        entry = {
            "kind": kind,
            "spec": str(spec or "").strip()[:120],
            "host": str(host or "").strip()[:64],
            "uuid": str(uuid or "").strip()[:64],
            "seen": time.monotonic(),
            "interval": max(10, min(86400, interval)),
        }
        with _blocks_lock:
            _blocks[kind + ":" + token] = entry
            if len(_blocks) > BLOCKS_MAX:
                _prune_blocks_locked()
                while len(_blocks) > BLOCKS_MAX:
                    oldest = min(_blocks, key=lambda k: _blocks[k]["seen"])
                    del _blocks[oldest]
        return True
    except Exception:  # noqa: BLE001 — a report must never break a tick
        return False


def _prune_blocks_locked():
    now = time.monotonic()
    for key in [k for k, e in _blocks.items()
                if now - e["seen"] > _block_alive_s(e["interval"])]:
        del _blocks[key]


def _live_blocks():
    """Copies of the blocks that reported recently."""
    with _blocks_lock:
        _prune_blocks_locked()
        return [dict(e) for e in _blocks.values()]


def _block_player_id(entry):
    """Registry id of the speaker a block uses, or ''. Its Host input
    first (what the block resolves itself), then the UUID it verified,
    then the IP it talks to. Caller holds _registry_lock."""
    rec = get_player_record(entry.get("spec")) if entry.get("spec") else None
    if rec:
        return rec.get("id") or ""
    uuid = entry.get("uuid")
    if uuid:
        for rec in _players.values():
            if rec.get("uuid") == uuid:
                return rec.get("id") or ""
    host = entry.get("host")
    if host:
        for rec in _players.values():
            if rec.get("ip") == host:
                return rec.get("id") or ""
    return ""


BLOCK_LIST_MAX = 10     # blocks listed per player card


def _blocks_by_player():
    """({player id: {"player": n, "sound": n}},
        {player id: [{"kind", "host"}, ...]}, [unmatched block entries]).
    The per-player list carries each block's Host input as typed in the
    project, so the integrator can find the block in Experte.
    Caller holds _registry_lock."""
    per, lists, unmatched = {}, {}, []
    for e in _live_blocks():
        pid = _block_player_id(e)
        if pid:
            counts = per.setdefault(pid, {"player": 0, "sound": 0})
            counts[e["kind"]] += 1
            lists.setdefault(pid, []).append({"kind": e["kind"], "host": e["spec"]})
        else:
            unmatched.append(e)
    for pid, items in lists.items():
        items.sort(key=lambda b: (BLOCK_KINDS.index(b["kind"]), b["host"].lower()))
        del items[BLOCK_LIST_MAX:]
    return per, lists, unmatched


def get_station_uri(index_or_name, player_spec=None):
    """Backwards-compat shim. Prefer get_station() which returns the full
    record including the DIDL-Lite metadata required for Sonos cloud
    favorites (TuneIn, Spotify, Apple Music). Returns '' when not found."""
    rec = get_station(index_or_name, player_spec)
    return rec["uri"] if rec else ""


def _player_preset_list(rec):
    """Normalised list of {slot, name, uri, metadata, type} dicts for a
    player record. Filters obvious garbage so a malformed retentive
    store can't break preset dispatch."""
    out = []
    for p in (rec.get("presets") or []):
        if not isinstance(p, dict):
            continue
        try:
            slot = int(p.get("slot") or 0)
        except (TypeError, ValueError):
            continue
        if not (1 <= slot <= PER_PLAYER_PRESET_SLOTS):
            continue
        name = (p.get("name") or "").strip()
        uri = (p.get("uri") or "").strip()
        if not name or not uri:
            continue
        out.append({
            "slot":     slot,
            "name":     name,
            "uri":      uri,
            "metadata": p.get("metadata") or "",
            "type":     (p.get("type") or "").strip(),
        })
    # Sort by slot so the same slot order is exposed to every consumer.
    out.sort(key=lambda p: p["slot"])
    return out


def get_station(index_or_name, player_spec=None):
    """LBS 22000 calls this to fetch the full preset record. Returns None
    when not found. The returned dict has the keys ``id``, ``name``,
    ``uri``, ``metadata``, ``type``, ``index`` and ``scope``.

    When ``player_spec`` is supplied (IP / MAC / UUID / name of a known
    player), per-player presets occupy indices 1..10 and the global
    library starts at index 11 — so ``StartRadio = 14`` always means
    "the third global preset" on every player. Name lookups search the
    player's own presets first, then fall back to global. When
    ``player_spec`` is None, indices map directly to the global library
    1..N (the legacy behaviour, kept for Admin-internal callers and
    older tests).

    ``scope`` is "player" or "global" so a caller can tell which list
    the match came from without re-resolving by index."""
    if index_or_name is None:
        return None
    key = str(index_or_name).strip()
    if not key:
        return None
    with _registry_lock:
        sorted_stations = _by_num(_stations)
        player_presets = []
        if player_spec:
            prec = get_player_record(player_spec) or {}
            player_presets = _player_preset_list(prec)
        # Numeric lookup ---------------------------------------------------
        if key.isdigit():
            idx = int(key)
            if player_spec:
                # Slots 1..10 → per-player.
                if 1 <= idx <= PER_PLAYER_PRESET_SLOTS:
                    for p in player_presets:
                        if p["slot"] == idx:
                            return {"id":       "p_{}_{}".format(prec.get("id", ""), idx),
                                    "name":     p["name"],
                                    "uri":      p["uri"],
                                    "metadata": p["metadata"],
                                    "type":     p["type"],
                                    "index":    idx,
                                    "scope":    "player"}
                    return None
                # ≥11 → global preset number (idx - 10).
                found = _find_num(_stations, idx - PER_PLAYER_PRESET_SLOTS)
                if found:
                    rec = dict(found)
                    rec["index"] = idx
                    rec["scope"] = "global"
                    return rec
                return None
            # Legacy global-only mapping.
            found = _find_num(_stations, idx)
            if found:
                rec = dict(found)
                rec["index"] = idx
                rec["scope"] = "global"
                return rec
            return None
        # Name lookup (case-insensitive) ----------------------------------
        lower = key.lower()
        for p in player_presets:
            if p["name"].lower() == lower:
                return {"id":       "p_{}_{}".format(prec.get("id", ""), p["slot"]),
                        "name":     p["name"],
                        "uri":      p["uri"],
                        "metadata": p["metadata"],
                        "type":     p["type"],
                        "index":    p["slot"],
                        "scope":    "player"}
        for rec in sorted_stations:
            if rec["name"].lower() == lower:
                r = dict(rec)
                r["index"] = rec["num"] + (PER_PLAYER_PRESET_SLOTS if player_spec else 0)
                r["scope"] = "global"
                return r
    return None


def get_station_count(player_spec=None):
    """Highest valid preset index for the given player. PresetNextPrev
    uses this together with get_station_indices() to wrap around. When
    ``player_spec`` is given the count is ``PER_PLAYER_PRESET_SLOTS +
    len(global)``; legacy callers (player_spec=None) get the raw global
    count for backward compatibility."""
    with _registry_lock:
        if player_spec:
            return PER_PLAYER_PRESET_SLOTS + _max_num(_stations)
        return _max_num(_stations)


def get_station_indices(player_spec=None):
    """Ordered list of every CONFIGURED preset index for the given
    player — used by LBS 22000's PresetNextPrev so the cycle skips
    empty per-player slots. With ``player_spec`` set: configured
    per-player slots (1..10) come first, then every global preset
    starting at 11. Without ``player_spec``: 1..len(global)."""
    with _registry_lock:
        nums = [r["num"] for r in _by_num(_stations)]
        if not player_spec:
            return nums
        prec = get_player_record(player_spec) or {}
        player_slots = sorted(p["slot"] for p in _player_preset_list(prec))
        return player_slots + [PER_PLAYER_PRESET_SLOTS + n for n in nums]


# ---------------------------------------------------------------------------
# Sounds library — short notification audio clips (doorbell, alarm, …)
# uploaded by the integrator via the web UI and triggered by the LBS
# 22000 Player block's PlaySound input. The library starts empty;
# upload any MP3/WAV via the Sounds section in the Admin UI. Audio
# bytes persist across HomeServer restarts as base64 in a retentive
# store. The LBS 22000 plays the clip and automatically restores
# whatever was playing before (preset, queue position, volume, mute).
# ---------------------------------------------------------------------------

# Hard cap on uploaded sound size. All uploaded sounds live together in
# one retentive store, written again in full (base64, a third larger)
# after every upload, rename or removal - in the node context that every
# Sonos block of the project shares. After a library of WAV files near
# the old 8 MB limit (an 11 MB store) was uploaded to a HomeServer, every
# Sonos block stood still for minutes; that write is the likely cause.
# 1 MB is a 2-minute MP3 at 64 kbit/s: compress, don't store WAV. The
# upload form in the web UI shows the limit.
MAX_SOUND_BYTES = 1024 * 1024
# Request bodies: a sound upload is base64 JSON; everything else is a
# few KB at most (a preset with its music-service metadata). Checked
# against Content-Length before a byte is read, so nobody - logged in
# or not - makes the server allocate and parse megabytes of JSON.
JSON_MAX_BYTES = 256 * 1024
SOUND_UPLOAD_MAX_BYTES = MAX_SOUND_BYTES * 2
LOGIN_MAX_BYTES = 4096
# Total budget for all uploaded sounds together (see MAX_SOUND_BYTES).
# A library saved under the old 8 MB limit still loads in full; uploads
# are refused until sounds are removed to below this.
MAX_SOUNDS_TOTAL_BYTES = 3 * 1024 * 1024


# ---------------------------------------------------------------------------
# Retentive stores. On the owner's HomeServer a string store kept only its
# first 10,000 bytes across a restart, cut short without an error from
# set_store, while 24 stores of 9,000 bytes came back whole; and a module
# whose store list had changed started with empty stores after the
# project transfer (measured by the diagnostics module of the
# Gira-HomeServer-Matter project, docs/SDK-RESEARCH.md there, sections 7
# and 16). So the registry is packed (zlib, then base64: ASCII only) and
# split into pieces of at most 9,000 bytes over the Admin's own stores -
# the same list as before, never changed - in two banks of three that are
# written in turn: a save the HomeServer keeps only in part leaves the one
# before it whole in the other bank. Each store says what it holds:
# "SSB1 <generation> <index> <count> " and its piece; the bank is a header
# line ({"g", "n", "p", "sha256"}) and the packed registry. The seventh
# store held the sounds before 1.1.25 and is emptied: sounds are files
# (SOUND_DIRS).
# ---------------------------------------------------------------------------

STORE_BANKS = (("PersistedRegistry", "PersistedPlayers", "PersistedStations"),
               ("PersistedGroups", "PersistedCloud", "PersistedPlayerDefaults"))
STORE_SPARE = "PersistedSounds"
SB_MAGIC = b"SSB1"
SB_CHUNK_MAX = 9000             # bytes written into one store, prefix included
SB_PREFIX_MAX = 48              # "SSB1 <generation> <index> <count> " at most
SB_UNPACKED_MAX = 4 << 20       # bytes a bank may unpack to
SB_GEN_MAX = (1 << 53) - 1
SB_CAPACITY = len(STORE_BANKS[0]) * (SB_CHUNK_MAX - SB_PREFIX_MAX) - 200


def sb_pack(generation, data):
    """The values for one bank's stores, in order (unused ones b""),
    holding ``data`` (ASCII bytes) as save ``generation``. ValueError when
    it does not fit."""
    packed = base64.b64encode(zlib.compress(data, 9))
    head = json.dumps({"g": generation, "n": len(data), "p": len(packed),
                       "sha256": hashlib.sha256(data).hexdigest()},
                      sort_keys=True, separators=(",", ":")).encode("ascii")
    body = head + b"\n" + packed
    if len(body) > SB_CAPACITY:
        raise ValueError("it needs %d bytes packed, the stores hold %d" % (len(body), SB_CAPACITY))
    size = SB_CHUNK_MAX - SB_PREFIX_MAX
    pieces = [body[i:i + size] for i in range(0, len(body), size)]
    out = [b""] * len(STORE_BANKS[0])
    for i, piece in enumerate(pieces):
        out[i] = b"%s %d %d %d " % (SB_MAGIC, generation, i + 1, len(pieces)) + piece
    return out


def _sb_unpack(generation, body):
    """(data, "") of a complete bank body, or (None, why not)."""
    head, sep, packed = body.partition(b"\n")
    if not sep:
        return None, "save %d has no header" % generation
    try:
        h = json.loads(head.decode("ascii"))
        n = int(h["n"])
        if h.get("g") != generation or h.get("p") != len(packed):
            return None, "save %d was cut short" % generation
        if not 0 <= n <= SB_UNPACKED_MAX:
            return None, "save %d is too large" % generation
        z = zlib.decompressobj()
        data = z.decompress(base64.b64decode(packed, validate=True), n + 1)
        if len(data) != n or z.unconsumed_tail:
            return None, "save %d unpacks to the wrong size" % generation
        if hashlib.sha256(data).hexdigest() != h.get("sha256"):
            return None, "save %d does not match its digest" % generation
        return data, ""
    except (ValueError, KeyError, TypeError, AttributeError, zlib.error):
        return None, "save %d is unreadable" % generation


def sb_read(values):
    """(generation, data, problem) of the newest complete save among one
    bank's store values: (0, None, "") when the bank holds none of this
    layout, (0, None, why) when it holds only damaged ones."""
    found = {}
    for v in values:
        if not v or not v.startswith(SB_MAGIC + b" "):
            continue
        parts = v.split(b" ", 4)
        if len(parts) != 5:
            found.setdefault(0, {"bad": True})
            continue
        try:
            gen, idx, count = int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            found.setdefault(0, {"bad": True})
            continue
        if not (1 <= gen <= SB_GEN_MAX and 1 <= idx <= count <= len(values)):
            found.setdefault(0, {"bad": True})
            continue
        slot = found.setdefault(gen, {"count": count, "pieces": {}})
        if slot.get("count") != count:
            slot["bad"] = True
        slot.setdefault("pieces", {})[idx] = parts[4]
    if not found:
        return 0, None, ""
    problem = "no complete save"
    for gen in sorted(found, reverse=True):
        slot = found[gen]
        if not gen or slot.get("bad"):
            problem = "a damaged piece"
            continue
        if sorted(slot["pieces"]) != list(range(1, slot["count"] + 1)):
            problem = "save %d is incomplete" % gen
            continue
        data, problem = _sb_unpack(gen, b"".join(slot["pieces"][i] for i in range(1, slot["count"] + 1)))
        if data is not None:
            return gen, data, ""
    return 0, None, problem


def sb_load(get):
    """``get(store id) -> bytes``. (state, generation, bank, data,
    problems): state "loaded" (the newest complete save, ``bank`` its
    index in STORE_BANKS), "damaged" (pieces of this layout, but no
    complete save) or "empty" (none of this layout)."""
    best, problems, seen = None, [], False
    for b, ids in enumerate(STORE_BANKS):
        values = [get(sid) or b"" for sid in ids]
        seen = seen or any(v.startswith(SB_MAGIC + b" ") for v in values)
        gen, data, problem = sb_read(values)
        if problem:
            problems.append("bank %s: %s" % ("AB"[b], problem))
        if data is not None and (best is None or gen > best[0]):
            best = (gen, b, data)
    if best is not None:
        return "loaded", best[0], best[1], best[2], problems
    return ("damaged" if seen else "empty"), 0, None, None, problems


# ---------------------------------------------------------------------------
# Sound files. Uploaded sounds are kept as files, not in the stores (a
# store keeps 10,000 bytes). On the owner's HomeServer a hidden file
# directly in /tmp (the Matter diagnostics' marker) survived a restart and
# an OS reboot, but the Admin 1.1.25 files in /tmp/gira-sonos-admin/sounds
# were all gone after a restart: what removes what is not known (a start
# script that empties /tmp/* would spare only hidden names). So every
# sound is written, under a hidden name in a hidden directory, to each of
# SOUND_DIRS that takes it - /var/tmp (Debian does not empty it at boot),
# /tmp and the module's home directory - and read from the first copy
# whose size and SHA-256 match; a copy that is gone is written again from
# another. The debug page counts, per directory, the copies found at the
# start. The registry keeps each sound's name, number, size and SHA-256;
# with no copy left the sound is "missing" (it keeps its number and its
# place in the Alarm section until it is uploaded again, or removed).
# ---------------------------------------------------------------------------

SOUND_DIRS = ("/var/tmp/.gira-sonos-admin", "/tmp/.gira-sonos-admin", "~/.gira-sonos-admin")
SOUND_DIR_OLD = "/tmp/gira-sonos-admin/sounds"      # 1.1.25 and 1.1.26: read, then moved
SOUND_FILE_MAX = 4 * 1024 * 1024        # read limit (sounds of the old 2 MB limit included)


def _sound_dirs():
    """The directories a sound is written to, in the order they are read."""
    out = []
    for d in SOUND_DIRS:
        if d.startswith("~"):
            home = os.environ.get("HOME") or ""
            if not home or home == "/":
                continue
            d = os.path.join(home, d[2:])
        if d not in out:
            out.append(d)
    return out


def _sound_name(sid):
    return ".snd-" + re.sub(r"[^A-Za-z0-9_-]", "_", str(sid))[:80]


def _sound_file(sid, directory=None):
    """The path of a sound's copy in ``directory`` (the first one)."""
    return os.path.join(directory or _sound_dirs()[0], _sound_name(sid))


def _old_sound_file(sid):
    return os.path.join(SOUND_DIR_OLD, re.sub(r"[^A-Za-z0-9_-]", "_", str(sid))[:80] + ".snd")


def _write_sound_file(sid, data):
    """Write a copy into every directory that takes it, each whole or not
    at all (temporary file, fsync, rename). Returns how many; raises the
    last OSError when none did."""
    done, last = 0, None
    for d in _sound_dirs():
        try:
            os.makedirs(d, exist_ok=True)
            path = _sound_file(sid, d)
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            try:
                fd = os.open(d, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
            done += 1
        except OSError as exc:
            last = exc
    if not done:
        raise last or OSError("no directory to write to")
    return done


def _read_one(path, size, sha256):
    try:
        with open(path, "rb") as fh:
            data = fh.read(SOUND_FILE_MAX + 1)
    except OSError:
        return None
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
        return None
    return data


def _read_sound_file(sid, size, sha256, found=None):
    """The bytes of the first copy with that size and digest, or None.
    ``found``: a dict counting the good copies per directory; with it,
    the result is (data, every directory held a good copy)."""
    data, complete = None, True
    for d in _sound_dirs():
        one = _read_one(_sound_file(sid, d), size, sha256)
        if one is None:
            complete = False
        else:
            if found is not None:
                found[d] = found.get(d, 0) + 1
            data = data if data is not None else one
        if data is not None and found is None:
            return data
    if data is None:
        data = _read_one(_old_sound_file(sid), size, sha256)
        if data is not None and found is not None:
            found[SOUND_DIR_OLD] = found.get(SOUND_DIR_OLD, 0) + 1
    return (data, complete) if found is not None else data


def _remove_sound_file(sid):
    for path in [_sound_file(sid, d) for d in _sound_dirs()] + [_old_sound_file(sid)]:
        for p in (path, path + ".tmp"):
            try:
                os.remove(p)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# The built-in slow whoop: made by the Admin itself (the same tone as
# scripts/make_slow_whoop.py: 500 -> 1200 Hz in 3.5 s, 0.5 s pause, a
# band-limited square wave, 8 cycles), so it needs no storage and is
# always there: selectable as alarm or drill sound, and played instead of
# a chosen alarm or drill sound whose file is missing. Made once, on first
# use or by the warm-up thread at start (about a second of CPU on a
# HomeServer); 1.4 MB WAV in memory.
# ---------------------------------------------------------------------------

BUILTIN_WHOOP_ID = "builtin_whoop"
BUILTIN_WHOOP_NUM = 900
WHOOP_RATE = 22050
WHOOP_CYCLES = 8
WHOOP_WAV_BYTES = 44 + WHOOP_CYCLES * 4 * WHOOP_RATE * 2
_builtin_lock = threading.Lock()
_builtin_cache = {}


def _whoop_cycle():
    """16-bit samples of one rise and its pause (make_slow_whoop.one_cycle)."""
    rate, f_low, f_high, rise_s, pause_s, level, fade_s = WHOOP_RATE, 500.0, 1200.0, 3.5, 0.5, 0.8, 0.01
    top_hz, taper_hz = 10000.0, 8000.0
    harmonics = [(k, 1.0 / k) for k in range(1, int(top_hz // f_low) + 1, 2)]
    n_rise, n_fade = int(round(rise_s * rate)), int(round(fade_s * rate))
    sweep = (f_high - f_low) / rise_s
    raw = []
    for i in range(n_rise):
        t = i / rate
        phase = 2.0 * math.pi * (f_low * t + 0.5 * sweep * t * t)
        freq = f_low + sweep * t
        v = 0.0
        for k, amp in harmonics:
            f = k * freq
            if f <= taper_hz:
                v += amp * math.sin(k * phase)
            elif f < top_hz:
                v += amp * 0.5 * (1.0 + math.cos(math.pi * (f - taper_hz) / (top_hz - taper_hz))) \
                    * math.sin(k * phase)
        raw.append(v * min(1.0, i / n_fade, (n_rise - 1 - i) / n_fade))
    peak = max(abs(v) for v in raw)
    out = [int(round(32767 * level * v / peak)) for v in raw]
    out.extend([0] * int(round(pause_s * rate)))
    return out


def _builtin_whoop_wav():
    """The built-in slow whoop as WAV bytes (made once)."""
    with _builtin_lock:
        data = _builtin_cache.get(BUILTIN_WHOOP_ID)
        if data is None:
            import struct
            cycle = _whoop_cycle()
            frames = struct.pack("<%dh" % len(cycle), *cycle) * WHOOP_CYCLES
            data = (b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
                    + struct.pack("<IHHIIHH", 16, 1, 1, WHOOP_RATE, WHOOP_RATE * 2, 2, 16)
                    + b"data" + struct.pack("<I", len(frames)) + frames)
            _builtin_cache[BUILTIN_WHOOP_ID] = data
        return data


def _ensure_builtin_sounds():
    """Put the built-in records into the library (caller may hold
    _registry_lock: it is reentrant)."""
    with _registry_lock:
        if BUILTIN_WHOOP_ID not in _sounds:
            _sounds[BUILTIN_WHOOP_ID] = {
                "id": BUILTIN_WHOOP_ID, "name": "Slow whoop (built in)",
                "filename": "slow-whoop.wav", "mime": "audio/wav", "source": "builtin",
                "size": WHOOP_WAV_BYTES, "num": BUILTIN_WHOOP_NUM, "_data": b"",
            }


def _missing_sound_count():
    """Sounds whose file is gone, and sounds still chosen in the Alarm
    section that are not in the library at all (lost before 1.1.25)."""
    with _registry_lock:
        lost = set(r["id"] for r in _sounds.values() if r.get("missing") and not r.get("_writing"))
        for _kind, key in ALARM_SOUND_KEYS:
            sid = _player_defaults.get(key)
            if sid and sid not in _sounds:
                lost.add(sid)
        return len(lost)


def _uploaded_sound_bytes():
    """Bytes of audio the uploaded sounds hold together (what the
    retentive store carries, before base64)."""
    with _registry_lock:
        return sum(len(r.get("_data") or b"") for r in _sounds.values()
                   if r.get("source") != "builtin")


def get_sound(index_or_name):
    """Return a sound record (incl. its stable ``index``) by
    numeric index or by case-insensitive name. None when not found."""
    if index_or_name is None:
        return None
    key = str(index_or_name).strip()
    if not key:
        return None
    with _registry_lock:
        if key.isdigit():
            found = _find_num(_sounds, int(key))
            if found:
                rec = _public_sound(found)
                rec["index"] = found["num"]
                return rec
            return None
        for rec in _by_num(_sounds):
            if rec["name"].lower() == key.lower():
                r = _public_sound(rec)
                r["index"] = rec["num"]
                return r
    return None


def get_sound_count():
    with _registry_lock:
        return _max_num(_sounds)


def _public_sound(rec):
    """Strip server-internal fields (``_generator``, ``_data``) before
    returning a sound record to a caller. Keeps the JSON small and the
    base64 payload off the wire when listing."""
    out = {}
    for k in ("id", "name", "filename", "source", "size", "mime"):
        if k in rec:
            out[k] = rec[k]
    if rec.get("missing"):
        out["missing"] = True
    return out


def get_sound_bytes(sound_id):
    """Return the raw audio bytes for a sound id. Built-in sounds are
    generated lazily and cached. User uploads return the decoded
    payload. None when the sound id is unknown."""
    with _registry_lock:
        rec = _sounds.get(sound_id)
    if rec is None:
        return None
    if rec.get("source") == "builtin":
        return _builtin_whoop_wav()
    if rec.get("missing"):
        return None
    return rec.get("_data")


_AUDIO_MIME_BY_EXT = {
    ".wav":  "audio/wav",
    ".mp3":  "audio/mpeg",
    ".m4a":  "audio/mp4",
    ".aac":  "audio/aac",
    ".ogg":  "audio/ogg",
    ".flac": "audio/flac",
}


_AUDIO_MIMES = frozenset(_AUDIO_MIME_BY_EXT.values()) | {"audio/x-wav", "audio/mp3"}


def _sniff_audio_mime(data):
    """Audio type from the file's first bytes, or "" when it is not a
    format Sonos plays. The type the browser claims is not trusted: it
    ends up in a response header, and anything served as text/html
    from this origin (or the HomeServer's own HTTPS origin, through the
    forwarding) would run as script there."""
    head = bytes(data[:16])
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:3] == b"ID3":
        return "audio/mpeg"
    if head[:4] == b"fLaC":
        return "audio/flac"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[4:8] == b"ftyp":
        return "audio/mp4"
    if len(head) >= 2 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:       # ADTS (AAC): layer bits 00
            return "audio/aac"
        if head[1] & 0xE0 == 0xE0:       # MPEG audio frame sync
            return "audio/mpeg"
    return ""


def _guess_audio_mime(filename):
    if not filename:
        return "application/octet-stream"
    lower = filename.lower()
    for ext, mime in _AUDIO_MIME_BY_EXT.items():
        if lower.endswith(ext):
            return mime
    return "application/octet-stream"


def get_sound_url(index_or_name, lan_ip, port):
    """Build the http://<hs-ip>:<admin-port>/sounds/<id>/<filename> URL
    that Sonos fetches when LBS 22000 plays a sound. The id in the
    path guarantees uniqueness (two uploads with the same filename
    don't collide); the filename suffix gives Sonos the format hint it
    uses to pick a decoder. Returns '' when the sound is unknown or
    the Admin hasn't bound a port yet."""
    if not lan_ip or not port:
        return ""
    rec = get_sound(index_or_name)
    if not rec or rec.get("missing"):
        return ""
    # Percent-encode both path parts: an uploaded "Deur bel #2.mp3"
    # would otherwise turn into a fragment / broken URL that Sonos
    # refuses (and "&" would break the DIDL/SOAP XML it's embedded in).
    return "http://{}:{}/sounds/{}/{}".format(
        lan_ip, port,
        urllib.parse.quote(str(rec["id"]), safe=""),
        urllib.parse.quote(str(rec.get("filename") or "sound"), safe=""),
    )


# ---------------------------------------------------------------------------
# SSDP discovery (same logic as LBS 22001, kept local to avoid cross-LBS
# Python imports which the SDK does not guarantee).
# ---------------------------------------------------------------------------

def _ssdp_send(sock, target):
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: {}:{}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        "ST: {}\r\n\r\n"
    ).format(SSDP_HOST, SSDP_PORT, target).encode("utf-8")
    try:
        sock.sendto(msg, (SSDP_HOST, SSDP_PORT))
    except OSError:
        pass


def _parallel_map(fn, items, deadline_s):
    """{item: fn(item)} on at most DISCOVERY_WORKERS threads; items not
    done by the deadline are left out."""
    items = list(items)
    res = {}
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                if not items:
                    return
                item = items.pop(0)
            try:
                val = fn(item)
            except Exception:  # noqa: BLE001
                continue
            with lock:
                res[item] = val
    threads = [threading.Thread(target=worker, daemon=True)
               for _ in range(min(DISCOVERY_WORKERS, len(items)))]
    for t in threads:
        t.start()
    end = time.monotonic() + deadline_s
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    with lock:
        items[:] = []
        return dict(res)


def _inflate_capped(raw, encoding, limit):
    """``raw`` as sent (Content-Encoding ``encoding``) decoded, or None
    when it is not readable or inflates past ``limit`` bytes."""
    if encoding in ("", "identity"):
        return raw
    if encoding not in ("gzip", "x-gzip", "deflate"):
        return None
    # 47 = auto-detect a gzip or zlib header; -15 = raw deflate, which
    # some servers send as "deflate".
    for wbits in ((47,) if encoding != "deflate" else (47, -15)):
        try:
            out = zlib.decompressobj(wbits).decompress(raw, limit + 1)
        except zlib.error:
            continue
        return out if len(out) <= limit else None
    return None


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


def _ssdp_scan(timeout_sec=4, known=None):
    """``known``: {uuid: ip} already in the registry. Their device
    description is only fetched again when the address changed (room
    names come from the topology read) — at 200 speakers re-reading
    every description on every scan was 200 requests per interval."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    try:
        # Room for the replies of a few hundred speakers arriving at once.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
    except OSError:
        pass
    sock.settimeout(0.5)
    fallback_sent = False
    try:
        for target in SSDP_TARGETS:
            _ssdp_send(sock, target)

        # Monotonic: a wall-clock step (NTP sync, DST, user setting
        # the time) during an SSDP scan must not turn a 4-second scan
        # into either an instant return or an hours-long hang.
        start = time.monotonic()
        deadline = start + timeout_sec
        found = {}
        while time.monotonic() < deadline:
            if not found and not fallback_sent and time.monotonic() - start > timeout_sec / 2:
                fallback_sent = True
                _ssdp_send(sock, SSDP_FALLBACK_TARGET)
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            text = data.decode("utf-8", errors="replace")
            headers = {}
            for line in text.split("\r\n")[1:]:
                if ":" in line:
                    k, _, v = line.partition(":")
                    headers[k.strip().upper()] = v.strip()
            server = headers.get("SERVER", "").lower()
            usn = headers.get("USN", "").lower()
            if "sonos" not in server and "rincon" not in usn and "zoneplayer" not in usn:
                continue
            ip = addr[0]
            uuid = _speaker_uuid(headers.get("USN", ""))
            prev = found.get(ip)
            # Only collect here: fetching descriptions inside this loop
            # let a few slow speakers eat the deadline so the replies
            # of others were never read.
            if prev is None and len(found) >= SSDP_MAX_FOUND:
                continue
            if prev is None or (uuid and not prev["uuid"]):
                # LOCATION is not used: the description is always read
                # from the replying address on the Sonos port, so a
                # forged reply cannot make the HomeServer fetch any URL.
                found[ip] = {"ip": ip, "uuid": uuid}
    finally:
        try:
            sock.close()
        except Exception:
            pass
    # Device descriptions in parallel (bounded), after the replies are
    # in. The description's UDN is authoritative for the identity.
    known = known or {}
    need = [ip for ip, e in found.items()
            if not e["uuid"] or known.get(e["uuid"]) != ip]
    results = _parallel_map(
        lambda ip: _fetch_device_info(
            "http://{}:1400/xml/device_description.xml".format(ip)),
        need, 3.0 + 2.0 * (len(need) // DISCOVERY_WORKERS))
    out = []
    for ip, e in found.items():
        info = results.get(ip) or {}
        uuid = info.get("uuid") or e["uuid"]
        out.append({"ip": ip, "uuid": uuid, "model": info.get("model", ""),
                    "zoneName": info.get("zoneName", "")})
    return out


def _speaker_uuid(usn):
    """'uuid:RINCON_000E58AABBCC01400_MR::urn:...' -> 'RINCON_000E58AABBCC01400'.
    With ST ssdp:all each speaker also answers for its embedded
    MediaRenderer / MediaServer devices, whose UDN carries an _MR / _MS
    suffix; taken literally that created a second 'player' per speaker
    and the two records then fought over the IP."""
    m = re.search(r"uuid:(RINCON_[0-9A-Fa-f]{12}\d{5})", usn or "")
    if m:
        return m.group(1)
    m = re.search(r"uuid:([A-Za-z0-9_-]+)", usn or "")
    if not m:
        return ""
    return re.sub(r"_M[RS]$", "", m.group(1))


def _fetch_device_info(location):
    """Pull the player's friendly room name + model from its UPnP device
    description XML. The Sonos app's "Zone name" is exposed as
    <roomName>...</roomName> in /xml/device_description.xml. Returns an
    empty dict on failure so discovery still works for offline players."""
    resp = _http("GET", location, timeout=(1.5, 2), deadline_s=4.0,
                 max_bytes=DESCRIPTION_MAX_BYTES)
    if resp is None or resp.status_code != 200:
        return {"model": "", "zoneName": "", "uuid": ""}
    text = resp.content.decode("utf-8", "replace")
    model_m = re.search(r"<modelName>([^<]+)</modelName>", text)
    room_m = re.search(r"<roomName>([^<]+)</roomName>", text)
    # First UDN is the root (ZonePlayer) device; embedded ones follow.
    udn_m = re.search(r"<UDN>uuid:([A-Za-z0-9_-]+)</UDN>", text)
    return {
        "model": _unescape_xml(model_m.group(1)) if model_m else "",
        "zoneName": _unescape_xml(room_m.group(1)) if room_m else "",
        "uuid": _speaker_uuid("uuid:" + udn_m.group(1)) if udn_m else "",
    }


_ZGT_ENV = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
    '<u:GetZoneGroupState xmlns:u="urn:schemas-upnp-org:service:ZoneGroupTopology:1">'
    '</u:GetZoneGroupState></s:Body></s:Envelope>'
)


def _fetch_hidden_uuids(ip, timeout=3):
    """UUIDs of devices that are not playable on their own: home-theater
    satellites and Subs, the second speaker of a stereo pair (all
    Invisible="1") and Boost / Bridge (IsZoneBridge="1"). They answer
    SSDP like any ZonePlayer, but commands sent to them fail. Returns
    None when the topology could not be read."""
    topo = _fetch_topology(ip, timeout)
    if topo is None:
        return None
    return {u for u, t in topo.items() if t["hidden"]}


def _fetch_topology(ip, timeout=3, deadline_s=8.0):
    """The household as one speaker sees it (GetZoneGroupState):
    {uuid: {"ip", "zoneName", "hidden"}} for every member, or None.
    One call covers every speaker of that Sonos household, including
    those in other subnets/VLANs where SSDP does not reach — which is
    how their new address is found after a DHCP change. Size and
    total time - headers included - are capped (see _http): a speaker
    trickling its answer held the scan, and every scan after it."""
    resp = _http(
        "POST", "http://{}:1400/ZoneGroupTopology/Control".format(ip),
        _ZGT_ENV.encode("utf-8"),
        {"Content-Type": 'text/xml; charset="utf-8"',
         "SOAPACTION": '"urn:schemas-upnp-org:service:ZoneGroupTopology:1#GetZoneGroupState"'},
        # Short connect timeout: a switched-off speaker (holidays,
        # nights) must not eat the scan's time budget.
        timeout=(1.5, timeout), deadline_s=max(2.0, deadline_s),
        max_bytes=TOPOLOGY_MAX_BYTES)
    if resp is None or not (200 <= resp.status_code < 300):
        return None
    state = _unescape_xml(resp.content.decode("utf-8", "replace"))
    out = {}
    # [^<>]* and the \b keep both patterns linear: "<Satellite " a
    # million times without a closing ">" made [^>]* rescan the rest of
    # the document from every occurrence (minutes of CPU per scan).
    for m in re.finditer(r"<(?:ZoneGroupMember|Satellite)\s([^<>]*)>", state):
        if len(out) >= SSDP_MAX_FOUND:
            break
        attrs = dict(re.findall(r'\b(\w+)="([^"]*)"', m.group(1)))
        uuid = attrs.get("UUID") or ""
        if not uuid:
            continue
        loc = re.match(r"https?://([0-9.]+):1400/", attrs.get("Location") or "")
        out[uuid] = {
            "ip": loc.group(1) if loc else "",
            "zoneName": _unescape_xml(attrs.get("ZoneName") or ""),
            "hidden": attrs.get("Invisible") == "1" or attrs.get("IsZoneBridge") == "1",
        }
    return out


def _read_topologies(candidate_ips, wanted_uuids, max_attempts=12, budget_s=15.0):
    """Merge the topology of every household reachable through
    ``candidate_ips`` (tried in order) until every uuid in
    ``wanted_uuids`` is covered. A site with 100+ speakers is several
    Sonos households; reading only the first one missed the
    satellites / Subs of the others and their address changes.
    Bounded in attempts and time: a registry entry of a speaker that
    no longer exists is never covered and must not stretch the scan."""
    global _topology_sources
    topo = {}
    sources = []
    attempts = 0
    end = time.monotonic() + budget_s
    for ip in candidate_ips:
        left = end - time.monotonic()
        if not ip or attempts >= max_attempts or left <= 0:
            break
        if topo and all(u in topo for u in wanted_uuids):
            break
        # Skip speakers already covered by a household read before.
        if any(t["ip"] == ip for t in topo.values()):
            continue
        attempts += 1
        t = _fetch_topology(ip, deadline_s=min(8.0, left))
        if t:
            topo.update(t)
            sources.append(ip)
    if sources:
        _topology_sources = sources
    return topo


def _topology_candidates(fresh_ips, known_ips):
    """Order in which speakers are asked for their household: those
    that answered last scan, then those that answered SSDP just now,
    then the rest of the registry in random order — so speakers that
    are switched off cannot use up the time budget on every scan in
    the same fixed order."""
    rest = [ip for ip in known_ips if ip]
    random.shuffle(rest)
    pool = set(fresh_ips) | set(rest)
    first = [ip for ip in _topology_sources if ip in pool]
    return list(dict.fromkeys(first + list(fresh_ips) + rest))


_topology_sources = []     # IPs whose topology read worked last scan


def _ignore_uuid(uuid):
    """Remember a player the user removed: scans do not add it again
    (it can be added back by hand). Caller holds _registry_lock."""
    if not uuid:
        return
    _ignored[uuid] = time.time()
    while len(_ignored) > IGNORED_MAX:
        del _ignored[min(_ignored, key=_ignored.get)]


def scan_and_merge(timeout_sec=4):
    """Run an SSDP scan; merge results into the registry. Manually-added
    players keep their `source = "manual"` flag and are not overwritten.
    Returns the raw scan list."""
    with _registry_lock:
        known = {p.get("uuid"): p.get("ip") for p in _players.values()
                 if p.get("uuid") and p.get("ip")}
        # Records added by IP while the speaker did not answer have no
        # UUID yet: their address is still worth asking.
        no_uuid_ips = [p.get("ip") for p in _players.values()
                       if not p.get("uuid") and p.get("ip")]
    discovered = _ssdp_scan(timeout_sec, known)
    arp = _read_arp_table()
    # Pre-resolve every MAC OUTSIDE the registry lock. _resolve_mac_for_ip
    # falls back to a ~0.3s TCP connect when the ARP cache is cold, and
    # doing that inside the lock would block every HTTP API handler and
    # every other discovery pass for the duration — 10 cold speakers
    # after a Sonos network reset = 3 s of lock-held UI freeze. The
    # resolution is a pure read against the OS; the result dict is
    # immutable from here on so the merge below only takes the lock
    # for the fast mutation work.
    mac_lookup = {}
    for d in discovered:
        mac_lookup[d["ip"]] = arp.get(d["ip"], "") or _resolve_mac_for_ip(d["ip"])
    # One topology read per household, through the speakers found now
    # and those already known (other VLANs answer no SSDP).
    wanted = {d["uuid"] for d in discovered if d["uuid"]} | set(known)
    cand = _topology_candidates([d["ip"] for d in discovered],
                                list(known.values()) + no_uuid_ips)
    topo = _read_topologies(cand, wanted)
    hidden = {u for u, t in topo.items() if t["hidden"]} if topo else None
    now = time.time()
    with _registry_lock:
        # Known speakers were not described again: room name from the
        # topology (tracks renames), model from the registry.
        by_uuid = {p.get("uuid"): p for p in _players.values() if p.get("uuid")}
        for d in discovered:
            if d["uuid"] and not d["model"] and d["uuid"] in by_uuid:
                d["model"] = by_uuid[d["uuid"]].get("model") or ""
            if d["uuid"] and not d["zoneName"]:
                d["zoneName"] = (topo.get(d["uuid"]) or {}).get("zoneName") or ""
        for d in discovered:
            mac = mac_lookup.get(d["ip"], "")
            rec = {
                "id": d.get("uuid") or mac or d["ip"],
                "name": "",
                "zoneName": d.get("zoneName", ""),
                "ip": d["ip"],
                "mac": mac,
                "uuid": d["uuid"],
                "model": d["model"],
                "source": "ssdp",
                "lastSeen": now,
            }
            # Match an existing record ONLY on a stable identifier — UUID
            # or MAC. Never on IP: DHCP can hand the same address to a
            # different speaker over time, and an IP-based merge would
            # happily rewrite a record with another device's data (buttons
            # on "kitchen" start controlling "office" once the lease
            # swaps). If a record has only an IP (no UUID or MAC captured
            # yet) we also match it by IP, but only when the incoming
            # scan brings a UUID — so we can populate the missing
            # identity rather than create a duplicate, without the
            # IP-swap failure mode.
            existing = None
            # UUID over ALL records first: a MAC is only as good as the
            # ARP/TCP lookup that produced it (a stale ARP entry right
            # after an IP swap gives the neighbour's MAC), so a MAC hit
            # on another record must never beat the exact UUID match.
            if d["uuid"]:
                for pid, p in _players.items():
                    if p.get("uuid") == d["uuid"]:
                        existing = pid
                        break
            if existing is None and mac:
                for pid, p in _players.items():
                    if p.get("mac") == mac and (
                            not p.get("uuid") or not d["uuid"]
                            or p.get("uuid") == d["uuid"]):
                        existing = pid
                        break
            if existing is None and d["uuid"]:
                for pid, p in _players.items():
                    if (not p.get("uuid")) and (not p.get("mac")) \
                            and p.get("ip") == d["ip"]:
                        existing = pid
                        break
            # Guard against the "same IP, different device" case: if we
            # found a stable-identity match whose previously-known IP
            # now belongs to a DIFFERENT device (another speaker took
            # that IP from DHCP), leave the IP alone until that other
            # device is reclaimed by its own match. A later pass picks
            # up the real speaker's new IP via its own UUID.
            is_hidden = bool(hidden) and d["uuid"] in hidden
            if existing is None and d["uuid"] in _ignored:
                continue        # removed by the user
            if existing is not None:
                _ignored.pop(d["uuid"], None)   # added back by hand
            if existing is None and is_hidden:
                # Don't add satellites / Subs / Boosts as players. They
                # still count in the raw scan list (DiscoveredPlayers).
                continue
            if existing:
                rec_existing = _players[existing]
                # Only speakers whose household topology was read: with
                # several households one that could not be read must
                # not clear the flag of its satellites.
                if hidden is not None and d["uuid"] in topo:
                    if is_hidden:
                        rec_existing["hidden"] = True
                    else:
                        rec_existing.pop("hidden", None)
                # The record's identity is this speaker. Update IP,
                # MAC and metadata. UUID stays sticky: the device is
                # identified by UUID and that must not change out from
                # under us.
                rec_existing["ip"] = d["ip"]
                if mac:
                    rec_existing["mac"] = mac
                if d["uuid"] and not rec_existing.get("uuid"):
                    rec_existing["uuid"] = d["uuid"]
                if d["model"]:
                    rec_existing["model"] = d["model"]
                if d.get("zoneName"):
                    # roomName tracks renames in the Sonos app — refresh.
                    rec_existing["zoneName"] = d["zoneName"]
                rec_existing["lastSeen"] = now
                owner = existing
            else:
                _players[rec["id"]] = rec
                owner = rec["id"]
            # This IP now belongs to this speaker. Another record still
            # holding it is stale (its speaker got a new lease and has
            # not answered this scan); left in place, a Player block
            # addressed by that record's name would control this speaker.
            # Only on a positive identity conflict (that record is a
            # different speaker by UUID): a manual record known only by
            # MAC may simply not have been matched (other interface,
            # routed subnet) and must keep working.
            for pid, p in _players.items():
                if pid != owner and p.get("ip") == d["ip"] and d["uuid"] \
                        and p.get("uuid") and p.get("uuid") != d["uuid"]:
                    p["ip"] = ""
    if topo:
        _merge_topology(topo, {d["uuid"] for d in discovered if d["uuid"]}, now)
    return discovered


def _merge_topology(topo, seen_by_ssdp, now):
    """Bring the registry in line with the topology for speakers the
    SSDP scan did not see (typically in another VLAN): a new address
    after a DHCP change, a renamed room, and speakers not in the
    registry yet (add one speaker of a household by IP, the rest
    follows). A new or changed address is only taken after the
    speaker there names itself with the same UDN."""
    with _registry_lock:
        by_uuid = {p.get("uuid"): pid for pid, p in _players.items() if p.get("uuid")}
        todo = []
        for uuid, t in topo.items():
            if uuid in seen_by_ssdp or not t["ip"]:
                continue
            pid = by_uuid.get(uuid)
            if pid is None:
                bare = any(not p.get("uuid") and not p.get("mac")
                           and p.get("ip") == t["ip"] for p in _players.values())
                if not t["hidden"] and (uuid not in _ignored or bare):
                    todo.append((uuid, t))
                continue
            rec = _players[pid]
            if t["hidden"]:
                rec["hidden"] = True
            else:
                rec.pop("hidden", None)
            if t["zoneName"] and rec.get("zoneName") != t["zoneName"]:
                rec["zoneName"] = t["zoneName"]
            if rec.get("ip") != t["ip"]:
                todo.append((uuid, t))
    if not todo:
        return
    infos = _parallel_map(
        lambda ip: _fetch_device_info(
            "http://{}:1400/xml/device_description.xml".format(ip)),
        [t["ip"] for _u, t in todo], 3.0 + 2.0 * (len(todo) // DISCOVERY_WORKERS))
    with _registry_lock:
        by_uuid = {p.get("uuid"): pid for pid, p in _players.items() if p.get("uuid")}
        for uuid, t in todo:
            info = infos.get(t["ip"]) or {}
            if info.get("uuid") != uuid:
                continue        # address not confirmed: leave as is
            pid = by_uuid.get(uuid)
            if pid is None:
                # A record added by IP that never learned its UUID (the
                # speaker was off then): it is this speaker — keep its
                # name and presets instead of adding a second record.
                pid = next((k for k, p in _players.items()
                            if not p.get("uuid") and not p.get("mac")
                            and p.get("ip") == t["ip"]), None)
                if pid is not None:
                    _players[pid]["uuid"] = uuid
                    _ignored.pop(uuid, None)    # added back by hand
                    if not _players[pid].get("zoneName"):
                        _players[pid]["zoneName"] = t["zoneName"] or info.get("zoneName", "")
            if pid is None and uuid in _ignored:
                continue
            if pid is None:
                _players[uuid] = {
                    "id": uuid, "name": "", "zoneName": t["zoneName"] or info.get("zoneName", ""),
                    "ip": t["ip"], "mac": "", "uuid": uuid,
                    "model": info.get("model", ""), "source": "ssdp", "lastSeen": now,
                }
                pid = uuid
            else:
                _players[pid]["ip"] = t["ip"]
                _players[pid]["lastSeen"] = now
                if info.get("model"):
                    _players[pid]["model"] = info["model"]
            for other, p in _players.items():
                if other != pid and p.get("ip") == t["ip"] \
                        and p.get("uuid") and p.get("uuid") != uuid:
                    p["ip"] = ""


def discover_and_merge(timeout_sec=4):
    """Backwards-compat wrapper kept so older callers see an int count."""
    return len(scan_and_merge(timeout_sec))


# ---------------------------------------------------------------------------
# ContentDirectory#Browse — used to walk a player's saved favorites,
# playlists, and other content. The user already curated this list in the
# Sonos app; surfacing it in the Admin UI is much friendlier than asking
# the integrator to paste raw stream URIs.
# ---------------------------------------------------------------------------

ENV_BROWSE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
    "<ObjectID>{object_id}</ObjectID>"
    "<BrowseFlag>BrowseDirectChildren</BrowseFlag>"
    "<Filter>*</Filter>"
    "<StartingIndex>{start}</StartingIndex>"
    "<RequestedCount>{count}</RequestedCount>"
    "<SortCriteria></SortCriteria>"
    "</u:Browse></s:Body></s:Envelope>"
)


_NUM_ENTITY = re.compile(r"&#(x[0-9A-Fa-f]{1,6}|[0-9]{1,7});")


def _num_entity_char(m):
    ref = m.group(1)
    try:
        cp = int(ref[1:], 16) if ref[0] in "xX" else int(ref)
        return chr(cp) if 0 < cp <= 0x10FFFF else m.group(0)
    except ValueError:
        return m.group(0)


def _unescape_xml(s):
    """XML-entity decode. Sonos wraps Browse responses in double XML
    escaping — call this twice for the inner DIDL-Lite payload."""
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


def _iter_blocks(xml, tag):
    """(attributes, inner text) of every <tag ...>...</tag>, in order.

    Plain str.find instead of a lazy regex: "<item>" repeated without a
    closing tag made the "<item ...>(.*?)</item>" pattern rescan the
    rest of the answer from every occurrence, which a broken or hostile
    device could use to keep the HomeServer's Python busy for hours.
    Every character is looked at a bounded number of times here."""
    opener, closer = "<" + tag, "</" + tag + ">"
    n = len(xml)
    i = 0
    while True:
        i = xml.find(opener, i)
        if i < 0:
            return
        j = i + len(opener)
        if j >= n:
            return
        if xml[j] not in "> \t\r\n/":
            i = j               # <items>, <resMD> ...: another tag
            continue
        k = xml.find(">", j)
        if k < 0:
            return
        if xml[k - 1] == "/":   # <tag/>: empty, nothing to return
            i = k + 1
            continue
        end = xml.find(closer, k + 1)
        if end < 0:
            return
        yield xml[j:k], xml[k + 1:end]
        i = end + len(closer)


def _extract_tag(xml, tag):
    """Return the inner text of <tag>...</tag> (handles namespaced tags)
    or '' when not present. Does NOT XML-unescape — callers decide."""
    for _attrs, inner in _iter_blocks(xml, tag):
        return inner
    return ""


def _parse_didl_items(didl_xml):
    """Pull out every <item> AND <container> block from a DIDL-Lite envelope.

    Sonos favorites are wrapped in the generic class
    ``object.itemobject.item.sonos-favorite`` — to know what the
    favorite actually IS (radio / playlist / album / track) we have to
    peek at the inner ``<upnp:class>`` carried inside ``<r:resMD>``.
    For each item we capture title, both class strings, the playback
    URI, and the music-service metadata verbatim. resMD must reach the
    player UNCHANGED — it carries the cdudn music-service binding.

    Sonos Playlists (``SQ:`` browse) appear as ``<container>`` blocks
    instead of ``<item>``; we extract them with the same structure
    minus resMD (built synthetically so the player can still queue
    the playlist URI)."""
    items = []
    # Items first (favorites, tracks, radio).
    for _attrs, inner in _iter_blocks(didl_xml, "item"):
        title = _unescape_xml(_extract_tag(inner, "dc:title"))
        outer_class = _extract_tag(inner, "upnp:class")
        res = _unescape_xml(_extract_tag(inner, "res"))
        res_md_raw = _extract_tag(inner, "r:resMD")
        res_md = _unescape_xml(res_md_raw) if res_md_raw else ""
        # Peek inside resMD for the wrapped class. A Sonos favorite has
        # outer class "...sonos-favorite" and the real type lives in the
        # inner DIDL-Lite, e.g. "object.container.playlistContainer" for
        # a Spotify playlist favorite.
        inner_class = ""
        if res_md:
            mi = re.search(r"<upnp:class>([^<]+)</upnp:class>", res_md)
            if mi:
                inner_class = mi.group(1)
        effective_class = inner_class or outer_class
        if not (title and res):
            continue
        items.append({
            "title": title,
            "class": effective_class,
            "uri": res,
            "metadata": res_md,
            "type": _classify(effective_class, res),
        })
    # Containers (Sonos Playlists from SQ: browse).
    for attrs, inner in _iter_blocks(didl_xml, "container"):
        mid = re.search(r'(?:^|\s)id="([^"]+)"', attrs)
        if not mid:
            continue
        cid = mid.group(1)
        title = _unescape_xml(_extract_tag(inner, "dc:title"))
        upnp_class = _extract_tag(inner, "upnp:class") or "object.container.playlistContainer"
        # SQ: containers carry a queue URI of the form `file:///jffs/settings/savedqueues.rsq#NN`
        # accessible via x-rincon-queue:RINCON_UUID#0 — easier to use SetAVTransportURI directly
        # with the container ID via x-rincon-cpcontainer:.
        # For most SQ:NN entries Sonos accepts SetAVTransportURI with the SQ:NN URI directly.
        uri = "file:///jffs/settings/savedqueues.rsq#" + cid.split(":")[-1] if cid.startswith("SQ:") else cid
        if not title:
            continue
        items.append({
            "title": title,
            "class": upnp_class,
            "uri": uri,
            "metadata": "",
            "type": "playlist",
        })
    return items


def _classify(upnp_class, uri):
    """Friendly category label so the UI can group items. Looks at the
    UPnP class first (most reliable when the SDK-style inner class is
    present) and falls back to URI-scheme heuristics for items where the
    class is just the generic sonos-favorite wrapper."""
    c = (upnp_class or "").lower()
    if "audioinput" in c:
        return "source"
    if "audiobroadcast" in c:
        return "radio"
    if "playlistcontainer" in c:
        return "playlist"
    if "album.musicalbum" in c or "musicalbum" in c:
        return "album"
    if "musictrack" in c:
        return "track"
    # URI-scheme fallbacks for sonos-favorite wrappers with no inner class.
    if uri.startswith("x-rincon-stream"):
        # Another player's line-in (Connect:Amp, Port, Five, Beam…).
        return "source"
    if uri.startswith("x-rincon-mp3radio") or uri.startswith("x-sonosapi-stream"):
        return "radio"
    if uri.startswith("x-rincon-cpcontainer"):
        # Spotify / Apple Music / Amazon playlists or albums.
        return "playlist"
    if uri.startswith("x-sonos-spotify") or uri.startswith("x-sonos-http") \
            or uri.startswith("x-file-cifs"):
        return "track"
    if uri.startswith("file:///jffs"):
        return "playlist"  # Sonos saved queue
    return "other"


def browse_content(host, object_id="FV:2", start=0, count=200, timeout=5,
                   raise_errors=False):
    """Run ContentDirectory#Browse against the player, page by page
    until ``count`` items or the end of the list (a player returns at
    most ~100 per call; long favourite lists were silently cut off).
    Returns the parsed item list. Errors give [] — or, with
    ``raise_errors``, a ValueError the UI can show instead of the
    misleading "nothing here yet"."""
    items = []
    offset = start
    while len(items) < count:
        page = _browse_page(host, object_id, offset,
                            min(100, count - len(items)), timeout)
        if page is None:
            if raise_errors and not items:
                raise ValueError("the player did not answer the browse request "
                                 "(offline or busy?) - try again")
            break
        got, total = page[0], page[1]
        # Advance by what the player returned, not by what we could
        # parse: entries without title/res are skipped, and counting
        # only the parsed ones re-fetched the same items (duplicates).
        returned = page[2] if len(page) > 2 else len(got)
        items.extend(got)
        offset += returned
        if not returned or (total and offset >= total):
            break
    return items[:count]


def _browse_page(host, object_id, start, count, timeout):
    """One Browse call: (items, TotalMatches, NumberReturned) or None
    on any error."""
    if not host:
        return None
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"',
    }
    envelope = ENV_BROWSE.format(object_id=object_id, start=start, count=count)
    # Capped like the topology read: a page of 100 favourites is a few
    # hundred KB; anything far beyond that is not a Sonos answer.
    resp = _http("POST", "http://{}:1400/MediaServer/ContentDirectory/Control".format(host),
                 envelope.encode("utf-8"), headers, timeout=timeout,
                 deadline_s=max(2.0, 2.0 * timeout), max_bytes=BROWSE_MAX_BYTES)
    if resp is None or resp.status_code != 200:
        return None
    # The response Result is XML-escaped DIDL-Lite text wrapped in <Result>.
    body = resp.text
    result = None
    for _attrs, inner in _iter_blocks(body, "Result"):
        result = inner
        break
    if result is None:
        return None
    total_m = re.search(r"<TotalMatches>(\d+)</TotalMatches>", body)
    num_m = re.search(r"<NumberReturned>(\d+)</NumberReturned>", body)
    didl = _unescape_xml(result)
    items = _parse_didl_items(didl)
    return (items, int(total_m.group(1)) if total_m else 0,
            int(num_m.group(1)) if num_m else len(items))


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

# Text responses from this size on are gzipped when the browser accepts it
# (below about one TCP segment compression gains nothing).
_GZIP_MIN_BYTES = 1400
_index_cache = []


def _gzip_bytes(data):
    import gzip
    return gzip.compress(data, 6)


def _index_payload():
    """(raw, gzipped, etag) of the admin page, built once per process."""
    if not _index_cache:
        import hashlib
        raw = INDEX_HTML.encode("utf-8")
        etag = '"%s"' % hashlib.sha1(raw).hexdigest()[:20]
        _index_cache.append((raw, _gzip_bytes(raw), etag))
    return _index_cache[0]


# The speaker icon, served as /icon.svg for the start-page tile.
_SPEAKER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 44" width="24" height="44">'
    '<rect x="2" y="2" width="20" height="40" rx="2" '
    'fill="none" stroke="#505050" stroke-width="1.5"/>'
    '<circle cx="12" cy="14" r="3.5" fill="none" stroke="#505050" stroke-width="1.5"/>'
    '<circle cx="12" cy="30" r="6" fill="none" stroke="#505050" stroke-width="1.5"/>'
    '<circle cx="12" cy="30" r="2" fill="#505050"/>'
    '</svg>'
)

# A plain SONOS wordmark for the page headers, in the slot where the HS
# start page has the Gira logo. Plain bold text (not a copy of the
# official logo artwork), styled by the page (class brand). Not an SVG
# <text> in a fixed box: on Windows the glyphs came out taller than the
# box and their bottoms were cut off; HTML text sizes its own box.
# Hidden from screen readers: the <h1> next to it reads "Sonos Admin"
# with "Sonos " visually hidden (class vh).
_WORDMARK_HTML = '<span class="brand" aria-hidden="true">SONOS</span>'


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sonos Admin - Gira HomeServer</title>
<style>
/* Gira HomeServer base palette + typography, mirrored from /main-site/hs.css */
html { overflow-y: scroll; }
*, *::before, *::after { box-sizing: border-box; }
body { margin: 0; background-color: rgb(230,230,230); color: rgb(32,32,32);
       font-family: 'Univers Next W1G', 'Verdana', 'Helvetica', 'Arial', sans-serif;
       font-size: 12px; padding: 0; }
h1 { font-weight: normal; font-size: 39px; margin: 0; }
h2 { font-weight: 400; font-size: 18px; margin: 20px 0; }
h3 { font-weight: 400; font-size: 14px; margin: 0 0 12px; }
p  { font-size: 12px; }
a  { color: #969696; text-decoration: none; }

.container { position: relative; left: 0; width: 939px; margin: 0 auto; text-align: left; }
@media only screen and (max-width: 1023px) {
  .container { width: auto; }
}
.content { background-color: white; min-width: 0; overflow-x: hidden;
           overflow-x: clip; /* clip, not hidden: keeps the index sticky */ }
.header  { margin: 0 30px; border-bottom: 1px solid #c0c0c0;
           margin-bottom: 30px; padding: 37px 0;
           display: flex; align-items: center; }
/* The SONOS wordmark sits where the HS start page has the Gira logo. */
.header > .brand { flex: 0 0 auto; margin-right: 20px; color: #000;
                   font: 700 30px/1.2 Arial, Helvetica, sans-serif;
                   letter-spacing: 0.08em; white-space: nowrap; }
/* Read by screen readers, not shown (the wordmark shows it). */
.vh { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0;
      overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0; }
.block { padding: 0 30px; }

/* Section ("group") cards in the body */
section { margin-bottom: 30px; }
section > h2 { border-bottom: 1px solid #c0c0c0; padding-bottom: 8px; }
section > .muted { color: #808080; font-size: 12px; margin: 0 0 12px; }

/* Tables */
table { width: 100%; border-collapse: collapse; font-size: 12px;
        border-top: 1px solid #c0c0c0; border-bottom: 1px solid #c0c0c0; }
th, td { text-align: left; padding: 8px 6px; vertical-align: middle; }
th { background: #f5f5f5; font-weight: 400; border-bottom: 1px solid #c0c0c0;
     color: #505050; }
tr:not(:last-child) > td { border-bottom: 1px solid #e8e8e8; }
/* Wide tables scroll sideways in their own box. The page itself clips
   (.content overflow-x hidden), which on a phone left the last columns -
   the Add / x / Edit buttons - out of reach. */
.tscroll { overflow-x: auto; -webkit-overflow-scrolling: touch; max-width: 100%; }

/* Form controls. One look for every field: most inputs carry no
   type attribute, and input[type=text] alone left them (and the
   selects and the file picker) in the browser's own style. */
input:not([type]), input[type=text], input[type=search],
input[type=password], input[type=url], input[type=number], select {
  width: 100%; height: 32px; padding: 0 8px; border: 1px solid #c0c0c0;
  border-radius: 0; font: inherit; font-size: 12px; color: #202020;
  background: white; box-sizing: border-box;
}
input::placeholder { color: #a0a0a0; }
input:focus, select:focus { outline: none; border-color: #BACE00;
                            box-shadow: 0 0 0 1px #BACE00; }
input[type=file] { font: inherit; font-size: 12px; color: #505050; }
input[type=file]::file-selector-button {
  border: 0; border-radius: 25px; height: 32px; padding: 0 14px;
  margin-right: 10px; background: #707070; color: white;
  font: inherit; font-size: 12px; cursor: pointer;
}
input[type=file]::file-selector-button:hover { background: #BACE00; color: #323232; }
/* Keyboard focus: the Gira green, only when navigating by keyboard. */
button:focus-visible, summary:focus-visible, a:focus-visible,
.pc-uuid-copy:focus-visible { outline: 2px solid #BACE00; outline-offset: 2px; }

/* Gira buttons: pill-shaped, dark gray with green hover */
button {
  border: 0; border-radius: 25px; min-width: 100px; height: 36px;
  margin: 6px 8px 6px 0; padding: 0 18px;
  background-color: #505050; color: white; cursor: pointer;
  font: inherit; font-size: 12px;
}
button:hover    { background-color: #BACE00; color: #323232; }
button:disabled { background-color: #d0d0d0; color: #505050; cursor: not-allowed; }
button.danger   { background-color: #a83232; min-width: 36px; padding: 0 10px; }
button.danger:hover  { background-color: #BACE00; color: #323232; }
button.secondary     { background-color: #707070; }
button.small         { min-width: 0; height: 28px; font-size: 11px; padding: 0 12px; margin: 0 4px 0 0; }
button.danger.small  { width: 28px; padding: 0; font-size: 16px; line-height: 28px; }
/* Force action-button rows to stay on one line so the Edit + Remove
   pair next to each Group preset doesn't wrap into a column. */
#groups td:last-child, .pc-actions { white-space: nowrap; }
#groups td:last-child button.small, .pc-actions button.small {
  display: inline-block; vertical-align: middle;
}

/* Inline form row under each table. Fields share the width (a fixed
   width cut placeholders such as "MAC (recommended for DHCP)" short);
   .wide takes the larger share. */
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 12px; }
.row > input:not([type=file]), .row > select { flex: 1 1 160px; width: auto; min-width: 140px; }
.row > input.wide { flex: 3 1 260px; }
.row > button { flex: 0 0 auto; margin: 0; }

/* Section index under the header; stays at the top while scrolling. */
.toc { position: sticky; top: 0; z-index: 5; background: white;
       margin: -18px 30px 24px; padding: 8px 0; border-bottom: 1px solid #e8e8e8;
       display: flex; flex-wrap: wrap; gap: 4px 18px; font-size: 12px; }
.toc a { color: #707070; }
.toc a:hover { color: #202020; }
section { scroll-margin-top: 48px; }

/* Source indicator (replaces the old colored pills) */
.pill { display: inline-block; padding: 2px 10px; font-size: 11px;
        font-weight: 400; border: 1px solid #c0c0c0; color: #505050;
        background: white; }
.pill.ssdp   { border-color: #BACE00; color: #5a6a00; }
.pill.manual { border-color: #707070; color: #404040; }
/* Running HomeServer blocks for a speaker (Player / Sound). */
.pill.blk     { border-color: #BACE00; background: #BACE00; color: #202020; }
.pill.blk-none { border-style: dashed; color: #909090; }
.pill.blk-many { border-color: #d08000; background: #fff4e0; color: #7a4a00; }
.player-card .pc-blocks { margin-top: 4px; font-size: 11px; color: #505050; }
.snd-lost { color: #c0392b; font-weight: bold; }
.btn-like { display: inline-block; cursor: pointer; padding: 4px 10px; border-radius: 14px; background: #505050; color: #fff; font-size: 12px; white-space: nowrap; vertical-align: middle; }
#sounds td:last-child { white-space: nowrap; }
.btn-like:hover { background: #303030; }
.player-card .pc-blocks > span + span::before { content: " \00b7  "; color: #a0a0a0; }
.blk-unmatched { margin-top: 8px; color: #7a4a00; }
.blk-unmatched ul { margin: 4px 0; padding-left: 18px; }

/* Toast: subtle Gira-styled bottom-right banner */
.toast { position: fixed; right: 30px; bottom: 30px; background: #505050;
         color: white; padding: 10px 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.25);
         display: none; font-size: 12px; }
.toast.error { background: #a83232; }

code { background: #f5f5f5; padding: 1px 6px; border: 1px solid #e8e8e8;
       font-family: ui-monospace, 'Courier New', monospace; font-size: 0.85em;
       word-break: break-all; }

/* Player card list: one block per Sonos player, laid out so the wide
   UUID can wrap inside its container instead of pushing the table
   beyond the 939px Gira frame. */
.player-list { border-top: 1px solid #c0c0c0; }
.player-card { border-bottom: 1px solid #c0c0c0; padding: 12px 0; }
.player-card .pc-head { display: flex; align-items: baseline; gap: 12px;
                        margin-bottom: 6px; flex-wrap: wrap; }
.player-card .pc-zone { font-size: 14px; font-weight: 400; color: #202020;
                        flex: 1 1 auto; min-width: 0; }
.player-card .pc-zone:empty::before { content: "(no Sonos zone name)";
                                      color: #a0a0a0; font-style: italic; }
.player-card .pc-uuid { font-family: ui-monospace, 'Courier New', monospace;
                        font-size: 11px; color: #707070; word-break: break-all; }
/* Click-to-copy affordance on the UUID. The label below the zone name
   is the "Use as Host" mechanism — clicking the UUID copies it into
   the clipboard so the integrator can paste straight into the Sonos
   Player block's Host input. */
.player-card .pc-uuid-copy { cursor: pointer; padding: 1px 4px;
                             border-radius: 2px; transition: background 0.15s; }
.player-card .pc-uuid-copy:hover { background: #BACE00; color: #202020; }
.player-card .pc-uuid-copy::before { content: "⧉  ";
                                     font-family: inherit; opacity: 0.6; }
.player-card .pc-grid { display: grid; gap: 6px 16px; align-items: center;
                        grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)
                                               minmax(0, 1fr) auto; }
.player-card .pc-field { min-width: 0; }
.player-card .pc-field label { display: block; font-size: 11px; color: #808080;
                               margin-bottom: 2px; }
.player-card .pc-field input { width: 100%; }
.player-card .pc-actions { display: flex; gap: 4px; align-items: end; }
.player-card .pc-tunables, .player-card .pc-presets { margin-top: 8px; }
.player-card .pc-tunables summary, .player-card .pc-presets summary {
  cursor: pointer; color: #606060;
  font-size: 11px; user-select: none; padding: 4px 0; }
.player-card .pc-tunables summary:hover,
.player-card .pc-presets summary:hover { color: #202020; }
.player-card .pc-tunables[open] summary,
.player-card .pc-presets[open] summary { color: #202020; }
.player-card .pc-tunables .pc-grid { margin-top: 6px; }
.player-card .pc-presets .pp-table { margin-top: 4px; }
.player-card .pc-presets .pp-table th { background: #f5f5f5; }
.player-card .pc-presets .pp-table input { padding: 4px 6px; }
.player-card .pc-meta { margin-top: 6px; font-size: 11px; color: #808080;
                        display: flex; gap: 12px; flex-wrap: wrap; }
.player-card .pc-meta .pc-model { color: #505050; }
@media only screen and (max-width: 720px) {
  .player-card .pc-grid { grid-template-columns: 1fr 1fr; }
  .player-card .pc-actions { grid-column: 1 / -1; justify-content: flex-end; }
  /* Favourite title on its own line, buttons below it. */
  .fav-row { grid-template-columns: 1fr; gap: 4px; }
  .fav-actions { flex-wrap: wrap; }
}
/* Group preset editor */
details.group-add { margin-top: 12px; padding: 8px 12px; background: #f5f5f5; border: 1px solid #e0e0e0; }
details.group-add summary { font-weight: 400; color: #505050; cursor: pointer; padding: 4px 0; }
details.group-add .row { margin-top: 6px; }
.members-pick { display: flex; flex-wrap: wrap; gap: 6px; }
.member-chip { display: inline-flex; align-items: center; gap: 4px;
               padding: 4px 10px; background: white; border: 1px solid #c0c0c0;
               font-size: 11px; cursor: pointer; user-select: none; }
.member-chip.on { background: #BACE00; border-color: #BACE00; color: #202020; }
.member-chip.master { background: #505050; border-color: #505050; color: white;
                      cursor: not-allowed; }
.member-chip.master:hover { background: #505050; }
.member-chip.master .master-tag { font-style: normal; font-size: 10px;
                                  opacity: 0.85; margin-left: 4px; }
.member-chip input { display: none; }
.group-members-display { font-size: 11px; color: #505050; }
.group-members-display .empty { color: #a0a0a0; font-style: italic; }

/* Inline favorites pane, shown when "Favorites" is clicked on a card */
.pc-favs:empty { display: none; }
.pc-favs { margin-top: 10px; padding: 8px 12px; background: #f5f5f5;
           border: 1px solid #e0e0e0; }
.favs-head { font-size: 11px; color: #505050; margin-bottom: 6px;
             padding-bottom: 4px; border-bottom: 1px solid #e0e0e0; }
.favs-head .muted { font-weight: normal; color: #808080; }
.favs-empty { font-size: 12px; color: #808080; font-style: italic; padding: 4px 0; }
.fav-row { display: grid; grid-template-columns: 60px 1fr auto;
           gap: 10px; align-items: center; padding: 4px 0;
           border-bottom: 1px solid #ececec; }
.fav-row:last-child { border-bottom: 0; }
.fav-type { font-size: 10px; text-transform: uppercase; color: #707070;
            letter-spacing: 0.5px; }
.fav-title { font-size: 12px; color: #202020; word-break: break-word; }
.fav-actions { display: flex; gap: 4px; flex-wrap: nowrap; }
input.num { width: 64px; font-weight: bold; }
.fav-actions button.small { white-space: nowrap; }

/* Two-column "grid" used by the Cloud section */
.grid { display: grid; grid-template-columns: 224px minmax(0, 1fr); gap: 6px 12px;
        margin-bottom: 8px; }
.grid > label { font-size: 12px; color: #505050; align-self: center; }
.grid > div { min-width: 0; overflow-wrap: anywhere; }
@media only screen and (max-width: 720px) {
  /* Label above its field: beside it the field was ~60 px wide. */
  .grid { grid-template-columns: minmax(0, 1fr); gap: 2px; }
  .grid > label { margin-top: 8px; }
  .header { padding: 24px 0; margin-bottom: 24px; }
  .header > h1 { font-size: 30px; }
  .header > .brand { font-size: 22px; margin-right: 14px; }
  .toc { margin: -12px 30px 18px; position: static; }
}

/* Footers, mirroring the HS index page (/main-site/hs.css conventions:
   light-grey upper bar with version-info+links, slightly-darker bar
   beneath with API-link helpers in muted text). */
.footer1 { display: flex; background-color: #f5f5f5; padding: 10px 30px;
           font-size: 14px; line-height: 24px; margin-top: 30px; }
.footer1 > .left  { flex: 1 1 60%; }
.footer1 > .right { flex: 0 0 40%; text-align: right; }
.footer1 a { color: #505050; text-decoration: none; }
.footer1 a:hover { color: #BACE00; }
.footer2 { background-color: rgb(230,230,230); padding: 10px 30px;
           font-size: 14px; color: #808080; }
.footer2 > a { color: inherit; text-decoration: none; margin-right: 18px; }
.footer2 > a:hover { color: #505050; }
</style>
</head>
<body>
<div class="container">
<div class="content">
<div class="header">
  @@WORDMARK@@
  <h1><span class="vh">Sonos </span>Admin</h1>
</div>
<nav class="toc" aria-label="Sections">
  <a href="#players-section">Players</a>
  <a href="#presets">Global presets</a>
  <a href="#groups-section">Group presets</a>
  <a href="#sounds-section">Sounds</a>
  <a href="#alarm-section">Alarm</a>
  <a href="#defaults">Player Defaults</a>
  <a href="#cloud">Sonos Cloud</a>
  <a href="#remote">Remote access</a>
  <a href="#diagnostics">Diagnostics</a>
</nav>
<div id="stale-warn" class="block" style="display:none;border:2px solid #c0392b;padding:12px">
  <strong>The Sonos Admin block is not running.</strong>
  This page still shows the last state, but changes cannot be saved. The
  block was removed from the project or failed to start: check it in the
  GPA, or restart the HomeServer.
</div>
<div id="dup-warn" class="block" style="display:none;border:2px solid #c0392b;padding:12px">
  <strong>There is more than one Sonos Admin block in the project.</strong>
  They share one player list but save it separately, so after a restart
  older settings can come back. Keep one Sonos Admin block and remove the
  others.
</div>
<div id="persist-warn" class="block" style="display:none;border:2px solid #c0392b;padding:12px">
  <strong>The saved configuration could not be read.</strong>
  It has been left untouched and this page starts empty. The first change
  you make here is saved and replaces it. Restoring a project backup of the
  HomeServer brings the old configuration back.
</div>
<div class="block">
  <section id="players-section">
    <h2>Players</h2>
    <div id="players-state" class="muted">Loading...</div>
    <p class="muted">For the Sonos Player block's <code>Host</code> input,
       prefer the <strong>UUID</strong> (stable across firmware updates and
       DHCP renumbering). <strong>Click the UUID</strong> below to copy it
       to the clipboard.</p>
    <input id="players-filter" type="search" placeholder="Filter players (room, name, IP, model, no-block)" style="max-width: 320px">
    <div id="players" class="player-list"></div>
    <div class="row">
      <input id="np-name" type="text" placeholder="name (e.g. livingroom)">
      <input id="np-ip"   type="text" placeholder="IP (optional if MAC given)">
      <input id="np-mac"  type="text" placeholder="MAC (recommended for DHCP)">
      <button id="np-add">Add player</button>
      <button id="np-scan" class="secondary">Scan now (SSDP)</button>
    </div>
  </section>

  <section id="presets">
    <h2>Global presets</h2>
    <p class="muted">
      Global presets are shared by every Sonos Player block — radio
      stations, Sonos favorites, Spotify / Apple Music playlists, Sonos
      saved queues, and line-in sources from a Connect:Amp / Port / Five.
      Wire one of the Sonos Player block's two preset-trigger inputs:
      write the <strong>#</strong> shown below into <code>StartRadio</code>
      (numeric), or write the <strong>Name</strong> into
      <code>StartRadioName</code> (string, case-insensitive).
      Global presets start at index <strong>11</strong> — indices 1..10
      are reserved for the <em>per-player presets</em> configured on
      each player card above. <code>StartRadio = 14</code> plays the
      preset shown as #14, on every player.
      Each preset keeps its number: adding or removing other presets
      never shifts it. Edit the <strong>#</strong> to move a preset to
      a specific number.
    </p>
    <div class="tscroll"><table id="stations">
      <thead><tr>
        <th style="width:5%">#</th>
        <th style="width:9%">Type</th>
        <th style="width:24%">Name</th>
        <th>Stream URI</th>
        <th style="width:7%">Meta</th>
        <th style="width:8%">Actions</th>
      </tr></thead><tbody></tbody>
    </table></div>
    <div class="row">
      <input id="ns-name" type="text" placeholder="name">
      <input id="ns-uri"  type="text" class="wide" placeholder="stream URL: http://... or x-rincon-mp3radio://...">
      <button id="ns-add">Add preset</button>
    </div>
    <p class="muted" style="margin-top:14px">
      Or create a <strong>join preset</strong>: triggering this preset
      makes the Sonos Player join an existing master speaker (it stops
      its own playback and inherits the master&apos;s). Use it to wire
      a single KNX address to "follow the kitchen" or similar.
    </p>
    <div class="row">
      <input id="nj-name" type="text" placeholder="preset name (e.g. Join Kitchen)">
      <select id="nj-master"></select>
      <button id="nj-add">Add join preset</button>
    </div>
  </section>

  <section id="groups-section">
    <h2>Group presets</h2>
    <p class="muted">
      Pre-defined Sonos zone groups. Each preset picks a
      <strong>master</strong> (the coordinator that keeps playing its
      content) plus one or more <strong>members</strong> that join.
      From any Sonos Player block write the <strong>#</strong> below
      into <code>GroupPreset</code> (numeric) or the <strong>Name</strong>
      into <code>GroupPresetName</code> (string) to form the group on
      demand. Write <code>Ungroup = 1</code> on a player to make it
      stand alone again.
    </p>
    <div class="tscroll"><table id="groups">
      <thead><tr>
        <th style="width:6%">#</th>
        <th style="width:22%">Name</th>
        <th style="width:22%">Master</th>
        <th>Members</th>
        <th style="width:10%">Actions</th>
      </tr></thead><tbody></tbody>
    </table></div>
    <details class="group-add">
      <summary>Add group preset</summary>
      <div class="row">
        <input id="ng-name" type="text" placeholder="name (e.g. Whole Home)" style="max-width: 320px">
      </div>
      <div class="row">
        <label class="muted" style="width: 60px">Master:</label>
        <select id="ng-master" style="max-width: 254px"></select>
      </div>
      <div class="row">
        <label class="muted" style="width: 60px; vertical-align: top">Members:</label>
        <div id="ng-members" class="members-pick"></div>
      </div>
      <div class="row">
        <button id="ng-add">Add group preset</button>
      </div>
    </details>
  </section>

  <section id="sounds-section">
    <h2>Sounds</h2>
    <p class="muted">Notification clips (doorbell, alarm, …) the Sonos Player block can play via the <code>PlaySound</code> input. Upload an MP3/WAV/AAC/OGG/FLAC, write the row&apos;s <strong>#</strong> into <code>PlaySound</code> on a Player block — the player snapshots its current state, plays the clip, then restores what was playing (preset, queue position, volume, mute).</p>
    <p class="muted">Upload MP3 (64 kbit/s mono is plenty for speech and alarm tones), up to 1 MB per sound and 3 MB together. The files are kept on the HomeServer&apos;s disk, in three places (/var/tmp, /tmp and the module&apos;s home directory); a copy that is gone is made again from another. Should all copies be gone, the list says so: <em>Upload again</em> on that row restores it with its number, and meanwhile the alarm plays the built-in slow whoop. The built-in slow whoop (#900) needs no file.</p>
    <p id="snd-usage" class="muted"></p>
    <div class="tscroll"><table id="sounds">
      <thead><tr>
        <th style="width:5%">#</th>
        <th style="width:32%">Name</th>
        <th>Filename</th>
        <th style="width:10%">Size</th>
        <th style="width:8%">Actions</th>
      </tr></thead><tbody></tbody>
    </table></div>
    <div class="row">
      <input id="snd-name" type="text" placeholder="name (e.g. Doorbell)" style="max-width: 260px">
      <input id="snd-file" type="file" accept="audio/*" style="max-width: 320px">
      <button id="snd-upload">Upload sound</button>
      <span id="snd-state" class="muted"></span>
    </div>
  </section>

  <section id="alarm-section">
    <h2>Alarm</h2>
    <p class="muted">Wire the evacuation alarm to the <code>Alarm</code> input of every Sonos Player block (1 = on, 0 = off). While it is 1 the speaker leaves its group, is unmuted and plays the alarm sound over and over at the alarm volume; music stops and every other command to the block is ignored. When it goes back to 0 the sound stops, volume and mute return to what they were, and the speaker stays silent. With no alarm sound chosen the speakers are only stopped and muted. Set a different volume for one room under <em>Advanced overrides</em> on its player card.</p>
    <p class="muted"><code>AlarmDrill</code> (evacuation drill) and <code>AlarmTest</code> (test message, for example while the installation is being tested) work the same way with their own sound. The alarm always wins over a drill, a drill over a test: a real alarm during a test plays the alarm sound at once. After test messages alone the music that was playing goes on where it was. After an alarm or a drill (also one during a test) the speakers stay silent, unless <em>After an alarm or drill</em> says to play on; a 1 on a Player block&apos;s <code>AlarmResume</code> input (a button) plays its music on later, up to a day after.</p>
    <p class="muted"><strong>Not a certified evacuation system</strong> (NEN 2575 / EN 54): Sonos has no backup power, depends on the network and a speaker can be switched off. Use it only in addition to the real installation.</p>
    <div class="grid">
      <label for="al-sound">Alarm sound</label><select id="al-sound"><option value="">None - only stop and mute the speakers</option></select>
      <label for="al-drill">Drill sound</label><select id="al-drill"><option value="">Same as the alarm sound</option></select>
      <label for="al-test">Test sound</label><select id="al-test"><option value="">None - only stop and mute the speakers</option></select>
      <label for="al-vol">Alarm volume (1-100)</label><input id="al-vol" type="number" min="1" max="100" step="1" placeholder="60">
      <label for="al-after">After an alarm or drill</label><select id="al-after"><option value="silent">Stay silent - the AlarmResume input plays the music on</option><option value="resume">Play the music on, as before the alarm</option></select>
    </div>
    <div class="row">
      <button id="al-save">Save alarm</button>
      <span id="al-state" class="muted"></span>
    </div>
  </section>

  <section id="defaults">
    <h2>Player Defaults</h2>
    <p class="muted">Settings for every Sonos Player block in the project (the blocks have no inputs for them). Change them for a single player under <em>Advanced overrides</em> on its card above. Blocks pick up a change on their next poll.</p>
    <div class="grid">
      <label for="pd-poll">Status poll interval (seconds)</label><input id="pd-poll" type="number" min="10" step="1">
      <label for="pd-sub">UPnP subscription timeout (seconds)</label><input id="pd-sub" type="number" min="60" step="1">
      <label for="pd-http">HTTP timeout (seconds)</label><input id="pd-http" type="number" min="2" step="1">
      <label for="pd-cb">Callback base URL (leave empty for auto)</label><input id="pd-cb" type="text" placeholder="http://&lt;homeserver-ip&gt;:8081">
      <label for="pd-marq">Max text length (0 = no marquee)</label><input id="pd-marq" type="number" min="0" step="1" placeholder="0">
    </div>
    <div class="row">
      <button id="pd-save">Save defaults</button>
      <span id="pd-state" class="muted"></span>
    </div>
  </section>

  <section id="cloud">
    <h2>Sonos Cloud (optional)</h2>
    <p class="muted">Configure OAuth credentials so a future LBS can use the Sonos Cloud Control API as a fallback when local SOAP is unavailable. Local SOAP remains the primary path.</p>
    <div class="grid">
      <label for="c-id">Client ID</label><input id="c-id" type="text">
      <label for="c-secret">Client secret</label><input id="c-secret" type="password" autocomplete="off">
      <label for="c-redirect">Redirect base (this Admin URL)</label><input id="c-redirect" type="text">
    </div>
    <div class="row">
      <button id="c-save">Save credentials</button>
      <button id="c-authorize" class="secondary">Authorize with Sonos</button>
      <span id="c-state" class="muted"></span>
    </div>
  </section>

  <section id="remote">
    <h2>Remote access via the HomeServer</h2>
    <p class="muted">
      The HomeServer forwards <code id="ra-url">https://&lt;homeserver&gt;/sonos/</code>
      to this page, over HTTPS with the HomeServer&apos;s own address and
      certificate (inputs E1 <em>base path</em> and E2 <em>port</em> of this
      block). That address is <strong>not</strong> protected by the
      HomeServer login and may be reachable from the internet, so it stays
      locked until you set a password here. Access on the local network
      (port 8080) needs no password and is unchanged.
    </p>
    <div class="grid">
      <label>Status</label><div id="ra-status" class="muted">Loading...</div>
      <label for="ra-pw">New password (min. 8 characters)</label><input id="ra-pw" type="password" autocomplete="new-password">
      <label for="ra-hosts">Extra host names (LAN)</label><input id="ra-hosts" type="text" placeholder="homeserver.example.nl, .example.nl">
    </div>
    <p class="muted">
      On the local network this page answers to IP addresses, single names
      (<code>homeserver</code>) and names ending in .local, .lan, .home,
      .fritz.box, .internal. Any other name you use for the HomeServer must
      be listed above; this stops other web sites from reaching the page
      through your browser (DNS rebinding). <span id="ra-blocked"></span>
    </p>
    <div class="row">
      <button id="ra-save">Set password</button>
      <button id="ra-clear" class="secondary">Remove password (lock)</button>
      <button id="ra-hosts-save" class="secondary">Save host names</button>
      <button id="ra-logout" class="secondary" style="display:none">Log out</button>
    </div>
    <div id="ra-last" class="muted"></div>
  </section>

  <section id="diagnostics">
    <h2>Diagnostics</h2>
    <div class="muted" id="diag">Loading...</div>
  </section>
</div>
<div class="footer1">
  <div class="left">Sonos Admin &middot; LBS 22001</div>
  <div class="right"><a data-href="/api/info" target="_blank">/api/info</a></div>
</div>
<div class="footer2">
  <a data-href="/api/players">/api/players</a>
  <a data-href="/api/stations">/api/stations</a>
  <a data-href="/api/cloud">/api/cloud</a>
  <a data-href="/api/player-defaults">/api/player-defaults</a>
  <a data-href="/api/sounds">/api/sounds</a>
  <a data-href="/tile.html">/tile.html</a>
</div>
</div>
</div>
<div id="toast" class="toast"></div>

<script>
// Page base: '' on http://<hs>:8080/, '/sonos' when the HomeServer
// forwards https://<hs>/sonos/ — with or without the trailing slash.
// Only a plain path (what a base path can be): anything else - a
// "//other.host" path in particular - would send the API calls to
// another site.
const BASE = (p => /^(\/[\w.~-]+)*$/.test(p) ? p : '')(location.pathname.replace(/\/(index\.html)?$/, ''));
document.querySelectorAll('a[data-href]').forEach(a => { a.href = BASE + a.dataset.href; });
function toast(msg, err) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast' + (err ? ' error' : '');
  t.style.display = 'block'; setTimeout(() => t.style.display = 'none', 2500);
}
async function api(method, path, body) {
  const opts = { method, headers: { 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);
  const res = await fetch(BASE + path, opts);
  if (res.status === 401) { location.href = BASE + '/'; throw new Error('Login required'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.message || ('HTTP ' + res.status));
  return data;
}
function esc(s) {
  return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

// Cross-context clipboard copy: navigator.clipboard.writeText only
// works in a Secure Context (HTTPS or localhost). The Admin runs on
// plain HTTP over the LAN, so the modern API rejects and we'd fall
// back to a prompt() — which is the bug the user reported. The legacy
// execCommand('copy') path predates secure-context gating and works
// over HTTP back to IE10. We try the modern API first when available,
// then the legacy path, and only as a last resort show a prompt.
async function copyToClipboard(text) {
  if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
    try { await navigator.clipboard.writeText(text); return true; }
    catch (e) { /* fall through to legacy */ }
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '0';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch (e) { return false; }
}
// Maximum per-player preset slots, set from /api/players response.
// 10 by design but kept dynamic so the UI follows the server.
let _presetSlots = 10;

// Build the inner HTML for one player's per-player-preset table. Each
// row is either a configured preset (name + URI + Type + delete) or
// an empty slot with inline name + URI inputs and a Save button. The
// click + change handlers further down route the values into PUT /
// DELETE on /api/players/{pid}/presets/{slot}.
function renderPlayerPresets(p) {
  const byslot = {};
  for (const ps of (p.presets || [])) byslot[ps.slot] = ps;
  let rows = '';
  for (let n = 1; n <= _presetSlots; n++) {
    const ps = byslot[n];
    if (ps) {
      const typeBadge = ps.type
        ? '<span class="fav-type">' + esc(ps.type) + '</span>' : '<span class="muted">—</span>';
      rows +=
        '<tr>' +
          '<td><strong>' + n + '</strong></td>' +
          '<td>' + typeBadge + '</td>' +
          '<td><input data-pp-edit="' + esc(p.id) + '" data-slot="' + n + '" data-field="name" value="' + esc(ps.name) + '"></td>' +
          '<td><input data-pp-edit="' + esc(p.id) + '" data-slot="' + n + '" data-field="uri" value="' + esc(ps.uri) + '"></td>' +
          '<td><button class="danger small" title="Remove" data-pp-del="' + esc(p.id) + '" data-slot="' + n + '" aria-label="Remove">&times;</button></td>' +
        '</tr>';
    } else {
      rows +=
        '<tr>' +
          '<td><strong>' + n + '</strong></td>' +
          '<td><span class="muted">—</span></td>' +
          '<td><input data-pp-new="' + esc(p.id) + '" data-slot="' + n + '" data-field="name" placeholder="(empty)"></td>' +
          '<td><input data-pp-new="' + esc(p.id) + '" data-slot="' + n + '" data-field="uri" placeholder="stream URL or favorite URI"></td>' +
          '<td><button class="small" data-pp-add="' + esc(p.id) + '" data-slot="' + n + '">Add</button></td>' +
        '</tr>';
    }
  }
  return (
    '<div class="tscroll"><table class="pp-table">' +
      '<thead><tr>' +
        '<th style="width:5%">#</th>' +
        '<th style="width:9%">Type</th>' +
        '<th style="width:30%">Name</th>' +
        '<th>URI</th>' +
        '<th style="width:8%">Actions</th>' +
      '</tr></thead><tbody>' + rows + '</tbody>' +
    '</table></div>'
  );
}

// With 100+ speakers: show only the cards that match the filter box.
function applyPlayerFilter() {
  const q = (document.getElementById('players-filter').value || '').trim().toLowerCase();
  for (const card of document.querySelectorAll('#players .player-card')) {
    card.style.display = (!q || (card.dataset.search || '').includes(q)) ? '' : 'none';
  }
}
document.getElementById('players-filter').addEventListener('input', applyPlayerFilter);
// Which HomeServer blocks use this speaker: the Player and Sound blocks
// report on every poll, so a new block shows up within one poll and a
// removed one disappears after a few missed polls.
function blockPills(nPlayer, nSound) {
  const pill = (n, label, what) => {
    if (!n) return '';
    if (n === 1) {
      return '<span class="pill blk" title="A ' + what + ' block in the HomeServer project uses this speaker">' +
             label + ' block</span>';
    }
    return '<span class="pill blk-many" title="' + n + ' ' + what + ' blocks use this speaker. ' +
           'That works, but each one polls and sends commands on its own: check the Host inputs.">' +
           n + ' ' + label + ' blocks</span>';
  };
  if (!nPlayer && !nSound) {
    return '<span class="pill blk-none" title="No Sonos Player or Sound block in the HomeServer project uses this speaker">no block</span>';
  }
  return pill(nPlayer, 'Player', 'Sonos Player') + pill(nSound, 'Sound', 'Sonos Sound Enhancement');
}
// One entry per block with its Host input as typed in the project, so
// the block can be found in Experte. Host values come from the project:
// escaped like everything else.
function blockLine(list, total) {
  if (!list.length) return '';
  const kind = { player: 'Player block', sound: 'Sound block' };
  const items = list.map(b => '<span>' + esc(kind[b.kind] || b.kind) + ', Host ' +
    (b.host ? '<code>' + esc(b.host) + '</code>' : '<em>(empty)</em>') + '</span>');
  if (total > list.length) items.push('<span>+' + (total - list.length) + ' more</span>');
  return '<div class="pc-blocks">' + items.join('') + '</div>';
}
async function refreshPlayers() {
  const r = await api('GET', '/api/players');
  if (r.presetSlots) _presetSlots = r.presetSlots;
  const presetSlots = _presetSlots;
  const list = document.getElementById('players');
  // Keep what the user had open (advanced overrides, presets, a
  // Favorites browse): adding a favourite or a slot refreshes the list.
  const prevOpen = {};
  for (const c of list.querySelectorAll('.player-card[data-pid]')) {
    const tun = c.querySelector('details.pc-tunables');
    const pre = c.querySelector('details.pc-presets');
    // Typed into an empty slot but not added yet (Add on another slot
    // re-renders the card and emptied these fields).
    const typed = {};
    for (const i of c.querySelectorAll('input[data-pp-new]')) {
      if (i.value) typed[i.dataset.slot + '|' + i.dataset.field] = i.value;
    }
    prevOpen[c.dataset.pid] = {
      tun: !!(tun && tun.open), pre: !!(pre && pre.open),
      favs: c.querySelector('.pc-favs'), typed,
    };
  }
  list.innerHTML = '';
  for (const p of r.players) {
    const zone = p.zoneName || '';
    const uuid = p.uuid || '';
    const card = document.createElement('div');
    card.className = 'player-card';
    card.dataset.pid = p.id;
    const blk = p.blocks || {};
    const nPlayer = blk.player || 0, nSound = blk.sound || 0;
    card.dataset.search = [zone, p.name, p.ip, p.model, uuid,
      nPlayer ? 'player-block' : 'no-block', nSound ? 'sound-block' : ''].join(' ').toLowerCase();
    // The UUID itself is the "Use as Host" affordance: click to copy
    // into the clipboard for pasting into the Sonos Player block's
    // Host input. Hover state + a small "click to copy" tooltip make
    // the interaction discoverable without taking up a button slot.
    const uuidContent = uuid
      ? '<span class="pc-uuid pc-uuid-copy" data-host="' + esc(uuid) +
        '" title="Click to copy UUID for the Sonos Player Host input">' +
        esc(uuid) + '</span>'
      : '<span class="pc-uuid"><em>no UUID yet</em></span>';
    card.innerHTML =
      '<div class="pc-head">' +
        '<div class="pc-zone">' + esc(zone) + '</div>' +
        blockPills(nPlayer, nSound) +
        '<span class="pill ' + esc(p.source) + '">' + esc(p.source) + '</span>' +
      '</div>' +
      '<div>' + uuidContent + '</div>' +
      blockLine(p.blockList || [], nPlayer + nSound) +
      '<div class="pc-grid" style="margin-top:8px">' +
        '<div class="pc-field">' +
          '<label>Custom name</label>' +
          '<input data-edit="' + esc(p.id) + '" data-field="name" value="' + esc(p.name) + '" placeholder="(none)">' +
        '</div>' +
        '<div class="pc-field">' +
          '<label>IP</label>' +
          '<input data-edit="' + esc(p.id) + '" data-field="ip" value="' + esc(p.ip) + '">' +
        '</div>' +
        '<div class="pc-field">' +
          '<label>MAC</label>' +
          '<input data-edit="' + esc(p.id) + '" data-field="mac" value="' + esc(p.mac) + '">' +
        '</div>' +
        '<div class="pc-actions">' +
          '<button class="secondary small" data-favs="' + esc(p.id) + '" title="Browse Sonos Favorites on this player">Favorites</button>' +
          '<button class="danger small" data-del-player="' + esc(p.id) + '" title="Remove" aria-label="Remove">&times;</button>' +
        '</div>' +
      '</div>' +
      '<div class="pc-meta">' +
        (p.model ? '<span class="pc-model">' + esc(p.model) + '</span>' : '') +
        (p.hidden ? '<span class="pc-model" title="Satellite, Sub, second speaker of a stereo pair, Boost or Bridge: cannot play on its own. Use the main speaker instead.">not playable on its own</span>' : '') +
      '</div>' +
      // Per-player tunable overrides. Empty fields = use the project
      // default from the Player Defaults section. The placeholder
      // shows what each default currently is so the integrator knows
      // what they're overriding.
      '<details class="pc-tunables">' +
        '<summary>Advanced overrides</summary>' +
        '<div class="pc-grid">' +
          '<div class="pc-field">' +
            '<label>Status poll (s)</label>' +
            '<input type="number" min="10" data-edit="' + esc(p.id) + '" data-field="pollInterval" ' +
                   'value="' + esc(p.pollInterval || '') + '" placeholder="default">' +
          '</div>' +
          '<div class="pc-field">' +
            '<label>UPnP sub (s)</label>' +
            '<input type="number" min="60" data-edit="' + esc(p.id) + '" data-field="subTimeout" ' +
                   'value="' + esc(p.subTimeout || '') + '" placeholder="default">' +
          '</div>' +
          '<div class="pc-field">' +
            '<label>HTTP timeout (s)</label>' +
            '<input type="number" min="2"  data-edit="' + esc(p.id) + '" data-field="httpTimeout" ' +
                   'value="' + esc(p.httpTimeout || '') + '" placeholder="default">' +
          '</div>' +
          '<div class="pc-field">' +
            '<label>Max text length</label>' +
            '<input type="number" min="0"  data-edit="' + esc(p.id) + '" data-field="marqueeMaxLength" ' +
                   'value="' + esc(p.marqueeMaxLength == null ? '' : p.marqueeMaxLength) + '" placeholder="default" ' +
                   'title="0 = no marquee on this player; empty = project default">' +
          '</div>' +
          '<div class="pc-field">' +
            '<label>Alarm volume</label>' +
            '<input type="number" min="1" max="100" data-edit="' + esc(p.id) + '" data-field="alarmVolume" ' +
                   'value="' + esc(p.alarmVolume || '') + '" placeholder="default" ' +
                   'title="Volume this speaker plays the alarm sound at; empty = the Alarm section">' +
          '</div>' +
          '<div class="pc-field" style="grid-column:1 / -1">' +
            '<label>Callback base URL</label>' +
            '<input type="text" data-edit="' + esc(p.id) + '" data-field="callbackBase" ' +
                   'value="' + esc(p.callbackBase || '') + '" placeholder="default (auto from LAN IP)">' +
          '</div>' +
        '</div>' +
      '</details>' +
      // Per-player preset slots. 1..10 are always shown; configured
      // slots carry name + URI + Type, empty slots show "(empty)".
      // The index in this card is what the integrator writes into
      // StartRadio on the Player block — and it never collides with
      // global presets because those start at 11.
      '<details class="pc-presets">' +
        '<summary>Per-player presets (slots 1&ndash;' + presetSlots + ')</summary>' +
        '<p class="muted" style="margin:4px 0 6px">' +
          'Triggering slot <strong>N</strong> on this player plays the ' +
          'preset stored in slot N. Empty slots are skipped by ' +
          '<code>PresetNextPrev</code>. Slot index is local to this ' +
          'player; the same slot number on another player can hold a ' +
          'different preset.' +
        '</p>' +
        renderPlayerPresets(p) +
      '</details>' +
      '<div class="pc-favs" id="favs-' + esc(p.id) + '"></div>';
    const prev = prevOpen[p.id];
    if (prev) {
      if (prev.tun) card.querySelector('details.pc-tunables').open = true;
      if (prev.pre) card.querySelector('details.pc-presets').open = true;
      if (prev.favs && prev.favs.childNodes.length) {
        card.querySelector('.pc-favs').replaceWith(prev.favs);
      }
      for (const i of card.querySelectorAll('input[data-pp-new]')) {
        const v = prev.typed[i.dataset.slot + '|' + i.dataset.field];
        if (v) i.value = v;
      }
    }
    list.appendChild(card);
  }
  if (r.players.length === 0) {
    list.innerHTML = '<div class="player-card" style="text-align:center;color:#808080">' +
      'No players yet. Click <strong>Scan now (SSDP)</strong> or add one manually below.' +
      '</div>';
  }
  applyPlayerFilter();
  document.getElementById('players-state').textContent =
    r.players.length + ' player(s); last scan ' + (r.lastDiscoveryAt || 'never') + '.';
}
async function refreshStations() {
  const r = await api('GET', '/api/stations');
  const tbody = document.querySelector('#stations tbody');
  tbody.innerHTML = '';
  // s.index is the fixed number StartRadio expects (11+); the server
  // already returns the list in that order. Editable so a preset can be
  // moved to a specific KNX number.
  const sorted = r.stations;
  sorted.forEach((s) => {
    const tr = document.createElement('tr');
    const hasMeta = !!(s.metadata && s.metadata.length > 0);
    const ptype = s.type || '';
    tr.innerHTML =
      '<td><input class="num" type="number" min="11" data-sedit="' + esc(s.id) + '" data-field="index" value="' + esc(s.index) + '"></td>' +
      '<td>' + (ptype ? '<span class="fav-type">' + esc(ptype) + '</span>' : '<span class="muted">—</span>') + '</td>' +
      '<td><input data-sedit="' + esc(s.id) + '" data-field="name" value="' + esc(s.name) + '"></td>' +
      '<td><input data-sedit="' + esc(s.id) + '" data-field="uri"  value="' + esc(s.uri)  + '"></td>' +
      '<td>' + (hasMeta ? '<span class="pill ssdp" title="Has music-service metadata">yes</span>' : '<span class="muted">—</span>') + '</td>' +
      '<td><button class="danger small" title="Remove" data-del-station="' + esc(s.id) + '" aria-label="Remove">&times;</button></td>';
    tbody.appendChild(tr);
  });
  if (!sorted.length) {
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#808080;padding:12px">' +
      'No presets yet. Add one above, or click <strong>Favorites</strong> on a player to import.' +
      '</td></tr>';
  }
}
// Fields of the Player defaults / Cloud forms the user changed but did
// not save yet: the periodic refresh must not put the old value back
// (tapping elsewhere to close the phone keyboard ends the "typing"
// pause, and Save would then store the old values).
const _dirty = new Set();
function _markDirty(e) {
  const id = e.target && e.target.id;
  if (id && /^(pd-|al-|c-|ra-hosts$)/.test(id)) _dirty.add(id);
}
document.addEventListener('input', _markDirty);
document.addEventListener('change', _markDirty);
function setField(id, v) {
  if (!_dirty.has(id)) document.getElementById(id).value = v;
}
function clearDirty(prefix) {
  for (const id of Array.from(_dirty)) if (id.startsWith(prefix)) _dirty.delete(id);
}
async function refreshCloud() {
  const r = await api('GET', '/api/cloud');
  setField('c-id', r.cloud.clientId || '');
  setField('c-secret', '');
  document.getElementById('c-secret').placeholder =
    r.cloud.clientSecretSet ? '(saved - type to replace)' : '';
  setField('c-redirect', r.cloud.redirectBase || (location.origin + BASE));
  document.getElementById('c-state').textContent =
    r.cloud.authorized ? 'Authorized; token expires in ' + r.cloud.expiresIn + 's' : 'Not authorized';
}
async function refreshPlayerDefaults() {
  const r = await api('GET', '/api/player-defaults');
  setField('pd-poll', r.defaults.pollInterval);
  setField('pd-sub', r.defaults.subTimeout);
  setField('pd-http', r.defaults.httpTimeout);
  setField('pd-cb', r.defaults.callbackBase || '');
  setField('pd-marq', r.defaults.marqueeMaxLength || 0);
  _alarmDefaults = r.defaults;
  renderAlarm();
}
// The Alarm section needs both the sounds list and the defaults; each
// refresh keeps its half and redraws.
let _alarmSounds = null, _alarmDefaults = null;
const ALARM_SELECTS = [['al-sound', 'alarmSoundId', 'None - only stop and mute the speakers'],
                       ['al-drill', 'drillSoundId', 'Same as the alarm sound'],
                       ['al-test', 'testSoundId', 'None - only stop and mute the speakers']];
function renderAlarm() {
  if (!_alarmSounds || !_alarmDefaults) return;
  const opts = _alarmSounds.map(s => '<option value="' + esc(s.id) + '">#' + esc(s.index) + ' ' +
                                     esc(s.name) + (s.missing ? ' (file lost)' : '') + '</option>').join('');
  // No whoop as the test message: it must not sound like the alarm.
  const testOpts = _alarmSounds.filter(s => s.source !== 'builtin').map(s => '<option value="' + esc(s.id) + '">#' +
                     esc(s.index) + ' ' + esc(s.name) + (s.missing ? ' (file lost)' : '') + '</option>').join('');
  const gone = k => _alarmDefaults[k] && !_alarmSounds.some(s => s.id === _alarmDefaults[k]);
  for (const [id, key, none] of ALARM_SELECTS) {
    if (_dirty.has(id)) continue;
    const sel = document.getElementById(id);
    // Chosen, but no longer in the library (lost before it was a file).
    const lostOpt = gone(key) ? '<option value="' + esc(_alarmDefaults[key]) + '">Sound lost at a restart (' +
      (key === 'testSoundId' ? 'stops and mutes' : 'the built-in slow whoop plays') + ')</option>' : '';
    sel.innerHTML = '<option value="">' + esc(none) + '</option>' + lostOpt + (key === 'testSoundId' ? testOpts : opts);
    sel.value = _alarmDefaults[key] || '';
  }
  const want = _alarmDefaults.alarmSoundId || '';
  setField('al-vol', _alarmDefaults.alarmVolume || 60);
  setField('al-after', _alarmDefaults.alarmAfter || 'silent');
  if (!ALARM_SELECTS.some(a => _dirty.has(a[0])) && !_dirty.has('al-vol') && !_dirty.has('al-after')) {
    const lost = ALARM_SELECTS.filter(a => a[1] !== 'testSoundId' && (gone(a[1]) ||
      _alarmSounds.some(s => s.missing && s.id === _alarmDefaults[a[1]])));
    document.getElementById('al-state').textContent = lost.length
      ? 'The file of a chosen sound was lost: the built-in slow whoop plays instead until it is uploaded again.'
      : want ? '' : 'No alarm sound chosen.';
  }
}
function fmtSize(n) {
  if (!n) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}
async function refreshSounds() {
  const r = await api('GET', '/api/sounds');
  _soundMaxBytes = r.maxBytes || 0;
  const usage = document.getElementById('snd-usage');
  const over = r.maxTotalBytes && r.usedBytes > r.maxTotalBytes;
  usage.textContent = r.maxTotalBytes ? 'Library: ' + (r.usedBytes ? fmtSize(r.usedBytes) : 'empty, room for') +
    (r.usedBytes ? ' of ' : ' ') + fmtSize(r.maxTotalBytes) +
    (over ? ' - too large: remove sounds (upload them again as MP3) before adding new ones.' : '') : '';
  usage.style.color = over ? '#c0392b' : '';
  const tbody = document.querySelector('#sounds tbody');
  tbody.innerHTML = '';
  for (const s of (r.sounds || [])) {
    const tr = document.createElement('tr');
    const builtin = s.source === 'builtin';
    const lock = builtin ? ' disabled' : '';
    tr.innerHTML =
      '<td><input class="num" type="number" min="1" data-snd-edit="' + esc(s.id) + '" data-field="index" value="' + esc(s.index) + '"' + lock + '></td>' +
      '<td><input data-snd-edit="' + esc(s.id) + '" data-field="name" value="' + esc(s.name) + '"' + lock + '></td>' +
      '<td><code>' + esc(s.filename) + '</code></td>' +
      '<td>' + (s.missing ? '<span class="snd-lost" title="The file was lost at a restart. Upload it again under this name: it keeps its number and its place in the Alarm section.">file lost</span>'
                : builtin ? 'built in' : fmtSize(s.size)) + '</td>' +
      '<td>' + (s.missing ? '<label class="btn-like small" title="Choose the file again: it keeps this number and its place in the Alarm section">Upload again' +
                '<input type="file" accept="audio/*" data-restore-sound="' + esc(s.id) + '" data-restore-name="' + esc(s.name) + '" hidden></label> ' : '') +
      (builtin ? '' : '<button class="danger small" title="Remove" data-del-sound="' + esc(s.id) + '" aria-label="Remove">&times;</button>') + '</td>';
    tbody.appendChild(tr);
  }
  if (r.missing) {
    usage.textContent = usage.textContent.replace(/\.?$/, '. ') + r.missing + (r.missing === 1 ? ' sound was' : ' sounds were') +
      ' lost at a restart: use Upload again on its row.';
    usage.style.color = '#c0392b';
  }
  if (!(r.sounds || []).length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#808080;padding:12px">' +
      'No sounds yet. Upload an MP3 or WAV below.' +
      '</td></tr>';
  }
  _alarmSounds = r.sounds || [];
  renderAlarm();
}
async function refreshRemote() {
  const r = await api('GET', '/api/remote-access');
  document.getElementById('ra-url').textContent = r.url || '(off: base path E1 is empty)';
  document.getElementById('ra-status').textContent = r.status
    + (r.loginLockedFor ? ' - Remote login paused for ' + Math.ceil(r.loginLockedFor / 60)
       + ' min after ' + r.failedLogins + ' failed attempts (setting a new password ends this).'
       : (r.failedLogins ? ' - ' + r.failedLogins + ' failed login(s) in the last 15 min.' : ''));
  if (document.activeElement !== document.getElementById('ra-hosts')) {
    setField('ra-hosts', r.allowedHosts || '');
  }
  const b = r.blockedHost || {};
  document.getElementById('ra-blocked').innerHTML = b.host
    ? 'Last refused name: <code>' + esc(b.host) + '</code> (' + esc(b.at || '') + ')' : '';
  const l = r.lastRequest || {};
  document.getElementById('ra-last').innerHTML = r.requests
    ? 'Forwarded requests seen: <code>' + r.requests + '</code> &middot; last: <code>' +
      esc((l.method || '') + ' ' + (l.path || '') + ' from ' + (l.client || '') +
          (l.forwardHeaders ? ' [' + l.forwardHeaders + ']' : '')) + '</code>'
    : 'No request has come in through the HomeServer forwarding yet.';
}
document.getElementById('ra-save').addEventListener('click', guarded(async () => {
  const pw = document.getElementById('ra-pw').value;
  try { await api('PUT', '/api/remote-access', { password: pw });
        document.getElementById('ra-pw').value = ''; toast('Password set'); refreshRemote(); }
  catch (e) { toast(e.message, true); }
}));
document.getElementById('ra-hosts-save').addEventListener('click', guarded(async () => {
  try { await api('PUT', '/api/remote-access', { allowedHosts: document.getElementById('ra-hosts').value });
        clearDirty('ra-hosts'); toast('Host names saved'); refreshRemote(); }
  catch (e) { toast(e.message, true); }
}));
document.getElementById('ra-clear').addEventListener('click', guarded(async () => {
  if (!confirm('Remove the password? Remote access through the HomeServer is then locked.')) return;
  try { await api('PUT', '/api/remote-access', { clear: true }); toast('Remote access locked'); refreshRemote(); }
  catch (e) { toast(e.message, true); }
}));
document.getElementById('ra-logout').addEventListener('click', async () => {
  try { await fetch(BASE + '/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' } }); }
  finally { location.href = BASE + '/'; }
});
async function refreshDiag() {
  const r = await api('GET', '/api/info');
  document.getElementById('ra-logout').style.display = r.remote ? '' : 'none';
  const warn = document.getElementById('persist-warn');
  warn.style.display = r.persistCorrupt ? '' : 'none';
  document.getElementById('stale-warn').style.display = r.notRunning ? '' : 'none';
  document.getElementById('dup-warn').style.display = r.duplicateAdmin ? '' : 'none';
  document.getElementById('diag').innerHTML =
    'Listener port: <code>' + r.listenPort + '</code> &middot; ' +
    'Players: <code>' + r.playerCount + '</code> &middot; ' +
    'Presets: <code>' + r.stationCount + '</code> &middot; ' +
    'Groups: <code>' + (r.groupCount || 0) + '</code> &middot; ' +
    'Cloud authorized: <code>' + r.cloudAuthorized + '</code>' +
    (r.blockCount ? '<br>Running blocks: Sonos Player <code>' + (r.blockCount.player || 0) +
      '</code> &middot; Sound Enhancement <code>' + (r.blockCount.sound || 0) + '</code>' : '') +
    unmatchedBlocks(r.blocksUnmatched || []);
}
// Blocks whose Host input names no speaker in the list. Host values come
// from the HomeServer project: escaped like everything else.
function unmatchedBlocks(list) {
  if (!list.length) return '';
  const kind = { player: 'Sonos Player', sound: 'Sound Enhancement' };
  return '<div class="blk-unmatched"><strong>Blocks whose Host matches no player above:</strong><ul>' +
    list.map(b => '<li>' + esc(kind[b.kind] || b.kind) + ' block, Host ' +
      (b.host ? '<code>' + esc(b.host) + '</code>' : '<em>(empty)</em>') + '</li>').join('') +
    '</ul>Check the Host input for a typo, or add the speaker under Players.</div>';
}
// Render the member-chip area for a group editor. ``checked`` is a Set
// of player ids the user picked as members; ``masterId`` is the
// currently-selected master and is shown with a (master) tag + locked
// checkbox so it's obvious which player coordinates the group. The
// master is implicitly always "on" — Sonos requires the coordinator to
// be part of its own group — but it can't be toggled off in this view.
function renderMemberChips(container, checked, masterId) {
  if (!container) return;
  const entries = Object.entries(_playerIndex || {});
  if (!entries.length) {
    container.innerHTML = '<span class="muted">No players yet. Scan first.</span>';
    return;
  }
  container.innerHTML = entries.map(([pid, label]) => {
    const isMaster = pid === masterId;
    const on = isMaster || checked.has(pid);
    return '<label class="member-chip' +
           (on ? ' on' : '') +
           (isMaster ? ' master' : '') +
           '" data-pid="' + esc(pid) + '">' +
           '<input type="checkbox" value="' + esc(pid) + '"' +
             (on ? ' checked' : '') +
             (isMaster ? ' disabled' : '') + '>' +
           esc(label) +
           (isMaster ? ' <em class="master-tag">(master)</em>' : '') +
           '</label>';
  }).join('');
}

// A double click on Add / Upload sent two requests and created two
// records. While a button's action runs the button is disabled (a
// disabled button gets no clicks); ``fn`` gets the button.
function guarded(fn) {
  return async function (ev) {
    const b = ev.currentTarget;
    if (b.disabled) return;
    b.disabled = true;
    try { await fn(b, ev); } finally { b.disabled = false; }
  };
}
// The same for the buttons in the tables (one delegated handler).
async function withButton(t, fn) {
  const b = t.closest && t.closest('button');
  if (!b) return fn();
  if (b.disabled) return;
  b.disabled = true;
  try { return await fn(); } finally { b.disabled = false; }
}

function chipsCheckedSet(container) {
  const set = new Set();
  if (!container) return set;
  // Not the master's box: it is ticked and locked, and after a change of
  // master the old master would otherwise turn into a member.
  for (const i of container.querySelectorAll('input:checked:not(:disabled)')) set.add(i.value);
  return set;
}

// Cached so refreshGroups can label master + member cells without
// re-fetching /api/players.
let _playerIndex = {};

async function refreshGroups() {
  const r = await api('GET', '/api/groups');
  // Build the player picker options every refresh so master + members
  // dropdowns reflect the latest registry.
  const players = (await api('GET', '/api/players')).players;
  _playerIndex = {};
  for (const p of players) {
    _playerIndex[p.id] = (p.zoneName || p.name || p.ip || p.id);
  }
  // Rebuilding the pickers must keep what the user already chose in the
  // Add forms (a scan or the periodic refresh reset them).
  const masterSel = document.getElementById('ng-master');
  const keepMaster = masterSel.value;
  const keepChips = chipsCheckedSet(document.getElementById('ng-members'));
  masterSel.innerHTML = '<option value="">(pick a master)</option>' +
    players.map(p => '<option value="' + esc(p.id) + '">' + esc(_playerIndex[p.id]) + '</option>').join('');
  if (keepMaster && _playerIndex[keepMaster]) masterSel.value = keepMaster;
  // The "Add join preset" dropdown keys off the player's UUID rather
  // than its id — the URI we build (x-rincon:RINCON_...) is the UUID
  // verbatim, and only players with a known UUID can act as a master.
  const njSel = document.getElementById('nj-master');
  if (njSel) {
    const keepNj = njSel.value;
    const haveUuid = players.filter(p => p.uuid);
    njSel.innerHTML = '<option value="">(pick a master speaker)</option>' +
      haveUuid.map(p =>
        '<option value="' + esc(p.uuid) + '">' +
        esc(p.zoneName || p.name || p.ip || p.uuid) + '</option>'
      ).join('');
    if (keepNj && haveUuid.some(p => p.uuid === keepNj)) njSel.value = keepNj;
  }
  // The "Add" form's member chips, with the master locked + tagged and
  // the members the user already ticked still ticked.
  renderMemberChips(document.getElementById('ng-members'),
                    keepChips, masterSel.value);

  // Now the table itself. Member editors that are open come back after
  // the rebuild with what the user picked in them (a rebuild used to
  // close them and throw the ticks away); one whose group is gone
  // closes.
  const tbody = document.querySelector('#groups tbody');
  const openEditors = [];
  for (const tr of tbody.querySelectorAll('tr[id^="gedit-"][data-open="1"]')) {
    const sel = tr.querySelector('select[data-gemaster]');
    openEditors.push({ id: tr.id.slice('gedit-'.length), master: sel ? sel.value : '',
                       checked: chipsCheckedSet(tr.querySelector('[data-gemembers]')) });
  }
  tbody.innerHTML = '';
  const sorted = r.groups;
  sorted.forEach((g) => {
    const tr = document.createElement('tr');
    const masterLabel = _playerIndex[g.master] || g.master || '(?)';
    const memberLabels = (g.members || []).map(id => _playerIndex[id] || id);
    const memberHtml = memberLabels.length
      ? memberLabels.map(l => esc(l)).join(', ')
      : '<span class="empty">none</span>';
    tr.innerHTML =
      '<td><input class="num" type="number" min="1" data-gedit="' + esc(g.id) + '" data-field="index" value="' + esc(g.index) + '"></td>' +
      '<td><input data-gedit="' + esc(g.id) + '" data-field="name" value="' + esc(g.name) + '"></td>' +
      '<td>' + esc(masterLabel) + '</td>' +
      '<td class="group-members-display">' + memberHtml + '</td>' +
      '<td>' +
        '<button class="secondary small" data-gedit-open="' + esc(g.id) + '" title="Edit members">Edit</button>' +
        '<button class="danger small" title="Remove" data-del-group="' + esc(g.id) + '" aria-label="Remove">&times;</button>' +
      '</td>';
    tbody.appendChild(tr);
    // Hidden editor row beneath.
    const editTr = document.createElement('tr');
    editTr.id = 'gedit-' + g.id;
    editTr.style.display = 'none';
    editTr.innerHTML = '<td colspan="5" style="background:#f5f5f5;padding:10px"></td>';
    tbody.appendChild(editTr);
  });
  if (!sorted.length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#808080;padding:12px">' +
      'No group presets yet. Scroll down to add one.</td></tr>';
  }
  for (const e of openEditors) {
    const g = sorted.find(x => x.id === e.id);
    if (g) openGroupEditor(g, _playerIndex[e.master] ? e.master : g.master, e.checked);
  }
}

// Open the member editor under a group's row. ``master`` / ``checked``:
// what to show - the saved group, or what the user had picked before a
// refresh rebuilt the table.
function openGroupEditor(g, master, checked) {
  const editTr = document.getElementById('gedit-' + g.id);
  if (!editTr) return;
  const cell = editTr.querySelector('td');
  const playerOpts = Object.entries(_playerIndex)
    .map(([pid, label]) =>
      '<option value="' + esc(pid) + '"' + (pid === master ? ' selected' : '') + '>' +
      esc(label) + '</option>').join('');
  cell.innerHTML =
    '<div class="row"><label class="muted" style="width:60px">Master:</label>' +
      '<select data-gemaster="' + esc(g.id) + '" style="max-width:240px">' + playerOpts + '</select></div>' +
    '<div class="row"><label class="muted" style="width:60px;vertical-align:top">Members:</label>' +
      '<div class="members-pick" data-gemembers="' + esc(g.id) + '"></div></div>' +
    '<div class="row"><button class="small" data-gsave="' + esc(g.id) + '">Save</button>' +
      '<button class="small secondary" data-gcancel="' + esc(g.id) + '">Cancel</button></div>';
  editTr.style.display = '';
  editTr.dataset.open = '1';
  // Render chips through the shared helper so the master is shown
  // tagged + locked. Re-renders on master-select change below.
  renderMemberChips(cell.querySelector('[data-gemembers]'), checked, master);
}

document.addEventListener('click', (ev) => withButton(ev.target, async () => {
  const t = ev.target;
  try {
    if (t.dataset.delGroup) {
      if (!confirm('Remove group preset?')) return;
      await api('DELETE', '/api/groups/' + encodeURIComponent(t.dataset.delGroup));
      refreshGroups();
    }
    if (t.dataset.geditOpen) {
      const editTr = document.getElementById('gedit-' + t.dataset.geditOpen);
      if (!editTr) return;
      if (editTr.style.display !== 'none') {
        editTr.style.display = 'none';
        editTr.dataset.open = '0';
        return;
      }
      const r = (await api('GET', '/api/groups')).groups;
      const g = r.find(x => x.id === t.dataset.geditOpen);
      if (!g) return;
      openGroupEditor(g, g.master, new Set(g.members || []));
    }
    if (t.dataset.gcancel) {
      const editTr = document.getElementById('gedit-' + t.dataset.gcancel);
      if (editTr) { editTr.style.display = 'none'; editTr.dataset.open = '0'; }
    }
    if (t.dataset.gsave) {
      const gid = t.dataset.gsave;
      const editTr = document.getElementById('gedit-' + gid);
      const master = editTr.querySelector('select[data-gemaster]').value;
      const members = [...editTr.querySelectorAll('div[data-gemembers] input:checked:not(:disabled)')].map(i => i.value);
      await api('PATCH', '/api/groups/' + encodeURIComponent(gid), { master, members });
      toast('Group saved');
      editTr.style.display = 'none';
      editTr.dataset.open = '0';
      refreshGroups();
    }
    // Member-chip handling is done via the native <label><input> click
    // (browser toggles the checkbox + fires change) plus a 'change'
    // listener that syncs the .on class — no manual click toggling here,
    // otherwise we'd double-toggle and the chip looks unresponsive.
  } catch (e) { toast(e.message, true); }
}));

// Sync the visual highlight on member chips whenever their hidden
// checkbox changes — runs for clicks on either the label or the input.
// Also re-renders the chip area when the master <select> changes so
// the "(master)" tag follows the dropdown selection.
document.addEventListener('change', (ev) => {
  const t = ev.target;
  if (t.tagName === 'INPUT' && t.type === 'checkbox') {
    const chip = t.closest('.member-chip');
    if (chip) chip.classList.toggle('on', t.checked);
  }
  if (t.id === 'ng-master') {
    // Add-form master changed: re-render the chip area below so the
    // new master gets the locked-tagged style. Preserve any chips the
    // user already ticked.
    const chips = document.getElementById('ng-members');
    renderMemberChips(chips, chipsCheckedSet(chips), t.value);
  }
  if (t.dataset && t.dataset.gemaster) {
    // Inline editor master changed: same re-render for that group's
    // chip area. The selector hangs off the same <tr> as the chips.
    const editTr = t.closest('tr');
    if (editTr) {
      const chips = editTr.querySelector('[data-gemembers]');
      renderMemberChips(chips, chipsCheckedSet(chips), t.value);
    }
  }
});

document.getElementById('ng-add').addEventListener('click', guarded(async () => {
  const name = document.getElementById('ng-name').value.trim();
  const master = document.getElementById('ng-master').value;
  const members = [...document.querySelectorAll('#ng-members input:checked:not(:disabled)')].map(i => i.value);
  if (!name) return toast('Group name required', true);
  if (!master) return toast('Pick a master player', true);
  try {
    await api('POST', '/api/groups', { name, master, members });
    document.getElementById('ng-name').value = '';
    document.getElementById('ng-master').value = '';
    document.querySelectorAll('#ng-members input').forEach(i => {
      i.checked = false; i.closest('.member-chip').classList.remove('on');
    });
    toast('Group preset added');
    refreshGroups();
  } catch (e) { toast(e.message, true); }
}));

// Sync group-name inline edits like presets do.
document.addEventListener('change', async (ev) => {
  const t = ev.target;
  if (t.dataset && t.dataset.gedit && t.dataset.field) {
    let ok = false;
    try { await save('PATCH', '/api/groups/' + encodeURIComponent(t.dataset.gedit),
                     { [t.dataset.field]: t.value }); toast('Saved'); ok = true; }
    catch (e) { toast(e.message, true); }
    // Re-sort after a renumber; put the saved value back after an error.
    if (t.dataset.field === 'index' || !ok) refreshWhenIdle('#groups', refreshGroups);
  }
});

// Saves still on their way: a re-sort waits for them, or it could show
// the old value of a field that was changed a moment ago.
const _saving = new Set();
function save(method, path, body) {
  const p = api(method, path, body);
  _saving.add(p);
  const done = () => _saving.delete(p);
  p.then(done, done);
  return p;
}
// Re-sort a table after a renumber - but not while the user is typing
// in another of its rows (the rebuild threw away what they typed, and
// only half of it was saved): wait until the focus leaves the table.
function refreshWhenIdle(sel, fn) {
  const table = document.querySelector(sel);
  const run = async () => {
    await Promise.allSettled(Array.from(_saving));
    try { await fn(); } catch (e) { toast(e.message, true); }
  };
  const a = document.activeElement;
  if (!table || !a || !table.contains(a) || !/^(INPUT|SELECT)$/.test(a.tagName)) return run();
  if (table.dataset.resortPending === '1') return;
  table.dataset.resortPending = '1';
  table.addEventListener('focusout', function h(ev) {
    if (ev.relatedTarget && table.contains(ev.relatedTarget)) return;
    table.removeEventListener('focusout', h);
    table.dataset.resortPending = '0';
    setTimeout(run, 0);    // after the change event of the field left
  });
}

async function refreshAll() {
  try { await refreshPlayers(); await refreshStations(); await refreshGroups();
        await refreshSounds(); await refreshPlayerDefaults();
        await refreshCloud(); await refreshRemote(); await refreshDiag(); }
  catch (e) { toast(e.message, true); }
}
document.addEventListener('change', async (ev) => {
  const t = ev.target;
  if (t.dataset.edit) {
    try { await save('PATCH', '/api/players/' + encodeURIComponent(t.dataset.edit),
                     { [t.dataset.field]: t.value }); toast('Saved'); }
    catch (e) { toast(e.message, true); }
  }
  if (t.dataset.sedit) {
    let ok = false;
    try { await save('PATCH', '/api/stations/' + encodeURIComponent(t.dataset.sedit),
                     { [t.dataset.field]: t.value }); toast('Saved'); ok = true; }
    catch (e) { toast(e.message, true); }
    // Re-sort after a renumber; put the saved value back after an error.
    if (t.dataset.field === 'index' || !ok) refreshWhenIdle('#stations', refreshStations);
  }
  if (t.dataset.sndEdit) {
    let ok = false;
    try { await save('PATCH', '/api/sounds/' + encodeURIComponent(t.dataset.sndEdit),
                     { [t.dataset.field]: t.value }); toast('Saved'); ok = true; }
    catch (e) { toast(e.message, true); }
    if (t.dataset.field === 'index' || !ok) refreshWhenIdle('#sounds', refreshSounds);
  }
  // Per-player preset inline edit: name OR uri changed on an already-
  // configured slot. Re-PUT the whole record (name + uri are both
  // required server-side) so a partial edit doesn't drop the other
  // field.
  if (t.dataset.ppEdit && t.dataset.slot) {
    const pid = t.dataset.ppEdit;
    const slot = t.dataset.slot;
    const row = t.closest('tr');
    const name = (row.querySelector('input[data-field="name"]').value || '').trim();
    const uri = (row.querySelector('input[data-field="uri"]').value || '').trim();
    if (!name || !uri) {
      // Clearing a slot is the x button; an empty name or URI would only
      // come back on the next refresh without a word.
      toast(!name ? 'Name required (use x to clear the slot)' : 'URI required (use x to clear the slot)', true);
      return;
    }
    try {
      await save('PUT', '/api/players/' + encodeURIComponent(pid) +
                       '/presets/' + encodeURIComponent(slot),
                { name, uri });
      toast('Saved');
    } catch (e) { toast(e.message, true); }
  }
});
document.addEventListener('click', (ev) => withButton(ev.target, async () => {
  const t = ev.target;
  try {
    if (t.dataset.delPlayer) {
      if (!confirm('Remove player? Scans will not add it again; to bring it back, add it by IP. ' +
                   'Group presets it is master of get a new master, or are removed when no member is left.')) return;
      await api('DELETE', '/api/players/' + encodeURIComponent(t.dataset.delPlayer));
      refreshAll();
    }
    if (t.dataset.delStation) {
      // Its music-service metadata cannot be typed back in by hand.
      if (!confirm('Remove preset? KNX addresses that start it by number or name stop working.')) return;
      await api('DELETE', '/api/stations/' + encodeURIComponent(t.dataset.delStation));
      refreshAll();
    }
    if (t.dataset.delSound) {
      const d = _alarmDefaults || {}, id = t.dataset.delSound;
      const warn = d.alarmSoundId === id ? 'This is the alarm sound. Remove it? The alarm then only stops and mutes the speakers.'
                 : d.drillSoundId === id ? 'This is the drill sound. Remove it? A drill then plays the alarm sound.'
                 : d.testSoundId === id ? 'This is the test sound. Remove it? A test then only stops and mutes the speakers.'
                 : 'Remove sound?';
      if (!confirm(warn)) return;
      await api('DELETE', '/api/sounds/' + encodeURIComponent(t.dataset.delSound));
      refreshAll();
    }
    // Per-player preset: add a new slot from the inline empty-row inputs.
    if (t.dataset.ppAdd && t.dataset.slot) {
      const pid = t.dataset.ppAdd;
      const slot = t.dataset.slot;
      const row = t.closest('tr');
      const name = (row.querySelector('input[data-field="name"]').value || '').trim();
      const uri = (row.querySelector('input[data-field="uri"]').value || '').trim();
      if (!name) return toast('preset name required', true);
      if (!uri) return toast('preset URI required', true);
      await api('PUT', '/api/players/' + encodeURIComponent(pid) +
                       '/presets/' + encodeURIComponent(slot),
                { name, uri });
      toast('Slot ' + slot + ' saved');
      refreshPlayers();
    }
    // Per-player preset: clear a configured slot.
    if (t.dataset.ppDel && t.dataset.slot) {
      const pid = t.dataset.ppDel;
      const slot = t.dataset.slot;
      if (!confirm('Clear preset slot ' + slot + '?')) return;
      await api('DELETE', '/api/players/' + encodeURIComponent(pid) +
                          '/presets/' + encodeURIComponent(slot));
      refreshPlayers();
    }
    if (t.dataset.host !== undefined) {
      // Copy the UUID into the clipboard. navigator.clipboard.writeText
      // requires a Secure Context (HTTPS / localhost) — the Admin runs
      // on plain HTTP over the LAN, so the modern API would reject.
      // The legacy execCommand('copy') path doesn't have that
      // restriction and works in every browser back to IE10.
      const v = t.dataset.host || '';
      if (!v) return toast('No identifier available', true);
      if (await copyToClipboard(v)) {
        toast('Copied: ' + v);
      } else {
        // Last resort if even the legacy path was blocked (e.g. by an
        // extension): show a prompt the user can copy from manually.
        prompt('Copy this value into the Sonos Player Host input:', v);
      }
    }
    if (t.dataset.favs) {
      await toggleFavorites(t.dataset.favs, t);
    }
    if (t.dataset.addFavStation) {
      // Encoded payload {title, uri, metadata} (base64-JSON, URI-safe).
      const payload = JSON.parse(decodeURIComponent(escape(atob(t.dataset.addFavStation))));
      await api('POST', '/api/stations', payload);
      toast('Added to global: ' + payload.name);
      refreshStations();
    }
    if (t.dataset.addFavPlayer) {
      // Add a favorite as a per-player preset on this card's player.
      // Slot 0 asks the server to pick the first free slot atomically
      // (two quick clicks can't both land on the same slot). A full
      // player comes back as a clear error.
      const pid = t.dataset.pid;
      const payload = JSON.parse(decodeURIComponent(escape(atob(t.dataset.addFavPlayer))));
      const res = await api('PUT', '/api/players/' + encodeURIComponent(pid) +
                                   '/presets/0', payload);
      toast('Added to slot ' + res.slot + ': ' + payload.name);
      refreshPlayers();
    }
  } catch (e) { toast(e.message, true); }
}));

async function toggleFavorites(pid, btn) {
  const container = document.getElementById('favs-' + pid);
  if (!container) return;
  if (container.dataset.open === '1') {
    container.innerHTML = '';
    container.dataset.open = '0';
    btn.textContent = 'Favorites';
    return;
  }
  btn.textContent = 'Loading...';
  // Fetch Sonos Favorites (FV:2) AND Sonos Playlists (SQ:) in parallel.
  // Favorites carries cloud-bound items the user explicitly saved;
  // Playlists carries the Sonos queues a user saved (which include
  // Spotify / Apple Music playlists that aren't favorited but are
  // queued).
  let favs, pls;
  try {
    [favs, pls] = await Promise.all([
      api('GET', '/api/players/' + encodeURIComponent(pid) + '/favorites'),
      api('GET', '/api/players/' + encodeURIComponent(pid) + '/playlists').catch(() => ({playlists: []})),
    ]);
  } catch (e) { btn.textContent = 'Favorites'; toast(e.message, true); return; }
  btn.textContent = 'Hide';
  container.dataset.open = '1';

  // /api/players/<id>/favorites returns AI: sources (Line-In,
  // Bluetooth, TV, ...) intermixed with FV:2 favorites. Split them so
  // the UI shows three groups: Player sources first, then favorites,
  // then saved playlists.
  const _sources = [], _favs = [];
  for (const f of (favs.favorites || [])) {
    (f.type === 'source' ? _sources : _favs).push(f);
  }
  const all = [
    ..._sources.map(f => ({...f, group: 'Player sources'})),
    ..._favs.map(f => ({...f, group: 'Sonos Favorites'})),
    ...(pls.playlists || []).map(f => ({...f, group: 'Sonos Playlists'})),
  ];

  if (!all.length) {
    container.innerHTML = '<div class="favs-empty">' +
      'Nothing here yet. In the Sonos app: long-press a station, playlist, or ' +
      'album and choose "Add to Sonos Favourites" to make it appear here.' +
      '</div>';
    return;
  }

  // Group rendering: each source becomes its own header + rows.
  let html = '';
  const byGroup = {};
  for (const item of all) (byGroup[item.group] = byGroup[item.group] || []).push(item);
  for (const groupName of Object.keys(byGroup)) {
    const list = byGroup[groupName];
    html += '<div class="favs-head">' + esc(groupName) +
            ' <span class="muted">(' + list.length + ')</span></div>';
    for (const f of list) {
      // Encode the whole record so the Add click handler can POST it back
      // unchanged (preserving the music-service metadata verbatim).
      const payload = btoa(unescape(encodeURIComponent(JSON.stringify({
        name: f.title, uri: f.uri, metadata: f.metadata, type: f.type || ''
      }))));
      // Two add buttons per favorite: one drops the item into the global
      // library (shared across every player, indices 11+), the other
      // assigns it to the next free slot on THIS player (indices 1..10,
      // local to this card). pid is encoded on the second button so the
      // handler knows which player to write to.
      html += '<div class="fav-row">' +
                '<span class="fav-type">' + esc(f.type || 'other') + '</span>' +
                '<span class="fav-title">' + esc(f.title) + '</span>' +
                '<span class="fav-actions">' +
                  '<button class="small" data-add-fav-station="' + payload + '" title="Add to the global preset library (shared by every player)">Add as global</button>' +
                  '<button class="small secondary" data-add-fav-player="' + payload + '" data-pid="' + esc(pid) + '" title="Add to the next free per-player slot on this player">Add as player</button>' +
                '</span>' +
              '</div>';
    }
  }
  container.innerHTML = html;
}
document.getElementById('np-add').addEventListener('click', guarded(async () => {
  const name = document.getElementById('np-name').value.trim();
  const ip = document.getElementById('np-ip').value.trim();
  const mac = document.getElementById('np-mac').value.trim();
  if (!ip && !mac) return toast('Provide IP or MAC', true);
  try {
    await api('POST', '/api/players', { name, ip, mac });
    document.getElementById('np-name').value = '';
    document.getElementById('np-ip').value = '';
    document.getElementById('np-mac').value = '';
    refreshAll();
  } catch (e) { toast(e.message, true); }
}));
document.getElementById('np-scan').addEventListener('click', guarded(async () => {
  try { const r = await api('POST', '/api/players/discover'); toast('Found ' + r.discovered + ' players'); refreshAll(); }
  catch (e) { toast(e.message, true); }
}));
document.getElementById('ns-add').addEventListener('click', guarded(async () => {
  const name = document.getElementById('ns-name').value.trim();
  const uri = document.getElementById('ns-uri').value.trim();
  if (!name || !uri) return toast('name and URI required', true);
  try {
    await api('POST', '/api/stations', { name, uri });
    document.getElementById('ns-name').value = '';
    document.getElementById('ns-uri').value = '';
    refreshAll();
  } catch (e) { toast(e.message, true); }
}));
document.getElementById('nj-add').addEventListener('click', guarded(async () => {
  const name = document.getElementById('nj-name').value.trim();
  const sel = document.getElementById('nj-master');
  const masterUuid = sel.value;
  if (!name) return toast('preset name required', true);
  if (!masterUuid) return toast('pick a master speaker', true);
  // The URI scheme that joins a master is bare x-rincon: (colon), not
  // x-rincon-stream / x-rincon-cpcontainer / etc. The Player module
  // detects this scheme and skips the Play step — slaves auto-inherit
  // the master's transport state.
  try {
    await api('POST', '/api/stations', {
      name,
      uri: 'x-rincon:' + masterUuid,
      type: 'join',
    });
    document.getElementById('nj-name').value = '';
    refreshAll();
  } catch (e) { toast(e.message, true); }
}));
// Read a File as base64 in a single non-blocking step. FileReader is
// the only cross-browser way to get bytes out of a <input type="file">.
let _soundMaxBytes = 0;
function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onerror = () => reject(new Error('file read failed'));
    r.onload = () => {
      const s = r.result || '';
      // FileReader.readAsDataURL gives us "data:audio/wav;base64,XYZ"
      const i = s.indexOf(',');
      resolve(i >= 0 ? s.slice(i + 1) : s);
    };
    r.readAsDataURL(file);
  });
}
// "Upload again" on a row whose file was lost: that sound, same number.
document.addEventListener('change', async (ev) => {
  const inp = ev.target;
  if (!inp || !inp.dataset || !inp.dataset.restoreSound) return;
  const file = inp.files && inp.files[0];
  if (!file) return;
  if (_soundMaxBytes && file.size > _soundMaxBytes) {
    inp.value = '';
    return toast('file is ' + fmtSize(file.size) + ', the limit is ' + fmtSize(_soundMaxBytes), true);
  }
  const stateEl = document.getElementById('snd-state');
  stateEl.textContent = 'Uploading ' + fmtSize(file.size) + '...';
  try {
    const data_b64 = await fileToBase64(file);
    await api('POST', '/api/sounds', {name: inp.dataset.restoreName, filename: file.name,
                                      mime: file.type || '', data_b64, restoreId: inp.dataset.restoreSound});
    stateEl.textContent = 'Restored';
    setTimeout(() => { stateEl.textContent = ''; }, 2000);
    refreshSounds();
  } catch (e) { stateEl.textContent = ''; inp.value = ''; toast(e.message, true); }
});
document.getElementById('snd-upload').addEventListener('click', guarded(async () => {
  const name = document.getElementById('snd-name').value.trim();
  const fileInput = document.getElementById('snd-file');
  const file = fileInput.files && fileInput.files[0];
  if (!name) return toast('name required', true);
  if (!file)  return toast('pick a file', true);
  if (_soundMaxBytes && file.size > _soundMaxBytes)
    return toast('file is ' + fmtSize(file.size) + ', the limit is ' + fmtSize(_soundMaxBytes), true);
  const stateEl = document.getElementById('snd-state');
  stateEl.textContent = 'Uploading ' + fmtSize(file.size) + '...';
  try {
    const data_b64 = await fileToBase64(file);
    await api('POST', '/api/sounds', {
      name, filename: file.name, mime: file.type || '', data_b64,
    });
    document.getElementById('snd-name').value = '';
    fileInput.value = '';
    stateEl.textContent = 'Uploaded';
    setTimeout(() => { stateEl.textContent = ''; }, 2000);
    refreshSounds();
  } catch (e) { stateEl.textContent = ''; toast(e.message, true); }
}));
document.getElementById('pd-save').addEventListener('click', guarded(async () => {
  const body = {
    pollInterval: parseInt(document.getElementById('pd-poll').value, 10) || 0,
    subTimeout:   parseInt(document.getElementById('pd-sub').value,  10) || 0,
    httpTimeout:  parseInt(document.getElementById('pd-http').value, 10) || 0,
    callbackBase: document.getElementById('pd-cb').value.trim(),
    marqueeMaxLength: parseInt(document.getElementById('pd-marq').value, 10) || 0,
  };
  try {
    await api('PUT', '/api/player-defaults', body);
    clearDirty('pd-');
    document.getElementById('pd-state').textContent = 'Saved';
    setTimeout(() => { document.getElementById('pd-state').textContent = ''; }, 2000);
    refreshPlayerDefaults();
  } catch (e) { toast(e.message, true); }
}));
document.getElementById('al-save').addEventListener('click', guarded(async () => {
  const body = {
    alarmSoundId: document.getElementById('al-sound').value,
    drillSoundId: document.getElementById('al-drill').value,
    testSoundId:  document.getElementById('al-test').value,
    alarmVolume:  parseInt(document.getElementById('al-vol').value, 10) || 0,
    alarmAfter:   document.getElementById('al-after').value,
  };
  try {
    await api('PUT', '/api/player-defaults', body);
    clearDirty('al-');
    await refreshPlayerDefaults();
    document.getElementById('al-state').textContent = 'Saved';
    setTimeout(renderAlarm, 2000);
  } catch (e) { toast(e.message, true); }
}));
document.getElementById('c-save').addEventListener('click', guarded(async () => {
  const body = {
    clientId: document.getElementById('c-id').value.trim(),
    redirectBase: document.getElementById('c-redirect').value.trim(),
  };
  const sec = document.getElementById('c-secret').value.trim();
  if (sec && sec !== '(set)') body.clientSecret = sec;
  try { await api('PUT', '/api/cloud', body); clearDirty('c-'); toast('Saved'); refreshAll(); }
  catch (e) { toast(e.message, true); }
}));
document.getElementById('c-authorize').addEventListener('click', () => {
  // Leaving the page with unsaved settings authorized with the old ones,
  // and without a Client ID the user landed on a bare JSON error.
  if (Array.from(_dirty).some(id => id.startsWith('c-')))
    return toast('Save the cloud settings first', true);
  if (!document.getElementById('c-id').value.trim())
    return toast('Fill in and save the Client ID first', true);
  location.href = BASE + '/oauth/start';
});

// The periodic refresh rebuilds the tables, which would throw away what
// the user is typing or has opened (a player's presets, favorites, the
// add-group form). Skip a round while they are busy; the next one runs.
function userBusy() {
  const a = document.activeElement;
  if (a && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName)) return true;
  return !!document.querySelector('details[open], [data-open="1"]');
}
refreshAll();
let _lastRefresh = Date.now();
setInterval(() => {
  if (document.hidden) return;
  const a = document.activeElement;
  const typing = a && /^(INPUT|TEXTAREA)$/.test(a.tagName);
  // An open panel pauses refreshing for at most 5 minutes.
  if (typing || (userBusy() && Date.now() - _lastRefresh < 300000)) return;
  _lastRefresh = Date.now();
  refreshAll();
}, 15000);
</script>
</body>
</html>
"""


def _icon_svg():
    """A small Gira-grey speaker icon used in the tile fragment. Inline SVG
    so the integrator doesn't have to copy a separate image file into the
    HomeServer's /main-site/ tree."""
    return '<?xml version="1.0" encoding="UTF-8"?>' + _SPEAKER_SVG


# Inline, not an <img>: no extra request, and nothing to resolve under
# /sonos/ or behind the remote login.
INDEX_HTML = INDEX_HTML.replace("@@WORDMARK@@", _WORDMARK_HTML, 1)


_SMALL_PAGE_CSS = (
    "body{margin:0;background:#e6e6e6;color:#202020;"
    "font-family:'Univers Next W1G','Verdana','Helvetica','Arial',sans-serif;font-size:14px}"
    ".box{max-width:420px;margin:60px auto;background:#fff;padding:30px}"
    "h1{margin:0;font-weight:normal;font-size:28px;line-height:1.1}"
    ".hd{display:flex;align-items:center;margin:0 0 20px}"
    ".hd .brand{flex:0 0 auto;margin-right:14px;color:#000;"
    "font:700 21px/1.2 Arial,Helvetica,sans-serif;letter-spacing:.08em;white-space:nowrap}"
    ".vh{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;"
    "clip:rect(0 0 0 0);white-space:nowrap;border:0}"
    "input{width:100%;box-sizing:border-box;padding:8px;font-size:14px;"
    "border:1px solid #c0c0c0;margin-bottom:12px}"
    "button{background:#BACE00;color:#fff;border:0;padding:9px 18px;font-size:14px;cursor:pointer}"
    ".err{color:#c00000;min-height:20px;margin-top:10px}"
    ".muted{color:#808080;font-size:12px}"
)


def _small_heading(title, hidden_prefix=""):
    """The <h1> of the login and status pages, after the SONOS wordmark.
    hidden_prefix is read by screen readers only (the wordmark is not)."""
    prefix = ""
    if hidden_prefix:
        prefix = '<span class="vh">' + _html.escape(hidden_prefix) + "</span>"
    return ('<div class="hd">' + _WORDMARK_HTML
            + "<h1>" + prefix + _html.escape(title) + "</h1></div>")


def _login_page():
    """Login form for requests that arrive through the HomeServer's
    HTTPS forwarding. Posts JSON (the API's CSRF rule) to <base>/login,
    where <base> is derived from the page's own URL so it works with
    or without the HS stripping the base path."""
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Sonos Admin login</title><style>" + _SMALL_PAGE_CSS + "</style></head>"
        "<body><div class=\"box\">" + _small_heading("Admin", "Sonos ") +
        "<form id=\"f\"><input id=\"pw\" type=\"password\" placeholder=\"Password\" "
        "autocomplete=\"current-password\" autofocus>"
        "<button type=\"submit\">Log in</button><div class=\"err\" id=\"e\"></div></form>"
        "<p class=\"muted\">Remote access through the HomeServer. The password is set "
        "in the Sonos Admin on the local network (section Remote access).</p></div>"
        "<script>"
        "const BASE=(p=>/^(\\/[\\w.~-]+)*$/.test(p)?p:'')"
        "(location.pathname.replace(/\\/(index\\.html|login)?$/,''));"
        "document.getElementById('f').addEventListener('submit',async ev=>{"
        "ev.preventDefault();const e=document.getElementById('e');e.textContent='';"
        "try{const r=await fetch(BASE+'/login',{method:'POST',"
        "headers:{'Content-Type':'application/json'},credentials:'same-origin',"
        "body:JSON.stringify({password:document.getElementById('pw').value})});"
        "const d=await r.json().catch(()=>({}));"
        "if(r.ok){location.href=BASE+'/';}else{e.textContent=d.message||('HTTP '+r.status);}"
        "}catch(x){e.textContent=String(x);}});"
        "</script></body></html>"
    )


def _remote_locked_page():
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Sonos Admin</title><style>" + _SMALL_PAGE_CSS + "</style></head>"
        "<body><div class=\"box\">" + _small_heading("Admin", "Sonos ") +
        "<p>Remote access through the HomeServer is reachable, but no password "
        "has been set yet, so it stays locked.</p>"
        "<p>Open the Sonos Admin on the local network "
        "(<code>http://&lt;homeserver-ip&gt;:8080/</code>), section "
        "<b>Remote access</b>, and set a password.</p></div></body></html>"
    )


def _small_page(title, message):
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Sonos Admin</title><style>" + _SMALL_PAGE_CSS + "</style></head>"
        "<body><div class=\"box\">" + _small_heading(title) + "<p>"
        + _html.escape(message) + "</p></div></body></html>"
    )


def _tile_fragment(base_url):
    """Return an HTML <a class="box"> tile for your own pages, with the
    same structure as the HS start page's tiles so Gira styling applies.
    The link keeps its trailing slash: the HS forwards /sonos/ only and
    answers /sonos itself with 404."""
    # Escaped: the address comes from the request's Host header.
    url = _html.escape(base_url.rstrip("/") + "/", quote=True)
    return (
        '<a id="config_sonos_admin" class="box" href="{url}" target="_blank">\n'
        '  <img class="box_img" src="{url}icon.svg" />\n'
        '  <div class="title">Sonos Admin</div>\n'
        '  <div class="descr">Manage Sonos players, presets, and Cloud authorization.</div>\n'
        '  <div class="url">{url}</div>\n'
        '  <div class="link">&gt; call-up</div>\n'
        '</a>\n'
    ).format(url=url)


def _tile_page(base_url):
    """A complete, standalone Gira-styled page that consists of a single tile
    pointing at the Admin URL. Useful for iframe-embedding in the HomeServer
    visualisation or as a quick visual check that the styling works."""
    url = base_url.rstrip("/")
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<title>Sonos Admin tile</title>"
        "<style>"
        "html{overflow-y:scroll}"
        "body{margin:0;background:#e6e6e6;color:#202020;"
        "font-family:'Univers Next W1G','Verdana','Helvetica','Arial',sans-serif;font-size:12px}"
        ".container{width:939px;margin:0 auto}"
        "@media (max-width:1023px){.container{width:auto}}"
        ".content{background:white}"
        ".header{margin:0 30px;border-bottom:1px solid #c0c0c0;padding:37px 0;margin-bottom:30px}"
        ".header h1{margin:0;font-weight:normal;font-size:39px}"
        ".block{padding:0 30px 30px}"
        ".box_list{position:relative;display:flex;margin-bottom:30px;"
        "border-top:1px solid #c0c0c0;border-bottom:1px solid #c0c0c0;width:auto}"
        ".box{display:flex;width:293px;height:277px;position:relative;font-size:14px;"
        "text-align:left;cursor:pointer;border-right:1px solid #c0c0c0;overflow:hidden;"
        "color:#000;text-decoration:none}"
        ".box:hover{background:#f0f0f0}"
        ".box_img{position:absolute;left:10px;top:10px;width:24px;height:44px}"
        ".box .title{position:absolute;left:10px;top:69px;width:180px;height:21px;"
        "font-weight:400;color:#000}"
        ".box .descr{position:absolute;left:10px;top:118px;width:calc(100% - 20px);"
        "height:66px;font-size:12px;color:#ADABB1}"
        ".box .url{position:absolute;left:10px;top:178px;width:265px;font-size:12px;"
        "color:#ADABB1;overflow:hidden}"
        ".box .link{position:absolute;left:10px;top:246px;font-size:12px;color:#969696}"
        "</style></head><body>"
        "<div class=\"container\"><div class=\"content\">"
        "<div class=\"header\"><h1>Sonos</h1></div>"
        "<div class=\"block\"><div class=\"box_list\">"
        + _tile_fragment(url) +
        "</div></div></div></div></body></html>"
    )


def _int_input(value, default):
    """A number input as int; ``default`` for 0, a non-number, NaN or
    infinity. int() of a NaN / infinity telegram (DPT 14) raised in
    on_calc - and in on_init it would have stopped the Admin."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f) or int(f) == 0:
        return default
    return int(f)


class _BoundedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on concurrent handler threads.
    Each slow request (favorites browse against a hung speaker, a
    client that trickles its body) holds a thread for up to the socket
    timeout; without a cap a burst of them — a port scanner, a stuck
    tab hammering the API — would spawn threads until the HomeServer
    runs out of memory. Above the cap the accept loop waits briefly,
    then drops the connection."""
    daemon_threads = True
    # A school bell to every speaker: each speaker fetches the clip from
    # /sounds/ itself, 100+ at the same moment. Enough handlers to serve
    # them side by side, a backlog for the rest (default 5 dropped
    # most), and a longer wait for a free handler before giving up.
    MAX_HANDLERS = 64
    request_queue_size = 128
    SLOT_WAIT_S = 10.0
    # One address may hold this many handlers at once. Without it a
    # single device sending a byte every 29 s on 64 connections (each
    # read has a 30 s timeout) kept every handler busy for as long as
    # it liked: no admin page, and no school-bell clip for the
    # speakers. A browser uses 6, a speaker 1-2. Requests forwarded by
    # the HomeServer all come from its own address and are not counted.
    PER_IP_MAX = 16

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(self.MAX_HANDLERS)
        self._per_ip = {}
        self._per_ip_lock = threading.Lock()
        self.dropped = 0
        self.dropped_per_ip = 0
        super().__init__(*a, **kw)

    def _ip_key(self, client_address):
        ip = (client_address[0] if client_address else "") or ""
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        if ip.startswith("127.") or ip == "::1":
            return None
        admin = getattr(self, "admin", None)
        if ip and ip == getattr(admin, "_lan_ip", None):
            return None
        return ip

    def _take_ip(self, key):
        if key is None:
            return True
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0)
            if n >= self.PER_IP_MAX:
                return False
            self._per_ip[key] = n + 1
            return True

    def _give_ip(self, key):
        if key is None:
            return
        with self._per_ip_lock:
            n = self._per_ip.get(key, 0) - 1
            if n > 0:
                self._per_ip[key] = n
            else:
                self._per_ip.pop(key, None)

    def process_request(self, request, client_address):
        key = self._ip_key(client_address)
        if not self._take_ip(key):
            self.dropped_per_ip += 1
            self.shutdown_request(request)
            return
        if not self._slots.acquire(timeout=self.SLOT_WAIT_S):
            self._give_ip(key)
            self.dropped += 1
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            self._give_ip(key)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
            self._give_ip(self._ip_key(client_address))

    def handle_error(self, request, client_address):
        # The default prints a traceback to stderr for every client that
        # hangs up (speakers abort fetches all the time). Only log the
        # unexpected ones, once, through the module logger.
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, socket.timeout)):
            return
        try:
            admin = getattr(self, "admin", None)
            if admin is not None:
                admin.logger.warning("Admin HTTP handler error: %r", exc)
        except Exception:
            pass


# The admin page and the login form may not be shown inside another
# site's frame: on the LAN the page has no login, so a web page could
# lay it invisibly over its own buttons and have them click "Remove".
# The tile pages stay embeddable (that is what they are for).
_NO_FRAMING = [("X-Frame-Options", "SAMEORIGIN"),
               ("Content-Security-Policy", "frame-ancestors 'self'")]


def _request_path(target):
    """Path of an HTTP request target, without query or fragment.

    Not urlparse(): it reads "//evil.example/" as host evil.example
    with path "/", so http://<hs>:8080//evil.example/ served the admin
    page - whose script derives its API address from the URL path and
    then sent every request, typed passwords included, to evil.example.
    Absolute-form targets (http://host/path, from proxies) still work."""
    t = target or "/"
    if t.startswith("/"):
        return t.split("#", 1)[0].split("?", 1)[0] or "/"
    if re.match(r"^https?://", t, re.IGNORECASE):
        return urllib.parse.urlparse(t).path or "/"
    return t        # "*" or garbage: matches no route


def _is_tile_probe(raw_path, base):
    """HEAD from the HS start page: /sonos/ (prefix kept by the HS) or
    / (prefix stripped)."""
    p = raw_path or "/"
    if p in ("/", ""):
        return True
    base = (base or "").strip("/")
    return bool(base) and p in ("/" + base, "/" + base + "/")


def _admin_ui_location(host_header):
    """Where the HS start page's tile should land, for a request that
    arrived on the tile port; None when the host name is not acceptable.

    https://<host>/<base path>/ (the HS forwarding, same address and
    certificate as the start page) when that path is usable: base path
    set, a password set (else it only shows the "locked" page) and the
    admin listening on the port the HS forwards to. Otherwise the LAN
    page http://<host>:<admin port>/."""
    if not host_allowed(host_header):
        return None
    name = _host_name(host_header)
    if not re.match(r"^[a-z0-9._:-]*$", name):
        return None     # not a host name: never put it in a Location
    inst = _admin_instance_ref.get("instance")
    port = getattr(inst, "listener_port", 0) or ADMIN_PORT_DEFAULT
    if ":" in name:                      # IPv6 literal
        name = "[" + name + "]"
    base = (getattr(inst, "web_base_path", "") or "").strip("/")
    if (base and remote_password_set()
            and getattr(inst, "web_dest_port", 0) == port):
        return "https://{}/{}/".format(name, base)
    return "http://{}:{}/".format(name, port)


class _TileRedirectHandler(BaseHTTPRequestHandler):
    """Port 18080: sends the HS start page's Sonos tile to the admin."""
    timeout = 10
    server_version = "SonosAdmin/1.0"

    def _redirect(self, with_body):
        loc = _admin_ui_location(self.headers.get("Host"))
        if loc is None:
            body = b"Unknown host name - open the admin by IP address."
            self.send_response(421)
        else:
            body = ('<!doctype html><a href="{0}">{0}</a>'.format(
                _html.escape(loc, quote=True))).encode("utf-8")
            self.send_response(302)
            self.send_header("Location", loc)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._redirect(True)

    def do_HEAD(self):  # noqa: N802
        self._redirect(False)

    def log_message(self, format, *args):
        return


_tile_holder = {"server": None, "thread": None}


class _AdminHandler(BaseHTTPRequestHandler):
    """Routes HTTP requests for the admin UI."""

    # Socket timeout per connection. The stdlib default (None) lets a
    # client that disappears mid-request (sleeping phone, dropped Wi-Fi,
    # port scanner) hold a handler thread forever; over months those
    # pile up. 30 s is far above any real request on the LAN.
    timeout = 30

    server_version = "SonosAdmin/1.0"

    # Requests through the HS forwarding that need no login.
    _PUBLIC_REMOTE = ("/login", "/logout", "/icon.svg")
    # First path segments of our own routes; a base path equal to one
    # of them is never stripped (it would shadow a real route).
    _RESERVED_SEGMENTS = ("api", "sounds", "oauth", "login", "logout",
                          "tile.html", "tile.fragment", "icon.svg", "index.html")
    _remote = False

    def _accepts_gzip(self):
        enc = (self.headers.get("Accept-Encoding") or "").lower()
        for part in enc.split(","):
            bits = part.strip().split(";")
            if bits[0].strip() in ("gzip", "x-gzip"):
                q = [b.strip()[2:] for b in bits[1:] if b.strip().startswith("q=")]
                try:
                    return not q or float(q[0]) > 0
                except ValueError:
                    return True
        return False

    def _send(self, status, body, ctype="application/json; charset=utf-8",
              headers=None, cache="no-store", gz=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        compressible = (len(body) >= _GZIP_MIN_BYTES and status == 200
                        and (ctype.startswith("text/")
                             or ctype.startswith("application/json")))
        encoded = False
        if (compressible and not getattr(self, "_remote", False)
                and self._accepts_gzip()):
            # Direct (LAN) connections only: whether the HS forwarding
            # passes Content-Encoding through unchanged is unverified, and
            # a dropped header would show the page as garbage. The CPU
            # cost is ~1 ms for the largest page.
            body = gz if gz is not None else _gzip_bytes(body)
            encoded = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        for k, v in (headers or ()):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_index(self):
        raw, gz, etag = _index_payload()
        inm = self.headers.get("If-None-Match") or ""
        if etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*":
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        # no-cache (not no-store): the browser keeps the page and
        # revalidates it each time, so a reload costs one tiny 304.
        return self._send(200, raw, "text/html; charset=utf-8",
                          headers=[("ETag", etag)] + _NO_FRAMING, cache="no-cache", gz=gz)

    # --- Remote-access gate -----------------------------------------------
    def _prepare(self):
        """Work out the path to route on and apply the remote-access
        gate. Returns the path, or None when a response (login page,
        401, 403) has already been sent.

        Whether the HomeServer strips /<base_path> before forwarding
        is not documented, so both forms are accepted."""
        admin = self.server.admin
        raw = _request_path(self.path)
        if raw.startswith("//") or not raw.startswith("/"):
            # See _request_path: never serve the page under such a path.
            self._err(404, "NOT_FOUND", "no such route")
            return None
        path = raw
        base = getattr(admin, "web_base_path", "") or ""
        prefix_seen = False
        if base and base.split("/")[0] not in self._RESERVED_SEGMENTS:
            prefix = "/" + base
            if raw == prefix or raw.startswith(prefix + "/"):
                path = raw[len(prefix):] or "/"
                prefix_seen = True
        client_ip = self.client_address[0] if self.client_address else ""
        self._prefix_seen = prefix_seen
        self._remote = admin.is_forwarded(client_ip, self.headers, prefix_seen)
        if not self._remote:
            host = self.headers.get("Host")
            if host_allowed(host):
                return path
            name = _host_name(host)[:100]
            _blocked_host["host"] = name
            _blocked_host["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            msg = ("This admin page does not answer to the host name '{}'. "
                   "Open it by IP address (http://<homeserver-ip>:{}/) and add the "
                   "name under 'Remote access' - 'Extra host names'."
                   ).format(name, getattr(admin, "listener_port", "") or "")
            if self.command == "GET" and not path.startswith("/api/"):
                self._send(421, _small_page("Unknown host name", msg),
                           "text/html; charset=utf-8")
            else:
                self._err(421, "HOST_NOT_ALLOWED", msg)
            return None
        admin.note_remote_request(self.command, raw, client_ip, self.headers)
        if path in self._PUBLIC_REMOTE:
            return path
        if path == "/oauth/callback":
            # The return from Sonos is a cross-site navigation, so the
            # SameSite=Strict session cookie is not sent; the single-use
            # state from /oauth/start (which needed a session) proves
            # this is the flow the user started.
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if oauth_state_valid((q.get("state") or [""])[0]):
                return path
        wants_html = self.command == "GET" and not path.startswith("/api/")
        if not remote_password_set():
            if wants_html:
                # 200, not 403: a proxy may replace an error status with
                # its own page, and then the hint below ("set a password
                # on the LAN first") is never seen. The page carries no
                # data; the API stays 403.
                self._send(200, _remote_locked_page(), "text/html; charset=utf-8",
                           headers=_NO_FRAMING)
            else:
                self._err(403, "REMOTE_LOCKED",
                          "set a remote-access password in the admin UI on the LAN first")
            return None
        if session_valid(self._session_token()):
            return path
        if wants_html:
            # Served in place (no redirect): the page works out its own
            # base URL from location, whatever prefix the HS uses.
            self._send(401, _login_page(), "text/html; charset=utf-8", headers=_NO_FRAMING)
        else:
            self._err(401, "LOGIN_REQUIRED", "log in first")
        return None

    def _session_token(self):
        # Parsed by hand: SimpleCookie stops at the first cookie it
        # cannot parse (JSON, spaces, quotes — other apps on the
        # HomeServer's origin set such cookies), which hid the session
        # cookie and looped back to the login page.
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name.strip() == SESSION_COOKIE:
                return value.strip().strip('"')
        return ""

    def _cookie_path(self):
        """/<base path>/ when the browser's URL is known to start with
        it (the HS kept the prefix): the session cookie is then not
        sent along with requests to the HomeServer's other pages on the
        same address. "/" otherwise - a path the browser does not use
        would make the login loop."""
        base = (getattr(self.server.admin, "web_base_path", "") or "").strip("/")
        if base and getattr(self, "_prefix_seen", False):
            return "/" + base + "/"
        return "/"

    def _cookie_header(self, value, max_age, path=None):
        parts = ["{}={}".format(SESSION_COOKIE, value),
                 "Path=" + (path or self._cookie_path()),
                 "HttpOnly", "SameSite=Strict", "Max-Age={}".format(max_age)]
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        origin = (self.headers.get("Origin") or "").lower()
        # The HS forwarding is https; whether it sends X-Forwarded-Proto
        # is unverified. Without Secure the 30-day cookie would also go
        # out over a plain http:// request to the HS. Left off only when
        # the request is known to be plain http (login would loop).
        if proto == "https" or (getattr(self, "_remote", False) and proto != "http"
                                and not origin.startswith("http://")):
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _login(self):
        # Not a change to the registry: a remote user must still be able
        # to log in to read the page and see why it does not save.
        body = self._read_mutation_body(check_running=False, limit=LOGIN_MAX_BYTES)
        if body is None:
            return
        verdict = check_remote_password(body.get("password"), self._login_client())
        if verdict == "locked":
            return self._err(429, "TOO_MANY_ATTEMPTS",
                             "too many failed logins - wait 15 minutes")
        if verdict != "ok":
            time.sleep(LOGIN_FAIL_DELAY_S)  # slow down guessing (handler thread only)
            return self._err(401, "BAD_PASSWORD", "wrong password")
        token = new_session()
        self._send(200, {"ok": True}, headers=[self._cookie_header(token, SESSION_TTL_S)])

    def _login_client(self):
        """Who is logging in, for the per-client brake: the address the
        HS forwarding reports (its own, last X-Forwarded-For entry),
        else the connection's. A client that fakes the header only
        gets its own bucket; the global brake still holds."""
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        real = (self.headers.get("X-Real-IP") or "").strip()
        sock = self.client_address[0] if self.client_address else ""
        return (xff or real or sock)[:64]

    def _logout(self):
        # JSON only, like every change: a cross-site form post could
        # otherwise log the user out.
        if self._read_mutation_body(check_running=False, limit=LOGIN_MAX_BYTES) is None:
            return
        drop_session(self._session_token())
        headers = [self._cookie_header("", 0)]
        if self._cookie_path() != "/":
            headers.append(self._cookie_header("", 0, "/"))  # from older versions
        self._send(200, {"ok": True}, headers=headers)

    def _json_content_type_ok(self):
        """Mutating requests must declare JSON. A browser can send a
        cross-site "simple" POST (text/plain, form) without a CORS
        preflight, so a malicious web page opened anywhere on the LAN
        could otherwise drive the admin API. application/json forces a
        preflight, which this server never answers — the request dies
        in the browser. The admin UI always sends this header."""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0]
        return ctype.strip().lower() == "application/json"

    def _read_json(self):
        """Parse the request body. Returns a dict, or None when the
        body is not a JSON object (callers answer 400)."""
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            return None
        if length < 0:
            return None
        if not length:
            return {}
        # Callers check their own (smaller) limit first; this is the
        # ceiling for any route.
        if length > SOUND_UPLOAD_MAX_BYTES:
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        # The API functions call body.get(...): a list, string or number
        # would otherwise surface as a 500 instead of a clear 400.
        return body if isinstance(body, dict) else None

    def _refuse_if_not_running(self):
        """The block behind this server stopped ticking: refuse changes
        (they could not be saved) instead of accepting them silently."""
        admin = self.server.admin
        stale = getattr(admin, "_is_stale", None)
        if callable(stale) and stale():
            self._err(503, "ADMIN_NOT_RUNNING",
                      "The Sonos Admin block is not running (removed from the "
                      "project, or it failed to start): changes cannot be saved. "
                      "Check the block in the GPA, or restart the HomeServer.")
            return True
        return False

    def _read_mutation_body(self, check_running=True, limit=JSON_MAX_BYTES):
        """Content-Type gate + JSON parse for POST/PUT/PATCH. Sends the
        error response itself and returns None on failure. A body that
        is refused unread also ends the connection: its bytes would
        otherwise be read as the next request."""
        if check_running and self._refuse_if_not_running():
            self.close_connection = True
            return None
        if not self._json_content_type_ok():
            self.close_connection = True
            self._err(415, "UNSUPPORTED_MEDIA_TYPE",
                      "Content-Type must be application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = -1
        if length > limit:
            self.close_connection = True
            self._err(413, "TOO_LARGE", "request body too large")
            return None
        body = self._read_json()
        if body is None:
            self.close_connection = True
            self._err(400, "BAD_JSON", "request body must be a JSON object")
        return body

    def _err(self, status, code, message):
        self._send(status, {"ok": False, "error": code, "message": message})

    def log_message(self, format, *args):
        return  # silence stderr noise

    # --- Routing -----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        try:
            path = self._prepare()
            if path is None:
                return
            if path in ("/", "/index.html"):
                return self._send_index()
            if path == HS_TILE_PATH and not self._remote:
                # The HS tile's fixed link, when the admin itself runs
                # on port 18080.
                return self._send(302, b"", "text/html; charset=utf-8",
                                  headers=[("Location", "/")])
            if path == "/login":
                return self._send(200, _login_page(), "text/html; charset=utf-8",
                                  headers=_NO_FRAMING)
            if path == "/api/remote-access":
                return self._send(200, self.server.admin.api_get_remote_access())
            if path == "/api/info":
                info = self.server.admin.api_info()
                info["remote"] = bool(self._remote)
                return self._send(200, info)
            if path == "/api/players":
                return self._send(200, self.server.admin.api_list_players())
            if path == "/api/stations":
                return self._send(200, self.server.admin.api_list_stations())
            if path == "/api/groups":
                return self._send(200, self.server.admin.api_list_groups())
            if path == "/api/cloud":
                return self._send(200, self.server.admin.api_get_cloud())
            if path == "/api/player-defaults":
                return self._send(200, self.server.admin.api_get_player_defaults())
            if path == "/api/sounds":
                return self._send(200, self.server.admin.api_list_sounds())
            # Public sound delivery — Sonos players fetch the audio from
            # this route via the URL get_sound_url() built. Decoupled
            # from /api/ so it has no Cache-Control: no-store header and
            # no JSON wrapper.
            m = re.match(r"^/sounds/([^/]+)/.+$", path)
            if m:
                return self._serve_sound_bytes(urllib.parse.unquote(m.group(1)))
            if path == "/oauth/start":
                return self._oauth_start()
            if path == "/oauth/callback":
                # Stores new cloud tokens: a change like any other.
                if self._refuse_if_not_running():
                    return
                return self._oauth_callback()
            if path == "/tile.html":
                # Standalone Gira-styled "single tile" page — useful for
                # iframe-embedding from the HomeServer default page when the
                # integrator can't modify the main HTML.
                base = self._public_origin()
                return self._send(200, _tile_page(base), "text/html; charset=utf-8")
            if path == "/tile.fragment":
                # Bare <a class="box"> HTML for pasting into the HomeServer's
                # /main-site/index.html template.
                base = self._public_origin()
                return self._send(200, _tile_fragment(base), "text/html; charset=utf-8")
            if path == "/icon.svg":
                return self._send(200, _icon_svg(), "image/svg+xml")
            m = re.match(r"^/api/players/(.+)/favorites$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                return self._send(200, self.server.admin.api_player_favorites(pid))
            m = re.match(r"^/api/players/(.+)/playlists$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                return self._send(200, self.server.admin.api_player_playlists(pid))
            m = re.match(r"^/api/players/(.+)/presets$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                return self._send(200, self.server.admin.api_list_player_presets(pid))
            self._err(404, "NOT_FOUND", "no such route")
        except ValueError as exc:
            # Domain-validation errors (unknown player id, missing IP, …)
            # are caller-visible 400s, not server-side 500s.
            self._err(400, "INVALID_ARG", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, "INTERNAL", str(exc))

    def _public_origin(self):
        """Best-effort public URL for this Admin instance, used in the tile
        snippet so the rendered fragment points back at the right HS-IP."""
        if self._remote:
            proto = (self.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
            host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
            base = self.server.admin.web_base_path
            if host:
                return "{}://{}/{}".format(proto, host, base) if base else "{}://{}".format(proto, host)
        host_hdr = self.headers.get("Host", "")
        if host_hdr:
            return "http://" + host_hdr
        return "http://{}:{}".format(_get_local_lan_ip(), self.server.admin.listener_port)

    def do_POST(self):  # noqa: N802
        try:
            path = self._prepare()
            if path is None:
                return
            if path == "/login":
                return self._login()
            if path == "/logout":
                return self._logout()
            body = self._read_mutation_body(
                limit=SOUND_UPLOAD_MAX_BYTES if path == "/api/sounds" else JSON_MAX_BYTES)
            if body is None:
                return
            if path == "/api/players":
                return self._send(200, self.server.admin.api_add_player(body))
            if path == "/api/players/discover":
                return self._send(200, self.server.admin.api_discover_now())
            if path == "/api/stations":
                return self._send(200, self.server.admin.api_add_station(body))
            if path == "/api/groups":
                return self._send(200, self.server.admin.api_add_group(body))
            if path == "/api/sounds":
                return self._send(200, self.server.admin.api_add_sound(body))
            self._err(404, "NOT_FOUND", "no such route")
        except ValueError as exc:
            self._err(400, "INVALID_ARG", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, "INTERNAL", str(exc))

    def do_PUT(self):  # noqa: N802
        try:
            path = self._prepare()
            if path is None:
                return
            body = self._read_mutation_body()
            if body is None:
                return
            if path == "/api/cloud":
                return self._send(200, self.server.admin.api_set_cloud(body))
            if path == "/api/remote-access":
                return self._send(200, self.server.admin.api_set_remote_access(body))
            if path == "/api/player-defaults":
                return self._send(200, self.server.admin.api_set_player_defaults(body))
            m = re.match(r"^/api/players/(.+)/presets/(\d+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                slot = m.group(2)
                return self._send(200, self.server.admin.api_set_player_preset(pid, slot, body))
            self._err(404, "NOT_FOUND", "no such route")
        except ValueError as exc:
            self._err(400, "INVALID_ARG", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, "INTERNAL", str(exc))

    def do_PATCH(self):  # noqa: N802
        try:
            path = self._prepare()
            if path is None:
                return
            body = self._read_mutation_body()
            if body is None:
                return
            m = re.match(r"^/api/players/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_update_player(urllib.parse.unquote(m.group(1)), body))
            m = re.match(r"^/api/stations/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_update_station(urllib.parse.unquote(m.group(1)), body))
            m = re.match(r"^/api/groups/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_update_group(urllib.parse.unquote(m.group(1)), body))
            m = re.match(r"^/api/sounds/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_update_sound(urllib.parse.unquote(m.group(1)), body))
            self._err(404, "NOT_FOUND", "no such route")
        except ValueError as exc:
            self._err(400, "INVALID_ARG", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, "INTERNAL", str(exc))

    def do_DELETE(self):  # noqa: N802
        try:
            path = self._prepare()
            if path is None:
                return
            if self._refuse_if_not_running():
                return
            m = re.match(r"^/api/players/(.+)/presets/(\d+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                slot = m.group(2)
                return self._send(200, self.server.admin.api_remove_player_preset(pid, slot))
            m = re.match(r"^/api/players/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_remove_player(urllib.parse.unquote(m.group(1))))
            m = re.match(r"^/api/stations/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_remove_station(urllib.parse.unquote(m.group(1))))
            m = re.match(r"^/api/groups/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_remove_group(urllib.parse.unquote(m.group(1))))
            m = re.match(r"^/api/sounds/(.+)$", path)
            if m:
                return self._send(200, self.server.admin.api_remove_sound(urllib.parse.unquote(m.group(1))))
            self._err(404, "NOT_FOUND", "no such route")
        except ValueError as exc:
            self._err(400, "INVALID_ARG", str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, "INTERNAL", str(exc))

    def _serve_sound_bytes(self, sound_id, head_only=False):
        """Send the audio bytes Sonos requested, with HEAD and single
        byte-range support (decoders probe the end of the file for
        tags), in chunks so a speaker that reads at playback speed is
        not cut off by the 30 s socket timeout."""
        data = get_sound_bytes(sound_id)
        if data is None:
            return self._err(404, "NOT_FOUND", "no such sound")
        with _registry_lock:
            rec = _sounds.get(sound_id)
        mime = (rec or {}).get("mime", "")
        if mime not in _AUDIO_MIMES:
            # Records uploaded before the type check: decide by content.
            mime = _sniff_audio_mime(data) or "application/octet-stream"
        total = len(data)
        start, end = 0, total - 1
        status = 200
        rng = (self.headers.get("Range") or "").strip()
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng)
        if m and total and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), total - 1)
            else:                                   # suffix: last N bytes
                start = max(0, total - int(m.group(2)))
            if start >= total or start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */{}".format(total))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes {}-{}/{}".format(start, end, total))
        self.send_header("Cache-Control", "max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox")
        self.end_headers()
        if head_only:
            return
        view = memoryview(data)
        pos = start
        try:
            while pos <= end:
                chunk = view[pos:min(pos + 65536, end + 1)]
                self.wfile.write(chunk)
                pos += len(chunk)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            # Speakers often drop the connection once they have enough
            # (or on skip); nothing to report.
            self.close_connection = True

    def do_HEAD(self):  # noqa: N802
        try:
            raw = _request_path(self.path)
            if _is_tile_probe(raw, getattr(self.server.admin, "web_base_path", "")):
                # The HS start page's Sonos tile check (see HS_TILE_PORT).
                # Answered before the login gate: it carries no data.
                self.send_response(501)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            path = self._prepare()
            if path is None:
                return
            m = re.match(r"^/sounds/([^/]+)/.+$", path)
            if m:
                return self._serve_sound_bytes(urllib.parse.unquote(m.group(1)),
                                               head_only=True)
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception:
            self.close_connection = True

    # --- OAuth helpers -----------------------------------------------------
    def _oauth_start(self):
        admin = self.server.admin
        params = admin.oauth_start_params()
        if not params:
            return self._err(400, "OAUTH_NOT_CONFIGURED",
                             "set clientId, clientSecret, redirectBase first")
        url = SONOS_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _oauth_callback(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        code = (q.get("code") or [""])[0]
        state = (q.get("state") or [""])[0]
        if not code:
            return self._send(400, "<h1>OAuth error</h1><p>No code in callback.</p>",
                              "text/html; charset=utf-8")
        if not oauth_state_valid(state, consume=True):
            return self._send(400, "<h1>OAuth error</h1><p>Unknown or expired login "
                              "attempt. Start again from the admin page.</p>",
                              "text/html; charset=utf-8")
        ok, msg = self.server.admin.oauth_exchange(code)
        body = "<h1>{}</h1><p>{}</p><p><a href=\"../\">Back to admin</a></p>".format(
            "Authorized" if ok else "OAuth error", _html.escape(str(msg))
        )
        self._send(200 if ok else 400, body, "text/html; charset=utf-8")


# ---------------------------------------------------------------------------
# LogicModule
# ---------------------------------------------------------------------------

# The one live admin HTTP server of this process. Every LogicModule
# instance of this module shares it: a second (accidentally placed)
# Admin block, or a re-instantiated one, adopts the running server
# instead of binding a second port and publishing a different URL.
_http_holder = {"server": None, "thread": None, "port": 0}


class LogicModule:

    def __init__(self, hsl3):
        self.fw = hsl3
        self.logger = hsl3.get_logger()
        self.debug = None
        self.server = None
        self.listener_port = 0
        self.server_thread = None
        self._auto_discover_s = DEFAULT_AUTO_DISCOVER_S
        self._discovery_timeout = 4
        self._last_discovery_at = 0.0
        self._last_discovered = []   # list of {ip, uuid, model}
        # What was last written to each store, so _persist only touches
        # flash when the content actually changed.
        self._persisted_core = None
        self._loaded_core_raw = ""
        # The registry's banks (see STORE_BANKS): the newest complete
        # save's generation and bank, whether the next save must be
        # written whatever it holds (an older layout was read), whether
        # PersistedSounds still holds the sounds of before 1.1.25.
        self._sb_gen, self._sb_bank, self._sb_force = 0, None, False
        self._sb_problems = []
        self._spare_dirty = False
        self._sound_files_failed = False
        self._sound_copies = ""
        # True while the stores must not be written: during on_init
        # until they have been read (an early discovery or UI request
        # would otherwise overwrite the saved registry with an empty
        # one), and after a corrupt envelope until the user changes
        # something (see _load_persisted).
        self._persist_blocked = False
        self._envelope_corrupt = False
        self._has_error = False
        self._error_code = ""
        # Last on_init / Tick of this block (monotonic); 0 = not started.
        self._init_at = 0.0
        self._alive_at = 0.0
        # HS HTTPS forwarding (inputs of type base_path/destination_port).
        self.web_base_path = WEB_BASE_PATH_DEFAULT
        self.web_dest_port = ADMIN_PORT_DEFAULT
        self._lan_ip = ""
        self._remote_diag = {}
        self._remote_count = 0

    # ----- HSL3 entry points -----------------------------------------------

    def on_init(self, inputs, store):
        self.debug = self.fw.create_debug_section()
        # Define field order up front — the HS debug page renders fields
        # in the order they were first set. "Admin URL" sits at the top
        # so the integrator can copy/click it without scrolling past the
        # status counters.
        self.debug.set("Admin URL", "starting...")
        self.debug.set("Listener port", 0)
        self.debug.set("Players", 0)
        self.debug.set("Presets", 0)
        self.debug.set("Cloud authorized", "no")
        self.debug.set("Last discovery", "-")

        self.debug.set("Remote URL", "-")
        self.debug.set("Remote access", "-")
        self.debug.set("Remote requests", 0)
        self.debug.set("Remote last request", "-")
        self.debug.set("HS start page tile", "-")

        # Read configuration inputs.
        port = _int_input(inputs["HttpPort"].value, ADMIN_PORT_DEFAULT)
        # E2 is also the HS forwarding target (type destination_port).
        self.web_dest_port = port
        self.web_base_path = self._read_base_path(inputs)
        self._lan_ip = _get_local_lan_ip() or ""
        self._auto_discover_s = max(60, _int_input(inputs["AutoDiscoverInterval"].value, DEFAULT_AUTO_DISCOVER_S))
        self._discovery_timeout = max(1, _int_input(inputs["DiscoveryTimeout"].value, 4))
        cloud_inputs = {
            "clientId": self._decode(inputs["CloudClientId"].value).strip(),
            "clientSecret": self._decode(inputs["CloudClientSecret"].value).strip(),
            "redirectBase": self._decode(inputs["OAuthRedirectBase"].value).strip(),
        }

        # Restore registries from HSL3 retentive stores BEFORE anything
        # can mutate them: the web server answers requests from its own
        # thread, and a save made before this point would replace the
        # stored registry with an almost-empty one. SSDP scans that come
        # in later MERGE on top — they never overwrite manual entries or
        # zone-name edits.
        self._persist_blocked = True
        try:
            self._load_persisted(store)
            if not self._envelope_corrupt:
                self._seed_persist_cache()
        finally:
            if not self._envelope_corrupt:
                self._persist_blocked = False
        _ensure_builtin_sounds()
        # The whoop is made in the background, so the first alarm does not
        # wait for it (about a second of CPU on a HomeServer).
        threading.Thread(target=self._warm_builtin_sounds, name="sonos-admin-whoop",
                         daemon=True).start()
        # Cloud settings: a value filled in on the block's inputs wins
        # over the stored one (otherwise changing E6..E8 in the GPA had
        # no effect once anything had been saved); empty inputs leave
        # what was set in the web UI.
        with _registry_lock:
            for k, v in cloud_inputs.items():
                if v:
                    _cloud[k] = v

        # Register this instance for cross-LBS access (Player / Sound
        # resolve their Host through it) — independent of the web UI.
        _admin_instance_ref["instance"] = self
        # Should there ever be two Admin module copies, Player and Sound
        # blocks ask the one that started last (see _admin_modules there).
        _admin_instance_ref["at"] = time.monotonic()
        self._init_at = self._alive_at = time.monotonic()

        # Arm the discovery tick in every case: it also runs the HTTP
        # watchdog, which retries a failed bind (port still held by the
        # previous instance right after a project upload).
        self.fw.set_timer("Tick", 10)

        # Start HTTP server.
        bound = self._start_server(port)
        if bound is None:
            self._write_error("PORT_BIND_FAILED")
            self.debug.set("Admin URL", "PORT_BIND_FAILED")
            self.logger.error("Admin: could not bind HTTP port; retrying every tick")
        else:
            self.listener_port = bound
            self.fw.set_output("ListenPort", float(bound))
            self.debug.set("Listener port", float(bound))
            self._publish_admin_url(bound)
        self._publish_tile_state()
        self._publish_remote_status()
        self._publish_counters()
        if self._envelope_corrupt:
            self._write_error("PERSIST_CORRUPT")
        self._check_sounds()
        if self.debug is not None:
            try:
                self.debug.set("Saved state", "save %d in bank %s" % (self._sb_gen, "AB"[self._sb_bank])
                               if self._sb_bank is not None else "older layout read" if self._sb_force
                               else "none yet")
                if self._sb_problems:
                    self.debug.set("Saved state problems", "; ".join(self._sb_problems)[:300])
            except Exception:  # noqa: BLE001
                pass
        if self._sb_force and not self._persist_blocked:
            # Read from the layout before 1.1.25: into the banks at once.
            self._persist()

    def on_calc(self, inputs):
        # Allow the integrator to re-tune at runtime; HTTP server stays bound.
        try:
            if inputs["WebBasePath"].changed:
                self.web_base_path = self._read_base_path(inputs)
                self._publish_remote_status()
        except KeyError:
            pass
        self._auto_discover_s = max(60, _int_input(inputs["AutoDiscoverInterval"].value, DEFAULT_AUTO_DISCOVER_S))
        self._discovery_timeout = max(1, _int_input(inputs["DiscoveryTimeout"].value, 4))
        if inputs["TriggerDiscovery"].changed and inputs["TriggerDiscovery"].value:
            self._spawn_discovery()

    def on_timer(self, timer):
        if timer["Tick"].changed:
            self.fw.set_timer("Tick", self._auto_discover_s)
            self._alive_at = time.monotonic()
            self._check_duplicate_admin()
            self._spawn_discovery()
            # Watchdog: if the HTTP server thread died (BaseHTTPServer
            # can exit on certain socket errors — FD exhaustion, OOM
            # inside a worker, etc.) the admin web UI becomes silently
            # unreachable. Detect the dead thread here and re-bind so
            # the user doesn't have to restart the HomeServer to get
            # the UI back. set_output runs in node context (Tick fires
            # in the right place).
            self._ensure_server_alive()
            self._reclaim_dest_port()
            self._publish_tile_state()
            # DHCP may have moved the HS; the forwarded-request check
            # and the Remote URL use this address.
            self._lan_ip = _get_local_lan_ip() or self._lan_ip
            self._publish_remote_status()

    # ----- Remote access via the HomeServer's HTTPS forwarding ------------

    def _read_base_path(self, inputs):
        try:
            raw = inputs["WebBasePath"].value
        except KeyError:
            return WEB_BASE_PATH_DEFAULT
        return _normalize_base_path(raw)

    def remote_url(self):
        if not self.web_base_path:
            return ""
        ip = self._lan_ip if self._lan_ip and self._lan_ip != "127.0.0.1" else "<homeserver-ip>"
        return "https://{}/{}/".format(ip, self.web_base_path)

    def remote_status(self):
        """One-line state for the debug page and the UI."""
        if not self.web_base_path:
            return "off (E1 base path empty)"
        if not self.web_dest_port:
            return "off (E2 port is 0 - HS answers 503)"
        if self.listener_port and self.listener_port != self.web_dest_port:
            return ("PORT MISMATCH: HS forwards to {} but the admin listens "
                    "on {} (port {} busy?)").format(
                        self.web_dest_port, self.listener_port, self.web_dest_port)
        if not remote_password_set():
            return "locked - set a password in the admin UI (LAN)"
        return "enabled (password set)"

    def _publish_remote_status(self):
        if self.debug is None:
            return
        try:
            self.debug.set("Remote URL", self.remote_url() or "-")
            self.debug.set("Remote access", self.remote_status())
        except Exception:
            pass

    def is_forwarded(self, client_ip, headers, prefix_seen):
        """True when a request came in through the HomeServer's
        forwarding rather than straight from a LAN browser. The proxy
        is the HS itself, so its connection originates from loopback or
        the HS's own address — a LAN client can't fake that. Proxy
        headers and the base-path prefix are extra signals."""
        if prefix_seen:
            return True
        ip = (client_ip or "").strip()
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        if ip.startswith("127.") or ip == "::1":
            return True
        if ip and self._lan_ip and ip == self._lan_ip:
            return True
        for h in _FORWARD_HEADERS:
            if headers.get(h):
                return True
        return False

    def note_remote_request(self, method, raw_path, client_ip, headers):
        """Remember what the HS proxy actually sends (path with or
        without prefix, proxy headers) — that's the data needed to
        verify the forwarding on a real HomeServer."""
        fwd = ", ".join("{}={}".format(h, headers.get(h)) for h in _FORWARD_HEADERS
                        if headers.get(h))
        diag = {
            "method": method,
            "path": raw_path[:200],
            "client": client_ip,
            "host": (headers.get("Host") or "")[:100],
            "forwardHeaders": fwd[:300],
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._remote_diag = diag
        self._remote_count += 1
        line = "{at} {method} {path} from {client} Host={host} {forwardHeaders}".format(**diag)
        try:
            self.fw.run_in_context(self._note_remote_debug, (line[:400],))
        except Exception:
            pass

    def _note_remote_debug(self, line):
        if self.debug is None:
            return
        try:
            self.debug.set("Remote requests", self._remote_count)
            self.debug.set("Remote last request", line)
        except Exception:
            pass

    def api_get_remote_access(self):
        return {
            "ok": True,
            "basePath": self.web_base_path,
            "destinationPort": self.web_dest_port,
            "listenPort": self.listener_port,
            "url": self.remote_url(),
            "passwordSet": remote_password_set(),
            "status": self.remote_status(),
            "requests": self._remote_count,
            "lastRequest": dict(self._remote_diag),
            "allowedHosts": _web_access.get("hosts", ""),
            "blockedHost": dict(_blocked_host),
            "failedLogins": login_lock_state()[0],
            "loginLockedFor": login_lock_state()[1],
        }

    def api_set_remote_access(self, body):
        if "allowedHosts" in body:
            raw = body.get("allowedHosts")
            if not isinstance(raw, str) or len(raw) > 1000:
                raise ValueError("allowedHosts must be a string")
            names = _parse_host_list(raw)
            given = [p.strip().lower().rstrip(".") for p in re.split(r"[\s,;]+", raw)]
            refused = [p for p in given if p and p not in names]
            if refused:
                raise ValueError(
                    "not accepted: {} - use a host name (homeserver.school.nl) or a "
                    "domain of at least two parts (.school.nl)".format(", ".join(refused[:5])))
            with _registry_lock:
                _web_access["hosts"] = ", ".join(names)
        elif body.get("clear"):
            set_remote_password("")
        else:
            pw = body.get("password")
            if not isinstance(pw, str) or not pw:
                raise ValueError("password required")
            set_remote_password(pw)
        self._sync_async()
        try:
            self.fw.run_in_context(self._publish_remote_status, ())
        except Exception:
            pass
        return self.api_get_remote_access()

    def _publish_admin_url(self, port):
        """Write the admin UI's URL to the debug page as a string.
        Hsl3DebugSection only accepts int/float/str — there's no
        clickable-link API — but most HS debug renderers auto-linkify
        URL-shaped strings so the integrator can jump straight to the
        UI from F1/debug. Falls back to ``http://<port>/`` when LAN-IP
        detection fails (the integrator can swap in the HS hostname
        manually)."""
        if self.debug is None:
            return
        try:
            ip = _get_local_lan_ip() or ""
        except Exception:
            ip = ""
        if ip and ip != "127.0.0.1":
            url = "http://{}:{}/".format(ip, port)
        else:
            url = "http://<homeserver-ip>:{}/".format(port)
        try:
            self.debug.set("Admin URL", url)
        except Exception:
            pass

    def _ensure_server_alive(self):
        """Restart the HTTP server thread if it died. Idempotent — a
        live thread is left alone. Called from on_timer so the check
        runs on every discovery tick."""
        thread_dead = (self.server_thread is None
                       or not self.server_thread.is_alive())
        if not thread_dead:
            return
        # Another Admin instance may already have rebound the shared
        # server — adopt it rather than binding a second port.
        adopted = self._adopt_live_server()
        if adopted:
            self.listener_port = adopted
            self._publish_admin_url(adopted)
            return
        try:
            self.logger.warning("Admin HTTP server thread died — rebinding")
        except Exception:
            pass
        # Tear down whatever's left so we don't leak the old socket.
        try:
            if self.server is not None:
                self.server.shutdown()
        except Exception:
            pass
        try:
            if self.server is not None:
                self.server.server_close()
        except Exception:
            pass
        self.server = None
        self.server_thread = None
        # Try the same port the previous bind succeeded on first; fall
        # back through the range / ephemeral.
        bound = self._start_server(self.listener_port or self.web_dest_port or 0)
        if bound is None:
            try:
                self._write_error("PORT_BIND_FAILED")
            except Exception:
                pass
            try:
                self.logger.error("Admin: rebind failed; UI still down")
            except Exception:
                pass
            return
        self.listener_port = bound
        self._clear_error("PORT_BIND_FAILED")
        try:
            self.fw.set_output("ListenPort", float(bound))
        except Exception:
            pass
        if self.debug is not None:
            try:
                self.debug.set("Listener port", float(bound))
                self.debug.inc("Rebinds")
            except Exception:
                pass
        # The IP could have changed since the last bind (DHCP renumber);
        # refresh the URL too so the debug page stays accurate.
        self._publish_admin_url(bound)
        self._publish_remote_status()

    def _is_stale(self):
        """True when this block has stopped ticking (removed from the
        project, or its new on_init failed) while the web server it
        started is still answering. Changes made through it would only
        live in memory and be gone after a reboot."""
        alive = getattr(self, "_alive_at", 0.0)
        if not alive:
            return False        # never started (tests, early requests)
        limit = max(900, 3 * int(getattr(self, "_auto_discover_s", 300) or 300))
        return time.monotonic() - alive > limit

    def _check_duplicate_admin(self):
        """Two Sonos Admin blocks share one registry but each has its
        own stores, so at a restart the one that loads last brings back
        its older copy (renames revert, removed players return). Only
        one Admin block belongs in a project. An instance counts as a
        second block when it ticked at least twice since this one
        started: the instance a project upload replaced does not tick
        any more. Node context."""
        now = time.monotonic()
        beats = _admin_beats
        # Each entry is pruned by its own instance's interval: with one
        # limit for all, a block ticking every minute dropped the entry
        # of a block ticking every hour before it got its second beat.
        limit = 3 * max(60, int(self._auto_discover_s or 300)) + 60
        mine = beats.setdefault(id(self), {"t": [], "limit": limit})
        mine["limit"] = limit
        mine["t"].append(now)
        del mine["t"][:-2]
        others = 0
        for key in list(beats):
            entry = beats[key]
            stamps = entry.get("t") or []
            if not stamps or now - stamps[-1] > entry.get("limit", limit):
                beats.pop(key, None)
                continue
            if key != id(self) and len(stamps) >= 2 and stamps[-2] > self._init_at:
                others += 1
        if others:
            self._write_error("DUPLICATE_ADMIN")
        else:
            self._clear_error("DUPLICATE_ADMIN")

    # ----- HTTP server lifecycle ------------------------------------------

    def _adopt_live_server(self):
        """Take over the module-wide server if its thread is still
        running. Returns the bound port, or None."""
        thread = _http_holder.get("thread")
        server = _http_holder.get("server")
        if server is None or thread is None or not thread.is_alive():
            return None
        server.admin = self
        self.server = server
        self.server_thread = thread
        return _http_holder.get("port") or None

    def _start_server(self, preferred_port):
        _retire_foreign_server("admin_http")
        adopted = self._adopt_live_server()
        if adopted:
            return adopted
        # Try the preferred port first, then the default fallback range, then
        # an OS-assigned ephemeral port as a last resort.
        candidates = []
        if preferred_port:
            candidates.append(preferred_port)
        for p in (ADMIN_PORT_DEFAULT,) + ADMIN_PORT_FALLBACKS:
            if p != preferred_port:
                candidates.append(p)
        candidates.append(0)  # ephemeral
        for port in candidates:
            try:
                # ThreadingHTTPServer: the admin UI issues many
                # requests in parallel (favorites per player, players
                # list, presets, defaults). A single blocking handler
                # — e.g. api_player_favorites doing a 5-second SOAP
                # browse against a hung speaker — would freeze the
                # entire UI for everyone until that one timeout ran
                # out. Threading isolates slow upstream speakers from
                # unrelated requests.
                server = _BoundedHTTPServer(("0.0.0.0", port), _AdminHandler)
            except OSError:
                continue
            return self._launch_server(server, port)
        return None

    def _launch_server(self, server, port):
        server.admin = self
        self.server = server
        # Wrap serve_forever so any exception that escapes (FD
        # exhaustion in accept(), OOM in a worker, anything else
        # BaseHTTPServer doesn't catch) lands in the logger and
        # the debug page instead of vanishing silently. The
        # watchdog in on_timer then rebinds.
        self.server_thread = threading.Thread(
            target=self._serve_until_dead,
            args=(server,),
            name="sonos-admin-http",
            daemon=True,
        )
        self.server_thread.start()
        bound = server.server_address[1] if port == 0 else port
        _http_holder.update(server=server, thread=self.server_thread, port=bound)
        _register_server("admin_http", server)
        return bound

    def _reclaim_dest_port(self):
        """Move back to E2's port once it is free. At startup right
        after a project upload the previous instance can still hold it
        for a moment, and the server falls back to 8090.. — without
        this it stayed there until the next restart, while the HS
        forwarding (/sonos/) and the start page tile point at E2."""
        want = int(self.web_dest_port or 0)
        if not want or not self.listener_port or self.listener_port == want:
            return
        if self.server_thread is None or not self.server_thread.is_alive():
            return      # the watchdog rebinds first
        try:
            server = _BoundedHTTPServer(("0.0.0.0", want), _AdminHandler)
        except OSError:
            return      # still taken; try again next tick
        old = self.server
        self._launch_server(server, want)
        self.listener_port = want
        try:
            self.fw.set_output("ListenPort", float(want))
        except Exception:
            pass
        if self.debug is not None:
            try:
                self.debug.set("Listener port", float(want))
            except Exception:
                pass
        self._publish_admin_url(want)
        try:
            self.logger.info("Admin: moved back to port %s", want)
        except Exception:
            pass
        if old is not None:
            # shutdown() waits for the accept loop: not in node context.
            def close(srv=old):
                try:
                    srv.shutdown()
                except Exception:
                    pass
                try:
                    srv.server_close()
                except Exception:
                    pass
            threading.Thread(target=close, name="sonos-admin-close",
                             daemon=True).start()

    def _ensure_tile_redirect(self):
        """Keep the small redirect listener on HS_TILE_PORT running
        (see there). Module-wide like the main server, so a project
        reload reuses it; a busy port (another Sonos module) is fine —
        the tile then belongs to that one."""
        if self.listener_port == HS_TILE_PORT:
            return "served by the admin port"
        thread = _tile_holder.get("thread")
        if thread is not None and thread.is_alive():
            return "port {}".format(HS_TILE_PORT)
        dead = _tile_holder.get("server")
        if dead is not None:
            # Its accept loop ended; free the socket or every rebind
            # below fails with "busy" for good.
            _tile_holder["server"] = None
            try:
                dead.server_close()
            except Exception:
                pass
        _retire_foreign_server("admin_tile")
        try:
            server = _BoundedHTTPServer(("0.0.0.0", HS_TILE_PORT), _TileRedirectHandler)
        except OSError:
            return "port {} busy".format(HS_TILE_PORT)
        server.admin = self
        thread = threading.Thread(target=server.serve_forever,
                                  name="sonos-admin-tile", daemon=True)
        thread.start()
        _tile_holder.update(server=server, thread=thread)
        _register_server("admin_tile", server)
        return "port {}".format(HS_TILE_PORT)

    def _publish_tile_state(self):
        try:
            state = self._ensure_tile_redirect()
        except Exception as exc:  # noqa: BLE001
            state = "error: {}".format(exc)
        if self.debug is not None:
            try:
                self.debug.set("HS start page tile", state)
            except Exception:
                pass

    def _serve_until_dead(self, server):
        """Run serve_forever and capture whatever kills it so the
        crash cause is visible — otherwise BaseHTTPServer's silent
        thread exit is impossible to diagnose."""
        try:
            server.serve_forever()
        except Exception as exc:  # noqa: BLE001
            try:
                self.logger.error(
                    "Admin HTTP server crashed: %s: %s",
                    type(exc).__name__, exc,
                )
            except Exception:
                pass
            # Debug sections are node-context objects; this runs on the
            # server thread, so hand the update over.
            try:
                self.fw.run_in_context(
                    self._note_http_crash,
                    ("{}: {}".format(type(exc).__name__, str(exc)[:120]),),
                )
            except Exception:
                pass

    def _note_http_crash(self, text):
        if self.debug is not None:
            try:
                self.debug.set("HTTP crash", text)
            except Exception:
                pass

    # ----- Discovery -------------------------------------------------------

    def _spawn_discovery(self):
        threading.Thread(target=self._run_discovery, daemon=True).start()

    def _run_discovery(self):
        # One scan at a time: the periodic tick, the KNX trigger and the
        # UI button can otherwise run overlapping SSDP scans (each with
        # per-speaker HTTP fetches) that pile up when the LAN is slow.
        if not _scan_lock.acquire(blocking=False):
            return
        try:
            discovered = scan_and_merge(self._discovery_timeout)
            self._last_discovery_at = time.time()
            self._last_discovered = discovered
            self.fw.run_in_context(self._post_discovery, (discovered,))
        except Exception as exc:  # noqa: BLE001
            self.fw.run_in_context(self._write_error, ("DISCOVERY: " + str(exc),))
        finally:
            _scan_lock.release()

    def _post_discovery(self, discovered):
        n = len(discovered)
        self._clear_error("DISCOVERY")
        if self.debug is not None:
            self.debug.set("Last discovery", time.strftime("%H:%M:%S"))
            self.debug.set("Discovered", float(n))
        # KNX-friendly outputs: newline-separated ip;uuid;model + count.
        text = "\n".join("{};{};{}".format(d["ip"], d["uuid"], d["model"]) for d in discovered)
        self._set_out("DiscoveredPlayers", text.encode("iso-8859-15", "replace"))
        self._set_out("LastDiscoveryCount", float(n))
        self._publish_counters()
        # Snapshot to retentive stores so a HomeServer restart inherits
        # the most recent discovery state. Discovery only ever adds /
        # refreshes records (never removes), so even a partial scan is
        # safe to persist.
        self._persist()

    def _set_out(self, key, value):
        """Send-by-change (as the help promises): HSL3 itself sends every
        set_output, and these were re-sent after each scan (every 5
        minutes) and each change in the web UI. Node context only."""
        cache = self.__dict__.setdefault("_out_cache", {})
        if key in cache and cache[key] == value:
            return
        cache[key] = value
        self.fw.set_output(key, value)

    def _publish_counters(self):
        with _registry_lock:
            np = len(_players)
            ns = len(_stations)
            ng = len(_groups)
            authed = _cloud_authorized()
        self._set_out("PlayerCount", float(np))
        self._set_out("StationCount", float(ns))
        self._set_out("GroupCount", float(ng))
        self._set_out("CloudAuthorized", 1 if authed else 0)
        if self.debug is not None:
            self.debug.set("Players", float(np))
            self.debug.set("Presets", float(ns))
            self.debug.set("Group presets", float(ng))
            self.debug.set("Cloud authorized", "yes" if authed else "no")

    def _publish_counters_async(self):
        """Marshal _publish_counters into node context. Use this from any
        path that runs on the HTTP server thread (every REST handler) —
        calling set_output from a worker thread raises Hsl3ContextError."""
        self.fw.run_in_context(self._publish_counters, ())

    # ----- Persistence to HSL3 retentive stores ---------------------------

    def _load_persisted(self, store):
        """Restore registry state from the envelope store. Called from
        on_init, which is the only context that receives the ``store``
        Hsl3Slots object.

        The envelope store (``PersistedRegistry``) contains ALL six
        registries in one JSON document, written atomically in a
        single ``set_store`` call. This is what defends against the
        classic failure mode of the old six-store layout: a HomeServer
        that lost power between ``set_store("PersistedPlayers", …)``
        and ``set_store("PersistedStations", …)`` would come back up
        with new players but old presets, and the presets'
        ``playerId`` references would dangle — "unknown player id" in
        the UI and vanished per-player presets. One store, one write,
        no half-updated state.

        Backwards compatibility: an installation upgrading from an
        earlier version has data in the six individual stores but
        nothing in the envelope. We transparently read the old stores
        as a migration fallback; the next ``_persist`` writes the
        envelope and subsequent boots use it.

        Failures (missing stores, malformed JSON) are swallowed so a
        corrupted store can never block startup — the registries
        simply start empty and the next discovery / UI add re-
        populates them.
        """
        def _read_bytes(key):
            try:
                v = store[key].value
            except Exception:
                return b""
            if isinstance(v, bytes):
                return v
            if isinstance(v, str):
                return v.encode("iso-8859-15", "replace")
            return b""

        def _read_str(key):
            return _read_bytes(key).decode("iso-8859-15", errors="replace")

        def _safe_json(s, fallback):
            if not s:
                return fallback
            try:
                return json.loads(s)
            except (ValueError, TypeError):
                return fallback

        self._loaded_core_raw = ""
        self._sb_gen, self._sb_bank, self._sb_force = 0, None, False
        self._spare_dirty = bool(_read_bytes(STORE_SPARE).strip())
        state, gen, bank, data, problems = sb_load(_read_bytes)
        self._sb_problems = problems
        envelope, legacy_sounds = None, None
        self._envelope_corrupt = False
        if state == "loaded":
            text = data.decode("ascii", "replace")
            envelope = _safe_json(text, None)
            if isinstance(envelope, dict):
                self._sb_gen, self._sb_bank = gen, bank
                self._loaded_core_raw = text
            else:
                envelope = None
                self._envelope_corrupt = True
        elif state == "damaged":
            # Pieces of this layout, but neither bank holds a complete save.
            self._envelope_corrupt = True
        else:
            # Before 1.1.25: one JSON envelope in PersistedRegistry (cut to
            # 10,000 bytes by a restart when it was larger), the sounds in
            # PersistedSounds. Read once; the first save writes the banks.
            raw_envelope = _read_str("PersistedRegistry")
            envelope = _safe_json(raw_envelope, None)
            if raw_envelope.strip() and not isinstance(envelope, dict):
                envelope = None
                self._envelope_corrupt = True
            legacy_sounds = _safe_json(_read_str(STORE_SPARE), None)
        if self._envelope_corrupt:
            # Unreadable. Do NOT fall back to the legacy stores: they hold
            # the state from before the upgrade, and loading them would
            # resurrect removed players and presets - then the next save
            # would make that final. Start empty, keep the stored bytes
            # untouched and say so; the first change the user makes in
            # the UI saves again.
            try:
                self.logger.error("Admin: the saved registry is damaged (%s); "
                                  "not loading and not overwriting it",
                                  "; ".join(problems) or "not readable")
            except Exception:
                pass
            players_data = stations_data = groups_data = ignored_data = []
            cloud_data = defaults_data = access_data = {}
            sounds_meta = []
        elif isinstance(envelope, dict):
            players_data  = envelope.get("players", [])
            stations_data = envelope.get("stations", [])
            groups_data   = envelope.get("groups", [])
            cloud_data    = envelope.get("cloud", {})
            defaults_data = envelope.get("defaults", {})
            access_data   = envelope.get("access", {})
            ignored_data  = envelope.get("ignored", [])
            sounds_meta   = envelope.get("sounds", [])
            self._sb_force = state != "loaded"
        else:
            # Legacy per-store layout (before the envelope). Each store can
            # be out of sync with the others, but the first save writes
            # everything into the banks.
            players_data  = _safe_json(_read_str("PersistedPlayers"), [])
            stations_data = _safe_json(_read_str("PersistedStations"), [])
            groups_data   = _safe_json(_read_str("PersistedGroups"), [])
            cloud_data    = _safe_json(_read_str("PersistedCloud"), {})
            defaults_data = _safe_json(_read_str("PersistedPlayerDefaults"), {})
            access_data   = {}
            ignored_data  = []
            sounds_meta   = []
            self._sb_force = any(_read_str(k).strip() for k in _LEGACY_STORES)

        with _registry_lock:
            if isinstance(ignored_data, list):
                now = time.time()
                for u in ignored_data[:IGNORED_MAX]:
                    if isinstance(u, str) and u:
                        _ignored[u] = now
            if isinstance(players_data, list):
                for rec in players_data:
                    if isinstance(rec, dict) and rec.get("id"):
                        _players[rec["id"]] = rec
            if isinstance(stations_data, list):
                for rec in stations_data:
                    if isinstance(rec, dict) and rec.get("id"):
                        _stations[rec["id"]] = rec
            if isinstance(groups_data, list):
                for rec in groups_data:
                    if isinstance(rec, dict) and rec.get("id"):
                        _groups[rec["id"]] = rec
            if isinstance(cloud_data, dict):
                for k in ("clientId", "clientSecret", "redirectBase",
                          "accessToken", "refreshToken"):
                    v = cloud_data.get(k)
                    if isinstance(v, str):
                        _cloud[k] = v
                exp = cloud_data.get("expiresAt")
                try:
                    if exp is not None:
                        _cloud["expiresAt"] = float(exp)
                except (TypeError, ValueError):
                    pass
            # Player tunable defaults — written from the Admin UI, read by
            # LBS 22000 as a fallback for its PollInterval / SubTimeout /
            # HttpTimeout / CallbackBase inputs.
            if isinstance(defaults_data, dict):
                for k in ("pollInterval", "subTimeout", "httpTimeout",
                          "marqueeMaxLength"):
                    v = defaults_data.get(k)
                    try:
                        if v is not None:
                            v = int(v)
                            if k == "marqueeMaxLength":
                                v = 0 if v <= 0 else max(4, v)
                            _player_defaults[k] = v
                    except (TypeError, ValueError):
                        pass
                cb = defaults_data.get("callbackBase")
                if isinstance(cb, str):
                    _player_defaults["callbackBase"] = cb
                for _kind, key in ALARM_SOUND_KEYS:
                    snd = defaults_data.get(key)
                    if isinstance(snd, str):
                        _player_defaults[key] = snd[:64]
                if "alarmVolume" in defaults_data:
                    _player_defaults["alarmVolume"] = _alarm_volume(
                        defaults_data.get("alarmVolume"))
                if defaults_data.get("alarmAfter") in ALARM_AFTER:
                    _player_defaults["alarmAfter"] = defaults_data["alarmAfter"]
            # Remote-access password (salted PBKDF2 hash, never the
            # password itself).
            if isinstance(access_data, dict):
                for k in ("pwHash", "salt", "hosts"):
                    v = access_data.get(k)
                    if isinstance(v, str):
                        _web_access[k] = v
            # Sounds: the registry holds name, number, size and digest; the
            # bytes come from the files. Records with the bytes inside
            # (PersistedSounds before 1.1.25, or an envelope of the build
            # that bundled them) are moved into files.
            to_write = []
            found = {}
            records = list(sounds_meta) if isinstance(sounds_meta, list) else []
            if isinstance(legacy_sounds, list):
                records += [r for r in legacy_sounds if isinstance(r, dict) and r.get("data_b64")]
            for m in records:
                if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not m.get("id"):
                    continue
                if m.get("source") == "builtin" or m["id"] in _sounds:
                    continue
                rec = {k: m[k] for k in ("id", "name", "filename", "mime", "source", "num") if k in m}
                rec["name"] = str(rec.get("name") or rec["id"])
                b64 = m.get("data_b64") or ""
                if b64:
                    try:
                        data = base64.b64decode(b64)
                    except Exception:  # noqa: BLE001
                        continue
                    if not data:
                        continue
                    rec.update(size=len(data), sha256=hashlib.sha256(data).hexdigest(), _data=data)
                    to_write.append((rec["id"], data))
                    self._sb_force = True
                else:
                    try:
                        size = int(m.get("size") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    sha = m.get("sha256") if isinstance(m.get("sha256"), str) else ""
                    data, complete = _read_sound_file(rec["id"], size, sha, found) if sha else (None, False)
                    rec.update(size=size, sha256=sha, _data=data or b"")
                    if data is None:
                        rec["missing"] = True
                    elif not complete:
                        to_write.append((rec["id"], data))      # a copy is gone: again
                _sounds[rec["id"]] = rec
            # Libraries saved before stable numbers existed get them now,
            # in the alphabetical order they were numbered by until then.
            for reg in (_stations, _groups, _sounds):
                _assign_nums(reg)
        # Sounds moved out of the old store into files (once), and copies
        # that were gone written again from another.
        self._sound_files_failed = False
        n_sounds = sum(1 for r in _sounds.values() if r.get("source") != "builtin")
        self._sound_copies = "%d sound%s; copies found: %s" % (
            n_sounds, "" if n_sounds == 1 else "s",
            ", ".join("%s %d" % (d, found.get(d, 0)) for d in _sound_dirs() + (
                [SOUND_DIR_OLD] if found.get(SOUND_DIR_OLD) else [])))
        for sid, data in to_write:
            try:
                _write_sound_file(sid, data)
                for path in (_old_sound_file(sid),):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            except OSError as exc:
                self._sound_files_failed = True
                try:
                    self.logger.warning("Admin: could not write sound file %s: %s", sid, exc)
                except Exception:  # noqa: BLE001
                    pass

    def _persist_snapshot(self):
        """The registry as the JSON a save writes (sounds without their
        bytes), or None when serialisation failed."""
        with _registry_lock:
            for reg in (_stations, _groups, _sounds):
                _assign_nums(reg)
            envelope = {
                "v":        1,
                # lastSeen changes on every discovery scan but nothing
                # reads it; persisting it would force a flash write every
                # AutoDiscoverInterval even when nothing else changed.
                "players":  [{k: v for k, v in r.items() if k != "lastSeen"}
                             for r in _players.values()],
                "stations": list(_stations.values()),
                "groups":   list(_groups.values()),
                "cloud":    dict(_cloud),
                "defaults": dict(_player_defaults),
                "access":   dict(_web_access),
                "ignored":  sorted(_ignored),
                # Uploaded sounds: what they are, not their bytes (files).
                "sounds":   [{k: r.get(k) for k in ("id", "name", "filename", "mime",
                                                    "source", "num", "size", "sha256")}
                             for r in _sounds.values()
                             if r.get("source") != "builtin" and not r.get("_writing")],
            }
            try:
                core_json = json.dumps(envelope, separators=(",", ":"),
                                       sort_keys=True)
            except (TypeError, ValueError) as exc:
                # Should never happen — every record is plain str/int/bool/
                # list/dict — but never let a JSON encode failure break the
                # web UI. Log and skip the persist for this cycle.
                try:
                    self.logger.warning("Persist serialization failed: %s", exc)
                except Exception:
                    pass
                return None
        return core_json

    def _seed_persist_cache(self):
        """Right after loading, the banks already hold what _persist
        would write: remember that, so the first save after a reboot does
        not rewrite the stores for nothing (flash wear). Not after reading
        an older layout: that is written in the banks at once."""
        if self._sb_force or not self._loaded_core_raw:
            return
        core_json = self._persist_snapshot()
        if core_json is None:
            return
        # Compare by value: loading normalises some fields (an int
        # expiresAt comes back as 0.0), which changes the text but not
        # what would be stored.
        try:
            same = json.loads(core_json) == json.loads(self._loaded_core_raw)
        except ValueError:
            same = False
        if same:
            self._persisted_core = core_json

    def _persist(self, user_change=False):
        """Serialize every registry to the single envelope store
        ``PersistedRegistry``. Must run in node context (set_store is a
        node-context API).

        One envelope = one atomic write. If the HomeServer loses power
        mid-write the OS either committed all six registries together
        or none — never a half-updated inconsistency like the old
        six-store layout, where a crash between the Players write and
        the Stations write would leave presets with dangling
        ``playerId`` references.
        """
        if self._persist_blocked:
            if not (user_change and self._envelope_corrupt):
                return
            # The user saw PERSIST_CORRUPT and made a change in the UI:
            # from now on the current registry is what they want kept.
            self._envelope_corrupt = False
            self._persist_blocked = False
            self._clear_error("PERSIST_CORRUPT")
        core_json = self._persist_snapshot()
        if core_json is None:
            return
        failed = ""
        if core_json != self._persisted_core:
            # Into the bank that does not hold the newest complete save.
            bank = 1 if self._sb_bank is None else 1 - self._sb_bank
            gen = self._sb_gen + 1
            try:
                values = sb_pack(gen, core_json.encode("ascii"))
            except ValueError as exc:
                failed = "registry too large: %s" % exc
                values = None
            if values is not None:
                try:
                    for sid, value in zip(STORE_BANKS[bank], values):
                        self.fw.set_store(sid, value)
                except Exception as exc:  # noqa: BLE001
                    failed = "registry"
                    try:
                        self.logger.warning("Persist set_store failed: %s", exc)
                    except Exception:
                        pass
                else:
                    self._sb_gen, self._sb_bank = gen, bank
                    self._persisted_core = core_json
                    if self.debug is not None:
                        try:
                            self.debug.set("Saved state", "save %d in bank %s, %.1f of %.1f KB"
                                           % (gen, "AB"[bank], sum(len(v) for v in values) / 1024.0,
                                              SB_CAPACITY / 1024.0))
                        except Exception:  # noqa: BLE001
                            pass
        if not failed and self._spare_dirty and self._persisted_core is not None:
            # The sounds' store from before 1.1.25: empty it once the banks
            # hold the registry (its sounds are in files now).
            try:
                self.fw.set_store(STORE_SPARE, b"")
                self._spare_dirty = False
            except Exception:  # noqa: BLE001
                pass
        if not failed and getattr(self, "_sound_files_failed", False):
            failed = "sounds"
        # A write that fails (store full, flash error) must not only go
        # to the log: the UI keeps working from memory and everything
        # since the last good write would be gone after a reboot. The
        # next call retries (the saved signature did not move on) and
        # clears the error once the write works.
        if failed:
            self._persist_failures = getattr(self, "_persist_failures", 0) + 1
            self._write_error("PERSIST_FAILED: " + failed)
            if self.debug is not None:
                try:
                    self.debug.set("Persist failures", float(self._persist_failures))
                except Exception:  # noqa: BLE001
                    pass
        else:
            self._clear_error("PERSIST_FAILED")

    def _sync_async(self):
        """Convenience for HTTP-thread mutations: re-publish counters AND
        persist the registries to stores. One run_in_context call ensures
        both happen atomically in node context."""
        def _do():
            self._publish_counters()
            self._persist(user_change=True)
            self._check_sounds()
        self.fw.run_in_context(_do, ())

    # Which problem LastError shows when several are active: a registry
    # that is not being saved outranks a port or a scan problem.
    _ERROR_RANK = ("PERSIST_CORRUPT", "PERSIST_FAILED", "SOUNDS_MISSING", "DUPLICATE_ADMIN",
                   "PORT_BIND_FAILED", "DISCOVERY")

    def _warm_builtin_sounds(self):
        time.sleep(15)          # after the start, which has more to do
        try:
            _builtin_whoop_wav()
        except Exception:  # noqa: BLE001 — made on first use then
            pass

    def _check_sounds(self):
        """SOUNDS_MISSING while a sound's file is gone (node context)."""
        if self.debug is not None and getattr(self, "_sound_copies", ""):
            try:
                self.debug.set("Sound files at start", self._sound_copies[:300])
            except Exception:  # noqa: BLE001
                pass
        n = _missing_sound_count()
        if n:
            self._write_error("SOUNDS_MISSING: %d sound%s lost at a restart; upload %s again"
                              % (n, "" if n == 1 else "s", "it" if n == 1 else "them"))
        else:
            self._clear_error("SOUNDS_MISSING")
        if self.debug is not None:
            try:
                self.debug.set("Sounds missing", n)
            except Exception:  # noqa: BLE001
                pass

    def _write_error(self, msg):
        """Node context. Every active problem is kept by its code (the
        part before ':'); LastError shows the most important one. With a
        single slot a scan error overwrote PERSIST_CORRUPT and the next
        good scan cleared LastError while saving was still switched off."""
        errs = self.__dict__.setdefault("_errors", {})
        errs[msg.split(":", 1)[0].strip()] = msg
        self._show_error()

    def _clear_error(self, source):
        """LastError is "empty when healthy" — cleared once the thing
        that failed works again. Only that thing may clear it: a good
        discovery scan says nothing about a port that is still taken or
        a saved registry that could not be read."""
        errs = self.__dict__.setdefault("_errors", {})
        if errs.pop(source, None) is not None:
            self._show_error()

    def _show_error(self):
        errs = self.__dict__.setdefault("_errors", {})
        rank = self._ERROR_RANK

        def order(code):
            return rank.index(code) if code in rank else len(rank)
        if errs:
            msg = errs[min(errs, key=order)]
            self._has_error = True
            self._error_code = msg
        else:
            msg = ""
            self._has_error = False
            self._error_code = ""
        self._set_out("LastError", msg.encode("iso-8859-15", "replace"))
        if self.debug is not None:
            try:
                self.debug.set("Active errors", ", ".join(sorted(errs)) or "-")
            except Exception:  # noqa: BLE001
                pass

    def _decode(self, value):
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("iso-8859-15", errors="replace")
        return str(value)

    # ----- HTTP-handler-facing API ----------------------------------------

    def api_info(self):
        with _registry_lock:
            per, _lists, unmatched = _blocks_by_player()
            totals = {kind: sum(c[kind] for c in per.values())
                      + sum(1 for e in unmatched if e["kind"] == kind)
                      for kind in BLOCK_KINDS}
            return {
                "ok": True,
                "listenPort": self.listener_port,
                "playerCount": len(_players),
                # Running blocks, and those whose Host input names no
                # speaker in the list (a typo, an empty input, or an IP
                # that was never added). Capped: it is a hint, not a log.
                "blockCount": totals,
                "blocksUnmatched": sorted(
                    ({"kind": e["kind"], "host": e["spec"]} for e in unmatched),
                    key=lambda b: (b["kind"], b["host"].lower()))[:50],
                "stationCount": len(_stations),
                "groupCount": len(_groups),
                "cloudAuthorized": _cloud_authorized(),
                "persistCorrupt": bool(self._envelope_corrupt),
                "notRunning": bool(self._is_stale()),
                "duplicateAdmin": "DUPLICATE_ADMIN" in self.__dict__.get("_errors", {}),
                "lastError": self._error_code if self._has_error else "",
                "lastDiscoveryAt": (time.strftime("%Y-%m-%dT%H:%M:%S",
                                                  time.localtime(self._last_discovery_at))
                                    if self._last_discovery_at else None),
            }

    def api_list_players(self):
        with _registry_lock:
            # Emit a shallow copy of every record with a normalised
            # `presets` list so the UI can render each card's per-player
            # preset slots without an extra request per player.
            players = []
            blocks, block_lists, _unmatched = _blocks_by_player()
            for rec in _players.values():
                copy = dict(rec)
                # Without the music-service metadata (often 0.5 KB per
                # preset; ~1 MB per refresh with 200 players). The UI
                # does not need it: an edit keeps the stored metadata
                # while the URI stays the same.
                copy["presets"] = [dict(p, metadata="", hasMeta=bool(p["metadata"]))
                                   for p in _player_preset_list(rec)]
                # Running Player / Sound blocks whose Host names it.
                copy["blocks"] = blocks.get(rec.get("id"), {"player": 0, "sound": 0})
                copy["blockList"] = block_lists.get(rec.get("id"), [])
                players.append(copy)
        return {
            "ok": True,
            "players": sorted(players, key=lambda p: (p.get("name") or "", p.get("ip") or "")),
            "presetSlots": PER_PLAYER_PRESET_SLOTS,
            "lastDiscoveryAt": (time.strftime("%Y-%m-%dT%H:%M:%S",
                                              time.localtime(self._last_discovery_at))
                                if self._last_discovery_at else None),
        }

    def api_list_stations(self):
        with _registry_lock:
            stations = [dict(r) for r in _by_num(_stations)]
        # "index" is the number a Player block's StartRadio expects:
        # global presets sit above the per-player slots 1..10.
        for s in stations:
            s["index"] = s["num"] + PER_PLAYER_PRESET_SLOTS
        return {"ok": True, "stations": stations}

    def api_add_player(self, body):
        name = (body.get("name") or "").strip()
        ip = (body.get("ip") or "").strip()
        mac = _norm_mac(body.get("mac") or "")
        if not ip and not mac:
            raise ValueError("provide ip and/or mac")
        if ip and not _is_ip(ip):
            raise ValueError("invalid IP")
        # If only MAC given, try to resolve current IP.
        if not ip and mac:
            ip = _resolve_ip_for_mac(mac)
        # If only IP given, try to resolve MAC for DHCP-resilience.
        if ip and not mac:
            mac = _resolve_mac_for_ip(ip)
        # Best-effort fetch of UUID + zoneName + model directly from the
        # player so manually-added entries are still recognizable in the UI
        # before the next SSDP scan completes.
        uuid = ""
        zone_name = ""
        model = ""
        if ip:
            info = _fetch_device_info("http://{}:1400/xml/device_description.xml".format(ip))
            model = info.get("model", "")
            zone_name = info.get("zoneName", "")
            # UUID is in the same XML as <UDN>uuid:RINCON_xxx</UDN>.
            uuid = info.get("uuid", "")
        new_id = uuid or mac or ip
        with _registry_lock:
            # Added by hand: scans may find it again.
            _ignored.pop(uuid, None)
            # Re-adding a speaker that's already known (by id, UUID or
            # MAC) must update it in place: replacing the record would
            # silently wipe its per-player presets, custom name and
            # tunables.
            existing = _players.get(new_id)
            if existing is not None and not _same_speaker(existing, uuid, mac, ip):
                # The id is held by another speaker: an IP-keyed record
                # (added while that speaker was off) whose speaker has
                # moved to another address since. Updating it renamed
                # and moved that speaker. That record gets an id of its
                # own and the address id goes to the speaker at this
                # address now: a Player block with Host = this IP means
                # the speaker that is there.
                _rekey_player(new_id)
                existing = None
            if existing is None:
                for r in _players.values():
                    if ((uuid and r.get("uuid") == uuid)
                            or (mac and _norm_mac(r.get("mac") or "") == mac)):
                        existing = r
                        break
            if existing is None and ip and not uuid and not mac:
                # Nothing to identify it by but the address: the record
                # that has this address now is the same speaker.
                for r in _players.values():
                    if r.get("ip") == ip:
                        existing = r
                        break
            if existing is not None:
                if name:
                    existing["name"] = name
                if ip:
                    existing["ip"] = ip
                for key, val in (("mac", mac), ("uuid", uuid),
                                 ("model", model), ("zoneName", zone_name)):
                    if val:
                        existing[key] = val
                existing["lastSeen"] = time.time()
                rec = dict(existing)
            else:
                rec = {
                    "id": new_id,
                    "name": name,
                    "zoneName": zone_name,
                    "ip": ip,
                    "mac": mac,
                    "uuid": uuid,
                    "model": model,
                    "source": "manual",
                    "lastSeen": time.time(),
                }
                _players[new_id] = rec
                rec = dict(rec)
        self._sync_async()
        return {"ok": True, "player": rec}

    def api_remove_player(self, pid):
        with _registry_lock:
            removed = _players.pop(pid, None)
            if removed is not None:
                # Otherwise the next scan (SSDP, or the household
                # topology for other VLANs) adds it straight back.
                _ignore_uuid(removed.get("uuid") or "")
                # Group presets must not keep pointing at it: forming
                # such a group would fail or (master) do nothing at all.
                for gid in list(_groups):
                    g = _groups[gid]
                    members = [m for m in (g.get("members") or []) if m != pid]
                    if g.get("master") == pid:
                        if not members:
                            del _groups[gid]
                            continue
                        g["master"] = members.pop(0)
                    g["members"] = members
        if removed is None:
            raise ValueError("unknown player id")
        self._sync_async()
        return {"ok": True}

    def api_update_player(self, pid, body):
        with _registry_lock:
            cur = _players.get(pid)
            if cur is None:
                raise ValueError("unknown player id")
            # Validate everything on a copy first: a bad field must not
            # leave the earlier fields of the same request applied.
            rec = dict(cur)
            if "name" in body:
                rec["name"] = (body["name"] or "").strip()
            if "ip" in body:
                v = (body["ip"] or "").strip()
                if v and not _is_ip(v):
                    raise ValueError("invalid IP")
                rec["ip"] = v
            if "mac" in body:
                v = _norm_mac(body["mac"] or "")
                if body["mac"] and not v:
                    raise ValueError("invalid MAC")
                rec["mac"] = v
            # Per-player tunable overrides. Empty / 0 / negative
            # clears the override (back to the project default). The
            # validation floors mirror the Player module's clamps so
            # a bad value entered in the UI can't sneak past.
            for key, floor in (("pollInterval",     10),
                               ("subTimeout",       60),
                               ("httpTimeout",      2),
                               ("marqueeMaxLength", 4),
                               ("alarmVolume",      1)):
                if key in body:
                    raw = body[key]
                    try:
                        v = int(raw or 0)
                    except (TypeError, ValueError):
                        raise ValueError("{} must be a number".format(key))
                    if (key == "marqueeMaxLength" and v == 0
                            and str(raw).strip() not in ("", "None")):
                        # Max text length: an explicit 0 = no marquee on
                        # this player (the UI promises "0 disables");
                        # an empty field = back to the project default.
                        rec[key] = 0
                    elif v <= 0:
                        rec.pop(key, None)
                    elif key == "alarmVolume":
                        rec[key] = min(100, v)
                    else:
                        rec[key] = max(floor, v)
            if "callbackBase" in body:
                cb = (body["callbackBase"] or "").strip().rstrip("/")
                if cb:
                    rec["callbackBase"] = cb
                else:
                    rec.pop("callbackBase", None)
            cur.clear()
            cur.update(rec)
        self._sync_async()
        return {"ok": True}

    def api_discover_now(self):
        # Wait for a scan that is already running instead of starting a
        # second one in parallel.
        if not _scan_lock.acquire(timeout=60):
            raise ValueError("a discovery scan is still running; try again shortly")
        try:
            discovered = scan_and_merge(self._discovery_timeout)
        finally:
            _scan_lock.release()
        self._last_discovery_at = time.time()
        self._last_discovered = discovered
        # Mirror the same outputs the periodic scan publishes so KNX-side
        # consumers see the result regardless of who triggered the scan.
        self.fw.run_in_context(self._post_discovery, (discovered,))
        return {"ok": True, "discovered": len(discovered)}

    def api_add_station(self, body):
        name = (body.get("name") or "").strip()
        uri = (body.get("uri") or "").strip()
        metadata = body.get("metadata") or ""
        # Optional type tag captured from the favorite at add time
        # (radio / playlist / source / track / …). Shown in the presets
        # table; never affects playback dispatch (the Player block
        # routes by URI scheme, not by this label).
        ptype = (body.get("type") or "").strip()
        if not name or not uri:
            raise ValueError("name and uri required")
        with _registry_lock:
            sid = _new_id("s_", _stations)
            rec = {"id": sid, "name": name, "uri": uri,
                   "metadata": metadata, "type": ptype}
            _stations[sid] = rec
            _assign_nums(_stations)
        self._sync_async()
        return {"ok": True, "station": rec}

    def api_player_favorites(self, pid):
        """Return the player's Sonos Favorites (FV:2) plus its audio
        inputs (AI:). The latter is the canonical way to enumerate
        whatever audio sources the device actually exposes — Line-In on
        a Connect:Amp / Port / Five, Bluetooth on an Era 100 / Era 300
        / Move / Roam, TV input on a Beam / Arc, etc.

        Each AI: item is tagged with ``type=source`` (regardless of
        what UPnP class Sonos used) and the player's zone name is
        appended to the title so it's obvious which device the input
        belongs to when the same preset is wired across multiple
        players. Older firmware that doesn't expose AI: falls back to
        a synthetic ``Line-In`` entry built from the player's UUID so
        the integration still has *something* to bind to."""
        with _registry_lock:
            rec = _players.get(pid)
        if rec is None:
            raise ValueError("unknown player id")
        ip = rec.get("ip", "")
        if not ip:
            raise ValueError("player has no IP — run discovery first")
        favorites = browse_content(ip, "FV:2", count=500, raise_errors=True)
        sources = browse_content(ip, "AI:", count=20)

        zone = rec.get("zoneName") or rec.get("name") or rec.get("ip") or "Player"

        # AI: items vary across hardware: Sonos uses several upnp:class
        # values for inputs (audioBroadcast on legacy, audioInput on
        # newer). Force the type tag so the UI groups them as sources
        # regardless of the wire format. Tag the title with the zone so
        # cross-room source routing is unambiguous.
        for s in sources:
            base = s.get("title") or "Source"
            s["title"] = "{} ({})".format(base, zone)
            s["type"] = "source"

        # Back-compat: very old firmware doesn't expose AI:, in which
        # case fall back to the synthetic Line-In entry built from the
        # player's RINCON UUID — works for Connect:Amp / Port / Five
        # but not for any input other than the analogue line.
        if not sources and rec.get("uuid"):
            sources = [{
                "title": "Line-In ({})".format(zone),
                "class": "object.item.audioItem.audioInput",
                "uri": "x-rincon-stream:{}".format(rec["uuid"]),
                "metadata": "",
                "type": "source",
            }]

        return {"ok": True, "playerId": pid,
                "favorites": sources + favorites}

    def api_player_playlists(self, pid):
        """Return the player's saved Sonos Playlists (SQ:)."""
        with _registry_lock:
            rec = _players.get(pid)
        if rec is None:
            raise ValueError("unknown player id")
        ip = rec.get("ip", "")
        if not ip:
            raise ValueError("player has no IP — run discovery first")
        items = browse_content(ip, "SQ:", count=500, raise_errors=True)
        return {"ok": True, "playerId": pid, "playlists": items}

    def api_update_station(self, sid, body):
        with _registry_lock:
            cur = _stations.get(sid)
            if cur is None:
                raise ValueError("unknown station id")
            rec = dict(cur)      # validate on a copy, commit at the end
            # Same rules as adding: a preset without a name or URI
            # cannot be started (StartRadio would fail without a word).
            if "name" in body:
                rec["name"] = (body["name"] or "").strip()
                if not rec["name"]:
                    raise ValueError("name cannot be empty")
            if "metadata" in body:
                rec["metadata"] = body["metadata"] or ""
            if "uri" in body:
                rec["uri"] = (body["uri"] or "").strip()
                if not rec["uri"]:
                    raise ValueError("URI cannot be empty")
            if "index" in body:
                try:
                    idx = int(body["index"])
                except (TypeError, ValueError):
                    raise ValueError("number must be a whole number")
                if idx <= PER_PLAYER_PRESET_SLOTS:
                    raise ValueError("global preset numbers start at {}".format(
                        PER_PLAYER_PRESET_SLOTS + 1))
                _set_num(_stations, cur, idx - PER_PLAYER_PRESET_SLOTS,
                         PER_PLAYER_PRESET_SLOTS)
                rec["num"] = cur["num"]
            cur.clear()
            cur.update(rec)
        self._sync_async()
        return {"ok": True}

    def api_remove_station(self, sid):
        with _registry_lock:
            removed = _stations.pop(sid, None)
        if removed is None:
            raise ValueError("unknown station id")
        self._sync_async()
        return {"ok": True}

    # ----- Per-player presets ---------------------------------------------
    #
    # Each player carries up to PER_PLAYER_PRESET_SLOTS (10) presets in
    # its own `presets` field. Slot numbers are fixed at 1..10 so a
    # given slot always means the same preset on that player. Global
    # presets keep their separate registry; they're addressed at
    # indices 11..(10 + len(_stations)) so global indices are
    # identical across every player. Together the per-player +
    # global lists feed PresetNextPrev on the Sonos Player block.

    def api_list_player_presets(self, pid):
        with _registry_lock:
            rec = _players.get(pid)
            if rec is None:
                raise ValueError("unknown player id")
            presets = _player_preset_list(rec)
        return {"ok": True,
                "playerId": pid,
                "slots": PER_PLAYER_PRESET_SLOTS,
                "presets": presets}

    def api_set_player_preset(self, pid, slot, body):
        """Upsert a per-player preset at the given slot (1..10). Body
        carries name + uri (required) plus optional metadata + type —
        same shape as the global preset record. Empty name/uri clears
        the slot (same effect as DELETE).

        Slot 0 means "first free slot", picked under the registry lock
        so concurrent adds can't collide on the same slot."""
        try:
            slot = int(slot)
        except (TypeError, ValueError):
            raise ValueError("slot must be 1..{}".format(PER_PLAYER_PRESET_SLOTS))
        if not (0 <= slot <= PER_PLAYER_PRESET_SLOTS):
            raise ValueError("slot out of range 1..{}".format(PER_PLAYER_PRESET_SLOTS))
        name = (body.get("name") or "").strip()
        uri = (body.get("uri") or "").strip()
        metadata = body.get("metadata") or ""
        ptype = (body.get("type") or "").strip()
        if slot == 0 and not (name and uri):
            raise ValueError("name and uri required")
        with _registry_lock:
            rec = _players.get(pid)
            if rec is None:
                raise ValueError("unknown player id")
            current = [p for p in (rec.get("presets") or []) if isinstance(p, dict)]
            if slot == 0:
                used = set()
                for p in current:
                    try:
                        used.add(int(p.get("slot") or 0))
                    except (TypeError, ValueError):
                        pass
                free = [n for n in range(1, PER_PLAYER_PRESET_SLOTS + 1) if n not in used]
                if not free:
                    raise ValueError(
                        "no free per-player slot on this player (all {} are taken); "
                        "remove one first".format(PER_PLAYER_PRESET_SLOTS))
                slot = free[0]
            old = next((p for p in current if int(p.get("slot") or 0) == slot), None)
            if old is not None and old.get("uri") == uri:
                # Renaming in the UI sends only name + uri: keep the
                # music-service metadata (Spotify / TuneIn / Apple need
                # it to play) unless the request replaces it.
                if "metadata" not in body:
                    metadata = old.get("metadata") or ""
                if "type" not in body:
                    ptype = old.get("type") or ""
            presets = [p for p in current if int(p.get("slot") or 0) != slot]
            if name and uri:
                presets.append({"slot": slot, "name": name, "uri": uri,
                                "metadata": metadata, "type": ptype})
            rec["presets"] = presets
            listed = _player_preset_list(rec)
        self._sync_async()
        return {"ok": True,
                "playerId": pid,
                "slot": slot,
                "presets": listed}

    def api_remove_player_preset(self, pid, slot):
        try:
            slot = int(slot)
        except (TypeError, ValueError):
            raise ValueError("slot must be 1..{}".format(PER_PLAYER_PRESET_SLOTS))
        with _registry_lock:
            rec = _players.get(pid)
            if rec is None:
                raise ValueError("unknown player id")
            before = rec.get("presets") or []
            after = [p for p in before
                     if isinstance(p, dict) and int(p.get("slot") or 0) != slot]
            rec["presets"] = after
        self._sync_async()
        return {"ok": True}

    # ----- Group presets ---------------------------------------------------

    def api_list_groups(self):
        with _registry_lock:
            groups = [dict(r) for r in _by_num(_groups)]
        for g in groups:
            g["index"] = g["num"]
        return {"ok": True, "groups": groups}

    def api_add_group(self, body):
        name = (body.get("name") or "").strip()
        master = (body.get("master") or "").strip()
        members_raw = body.get("members") or []
        if not name:
            raise ValueError("name required")
        if not master:
            raise ValueError("master required")
        if not isinstance(members_raw, list):
            raise ValueError("members must be a list of player ids")
        # Validate every player id exists in the registry, else the group
        # would be impossible to dispatch. Strip the master from members
        # automatically (no point sending it x-rincon:<itself>).
        with _registry_lock:
            known = set(_players.keys())
            for pid in [master] + list(members_raw):
                if pid not in known:
                    raise ValueError("unknown player id: {}".format(pid))
            members = [m for m in members_raw if m != master]
            gid = _new_id("g_", _groups)
            rec = {"id": gid, "name": name, "master": master, "members": members}
            _groups[gid] = rec
            _assign_nums(_groups)
        self._sync_async()
        return {"ok": True, "group": rec}

    def api_update_group(self, gid, body):
        with _registry_lock:
            cur = _groups.get(gid)
            if cur is None:
                raise ValueError("unknown group id")
            rec = dict(cur)      # validate on a copy, commit at the end
            known = set(_players.keys())
            if "name" in body:
                v = (body["name"] or "").strip()
                if not v:
                    raise ValueError("name cannot be empty")
                rec["name"] = v
            if "master" in body:
                m = (body["master"] or "").strip()
                if not m:
                    raise ValueError("a group needs a master player")
                if m not in known:
                    raise ValueError("unknown player id: {}".format(m))
                rec["master"] = m
            members = rec.get("members") or []
            if "members" in body:
                members = body["members"] or []
                if not isinstance(members, list):
                    raise ValueError("members must be a list")
                for pid in members:
                    if pid not in known:
                        raise ValueError("unknown player id: {}".format(pid))
            # Re-filter also when only the master changed: the new master
            # may have been a member, and must not be joined to itself.
            seen = set()
            rec["members"] = [m for m in members
                              if m != rec.get("master") and not (m in seen or seen.add(m))]
            if "index" in body:
                _set_num(_groups, cur, body["index"])
                rec["num"] = cur["num"]
            cur.clear()
            cur.update(rec)
            rec = cur
        self._sync_async()
        return {"ok": True, "group": rec}

    def api_remove_group(self, gid):
        with _registry_lock:
            removed = _groups.pop(gid, None)
        if removed is None:
            raise ValueError("unknown group id")
        self._sync_async()
        return {"ok": True}

    def api_get_cloud(self):
        with _registry_lock:
            now = time.time()
            expires_in = max(0, int(_cloud.get("expiresAt", 0) - now)) if _cloud.get("accessToken") else 0
            return {
                "ok": True,
                "cloud": {
                    "clientId": _cloud.get("clientId", ""),
                    "clientSecretSet": bool(_cloud.get("clientSecret")),
                    "redirectBase": _cloud.get("redirectBase", ""),
                    "authorized": _cloud_authorized(),
                    "expiresIn": expires_in,
                },
            }

    def api_get_player_defaults(self):
        with _registry_lock:
            return {"ok": True, "defaults": dict(_player_defaults)}

    def api_set_player_defaults(self, body):
        """Update the per-player tunable defaults. Each field is optional;
        missing fields keep their current value. Numeric fields are
        clamped to the same lower bounds the Player module enforces so
        a bad UI value can't break the integration."""
        with _registry_lock:
            # Checked before anything changes: a sound removed in another
            # tab must not leave the other fields of this save half-applied.
            for kind, key in ALARM_SOUND_KEYS:
                if key in body:
                    sid = body[key] or ""
                    # A sound that is gone may stay chosen (saved before it was
                    # lost: the alarm plays the built-in whoop meanwhile);
                    # choosing one that is not there is refused.
                    if not isinstance(sid, str) or (sid and sid not in _sounds
                                                    and sid != _player_defaults.get(key)):
                        raise ValueError("unknown {} sound (removed?) - reload the page".format(kind))
                    if kind == "test" and sid == BUILTIN_WHOOP_ID:
                        # A test message must not sound like the alarm.
                        raise ValueError("the slow whoop cannot be the test sound")
            if "alarmAfter" in body and body["alarmAfter"] not in ALARM_AFTER:
                raise ValueError("alarmAfter must be one of: " + ", ".join(ALARM_AFTER))
            if "pollInterval" in body:
                try:
                    _player_defaults["pollInterval"] = max(10, int(body["pollInterval"] or 0) or 60)
                except (TypeError, ValueError):
                    raise ValueError("pollInterval must be a number")
            if "subTimeout" in body:
                try:
                    _player_defaults["subTimeout"] = max(60, int(body["subTimeout"] or 0) or 1800)
                except (TypeError, ValueError):
                    raise ValueError("subTimeout must be a number")
            if "httpTimeout" in body:
                try:
                    _player_defaults["httpTimeout"] = max(2, int(body["httpTimeout"] or 0) or 5)
                except (TypeError, ValueError):
                    raise ValueError("httpTimeout must be a number")
            if "callbackBase" in body:
                _player_defaults["callbackBase"] = (body["callbackBase"] or "").strip().rstrip("/")
            if "marqueeMaxLength" in body:
                try:
                    v = int(body["marqueeMaxLength"] or 0)
                except (TypeError, ValueError):
                    raise ValueError("marqueeMaxLength must be a number")
                # 0 disables marquee entirely. Any positive value
                # enables scrolling for outputs that exceed it; floor
                # at 4 so the visible window is wide enough to read.
                _player_defaults["marqueeMaxLength"] = 0 if v <= 0 else max(4, v)
            if "alarmVolume" in body:
                try:
                    v = int(body["alarmVolume"] or 0)
                except (TypeError, ValueError):
                    raise ValueError("alarmVolume must be a number")
                _player_defaults["alarmVolume"] = _alarm_volume(v)
            for _kind, key in ALARM_SOUND_KEYS:
                if key in body:
                    _player_defaults[key] = body[key] or ""
            if "alarmAfter" in body:
                _player_defaults["alarmAfter"] = body["alarmAfter"]
        self._sync_async()
        return {"ok": True, "defaults": dict(_player_defaults)}

    # ----- Sounds library --------------------------------------------------

    def api_list_sounds(self):
        _ensure_builtin_sounds()
        with _registry_lock:
            sorted_sounds = [r for r in _by_num(_sounds) if not r.get("_writing")]
        out = []
        for rec in sorted_sounds:
            pub = _public_sound(rec)
            pub["index"] = rec["num"]
            out.append(pub)
        return {"ok": True, "sounds": out, "maxBytes": MAX_SOUND_BYTES,
                "usedBytes": _uploaded_sound_bytes(), "maxTotalBytes": MAX_SOUNDS_TOTAL_BYTES,
                "missing": sum(1 for x in out if x.get("missing"))}

    def api_add_sound(self, body):
        """Upload a sound. ``body`` is JSON with:
            - name      (string, required)
            - filename  (string, optional — used in the public URL)
            - mime      (string, optional — defaults to audio/wav)
            - data_b64  (string, required — base64-encoded audio bytes)
        Rejects payloads bigger than MAX_SOUND_BYTES so a runaway upload
        can't blow the retentive-store budget."""
        import base64 as _b64
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("name required")
        b64 = body.get("data_b64") or ""
        if not b64:
            raise ValueError("data_b64 required")
        try:
            data = _b64.b64decode(b64, validate=False)
        except Exception:
            raise ValueError("data_b64 is not valid base64")
        if not data:
            raise ValueError("data_b64 decoded to zero bytes")
        if len(data) > MAX_SOUND_BYTES:
            raise ValueError(
                "audio exceeds {} bytes".format(MAX_SOUND_BYTES)
            )
        mime = _sniff_audio_mime(data)
        if not mime:
            raise ValueError("not an audio file Sonos can play "
                             "(MP3, WAV, AAC/M4A, OGG or FLAC)")
        filename = (body.get("filename") or "").strip() or (name + ".bin")
        # The filename ends up in the URL the speaker fetches; keep it
        # to plain characters (the id in the path keeps it unique).
        filename = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)[:80] or "sound"
        sha = hashlib.sha256(data).hexdigest()
        restore = body.get("restoreId") or ""
        with _registry_lock:
            # A sound whose file was lost, uploaded again (its row's
            # "Upload again", or under its name), keeps its id and number
            # (and its place in the Alarm section).
            if restore:
                lost = _sounds.get(restore)
                if lost is None or not lost.get("missing") or lost.get("_writing"):
                    raise ValueError("that sound is not missing (reload the page)")
            else:
                lost = next((r for r in _sounds.values() if r.get("missing") and not r.get("_writing")
                             and (r.get("name") or "").lower() == name.lower()), None)
            used = _uploaded_sound_bytes()
            if used + len(data) > MAX_SOUNDS_TOTAL_BYTES:
                raise ValueError(
                    "total uploaded audio would exceed {} bytes; "
                    "remove a sound first".format(MAX_SOUNDS_TOTAL_BYTES)
                )
            sid = lost["id"] if lost else _new_id("snd_", _sounds)
            if not lost:
                # Hold the id while the file is written (outside the lock).
                _sounds[sid] = {"id": sid, "name": name, "filename": filename, "mime": mime,
                                "source": "uploaded", "size": len(data), "sha256": sha,
                                "_data": b"", "missing": True, "_writing": True}
                _assign_nums(_sounds)
        # The file first, the registry after: a restart in between leaves
        # at most a file nobody refers to, never a sound without its file.
        try:
            _write_sound_file(sid, data)
        except OSError as exc:
            with _registry_lock:
                if not lost and _sounds.get(sid, {}).get("_writing"):
                    _sounds.pop(sid, None)
            raise ValueError("the HomeServer did not let the Admin save the file ({})".format(
                exc.strerror or exc))
        with _registry_lock:
            rec = _sounds.get(sid)
            if rec is None:                     # removed meanwhile
                _remove_sound_file(sid)
                raise ValueError("the sound was removed while it was uploading")
            rec.update(name=name, filename=filename, mime=mime, source="uploaded",
                       size=len(data), sha256=sha, _data=data)
            rec.pop("missing", None)
            rec.pop("_writing", None)
            pub = _public_sound(rec)
        self._sync_async()
        return {"ok": True, "sound": pub}

    def api_update_sound(self, sid, body):
        with _registry_lock:
            rec = _sounds.get(sid)
            if rec is None:
                raise ValueError("unknown sound id")
            if rec.get("source") == "builtin":
                raise ValueError("the built-in sound cannot be changed")
            name = None
            if "name" in body:
                name = (body["name"] or "").strip()
                if not name:
                    raise ValueError("name cannot be empty")
            if "index" in body:
                _set_num(_sounds, rec, body["index"])   # last check that can fail
            if name is not None:
                rec["name"] = name
        self._sync_async()
        return {"ok": True, "sound": _public_sound(rec)}

    def api_remove_sound(self, sid):
        with _registry_lock:
            if (_sounds.get(sid) or {}).get("source") == "builtin":
                raise ValueError("the built-in sound cannot be removed")
            removed = _sounds.pop(sid, None)
            for _kind, key in ALARM_SOUND_KEYS:
                if removed is not None and _player_defaults.get(key) == sid:
                    # No dangling reference: the Alarm section then shows
                    # "None" (a warning for the alarm sound), the Player
                    # blocks ALARM_NO_SOUND (a drill: the alarm sound).
                    _player_defaults[key] = ""
        if removed is None:
            raise ValueError("unknown sound id")
        _remove_sound_file(sid)
        self._sync_async()
        return {"ok": True}

    def api_set_cloud(self, body):
        with _registry_lock:
            if "clientId" in body:
                _cloud["clientId"] = (body["clientId"] or "").strip()
            if "clientSecret" in body:
                _cloud["clientSecret"] = (body["clientSecret"] or "").strip()
            if "redirectBase" in body:
                _cloud["redirectBase"] = (body["redirectBase"] or "").rstrip("/")
        self._sync_async()
        return {"ok": True}

    def oauth_start_params(self):
        with _registry_lock:
            if not (_cloud.get("clientId") and _cloud.get("clientSecret") and _cloud.get("redirectBase")):
                return None
            return {
                "client_id": _cloud["clientId"],
                "response_type": "code",
                "state": new_oauth_state(),
                "scope": "playback-control-all",
                "redirect_uri": _cloud["redirectBase"].rstrip("/") + "/oauth/callback",
            }

    def oauth_exchange(self, code):
        with _registry_lock:
            client_id = _cloud.get("clientId", "")
            client_secret = _cloud.get("clientSecret", "")
            redirect_uri = _cloud.get("redirectBase", "").rstrip("/") + "/oauth/callback"
        if not (client_id and client_secret and redirect_uri):
            return False, "cloud not configured"
        try:
            resp = requests.post(
                SONOS_TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                auth=(client_id, client_secret),
                timeout=10,
            )
        except requests.exceptions.RequestException as exc:
            return False, "network error: {}".format(exc)
        if resp.status_code >= 400:
            return False, "Sonos rejected: HTTP {} {}".format(resp.status_code, resp.text[:200])
        try:
            data = resp.json()
        except ValueError:
            return False, "Sonos response not JSON"
        access = data.get("access_token", "")
        refresh = data.get("refresh_token", "")
        expires_in = int(data.get("expires_in", 0))
        if not access:
            return False, "no access_token in response"
        with _registry_lock:
            _cloud["accessToken"] = access
            _cloud["refreshToken"] = refresh
            _cloud["expiresAt"] = time.time() + expires_in
        # Update outputs + persist the new tokens.
        self._sync_async()
        return True, "Sonos Cloud authorized for {} seconds".format(expires_in)


# ---------------------------------------------------------------------------
# Public helpers other LBS modules can call (via direct attribute access on
# this module's globals).
# ---------------------------------------------------------------------------

__all__ = [
    "LogicModule",
    "resolve_host",
    "get_station_uri",
    "discover_and_merge",
]
