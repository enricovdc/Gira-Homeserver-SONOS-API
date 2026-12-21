"""LBS 22002 - Sonos Sound Enhancement.

Optional per-player companion to LBS 22000. Adds the sound-tuning
controls that aren't worth carrying on every Player block: bass /
treble, loudness, soundbar EQ (NightMode + DialogMode), crossfade,
and the sleep timer. Drop one instance onto the canvas for any
speaker that needs the extras; leave it off for kitchens and
bedrooms that just want play/pause/volume.

Pure polling — no UPnP subscriptions. These settings don't change
second-by-second; refreshing them on the same Tick cadence as the
Player block (default 60 s) is plenty. Keeps the module small and
avoids a second NOTIFY listener on top of the one LBS 22000 already
runs.
"""

import http.client
import math
import random
import re
import socket
import sys
import threading
import time
import urllib.parse
import zlib


# ---------------------------------------------------------------------------
# SOAP envelopes — all use existing AVTransport and RenderingControl paths,
# same as LBS 22000. No new services involved.
# ---------------------------------------------------------------------------

ENV_GET_BASS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetBass xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID></u:GetBass></s:Body></s:Envelope>"
)
ENV_SET_BASS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetBass xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><DesiredBass>{val}</DesiredBass>"
    "</u:SetBass></s:Body></s:Envelope>"
)
ENV_GET_TREBLE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetTreble xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID></u:GetTreble></s:Body></s:Envelope>"
)
ENV_SET_TREBLE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetTreble xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><DesiredTreble>{val}</DesiredTreble>"
    "</u:SetTreble></s:Body></s:Envelope>"
)
ENV_GET_LOUDNESS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetLoudness xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel></u:GetLoudness></s:Body></s:Envelope>"
)
ENV_SET_LOUDNESS = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetLoudness xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel>"
    "<DesiredLoudness>{val}</DesiredLoudness></u:SetLoudness></s:Body></s:Envelope>"
)
# EQ is Sonos's bucket for soundbar-specific tweaks. EQType picks the
# bucket — NightMode (loudness compression for late TV) or
# DialogLevel (speech enhance). Non-soundbar players reject these
# with a SOAP fault; the module catches that and tags LastError.
ENV_GET_EQ = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetEQ xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><EQType>{eq}</EQType></u:GetEQ></s:Body></s:Envelope>"
)
ENV_SET_EQ = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetEQ xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><EQType>{eq}</EQType>"
    "<DesiredValue>{val}</DesiredValue></u:SetEQ></s:Body></s:Envelope>"
)
ENV_GET_CROSSFADE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetCrossfadeMode xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetCrossfadeMode></s:Body></s:Envelope>"
)
ENV_SET_CROSSFADE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetCrossfadeMode xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><CrossfadeMode>{val}</CrossfadeMode>"
    "</u:SetCrossfadeMode></s:Body></s:Envelope>"
)
ENV_GET_SLEEP_REMAINING = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetRemainingSleepTimerDuration '
    'xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetRemainingSleepTimerDuration></s:Body></s:Envelope>"
)
ENV_CONFIGURE_SLEEP = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:ConfigureSleepTimer xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID>"
    "<NewSleepTimerDuration>{duration}</NewSleepTimerDuration>"
    "</u:ConfigureSleepTimer></s:Body></s:Envelope>"
)
# AVTransport SetAVTransportURI — used to switch a soundbar into TV
# input mode (URI scheme x-sonos-htastream:<UUID>:spdif) and the
# subsequent Play. The Player block has the same envelope; duplicated
# here to keep this LBS self-contained.
ENV_SET_URI = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID><CurrentURI>{uri}</CurrentURI>"
    "<CurrentURIMetaData></CurrentURIMetaData></u:SetAVTransportURI>"
    "</s:Body></s:Envelope>"
)
ENV_PLAY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    '<s:Body><u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    '<InstanceID>0</InstanceID><Speed>1</Speed></u:Play></s:Body></s:Envelope>'
)
ENV_GET_MEDIA = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetMediaInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetMediaInfo></s:Body></s:Envelope>"
)

# DeviceProperties — LED state on/off. Sonos accepts the literal
# strings "On" / "Off" (capitalised) in DesiredLEDState.
ENV_GET_LED = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetLEDState xmlns:u="urn:schemas-upnp-org:service:DeviceProperties:1">'
    "</u:GetLEDState></s:Body></s:Envelope>"
)
ENV_SET_LED = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetLEDState xmlns:u="urn:schemas-upnp-org:service:DeviceProperties:1">'
    "<DesiredLEDState>{val}</DesiredLEDState></u:SetLEDState></s:Body></s:Envelope>"
)

ENV_GET_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID><Channel>Master</Channel></u:GetVolume></s:Body></s:Envelope>"
)

# GroupRenderingControl — only the group coordinator accepts these.
# Non-coordinators return a SOAP fault that surfaces as LastError.
ENV_GET_GROUP_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetGroupVolume xmlns:u="urn:schemas-upnp-org:service:GroupRenderingControl:1">'
    "<InstanceID>0</InstanceID></u:GetGroupVolume></s:Body></s:Envelope>"
)
ENV_SNAPSHOT_GROUP_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SnapshotGroupVolume xmlns:u="urn:schemas-upnp-org:service:GroupRenderingControl:1">'
    "<InstanceID>0</InstanceID></u:SnapshotGroupVolume></s:Body></s:Envelope>"
)
ENV_SET_GROUP_VOLUME = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetGroupVolume xmlns:u="urn:schemas-upnp-org:service:GroupRenderingControl:1">'
    "<InstanceID>0</InstanceID><DesiredVolume>{val}</DesiredVolume>"
    "</u:SetGroupVolume></s:Body></s:Envelope>"
)

# RenderingControl room calibration (Trueplay). Set toggles whether
# the player applies its stored Trueplay calibration; the actual
# calibration is run from the iOS app and cannot be triggered from
# the local API.
ENV_GET_ROOM_CAL = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:GetRoomCalibrationStatus '
    'xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID></u:GetRoomCalibrationStatus></s:Body></s:Envelope>"
)
ENV_SET_ROOM_CAL = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
    '<s:Body><u:SetRoomCalibrationStatus '
    'xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
    "<InstanceID>0</InstanceID>"
    "<RoomCalibrationEnabled>{val}</RoomCalibrationEnabled>"
    "</u:SetRoomCalibrationStatus></s:Body></s:Envelope>"
)


SERVICE_PATHS = {
    "AVTransport":           "/MediaRenderer/AVTransport/Control",
    "RenderingControl":      "/MediaRenderer/RenderingControl/Control",
    "DeviceProperties":      "/DeviceProperties/Control",
    "GroupRenderingControl": "/MediaRenderer/GroupRenderingControl/Control",
}
SERVICE_TYPES = {
    "AVTransport":           "urn:schemas-upnp-org:service:AVTransport:1",
    "RenderingControl":      "urn:schemas-upnp-org:service:RenderingControl:1",
    "DeviceProperties":      "urn:schemas-upnp-org:service:DeviceProperties:1",
    "GroupRenderingControl": "urn:schemas-upnp-org:service:GroupRenderingControl:1",
}


# ---------------------------------------------------------------------------
# Pure helpers — testable in isolation, no framework dependency.
# ---------------------------------------------------------------------------

def to_str(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("iso-8859-15")
        except Exception:
            return value.decode("utf-8", errors="replace")
    return str(value)


def to_iso_bytes(value):
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return str(value).encode("iso-8859-15", "replace")


def extract_response_field(body, field):
    m = re.search(r"<{f}>([^<]*)</{f}>".format(f=re.escape(field)), body)
    return m.group(1) if m else None


def _xml_text(resp):
    """Body of an XML answer as text. A Sonos sends UTF-8; an answer
    without a charset in its Content-Type is decoded as Latin-1 by
    requests, which garbled every accented letter."""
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


def extract_soap_fault_code(body):
    m = re.search(r"<errorCode>(\d+)</errorCode>", body)
    return m.group(1) if m else None


def _number(value):
    """An input value as a float, or None for NaN, infinity or a
    non-number. A DPT 14 telegram can carry NaN or infinity, and int()
    of them raised in on_calc - for VolStep on every later telegram."""
    try:
        f = float(value if value is not None else 0)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def minutes_to_duration(minutes):
    """Convert integer minutes to Sonos's HH:MM:SS string. Empty
    string cancels the sleep timer per the AVTransport contract."""
    try:
        m = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return ""
    if m <= 0:
        return ""
    # Sonos accepts 0..23:59:59 only; "24:00:00" or "1666:40:00" makes
    # ConfigureSleepTimer fail. Clamp to the longest valid timer.
    m = min(m, 23 * 60 + 59)
    h, rem = divmod(m, 60)
    return "{:02d}:{:02d}:00".format(h, rem)


def duration_to_seconds(s):
    """Parse Sonos's HH:MM:SS duration into total seconds. Returns 0
    for empty / missing values (= no sleep timer active)."""
    if not s:
        return 0
    parts = s.strip().split(":")
    if len(parts) != 3:
        return 0
    try:
        h, m, sec = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return 0
    return h * 3600 + m * 60 + sec


def clamp(value, lo, hi):
    """Rounded, not truncated: a DPT 5.001 group address delivers a
    percentage like 32.94 for the 33 the speaker reported, and int()
    turned that echo into a new command (33 -> 32)."""
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        v = 0
    return max(lo, min(hi, v))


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


# ---------------------------------------------------------------------------
# Cross-LBS lookups — discover the Admin module's helpers via sys.modules.
# Same pattern LBS 22000 uses to find the Admin.
# ---------------------------------------------------------------------------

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


def resolve_host_spec(spec):
    """Map a Host input value (IP / MAC / name / UUID) to a usable
    IP. Asks the Admin LBS's resolve_host when present; otherwise
    only IP literals work."""
    if not spec:
        return ""
    spec = str(spec).strip()
    if _is_ip_literal(spec):
        return spec
    for mod in _admin_modules(spec):
        fn = getattr(mod, "resolve_host", None)
        if callable(fn):
            try:
                r = fn(spec)
                if r:
                    return r
            except Exception:
                pass
    return ""


def _admin_player_record(spec):
    """Return the Admin's full player record (with ``uuid`` field) for
    the given Host spec, or None when Admin isn't loaded. Needed to
    build the TV-stream URI (`x-sonos-htastream:<UUID>:spdif`) and to
    show "this player is a slave" when GroupVolume calls are
    rejected."""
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


def _admin_player_tunables(spec):
    """Effective per-player tunables — same lookup pattern LBS 22000
    uses. Returns ``{}`` when Admin isn't loaded; `_reload_config`
    then uses hard-coded floors."""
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
    """Pull the Admin's project-wide defaults — kept for tests that
    exercise the global-fallback layer directly."""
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
    - At most MAX_PENDING commands wait; beyond that the oldest is
      dropped (an offline speaker can't absorb a flood anyway).
    - The worker exits after IDLE_EXIT_S without work and is restarted
      on the next command, so idle blocks hold no thread.
    """

    MAX_PENDING = 20
    IDLE_EXIT_S = 60.0

    def __init__(self, run, name, on_drop=None):
        self._run = run
        self._name = name
        self._on_drop = on_drop
        self._cv = threading.Condition()
        self._q = []          # [(key, fn)]
        self._thread = None
        self.dropped = 0

    def submit(self, fn, key=None):
        dropped = False
        with self._cv:
            if key is not None:
                self._q = [item for item in self._q if item[0] != key]
            if len(self._q) >= self.MAX_PENDING:
                self._q.pop(0)
                self.dropped += 1
                dropped = True
            self._q.append((key, fn))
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
                _key, fn = self._q.pop(0)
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
        self._serial = _SerialRunner(self._run_safely, "sonos-sound-cmd")
        self._tick_lock = threading.Lock()
        # Host generation: +1 whenever the Host input names another
        # speaker. Work started for the old one (a poll, a command in
        # flight) carries its generation in _tls and its results are
        # dropped instead of landing on the new room's outputs.
        self._gen = 0
        self._tls = threading.local()
        self._repoll = False

        self._host_spec = ""
        self._host = ""
        self._poll_interval_s = 60
        self._http_timeout_s = 5
        self._online = False

        # Last-applied values for the value-driven inputs. Used to
        # decide whether a new on_calc dispatch is needed.
        self._last_bass = None
        self._last_treble = None
        self._last_loudness = None
        self._last_night = None
        self._last_dialog = None
        self._last_crossfade = None
        self._last_sleep_remaining = -1
        self._last_tv_mode = None
        self._last_led = None
        self._error_at = 0.0  # monotonic time LastError was last set; 0 = clear
        self._last_battery_pct = None
        self._last_battery_charging = None
        self._last_group_volume = None
        self._last_surround_enable = None
        self._last_surround_level = None
        self._last_sub_enable = None
        self._last_sub_gain = None
        self._last_trueplay = None
        self._last_trueplay_avail = None
        self._uuid = ""
        # RINCON of the group coordinator while this speaker is a group
        # member (from GetMediaInfo), else "".
        self._group_master = ""
        self._peer_cache = {}     # ip -> (uuid, monotonic time verified)
        # Things this speaker does not have, so the poll stops asking
        # every tick (a plain speaker refused 6 soundbar/sub EQ reads
        # and the battery request on every poll — a third of the
        # traffic with 100+ Sound blocks). EQ types are retried now and
        # then: a Sub can be added later.
        self._no_battery = None     # poll number of the last 404
        self._eq_unsupported = {}   # EQType -> poll number when refused
        self._poll_no = 0
        # IP whose UDN was last confirmed to be this block's speaker.
        self._last_verified_host = ""
        self._verified_at = 0.0
        # Ticks in a row the Admin had no address for the Host spec.
        self._unresolved_ticks = 0
        # Input name -> value requested but not yet confirmed. Echo
        # suppression compares against this first: Bass 0 -> 5 -> 0
        # while the 5 is still queued must send the 0 as well.
        self._pending = {}

    # ----- HSL3 entry points -----------------------------------------------

    def on_init(self, inputs, store):
        self.debug = self.fw.create_debug_section()
        self.debug.set("Polls", 0)
        self.debug.set("Last error", "-")
        self._reload_config(inputs)
        # First tick shortly after startup so outputs populate quickly,
        # spread at random: with many Sound blocks a fixed delay made
        # all of them poll in the same second at boot and — with equal
        # intervals — every interval after that.
        self.fw.set_timer("Tick", 5 + random.randint(0, min(60, self._poll_interval_s)))
        self._report_block()

    def on_calc(self, inputs):
        old_spec = self._host_spec
        self._reload_config(inputs)
        if self._host_spec != old_spec and old_spec:
            self._forget_speaker()
        if not self._host:
            self._write_error("NO_HOST_CONFIGURED")
            return

        # Each input dispatches on any change of value. Bass / Treble
        # are signed integers clamped to -10..10; the others are
        # 0/1 booleans; sleep timer is minutes (0 cancels).
        #
        # Each value-driven input checks the last-known player state
        # before dispatching SOAP. This prevents KNX-feedback loops
        # when the integrator wires the matching status output to the
        # same group address as the input — a typical Gira QuadClient
        # slider/switch widget pattern.
        def want(key, val, last):
            """True when ``val`` must be sent. Compare against the value
            still on its way to the speaker, if any, else against the
            last confirmed one (KNX feedback-loop suppression)."""
            ref = self._pending.get(key, last)
            if val == ref:
                return False
            self._pending[key] = val
            return True

        def send(key, val, fn):
            def run(v=val):
                try:
                    fn(v)
                finally:
                    self._ctx(self._command_done, (key, v))
            self._run_serial(key, run)

        def changed_num(key):
            # NaN / infinity (a DPT 14 telegram can carry them) is no
            # value: clamp() made it 0, so a bad telegram on
            # SetGroupVolume silenced the room.
            return inputs[key].changed and _number(inputs[key].value) is not None

        if changed_num("SetBass"):
            val = clamp(inputs["SetBass"].value, -10, 10)
            if want("SetBass", val, self._last_bass):
                send("SetBass", val, self._action_set_bass)
        if changed_num("SetTreble"):
            val = clamp(inputs["SetTreble"].value, -10, 10)
            if want("SetTreble", val, self._last_treble):
                send("SetTreble", val, self._action_set_treble)
        if inputs["SetLoudness"].changed:
            on = 1 if inputs["SetLoudness"].value else 0
            if want("SetLoudness", on, self._last_loudness):
                send("SetLoudness", on, self._action_set_loudness)
        if inputs["SetNightMode"].changed:
            on = 1 if inputs["SetNightMode"].value else 0
            if want("SetNightMode", on, self._last_night):
                send("SetNightMode", on, lambda v:
                     self._action_set_eq("NightMode", v, "NIGHTMODE_UNSUPPORTED"))
        if inputs["SetDialogMode"].changed:
            on = 1 if inputs["SetDialogMode"].value else 0
            if want("SetDialogMode", on, self._last_dialog):
                send("SetDialogMode", on, lambda v:
                     self._action_set_eq("DialogLevel", v, "DIALOGMODE_UNSUPPORTED"))
        if inputs["SetCrossfade"].changed:
            on = 1 if inputs["SetCrossfade"].value else 0
            if want("SetCrossfade", on, self._last_crossfade):
                send("SetCrossfade", on, self._action_set_crossfade)
        if inputs["SetSleepTimer"].changed:
            # Sleep timer doesn't have a directly-matching status
            # output (SleepTimerRemaining is seconds, input is
            # minutes), so we always dispatch — no loop risk.
            mins = int(_number(inputs["SetSleepTimer"].value) or 0)
            self._run_serial("SetSleepTimer", lambda m=mins: self._action_set_sleep_timer(m))
        # TV input — rising edge only. Engaging the soundbar's
        # physical TV input is a "now" action; reverting to music is
        # handled by triggering a music preset on LBS 22000.
        if inputs["SetTVMode"].changed and inputs["SetTVMode"].value != 0:
            self._run_serial("SetTVMode", self._action_switch_tv_mode)
        if inputs["SetLED"].changed:
            on = 1 if inputs["SetLED"].value else 0
            if want("SetLED", on, self._last_led):
                send("SetLED", on, self._action_set_led)
        if changed_num("SetGroupVolume"):
            v = clamp(inputs["SetGroupVolume"].value, 0, 100)
            if want("SetGroupVolume", v, self._last_group_volume):
                send("SetGroupVolume", v, self._action_set_group_volume)
        if inputs["SetSurroundEnable"].changed:
            on = 1 if inputs["SetSurroundEnable"].value else 0
            if want("SetSurroundEnable", on, self._last_surround_enable):
                send("SetSurroundEnable", on, lambda v:
                     self._action_set_eq("SurroundEnable", v, "SURROUND_UNSUPPORTED"))
        if changed_num("SetSurroundLevel"):
            v = clamp(inputs["SetSurroundLevel"].value, -15, 15)
            if want("SetSurroundLevel", v, self._last_surround_level):
                send("SetSurroundLevel", v, lambda x:
                     self._action_set_eq("SurroundLevel", x, "SURROUND_UNSUPPORTED"))
        if inputs["SetSubEnable"].changed:
            on = 1 if inputs["SetSubEnable"].value else 0
            if want("SetSubEnable", on, self._last_sub_enable):
                send("SetSubEnable", on, lambda v:
                     self._action_set_eq("SubEnable", v, "SUB_UNSUPPORTED"))
        if changed_num("SetSubGain"):
            v = clamp(inputs["SetSubGain"].value, -15, 15)
            if want("SetSubGain", v, self._last_sub_gain):
                send("SetSubGain", v, lambda x:
                     self._action_set_eq("SubGain", x, "SUB_UNSUPPORTED"))
        if inputs["SetTrueplay"].changed:
            on = 1 if inputs["SetTrueplay"].value else 0
            if want("SetTrueplay", on, self._last_trueplay):
                send("SetTrueplay", on, self._action_set_trueplay)

    # Input -> (state attribute, output, output type), to re-send the
    # confirmed value after a command was refused.
    _STATE_OF = {
        "SetBass":           ("_last_bass", "Bass", float),
        "SetTreble":         ("_last_treble", "Treble", float),
        "SetLoudness":       ("_last_loudness", "Loudness", int),
        "SetNightMode":      ("_last_night", "NightMode", int),
        "SetDialogMode":     ("_last_dialog", "DialogMode", int),
        "SetCrossfade":      ("_last_crossfade", "Crossfade", int),
        "SetLED":            ("_last_led", "LED", int),
        "SetGroupVolume":    ("_last_group_volume", "GroupVolume", float),
        "SetSurroundEnable": ("_last_surround_enable", "SurroundEnable", int),
        "SetSurroundLevel":  ("_last_surround_level", "SurroundLevel", float),
        "SetSubEnable":      ("_last_sub_enable", "SubEnable", int),
        "SetSubGain":        ("_last_sub_gain", "SubGain", float),
        "SetTrueplay":       ("_last_trueplay", "Trueplay", int),
    }

    def _command_done(self, key, val):
        # A newer value for the same input may already be queued; only
        # clear the marker when this command was the latest one.
        if self._pending.get(key) != val:
            return
        del self._pending[key]
        attr, out, typ = self._STATE_OF.get(key, (None, None, None))
        last = getattr(self, attr, None) if attr else None
        if last is not None and last != val:
            # Refused (unsupported, offline): the group address still
            # shows the requested value; put the real one back.
            self.fw.set_output(out, typ(last))

    def _poll_mark(self, key, marker, val):
        """Apply a polled value or a command result, unless a different
        value for that input is still on its way: a poll may have read
        the speaker just before the command landed, and an older
        command's result (0 -> 5 -> 0: the 5 lands first) published to
        a group address shared with the input would come back as a new
        request and loop forever."""
        if key in self._pending and self._pending[key] != val:
            return
        marker(val)

    def on_timer(self, timer):
        if timer["Tick"].changed:
            # Admin may have started after this block, or the poll
            # interval / timeout was changed in the Admin UI since: a
            # block without wired inputs never runs on_calc again.
            self._reload_tunables()
            self.fw.set_timer("Tick", self._poll_interval_s)
            self._report_block()
            self._run_threaded(self._tick_guarded)

    def _report_block(self):
        """For the Admin's player cards: this block runs, for this speaker."""
        _admin_note_block("sound", self._block_token, self._host_spec,
                          self._host, self._uuid, self._poll_interval_s)

    def _forget_speaker(self):
        """Host now names another speaker (room selector on the Host
        input): nothing learned about the old one may carry over —
        its UUID would send SetTVMode to the old room, and its cached
        values would suppress commands and output updates."""
        self._gen += 1
        self._repoll = True
        self._uuid = ""
        self._last_verified_host = ""
        self._unresolved_ticks = 0
        self._group_master = ""
        self._no_battery = None
        self._eq_unsupported = {}
        self._pending.clear()
        # Commands still waiting were meant for the old room.
        self._serial.clear()
        for name in list(vars(self)):
            if name.startswith("_last_") and name != "_last_verified_host":
                setattr(self, name, -1 if name == "_last_sleep_remaining" else None)
        self._mark_online(False)
        self.fw.set_timer("Tick", 1)

    # ----- Config / input reading ------------------------------------------

    def _reload_config(self, inputs):
        self._host_spec = to_str(inputs["Host"].value).strip()
        resolved = resolve_host_spec(self._host_spec)
        self._host = resolved or (self._host_spec if _is_ip_literal(self._host_spec) else "")
        self._reload_tunables()

    def _reload_tunables(self):
        # Tunables come entirely from the Admin (project default
        # plus optional per-player override). No tunable inputs on
        # this block — same model as LBS 22000.
        tunables = _admin_player_tunables(self._host_spec)
        self._poll_interval_s = max(10, int(tunables.get("pollInterval") or 60))
        self._http_timeout_s  = max(2,  int(tunables.get("httpTimeout")  or 5))

    # ----- Worker thread plumbing ------------------------------------------

    def _run_threaded(self, fn):
        t = threading.Thread(target=self._run_safely, args=(fn,), daemon=True)
        t.start()

    def _run_serial(self, key, fn):
        """Ordered, coalesced command execution (see _SerialRunner):
        a dragged Bass slider only sends its final value, in order."""
        gen = self._gen

        def run():
            self._tls.gen = gen
            try:
                fn()
            finally:
                self._tls.gen = None
        self._serial.submit(run, key)

    def _ctx(self, fn, params):
        """run_in_context for a worker's result. Dropped when the Host
        changed since that work started: it is about the old room."""
        gen = getattr(self._tls, "gen", None)
        self.fw.run_in_context(self._if_current, (gen, fn, params))

    def _if_current(self, gen, fn, params):
        if gen is None or gen == self._gen:
            fn(*params)

    def _stale(self):
        gen = getattr(self._tls, "gen", None)
        return gen is not None and gen != self._gen

    def _tick_guarded(self):
        if not self._tick_lock.acquire(blocking=False):
            # Previous poll still busy; don't stack threads. After a
            # Host change the quick re-poll must not be lost: retry
            # shortly (the old poll stops at its next request).
            if self._repoll:
                self.fw.run_in_context(self.fw.set_timer, ("Tick", 2))
            return
        try:
            self._repoll = False
            self._tls.gen = self._gen
            # .cut: a call of this poll to the speaker got no answer in
            # time; the rest of the poll skips it (see _poll_cut).
            self._tls.polling, self._tls.cut = True, False
            self._tick_work()
        finally:
            self._tls.polling = False
            self._tls.gen = None
            self._tick_lock.release()

    def _run_safely(self, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            try:
                self.logger.exception("Sound action failed: %s", exc)
            except Exception:
                pass
            self._ctx(self._write_error, ("EXCEPTION: {}".format(exc),))

    # A verified address is checked again after this long: another
    # speaker can take it over without the old one ever going offline
    # (two speakers swapping DHCP leases between two polls).
    REVERIFY_S = 600.0

    def _verify_host_identity(self, host):
        """Same contract as LBS 22000: True = confirmed or nothing to
        compare, None = could not check, False = positive mismatch (the
        IP now belongs to another Sonos speaker after a DHCP swap)."""
        expected = ""
        rec = _admin_player_record(self._host_spec)
        if rec and rec.get("uuid"):
            expected = rec["uuid"]
        elif self._uuid:
            expected = self._uuid
        elif self._host_spec and self._host_spec.upper().startswith("RINCON_"):
            expected = self._host_spec
        if not expected:
            return True
        udn = self._fetch_udn(host)
        if not udn:
            return None
        return udn == expected

    def _fetch_udn(self, host):
        """RINCON_... from the speaker's device description, or ""."""
        resp = _http("GET", "http://{}:1400/xml/device_description.xml".format(host),
                     timeout=self._http_timeout_s, max_bytes=256 * 1024)
        xml = resp.text if resp is not None and resp.status_code == 200 else ""
        m = re.search(r"<UDN>uuid:([A-Za-z0-9_-]+)</UDN>", xml or "")
        return m.group(1) if m else ""

    def _soap(self, service, action, envelope, host=None):
        if self._stale():
            # Started for the speaker the Host named before: stop.
            return False, "", "STALE"
        if host is not None:
            # Another speaker (the group coordinator), verified by
            # _coordinator_host.
            return self._post(host, service, action, envelope)
        host = self._host
        if self._check_host(host) is False:
            # Never send bass/night mode/TV input to the wrong room.
            return False, "", "HOST_IDENTITY_MISMATCH"
        return self._post(host, service, action, envelope)

    def _check_host(self, host):
        """Identity check of ``host`` unless verified recently. True =
        verified or nothing to compare, False = another speaker answers
        there (the host is cleared), None = could not be checked."""
        if not host:
            return True
        now = time.monotonic()
        if host == self._last_verified_host \
                and now - self._verified_at < self.REVERIFY_S:
            return True
        verdict = self._verify_host_identity(host)
        if verdict is True:
            self._last_verified_host = host
            self._verified_at = now
        elif verdict is False:
            if self._host == host:
                self._host = ""
            self._last_verified_host = ""
        return verdict

    def _poll_cut(self, host):
        """True when this is a poll that already waited out a time limit
        on ``host`` (this block's speaker): every later read would wait
        out one more - fifteen reads after a speaker that hung mid-poll
        kept Online at 1 for minutes."""
        return (getattr(self._tls, "polling", False) and self._tls.cut
                and host == self._host)

    def _note_no_answer(self, host):
        if getattr(self._tls, "polling", False) and host == self._host:
            self._tls.cut = True

    def _post(self, host, service, action, envelope):
        if self._poll_cut(host):
            return False, "", "UNREACHABLE"
        url = "http://{}:1400{}".format(host, SERVICE_PATHS[service])
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": '"{}#{}"'.format(SERVICE_TYPES[service], action),
        }
        resp = _http("POST", url, envelope.encode("utf-8"), headers,
                     timeout=self._http_timeout_s)
        if resp is None:
            self._note_no_answer(host)
            return False, "", "UNREACHABLE"
        body = _xml_text(resp)
        if 200 <= resp.status_code < 300:
            return True, body, ""
        code = extract_soap_fault_code(body) or "HTTP_{}".format(resp.status_code)
        return False, body, code

    def _coordinator_host(self):
        """IP of the group coordinator while this speaker is a group
        member, else None. Sleep timer and crossfade belong to the
        group: a member refuses them, so they go to the coordinator
        (as in the Sonos app). The address comes from the Admin
        registry and is checked against the speaker's UDN (cached 5
        minutes) so a stale entry never hits another room."""
        master = self._group_master
        if not master:
            return None
        rec = _admin_player_record(master) or {}
        ip = rec.get("ip") or ""
        if not ip or ip == self._host:
            return None
        now = time.monotonic()
        hit = self._peer_cache.get(ip)
        if hit and hit[0] == master and now - hit[1] < 300:
            return ip
        if self._fetch_udn(ip) != master:
            self._peer_cache.pop(ip, None)
            return None
        if len(self._peer_cache) > 16:
            self._peer_cache.clear()
        self._peer_cache[ip] = (master, now)
        return ip

    def _refresh_group_master(self):
        """GetMediaInfo: CurrentURI (None when unreadable). Also notes
        the coordinator when this speaker is a group member
        (x-rincon:RINCON_...)."""
        ok, body, _err = self._soap("AVTransport", "GetMediaInfo", ENV_GET_MEDIA)
        if not ok:
            return None
        cur_uri = extract_response_field(body, "CurrentURI") or ""
        m = re.match(r"x-rincon:(RINCON_[A-Za-z0-9]+)", cur_uri)
        if not self._stale():
            self._group_master = m.group(1) if m else ""
        return cur_uri

    def _group_av(self, action, envelope):
        coord = self._coordinator_host()
        if coord:
            return self._soap("AVTransport", action, envelope, host=coord)
        return self._soap("AVTransport", action, envelope)

    def _snapshot_group_volume(self):
        """SnapshotGroupVolume records each room's share of the group
        volume, so SetGroupVolume keeps the balance. Not while the
        rooms are at 0: that snapshot would record equal shares and
        the rooms would come back at the same level. Decided from the
        speaker's live volume, not from the last GroupVolume output
        (one poll late, and stuck at 0 after a "good night" scene)."""
        ok, body, _err = self._soap("RenderingControl", "GetVolume", ENV_GET_VOLUME)
        if ok and (extract_response_field(body, "CurrentVolume") or "").strip() == "0":
            return None         # skipped on purpose
        ok, _b, _err = self._soap("GroupRenderingControl", "SnapshotGroupVolume",
                                  ENV_SNAPSHOT_GROUP_VOLUME)
        return ok

    # ----- Actions (run in worker threads) ---------------------------------

    def _action_set_bass(self, val):
        ok, _b, err = self._soap("RenderingControl", "SetBass", ENV_SET_BASS.format(val=val))
        if ok:
            self._ctx(self._poll_mark, ("SetBass", self._mark_bass, val))
        else:
            self._ctx(self._write_error, (err or "SET_BASS_FAILED",))

    def _action_set_treble(self, val):
        ok, _b, err = self._soap("RenderingControl", "SetTreble", ENV_SET_TREBLE.format(val=val))
        if ok:
            self._ctx(self._poll_mark, ("SetTreble", self._mark_treble, val))
        else:
            self._ctx(self._write_error, (err or "SET_TREBLE_FAILED",))

    def _action_set_loudness(self, on):
        ok, _b, err = self._soap("RenderingControl", "SetLoudness", ENV_SET_LOUDNESS.format(val=on))
        if ok:
            self._ctx(self._poll_mark, ("SetLoudness", self._mark_loudness, on))
        else:
            self._ctx(self._write_error, (err or "SET_LOUDNESS_FAILED",))

    def _action_set_eq(self, eq_type, val, unsupported_label):
        """Soundbar / sub EQ knob — every variant (NightMode,
        DialogLevel, SurroundEnable, SurroundLevel, SubEnable,
        SubGain) goes through the same RenderingControl#SetEQ action,
        keyed on EQType. Players that don't support the requested
        bucket reject with a SOAP fault; we surface a tagged
        LastError instead of pretending it worked so the integrator
        can spot the misconfigured wiring."""
        env = ENV_SET_EQ.format(eq=eq_type, val=val)
        ok, _b, err = self._soap("RenderingControl", "SetEQ", env)
        if not ok:
            # Only a SOAP fault (numeric UPnP error) means "this speaker
            # has no such setting"; offline or wrong-speaker must show
            # as what it is.
            label = unsupported_label if (not err or err.isdigit()) else err
            self._ctx(self._write_error, (label,))
            return
        # Reflect the change on the corresponding output. Lookup by
        # EQType keeps the action body free of per-knob branches.
        marker = {
            "NightMode":      self._mark_night,
            "DialogLevel":    self._mark_dialog,
            "SurroundEnable": self._mark_surround_enable,
            "SurroundLevel":  self._mark_surround_level,
            "SubEnable":      self._mark_sub_enable,
            "SubGain":        self._mark_sub_gain,
        }.get(eq_type)
        if marker is not None:
            key = {"NightMode": "SetNightMode", "DialogLevel": "SetDialogMode"}.get(
                eq_type, "Set" + eq_type)
            self._ctx(self._poll_mark, (key, marker, val))

    def _action_set_crossfade(self, on):
        # Membership as it is now, not as of the last poll: a scene
        # that ungroups this room and sets crossfade at once must not
        # change the group it just left.
        self._refresh_group_master()
        ok, _b, err = self._group_av("SetCrossfadeMode",
                                     ENV_SET_CROSSFADE.format(val=on))
        if ok:
            self._ctx(self._poll_mark, ("SetCrossfade", self._mark_crossfade, on))
        else:
            self._ctx(self._write_error, (err or "SET_CROSSFADE_FAILED",))

    def _action_switch_tv_mode(self):
        """Engage the soundbar's physical TV input. URI is
        ``x-sonos-htastream:<player-UUID>:spdif`` — Sonos accepts this
        on any HT-capable speaker (Beam / Arc / Playbar / Playbase /
        Ray). Non-soundbar players reject with HT_NOT_SUPPORTED or a
        SOAP fault; we surface NO_HT_STREAM on LastError. The reverse
        ("back to music") is achieved by triggering a music preset
        on LBS 22000 — Sonos has no "leave TV mode" action."""
        uuid = self._resolve_uuid()
        if not uuid:
            self._ctx(self._write_error, ("TV_NO_UUID",))
            return
        # The UUID is ASCII-safe (RINCON_xxx) so no XML escaping is
        # needed in the SetAVTransportURI envelope.
        ht_uri = "x-sonos-htastream:{}:spdif".format(uuid)
        env = ENV_SET_URI.replace("{uri}", ht_uri)
        ok, _b, err = self._soap("AVTransport", "SetAVTransportURI", env)
        if not ok:
            self._ctx(self._write_error, (
                "NO_HT_STREAM" if (not err or err.isdigit()) else err,))
            return
        ok, _b, _err = self._soap("AVTransport", "Play", ENV_PLAY)
        if ok:
            self._ctx(self._mark_tv_mode, (1,))

    def _action_set_led(self, on):
        env = ENV_SET_LED.format(val="On" if on else "Off")
        ok, _b, err = self._soap("DeviceProperties", "SetLEDState", env)
        if ok:
            self._ctx(self._poll_mark, ("SetLED", self._mark_led, 1 if on else 0))
        else:
            self._ctx(self._write_error, (err or "SET_LED_FAILED",))

    def _action_set_group_volume(self, val):
        """SetGroupVolume only works on the group coordinator. Slaves
        return a SOAP fault — we tag that as GROUP_NOT_COORDINATOR so
        the integrator knows to wire SetGroupVolume to the matching
        coordinator's LBS 22002 (or to use this player as the master
        of a group preset on LBS 22000)."""
        env = ENV_SET_GROUP_VOLUME.format(val=int(val))
        # SetGroupVolume scales every room by the ratios of the last
        # snapshot; take a fresh one so room volumes changed in the
        # Sonos app since then are respected.
        self._snapshot_group_volume()
        ok, _b, err = self._soap("GroupRenderingControl", "SetGroupVolume", env)
        if ok:
            self._ctx(self._poll_mark, ("SetGroupVolume", self._mark_group_volume, int(val)))
        elif err and err == "701":
            # 701 = "Transition not available" — Sonos returns this
            # when called on a non-coordinator.
            self._ctx(self._write_error, ("GROUP_NOT_COORDINATOR",))
        else:
            self._ctx(self._write_error, (err or "SET_GROUP_VOLUME_FAILED",))

    def _action_set_trueplay(self, on):
        env = ENV_SET_ROOM_CAL.format(val=int(on))
        ok, _b, err = self._soap("RenderingControl", "SetRoomCalibrationStatus", env)
        if ok:
            self._ctx(self._poll_mark, ("SetTrueplay", self._mark_trueplay, 1 if on else 0))
        else:
            self._ctx(self._write_error, (
                "TRUEPLAY_UNAVAILABLE" if (not err or err.isdigit()) else err,))

    def _resolve_uuid(self):
        """Return the player's RINCON UUID. Caches the lookup so
        repeat TV-mode switches don't re-poll the Admin."""
        # The Admin record first, every time: a replaced soundbar under
        # the same room name has a new UUID there.
        rec = _admin_player_record(self._host_spec) or _admin_player_record(self._host)
        if rec and rec.get("uuid"):
            self._uuid = rec["uuid"]
        elif self._uuid:
            return self._uuid
        elif self._host:
            # No Admin record (IP-literal Host, Admin not loaded yet):
            # the speaker names itself in its device description.
            udn = self._fetch_udn(self._host)
            if udn:
                self._uuid = udn
        return self._uuid

    def _action_set_sleep_timer(self, minutes):
        duration = minutes_to_duration(minutes)
        env = ENV_CONFIGURE_SLEEP.replace("{duration}", duration)
        # Fresh membership (see _action_set_crossfade): "ungroup the
        # bedroom + sleep timer" must not stop the living room.
        self._refresh_group_master()
        ok, _b, err = self._group_av("ConfigureSleepTimer", env)
        if ok:
            # Don't update the remaining output here — the next Tick
            # poll will read the actual value Sonos accepted (it may
            # round to a different granularity).
            self._ctx(self._publish_sleep_dispatched, ())
        else:
            self._ctx(self._write_error, (err or "SET_SLEEP_FAILED",))

    # ----- Periodic poll ---------------------------------------------------

    def _tick_work(self):
        # Re-resolve the host on every Tick so DHCP renumbering picked
        # up by the Admin registry takes effect here too.
        if self._host_spec:
            resolved = resolve_host_spec(self._host_spec)
            if resolved and not self._stale():
                if resolved != self._host:
                    self._last_verified_host = ""
                self._host = resolved
                self._unresolved_ticks = 0
            elif (not resolved and self._host and not self._stale()
                    and _admin_modules(self._host_spec)):
                # The Admin no longer knows this name / UUID / MAC (the
                # speaker was removed or renamed, or another one took
                # its address): polling the old address would show
                # whatever stands there now. Twice in a row, so a
                # registry being reloaded does not make it flicker.
                self._unresolved_ticks += 1
                if self._unresolved_ticks >= 2:
                    self._host = ""
                    self._last_verified_host = ""
                    self._ctx(self._write_error, ("NO_HOST_CONFIGURED",))
        if not self._host:
            # Renamed / removed in Admin, or Admin gone: show offline
            # instead of freezing every output at its last value.
            self._ctx(self._mark_online, (False,))
            return
        if self._stale():
            return
        verdict = self._check_host(self._host)
        if verdict is not True:
            # No answer to the device description (None): offline now,
            # instead of after a second deadline on GetBass. Another
            # speaker at this address (False): never poll it.
            if verdict is False:
                self._ctx(self._write_error, ("HOST_IDENTITY_MISMATCH",))
            self._last_verified_host = ""
            self._ctx(self._mark_online, (False,))
            return

        any_ok = False
        self._poll_no += 1
        # Bass / Treble — RenderingControl scalar getters.
        ok, body, err = self._soap("RenderingControl", "GetBass", ENV_GET_BASS)
        if not ok and err in ("UNREACHABLE", "HOST_IDENTITY_MISMATCH"):
            # Don't spend 15 more timeouts on a speaker that is gone
            # (a tick would take minutes and Online would drop late).
            if err == "HOST_IDENTITY_MISMATCH":
                self._ctx(self._write_error, (err,))
            else:
                # It may come back with another speaker's old IP.
                self._last_verified_host = ""
            self._ctx(self._mark_online, (False,))
            return
        if ok:
            any_ok = True
            try:
                v = int(extract_response_field(body, "CurrentBass") or 0)
                self._ctx(self._poll_mark, ("SetBass", self._mark_bass, v))
            except ValueError:
                pass
        ok, body, _err = self._soap("RenderingControl", "GetTreble", ENV_GET_TREBLE)
        if ok:
            any_ok = True
            try:
                v = int(extract_response_field(body, "CurrentTreble") or 0)
                self._ctx(self._poll_mark, ("SetTreble", self._mark_treble, v))
            except ValueError:
                pass
        # Loudness — channel-keyed boolean.
        ok, body, _err = self._soap("RenderingControl", "GetLoudness", ENV_GET_LOUDNESS)
        if ok:
            any_ok = True
            v = 1 if (extract_response_field(body, "CurrentLoudness") == "1") else 0
            self._ctx(self._poll_mark, ("SetLoudness", self._mark_loudness, v))
        # Soundbar EQs — silently skip when not supported (returned by
        # non-soundbar models with a SOAP fault). No LastError on poll
        # failures since the integrator already knows from the
        # NIGHTMODE_UNSUPPORTED tag on the explicit Set call.
        # A setting the speaker refuses shows 0: after a Host change
        # (Arc -> One SL) or a removed Sub it would keep the old value.
        ok, body, err = self._get_eq("NightMode")
        if ok:
            v = 1 if (extract_response_field(body, "CurrentValue") == "1") else 0
            self._ctx(self._poll_mark, ("SetNightMode", self._mark_night, v))
        elif (err or "").isdigit():
            self._ctx(self._poll_mark, ("SetNightMode", self._mark_night, 0))
        ok, body, err = self._get_eq("DialogLevel")
        if ok:
            v = 1 if (extract_response_field(body, "CurrentValue") == "1") else 0
            self._ctx(self._poll_mark, ("SetDialogMode", self._mark_dialog, v))
        elif (err or "").isdigit():
            self._ctx(self._poll_mark, ("SetDialogMode", self._mark_dialog, 0))
        # TV mode — derive from CurrentURI (GetMediaInfo). Soundbars
        # report x-sonos-htastream:... when their physical input is
        # engaged; everything else is music. x-rincon:RINCON_... means
        # this speaker is a group member: group settings (crossfade,
        # sleep timer) are then read from / sent to the coordinator.
        cur_uri = self._refresh_group_master()
        if cur_uri is not None:
            on = 1 if cur_uri.startswith("x-sonos-htastream:") else 0
            self._ctx(self._mark_tv_mode, (on,))
        # Crossfade — AVTransport boolean.
        ok, body, _err = self._group_av("GetCrossfadeMode", ENV_GET_CROSSFADE)
        if ok:
            any_ok = True
            v = 1 if (extract_response_field(body, "CrossfadeMode") == "1") else 0
            self._ctx(self._poll_mark, ("SetCrossfade", self._mark_crossfade, v))
        # Sleep timer remaining — duration string, 0 when no timer
        # active. Polled on every Tick so the countdown moves visibly.
        ok, body, _err = self._group_av(
            "GetRemainingSleepTimerDuration", ENV_GET_SLEEP_REMAINING)
        if ok:
            any_ok = True
            raw = extract_response_field(body, "RemainingSleepTimerDuration") or ""
            self._ctx(self._mark_sleep_remaining, (duration_to_seconds(raw),))

        # LED state — "On"/"Off" string in CurrentLEDState.
        ok, body, _err = self._soap("DeviceProperties", "GetLEDState", ENV_GET_LED)
        if ok:
            v = 1 if (extract_response_field(body, "CurrentLEDState") or "").strip() == "On" else 0
            self._ctx(self._poll_mark, ("SetLED", self._mark_led, v))

        # Battery — only present on portable speakers (Move / Roam).
        # Non-portable hardware returns 404 at /status/batterystatus
        # which we treat as "no battery" and leave outputs at 0.
        pct, charging = self._fetch_battery_status()
        if pct is not None:
            self._ctx(self._mark_battery, (pct, charging))

        # Group volume — works only on the coordinator. Slaves get a
        # SOAP fault; we silently skip the output update so a slave
        # block doesn't flood LastError every Tick.
        # GetGroupVolume reports the volume of the last snapshot, not
        # the current room volumes: refresh it first.
        # Skipped while a SetGroupVolume is pending (it takes its own)
        # and at volume 0 (would flatten the room balance).
        # A group member is skipped (both calls would only fault).
        ok = False
        if not self._group_master:
            snap = True
            if "SetGroupVolume" not in self._pending:
                snap = self._snapshot_group_volume()
            if snap is None:
                # Rooms at 0, no fresh snapshot: the read would be the
                # old level, and as reference it would swallow the
                # morning's SetGroupVolume to that very level.
                self._ctx(self._forget_group_volume, ())
            elif snap:
                ok, body, _err = self._soap("GroupRenderingControl",
                                            "GetGroupVolume", ENV_GET_GROUP_VOLUME)
        if ok:
            try:
                v = int(extract_response_field(body, "CurrentVolume") or 0)
                self._ctx(self._poll_mark, ("SetGroupVolume", self._mark_group_volume, v))
            except ValueError:
                pass

        # Surround / Sub EQ — GetEQ returns CurrentValue 0/1 for
        # *Enable buckets, -15..15 for *Level/*Gain buckets. Same
        # silent-skip approach as the NightMode poll above: a SOAP
        # fault means the player doesn't have the bucket, no point
        # flooding LastError.
        for eq_type, marker in (
            ("SurroundEnable", self._mark_surround_enable),
            ("SurroundLevel",  self._mark_surround_level),
            ("SubEnable",      self._mark_sub_enable),
            ("SubGain",        self._mark_sub_gain),
        ):
            ok, body, err = self._get_eq(eq_type)
            if ok:
                try:
                    v = int(extract_response_field(body, "CurrentValue") or 0)
                    self._ctx(self._poll_mark, ("Set" + eq_type, marker, v))
                except ValueError:
                    pass
            elif (err or "").isdigit():
                self._ctx(self._poll_mark, ("Set" + eq_type, marker, 0))

        # Trueplay — RoomCalibrationEnabled (applied or not) +
        # RoomCalibrationAvailable (whether a calibration profile
        # exists at all on the player).
        ok, body, _err = self._soap("RenderingControl",
                                    "GetRoomCalibrationStatus", ENV_GET_ROOM_CAL)
        if ok:
            en = 1 if (extract_response_field(body, "RoomCalibrationEnabled") == "1") else 0
            av = 1 if (extract_response_field(body, "RoomCalibrationAvailable") == "1") else 0
            self._ctx(self._poll_mark, ("SetTrueplay", self._mark_trueplay, en))
            self._ctx(self._mark_trueplay_avail, (av,))

        # Online flag — set when at least one SOAP responded. A
        # totally unreachable player has every call timing out; one
        # that hung mid-poll (a call cut off) counts as offline too.
        if getattr(self._tls, "cut", False):
            any_ok = False
            self._last_verified_host = ""
        self._ctx(self._mark_online, (any_ok,))
        if self.debug is not None:
            self._ctx(self._inc_poll, ())

    # ----- Output marshalling (runs in node context) -----------------------

    def _mark_online(self, online):
        if online != self._online:
            self._online = bool(online)
            self.fw.set_output("Online", 1 if self._online else 0)
        # LastError is "empty when healthy": a good poll clears it once it
        # has been visible long enough for a visualisation to show it.
        if online and self._error_at and time.monotonic() - self._error_at >= 30:
            self._error_at = 0.0
            if self.debug is not None:
                self.debug.set("Last error", "-")
            self.fw.set_output("LastError", b"")

    def _mark_bass(self, val):
        v = int(val)
        if v != self._last_bass:
            self._last_bass = v
            self.fw.set_output("Bass", float(v))

    def _mark_treble(self, val):
        v = int(val)
        if v != self._last_treble:
            self._last_treble = v
            self.fw.set_output("Treble", float(v))

    def _mark_loudness(self, on):
        v = 1 if on else 0
        if v != self._last_loudness:
            self._last_loudness = v
            self.fw.set_output("Loudness", v)

    def _mark_night(self, on):
        v = 1 if on else 0
        if v != self._last_night:
            self._last_night = v
            self.fw.set_output("NightMode", v)

    def _mark_dialog(self, on):
        v = 1 if on else 0
        if v != self._last_dialog:
            self._last_dialog = v
            self.fw.set_output("DialogMode", v)

    def _mark_crossfade(self, on):
        v = 1 if on else 0
        if v != self._last_crossfade:
            self._last_crossfade = v
            self.fw.set_output("Crossfade", v)

    EQ_RETRY_POLLS = 30

    def _get_eq(self, eq_type):
        """GetEQ, skipped for a type this speaker refused (SOAP fault)
        until EQ_RETRY_POLLS polls have passed."""
        since = self._eq_unsupported.get(eq_type)
        if since is not None and self._poll_no - since < self.EQ_RETRY_POLLS:
            return False, "", "UNSUPPORTED"
        ok, body, err = self._soap("RenderingControl", "GetEQ",
                                   ENV_GET_EQ.format(eq=eq_type))
        if self._stale():
            return False, "", "STALE"
        if ok:
            self._eq_unsupported.pop(eq_type, None)
        elif (err or "").isdigit():
            self._eq_unsupported[eq_type] = self._poll_no
        return ok, body, err

    def _fetch_battery_status(self):
        """Sonos exposes battery info at a plain HTTP endpoint, not
        SOAP. Returns (percent, charging_bool) or (None, None) for
        non-portable hardware (which returns 404 — remembered, so it
        is asked again only every EQ_RETRY_POLLS polls)."""
        if not self._host:
            return None, None
        if self._no_battery is not None \
                and self._poll_no - self._no_battery < self.EQ_RETRY_POLLS:
            return None, None
        host = self._host
        if self._poll_cut(host):
            return None, None
        resp = _http("GET", "http://{}:1400/status/batterystatus".format(host),
                     timeout=self._http_timeout_s, max_bytes=256 * 1024)
        if resp is None:
            self._note_no_answer(host)
            return None, None
        if self._stale():
            return None, None
        if resp.status_code == 404:
            self._no_battery = self._poll_no
            # Was a portable speaker before (Host changed): no battery.
            self._ctx(self._mark_battery, (0, False))
            return None, None
        if resp.status_code != 200:
            return None, None
        self._no_battery = None
        # The response is XML with <Data name="Level">85</Data> and
        # <Data name="PowerSource">BATTERY|CHARGING|...</Data>.
        body = resp.text or ""
        m_pct = re.search(r'<Data name="Level">([^<]*)</Data>', body)
        m_src = re.search(r'<Data name="PowerSource">([^<]*)</Data>', body)
        if not m_pct:
            return None, None
        try:
            pct = int(m_pct.group(1))
        except ValueError:
            return None, None
        src = (m_src.group(1).strip().upper() if m_src else "")
        # Anything but running on battery means external power: Move /
        # Roam on their base report SONOS_CHARGING_RING, others
        # CHARGING / USB_POWER / MAINS.
        charging = bool(src) and src != "BATTERY"
        return pct, charging

    def _mark_tv_mode(self, on):
        v = 1 if on else 0
        if v != self._last_tv_mode:
            self._last_tv_mode = v
            self.fw.set_output("TVMode", v)

    def _mark_led(self, on):
        v = 1 if on else 0
        if v != self._last_led:
            self._last_led = v
            self.fw.set_output("LED", v)

    def _mark_battery(self, pct, charging):
        p = max(0, min(100, int(pct)))
        if p != self._last_battery_pct:
            self._last_battery_pct = p
            self.fw.set_output("BatteryPercent", float(p))
        c = 1 if charging else 0
        if c != self._last_battery_charging:
            self._last_battery_charging = c
            self.fw.set_output("BatteryCharging", c)

    def _forget_group_volume(self):
        self._last_group_volume = None

    def _mark_group_volume(self, val):
        v = max(0, min(100, int(val)))
        if v != self._last_group_volume:
            self._last_group_volume = v
            self.fw.set_output("GroupVolume", float(v))

    def _mark_surround_enable(self, val):
        v = 1 if val else 0
        if v != self._last_surround_enable:
            self._last_surround_enable = v
            self.fw.set_output("SurroundEnable", v)

    def _mark_surround_level(self, val):
        v = int(val)
        if v != self._last_surround_level:
            self._last_surround_level = v
            self.fw.set_output("SurroundLevel", float(v))

    def _mark_sub_enable(self, val):
        v = 1 if val else 0
        if v != self._last_sub_enable:
            self._last_sub_enable = v
            self.fw.set_output("SubEnable", v)

    def _mark_sub_gain(self, val):
        v = int(val)
        if v != self._last_sub_gain:
            self._last_sub_gain = v
            self.fw.set_output("SubGain", float(v))

    def _mark_trueplay(self, val):
        v = 1 if val else 0
        if v != self._last_trueplay:
            self._last_trueplay = v
            self.fw.set_output("Trueplay", v)

    def _mark_trueplay_avail(self, val):
        v = 1 if val else 0
        if v != self._last_trueplay_avail:
            self._last_trueplay_avail = v
            self.fw.set_output("TrueplayAvailable", v)

    def _mark_sleep_remaining(self, seconds):
        s = max(0, int(seconds))
        if s != self._last_sleep_remaining:
            self._last_sleep_remaining = s
            self.fw.set_output("SleepTimerRemaining", float(s))

    def _publish_sleep_dispatched(self):
        # Nothing to publish — the next Tick re-reads the canonical value.
        # Hook kept so SetSleepTimer has a node-context callback for the
        # debug counter / future audit logging.
        if self.debug is not None:
            self.debug.timestamp("Sleep dispatched")

    def _write_error(self, code):
        # debug.set only accepts int/float/str — never bytes. Earlier
        # builds passed iso-8859-15 bytes here and threw ValueError on
        # every error write.
        if self.debug is not None:
            self.debug.set("Last error", str(code))
        self._error_at = time.monotonic()
        self.fw.set_output("LastError", to_iso_bytes(str(code)))

    def _inc_poll(self):
        if self.debug is not None:
            self.debug.inc("Polls")
            self.debug.timestamp("Last poll")
