#!/usr/bin/env python3
"""Test the HSL3 LogicModule classes with a stubbed Hsl3Framework.

These tests are CI-friendly per the SDK's testing guidance: the framework
stub mirrors the real API (set_output / set_timer / set_store / get_logger /
create_debug_section / run_in_context), and HTTP calls are monkeypatched so
nothing reaches a real Sonos player.
"""

import base64
import importlib.util
import json
import math
import os
import re
import socket
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLAYER_PY = ROOT / "projects" / "sonos_player_hsl3" / "hsl3_22000_sonos_player.py"
ADMIN_PY = ROOT / "projects" / "sonos_admin_hsl3" / "hsl3_22001_sonos_admin.py"
SOUND_PY = ROOT / "projects" / "sonos_sound_hsl3" / "hsl3_22002_sonos_sound.py"


FFMPEG = __import__("shutil").which("ffmpeg")


def decode_mp3(path, rate=22050):
    """16-bit mono samples of an MP3 at ``rate``, decoded by ffmpeg (the
    sound files in sounds/ are MP3; tests that look inside them skip
    without ffmpeg)."""
    import struct
    import subprocess
    out = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(rate),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return struct.unpack("<%dh" % (len(out) // 2), out)


# The Admin keeps uploaded sounds as files; tests keep them in a
# directory of their own, never in the HomeServer's path.
TEST_SOUND_DIR = __import__("tempfile").mkdtemp(prefix="sonos-admin-test-sounds-")


def load_module(path: Path, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    if hasattr(mod, "SOUND_DIRS"):
        mod.SOUND_DIRS = (os.path.join(TEST_SOUND_DIR, "var-tmp"), os.path.join(TEST_SOUND_DIR, "tmp"))
        mod.SOUND_DIR_OLD = os.path.join(TEST_SOUND_DIR, "old")
    return mod


def saved_registry(adm, stores):
    """The registry an Admin saved into ``stores`` (its banks), or None."""
    state, _gen, _bank, data, _problems = adm.sb_load(lambda k: stores.get(k) or b"")
    return json.loads(data.decode("ascii")) if state == "loaded" else None


# ---------------------------------------------------------------------------
# Framework stub mirroring the Hsl3Framework surface used by our modules.
# ---------------------------------------------------------------------------

class StubSlot:
    def __init__(self, value, changed=False):
        self.value = value
        self.changed = changed


class StubSlots(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def value(self, key):
        s = super().get(key)
        return s.value if s else None

    def changed(self, key):  # noqa: A003 — shadow built-in to match SDK shape
        s = super().get(key)
        return s.changed if s else False

    def keys(self):
        return list(super().keys())


class StubDebug:
    def __init__(self):
        self.fields = {}
        self.counters = {}
        self.logs = []

    def set(self, name, value):
        # Mirror the real HSL3 framework's type check: debug values must
        # be int / float / str. Passing bytes (or anything else) raises
        # at runtime; reproduce that here so regressions are caught in CI
        # instead of only on the HomeServer.
        if not isinstance(value, (int, float, str)):
            raise ValueError(
                "Value not int, float or str (got {})".format(type(value).__name__)
            )
        self.fields[name] = value

    def inc(self, name, value=1):
        self.counters[name] = self.counters.get(name, 0) + value

    def avg(self, name, value):
        self.fields[name] = value

    def timestamp(self, name, value=None):
        self.fields[name] = value or "now"

    def log(self, msg):
        self.logs.append(msg)

    def exception(self, msg):
        self.logs.append("EXC: " + msg)


class StubLogger:
    def __init__(self):
        self.records = []

    def info(self, msg, *args):    self.records.append(("info", msg % args if args else msg))
    def warning(self, msg, *args): self.records.append(("warn", msg % args if args else msg))
    def error(self, msg, *args):   self.records.append(("err",  msg % args if args else msg))
    def exception(self, msg, *args): self.records.append(("exc", msg % args if args else msg))


class StubFramework:
    def __init__(self):
        self.outputs = {}
        self.stores = {}
        self.timers = {}
        self.stores = {}
        self._debug = StubDebug()
        self._logger = StubLogger()
        # When True, run_in_context dispatches synchronously so tests can
        # assert results without waiting on threads.
        self.sync = True

    # --- SDK surface ---
    def set_output(self, key, value):
        if value is None:
            raise ValueError("set_output value must not be None")
        if isinstance(value, str):
            raise ValueError("set_output value must be bytes/int/float, not str")
        self.outputs[key] = value

    def set_store(self, key, value):
        if value is None:
            raise ValueError("set_store value must not be None")
        self.stores[key] = value

    def set_timer(self, key, seconds):
        self.timers[key] = seconds

    def get_logger(self, **_kw):
        return self._logger

    def create_debug_section(self):
        return self._debug

    def run_in_context(self, callback, params):
        if self.sync:
            callback(*params)
        else:
            t = threading.Thread(target=callback, args=params, daemon=True)
            t.start()

    def get_instance_id(self):
        return 1

    def get_module_id(self):
        return 22000

    def get_context_id(self):
        return "sonos.bridge"


def make_player_inputs(host="10.0.0.1", **overrides):
    base = {
        "Host":         StubSlot(host),
        "Play":         StubSlot(0),
        "Pause":        StubSlot(0),
        "Stop":         StubSlot(0),
        "Next":         StubSlot(0),
        "Prev":         StubSlot(0),
        "SetVolume":    StubSlot(0),
        "VolUp":        StubSlot(0),
        "VolDown":      StubSlot(0),
        "VolUpDown":    StubSlot(0),
        "SetMute":      StubSlot(0),
        "MuteToggle":   StubSlot(0),
        "SetShuffle":   StubSlot(0),
        "SetRepeat":    StubSlot(0),
        "StartRadio":   StubSlot(0),
        "StartRadioName": StubSlot(""),
        "GroupPreset":  StubSlot(0),
        "GroupPresetName": StubSlot(""),
        "Ungroup":      StubSlot(0),
        "Resubscribe":  StubSlot(0),
        "PlayPause":    StubSlot(0),
        "NextPrev":     StubSlot(0),
        "PresetNextPrev": StubSlot(0),
        "PlaySound":    StubSlot(0),
        "VolStep":      StubSlot(2),
    }
    base.update({k: (v if isinstance(v, StubSlot) else StubSlot(v))
                 for k, v in overrides.items()})
    return StubSlots(base)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestSonosPlayerHelpers(unittest.TestCase):
    """Pure helper functions — no framework needed."""

    @classmethod
    def setUpClass(cls):
        # Load with requests stubbed so import does not hit the network.
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(PLAYER_PY, "sonos_player_22000")

    def test_normalize_radio_uri(self):
        n = self.mod.normalize_radio_uri
        self.assertEqual(n("http://x.com/r.mp3"),  "x-rincon-mp3radio://x.com/r.mp3")
        self.assertEqual(n("https://x.com/r.mp3"), "x-rincon-mp3radio://x.com/r.mp3")
        self.assertEqual(n("x-rincon-stream://abc"), "x-rincon-stream://abc")
        self.assertEqual(n(""), "")

    def test_unescape_xml(self):
        u = self.mod.unescape_xml
        self.assertEqual(u("a &amp; b &lt; c &gt; d"), "a & b < c > d")

    def test_extract_response_field(self):
        body = "<u:GetVolumeResponse><CurrentVolume>33</CurrentVolume></u:GetVolumeResponse>"
        self.assertEqual(self.mod.extract_response_field(body, "CurrentVolume"), "33")
        self.assertIsNone(self.mod.extract_response_field(body, "Missing"))

    def test_extract_soap_fault_code(self):
        body = "<UPnPError><errorCode>714</errorCode><errorDescription>x</errorDescription></UPnPError>"
        self.assertEqual(self.mod.extract_soap_fault_code(body), "714")
        self.assertIsNone(self.mod.extract_soap_fault_code("<ok/>"))

    def test_parse_notify_avtransport(self):
        sample = """<?xml version="1.0"?>
<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">
<e:property><LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;
&lt;TransportState val=&quot;PLAYING&quot;/&gt;
&lt;CurrentTrackURI val=&quot;x-rincon-mp3radio://s&quot;/&gt;
&lt;CurrentTrackMetaData val=&quot;&amp;lt;dc:title&amp;gt;Foo&amp;lt;/dc:title&amp;gt;&quot;/&gt;
&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>"""
        r = self.mod.parse_notify(sample)
        self.assertEqual(r["state"], "PLAYING")
        self.assertEqual(r["trackUri"], "x-rincon-mp3radio://s")
        self.assertEqual(r["title"], "Foo")

    def test_parse_notify_volume(self):
        sample = """<e:propertyset><e:property><LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;
&lt;Volume channel=&quot;Master&quot; val=&quot;42&quot;/&gt;
&lt;Mute channel=&quot;Master&quot; val=&quot;1&quot;/&gt;
&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>"""
        r = self.mod.parse_notify(sample)
        self.assertEqual(r["volume"], 42)
        self.assertTrue(r["mute"])

    def test_to_iso_bytes_encodes(self):
        self.assertEqual(self.mod.to_iso_bytes("Foo"), b"Foo")
        self.assertEqual(self.mod.to_iso_bytes(None), b"")

    def test_to_str_decodes(self):
        self.assertEqual(self.mod.to_str(b"Foo"), "Foo")
        self.assertEqual(self.mod.to_str(None), "")

    def test_play_mode_to_flags(self):
        f = self.mod.play_mode_to_flags
        self.assertEqual(f("NORMAL"),             (False, False))
        self.assertEqual(f("REPEAT_ALL"),         (False, True))
        self.assertEqual(f("REPEAT_ONE"),         (False, True))
        self.assertEqual(f("SHUFFLE_NOREPEAT"),   (True,  False))
        self.assertEqual(f("SHUFFLE"),            (True,  True))
        self.assertEqual(f("SHUFFLE_REPEAT_ONE"), (True,  True))
        self.assertEqual(f(""),                   (False, False))
        self.assertEqual(f(None),                 (False, False))
        # Case-insensitive
        self.assertEqual(f("shuffle"),            (True,  True))

    def test_flags_to_play_mode(self):
        f = self.mod.flags_to_play_mode
        self.assertEqual(f(False, False), "NORMAL")
        self.assertEqual(f(False, True),  "REPEAT_ALL")
        self.assertEqual(f(True,  False), "SHUFFLE_NOREPEAT")
        self.assertEqual(f(True,  True),  "SHUFFLE")

    def test_parse_transport_actions(self):
        p = self.mod.parse_transport_actions
        # Queue playback — everything allowed
        full = p("Play, Stop, Pause, Seek, Next, Previous")
        self.assertTrue(full["play"]); self.assertTrue(full["pause"])
        self.assertTrue(full["stop"]); self.assertTrue(full["next"])
        self.assertTrue(full["prev"])
        # Shuffle / Repeat track Next-allowed (heuristic for "queue playback")
        self.assertTrue(full["shuffle"]); self.assertTrue(full["repeat"])
        # Radio stream — only Play, Stop available; no queue navigation
        radio = p("Play, Stop")
        self.assertTrue(radio["play"]); self.assertTrue(radio["stop"])
        self.assertFalse(radio["pause"])
        self.assertFalse(radio["next"]); self.assertFalse(radio["prev"])
        self.assertFalse(radio["shuffle"]); self.assertFalse(radio["repeat"])
        # Case insensitive, whitespace-tolerant
        weird = p("PLAY,stop , next")
        self.assertTrue(weird["play"]); self.assertTrue(weird["stop"])
        self.assertTrue(weird["next"]); self.assertTrue(weird["shuffle"])
        # None / empty → everything denied
        denied = p(None)
        self.assertEqual(set(denied.values()), {False})
        denied2 = p("")
        self.assertEqual(set(denied2.values()), {False})

    def test_parse_notify_extracts_transport_actions(self):
        sample = """<e:propertyset><e:property><LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;
&lt;CurrentTransportActions val=&quot;Play, Stop, Pause, Seek, Next, Previous&quot;/&gt;
&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>"""
        r = self.mod.parse_notify(sample)
        self.assertEqual(r["transportActions"], "Play, Stop, Pause, Seek, Next, Previous")

    def test_extract_group_master_uuid(self):
        g = self.mod.extract_group_master_uuid
        self.assertEqual(g("x-rincon:RINCON_AABBCC"), "RINCON_AABBCC")
        # Slave URIs with query/fragment must still extract clean UUID
        self.assertEqual(g("x-rincon:RINCON_AA?x=1"), "RINCON_AA")
        self.assertEqual(g("x-rincon:RINCON_AA#0"),   "RINCON_AA")
        # Non-slave URIs return empty
        self.assertEqual(g("x-sonosapi-stream:s12345"), "")
        self.assertEqual(g("x-rincon-mp3radio://x"),    "")
        self.assertEqual(g(""),                          "")
        self.assertEqual(g(None),                        "")

    def test_parse_notify_extracts_play_mode_album_albumart(self):
        sample = """<e:propertyset><e:property><LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;
&lt;CurrentPlayMode val=&quot;SHUFFLE&quot;/&gt;
&lt;CurrentTrackURI val=&quot;x-rincon:RINCON_MASTER&quot;/&gt;
&lt;CurrentTrackMetaData val=&quot;&amp;lt;DIDL-Lite&amp;gt;&amp;lt;item&amp;gt;&amp;lt;dc:title&amp;gt;Yesterday&amp;lt;/dc:title&amp;gt;&amp;lt;dc:creator&amp;gt;Beatles&amp;lt;/dc:creator&amp;gt;&amp;lt;upnp:album&amp;gt;Help!&amp;lt;/upnp:album&amp;gt;&amp;lt;upnp:albumArtURI&amp;gt;/getaa?u=abc&amp;lt;/upnp:albumArtURI&amp;gt;&amp;lt;/item&amp;gt;&amp;lt;/DIDL-Lite&amp;gt;&quot;/&gt;
&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>"""
        r = self.mod.parse_notify(sample)
        self.assertEqual(r["playMode"],    "SHUFFLE")
        self.assertEqual(r["album"],       "Help!")
        self.assertEqual(r["albumArtURI"], "/getaa?u=abc")
        self.assertEqual(r["trackUri"],    "x-rincon:RINCON_MASTER")


class TestSerialRunner(unittest.TestCase):
    """Ordered, coalesced command execution shared by LBS 22000/22002."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(PLAYER_PY, "sonos_player_22000_runner")

    def _runner(self, **kw):
        done = []
        gate = threading.Event()
        r = self.mod._SerialRunner(lambda fn: fn(), "test-runner", **kw)
        return r, done, gate

    def _drain(self, r, timeout=5):
        end = time.monotonic() + timeout
        while r.pending() and time.monotonic() < end:
            time.sleep(0.01)
        time.sleep(0.05)

    def test_runs_in_order_and_coalesces_by_key(self):
        r, done, gate = self._runner()
        # Block the worker so the rest queues up behind it.
        r.submit(lambda: gate.wait(5))
        time.sleep(0.05)
        r.submit(lambda: done.append("vol30"), key="volume")
        r.submit(lambda: done.append("up"))
        r.submit(lambda: done.append("vol35"), key="volume")
        r.submit(lambda: done.append("play"))
        r.submit(lambda: done.append("vol40"), key="volume")
        gate.set()
        self._drain(r)
        # Only the newest volume, and after the commands given before it.
        self.assertEqual(done, ["up", "play", "vol40"])

    def test_additive_commands_merge_only_at_the_tail(self):
        r, done, gate = self._runner()
        r.submit(lambda: gate.wait(5))
        time.sleep(0.05)

        def step(b):
            return lambda: done.append(("step", b[0]))
        r.submit(None, key="volstep", merge=(2, step))
        r.submit(None, key="volstep", merge=(2, step))
        r.submit(None, key="volstep", merge=(-2, step))
        r.submit(None, key="volstep", merge=(2, step))
        self.assertEqual(r.pending(), 1)
        # A command in between keeps its place: later steps queue anew.
        r.submit(lambda: done.append("vol30"), key="volume")
        r.submit(None, key="volstep", merge=(2, step))
        r.submit(None, key="volstep", merge=(2, step))
        gate.set()
        self._drain(r)
        self.assertEqual(done, [("step", 4), "vol30", ("step", 4)])

    def test_quick_volume_presses_become_one_call(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        gate = threading.Event()
        calls = []

        def soap(service, action, envelope, host=None):
            calls.append((action, envelope))
            return (True, "<NewVolume>30</NewVolume><CurrentMute>0</CurrentMute>", "")
        lm._soap = soap
        lm._run_control_threaded(lambda: gate.wait(5))
        time.sleep(0.05)
        for _ in range(3):
            lm._run_merged("volstep", +2, lm._volume_step_job)
        lm._run_merged("mutetoggle", 1, lm._mute_toggle_job)
        lm._run_merged("mutetoggle", 1, lm._mute_toggle_job)
        lm._run_merged("mutetoggle", 1, lm._mute_toggle_job)
        gate.set()
        self._drain(lm._serial)
        acts = [a for a, _e in calls]
        self.assertEqual(acts, ["SetRelativeVolume", "GetMute", "SetMute"])
        self.assertIn("<Adjustment>6</Adjustment>", calls[0][1])

    def test_queue_is_bounded(self):
        dropped = []
        r, done, gate = self._runner(on_drop=lambda: dropped.append(1))
        r.submit(lambda: gate.wait(5))
        time.sleep(0.05)
        for i in range(r.MAX_PENDING + 5):
            r.submit(lambda i=i: done.append(i))
        self.assertEqual(r.pending(), r.MAX_PENDING)
        self.assertEqual(r.dropped, 5)
        self.assertEqual(len(dropped), 5)
        gate.set()
        self._drain(r)
        self.assertEqual(done, list(range(5, r.MAX_PENDING + 5)))

    def test_worker_survives_errors_and_exits_when_idle(self):
        r, done, gate = self._runner()
        r.IDLE_EXIT_S = 0.1

        def boom():
            raise RuntimeError("x")
        r.submit(boom)
        r.submit(lambda: done.append("after"))
        self._drain(r)
        self.assertEqual(done, ["after"])
        time.sleep(0.4)
        self.assertIsNone(r._thread)          # idle worker went away
        r.submit(lambda: done.append("again"))  # …and comes back
        self._drain(r)
        self.assertEqual(done, ["after", "again"])

    def test_notify_listener_rejects_oversized_body(self):
        import http.client
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.mod._NotifyHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.putrequest("NOTIFY", "/upnp/RINCON_X/AVTransport")
            conn.putheader("Content-Length", str(500 * 1024 * 1024))
            conn.endheaders()
            r = conn.getresponse()
            self.assertEqual(r.status, 413)
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_handlers_time_out_idle_connections(self):
        self.assertTrue(0 < self.mod._NotifyHandler.timeout <= 60)
        adm = load_module(ADMIN_PY, "sonos_admin_22001_timeout")
        self.assertTrue(0 < adm._AdminHandler.timeout <= 60)

    def test_player_tick_does_not_stack(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        runs = []
        gate = threading.Event()
        lm._tick_work = lambda: (runs.append(1), gate.wait(5))
        t = threading.Thread(target=lm._tick_guarded)
        t.start()
        time.sleep(0.05)
        lm._tick_guarded()   # previous tick still busy -> skipped
        gate.set()
        t.join(5)
        self.assertEqual(len(runs), 1)
        lm._tick_guarded()   # free again
        self.assertEqual(len(runs), 2)


class TestSonosPlayerLogicModule(unittest.TestCase):
    """LogicModule lifecycle and IO contract tests with a stub framework."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(PLAYER_PY, "sonos_player_22000_lm")

    def setUp(self):
        # Reset the module-level NOTIFY listener registry between tests.
        self.mod._instances_by_host.clear()
        # Force listener "already started" so on_init doesn't try to bind.
        self.mod._listener_started = True
        self.mod._listener_port = 8081

    def test_apply_notify_writes_iso_bytes(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "volume": 42,
            "mute": False,
            "title": "Foo",
            "artist": "Bar",
        })
        # String outputs must be bytes per the SDK's iso-8859-15 rule.
        self.assertEqual(fw.outputs["State"], b"Playing")
        self.assertEqual(fw.outputs["Title"], b"Foo")
        self.assertEqual(fw.outputs["Artist"], b"Bar")
        # Numeric outputs are int/float.
        self.assertEqual(fw.outputs["Volume"], 42.0)
        self.assertEqual(fw.outputs["Mute"], 0)
        self.assertEqual(fw.outputs["Online"], 1)

    def test_apply_status_poll_offline(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._apply_status_poll(False, None, None, None, "", "")
        self.assertEqual(fw.outputs["Online"], 0)

    def test_write_error_encodes_bytes(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._write_error("PLAYER_UNREACHABLE")
        self.assertEqual(fw.outputs["LastError"], b"PLAYER_UNREACHABLE")

    def _sub_harness(self, reachable=True):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_SUBTEST"
        lm._host = "10.0.0.5"
        lm._callback_auto = False
        lm._callback_base = "http://10.0.0.2:8081"
        lm._check_host = lambda h: True
        lm._fetch_zone_name = lambda: ""
        lm._soap = lambda *a, **k: (reachable, "", "" if reachable else "UNREACHABLE")
        upnp = []

        def fake_upnp(method, path, headers):
            upnp.append(dict(headers))
            return 200, {"sid": "uuid:new-" + str(len(upnp)), "timeout": "Second-1800"}
        lm._upnp = fake_upnp
        return lm, upnp

    def test_resubscribes_fresh_when_speaker_comes_back(self):
        """A speaker that was unreachable may have rebooted and
        forgotten our subscriptions: renew right away instead of
        waiting. A rebooted one answers 412 -> fresh SUBSCRIBE."""
        lm, upnp = self._sub_harness(reachable=True)

        def rebooted(method, path, headers):
            upnp.append(dict(headers))
            if "SID" in headers:
                return 412, {}
            return 200, {"sid": "uuid:new-" + str(len(upnp)), "timeout": "Second-1800"}
        lm._upnp = rebooted
        lm._reachable = False
        lm._sub_callback_base = lm._callback_base
        lm._sid_av = lm._sid_rc = "uuid:old"
        lm._sub_av_exp = lm._sub_rc_exp = time.monotonic() + 1700
        lm._tick_work()
        self.assertEqual([("SID" in h, "CALLBACK" in h) for h in upnp],
                         [(True, False), (False, True)] * 2)
        self.assertTrue(lm._sid_av.startswith("uuid:new"))
        self.assertTrue(lm._reachable)

    def test_next_prev_cancel_restarts_half_started_preset(self):
        """Next, then Prev while Next's SetAVTransportURI is in flight:
        the first job stops before Play; the net-0 job must put the
        original preset back instead of leaving R2 loaded and silent."""
        P = self.mod
        o_idx, o_look = P._admin_station_indices, P._lookup_station_via_admin
        P._admin_station_indices = lambda spec=None: [1, 2, 3]
        P._lookup_station_via_admin = lambda s, spec=None: {
            "uri": "http://r%d" % int(s), "index": int(s), "name": "R%d" % int(s)}
        try:
            fw = StubFramework()
            lm = P.LogicModule(fw)
            lm.debug = fw.create_debug_section()
            lm._last_verified_host = "10.0.0.1"
            pending = []
            lm._run_control_threaded = lambda fn, key=None: pending.append(fn)
            lm.on_calc(make_player_inputs())
            lm._active_station = 1
            lm._active_station_name = "R1"
            sent = []

            def soap(service, action, env, host=None):
                sent.append((action, env))
                if action == "SetAVTransportURI" and len(sent) == 1:
                    lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(0, changed=True)))
                return True, "", ""
            lm._soap = soap
            lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(1, changed=True)))
            pending.pop(0)()
            pending.pop(0)()
            acts = [a for a, _e in sent]
            self.assertEqual(acts, ["SetAVTransportURI", "SetAVTransportURI", "Play"])
            self.assertIn("://r1<", sent[1][1])
            self.assertEqual(fw.outputs["ActiveStation"], 1.0)
            # Nothing reached the speaker (both presses before the
            # worker ran): the net-0 burst sends nothing.
            sent.clear()
            pending.clear()
            lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(1, changed=True)))
            lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(0, changed=True)))
            pending.pop(-1)()
            self.assertEqual(sent, [])
        finally:
            P._admin_station_indices, P._lookup_station_via_admin = o_idx, o_look

    def test_ungroup_forgets_old_coordinator_at_once(self):
        P = self.mod
        orig = P._admin_player_record
        orig_lookup = P._lookup_station_via_admin
        P._admin_player_record = lambda spec: (
            {"ip": "10.0.0.2", "uuid": "RINCON_LR"} if spec == "RINCON_LR" else None)
        try:
            fw = StubFramework()
            lm = P.LogicModule(fw)
            lm.debug = fw.create_debug_section()
            lm._host = "10.0.0.1"
            lm._last_group_master = "RINCON_LR"
            lm._peer_ok = lambda ip, uuid: True
            calls = []
            lm._soap = lambda s, a, e, host=None: (calls.append((host, a)) or (True, "", ""))
            lm._action_ungroup()
            lm._action_pause()
            self.assertEqual(calls, [(None, "BecomeCoordinatorOfStandaloneGroup"),
                                     (None, "Pause")])
            self.assertEqual(fw.outputs["IsCoordinator"], 1)
            # A radio preset on a member also takes it out of the group.
            lm._last_group_master = "RINCON_LR"
            P._lookup_station_via_admin = lambda s, spec=None: {
                "uri": "http://radio", "index": 1, "name": "R"}
            lm._action_start_radio(1)
            self.assertEqual(lm._last_group_master, "")
        finally:
            P._admin_player_record = orig
            P._lookup_station_via_admin = orig_lookup

    def test_short_dropout_keeps_the_same_subscription(self):
        """Only a dropout (not a reboot): the renewal succeeds, the SID
        stays, and no second subscription is left on the speaker."""
        lm, upnp = self._sub_harness(reachable=True)

        def renew_ok(method, path, headers):
            upnp.append(dict(headers))
            return 200, {"sid": headers.get("SID", "uuid:fresh"), "timeout": "Second-1800"}
        lm._upnp = renew_ok
        lm._reachable = False
        lm._sub_callback_base = lm._callback_base
        lm._sid_av = lm._sid_rc = "uuid:old"
        lm._sub_av_exp = lm._sub_rc_exp = time.monotonic() + 1700
        lm._tick_work()
        self.assertEqual(len(upnp), 2)
        self.assertTrue(all("SID" in h for h in upnp))
        self.assertEqual((lm._sid_av, lm._sid_rc), ("uuid:old", "uuid:old"))
        # No answer at all during a renewal: SID kept, retried later.
        lm._upnp = lambda m, p, h: (None, {})
        lm._sub_av_exp = lm._sub_rc_exp = 0.0
        lm._maintain_subscriptions()
        self.assertEqual((lm._sid_av, lm._sid_rc), ("uuid:old", "uuid:old"))

    def test_subscription_outlives_long_poll_interval(self):
        lm, _upnp = self._sub_harness()
        self.mod_tun = self.mod._admin_player_tunables
        try:
            self.mod._admin_player_tunables = lambda spec: {
                "pollInterval": 1200, "subTimeout": 1800, "httpTimeout": 5}
            lm._reload_tunables()
            tick = 1200 + 2 * 5 + 10
            self.assertGreaterEqual(lm._renew_threshold_s, tick)
            self.assertGreaterEqual(lm._sub_timeout_s, 2 * tick)
            self.mod._admin_player_tunables = lambda spec: {
                "pollInterval": 60, "subTimeout": 1800, "httpTimeout": 5}
            lm._reload_tunables()
            self.assertEqual((lm._sub_timeout_s, lm._renew_threshold_s), (1800, 300))
        finally:
            self.mod._admin_player_tunables = self.mod_tun

    def test_no_subscribe_attempts_while_unreachable(self):
        lm, upnp = self._sub_harness(reachable=False)
        lm._tick_work()
        self.assertEqual(upnp, [])
        self.assertFalse(lm._reachable)

    def test_changed_callback_url_forces_new_subscriptions(self):
        lm, upnp = self._sub_harness(reachable=True)
        lm._reachable = True
        lm._sub_callback_base = "http://10.0.0.2:8081"
        lm._sid_av = lm._sid_rc = "uuid:old"
        lm._sub_av_exp = lm._sub_rc_exp = time.monotonic() + 1700
        lm._callback_base = "http://10.0.0.2:8082"   # listener moved
        lm._tick_work()
        self.assertEqual(len(upnp), 2)
        self.assertTrue(all("8082" in h.get("CALLBACK", "") for h in upnp))

    def test_steady_state_does_not_resubscribe(self):
        lm, upnp = self._sub_harness(reachable=True)
        lm._reachable = True
        lm._sub_callback_base = lm._callback_base
        lm._sid_av = lm._sid_rc = "uuid:old"
        lm._sub_av_exp = lm._sub_rc_exp = time.monotonic() + 1700
        lm._tick_work()
        self.assertEqual(upnp, [])

    def _lm(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    def test_snapshot_stores_unescaped_uri_and_restore_escapes_once(self):
        """S1 sound fallback: the radio must come back after the clip.
        GetMediaInfo returns the URI XML-escaped; storing it escaped and
        escaping again on restore sent '&amp;amp;' to the speaker."""
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        sent = []

        def soap(svc, action, env):
            sent.append((action, env))
            if action == "GetMediaInfo":
                return True, ("<CurrentURI>x-rincon-mp3radio://h/s?a=1&amp;b=2</CurrentURI>"
                              "<CurrentURIMetaData>&lt;DIDL-Lite&gt;&lt;/DIDL-Lite&gt;"
                              "</CurrentURIMetaData>"), ""
            return True, "", ""
        lm._soap = soap
        lm._get_volume_blocking = lambda: None
        snap = lm._snapshot_transport()
        self.assertEqual(snap["currentUri"], "x-rincon-mp3radio://h/s?a=1&b=2")
        self.assertEqual(snap["currentUriMeta"], "<DIDL-Lite></DIDL-Lite>")
        sent.clear()
        lm._restore_transport(snap)
        env = [e for a, e in sent if a == "SetAVTransportURI"][0]
        self.assertIn("a=1&amp;b=2", env)
        self.assertNotIn("&amp;amp;", env)
        self.assertIn("&lt;DIDL-Lite&gt;", env)
        self.assertNotIn("&amp;lt;", env)

    def test_poll_older_than_notify_does_not_overwrite_state(self):
        fw, lm = self._lm()
        lm._apply_notify_parsed({"state": "PLAYING", "volume": 40, "mute": False})
        started = time.monotonic() - 5          # poll began before the NOTIFY
        lm._apply_status_poll(True, "STOPPED", 10, True, "", "",
                              started_at=started)
        self.assertEqual(fw.outputs["Volume"], 40.0)
        self.assertEqual(fw.outputs["State"], b"Playing")
        self.assertEqual(fw.outputs["Mute"], 0)
        # A poll that started after the last event is applied normally.
        lm._apply_status_poll(True, "STOPPED", 10, True, "", "",
                              started_at=time.monotonic())
        self.assertEqual(fw.outputs["Volume"], 10.0)
        self.assertEqual(fw.outputs["State"], b"Stopped")

    def test_quick_slider_back_to_confirmed_value_is_sent(self):
        """0 -> 5 -> 0 quickly: the second 0 equals the last CONFIRMED
        volume, but 5 is still queued, so the 0 must be sent too."""
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        lm._last_volume = 0
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(key)
        ins = make_player_inputs(SetVolume=StubSlot(5, changed=True))
        lm.on_calc(ins)
        ins = make_player_inputs(SetVolume=StubSlot(0, changed=True))
        lm.on_calc(ins)
        self.assertEqual(queued, ["volume", "volume"])
        # Echo of the value we asked for is still suppressed.
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(0, changed=True)))
        self.assertEqual(len(queued), 2)
        # Confirmation clears the pending marker.
        lm._mark_volume(0)
        self.assertIsNone(lm._want_volume)

    def test_shared_group_address_quick_slider_does_not_loop(self):
        """Volume output and SetVolume input on one group address,
        slider 0 -> 5 -> 0: the 5 landing first must not be published
        (it would echo back as a new request and loop 5/0 forever)."""
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        lm._last_volume = 0
        queue, echoes, soap = [], [], []
        lm._run_control_threaded = lambda fn, key=None: queue.append(fn)
        lm._soap = lambda svc, act, env: (soap.append(env) or (True, "", ""))
        orig = fw.set_output

        def bus(k, v):
            orig(k, v)
            if k == "Volume":
                echoes.append(int(v))
        fw.set_output = bus
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(5, changed=True)))
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(0, changed=True)))
        for _ in range(20):
            if not queue and not echoes:
                break
            if queue:
                queue.pop(0)()
            while echoes:
                lm.on_calc(make_player_inputs(SetVolume=StubSlot(echoes.pop(0), changed=True)))
        self.assertEqual(len(soap), 2)
        self.assertEqual(fw.outputs["Volume"], 0.0)
        self.assertIsNone(lm._want_volume)

    def test_failed_command_releases_wanted_value(self):
        """Shuffle on a radio stream is refused by Sonos: the marker must
        not stay and suppress later presses, and the output shows the
        real state again."""
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        queue = []
        lm._run_control_threaded = lambda fn, key=None: queue.append(fn)
        lm._soap = lambda *a: (False, "", "712")
        lm.on_calc(make_player_inputs(SetShuffle=StubSlot(1, changed=True)))
        fw.outputs["ShuffleState"] = 1          # the bus now shows the request
        queue.pop(0)()
        self.assertIsNone(lm._want_shuffle)
        self.assertEqual(fw.outputs["ShuffleState"], 0)
        lm.on_calc(make_player_inputs(SetShuffle=StubSlot(1, changed=True)))
        self.assertEqual(len(queue), 1)         # a new press is sent again

    def test_mute_toggle_back_while_pending_is_sent(self):
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        lm._last_mute = False
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(key)
        lm.on_calc(make_player_inputs(SetMute=StubSlot(1, changed=True)))
        lm.on_calc(make_player_inputs(SetMute=StubSlot(0, changed=True)))
        self.assertEqual(queued, ["mute", "mute"])

    def test_shuffle_then_repeat_while_pending_keeps_shuffle(self):
        fw, lm = self._lm()
        lm._host = "10.0.0.1"
        lm._last_shuffle = False
        lm._last_repeat = False
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(fn)
        modes = []
        lm._action_set_play_mode = lambda sh, rp: modes.append((sh, rp))
        lm.on_calc(make_player_inputs(SetShuffle=StubSlot(1, changed=True)))
        lm.on_calc(make_player_inputs(SetRepeat=StubSlot(1, changed=True)))
        for fn in queued:
            fn()
        self.assertEqual(modes[-1], (True, True))

    def test_unchanged_outputs_are_not_rewritten(self):
        fw, lm = self._lm()
        writes = []
        orig = fw.set_output
        fw.set_output = lambda k, v: (writes.append(k), orig(k, v))
        lm._apply_status_poll(True, "PLAYING", 20, False, "T", "A")
        first = len(writes)
        self.assertGreater(first, 10)
        writes.clear()
        lm._apply_status_poll(True, "PLAYING", 20, False, "T", "A")
        self.assertEqual(writes, [])
        lm._apply_status_poll(True, "PLAYING", 21, False, "T", "A")
        self.assertEqual(writes, ["Volume"])

    def test_unresolvable_host_marks_offline(self):
        fw, lm = self._lm()
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        self.assertEqual(fw.outputs["Online"], 1)
        lm._host_spec = ""
        lm._host = ""
        lm._sid_av = "uuid:x"
        lm._tick_work()
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertEqual(lm._sid_av, "")

    def test_identity_mismatch_marks_offline_and_drops_subscriptions(self):
        fw, lm = self._lm()
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        lm._host = "10.0.0.9"
        lm._sid_av = lm._sid_rc = "uuid:x"
        lm._check_host = lambda h: False
        lm._tick_work()
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertEqual(fw.outputs["LastError"], b"HOST_IDENTITY_MISMATCH")
        self.assertEqual((lm._sid_av, lm._sid_rc), ("", ""))

    def test_failed_poll_forces_identity_recheck(self):
        """While a speaker is off its IP may go to another speaker:
        the next tick must check the UDN again before trusting it."""
        lm, _upnp = self._sub_harness(reachable=False)
        lm._last_verified_host = "10.0.0.5"
        lm._tick_work()
        self.assertEqual(lm._last_verified_host, "")

    def test_host_change_forgets_old_speaker(self):
        fw, lm = self._lm()
        lm.on_calc(make_player_inputs(host="10.0.0.1"))
        lm._uuid = "RINCON_OLD"
        lm._last_verified_host = "10.0.0.1"
        lm._reachable = True
        lm._last_title = "Old song"
        ins = make_player_inputs(host="10.0.0.2")
        ins["Host"] = StubSlot("10.0.0.2", changed=True)
        lm.on_calc(ins)
        self.assertEqual(lm._uuid, "")
        self.assertEqual(lm._last_verified_host, "")
        self.assertIsNone(lm._reachable)
        self.assertEqual(lm._last_title, "")

    def test_timer_refreshes_admin_tunables(self):
        """Changes in the Admin UI (and an Admin that initialised after
        this block) must take effect without an input telegram."""
        fw, lm = self._lm()
        lm._host_spec = "RINCON_TUNE"
        lm._callback_auto = True
        lm._callback_base = "http://10.0.0.2:8081"
        lm._run_detached = lambda fn: None
        orig = self.mod._admin_player_tunables
        self.mod._admin_player_tunables = lambda spec: {
            "pollInterval": 20, "callbackBase": "http://192.168.5.5:8081/"}
        try:
            lm.on_timer(StubSlots({"Tick": StubSlot(1, changed=True),
                                   "Marquee": StubSlot(0)}))
        finally:
            self.mod._admin_player_tunables = orig
        self.assertEqual(fw.timers["Tick"], 20)
        self.assertEqual(lm._callback_base, "http://192.168.5.5:8081")
        self.assertFalse(lm._callback_auto)

    def test_last_error_clears_after_healthy_poll(self):
        """One transient UNREACHABLE at night must not stay on LastError
        until the next reboot — but a fresh error must stay visible long
        enough for a visualisation to show it."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._write_error("UNREACHABLE")
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        self.assertEqual(fw.outputs["LastError"], b"UNREACHABLE")
        lm._error_at -= self.mod.ERROR_HOLD_S + 1
        lm._apply_status_poll(False, "", None, None, "", "")
        self.assertEqual(fw.outputs["LastError"], b"UNREACHABLE")
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        self.assertEqual(fw.outputs["LastError"], b"")

    def test_mark_state_writes_bytes(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._mark_state("STOPPED")
        self.assertEqual(fw.outputs["State"], b"Stopped")

    def test_mark_volume_writes_float(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._mark_volume(33)
        self.assertEqual(fw.outputs["Volume"], 33.0)
        self.assertIsInstance(fw.outputs["Volume"], float)

    def test_volume_setvolume_loopback_terminates(self):
        """Wiring Volume output back to SetVolume input (common Gira
        QuadClient pattern: single GA for both) used to loop forever.
        The output had no SBC and the input dispatched SOAP regardless
        of whether the requested level matched the player's current
        state. Now BOTH guards are in place — verify with a synthetic
        loop simulation."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        soap_calls = []
        lm._soap = lambda s, a, e: (soap_calls.append((a, e)) or (True, "<CurrentVolume>50</CurrentVolume>", ""))
        # Run actions inline so the output write happens before the
        # next loop iteration.
        lm._run_control_threaded = lambda fn, key=None: fn()
        # Step 1: integrator sets a new volume via KNX (50, different
        # from init -1). SetVolume input fires; SOAP dispatches.
        ins = make_player_inputs(host="10.0.0.1")
        ins["SetVolume"] = StubSlot(50, changed=True)
        lm.on_calc(ins)
        self.assertEqual(len(soap_calls), 1)
        self.assertEqual(soap_calls[0][0], "SetVolume")
        self.assertEqual(fw.outputs["Volume"], 50.0)
        # Step 2: KNX echoes the output value back into the input GA.
        # Input-side suppression should now see level == _last_volume
        # and skip the redundant SOAP. The loop terminates here.
        soap_calls.clear()
        ins = make_player_inputs(host="10.0.0.1")
        ins["SetVolume"] = StubSlot(50, changed=True)
        lm.on_calc(ins)
        self.assertEqual(soap_calls, [],
            "expected no SOAP — the input value matches our last "
            "known state; this is a KNX feedback echo, not a real change")

    def test_setmute_loopback_terminates(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        soap_calls = []
        lm._soap = lambda s, a, e: (soap_calls.append(a) or (True, "<CurrentMute>1</CurrentMute>", ""))
        lm._run_control_threaded = lambda fn, key=None: fn()
        ins = make_player_inputs(host="10.0.0.1")
        ins["SetMute"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertIn("SetMute", soap_calls)
        # Echo: same value back.
        soap_calls.clear()
        ins = make_player_inputs(host="10.0.0.1")
        ins["SetMute"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(soap_calls, [])

    def test_mark_volume_is_send_by_change(self):
        """Volume output writes only when the level changed from the
        last published value. Same NOTIFY arriving twice should only
        produce one KNX broadcast."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._mark_volume(50)
        self.assertEqual(fw.outputs["Volume"], 50.0)
        # Same level — output should NOT be re-emitted.
        fw.outputs.clear()
        lm._mark_volume(50)
        self.assertNotIn("Volume", fw.outputs)
        # Different level — emits again.
        lm._mark_volume(40)
        self.assertEqual(fw.outputs["Volume"], 40.0)

    def test_state_booleans_exclusive(self):
        """IsPlaying / IsPaused / IsStopped / IsTransitioning are
        mutually exclusive — at most one is 1 at any time."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._mark_state("PLAYING")
        self.assertEqual(fw.outputs["IsPlaying"], 1)
        self.assertEqual(fw.outputs["IsPaused"], 0)
        self.assertEqual(fw.outputs["IsStopped"], 0)
        self.assertEqual(fw.outputs["IsTransitioning"], 0)
        lm._mark_state("PAUSED_PLAYBACK")
        self.assertEqual(fw.outputs["IsPlaying"], 0)
        self.assertEqual(fw.outputs["IsPaused"], 1)
        self.assertEqual(fw.outputs["IsStopped"], 0)
        lm._mark_state("STOPPED")
        self.assertEqual(fw.outputs["IsPaused"], 0)
        self.assertEqual(fw.outputs["IsStopped"], 1)
        lm._mark_state("TRANSITIONING")
        self.assertEqual(fw.outputs["IsStopped"], 0)
        self.assertEqual(fw.outputs["IsTransitioning"], 1)

    def test_mark_play_mode_writes_shuffle_repeat(self):
        """SBC-aware: each flag only emits when it changes from the
        last published value."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        writes = []
        orig = fw.set_output
        fw.set_output = lambda k, v: (writes.append(k), orig(k, v))
        lm._mark_play_mode(True, False)
        self.assertEqual(fw.outputs["ShuffleState"], 1)
        self.assertEqual(fw.outputs["RepeatState"], 0)
        writes.clear()
        lm._mark_play_mode(True, False)
        self.assertEqual(writes, [])
        lm._mark_play_mode(False, True)
        self.assertEqual(fw.outputs["ShuffleState"], 0)
        self.assertEqual(fw.outputs["RepeatState"], 1)

    def test_set_play_mode_sends_correct_envelope(self):
        """The (shuffle, repeat) pair must compose into a Sonos PlayMode
        value, then go out as a SetPlayMode SOAP call."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        calls = []
        lm._soap = lambda s, a, e: (calls.append((a, e)) or (True, "", ""))
        lm._action_set_play_mode(True, True)
        self.assertEqual(calls[-1][0], "SetPlayMode")
        self.assertIn("<NewPlayMode>SHUFFLE</NewPlayMode>", calls[-1][1])
        lm._action_set_play_mode(False, True)
        self.assertIn("<NewPlayMode>REPEAT_ALL</NewPlayMode>", calls[-1][1])
        lm._action_set_play_mode(False, False)
        self.assertIn("<NewPlayMode>NORMAL</NewPlayMode>", calls[-1][1])

    def test_apply_notify_publishes_allowed_flags(self):
        """CurrentTransportActions in the NOTIFY drives the *Allowed
        outputs. Queue playback string allows everything; a radio
        stream's short list denies pause / next / prev / shuffle /
        repeat."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "transportActions": "Play, Stop, Pause, Seek, Next, Previous",
        })
        self.assertEqual(fw.outputs["PlayAllowed"], 1)
        self.assertEqual(fw.outputs["PauseAllowed"], 1)
        self.assertEqual(fw.outputs["StopAllowed"], 1)
        self.assertEqual(fw.outputs["NextAllowed"], 1)
        self.assertEqual(fw.outputs["PrevAllowed"], 1)
        self.assertEqual(fw.outputs["ShuffleAllowed"], 1)
        self.assertEqual(fw.outputs["RepeatAllowed"], 1)

        # Radio stream: only play + stop available; queue navigation
        # and shuffle / repeat must all be unavailable.
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "transportActions": "Play, Stop",
        })
        self.assertEqual(fw.outputs["PlayAllowed"], 1)
        self.assertEqual(fw.outputs["StopAllowed"], 1)
        self.assertEqual(fw.outputs["PauseAllowed"], 0)
        self.assertEqual(fw.outputs["NextAllowed"], 0)
        self.assertEqual(fw.outputs["PrevAllowed"], 0)
        self.assertEqual(fw.outputs["ShuffleAllowed"], 0)
        self.assertEqual(fw.outputs["RepeatAllowed"], 0)

    def test_playpause_input_dispatches_by_value(self):
        """PlayPause value 1 fires Play; value 0 fires Pause. Drives a
        single KNX 1-bit GA without two separate buttons."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        actions = []
        lm._action_play = lambda: actions.append("play")
        lm._action_pause = lambda: actions.append("pause")
        # Run inline rather than spawning threads.
        lm._run_control_threaded = lambda fn, key=None: fn()
        lm._host = "10.0.0.1"
        # Value 1 — should dispatch play.
        ins = make_player_inputs(host="10.0.0.1")
        ins["PlayPause"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["play"])
        # Value 0 — should dispatch pause.
        actions.clear()
        ins = make_player_inputs(host="10.0.0.1")
        ins["PlayPause"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["pause"])

    def test_volume_step_uses_one_relative_call(self):
        """VolUp/VolDown: one SetRelativeVolume round trip; the answer's
        NewVolume is published. A SOAP fault switches to Get+Set for
        good; an unreachable speaker does not."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        calls = []

        def soap(service, action, envelope, host=None):
            calls.append(action)
            if action == "SetRelativeVolume":
                self.assertIn("<Adjustment>-2</Adjustment>", envelope)
                return (True, "<NewVolume>18</NewVolume>", "")
            return (True, "<CurrentVolume>20</CurrentVolume>", "")
        lm._soap = soap
        lm._action_adjust_volume(-2)
        self.assertEqual(calls, ["SetRelativeVolume"])
        self.assertEqual(lm._last_volume, 18)
        self.assertEqual(fw.outputs["Volume"], 18.0)

        calls.clear()
        lm._soap = lambda s, a, e, host=None: (calls.append(a) or (False, "", "UNREACHABLE"))
        lm._action_adjust_volume(+2)
        self.assertEqual(calls, ["SetRelativeVolume"])
        self.assertTrue(lm._relative_volume_ok)

        # An HTTP error without a UPnP fault code is no verdict either.
        lm._soap = lambda s, a, e, host=None: (calls.append(a) or (False, "", "HTTP_503"))
        lm._action_adjust_volume(+2)
        self.assertTrue(lm._relative_volume_ok)

        calls.clear()
        def old_fw(service, action, envelope, host=None):
            calls.append(action)
            if action == "SetRelativeVolume":
                return (False, "", "401")
            if action == "GetVolume":
                return (True, "<CurrentVolume>20</CurrentVolume>", "")
            return (True, "", "")
        lm._soap = old_fw
        lm._action_adjust_volume(+2)
        self.assertEqual(calls, ["SetRelativeVolume", "GetVolume", "SetVolume"])
        calls.clear()
        lm._action_adjust_volume(+2)
        self.assertEqual(calls, ["GetVolume", "SetVolume"])

    def test_volupdown_dispatches_by_value(self):
        """VolUpDown takes a DPT 1.008 rocker straight: 1 = up by
        VolStep, 0 = down by VolStep. Avoids the two-branch helper
        logic block that used to be required."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        deltas = []
        lm._action_adjust_volume = lambda d: deltas.append(d)
        lm._run_merged = lambda key, amount, make: make([amount])()
        lm._host = "10.0.0.1"
        # VolStep is reloaded from inputs on every on_calc, so set it
        # via the slot map rather than via the attribute.
        ins = make_player_inputs(host="10.0.0.1", VolStep=3)
        ins["VolUpDown"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(deltas, [+3])
        deltas.clear()
        ins = make_player_inputs(host="10.0.0.1", VolStep=3)
        ins["VolUpDown"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertEqual(deltas, [-3])

    def test_nextprev_input_dispatches_by_value(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        actions = []
        lm._action_next = lambda: actions.append("next")
        lm._action_previous = lambda: actions.append("prev")
        lm._run_control_threaded = lambda fn, key=None: fn()
        lm._host = "10.0.0.1"
        ins = make_player_inputs(host="10.0.0.1")
        ins["NextPrev"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["next"])
        actions.clear()
        ins = make_player_inputs(host="10.0.0.1")
        ins["NextPrev"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["prev"])

    def test_marquee_disabled_emits_full_text(self):
        """maxLength = 0 disables marquee — long strings pass through
        as-is, matching the pre-marquee behaviour."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 0
        long = "Bohemian Rhapsody (Remastered 2011) - Queen"
        lm._publish_text("Title", long)
        self.assertEqual(fw.outputs["Title"], long.encode("iso-8859-15"))

    def test_marquee_short_text_passes_through_unchanged(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 12
        lm._publish_text("Title", "Yesterday")
        self.assertEqual(fw.outputs["Title"], b"Yesterday")

    def test_marquee_long_text_truncates_to_window(self):
        """First view is the leading max_len chars of the text."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 10
        lm._publish_text("Title", "Bohemian Rhapsody")
        # 10-char window starting at position 0.
        self.assertEqual(fw.outputs["Title"], b"Bohemian R")

    def test_marquee_tick_advances_position(self):
        """Each Marquee tick shifts the scroll window one character
        to the right; after enough ticks the window wraps."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 10
        lm._publish_text("Title", "Bohemian Rhapsody")
        lm._marquee_tick()
        self.assertEqual(fw.outputs["Title"], b"ohemian Rh")
        lm._marquee_tick()
        self.assertEqual(fw.outputs["Title"], b"hemian Rha")

    def test_marquee_resets_position_when_text_changes(self):
        """When the underlying text changes (new track), the scroll
        position must reset to 0 so the visualisation reads from the
        start of the new title."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 8
        lm._publish_text("Title", "First Track Long")
        lm._marquee_tick()
        lm._marquee_tick()
        # New track arrives — position must reset.
        lm._publish_text("Title", "Second Track Even Longer")
        self.assertEqual(fw.outputs["Title"], b"Second T")
        self.assertEqual(lm._marquee_state["Title"]["pos"], 0)

    def test_marquee_view_wraps_through_separator(self):
        """The view cycles past the end of the text via the three-
        space separator and reads back to the beginning. Only kicks
        in when the text is actually longer than the window."""
        view = self.mod.LogicModule._compute_marquee_view
        # "Foobar" + "   " = "Foobar   " (length 9). max_len=5 makes
        # this text scroll. pos=6 should read "   Fo" — three
        # separator chars then the start of the text again.
        self.assertEqual(view("Foobar", 6, 5), "   Fo")
        # pos = 9 (length of cycled string) wraps back to pos 0.
        self.assertEqual(view("Foobar", 9, 5), view("Foobar", 0, 5))

    def test_marquee_tick_idle_when_disabled(self):
        """Marquee tick is a no-op when no text exceeds the limit
        or maxLength is 0 — no outputs touched."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._max_text_length = 0
        lm._publish_text("Title", "Anything Goes Here Long Or Short")
        fw.outputs.clear()
        lm._marquee_tick()
        self.assertEqual(fw.outputs, {})

    def test_mark_active_station_publishes_name(self):
        """_mark_active_station writes both ActiveStation (index) and
        ActiveStationName (string) so visualisations can display the
        preset's friendly name without re-reading the Admin library."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._mark_active_station(3, "BBC Radio 1")
        self.assertEqual(fw.outputs["ActiveStation"], 3.0)
        self.assertEqual(fw.outputs["ActiveStationName"], b"BBC Radio 1")

    def test_status_poll_offline_clears_allowed_flags(self):
        """Lost contact must zero every *Allowed output so the
        visualisation doesn't keep inviting clicks the player would
        reject."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        # Seed with queue playback so the *Allowed bits start at 1.
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "transportActions": "Play, Stop, Pause, Seek, Next, Previous",
        })
        self.assertEqual(fw.outputs["PlayAllowed"], 1)
        # Now go offline.
        lm._apply_status_poll(False, None, None, None, "", "")
        for k in ("PlayAllowed", "PauseAllowed", "StopAllowed",
                  "NextAllowed", "PrevAllowed",
                  "ShuffleAllowed", "RepeatAllowed"):
            self.assertEqual(fw.outputs[k], 0, k)

    def test_notify_clears_artist_album_on_track_change(self):
        """When playback moves from a track with artist/album (Spotify)
        to a radio stream (no <dc:creator>/<upnp:album>), the new
        track's metadata block is present but those tags are absent.
        The parser must surface them as empty strings and the LBS
        must overwrite the outputs — otherwise the Spotify artist
        leaks into the radio display."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        # Step 1: Spotify track with rich metadata.
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "title": "Yesterday",
            "artist": "The Beatles",
            "album": "Help!",
            "trackUri": "x-sonos-spotify:track:abc",
        })
        self.assertEqual(fw.outputs["Artist"], b"The Beatles")
        self.assertEqual(fw.outputs["Album"], b"Help!")
        # Step 2: switch to a radio stream — metadata block present
        # but no creator / album tags. parse_notify defaults those to
        # empty strings; the LBS must overwrite, not preserve.
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "title": "",
            "artist": "",
            "album": "",
            "streamContent": "BBC Radio 1",
            "trackUri": "x-sonosapi-stream:s12345",
        })
        self.assertEqual(fw.outputs["Artist"], b"")
        self.assertEqual(fw.outputs["Album"], b"")
        # Title comes from streamContent for radio.
        self.assertEqual(fw.outputs["Title"], b"BBC Radio 1")

    def test_parse_notify_defaults_metadata_keys_to_empty(self):
        """When parse_notify sees a CurrentTrackMetaData block but
        the inner tags are absent (radio streams), it must surface
        artist / album / albumArtURI / streamContent as empty strings
        rather than omit them — that's what lets the LBS distinguish
        "track changed, no artist" from "no metadata in this notify"."""
        sample = (
            '<e:propertyset><e:property><LastChange>&lt;Event&gt;'
            '&lt;InstanceID val=&quot;0&quot;&gt;'
            '&lt;CurrentTrackMetaData val=&quot;'
            '&amp;lt;DIDL-Lite&amp;gt;&amp;lt;item&amp;gt;'
            '&amp;lt;upnp:class&amp;gt;object.item.audioItem.audioBroadcast&amp;lt;/upnp:class&amp;gt;'
            '&amp;lt;/item&amp;gt;&amp;lt;/DIDL-Lite&amp;gt;'
            '&quot;/&gt;'
            '&lt;/InstanceID&gt;&lt;/Event&gt;'
            '</LastChange></e:property></e:propertyset>'
        )
        r = self.mod.parse_notify(sample)
        # Metadata block was present → every metadata-derived key
        # surfaces, even empty.
        self.assertEqual(r["title"],         "")
        self.assertEqual(r["artist"],        "")
        self.assertEqual(r["album"],         "")
        self.assertEqual(r["albumArtURI"],   "")
        self.assertEqual(r["streamContent"], "")

    def test_apply_notify_publishes_album_and_group_info(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        lm._apply_notify_parsed({
            "state":       "PLAYING",
            "playMode":    "SHUFFLE",
            "album":       "Abbey Road",
            "albumArtURI": "/getaa?u=xyz",
            "trackUri":    "x-rincon:RINCON_MASTER",
            "title":       "Come Together",
            "artist":      "Beatles",
        })
        self.assertEqual(fw.outputs["Album"], b"Abbey Road")
        # Album art made absolute against this player's IP
        self.assertEqual(fw.outputs["AlbumArtURI"], b"http://10.0.0.5:1400/getaa?u=xyz")
        # Slave because trackUri is x-rincon:
        self.assertEqual(fw.outputs["IsCoordinator"], 0)
        self.assertEqual(fw.outputs["GroupInfo"], b"RINCON_MASTER")
        # PlayMode SHUFFLE -> shuffle + repeat-all
        self.assertEqual(fw.outputs["ShuffleState"], 1)
        self.assertEqual(fw.outputs["RepeatState"], 1)
        # Discrete state booleans
        self.assertEqual(fw.outputs["IsPlaying"], 1)

    def test_apply_notify_coordinator_when_track_uri_not_xrincon(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        lm._apply_notify_parsed({
            "state": "PLAYING",
            "trackUri": "x-sonosapi-stream:s24939",
            "title": "Foo",
        })
        self.assertEqual(fw.outputs["IsCoordinator"], 1)
        self.assertEqual(fw.outputs["GroupInfo"], b"")

    def test_absolute_album_art_keeps_http_urls(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm._host = "10.0.0.5"
        self.assertEqual(lm._absolute_album_art("/getaa?u=a"),
                         "http://10.0.0.5:1400/getaa?u=a")
        # External URL stays intact
        self.assertEqual(lm._absolute_album_art("https://i.scdn.co/foo.jpg"),
                         "https://i.scdn.co/foo.jpg")
        self.assertEqual(lm._absolute_album_art(""), "")


# ---------------------------------------------------------------------------
# Minimal `requests` stub so module import works in CI even without the
# requests library installed. Tests never actually issue HTTP.
# ---------------------------------------------------------------------------

class _StreamResp:
    """requests.Response stand-in for stream=True reads (raw.read)."""

    def __init__(self, body, status_code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.status_code = status_code
        self.text = body.decode("utf-8", "replace")
        self.content = body
        self.headers = {}
        self._buf = body
        self.raw = self
        self.closed = False

    def read(self, n=-1, decode_content=False):
        out, self._buf = (self._buf, b"") if n < 0 else (self._buf[:n], self._buf[n:])
        return out

    def close(self):
        self.closed = True


def _make_requests_stub():
    import types
    mod = types.ModuleType("requests")
    class _Exc:
        class RequestException(Exception): pass
    mod.exceptions = _Exc
    def post(*a, **k): raise _Exc.RequestException("stub")
    def get(*a, **k):  raise _Exc.RequestException("stub")
    def request(*a, **k): raise _Exc.RequestException("stub")
    mod.post = post
    mod.get = get
    mod.request = request
    return mod


class TestSonosAdmin(unittest.TestCase):
    """LBS 22001 admin module: registry CRUD, MAC normalization, helpers."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(ADMIN_PY, "sonos_admin_22001")

    def setUp(self):
        # Fresh registry per test.
        with self.mod._registry_lock:
            self.mod._players.clear()
            self.mod._stations.clear()
            self.mod._ignored.clear()
            for k in list(self.mod._cloud.keys()):
                self.mod._cloud[k] = "" if isinstance(self.mod._cloud[k], str) else 0

    def test_norm_mac(self):
        n = self.mod._norm_mac
        self.assertEqual(n("00:0E:58:AB:CD:EF"), "00:0e:58:ab:cd:ef")
        self.assertEqual(n("000e58abcdef"),       "00:0e:58:ab:cd:ef")
        self.assertEqual(n("00-0E-58-AB-CD-EF"),  "00:0e:58:ab:cd:ef")
        self.assertEqual(n(""), "")
        self.assertEqual(n("not-a-mac"), "")
        self.assertEqual(n("00:0E:58:AB:CD"), "")   # too short

    def test_is_ip(self):
        ip = self.mod._is_ip
        self.assertTrue(ip("192.168.1.50"))
        self.assertTrue(ip("10.0.0.1"))
        self.assertFalse(ip("256.0.0.1"))
        self.assertFalse(ip("1.2.3"))
        self.assertFalse(ip("not.an.ip.4"))
        self.assertFalse(ip(""))

    def test_resolve_host_for_ip_literal_passes_through(self):
        self.assertEqual(self.mod.resolve_host("192.168.1.50"), "192.168.1.50")
        self.assertEqual(self.mod.resolve_host(""), "")

    def test_resolve_host_by_name_in_registry(self):
        with self.mod._registry_lock:
            self.mod._players["x"] = {
                "id": "x", "name": "livingroom", "ip": "10.0.0.42",
                "mac": "", "uuid": "", "model": "", "source": "manual",
            }
        self.assertEqual(self.mod.resolve_host("livingroom"), "10.0.0.42")
        self.assertEqual(self.mod.resolve_host("LIVINGROOM"), "10.0.0.42")
        self.assertEqual(self.mod.resolve_host("missing"), "")

    def test_resolve_host_by_mac_in_registry(self):
        with self.mod._registry_lock:
            self.mod._players["x"] = {
                "id": "x", "name": "lr", "zoneName": "Living Room",
                "ip": "10.0.0.42", "mac": "00:0e:58:ab:cd:ef",
                "uuid": "", "model": "", "source": "manual",
            }
        self.assertEqual(self.mod.resolve_host("00:0E:58:AB:CD:EF"), "10.0.0.42")

    def test_resolve_host_by_uuid_in_registry(self):
        """UUID (RINCON_xxx) is the recommended Host value; admin must
        resolve it to the current IP."""
        with self.mod._registry_lock:
            self.mod._players["x"] = {
                "id": "x", "name": "", "zoneName": "Bedroom",
                "ip": "10.0.0.99", "mac": "", "uuid": "RINCON_AABBCC112233",
                "model": "", "source": "ssdp",
            }
        self.assertEqual(self.mod.resolve_host("RINCON_AABBCC112233"), "10.0.0.99")

    def test_resolve_host_prefers_uuid_match_over_name_match(self):
        """IP-swap defense: when the Host input is a UUID and another
        record happens to carry that string as its *name*, the UUID
        match must still win. Otherwise a stale/leftover record could
        hijack the resolution."""
        with self.mod._registry_lock:
            # Record A: name happens to equal the UUID string (unusual
            # but possible if someone typed a UUID into a custom name).
            self.mod._players["a"] = {
                "id": "a", "name": "RINCON_AABBCC112233", "zoneName": "",
                "ip": "10.0.0.11", "mac": "", "uuid": "",
                "model": "", "source": "manual",
            }
            # Record B: the real device with that UUID, at its real IP.
            self.mod._players["b"] = {
                "id": "b", "name": "Bedroom", "zoneName": "Bedroom",
                "ip": "10.0.0.22", "mac": "", "uuid": "RINCON_AABBCC112233",
                "model": "PLAY:1", "source": "ssdp",
            }
        self.assertEqual(
            self.mod.resolve_host("RINCON_AABBCC112233"), "10.0.0.22")

    def test_scan_and_merge_updates_by_uuid_not_by_ip(self):
        """IP-swap defense: when SSDP returns a device at a new IP
        that matches an existing record's UUID, update that record's
        IP — don't walk the registry looking for an IP match. Otherwise
        a DHCP renumber where speaker A gets speaker B's old IP would
        cause B's record (still at the old IP) to be rewritten with
        A's data."""
        with self.mod._registry_lock:
            self.mod._players["a"] = {
                "id": "a", "name": "A", "zoneName": "Kitchen",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_AAAA",
                "model": "PLAY:1", "source": "ssdp", "lastSeen": 0,
            }
            self.mod._players["b"] = {
                "id": "b", "name": "B", "zoneName": "Office",
                "ip": "10.0.0.60", "mac": "", "uuid": "RINCON_BBBB",
                "model": "PLAY:1", "source": "ssdp", "lastSeen": 0,
            }
        # DHCP rotates: speaker B now answers at 10.0.0.50 (A's old
        # IP). Only one scan hit arrives — for B at its new IP.
        fake_hit = {
            "ip": "10.0.0.50",
            "uuid": "RINCON_BBBB",
            "zoneName": "Office",
            "model": "PLAY:1",
        }
        orig_scan = self.mod._ssdp_scan
        orig_arp = self.mod._read_arp_table
        orig_mac = self.mod._resolve_mac_for_ip
        self.mod._ssdp_scan = lambda timeout_sec=4, known=None: [fake_hit]
        self.mod._read_arp_table = lambda: {}
        self.mod._resolve_mac_for_ip = lambda ip: ""
        try:
            self.mod.scan_and_merge(timeout_sec=0)
        finally:
            self.mod._ssdp_scan = orig_scan
            self.mod._read_arp_table = orig_arp
            self.mod._resolve_mac_for_ip = orig_mac
        # B's record moved to the new IP…
        self.assertEqual(self.mod._players["b"]["ip"], "10.0.0.50")
        self.assertEqual(self.mod._players["b"]["uuid"], "RINCON_BBBB")
        # …and A was NOT touched. This is the critical assertion: a
        # pre-fix scan_and_merge would have overwritten A's record
        # because its ip==10.0.0.50 matched the incoming scan.
        self.assertEqual(self.mod._players["a"]["uuid"], "RINCON_AAAA")
        self.assertEqual(self.mod._players["a"]["zoneName"], "Kitchen")
        # A's old IP now belongs to B, so A must not keep it: a Player
        # block addressed by A's name would otherwise control B. A gets
        # its real IP back when its own UUID answers a scan.
        self.assertEqual(self.mod._players["a"]["ip"], "")

    def _players_abc(self):
        with self.mod._registry_lock:
            self.mod._players.clear()
            self.mod._groups.clear()
            for pid in ("a", "b", "c"):
                self.mod._players[pid] = {
                    "id": pid, "name": pid.upper(), "zoneName": "", "ip": "10.0.1." + str(ord(pid)),
                    "mac": "", "uuid": "RINCON_" + pid.upper(), "model": "", "source": "ssdp"}
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return lm

    def test_update_is_all_or_nothing(self):
        lm = self._players_abc()
        with self.assertRaises(ValueError):
            lm.api_update_player("a", {"name": "Renamed", "ip": "not-an-ip"})
        self.assertEqual(self.mod._players["a"]["name"], "A")
        sid = lm.api_add_station({"name": "R1", "uri": "http://r1"})["station"]["id"]
        with self.assertRaises(ValueError):
            lm.api_update_station(sid, {"name": "Changed", "index": 3})
        self.assertEqual(self.mod._stations[sid]["name"], "R1")
        with self.mod._registry_lock:
            self.mod._stations.clear()

    def test_group_master_change_refilters_members(self):
        lm = self._players_abc()
        gid = lm.api_add_group({"name": "G", "master": "a", "members": ["b", "c"]})["group"]["id"]
        lm.api_update_group(gid, {"master": "b"})
        g = self.mod._groups[gid]
        self.assertEqual(g["master"], "b")
        self.assertEqual(g["members"], ["c"])
        with self.assertRaises(ValueError):
            lm.api_update_group(gid, {"master": ""})
        with self.assertRaises(ValueError):
            lm.api_update_group(gid, {"name": "New", "members": ["zz"]})
        self.assertEqual(self.mod._groups[gid]["name"], "G")

    def test_removing_player_cleans_group_presets(self):
        lm = self._players_abc()
        g1 = lm.api_add_group({"name": "G1", "master": "a", "members": ["b", "c"]})["group"]["id"]
        g2 = lm.api_add_group({"name": "G2", "master": "b", "members": ["a"]})["group"]["id"]
        g3 = lm.api_add_group({"name": "G3", "master": "a", "members": []})["group"]["id"]
        lm.api_remove_player("a")
        self.assertEqual(self.mod._groups[g1]["master"], "b")
        self.assertEqual(self.mod._groups[g1]["members"], ["c"])
        self.assertEqual(self.mod._groups[g2]["members"], [])
        self.assertNotIn(g3, self.mod._groups)
        with self.mod._registry_lock:
            self.mod._groups.clear()

    def test_ssdp_uuid_ignores_embedded_device_suffix(self):
        u = self.mod._speaker_uuid
        self.assertEqual(u("uuid:RINCON_000E58AABBCC01400_MR::urn:schemas-upnp-org:service:AVTransport:1"),
                         "RINCON_000E58AABBCC01400")
        self.assertEqual(u("uuid:RINCON_000E58AABBCC01400_MS::urn:x"), "RINCON_000E58AABBCC01400")
        self.assertEqual(u("uuid:RINCON_000E58AABBCC01400::urn:x"), "RINCON_000E58AABBCC01400")
        self.assertEqual(u(""), "")

    def test_scan_collects_all_replies_then_uses_description_udn(self):
        """Replies for embedded devices (_MR) must not create a second
        player, and descriptions are fetched after the receive loop."""
        replies = [
            (b"HTTP/1.1 200 OK\r\nSERVER: Linux UPnP/1.0 Sonos/70\r\n"
             b"USN: uuid:RINCON_000E58AABBCC01400_MR::urn:x\r\n"
             b"LOCATION: http://10.0.0.5:1400/xml/device_description.xml\r\n\r\n", ("10.0.0.5", 1900)),
            (b"HTTP/1.1 200 OK\r\nSERVER: Linux UPnP/1.0 Sonos/70\r\n"
             b"USN: uuid:RINCON_000E58AABBCC01400::urn:x\r\n"
             b"LOCATION: http://10.0.0.5:1400/xml/device_description.xml\r\n\r\n", ("10.0.0.5", 1900)),
        ]

        class _Sock:
            def __init__(s, *a): pass
            def setsockopt(s, *a): pass
            def settimeout(s, *a): pass
            def sendto(s, *a): pass
            def close(s): pass
            def recvfrom(s, n):
                if replies:
                    return replies.pop(0)
                raise self.mod.socket.timeout()
        orig_sock, orig_info = self.mod.socket.socket, self.mod._fetch_device_info
        self.mod.socket.socket = _Sock
        self.mod._fetch_device_info = lambda loc: {
            "model": "One", "zoneName": "Kitchen & Co", "uuid": "RINCON_000E58AABBCC01400"}
        try:
            out = self.mod._ssdp_scan(timeout_sec=0.3)
        finally:
            self.mod.socket.socket, self.mod._fetch_device_info = orig_sock, orig_info
        self.assertEqual(out, [{"ip": "10.0.0.5", "uuid": "RINCON_000E58AABBCC01400",
                                "model": "One", "zoneName": "Kitchen & Co"}])

    def test_hidden_devices_not_added_and_flagged(self):
        self._players_abc()
        hits = [{"ip": "10.0.1.150", "uuid": "RINCON_SUB", "zoneName": "Woonkamer", "model": "Sub"},
                {"ip": "10.0.1.98", "uuid": "RINCON_B", "zoneName": "", "model": ""}]
        orig = (self.mod._ssdp_scan, self.mod._read_arp_table,
                self.mod._resolve_mac_for_ip, self.mod._fetch_topology,
                self.mod._fetch_device_info)
        self.mod._ssdp_scan = lambda timeout_sec=4, known=None: hits

        def topo(hidden):
            return lambda ip, timeout=3, **_kw: {
                "RINCON_SUB": {"ip": "10.0.1.150", "zoneName": "Woonkamer", "hidden": True},
                "RINCON_B": {"ip": "10.0.1.98", "zoneName": "", "hidden": hidden}}
        self.mod._read_arp_table = lambda: {}
        self.mod._resolve_mac_for_ip = lambda ip: ""
        self.mod._fetch_topology = topo(True)
        try:
            self.mod.scan_and_merge(timeout_sec=0)
            self.assertNotIn("RINCON_SUB", self.mod._players)
            self.assertTrue(self.mod._players["b"].get("hidden"))
            # A household that could not be read keeps the flag.
            self.mod._fetch_device_info = lambda loc: {}
            self.mod._fetch_topology = lambda ip, timeout=3, **_kw: {
                "RINCON_X": {"ip": "10.0.9.1", "zoneName": "", "hidden": False}}
            self.mod.scan_and_merge(timeout_sec=0)
            self.assertTrue(self.mod._players["b"].get("hidden"))
            self.mod._fetch_topology = topo(False)
            self.mod.scan_and_merge(timeout_sec=0)
            self.assertNotIn("hidden", self.mod._players["b"])
        finally:
            (self.mod._ssdp_scan, self.mod._read_arp_table,
             self.mod._resolve_mac_for_ip, self.mod._fetch_topology,
             self.mod._fetch_device_info) = orig
            with self.mod._registry_lock:
                self.mod._players.clear()

    def test_hidden_uuids_parsed_from_topology(self):
        state = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_A">'
                 '<ZoneGroupMember UUID="RINCON_A" ZoneName="TV"><Satellite UUID="RINCON_SUB" '
                 'Invisible="1"/></ZoneGroupMember><ZoneGroupMember UUID="RINCON_R" Invisible="1"/>'
                 '<ZoneGroupMember UUID="RINCON_BOOST" IsZoneBridge="1"/></ZoneGroup></ZoneGroups>'
                 '</ZoneGroupState>')
        esc = state.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

        body = "<s:Envelope><ZoneGroupState>" + esc + "</ZoneGroupState></s:Envelope>"
        orig = self.mod._http
        self.mod._http = lambda *a, **k: _StreamResp(body)
        try:
            self.assertEqual(self.mod._fetch_hidden_uuids("10.0.0.1"),
                             {"RINCON_SUB", "RINCON_R", "RINCON_BOOST"})
        finally:
            self.mod._http = orig

    def test_player_preset_rename_keeps_metadata(self):
        lm = self._players_abc()
        lm.api_set_player_preset("a", 2, {"name": "Spot", "uri": "x-sonos-spotify:abc",
                                          "metadata": "<DIDL/>", "type": "spotify"})
        lm.api_set_player_preset("a", 2, {"name": "Spotify mix", "uri": "x-sonos-spotify:abc"})
        ps = [p for p in self.mod._players["a"]["presets"] if p["slot"] == 2][0]
        self.assertEqual((ps["name"], ps["metadata"], ps["type"]),
                         ("Spotify mix", "<DIDL/>", "spotify"))
        lm.api_set_player_preset("a", 2, {"name": "Other", "uri": "http://radio"})
        ps = [p for p in self.mod._players["a"]["presets"] if p["slot"] == 2][0]
        self.assertEqual(ps["metadata"], "")

    def test_sound_upload_type_comes_from_content(self):
        import base64
        lm = self._players_abc()
        html = base64.b64encode(b"<script>alert(1)</script>").decode()
        with self.assertRaises(ValueError):
            lm.api_add_sound({"name": "x", "mime": "audio/mpeg", "data_b64": html})
        mp3 = base64.b64encode(b"ID3\x04\x00" + b"\x00" * 64).decode()
        r = lm.api_add_sound({"name": "bel", "filename": "bel<1>.mp3",
                              "mime": "text/html\r\nX-Evil: 1", "data_b64": mp3})
        sid = r["sound"]["id"]
        try:
            self.assertEqual(self.mod._sounds[sid]["mime"], "audio/mpeg")
            self.assertNotIn("<", self.mod._sounds[sid]["filename"])
        finally:
            lm.api_remove_sound(sid)

    def test_last_error_only_cleared_by_its_source(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._write_error("PERSIST_CORRUPT")
        lm._post_discovery([])
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_CORRUPT")
        # A scan error neither hides PERSIST_CORRUPT nor, once the scan
        # works again, clears it: saving is still switched off.
        lm._write_error("DISCOVERY: boom")
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_CORRUPT")
        lm._post_discovery([])
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_CORRUPT")
        lm._clear_error("PERSIST_CORRUPT")
        self.assertEqual(fw.outputs["LastError"], b"")
        # Alone, a scan error shows and is cleared by the next good scan.
        lm._write_error("DISCOVERY: boom")
        self.assertEqual(fw.outputs["LastError"], b"DISCOVERY: boom")
        lm._post_discovery([])
        self.assertEqual(fw.outputs["LastError"], b"")

    def test_browse_pages_until_total(self):
        calls = []

        def page(host, oid, start, count, timeout):
            calls.append((start, count))
            n = min(count, 250 - start)
            return [{"title": str(start + i)} for i in range(n)], 250
        orig = self.mod._browse_page
        self.mod._browse_page = page
        try:
            items = self.mod.browse_content("10.0.0.1", "FV:2", count=500)
        finally:
            self.mod._browse_page = orig
        self.assertEqual(len(items), 250)
        self.assertEqual(calls, [(0, 100), (100, 100), (200, 100)])

        # Unparsable entries (no title/res) are dropped, but paging
        # still advances by what the player returned: no duplicates.
        calls.clear()

        def lossy(host, oid, start, count, timeout):
            calls.append(start)
            n = min(count, 150 - start)
            got = [{"title": str(start + i)} for i in range(n) if (start + i) % 10]
            return got, 150, n
        self.mod._browse_page = lossy
        try:
            items = self.mod.browse_content("10.0.0.1", "FV:2", count=500)
        finally:
            self.mod._browse_page = orig
        self.assertEqual(calls, [0, 100])
        titles = [i["title"] for i in items]
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(len(titles), 135)
        self.mod._browse_page = lambda *a: None
        try:
            self.assertEqual(self.mod.browse_content("10.0.0.1"), [])
            with self.assertRaises(ValueError):
                self.mod.browse_content("10.0.0.1", raise_errors=True)
        finally:
            self.mod._browse_page = orig

    def test_numeric_entities_decoded(self):
        self.assertEqual(self.mod._unescape_xml("Rock &#39;n&#x2019; roll &amp;#39;"),
                         "Rock 'n\u2019 roll &#39;")

    def test_cloud_authorized_respects_expiry(self):
        with self.mod._registry_lock:
            saved = dict(self.mod._cloud)
            self.mod._cloud.update(accessToken="t", expiresAt=time.time() - 10)
        try:
            self.assertFalse(self.mod._cloud_authorized())
            with self.mod._registry_lock:
                self.mod._cloud["expiresAt"] = time.time() + 100
            self.assertTrue(self.mod._cloud_authorized())
        finally:
            with self.mod._registry_lock:
                self.mod._cloud.clear()
                self.mod._cloud.update(saved)

    def test_player_record_lookup_by_registry_id(self):
        self._players_abc()
        self.assertEqual(self.mod.get_player_record("b")["uuid"], "RINCON_B")

    def test_scan_uuid_match_beats_stale_mac(self):
        """A stale ARP entry gives speaker B the MAC that is stored on
        A's record; B must still land on B's record (by UUID)."""
        self._players_abc()
        with self.mod._registry_lock:
            self.mod._players["a"]["mac"] = "00:0e:58:00:00:0a"
        orig = (self.mod._ssdp_scan, self.mod._read_arp_table, self.mod._resolve_mac_for_ip)
        self.mod._ssdp_scan = lambda timeout_sec=4, known=None: [
            {"ip": "10.0.1.200", "uuid": "RINCON_B", "zoneName": "", "model": ""}]
        self.mod._read_arp_table = lambda: {"10.0.1.200": "00:0e:58:00:00:0a"}
        self.mod._resolve_mac_for_ip = lambda ip: ""
        try:
            self.mod.scan_and_merge(timeout_sec=0)
        finally:
            self.mod._ssdp_scan, self.mod._read_arp_table, self.mod._resolve_mac_for_ip = orig
        self.assertEqual(self.mod._players["b"]["ip"], "10.0.1.200")
        self.assertEqual(self.mod._players["a"]["ip"], "10.0.1.97")
        self.assertEqual(self.mod._players["a"]["uuid"], "RINCON_A")
        with self.mod._registry_lock:
            self.mod._players.clear()

    def test_scan_and_merge_fills_identity_on_incomplete_record(self):
        """The narrow IP-fallback remains: a manually-added record
        that carries ONLY an IP (no UUID, no MAC) gets its identity
        populated by the SSDP hit at that same IP, so hand-added
        rows are discoverable and integrated rather than duplicated."""
        with self.mod._registry_lock:
            self.mod._players["manual"] = {
                "id": "manual", "name": "", "zoneName": "",
                "ip": "10.0.0.77", "mac": "", "uuid": "",
                "model": "", "source": "manual", "lastSeen": 0,
            }
        fake_hit = {
            "ip": "10.0.0.77",
            "uuid": "RINCON_NEWFOUND",
            "zoneName": "Guest Room",
            "model": "PLAY:3",
        }
        orig_scan = self.mod._ssdp_scan
        orig_arp = self.mod._read_arp_table
        orig_mac = self.mod._resolve_mac_for_ip
        self.mod._ssdp_scan = lambda timeout_sec=4, known=None: [fake_hit]
        self.mod._read_arp_table = lambda: {"10.0.0.77": "00:0e:58:aa:bb:cc"}
        self.mod._resolve_mac_for_ip = lambda ip: ""
        try:
            self.mod.scan_and_merge(timeout_sec=0)
        finally:
            self.mod._ssdp_scan = orig_scan
            self.mod._read_arp_table = orig_arp
            self.mod._resolve_mac_for_ip = orig_mac
        rec = self.mod._players["manual"]
        self.assertEqual(rec["uuid"], "RINCON_NEWFOUND")
        self.assertEqual(rec["mac"], "00:0e:58:aa:bb:cc")
        self.assertEqual(rec["zoneName"], "Guest Room")
        # No duplicate created.
        self.assertEqual(len(self.mod._players), 1)

    def test_player_record_carries_zone_name(self):
        """SSDP-discovered and manually-added records must carry zoneName
        so the Admin UI can display it."""
        with self.mod._registry_lock:
            self.mod._players["x"] = {
                "id": "x", "name": "", "zoneName": "Kitchen",
                "ip": "10.0.0.5", "mac": "", "uuid": "RINCON_DEAD",
                "model": "PLAY:1", "source": "ssdp",
            }
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        listing = lm.api_list_players()
        self.assertEqual(len(listing["players"]), 1)
        self.assertEqual(listing["players"][0]["zoneName"], "Kitchen")
        self.assertEqual(listing["players"][0]["uuid"], "RINCON_DEAD")

    def test_parse_didl_items_extracts_favorites(self):
        """The Browse(FV:2) response wraps DIDL-Lite items. The parser must
        pull out title, URI, music-service metadata, and classify by type."""
        sample = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            '<item id="FV:2/0" parentID="FV:2" restricted="true">'
            '<dc:title>BBC Radio 1</dc:title>'
            '<upnp:class>object.itemobject.item.sonos-favorite</upnp:class>'
            '<res protocolInfo="x-sonosapi-stream:*:audio/x-rincon-mp3radio:*">'
            'x-sonosapi-stream:s24939?sid=254&amp;flags=8224&amp;sn=0</res>'
            '<r:resMD>&lt;DIDL-Lite&gt;&lt;item&gt;&lt;dc:title&gt;BBC Radio 1'
            '&lt;/dc:title&gt;&lt;upnp:class&gt;object.item.audioItem.audioBroadcast'
            '&lt;/upnp:class&gt;&lt;desc id=&quot;cdudn&quot;&gt;'
            'SA_RINCON65031_X_#Svc65031-0&lt;/desc&gt;&lt;/item&gt;&lt;/DIDL-Lite&gt;'
            '</r:resMD>'
            '</item>'
            '<item id="FV:2/1" parentID="FV:2" restricted="true">'
            '<dc:title>Local Stream</dc:title>'
            '<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>'
            '<res>x-rincon-mp3radio://stream.example.com/r1.mp3</res>'
            '</item>'
            '</DIDL-Lite>'
        )
        items = self.mod._parse_didl_items(sample)
        self.assertEqual(len(items), 2)
        # First item: TuneIn-bound favorite with full metadata
        self.assertEqual(items[0]["title"], "BBC Radio 1")
        self.assertEqual(items[0]["type"], "radio")
        self.assertIn("x-sonosapi-stream:s24939", items[0]["uri"])
        # & should be decoded back to its literal form
        self.assertIn("&", items[0]["uri"])
        # The metadata must survive the round-trip with the SMAPI binding
        self.assertIn("SA_RINCON65031", items[0]["metadata"])
        self.assertIn("audioBroadcast", items[0]["metadata"])
        # Second item: direct stream, no metadata
        self.assertEqual(items[1]["title"], "Local Stream")
        self.assertEqual(items[1]["type"], "radio")
        self.assertEqual(items[1]["metadata"], "")
        self.assertEqual(items[1]["uri"], "x-rincon-mp3radio://stream.example.com/r1.mp3")

    def test_classify_recognises_x_rincon_stream_as_source(self):
        """Line-in URIs from a Sonos Connect:Amp / Port / Five / Beam
        live at x-rincon-stream:<that-player's-UUID>. The classifier
        must report 'source' so the UI groups them apart from radio."""
        self.assertEqual(self.mod._classify("", "x-rincon-stream:RINCON_AABBCC"), "source")
        self.assertEqual(self.mod._classify("object.item.audioItem.audioInput", "anything"), "source")

    def test_api_player_favorites_prepends_line_in_source(self):
        """When AI: returns nothing (older firmware) the favorites
        endpoint falls back to a synthetic Line-In entry built from the
        player's UUID so cross-room source routing still works."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            self.mod._players["lr"] = {
                "id": "lr", "name": "lr", "zoneName": "Living Room",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_AABBCC",
                "model": "Connect:Amp", "source": "ssdp",
            }
        # Stub the SOAP browse so both FV:2 and AI: return nothing.
        original = self.mod.browse_content
        try:
            self.mod.browse_content = lambda *a, **kw: []
            r = lm.api_player_favorites("lr")
        finally:
            self.mod.browse_content = original
        self.assertEqual(len(r["favorites"]), 1)
        first = r["favorites"][0]
        self.assertEqual(first["type"], "source")
        self.assertEqual(first["title"], "Line-In (Living Room)")
        self.assertEqual(first["uri"], "x-rincon-stream:RINCON_AABBCC")

    def test_api_player_favorites_includes_real_ai_browse(self):
        """When AI: returns real audio-input items (Line-In on Connect,
        Bluetooth on Era 100, TV on Beam, …) they're each tagged
        type=source, the zone name is appended to the title, and the
        synthetic fallback is NOT added. The order is sources first,
        then FV:2 favorites."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            self.mod._players["era"] = {
                "id": "era", "name": "era", "zoneName": "Living Room",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_ERA",
                "model": "Era 100", "source": "ssdp",
            }
        original = self.mod.browse_content
        try:
            # browse_content(ip, object_id, ...) — return different
            # lists for FV:2 vs AI: so we can verify both reach the
            # response.
            def fake_browse(ip, object_id="FV:2", **_kw):
                if object_id == "AI:":
                    return [
                        {"title": "Line-In", "class": "object.item.audioItem.audioBroadcast",
                         "uri": "x-rincon-stream:RINCON_ERA", "metadata": "", "type": "radio"},
                        {"title": "Bluetooth", "class": "object.item.audioItem.audioInput",
                         "uri": "x-sonos-bt:RINCON_ERA", "metadata": "", "type": "source"},
                    ]
                if object_id == "FV:2":
                    return [
                        {"title": "BBC R1", "class": "object.itemobject.item.sonos-favorite",
                         "uri": "x-sonosapi-stream:s1", "metadata": "<DIDL/>", "type": "radio"},
                    ]
                return []
            self.mod.browse_content = fake_browse
            r = lm.api_player_favorites("era")
        finally:
            self.mod.browse_content = original
        self.assertEqual(len(r["favorites"]), 3)
        # First two are sources (with zone name appended) and BOTH must
        # be tagged source even though one had upnp class audioBroadcast.
        self.assertEqual(r["favorites"][0]["title"], "Line-In (Living Room)")
        self.assertEqual(r["favorites"][0]["type"], "source")
        self.assertEqual(r["favorites"][1]["title"], "Bluetooth (Living Room)")
        self.assertEqual(r["favorites"][1]["type"], "source")
        # Third is the radio favorite, untouched.
        self.assertEqual(r["favorites"][2]["title"], "BBC R1")
        self.assertEqual(r["favorites"][2]["type"], "radio")

    def test_api_add_station_captures_optional_type(self):
        """When the integrator adds a favorite as a preset the type tag
        (source/radio/playlist/track) is captured so the Presets table
        can render it. Existing callers that omit type don't break;
        record just has type=""."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        r = lm.api_add_station({"name": "BT", "uri": "x-sonos-bt:X",
                                "metadata": "", "type": "source"})
        self.assertEqual(r["station"]["type"], "source")
        r2 = lm.api_add_station({"name": "Manual", "uri": "http://x"})
        self.assertEqual(r2["station"]["type"], "")

    def test_parse_didl_items_extracts_spotify_playlist_favorite(self):
        """Sonos favorites for Spotify playlists are wrapped in the
        generic sonos-favorite class — the actual playlistContainer
        class lives inside the resMD. The parser must peek there so
        the playlist gets classified as 'playlist' (not 'other'),
        otherwise the Admin UI used to display only radio favorites."""
        sample = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            '<item id="FV:2/9" parentID="FV:2" restricted="true">'
            '<dc:title>My Spotify Playlist</dc:title>'
            '<upnp:class>object.itemobject.item.sonos-favorite</upnp:class>'
            '<res protocolInfo="x-rincon-cpcontainer:*:*:*">'
            'x-rincon-cpcontainer:1006206cspotify%3aplaylist%3aXYZ?sid=9&amp;flags=8300&amp;sn=1</res>'
            '<r:resMD>&lt;DIDL-Lite&gt;&lt;item&gt;&lt;upnp:class&gt;'
            'object.container.playlistContainer&lt;/upnp:class&gt;'
            '&lt;desc id=&quot;cdudn&quot;&gt;SA_RINCON3079_X_#Svc3079-0&lt;/desc&gt;'
            '&lt;/item&gt;&lt;/DIDL-Lite&gt;</r:resMD>'
            '</item></DIDL-Lite>'
        )
        items = self.mod._parse_didl_items(sample)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "My Spotify Playlist")
        # The inner class must drive the type classification.
        self.assertEqual(items[0]["type"], "playlist")
        self.assertIn("SA_RINCON3079", items[0]["metadata"])

    def test_classify_recognises_cpcontainer_uri_as_playlist(self):
        """Even when the favorite wrapper has no inner class info, a
        cpcontainer URI scheme must classify as playlist (Spotify /
        Apple Music / Amazon Music playlists and albums all use this)."""
        self.assertEqual(self.mod._classify("", "x-rincon-cpcontainer:1006206cspotify"), "playlist")
        self.assertEqual(self.mod._classify("object.container.playlistContainer", "anything"), "playlist")
        self.assertEqual(self.mod._classify("", "x-sonosapi-stream:s12345"), "radio")
        self.assertEqual(self.mod._classify("", "file:///jffs/settings/savedqueues.rsq#3"), "playlist")

    def test_parse_didl_items_extracts_sq_containers(self):
        """SQ: browse returns <container> blocks for Sonos Playlists
        (user-saved queues). They're not items so the original parser
        would skip them entirely. New container path must include them."""
        sample = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<container id="SQ:3" parentID="SQ:" restricted="true">'
            '<dc:title>Saturday Morning</dc:title>'
            '<upnp:class>object.container.playlistContainer</upnp:class>'
            '</container></DIDL-Lite>'
        )
        items = self.mod._parse_didl_items(sample)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Saturday Morning")
        self.assertEqual(items[0]["type"], "playlist")

    def test_publish_counters_async_uses_run_in_context(self):
        """Regression for the 'Method can't be called outside context thread'
        error: any state-mutating API method must marshal counter
        re-publishing back to node context via run_in_context."""
        fw = StubFramework()
        called = []
        # Intercept run_in_context to confirm the wrap path is taken.
        orig = fw.run_in_context
        def spy(cb, params):
            called.append(cb.__name__ if hasattr(cb, '__name__') else 'callable')
            orig(cb, params)
        fw.run_in_context = spy
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._publish_counters_async()
        self.assertEqual(called[-1], '_publish_counters')

    def test_get_station_returns_metadata(self):
        """LBS 22000 uses get_station() to retrieve the full record."""
        with self.mod._registry_lock:
            self.mod._stations["s1"] = {
                "id": "s1", "name": "BBC R1",
                "uri": "x-sonosapi-stream:s12345?sid=254",
                "metadata": "<DIDL-Lite>...SMAPI...</DIDL-Lite>",
            }
        rec = self.mod.get_station("BBC R1")
        self.assertEqual(rec["uri"], "x-sonosapi-stream:s12345?sid=254")
        self.assertIn("SMAPI", rec["metadata"])
        # Numeric index lookup also returns metadata.
        rec2 = self.mod.get_station(1)
        self.assertEqual(rec2["name"], "BBC R1")

    def test_get_station_uri_shim_unchanged(self):
        """Backwards-compat shim still returns just the URI string."""
        with self.mod._registry_lock:
            self.mod._stations["s1"] = {
                "id": "s1", "name": "X", "uri": "http://x", "metadata": "<meta/>"
            }
        self.assertEqual(self.mod.get_station_uri("X"), "http://x")
        self.assertEqual(self.mod.get_station_uri("missing"), "")

    def test_api_player_favorites_unknown_player(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.assertRaises(ValueError):
            lm.api_player_favorites("nope")

    def test_api_add_station_carries_metadata(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        r = lm.api_add_station({
            "name": "Spotify Playlist",
            "uri": "x-rincon-cpcontainer:1004206cspotify:playlist:abc",
            "metadata": "<DIDL-Lite>...spotify-binding...</DIDL-Lite>",
        })
        self.assertEqual(r["station"]["metadata"], "<DIDL-Lite>...spotify-binding...</DIDL-Lite>")
        with self.mod._registry_lock:
            self.assertIn("metadata", self.mod._stations[r["station"]["id"]])

    def test_fetch_device_info_parses_roomname_and_model(self):
        """The new _fetch_device_info helper extracts both <roomName> and
        <modelName> from a Sonos device description XML — needed so the
        Admin UI can show 'Living Room' instead of just an IP."""
        # Stub the HTTP call to return a synthetic XML.
        original = self.mod._http
        body = ("<?xml version='1.0'?><root>"
                "<device><modelName>PLAY:5</modelName>"
                "<roomName>Living Room</roomName>"
                "<UDN>uuid:RINCON_AA</UDN></device></root>")
        try:
            self.mod._http = lambda *a, **kw: _StreamResp(body)
            info = self.mod._fetch_device_info("http://10.0.0.1:1400/xml/device_description.xml")
            self.assertEqual(info["model"], "PLAY:5")
            self.assertEqual(info["zoneName"], "Living Room")
        finally:
            self.mod._http = original

    def test_get_station_uri_by_name(self):
        with self.mod._registry_lock:
            self.mod._stations["a"] = {"id": "a", "name": "Foo", "uri": "http://x"}
            self.mod._stations["b"] = {"id": "b", "name": "Bar", "uri": "http://y"}
        self.assertEqual(self.mod.get_station_uri("Foo"), "http://x")
        self.assertEqual(self.mod.get_station_uri("foo"), "http://x")
        self.assertEqual(self.mod.get_station_uri("missing"), "")

    def test_get_station_uri_by_index(self):
        with self.mod._registry_lock:
            self.mod._stations["a"] = {"id": "a", "name": "Bar", "uri": "http://y"}
            self.mod._stations["b"] = {"id": "b", "name": "Foo", "uri": "http://x"}
        # Sorted by name (case-insensitive): Bar=1, Foo=2.
        self.assertEqual(self.mod.get_station_uri(1), "http://y")
        self.assertEqual(self.mod.get_station_uri(2), "http://x")
        self.assertEqual(self.mod.get_station_uri(99), "")

    def test_admin_api_add_player_requires_ip_or_mac(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.assertRaises(ValueError):
            lm.api_add_player({"name": "lr"})
        with self.assertRaises(ValueError):
            lm.api_add_player({"name": "lr", "ip": "999.0.0.1"})

    def test_admin_api_add_remove_player(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        r = lm.api_add_player({"name": "kitchen", "ip": "10.0.0.5", "mac": "00:0e:58:ab:cd:ef"})
        self.assertEqual(r["player"]["ip"], "10.0.0.5")
        self.assertEqual(r["player"]["mac"], "00:0e:58:ab:cd:ef")
        self.assertEqual(r["player"]["source"], "manual")
        with self.mod._registry_lock:
            self.assertEqual(len(self.mod._players), 1)
        lm.api_remove_player(r["player"]["id"])
        with self.mod._registry_lock:
            self.assertEqual(len(self.mod._players), 0)

    def test_admin_api_station_crud(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        r = lm.api_add_station({"name": "Radio 1", "uri": "http://r1"})
        sid = r["station"]["id"]
        listed = lm.api_list_stations()
        self.assertEqual(len(listed["stations"]), 1)
        lm.api_update_station(sid, {"name": "Radio One"})
        with self.mod._registry_lock:
            self.assertEqual(self.mod._stations[sid]["name"], "Radio One")
        lm.api_remove_station(sid)
        with self.mod._registry_lock:
            self.assertEqual(len(self.mod._stations), 0)

    def test_persist_and_load_round_trip(self):
        """Registries serialise to retentive stores and restore on load.
        Survives a 'restart' (clear in-memory, build a stub store with
        the bytes that were set, call _load_persisted)."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        # Set up state.
        with self.mod._registry_lock:
            self.mod._players["p1"] = {"id": "p1", "name": "lr",
                "zoneName": "Living Room", "ip": "10.0.0.1", "mac": "",
                "uuid": "RINCON_LR", "model": "PLAY:5", "source": "ssdp"}
            self.mod._stations["s1"] = {"id": "s1", "name": "BBC R1",
                "uri": "http://r1", "metadata": "<DIDL/>"}
            self.mod._groups["g1"] = {"id": "g1", "name": "All",
                "master": "p1", "members": []}
            self.mod._cloud["clientId"] = "abc"
            self.mod._cloud["clientSecret"] = "topsecret"
        # Persist (runs synchronously in test because run_in_context is sync).
        lm._persist()
        # One save: packed into the three stores of one bank (B first),
        # every store below the 10,000 bytes a HomeServer keeps; the other
        # bank and the old sounds store are not touched.
        bank_b = ("PersistedGroups", "PersistedCloud", "PersistedPlayerDefaults")
        self.assertEqual(sorted(fw.stores), sorted(bank_b))
        self.assertTrue(fw.stores["PersistedGroups"].startswith(b"SSB1 1 1 1 "))
        self.assertTrue(all(len(v) <= 9000 and v.isascii() for v in fw.stores.values()))
        self.assertNotIn(b"topsecret", fw.stores["PersistedGroups"])      # packed
        self.assertEqual(saved_registry(self.mod, fw.stores)["cloud"]["clientSecret"], "topsecret")
        # Wipe registries to simulate a fresh start.
        with self.mod._registry_lock:
            self.mod._players.clear()
            self.mod._stations.clear()
            self.mod._groups.clear()
            for k in list(self.mod._cloud.keys()):
                if isinstance(self.mod._cloud[k], str):
                    self.mod._cloud[k] = ""
        # Build a stub store object that returns the captured bytes.
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store(dict):
            def __getitem__(self, k): return _Slot(fw.stores.get(k, b""))
        lm._load_persisted(_Store())
        # Registries are back.
        with self.mod._registry_lock:
            self.assertIn("p1", self.mod._players)
            self.assertEqual(self.mod._players["p1"]["zoneName"], "Living Room")
            self.assertIn("s1", self.mod._stations)
            self.assertEqual(self.mod._stations["s1"]["metadata"], "<DIDL/>")
            self.assertIn("g1", self.mod._groups)
            self.assertEqual(self.mod._groups["g1"]["master"], "p1")
            self.assertEqual(self.mod._cloud["clientId"], "abc")
            self.assertEqual(self.mod._cloud["clientSecret"], "topsecret")

    def test_load_persisted_tolerates_garbage(self):
        """Malformed JSON must NOT crash on_init — registries start empty
        and the next discovery / UI add re-populates them."""
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store:
            def __init__(self, d): self._d = d
            def __getitem__(self, k): return _Slot(self._d.get(k, b""))
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            self.mod._players.clear()
            self.mod._stations.clear()
            self.mod._groups.clear()
        # Garbage envelope → legacy fallback also garbage → nothing loads.
        store = _Store({
            "PersistedRegistry": b"\xff\xfe not json {{{{",
            "PersistedStations": b"not json {{{{",
            "PersistedGroups":   b"",
            "PersistedCloud":    b"\xff\xfe garbage",
        })
        lm._load_persisted(store)  # must not raise
        with self.mod._registry_lock:
            self.assertEqual(len(self.mod._players), 0)
            self.assertEqual(len(self.mod._stations), 0)
            self.assertEqual(len(self.mod._groups), 0)

    def test_persist_writes_only_on_real_change(self):
        """A discovery scan that only bumps lastSeen must not rewrite
        flash; sounds are only re-encoded when the sound set changes."""
        writes = []

        class _CountingFw(StubFramework):
            def set_store(inner, key, value):
                writes.append(key)
                StubFramework.set_store(inner, key, value)

        fw = _CountingFw()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            self.mod._players["p1"] = {"id": "p1", "name": "", "ip": "10.0.0.1",
                "mac": "", "uuid": "RINCON_P1", "model": "", "source": "ssdp",
                "lastSeen": 1.0}
        lm._persist()
        self.assertEqual(writes, ["PersistedGroups", "PersistedCloud", "PersistedPlayerDefaults"])
        writes.clear()
        with self.mod._registry_lock:
            self.mod._players["p1"]["lastSeen"] = 2.0
        lm._persist()
        self.assertEqual(writes, [])
        with self.mod._registry_lock:
            self.mod._players["p1"]["zoneName"] = "Keuken"
        lm._persist()               # the other bank: the save before stays whole
        self.assertEqual(writes, ["PersistedRegistry", "PersistedPlayers", "PersistedStations"])

    def test_add_sound_rejects_over_total_budget(self):
        import base64
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            for k in [k for k, r in self.mod._sounds.items()
                      if r.get("source") != "builtin"]:
                del self.mod._sounds[k]
        wav = b"RIFF\0\0\0\0WAVE"
        chunk = base64.b64encode(wav + b"x" * (self.mod.MAX_SOUND_BYTES - len(wav))).decode()
        n = self.mod.MAX_SOUNDS_TOTAL_BYTES // self.mod.MAX_SOUND_BYTES
        for i in range(n):
            lm.api_add_sound({"name": "s%d" % i, "data_b64": chunk})
            time.sleep(0.002)  # ids are millisecond timestamps
        try:
            with self.assertRaises(ValueError):
                lm.api_add_sound({"name": "one too many", "data_b64": chunk})
        finally:
            with self.mod._registry_lock:
                for k in [k for k, r in self.mod._sounds.items()
                          if r.get("source") != "builtin"]:
                    del self.mod._sounds[k]

    def test_library_from_the_old_limit_stays_and_blocks_uploads(self):
        """A library saved when 8 MB was allowed loads in full (the alarm
        sound must not vanish with an update), the page shows it as too
        large, and new uploads wait until sounds are removed."""
        import base64
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store:
            def __init__(self, d): self._d = d
            def __getitem__(self, k): return _Slot(self._d.get(k, b""))
        mod = self.mod
        self.assertEqual((mod.MAX_SOUND_BYTES, mod.MAX_SOUNDS_TOTAL_BYTES), (1 << 20, 3 << 20))
        fw = StubFramework()
        lm = mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        big = b"RIFF\0\0\0\0WAVE" + b"x" * (1900 * 1024)
        old = [{"id": "snd_%d" % i, "name": "Alarm %d" % i, "filename": "a%d.wav" % i,
                "source": "uploaded", "mime": "audio/wav", "num": i + 1,
                "data_b64": base64.b64encode(big).decode()} for i in range(3)]
        try:
            lm._load_persisted(_Store({
                "PersistedRegistry": json.dumps({"v": 1, "players": [], "stations": [], "groups": [],
                                                 "defaults": {"alarmSoundId": "snd_0"}}).encode(),
                "PersistedSounds": json.dumps(old).encode()}))
            listed = lm.api_list_sounds()
            self.assertEqual([x["id"] for x in listed["sounds"]], ["snd_0", "snd_1", "snd_2", "builtin_whoop"])
            self.assertEqual(listed["usedBytes"], 3 * len(big))
            self.assertEqual(listed["maxTotalBytes"], mod.MAX_SOUNDS_TOTAL_BYTES)
            self.assertEqual(listed["maxBytes"], mod.MAX_SOUND_BYTES)
            self.assertEqual(mod.get_alarm_settings()["soundId"], "snd_0")
            small = base64.b64encode(b"ID3" + b"\0" * 5000).decode()
            with self.assertRaises(ValueError) as cm:
                lm.api_add_sound({"name": "Bel", "data_b64": small})
            self.assertIn("remove a sound first", str(cm.exception))
            # A single WAV of the old size is refused outright.
            with self.assertRaises(ValueError) as cm:
                lm.api_add_sound({"name": "Big", "data_b64": base64.b64encode(big).decode()})
            self.assertIn("exceeds", str(cm.exception))
            # Two removed: 1.9 MB left, a small MP3 fits again.
            lm.api_remove_sound("snd_1")
            lm.api_remove_sound("snd_2")
            lm.api_add_sound({"name": "Bel", "data_b64": small})
            self.assertEqual(lm.api_list_sounds()["usedBytes"], len(big) + 5003)
        finally:
            with mod._registry_lock:
                for k in [k for k, r in mod._sounds.items() if r.get("source") != "builtin"]:
                    del mod._sounds[k]
                mod._player_defaults.pop("alarmSoundId", None)

    def test_load_persisted_migrates_from_legacy_stores(self):
        """Upgrade path: an installation that persisted under the old
        six-store layout (PersistedPlayers + PersistedStations + …)
        must still load correctly on first boot after the upgrade.
        Absence of PersistedRegistry is the signal to read the legacy
        stores as fallback; the next _persist writes the envelope and
        the legacy stores become dead data."""
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store:
            def __init__(self, d): self._d = d
            def __getitem__(self, k): return _Slot(self._d.get(k, b""))
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.mod._registry_lock:
            self.mod._players.clear()
            self.mod._stations.clear()
            self.mod._groups.clear()
            for k in list(self.mod._cloud.keys()):
                if isinstance(self.mod._cloud[k], str):
                    self.mod._cloud[k] = ""
        legacy_players = json.dumps([
            {"id": "legacy", "name": "L", "zoneName": "Legacy",
             "ip": "1.2.3.4", "mac": "", "uuid": "RINCON_LEGACY",
             "model": "", "source": "ssdp"},
        ])
        legacy_stations = json.dumps([
            {"id": "ls", "name": "Legacy FM", "uri": "http://legacy.fm",
             "metadata": ""},
        ])
        legacy_cloud = json.dumps({"clientId": "legacy_id"})
        store = _Store({
            # NOTE: no PersistedRegistry entry — simulates the first
            # boot after the upgrade.
            "PersistedPlayers":  legacy_players.encode("iso-8859-15"),
            "PersistedStations": legacy_stations.encode("iso-8859-15"),
            "PersistedCloud":    legacy_cloud.encode("iso-8859-15"),
        })
        lm._load_persisted(store)
        with self.mod._registry_lock:
            self.assertIn("legacy", self.mod._players)
            self.assertEqual(self.mod._players["legacy"]["zoneName"], "Legacy")
            self.assertIn("ls", self.mod._stations)
            self.assertEqual(self.mod._cloud["clientId"], "legacy_id")

    def test_admin_group_crud_and_lookup(self):
        """Group presets: add, list, get by index, get by name,
        update master/members, delete. Master is auto-stripped from
        members on add. Unknown player ids are rejected."""
        with self.mod._registry_lock:
            self.mod._players["a"] = {"id": "a", "name": "Living Room",
                "zoneName": "Living Room", "ip": "10.0.0.10", "mac": "",
                "uuid": "RINCON_AA", "model": "PLAY:5", "source": "ssdp"}
            self.mod._players["b"] = {"id": "b", "name": "Kitchen",
                "zoneName": "Kitchen", "ip": "10.0.0.11", "mac": "",
                "uuid": "RINCON_BB", "model": "One", "source": "ssdp"}
            self.mod._players["c"] = {"id": "c", "name": "Bedroom",
                "zoneName": "Bedroom", "ip": "10.0.0.12", "mac": "",
                "uuid": "RINCON_CC", "model": "One", "source": "ssdp"}
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()

        # Unknown player id is rejected.
        with self.assertRaises(ValueError):
            lm.api_add_group({"name": "Bad", "master": "missing", "members": []})
        with self.assertRaises(ValueError):
            lm.api_add_group({"name": "Bad", "master": "a", "members": ["unknown"]})
        with self.assertRaises(ValueError):
            lm.api_add_group({"master": "a"})  # no name
        with self.assertRaises(ValueError):
            lm.api_add_group({"name": "G"})    # no master

        # Add — master is removed from members automatically.
        r = lm.api_add_group({
            "name": "Whole Home",
            "master": "a",
            "members": ["a", "b", "c"],
        })
        self.assertEqual(r["group"]["master"], "a")
        self.assertEqual(sorted(r["group"]["members"]), ["b", "c"])
        gid = r["group"]["id"]

        # Lookup by index and by name.
        rec = self.mod.get_group(1)
        self.assertEqual(rec["name"], "Whole Home")
        rec = self.mod.get_group("whole home")
        self.assertEqual(rec["id"], gid)
        self.assertIsNone(self.mod.get_group("nope"))
        self.assertIsNone(self.mod.get_group(99))

        # Update master to b, members to {a, c} — must drop b from
        # members again automatically since it's the new master.
        lm.api_update_group(gid, {"master": "b", "members": ["a", "b", "c"]})
        with self.mod._registry_lock:
            self.assertEqual(self.mod._groups[gid]["master"], "b")
            self.assertEqual(sorted(self.mod._groups[gid]["members"]), ["a", "c"])

        # Update with unknown player id is rejected.
        with self.assertRaises(ValueError):
            lm.api_update_group(gid, {"master": "missing"})
        with self.assertRaises(ValueError):
            lm.api_update_group(gid, {"members": ["a", "missing"]})

        # Delete.
        lm.api_remove_group(gid)
        with self.assertRaises(ValueError):
            lm.api_remove_group(gid)
        with self.mod._registry_lock:
            self.assertEqual(len(self.mod._groups), 0)

    def test_admin_cloud_get_does_not_leak_secret(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm.api_set_cloud({"clientId": "abc", "clientSecret": "topsecret",
                          "redirectBase": "http://hs:8080"})
        r = lm.api_get_cloud()
        self.assertEqual(r["cloud"]["clientId"], "abc")
        self.assertNotIn("clientSecret", r["cloud"])
        self.assertTrue(r["cloud"]["clientSecretSet"])

    def test_admin_post_discovery_publishes_discover_outputs(self):
        """KNX-friendly outputs (formerly LBS 22001 Discover): DiscoveredPlayers
        as newline-separated ip;uuid;model and LastDiscoveryCount as a number."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        discovered = [
            {"ip": "192.168.1.10", "uuid": "RINCON_AA", "model": "PLAY:5"},
            {"ip": "192.168.1.11", "uuid": "RINCON_BB", "model": "Beam"},
        ]
        lm._post_discovery(discovered)
        self.assertIn(b"192.168.1.10;RINCON_AA;PLAY:5", fw.outputs["DiscoveredPlayers"])
        self.assertIn(b"192.168.1.11;RINCON_BB;Beam",  fw.outputs["DiscoveredPlayers"])
        self.assertEqual(fw.outputs["LastDiscoveryCount"], 2.0)

    def test_admin_post_discovery_empty_scan(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._post_discovery([])
        self.assertEqual(fw.outputs["DiscoveredPlayers"], b"")
        self.assertEqual(fw.outputs["LastDiscoveryCount"], 0.0)

    def test_admin_player_defaults_get_set_persist(self):
        """Player tunable defaults (PollInterval, SubTimeout, HttpTimeout,
        CallbackBase) are settable via api_set_player_defaults, readable
        via api_get_player_defaults and get_player_defaults(), and round-
        trip through the retentive store."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        # Reset to the init values so the test is hermetic.
        with self.mod._registry_lock:
            self.mod._player_defaults.update({
                "pollInterval": 60, "subTimeout": 1800,
                "httpTimeout": 5, "callbackBase": "",
            })
        # Set new defaults via the API.
        r = lm.api_set_player_defaults({
            "pollInterval": 30,
            "subTimeout":   600,
            "httpTimeout":  8,
            "callbackBase": "http://hs:8082/",
        })
        self.assertEqual(r["defaults"]["pollInterval"], 30)
        self.assertEqual(r["defaults"]["subTimeout"],   600)
        self.assertEqual(r["defaults"]["httpTimeout"],  8)
        # Trailing slash stripped
        self.assertEqual(r["defaults"]["callbackBase"], "http://hs:8082")

        # api_get_player_defaults sees the new values.
        g = lm.api_get_player_defaults()
        self.assertEqual(g["defaults"]["pollInterval"], 30)

        # Module-level helper returns the same snapshot.
        snap = self.mod.get_player_defaults()
        self.assertEqual(snap["pollInterval"], 30)
        self.assertEqual(snap["callbackBase"], "http://hs:8082")

        # Persistence — _sync_async should have written the dict as part
        # of the saved registry.
        self.assertEqual(saved_registry(self.mod, fw.stores)["defaults"]["pollInterval"], 30)
        # Wipe and reload through _load_persisted; values must come back.
        with self.mod._registry_lock:
            self.mod._player_defaults.update({
                "pollInterval": 60, "subTimeout": 1800,
                "httpTimeout": 5, "callbackBase": "",
            })
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store(dict):
            def __getitem__(self, k): return _Slot(fw.stores.get(k, b""))
        lm._load_persisted(_Store())
        self.assertEqual(self.mod._player_defaults["pollInterval"], 30)
        self.assertEqual(self.mod._player_defaults["callbackBase"], "http://hs:8082")

    def test_admin_player_defaults_clamps_lower_bounds(self):
        """Bad UI values can't break the integration — the same lower
        bounds the Player module enforces are applied at the API layer."""
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm.api_set_player_defaults({"pollInterval": 1, "subTimeout": 1, "httpTimeout": 0})
        d = self.mod.get_player_defaults()
        # 0 means "use default value" → falls back to module init (60/1800/5)
        # but values like 1 get clamped up to the floor.
        self.assertGreaterEqual(d["pollInterval"], 10)
        self.assertGreaterEqual(d["subTimeout"], 60)
        self.assertGreaterEqual(d["httpTimeout"], 2)

    def test_admin_oauth_start_requires_full_config(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        self.assertIsNone(lm.oauth_start_params())
        lm.api_set_cloud({"clientId": "abc", "clientSecret": "s",
                          "redirectBase": "http://hs:8080"})
        params = lm.oauth_start_params()
        self.assertEqual(params["client_id"], "abc")
        self.assertEqual(params["redirect_uri"], "http://hs:8080/oauth/callback")
        self.assertEqual(params["response_type"], "code")


class TestPlayerStationFromAdmin(unittest.TestCase):
    """When the Admin LBS exposes a station with metadata, the Player
    module must pass the metadata through verbatim — it's the music-
    service binding for TuneIn / Spotify / Apple Music favorites."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_for_stations")
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_for_stations")

    def setUp(self):
        # The player helpers (_lookup_station_via_admin /
        # _admin_station_count / _admin_player_record) walk sys.modules
        # to find an admin module and return the first match. Other
        # test classes leave sibling admin modules loaded, so clearing
        # only self.admin would still leak state through those siblings.
        # Reset every loaded admin module for a hermetic test.
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_stations"):
                with mod._registry_lock:
                    mod._stations.clear()
                    mod._groups.clear()
                    mod._players.clear()

    def test_action_start_radio_skips_soap_when_superseded(self):
        """Fast Next/Prev presses race: an older preset worker is
        still running when on_calc bumps _preset_version for the next
        press. The older worker must detect the bump and bail without
        firing SOAP. Reproduces the user's reported case: a slow Join
        preset stuck in flight while the user pushes Next."""
        with self.admin._registry_lock:
            self.admin._stations.clear()
            self.admin._stations["s"] = {
                "id": "s", "name": "BBC Radio 1",
                "uri": "http://stream.bbc.co.uk/r1.mp3",
                "metadata": "",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        # We're worker version 1 — but the test simulates that a
        # newer press (version 2) has already bumped the counter
        # while we were queued. The worker must check on entry and
        # bail without any SOAP traffic.
        lm._preset_version = 2
        calls = []
        lm._soap = lambda s, a, e: (calls.append(a) or (True, "", ""))
        lm._action_start_radio(1, version=1)  # stale dispatch
        self.assertEqual(calls, [],
            "stale preset action must not fire SOAP")
        # And the LastError is not touched either — the newer
        # action will surface its own outcome.
        self.assertNotIn("LastError", fw.outputs)

    def test_action_start_radio_skips_mark_when_superseded_post_soap(self):
        """Even when the SOAP was already in flight before the newer
        press bumped the version, the post-SOAP _mark_active_station
        write must be suppressed so the visualisation doesn't briefly
        flip back to the superseded preset's name."""
        with self.admin._registry_lock:
            self.admin._stations.clear()
            self.admin._stations["s"] = {
                "id": "s", "name": "BBC Radio 1",
                "uri": "http://stream.bbc.co.uk/r1.mp3",
                "metadata": "",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        lm._preset_version = 1
        # Custom _soap that bumps the version mid-flight to simulate
        # a newer press landing while our SetAVTransportURI was
        # already out on the wire.
        def fake_soap(service, action, env):
            if action == "SetAVTransportURI":
                lm._preset_version = 2  # newer press arrives
            return (True, "", "")
        lm._soap = fake_soap
        lm._action_start_radio(1, version=1)
        # The optimistic "Loading: BBC Radio 1" landed (before the
        # SOAP), but the post-SOAP _mark_active_station that would
        # drop the prefix to "BBC Radio 1" must have been suppressed
        # — the newer preset will fill in its own clean name.
        self.assertEqual(fw.outputs.get("ActiveStationName"),
                         b"Loading: BBC Radio 1",
                         "expected the Loading prefix to still be on the "
                         "output (post-SOAP clean mark was suppressed)")

    def test_action_start_radio_publishes_loading_then_resolved(self):
        """Multi-step preset dispatch (join URIs, queue playback) can
        take seconds; ActiveStationName must move immediately to
        "Loading: <name>" so the visualisation reflects the change
        in flight. On success the prefix is dropped."""
        with self.admin._registry_lock:
            self.admin._stations.clear()
            self.admin._stations["s"] = {
                "id": "s", "name": "BBC Radio 1",
                "uri": "http://stream.example.com/r1.mp3",
                "metadata": "",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        # Capture every output write in order so we can see the
        # loading prefix landed BEFORE the final name.
        seen_names = []
        original_set_output = fw.set_output
        def capture(key, value):
            if key == "ActiveStationName":
                seen_names.append(value)
            return original_set_output(key, value)
        fw.set_output = capture
        lm._soap = lambda s, a, e: (True, "", "")
        lm._action_start_radio(1)
        # The loading prefix appears first, then the clean name.
        self.assertTrue(any(v == b"Loading: BBC Radio 1" for v in seen_names),
                        "expected a 'Loading: BBC Radio 1' write; got {}".format(seen_names))
        # And the final value is the clean name.
        self.assertEqual(fw.outputs["ActiveStationName"], b"BBC Radio 1")

    def test_lookup_station_via_admin_returns_dict_with_metadata(self):
        with self.admin._registry_lock:
            self.admin._stations["s"] = {
                "id": "s", "name": "TuneIn", "uri": "x-sonosapi-stream:s24939",
                "metadata": "<DIDL-Lite>...SA_RINCON65031...</DIDL-Lite>",
            }
        rec = self.player._lookup_station_via_admin(1)
        self.assertEqual(rec["uri"], "x-sonosapi-stream:s24939")
        self.assertIn("SA_RINCON65031", rec["metadata"])
        # Admin must also stamp the alphabetical index so the Player
        # can publish ActiveStation regardless of whether the lookup
        # was by name or index.
        self.assertEqual(rec["index"], 1)

    def test_admin_get_station_count_and_index(self):
        """get_station_count() reflects the registry size; get_station
        returns the right 1-based alphabetical index for name lookups."""
        with self.admin._registry_lock:
            self.admin._stations["a"] = {"id": "a", "name": "Charlie", "uri": "u1"}
            self.admin._stations["b"] = {"id": "b", "name": "alpha",   "uri": "u2"}
            self.admin._stations["c"] = {"id": "c", "name": "Bravo",   "uri": "u3"}
        self.assertEqual(self.admin.get_station_count(), 3)
        # Sorted alphabetically (case-insensitive): alpha=1, Bravo=2, Charlie=3
        self.assertEqual(self.admin.get_station("alpha")["index"], 1)
        self.assertEqual(self.admin.get_station("BRAVO")["index"], 2)
        self.assertEqual(self.admin.get_station("Charlie")["index"], 3)
        self.assertEqual(self.admin.get_station(2)["name"], "Bravo")

    def test_preset_next_presses_coalesce_into_steps(self):
        """Three quick Next presses while a preset is still starting
        must move three positions, not one."""
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_stations"):
                with mod._registry_lock:
                    mod._stations.clear()
                    for i, n in enumerate(("A", "B", "C", "D", "E"), start=1):
                        mod._stations[str(i)] = {
                            "id": str(i), "name": n,
                            "uri": "u" + str(i), "metadata": "",
                        }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        started = []
        lm._action_start_radio = lambda idx, version=None: started.append(idx)
        pending = {}
        lm._run_control_threaded = lambda fn, key=None: pending.__setitem__(key, fn)
        lm.on_calc(make_player_inputs())       # settles _host_spec
        indices = self.player._admin_station_indices(lm._host_spec)
        self.assertGreaterEqual(len(indices), 5)
        lm._active_station = indices[0]
        for _ in range(3):
            lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(1, changed=True)))
        pending["preset"]()                 # only the newest survives the queue
        self.assertEqual(started, [indices[3]])
        self.assertEqual(lm._pending_steps, 0)
        # A following single press counts from scratch again.
        lm._active_station = indices[3]
        lm.on_calc(make_player_inputs(PresetNextPrev=StubSlot(0, changed=True)))
        pending["preset"]()
        self.assertEqual(started[-1], indices[2])

    def test_action_step_preset_wraps_forward_and_backward(self):
        """PresetNextPrev cycles through the library and wraps at both
        ends so a single 1-bit KNX address can browse the whole library."""
        # Sync the seed across every loaded admin module: the player's
        # _admin_station_count helper walks sys.modules and returns the
        # first match, so an unseeded sibling admin would shadow the
        # one we set up here.
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_stations"):
                with mod._registry_lock:
                    mod._stations.clear()
                    for i, n in enumerate(("Alpha", "Bravo", "Charlie"), start=1):
                        mod._stations[str(i)] = {
                            "id": str(i), "name": n,
                            "uri": "u" + str(i), "metadata": "",
                        }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        # _action_start_radio fans out to SOAP — short-circuit it and
        # just record which index it was called with.
        calls = []
        lm._action_start_radio = lambda idx, version=None: calls.append(idx)
        # First "next" from a never-started player → preset 1.
        lm._active_station = 0
        lm._action_step_preset(+1)
        self.assertEqual(calls[-1], 1)
        # Advance: 1 → 2 → 3 → wrap to 1.
        lm._active_station = 1
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 2)
        lm._active_station = 2
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 3)
        lm._active_station = 3
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 1)
        # Backward: 1 → wrap to 3, then 3 → 2 → 1.
        lm._active_station = 1
        lm._action_step_preset(-1); self.assertEqual(calls[-1], 3)
        lm._active_station = 3
        lm._action_step_preset(-1); self.assertEqual(calls[-1], 2)
        # First "prev" from a never-started player → wraps to last preset.
        lm._active_station = 0
        lm._action_step_preset(-1); self.assertEqual(calls[-1], 3)

    def test_global_preset_numbers_are_stable(self):
        """A KNX button wired to StartRadio=12 must keep playing the same
        station when someone adds a preset that sorts before it, removes
        another one, or renames it."""
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.admin._registry_lock:
            self.admin._stations.clear()
        lm.api_add_station({"name": "Radio 2", "uri": "http://r2"})
        time.sleep(0.002)
        lm.api_add_station({"name": "Radio 1", "uri": "http://r1"})
        time.sleep(0.002)
        self.assertEqual(self.admin.get_station(1)["uri"], "http://r2")
        self.assertEqual(self.admin.get_station(2)["uri"], "http://r1")
        # "100% NL" sorts first alphabetically — must NOT renumber.
        lm.api_add_station({"name": "100% NL", "uri": "http://nl"})
        self.assertEqual(self.admin.get_station(1)["uri"], "http://r2")
        self.assertEqual(self.admin.get_station(2)["uri"], "http://r1")
        self.assertEqual(self.admin.get_station(3)["uri"], "http://nl")
        # Removing #1 leaves a gap instead of shifting #2 down.
        sid1 = self.admin.get_station(1)["id"]
        lm.api_remove_station(sid1)
        self.assertIsNone(self.admin.get_station(1))
        self.assertEqual(self.admin.get_station(2)["uri"], "http://r1")
        self.assertEqual(self.admin.get_station_indices(), [2, 3])
        # The UI list carries the StartRadio number (global = num + 10).
        listed = lm.api_list_stations()["stations"]
        self.assertEqual([s["index"] for s in listed], [12, 13])
        # Renumber from the UI; collisions are refused.
        sid_nl = self.admin.get_station(3)["id"]
        with self.assertRaises(ValueError):
            lm.api_update_station(sid_nl, {"index": 12})
        with self.assertRaises(ValueError):
            lm.api_update_station(sid_nl, {"index": 5})
        lm.api_update_station(sid_nl, {"index": 11})
        self.assertEqual(self.admin.get_station(1)["uri"], "http://nl")

    def test_legacy_library_keeps_alphabetical_numbers(self):
        """A library persisted before stable numbers existed must load with
        exactly the alphabetical numbering it used to have, so existing KNX
        wiring keeps working after the upgrade."""
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store:
            def __init__(self, d): self._d = d
            def __getitem__(self, k): return _Slot(self._d.get(k, b""))
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.admin._registry_lock:
            self.admin._stations.clear()
        envelope = {"v": 1, "players": [], "groups": [], "cloud": {},
                    "defaults": {}, "stations": [
                        {"id": "s_b", "name": "Bravo", "uri": "http://b"},
                        {"id": "s_c", "name": "charlie", "uri": "http://c"},
                        {"id": "s_a", "name": "Alpha", "uri": "http://a"},
                    ]}
        lm._load_persisted(_Store({
            "PersistedRegistry": json.dumps(envelope).encode("iso-8859-15")}))
        self.assertEqual(self.admin.get_station(1)["uri"], "http://a")
        self.assertEqual(self.admin.get_station(2)["uri"], "http://b")
        self.assertEqual(self.admin.get_station(3)["uri"], "http://c")
        with self.admin._registry_lock:
            self.admin._stations.clear()

    def test_per_player_preset_lookup_isolated_from_global(self):
        """With a player_spec, slots 1..10 are per-player; global presets
        start at index 11. Same numeric index points at a different
        preset on each player."""
        adm = self.admin
        with adm._registry_lock:
            adm._stations.clear()
            adm._players.clear()
            adm._stations["g1"] = {"id": "g1", "name": "Globalo",
                                   "uri": "http://glob/u1", "metadata": ""}
            # Two players, each with its own slot 1.
            adm._players["pA"] = {"id": "pA", "name": "kitchen", "uuid": "RINCON_AA",
                                  "ip": "10.0.0.10", "mac": "aa:aa:aa:aa:aa:aa",
                                  "source": "manual",
                                  "presets": [{"slot": 1, "name": "Kitchen Mix",
                                               "uri": "http://A/u1", "metadata": "",
                                               "type": "playlist"}]}
            adm._players["pB"] = {"id": "pB", "name": "office", "uuid": "RINCON_BB",
                                  "ip": "10.0.0.11", "mac": "bb:bb:bb:bb:bb:bb",
                                  "source": "manual",
                                  "presets": [{"slot": 1, "name": "Office Focus",
                                               "uri": "http://B/u1", "metadata": "",
                                               "type": "playlist"}]}
        # Index 1 with player_spec="kitchen" → Kitchen Mix.
        rec = adm.get_station(1, "kitchen")
        self.assertEqual(rec["name"], "Kitchen Mix")
        self.assertEqual(rec["scope"], "player")
        self.assertEqual(rec["index"], 1)
        # Same index 1 on the other player → different preset.
        rec = adm.get_station(1, "office")
        self.assertEqual(rec["name"], "Office Focus")
        # Index 11 (10 + 1) lands on the first global preset.
        rec = adm.get_station(11, "kitchen")
        self.assertEqual(rec["name"], "Globalo")
        self.assertEqual(rec["scope"], "global")
        self.assertEqual(rec["index"], 11)
        # Index 2 (an unconfigured per-player slot) returns None — the
        # player has no preset there, so it must NOT fall through to a
        # global match.
        self.assertIsNone(adm.get_station(2, "kitchen"))
        # Without player_spec, legacy semantics: index 1 = first global.
        rec = adm.get_station(1)
        self.assertEqual(rec["name"], "Globalo")
        self.assertEqual(rec["index"], 1)

    def test_per_player_preset_name_lookup_prefers_player(self):
        """A name match in the player's own list wins over a global
        of the same name, so an integrator can override a global by
        the same name on one specific player."""
        adm = self.admin
        with adm._registry_lock:
            adm._stations.clear()
            adm._players.clear()
            adm._stations["g1"] = {"id": "g1", "name": "Favourite",
                                   "uri": "http://glob/u", "metadata": ""}
            adm._players["pA"] = {"id": "pA", "name": "kitchen", "uuid": "RINCON_AA",
                                  "ip": "10.0.0.10", "source": "manual",
                                  "presets": [{"slot": 3, "name": "Favourite",
                                               "uri": "http://A/v", "metadata": "",
                                               "type": "radio"}]}
        rec = adm.get_station("Favourite", "kitchen")
        self.assertEqual(rec["uri"], "http://A/v")
        self.assertEqual(rec["scope"], "player")
        self.assertEqual(rec["index"], 3)
        # Player without the per-player preset falls back to global.
        rec = adm.get_station("Favourite", "unknown-host")
        self.assertEqual(rec["uri"], "http://glob/u")
        self.assertEqual(rec["scope"], "global")

    def test_get_station_indices_skips_empty_player_slots(self):
        """PresetNextPrev iterates over CONFIGURED slots only — empty
        per-player slots in the middle of 1..10 are skipped."""
        adm = self.admin
        with adm._registry_lock:
            adm._stations.clear()
            adm._players.clear()
            adm._stations["g1"] = {"id": "g1", "name": "Alpha",
                                   "uri": "u1", "metadata": ""}
            adm._stations["g2"] = {"id": "g2", "name": "Bravo",
                                   "uri": "u2", "metadata": ""}
            adm._players["pA"] = {"id": "pA", "name": "kitchen", "uuid": "RINCON_AA",
                                  "ip": "10.0.0.10", "source": "manual",
                                  "presets": [
                                      {"slot": 1, "name": "S1", "uri": "u",
                                       "metadata": "", "type": ""},
                                      {"slot": 4, "name": "S4", "uri": "u",
                                       "metadata": "", "type": ""},
                                  ]}
        idxs = adm.get_station_indices("kitchen")
        # Configured per-player slots, then globals 11 + 12.
        self.assertEqual(idxs, [1, 4, 11, 12])

    def test_action_step_preset_cycles_combined_list(self):
        """With both per-player and global presets configured, the
        Next/Prev cycle hits every configured per-player slot first
        and then every global, skipping empty player slots."""
        adm = self.admin
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_stations"):
                with mod._registry_lock:
                    mod._stations.clear()
                    mod._players.clear()
                    mod._stations["g1"] = {"id": "g1", "name": "Alpha",
                                           "uri": "u1", "metadata": ""}
                    mod._stations["g2"] = {"id": "g2", "name": "Bravo",
                                           "uri": "u2", "metadata": ""}
                    mod._players["pA"] = {
                        "id": "pA", "name": "kitchen", "uuid": "RINCON_AA",
                        "ip": "10.0.0.10", "source": "manual",
                        "presets": [
                            {"slot": 1, "name": "S1", "uri": "u",
                             "metadata": "", "type": ""},
                            {"slot": 4, "name": "S4", "uri": "u",
                             "metadata": "", "type": ""},
                        ],
                    }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "kitchen"
        calls = []
        lm._action_start_radio = lambda idx, version=None: calls.append(idx)
        # Configured indices: [1, 4, 11, 12].
        lm._active_station = 0
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 1)
        lm._active_station = 1
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 4)
        lm._active_station = 4
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 11)
        lm._active_station = 11
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 12)
        # Wrap forward: 12 → 1.
        lm._active_station = 12
        lm._action_step_preset(+1); self.assertEqual(calls[-1], 1)
        # Wrap backward: 1 → 12.
        lm._active_station = 1
        lm._action_step_preset(-1); self.assertEqual(calls[-1], 12)
        # Step over the empty slot 2/3: 4 → 1 (previous).
        lm._active_station = 4
        lm._action_step_preset(-1); self.assertEqual(calls[-1], 1)

    def test_api_set_and_remove_player_preset(self):
        """REST CRUD for per-player presets — verifies the store-round-
        tripped record matches the body, and DELETE clears the slot."""
        adm = self.admin
        with adm._registry_lock:
            adm._players.clear()
            adm._players["pA"] = {"id": "pA", "name": "kitchen",
                                  "uuid": "RINCON_AA", "ip": "10.0.0.10",
                                  "source": "manual"}
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm.fw = fw
        # Upsert slot 3.
        resp = lm.api_set_player_preset("pA", 3, {
            "name": "Radio One", "uri": "http://r1", "type": "radio",
            "metadata": "<DIDL/>",
        })
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["slot"], 3)
        with adm._registry_lock:
            stored = adm._players["pA"].get("presets") or []
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["slot"], 3)
        self.assertEqual(stored[0]["uri"], "http://r1")
        # Out-of-range slot raises.
        with self.assertRaises(ValueError):
            lm.api_set_player_preset("pA", 11, {"name": "x", "uri": "x"})
        with self.assertRaises(ValueError):
            lm.api_set_player_preset("pA", -1, {"name": "x", "uri": "x"})
        # Slot 0 = "first free slot", chosen server-side: 1, 2, 4, …
        self.assertEqual(lm.api_set_player_preset("pA", 0, {"name": "a", "uri": "u"})["slot"], 1)
        self.assertEqual(lm.api_set_player_preset("pA", 0, {"name": "b", "uri": "u"})["slot"], 2)
        self.assertEqual(lm.api_set_player_preset("pA", 0, {"name": "c", "uri": "u"})["slot"], 4)
        # Slot 0 without a payload is an error, not a silent no-op.
        with self.assertRaises(ValueError):
            lm.api_set_player_preset("pA", 0, {})
        for s in (1, 2, 4):
            lm.api_remove_player_preset("pA", s)
        # Delete.
        resp = lm.api_remove_player_preset("pA", 3)
        self.assertTrue(resp["ok"])
        with adm._registry_lock:
            stored = adm._players["pA"].get("presets") or []
        self.assertEqual(stored, [])

    def test_auto_slot_reports_full_player(self):
        adm = self.admin
        with adm._registry_lock:
            adm._players.clear()
            adm._players["pA"] = {
                "id": "pA", "name": "kitchen", "ip": "10.0.0.10",
                "presets": [{"slot": n, "name": str(n), "uri": "u"}
                            for n in range(1, adm.PER_PLAYER_PRESET_SLOTS + 1)],
            }
        lm = adm.LogicModule(StubFramework())
        with self.assertRaises(ValueError) as ctx:
            lm.api_set_player_preset("pA", 0, {"name": "x", "uri": "x"})
        self.assertIn("no free", str(ctx.exception))

    def test_readd_player_keeps_presets_and_name(self):
        """Adding a speaker that's already in the registry (same UUID)
        must update it, not replace it — replacing used to wipe its
        per-player presets and custom name."""
        adm = self.admin
        with adm._registry_lock:
            adm._players.clear()
            adm._players["RINCON_AA"] = {
                "id": "RINCON_AA", "name": "Keuken", "uuid": "RINCON_AA",
                "ip": "10.0.0.10", "mac": "", "source": "ssdp",
                "presets": [{"slot": 1, "name": "R1", "uri": "x-rincon-mp3radio://r1"}],
            }
        lm = adm.LogicModule(StubFramework())
        orig_info = adm._fetch_device_info
        orig_mac = adm._resolve_mac_for_ip
        adm._fetch_device_info = lambda url: {"model": "One", "zoneName": "Kitchen",
                                              "uuid": "RINCON_AA"}
        adm._resolve_mac_for_ip = lambda ip: ""
        try:
            resp = lm.api_add_player({"ip": "10.0.0.99"})
        finally:
            adm._fetch_device_info = orig_info
            adm._resolve_mac_for_ip = orig_mac
        self.assertTrue(resp["ok"])
        with adm._registry_lock:
            self.assertEqual(list(adm._players.keys()), ["RINCON_AA"])
            rec = adm._players["RINCON_AA"]
            self.assertEqual(rec["ip"], "10.0.0.99")
            self.assertEqual(rec["name"], "Keuken")
            self.assertEqual(len(rec["presets"]), 1)

    def test_new_id_never_collides(self):
        adm = self.admin
        # Pre-fill the registry with the ids the current millisecond
        # would produce, so every call has to step past a collision.
        base = "s_" + str(int(time.time() * 1000))
        reg = {base: 1, base + "_1": 1}
        rid = adm._new_id("s_", reg)
        self.assertNotIn(rid, reg)
        reg[rid] = 1
        self.assertNotIn(adm._new_id("s_", reg), reg)

    def test_sound_url_is_percent_encoded(self):
        adm = self.admin
        orig = adm.get_sound
        adm.get_sound = lambda key: {"id": "snd_1", "filename": "Deur bel #2&co.mp3"}
        try:
            url = adm.get_sound_url(1, "10.0.0.2", 8080)
        finally:
            adm.get_sound = orig
        self.assertEqual(url, "http://10.0.0.2:8080/sounds/snd_1/Deur%20bel%20%232%26co.mp3")

    def test_ensure_server_alive_rebinds_dead_thread(self):
        """When BaseHTTPServer's worker thread exits (FD exhaustion,
        OOM, …) the admin web UI silently dies. The on_timer watchdog
        must notice the dead thread and rebind so the user doesn't
        have to restart the HomeServer to recover the UI."""
        adm = self.admin
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm.fw = fw
        lm.debug = fw.create_debug_section()
        lm.listener_port = 8080
        # Simulate a dead thread + a torn-down server. The watchdog
        # must call _start_server and write the new port to outputs.
        lm.server_thread = None
        lm.server = None
        rebind_calls = []
        def fake_start(preferred_port):
            rebind_calls.append(preferred_port)
            lm.server = object()
            class _Alive:
                def is_alive(self): return True
            lm.server_thread = _Alive()
            return 8080
        lm._start_server = fake_start
        lm._ensure_server_alive()
        self.assertEqual(rebind_calls, [8080],
            "watchdog must call _start_server with the previously-bound port")
        self.assertEqual(fw.outputs.get("ListenPort"), 8080.0)

    def test_http_server_shared_and_mutations_require_json(self):
        """Live HTTP check: a second Admin instance adopts the running
        server (same port, no second bind); POST/PUT/PATCH without
        application/json is refused (CSRF via text/plain form posts);
        a non-object JSON body is a 400, not a 500."""
        import http.client
        adm = self.admin
        a = adm.LogicModule(StubFramework())
        b = adm.LogicModule(StubFramework())
        port = a._start_server(0)
        self.assertTrue(port)
        try:
            self.assertEqual(b._start_server(0), port)
            self.assertIs(b.server, a.server)
            self.assertIs(a.server.admin, b)
            # The test client connects from 127.0.0.1, which the admin
            # treats as "came through the HS forwarding". Simulate a
            # plain LAN browser for this test.
            b.is_forwarded = lambda *_a: False

            def req(method, path, body, ctype):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {"Content-Type": ctype} if ctype else {}
                conn.request(method, path, body=body, headers=headers)
                r = conn.getresponse()
                data = r.read()
                conn.close()
                return r.status, data

            st, _ = req("POST", "/api/stations",
                        '{"name":"x","uri":"y"}', "text/plain")
            self.assertEqual(st, 415)
            st, _ = req("PATCH", "/api/players/x", '{"name":"x"}', None)
            self.assertEqual(st, 415)
            st, _ = req("POST", "/api/stations", "[1,2]", "application/json")
            self.assertEqual(st, 400)
            st, _ = req("POST", "/api/stations", '"str"',
                        "application/json; charset=utf-8")
            self.assertEqual(st, 400)
        finally:
            a.server.shutdown()
            a.server.server_close()
            adm._http_holder.update(server=None, thread=None, port=0)

    def _remote_server(self):
        """Live admin server + request helper for the HS-forwarding
        tests. Requests come from 127.0.0.1, i.e. look forwarded."""
        import http.client
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm.web_base_path = "sonos"
        lm.web_dest_port = 0
        port = lm._start_server(0)
        lm.web_dest_port = port

        def req(method, path, body=None, cookie=None, ctype="application/json"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {}
            if body is not None:
                headers["Content-Type"] = ctype
            if cookie:
                headers["Cookie"] = cookie
            conn.request(method, path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            set_cookie = r.getheader("Set-Cookie") or ""
            conn.close()
            return r.status, data, set_cookie

        def stop():
            lm.server.shutdown()
            lm.server.server_close()
            adm._http_holder.update(server=None, thread=None, port=0)
            adm.set_remote_password("")
            with adm._auth_lock:
                adm._login_failures.clear()
        return lm, req, stop

    def test_remote_access_locked_until_password_set(self):
        adm = self.admin
        adm.set_remote_password("")
        lm, req, stop = self._remote_server()
        try:
            st, body, _ = req("GET", "/sonos/")
            # Informational page with 200: the HS showed a 403 as 404.
            self.assertEqual(st, 200)
            self.assertIn(b"no password", body)
            self.assertNotIn(b"/api/players", body)
            st, body, _ = req("GET", "/sonos/api/players")
            self.assertEqual(st, 403)
            self.assertIn(b"REMOTE_LOCKED", body)
            # The diagnostics recorded what the "HS" sent.
            self.assertEqual(lm._remote_diag.get("path"), "/sonos/api/players")
            self.assertIn("locked", lm.remote_status())
        finally:
            stop()

    def test_remote_login_flow_with_and_without_prefix(self):
        adm = self.admin
        adm.set_remote_password("geheim123")
        lm, req, stop = self._remote_server()
        orig_delay = adm.LOGIN_FAIL_DELAY_S
        adm.LOGIN_FAIL_DELAY_S = 0
        try:
            # No session: the index serves the login page, the API says 401.
            st, body, _ = req("GET", "/sonos/")
            self.assertEqual(st, 401)
            self.assertIn(b'type="password"', body)
            st, _, _ = req("GET", "/sonos/api/info")
            self.assertEqual(st, 401)
            # Wrong password.
            st, _, ck = req("POST", "/sonos/login", '{"password":"nope"}')
            self.assertEqual(st, 401)
            self.assertEqual(ck, "")
            # Login must be JSON (same CSRF rule as the API).
            st, _, _ = req("POST", "/sonos/login", "password=geheim123",
                           ctype="application/x-www-form-urlencoded")
            self.assertEqual(st, 415)
            # Right password -> session cookie.
            st, _, ck = req("POST", "/sonos/login", '{"password":"geheim123"}')
            self.assertEqual(st, 200)
            self.assertIn("HttpOnly", ck)
            self.assertIn("SameSite=Strict", ck)
            # Forwarded (https) without X-Forwarded-Proto: still Secure.
            self.assertIn("Secure", ck)
            cookie = ck.split(";")[0]
            # Works with the prefix still on the path…
            st, body, _ = req("GET", "/sonos/api/info", cookie=cookie)
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(body)["remote"])
            # …and when the HS strips it.
            st, _, _ = req("GET", "/api/info", cookie=cookie)
            self.assertEqual(st, 200)
            st, body, _ = req("GET", "/sonos", cookie=cookie)
            self.assertEqual(st, 200)
            self.assertIn(b"Sonos Admin", body)
            # Logout kills the session.
            st, _, ck = req("POST", "/sonos/logout", "{}", cookie=cookie)
            self.assertEqual(st, 200)
            self.assertIn("Max-Age=0", ck)
            st, _, _ = req("GET", "/sonos/api/info", cookie=cookie)
            self.assertEqual(st, 401)
            # A new password invalidates every session.
            st, _, ck = req("POST", "/sonos/login", '{"password":"geheim123"}')
            cookie = ck.split(";")[0]
            adm.set_remote_password("anders456")
            st, _, _ = req("GET", "/sonos/api/info", cookie=cookie)
            self.assertEqual(st, 401)
        finally:
            adm.LOGIN_FAIL_DELAY_S = orig_delay
            stop()

    def test_remote_login_brake_after_repeated_failures(self):
        adm = self.admin
        adm.set_remote_password("geheim123")
        lm, req, stop = self._remote_server()
        orig_delay = adm.LOGIN_FAIL_DELAY_S
        adm.LOGIN_FAIL_DELAY_S = 0
        try:
            for _ in range(adm.LOGIN_FAIL_MAX):
                st, _, _ = req("POST", "/sonos/login", '{"password":"x"}')
                self.assertEqual(st, 401)
            # Even the right password is refused while the brake holds.
            st, _, _ = req("POST", "/sonos/login", '{"password":"geheim123"}')
            self.assertEqual(st, 429)
        finally:
            adm.LOGIN_FAIL_DELAY_S = orig_delay
            stop()

    def test_discovery_scans_never_overlap(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        calls = []
        orig = adm.scan_and_merge
        adm.scan_and_merge = lambda timeout: calls.append(timeout) or []
        try:
            adm._scan_lock.acquire()
            try:
                lm._run_discovery()          # periodic scan: skipped
                self.assertEqual(calls, [])
            finally:
                adm._scan_lock.release()
            lm._run_discovery()              # free: runs
            self.assertEqual(len(calls), 1)
            self.assertFalse(adm._scan_lock.locked())
        finally:
            adm.scan_and_merge = orig

    def test_is_forwarded_detection(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm._lan_ip = "192.168.1.10"
        self.assertFalse(lm.is_forwarded("192.168.1.50", {}, False))
        self.assertTrue(lm.is_forwarded("127.0.0.1", {}, False))
        self.assertTrue(lm.is_forwarded("::ffff:127.0.0.1", {}, False))
        self.assertTrue(lm.is_forwarded("192.168.1.10", {}, False))
        self.assertTrue(lm.is_forwarded("192.168.1.50", {"X-Forwarded-For": "1.2.3.4"}, False))
        self.assertTrue(lm.is_forwarded("192.168.1.50", {}, True))

    def test_forwarding_inputs_are_e1_and_e2(self):
        """The HomeServer only sets up https://<HS>/<path>/ forwarding
        with the base path on E1 and the port on E2 (port on E1 and
        path on E8 gave 404 on a real HS)."""
        cfg = json.loads((Path(__file__).resolve().parent.parent / "projects"
                          / "sonos_admin_hsl3" / "config.json").read_text())
        inputs = cfg["module"]["inputs"]
        self.assertEqual((inputs[0]["type"], inputs[0]["identifier"]),
                         ("base_path", "WebBasePath"))
        self.assertEqual((inputs[1]["type"], inputs[1]["identifier"]),
                         ("destination_port", "HttpPort"))
        self.assertTrue(inputs[0]["init_value"])
        self.assertNotEqual(inputs[1]["init_value"], 0)
        for tr in cfg["module"]["translations"]:
            self.assertEqual(len(tr["translation_inputs"]), len(inputs))

    def test_base_path_normalisation_and_status(self):
        adm = self.admin
        self.assertEqual(adm._normalize_base_path(b" /sonos/ "), "sonos")
        self.assertEqual(adm._normalize_base_path("a b<c>/d"), "abc/d")
        self.assertEqual(adm._normalize_base_path(""), "")
        lm = adm.LogicModule(StubFramework())
        lm._lan_ip = "192.168.1.10"
        lm.web_base_path = "sonos"
        lm.web_dest_port = 8080
        lm.listener_port = 8081
        self.assertEqual(lm.remote_url(), "https://192.168.1.10/sonos/")
        self.assertIn("PORT MISMATCH", lm.remote_status())
        lm.web_base_path = ""
        self.assertEqual(lm.remote_url(), "")
        self.assertIn("off", lm.remote_status())

    def test_remote_password_is_persisted_as_hash(self):
        adm = self.admin
        adm.set_remote_password("geheim123")
        try:
            fw = StubFramework()
            lm = adm.LogicModule(fw)
            lm._persist()
            env = saved_registry(adm, fw.stores)
            self.assertNotIn("geheim123", json.dumps(env))
            self.assertTrue(env["access"]["pwHash"])
            # Wipe, reload, and the same password still works.
            with adm._registry_lock:
                adm._web_access.update(pwHash="", salt="")

            class _Slot:
                def __init__(self, v): self.value = v
            store = {k: _Slot(v) for k, v in fw.stores.items()}
            lm._load_persisted(store)
            self.assertEqual(adm.check_remote_password("geheim123"), "ok")
        finally:
            adm.set_remote_password("")
            with adm._auth_lock:
                adm._login_failures.clear()

    def test_first_persist_after_load_writes_nothing(self):
        """Loading and immediately saving (on_init, then the first
        change-free _persist) must not rewrite the stores."""
        adm = self.admin
        with adm._registry_lock:
            adm._sounds["snd_seed"] = {
                "id": "snd_seed", "name": "S", "filename": "s.wav",
                "mime": "audio/wav", "source": "uploaded", "size": 8,
                "sha256": __import__("hashlib").sha256(b"RIFFxxxx").hexdigest(),
                "_data": b"RIFFxxxx",
            }
        try:
            adm._write_sound_file("snd_seed", b"RIFFxxxx")
            fw = StubFramework()
            lm = adm.LogicModule(fw)
            lm._persist()
            self.assertIsNotNone(saved_registry(adm, fw.stores))

            class _Slot:
                def __init__(self, v): self.value = v
            store = {k: _Slot(v) for k, v in fw.stores.items()}
            fw2 = StubFramework()
            lm2 = adm.LogicModule(fw2)
            lm2._load_persisted(store)
            lm2._seed_persist_cache()
            writes = []
            fw2.set_store = lambda k, v: writes.append(k)
            lm2._persist()
            self.assertEqual(writes, [])
            self.assertEqual(adm.get_sound_bytes("snd_seed"), b"RIFFxxxx")
        finally:
            with adm._registry_lock:
                adm._sounds.pop("snd_seed", None)
            adm._remove_sound_file("snd_seed")

    def test_lan_page_refuses_foreign_host_names(self):
        """DNS-rebinding guard: a browser that reaches the HS through
        an attacker's domain sends that domain in Host."""
        import http.client
        adm = self.admin
        lm, _req, stop = self._remote_server()
        lm.is_forwarded = lambda *_a: False
        port = lm.listener_port or lm.server.server_address[1]

        def get(host):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.putrequest("GET", "/api/info", skip_host=True)
            c.putheader("Host", host)
            c.endheaders()
            r = c.getresponse()
            r.read()
            c.close()
            return r.status
        try:
            self.assertEqual(get("192.168.1.10:8080"), 200)
            self.assertEqual(get("homeserver"), 200)
            self.assertEqual(get("hs.fritz.box"), 200)
            self.assertEqual(get("evil.example.com"), 421)
            self.assertEqual(adm._blocked_host["host"], "evil.example.com")
            lm.api_set_remote_access({"allowedHosts": "hs.example.nl, .corp.example"})
            self.assertEqual(get("hs.example.nl:8080"), 200)
            self.assertEqual(get("a.corp.example"), 200)
            self.assertEqual(get("evil.example.com"), 421)
        finally:
            with adm._registry_lock:
                adm._web_access["hosts"] = ""
            stop()

    def test_sound_serving_supports_head_and_ranges(self):
        import http.client
        adm = self.admin
        data = b"RIFF" + bytes(range(256)) * 4 + b"WAVEtail"
        with adm._registry_lock:
            adm._sounds["snd_rng"] = {
                "id": "snd_rng", "name": "R", "filename": "r.wav",
                "mime": "audio/wav", "source": "uploaded",
                "size": len(data), "_data": data,
            }
        lm, _req, stop = self._remote_server()
        lm.is_forwarded = lambda *_a: False
        port = lm.listener_port or lm.server.server_address[1]

        def get(method, rng=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            h = {"Range": rng} if rng else {}
            c.request(method, "/sounds/snd_rng/r.wav", headers=h)
            r = c.getresponse()
            body = r.read()
            c.close()
            return r.status, dict((k.lower(), v) for k, v in r.getheaders()), body
        try:
            st, h, body = get("GET")
            self.assertEqual((st, body), (200, data))
            self.assertEqual(h["accept-ranges"], "bytes")
            self.assertEqual(h["x-content-type-options"], "nosniff")
            st, h, body = get("HEAD")
            self.assertEqual((st, body), (200, b""))
            self.assertEqual(h["content-length"], str(len(data)))
            st, h, body = get("GET", "bytes=4-9")
            self.assertEqual((st, body), (206, data[4:10]))
            self.assertEqual(h["content-range"], "bytes 4-9/{}".format(len(data)))
            st, _h, body = get("GET", "bytes=-8")
            self.assertEqual((st, body), (206, b"WAVEtail"))
            st, h, _b = get("GET", "bytes={}-".format(len(data) + 5))
            self.assertEqual(st, 416)
            self.assertEqual(h["content-range"], "bytes */{}".format(len(data)))
        finally:
            with adm._registry_lock:
                adm._sounds.pop("snd_rng", None)
            stop()

    def test_hs_start_page_sonos_tile_probe(self):
        """/main-site/hs.js shows its built-in Sonos tile when HEAD
        /sonos/ answers 501 with "Sonos" in the Server header — also
        without a password and whether or not the HS strips /sonos."""
        import http.client
        adm = self.admin
        adm.set_remote_password("")
        lm, _req, stop = self._remote_server()
        port = lm.listener_port or lm.server.server_address[1]

        def head(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("HEAD", path)
            r = c.getresponse()
            r.read()
            c.close()
            return r.status, r.getheader("Server") or ""
        try:
            for path in ("/sonos/", "/sonos", "/"):
                st, server = head(path)
                self.assertEqual(st, 501, path)
                self.assertIn("Sonos", server)
            # Anything else is not the probe.
            self.assertNotEqual(head("/sonos/api/info")[0], 501)
        finally:
            stop()

    def test_tile_fragment_keeps_trailing_slash(self):
        """The HS forwards /sonos/ only; /sonos gets a 404 from the HS."""
        frag = self.admin._tile_fragment("https://172.16.21.10/sonos")
        self.assertIn('href="https://172.16.21.10/sonos/"', frag)
        self.assertIn('src="https://172.16.21.10/sonos/icon.svg"', frag)
        frag = self.admin._tile_fragment("http://172.16.21.10:8080/")
        self.assertIn('href="http://172.16.21.10:8080/"', frag)
        self.assertIn('src="http://172.16.21.10:8080/icon.svg"', frag)

    def test_hs_tile_port_redirects_to_admin(self):
        import http.client
        adm = self.admin

        class _Inst:
            listener_port = 8080
        prev = adm._admin_instance_ref.get("instance")
        adm._admin_instance_ref["instance"] = _Inst()
        server = adm._BoundedHTTPServer(("127.0.0.1", 0), adm._TileRedirectHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        def get(host):
            c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            c.putrequest("GET", "/playlist.html", skip_host=True)
            c.putheader("Host", host)
            c.endheaders()
            r = c.getresponse()
            r.read()
            c.close()
            return r.status, r.getheader("Location")
        try:
            self.assertEqual(get("172.16.21.10:18080"),
                             (302, "http://172.16.21.10:8080/"))
            self.assertEqual(get("evil.example.com:18080")[0], 421)
            # HS forwarding usable: base path, password, ports match.
            _Inst.web_base_path = "sonos"
            _Inst.web_dest_port = 8080
            adm.set_remote_password("geheim123")
            self.assertEqual(get("172.16.21.10:18080"),
                             (302, "https://172.16.21.10/sonos/"))
            # Forwarding points elsewhere (PORT MISMATCH): LAN page.
            _Inst.web_dest_port = 8081
            self.assertEqual(get("172.16.21.10:18080"),
                             (302, "http://172.16.21.10:8080/"))
            # No password: the forwarded page would only say "locked".
            _Inst.web_dest_port = 8080
            adm.set_remote_password("")
            self.assertEqual(get("172.16.21.10:18080"),
                             (302, "http://172.16.21.10:8080/"))
        finally:
            adm.set_remote_password("")
            server.shutdown()
            server.server_close()
            adm._admin_instance_ref["instance"] = prev

    def test_session_cookie_not_secure_on_plain_http_login(self):
        import http.client
        adm = self.admin
        adm.set_remote_password("geheim123")
        lm, _req, stop = self._remote_server()
        port = lm.listener_port or lm.server.server_address[1]
        try:
            for hdrs, secure in (({"Origin": "http://hs"}, False),
                                 ({"X-Forwarded-Proto": "http"}, False),
                                 ({"Origin": "https://hs"}, True)):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                h = {"Content-Type": "application/json"}
                h.update(hdrs)
                c.request("POST", "/sonos/login", body='{"password":"geheim123"}',
                          headers=h)
                r = c.getresponse()
                r.read()
                c.close()
                self.assertEqual(r.status, 200)
                self.assertEqual("Secure" in (r.getheader("Set-Cookie") or ""),
                                 secure, hdrs)
        finally:
            stop()

    def test_admin_moves_back_to_e2_port_when_free(self):
        import http.client
        import socket as _s
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm.debug = lm.fw.create_debug_section()
        lm.web_base_path = "sonos"
        lm.is_forwarded = lambda *_a: False
        first = lm._start_server(0)
        lm.listener_port = first
        probe = _s.socket()
        probe.bind(("0.0.0.0", 0))
        want = probe.getsockname()[1]
        lm.web_dest_port = want
        try:
            # E2's port still taken: stays where it is.
            probe.listen(1)
            lm._reclaim_dest_port()
            self.assertEqual(lm.listener_port, first)
            probe.close()
            lm._reclaim_dest_port()
            self.assertEqual(lm.listener_port, want)
            self.assertEqual(lm.fw.outputs["ListenPort"], float(want))
            self.assertEqual(adm._http_holder["port"], want)
            c = http.client.HTTPConnection("127.0.0.1", want, timeout=5)
            c.request("GET", "/api/info")
            self.assertEqual(c.getresponse().status, 200)
            c.close()
            # The fallback server is closed (in the background).
            end = time.monotonic() + 3
            closed = False
            while time.monotonic() < end and not closed:
                try:
                    _s.create_connection(("127.0.0.1", first), timeout=0.5).close()
                    time.sleep(0.05)
                except OSError:
                    closed = True
            self.assertTrue(closed)
        finally:
            lm.server.shutdown()
            lm.server.server_close()
            adm._http_holder.update(server=None, thread=None, port=0)

    def test_dead_tile_listener_socket_is_released(self):
        adm = self.admin
        closed = []

        class Dead:
            def server_close(self):
                closed.append(1)
        lm = adm.LogicModule(StubFramework())
        lm.listener_port = 1
        saved = dict(adm._tile_holder)
        adm._tile_holder.update(server=Dead(), thread=None)
        orig = adm._BoundedHTTPServer

        def busy(*a, **kw):
            raise OSError("busy")
        adm._BoundedHTTPServer = busy
        try:
            self.assertIn("busy", lm._ensure_tile_redirect())
            self.assertEqual(closed, [1])
            self.assertIsNone(adm._tile_holder["server"])
        finally:
            adm._BoundedHTTPServer = orig
            adm._tile_holder.clear()
            adm._tile_holder.update(saved)

    def test_playlist_path_on_admin_port_redirects_home(self):
        lm, _req, stop = self._remote_server()
        lm.is_forwarded = lambda *_a: False
        import http.client
        port = lm.listener_port or lm.server.server_address[1]
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/playlist.html")
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual((r.status, r.getheader("Location")), (302, "/"))
        finally:
            stop()

    def test_index_is_gzipped_and_revalidated_with_etag(self):
        import gzip
        import http.client
        lm, _req, stop = self._remote_server()
        lm.is_forwarded = lambda *_a: False
        port = lm.listener_port or lm.server.server_address[1]

        def get(path, **hdrs):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", path, headers=hdrs)
            r = c.getresponse()
            body = r.read()
            c.close()
            return r.status, dict((k.lower(), v) for k, v in r.getheaders()), body
        try:
            raw = self.admin.INDEX_HTML.encode("utf-8")
            st, h, body = get("/")
            self.assertEqual((st, body), (200, raw))
            self.assertNotIn("content-encoding", h)
            self.assertEqual(h["cache-control"], "no-cache")
            etag = h["etag"]
            st, h, body = get("/", **{"Accept-Encoding": "gzip, deflate, br"})
            self.assertEqual((st, h["content-encoding"]), (200, "gzip"))
            self.assertEqual(gzip.decompress(body), raw)
            self.assertLess(len(body), len(raw) // 3)
            self.assertEqual(h["etag"], etag)
            st, h, body = get("/index.html", **{"If-None-Match": etag})
            self.assertEqual((st, body, h["etag"]), (304, b"", etag))
            st, _h, _b = get("/", **{"If-None-Match": '"stale"'})
            self.assertEqual(st, 200)
            st, h, _b = get("/", **{"Accept-Encoding": "gzip;q=0"})
            self.assertNotIn("content-encoding", h)
            # Large JSON is compressed too; small JSON stays plain.
            big = {"x": "y" * 5000}
            lm.api_list_sounds = lambda: big
            st, h, body = get("/api/sounds", **{"Accept-Encoding": "gzip"})
            self.assertEqual(h.get("content-encoding"), "gzip")
            self.assertEqual(json.loads(gzip.decompress(body)), big)
            self.assertEqual(h["cache-control"], "no-store")
            lm.api_list_sounds = lambda: {"x": 1}
            st, h, body = get("/api/sounds", **{"Accept-Encoding": "gzip"})
            self.assertNotIn("content-encoding", h)
            self.assertEqual(json.loads(body), {"x": 1})
            # Via the HS forwarding: never gzip (unverified proxy).
            lm.is_forwarded = lambda *_a: True
            lm.api_list_sounds = lambda: big
            st, h, body = get("/", **{"Accept-Encoding": "gzip"})
            self.assertNotIn("content-encoding", h)
        finally:
            stop()

    def test_oauth_callback_requires_issued_state(self):
        adm = self.admin
        lm, req, stop = self._remote_server()
        adm.set_remote_password("geheim123")
        try:
            # Forwarded, no session: a forged callback stays behind login.
            st, _b, _ = req("GET", "/sonos/oauth/callback?code=x&state=forged")
            self.assertEqual(st, 401)
            # The state from /oauth/start lets the Sonos redirect through
            # once (the SameSite cookie is not sent on that navigation).
            tok = adm.new_oauth_state()
            st, body, _ = req("GET", "/sonos/oauth/callback?code=x&state=" + tok)
            self.assertEqual(st, 400)
            self.assertIn(b"cloud not configured", body)
            st, _b, _ = req("GET", "/sonos/oauth/callback?code=x&state=" + tok)
            self.assertEqual(st, 401)          # single use
            # On the LAN a callback without a valid state is refused too.
            lm.is_forwarded = lambda *_a: False
            st, body, _ = req("GET", "/oauth/callback?code=x&state=forged")
            self.assertEqual(st, 400)
            self.assertIn(b"Unknown or expired", body)
            params = None
            with adm._registry_lock:
                saved = dict(adm._cloud)
                adm._cloud.update(clientId="i", clientSecret="s", redirectBase="http://hs:8080")
            try:
                params = lm.oauth_start_params()
            finally:
                with adm._registry_lock:
                    adm._cloud.clear()
                    adm._cloud.update(saved)
            self.assertNotEqual(params["state"], "sonos-admin")
            self.assertTrue(adm.oauth_state_valid(params["state"]))
        finally:
            stop()

    def test_parallel_logins_cannot_exceed_brake(self):
        adm = self.admin
        adm.set_remote_password("geheim123")
        try:
            with adm._auth_lock:
                adm._login_failures.clear()
            results = []
            ts = [threading.Thread(target=lambda: results.append(
                adm.check_remote_password("wrong-guess"))) for _ in range(30)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(results.count("bad"), adm.LOGIN_FAIL_MAX)
            self.assertEqual(results.count("locked"), 30 - adm.LOGIN_FAIL_MAX)
            with adm._auth_lock:
                adm._login_failures.clear()
            self.assertEqual(adm.check_remote_password("geheim123"), "ok")
            with adm._auth_lock:
                self.assertEqual(adm._login_failures, [])
        finally:
            adm.set_remote_password("")
            with adm._auth_lock:
                adm._login_failures.clear()

    def test_on_init_loads_registry_before_anything_can_save(self):
        adm = self.admin

        class _Slot:
            def __init__(self, v): self.value = v
        saved = json.dumps({"v": 1, "players": [{"id": "keep", "name": "K", "ip": "10.0.0.3",
                                                 "mac": "", "uuid": "RINCON_K"}],
                            "defaults": {"marqueeMaxLength": 15}})
        inputs = {k: _Slot(v) for k, v in {
            "HttpPort": 0, "AutoDiscoverInterval": 300, "DiscoveryTimeout": 1,
            "CloudClientId": b"", "CloudClientSecret": b"", "OAuthRedirectBase": b"",
            "TriggerDiscovery": 0, "WebBasePath": b"sonos"}.items()}
        store = {"PersistedRegistry": _Slot(saved.encode())}
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        order = []
        orig_load = lm._load_persisted
        lm._load_persisted = lambda st: (order.append("load"), orig_load(st))
        lm._start_server = lambda port: (order.append("server"), None)[1]  # bind fails
        with adm._registry_lock:
            adm._players.clear()
        try:
            lm.on_init(inputs, store)
            self.assertEqual(order, ["load", "server"])
            self.assertIn("Tick", fw.timers)            # watchdog still armed
            self.assertIs(adm._admin_instance_ref["instance"], lm)
            self.assertEqual(adm._player_defaults.get("marqueeMaxLength"), 15)
            self.assertEqual(fw.outputs["LastError"], b"PORT_BIND_FAILED")
        finally:
            with adm._registry_lock:
                adm._players.clear()
                adm._player_defaults["marqueeMaxLength"] = 0

    def test_cloud_block_inputs_win_over_stored_values(self):
        adm = self.admin

        class _Slot:
            def __init__(self, v): self.value = v
        saved = json.dumps({"v": 1, "cloud": {"clientId": "stored-id",
                                              "clientSecret": "stored-secret",
                                              "redirectBase": "https://old"}})
        inputs = {k: _Slot(v) for k, v in {
            "HttpPort": 0, "AutoDiscoverInterval": 300, "DiscoveryTimeout": 1,
            "CloudClientId": b"input-id", "CloudClientSecret": b"",
            "OAuthRedirectBase": b"", "TriggerDiscovery": 0,
            "WebBasePath": b""}.items()}
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm._start_server = lambda port: None
        try:
            lm.on_init(inputs, {"PersistedRegistry": _Slot(saved.encode())})
            with adm._registry_lock:
                self.assertEqual(adm._cloud["clientId"], "input-id")
                # Empty inputs keep what was set in the web UI.
                self.assertEqual(adm._cloud["clientSecret"], "stored-secret")
                self.assertEqual(adm._cloud["redirectBase"], "https://old")
        finally:
            with adm._registry_lock:
                for k in ("clientId", "clientSecret", "redirectBase"):
                    adm._cloud[k] = ""

    def test_corrupt_envelope_is_not_overwritten_or_replaced_by_legacy(self):
        adm = self.admin

        class _Slot:
            def __init__(self, v): self.value = v
        legacy = json.dumps([{"id": "old", "name": "Old", "ip": "1.2.3.4",
                              "mac": "", "uuid": "RINCON_OLD"}])
        store = {"PersistedRegistry": _Slot(b'{"v":1,"players":[{"id"'),
                 "PersistedPlayers": _Slot(legacy.encode())}
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        with adm._registry_lock:
            adm._players.clear()
        lm._persist_blocked = True
        lm._load_persisted(store)
        if not lm._envelope_corrupt:
            lm._persist_blocked = False
        with adm._registry_lock:
            self.assertNotIn("old", adm._players)
        lm._persist()                                    # e.g. a discovery
        self.assertEqual(fw.stores, {})
        lm._persist(user_change=True)                    # user edits in the UI
        self.assertIsNotNone(saved_registry(adm, fw.stores))

    def test_legacy_stores_cleared_after_migration(self):
        adm = self.admin

        class _Slot:
            def __init__(self, v): self.value = v
        legacy = json.dumps([{"id": "mig", "name": "M", "ip": "1.2.3.5",
                              "mac": "", "uuid": "RINCON_MIG"}])
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        with adm._registry_lock:
            adm._players.clear()
        try:
            lm._load_persisted({"PersistedPlayers": _Slot(legacy.encode())})
            self.assertTrue(lm._sb_force)
            lm._persist()
            self.assertEqual([p["id"] for p in saved_registry(adm, fw.stores)["players"]], ["mig"])
            # The banks overwrite the old stores; nothing else clears them
            # (they are bank stores now).
            self.assertNotIn("PersistedPlayers", fw.stores)
        finally:
            with adm._registry_lock:
                adm._players.clear()

    def test_publish_admin_url_writes_browsable_url_to_debug(self):
        """The integrator looks at the HS debug page for a clickable
        link to the admin UI. _publish_admin_url must format the URL
        as 'http://<lan-ip>:<port>/' so the HS web UI's auto-linkify
        works. When LAN-IP detection fails it must fall back to a
        '<homeserver-ip>' placeholder rather than 127.0.0.1, otherwise
        the link would be useless on any browser other than the HS's
        own console."""
        adm = self.admin
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm.fw = fw
        lm.debug = fw.create_debug_section()
        # Force a believable IP rather than running the live UDP trick.
        adm._get_local_lan_ip = lambda: "192.168.10.5"
        lm._publish_admin_url(8080)
        self.assertEqual(lm.debug.fields["Admin URL"],
                         "http://192.168.10.5:8080/")
        # Fallback: detection returns "" / 127.0.0.1.
        adm._get_local_lan_ip = lambda: ""
        lm._publish_admin_url(9090)
        self.assertEqual(lm.debug.fields["Admin URL"],
                         "http://<homeserver-ip>:9090/")
        adm._get_local_lan_ip = lambda: "127.0.0.1"
        lm._publish_admin_url(8081)
        self.assertEqual(lm.debug.fields["Admin URL"],
                         "http://<homeserver-ip>:8081/")

    def test_active_preset_persists_across_restart(self):
        """The user reported that the selected preset is lost after a
        HomeServer reboot. _mark_active_station now writes the {idx,
        name} pair to the PersistedActivePreset retentive store; the
        next on_init restores it so ActiveStation / ActiveStationName
        come back populated before any SOAP poll or NOTIFY arrives."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._mark_active_station(13, "Kitchen Mix")
        # Persisted as iso-8859-15 bytes per the HSL3 string-store
        # contract; payload is a small JSON object so a corrupt
        # / unreadable value can't break startup.
        stored = fw.stores.get("PersistedActivePreset")
        self.assertIsNotNone(stored, "no PersistedActivePreset written")
        self.assertIsInstance(stored, bytes)
        import json
        data = json.loads(stored.decode("iso-8859-15"))
        self.assertEqual(data, {"idx": 13, "name": "Kitchen Mix"})
        # Fresh LogicModule (simulating HS restart); restore must
        # republish the outputs.
        fw2 = StubFramework()
        lm2 = self.player.LogicModule(fw2)
        lm2.debug = fw2.create_debug_section()
        class _SS:
            def __init__(self, v): self.value = v
        store = {"PersistedActivePreset": _SS(stored)}
        lm2._restore_active_preset(store)
        self.assertEqual(lm2._active_station, 13)
        self.assertEqual(lm2._active_station_name, "Kitchen Mix")
        self.assertEqual(fw2.outputs.get("ActiveStation"), 13.0)
        self.assertEqual(fw2.outputs.get("ActiveStationName"),
                         b"Kitchen Mix")

    def test_active_preset_restore_skips_garbage(self):
        """Malformed / empty store entries must not crash on_init —
        they simply leave the defaults in place so the visualisation
        starts blank rather than failing the whole module bring-up."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        class _SS:
            def __init__(self, v): self.value = v
        for bad in (b"", b"not-json{{{", b'"just-a-string"', b"[]", b'{"idx":"x"}'):
            lm2 = self.player.LogicModule(StubFramework())
            lm2._restore_active_preset({"PersistedActivePreset": _SS(bad)})
            self.assertEqual(lm2._active_station, 0,
                "malformed store '{}' must not advance active station".format(bad))

    def test_ensure_server_alive_leaves_live_thread_alone(self):
        """A healthy server thread must not be touched by the watchdog
        — otherwise every Tick would churn the HTTP server."""
        adm = self.admin
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm.fw = fw
        lm.debug = fw.create_debug_section()
        class _Alive:
            def is_alive(self): return True
        lm.server_thread = _Alive()
        lm.server = object()
        rebind_calls = []
        lm._start_server = lambda p: rebind_calls.append(p) or 0
        lm._ensure_server_alive()
        self.assertEqual(rebind_calls, [],
            "watchdog must NOT rebind when the thread is alive")

    def test_action_play_sound_uses_native_audioclip_when_available(self):
        """The primary path on modern S2 firmware is the native
        AudioClip service — single SOAP call, Sonos handles ducking +
        auto-resume internally. Verifies the Player only dispatches
        LoadAudioClip when the service accepts the call, and skips
        the snapshot / restore SOAP traffic entirely."""
        upload_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt fake"
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
                    mod._sounds["snd_1"] = {
                        "id": "snd_1", "name": "Doorbell",
                        "filename": "doorbell.wav",
                        "mime": "audio/wav", "source": "uploaded",
                        "size": len(upload_bytes),
                        "_data": upload_bytes,
                    }
                ref = getattr(mod, "_admin_instance_ref", None)
                if ref is not None:
                    class _FakeAdmin:
                        listener_port = 8080
                    ref["instance"] = _FakeAdmin()
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        calls = []
        def fake_soap(service, action, envelope):
            calls.append((service, action, envelope))
            return (True, "", "")
        lm._soap = fake_soap
        # No real polling required — native path doesn't poll.
        original_sleep = self.player.time.sleep
        self.player.time.sleep = lambda *_a, **_kw: None
        try:
            lm._action_play_sound(1)
        finally:
            self.player.time.sleep = original_sleep
        services = [s for (s, _a, _e) in calls]
        actions = [a for (_s, a, _e) in calls]
        # Exactly one SOAP call — to AudioClip.LoadAudioClip.
        self.assertEqual(actions, ["LoadAudioClip"])
        self.assertEqual(services, ["AudioClip"])
        # And the envelope carries the sound URL + display name.
        env = calls[0][2]
        self.assertIn("doorbell.wav", env)
        self.assertIn(":8080/", env)
        self.assertIn("<Name>Doorbell</Name>", env)
        self.assertIn("<ClipType>CUSTOM</ClipType>", env)
        # NO snapshot/restore SOAP issued.
        self.assertNotIn("GetMediaInfo", actions)
        self.assertNotIn("SetAVTransportURI", actions)

    def test_action_play_sound_falls_back_to_snapshot_restore_on_s1(self):
        """Older S1 firmware doesn't expose AudioClip — the service
        responds with HTTP 404 / SOAP fault. The Player must then
        snapshot, play via SetAVTransportURI + Play, poll for
        STOPPED, and restore."""
        # Seed an Admin sound in every loaded admin module so
        # _admin_sound_url resolves.
        upload_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt fake-bytes"
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
                    mod._sounds["snd_1"] = {
                        "id": "snd_1", "name": "Doorbell",
                        "filename": "doorbell.wav",
                        "mime": "audio/wav", "source": "uploaded",
                        "size": len(upload_bytes),
                        "_data": upload_bytes,
                    }
                ref = getattr(mod, "_admin_instance_ref", None)
                if ref is not None:
                    class _FakeAdmin:
                        listener_port = 8080
                    ref["instance"] = _FakeAdmin()

        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"

        # Build a SOAP stub that returns a believable snapshot then
        # signals STOPPED on subsequent GetTransportInfo polls.
        calls = []
        poll_count = {"n": 0}
        def fake_soap(service, action, envelope):
            calls.append((service, action, envelope))
            # Simulate S1 hardware: AudioClip service rejected.
            if action == "LoadAudioClip":
                return (False, "<UPnPError><errorCode>401</errorCode></UPnPError>", "401")
            if action == "GetMediaInfo":
                return (True,
                        "<CurrentURI>x-sonosapi-stream:s24939</CurrentURI>"
                        "<CurrentURIMetaData>&lt;DIDL/&gt;</CurrentURIMetaData>",
                        "")
            if action == "GetPositionInfo":
                return (True,
                        "<TrackURI>x-sonosapi-stream:s24939</TrackURI>"
                        "<RelTime>0:00:00</RelTime>", "")
            if action == "GetTransportInfo":
                poll_count["n"] += 1
                # First call (snapshot) returns PLAYING; subsequent
                # polls (waiting for sound to end) return STOPPED.
                state = "PLAYING" if poll_count["n"] == 1 else "STOPPED"
                return (True,
                        "<CurrentTransportState>{}</CurrentTransportState>".format(state),
                        "")
            if action == "GetVolume":
                return (True, "<CurrentVolume>42</CurrentVolume>", "")
            if action == "GetMute":
                return (True, "<CurrentMute>0</CurrentMute>", "")
            # Everything else (SetAVTransportURI / Play / Seek /
            # SetVolume / SetMute) succeeds silently.
            return (True, "", "")
        lm._soap = fake_soap
        lm._clip_start_grace_s = 0
        # Don't actually sleep in the test poll loop.
        original_sleep = self.player.time.sleep
        self.player.time.sleep = lambda *_a, **_kw: None
        try:
            lm._action_play_sound(1)
        finally:
            self.player.time.sleep = original_sleep

        actions = [a for (_s, a, _e) in calls]
        # Snapshot collected the right metadata
        for needed in ("GetMediaInfo", "GetPositionInfo", "GetTransportInfo",
                       "GetVolume", "GetMute"):
            self.assertIn(needed, actions, needed)
        # The sound URL was dispatched and Play issued
        seturi_envs = [e for (_s, a, e) in calls if a == "SetAVTransportURI"]
        self.assertTrue(any("doorbell.wav" in e and ":8080/" in e
                            for e in seturi_envs),
                        "expected the sound URL (path /sounds/.../doorbell.wav on port 8080) in one of the SetAVTransportURI calls; got: {}".format(seturi_envs))
        # After playback the original CurrentURI was restored AND Play
        # was re-issued (snapshot state was PLAYING).
        self.assertTrue(any("x-sonosapi-stream:s24939" in e
                            for e in seturi_envs),
                        "expected the snapshotted CurrentURI in a SetAVTransportURI restore call")
        # Volume + Mute restored
        self.assertTrue(any(a == "SetVolume" for (_s, a, _e) in calls))
        self.assertTrue(any(a == "SetMute" for (_s, a, _e) in calls))
        # And the last Play (after restore) is present
        play_count = sum(1 for (_s, a, _e) in calls if a == "Play")
        self.assertGreaterEqual(play_count, 2,
                                "expected at least two Play actions: one for sound, one for restore")

    def test_s1_sound_restore_skipped_when_preset_started_meanwhile(self):
        """A preset pressed while an S1 fallback clip plays must win:
        the clip worker may not restore the old source on top of it.
        And a clip started during another clip must restore the state
        from before the FIRST clip, not the first clip itself."""
        for mod_name, mod in list(sys.modules.items()):
            if mod is not None and "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
                    mod._sounds["snd_1"] = {
                        "id": "snd_1", "name": "Doorbell", "filename": "doorbell.wav",
                        "mime": "audio/wav", "source": "uploaded", "size": 4,
                        "_data": b"RIFF",
                    }
                ref = getattr(mod, "_admin_instance_ref", None)
                if ref is not None:
                    class _FakeAdmin:
                        listener_port = 8080
                    ref["instance"] = _FakeAdmin()

        def make(on_sound_play):
            fw = StubFramework()
            lm = self.player.LogicModule(fw)
            lm.debug = fw.create_debug_section()
            lm._host = "10.0.0.5"
            calls = []

            def fake_soap(service, action, envelope, host=None):
                calls.append((action, envelope))
                if action == "LoadAudioClip":
                    return (False, "", "401")
                if action == "GetMediaInfo":
                    return (True, "<CurrentURI>x-sonosapi-stream:s1</CurrentURI>", "")
                if action == "GetTransportInfo":
                    return (True, "<CurrentTransportState>STOPPED</CurrentTransportState>", "")
                if action == "Play":
                    on_sound_play(lm)
                return (True, "", "")
            lm._soap = fake_soap
            lm._clip_start_grace_s = 0
            return lm, calls

        orig_sleep = self.player.time.sleep
        self.player.time.sleep = lambda *_a, **_kw: None
        try:
            # 1) Preset bumped while the clip plays → no restore at all.
            lm, calls = make(lambda m: m._bump_preset_version())
            lm._action_play_sound(1)
            restores = [e for (a, e) in calls
                        if a == "SetAVTransportURI" and "s1" in e]
            self.assertEqual(restores, [])
            self.assertNotIn("SetVolume", [a for (a, _e) in calls])
            self.assertIsNone(lm._sound_snapshot)

            # 2) Clip during clip: the inner clip reuses the outer
            # snapshot; only the newest clip restores, exactly once.
            state = {"nested": False}

            def nested(m):
                if not state["nested"]:
                    state["nested"] = True
                    m._action_play_sound(1)
            lm, calls = make(nested)
            lm._action_play_sound(1)
            snaps = [a for (a, _e) in calls if a == "GetMediaInfo"]
            self.assertEqual(len(snaps), 1, "second clip must not re-snapshot")
            restores = [e for (a, e) in calls
                        if a == "SetAVTransportURI" and "s1" in e]
            self.assertEqual(len(restores), 1)
            self.assertIsNone(lm._sound_snapshot)

            # 3) Second clip arrives DURING the first clip's restore
            # (after it put the radio URI back, before Play): it reuses
            # the original snapshot, the first restore stops, and the
            # second one restores the radio, playing.
            fw = StubFramework()
            lm = self.player.LogicModule(fw)
            lm.debug = fw.create_debug_section()
            lm._host = "10.0.0.5"
            lm._clip_start_grace_s = 0
            calls = []
            flags = {"second": False}

            def soap3(service, action, envelope, host=None):
                calls.append((action, envelope))
                if action == "LoadAudioClip":
                    return (False, "", "401")
                if action == "GetMediaInfo":
                    return (True, "<CurrentURI>x-sonosapi-stream:s1</CurrentURI>", "")
                if action == "GetTransportInfo":
                    # Snapshot (first read): radio playing; then the
                    # clips run to their end.
                    first = [a for a, _e in calls].count("GetTransportInfo") == 1
                    return (True, "<CurrentTransportState>%s</CurrentTransportState>"
                            % ("PLAYING" if first else "STOPPED"), "")
                if (action == "SetAVTransportURI" and "s1" in envelope
                        and not flags["second"]):
                    flags["second"] = True
                    lm._action_play_sound(1)
                return (True, "", "")
            lm._soap = soap3
            lm._action_play_sound(1)
            snaps = [a for (a, _e) in calls if a == "GetMediaInfo"]
            self.assertEqual(len(snaps), 1, "clip during restore must not re-snapshot")
            # The last restore put the radio back and resumed it.
            last_uri = max(i for i, (a, e) in enumerate(calls)
                           if a == "SetAVTransportURI" and "s1" in e)
            self.assertIn("Play", [a for a, _e in calls[last_uri:]])
            self.assertIsNone(lm._sound_snapshot)
        finally:
            self.player.time.sleep = orig_sleep

    def test_wait_until_stopped_ignores_stopped_before_clip_starts(self):
        """STOPPED reported while the clip is still buffering must not
        end the wait; STOPPED after the clip ran does."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._host = "10.0.0.5"
        seq = ["STOPPED", "STOPPED", "TRANSITIONING", "PLAYING", "STOPPED", "PLAYING"]
        seen = []
        def soap(service, action, envelope, host=None):
            st = seq[len(seen)]
            seen.append(st)
            return (True, "<CurrentTransportState>%s</CurrentTransportState>" % st, "")
        lm._soap = soap
        orig = self.player.time.sleep
        self.player.time.sleep = lambda *_a, **_k: None
        try:
            lm._wait_until_stopped(timeout_s=30)
        finally:
            self.player.time.sleep = orig
        self.assertEqual(len(seen), 5)

    def test_s1_restore_returns_to_queue_track(self):
        """Queue playback restores the track number before the time
        offset; a radio stream gets no TRACK_NR seek."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._host = "10.0.0.5"
        calls = []
        lm._soap = lambda s, a, e, host=None: (calls.append((a, e)) or (True, "", ""))
        lm._restore_transport({
            "currentUri": "x-rincon-queue:RINCON_X#0", "currentUriMeta": "",
            "relTime": "0:01:30", "track": 7, "state": "PLAYING",
            "volume": None, "mute": None})
        seeks = [e for (a, e) in calls if a == "Seek"]
        self.assertEqual(len(seeks), 2)
        self.assertIn("<Unit>TRACK_NR</Unit><Target>7</Target>", seeks[0])
        self.assertIn("<Unit>REL_TIME</Unit><Target>0:01:30</Target>", seeks[1])
        calls.clear()
        lm._restore_transport({
            "currentUri": "x-sonosapi-stream:s1", "currentUriMeta": "",
            "relTime": "0:00:00", "track": 1, "state": "PLAYING",
            "volume": None, "mute": None})
        self.assertNotIn("Seek", [a for (a, _e) in calls])

    def test_play_sound_unreachable_does_not_run_s1_fallback(self):
        for mod_name, mod in list(sys.modules.items()):
            if mod is not None and "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
                    mod._sounds["snd_1"] = {
                        "id": "snd_1", "name": "Doorbell", "filename": "doorbell.wav",
                        "mime": "audio/wav", "source": "uploaded", "size": 4,
                        "_data": b"RIFF",
                    }
                ref = getattr(mod, "_admin_instance_ref", None)
                if ref is not None:
                    class _FakeAdmin:
                        listener_port = 8080
                    ref["instance"] = _FakeAdmin()
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        calls = []
        lm._soap = lambda s, a, e, host=None: (calls.append(a) or (False, "", "UNREACHABLE"))
        lm._action_play_sound(1)
        self.assertEqual(calls, ["LoadAudioClip"])
        self.assertIn(b"UNREACHABLE", fw.outputs.get("LastError", b""))

    def test_title_names_tv_and_line_in_sources(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._active_station_name = "Radio 538"
        self.assertEqual(lm._resolve_title("", "", "x-sonos-htastream:RINCON_X:spdif"), "TV")
        self.assertEqual(lm._resolve_title("", "", "x-rincon-stream:RINCON_X"), "Line-In")
        self.assertEqual(lm._resolve_title("", "", "x-rincon:RINCON_Y"), "")
        self.assertEqual(lm._resolve_title("", "", "x-rincon-mp3radio://a/b"), "Radio 538")
        self.assertEqual(lm._resolve_title("Song", "", "x-sonos-htastream:X"), "Song")

    def test_failed_position_poll_keeps_track_and_group(self):
        """GetPositionInfo failing on an otherwise good poll must not
        blank the title or make a group member look standalone."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._last_title = "Song"
        lm._last_artist = "Band"
        lm._last_group_master = "RINCON_AA"
        lm._apply_status_poll(True, "PLAYING", 10, False, "", "", "", "",
                              None, None, None, "")
        self.assertEqual(lm._last_title, "Song")
        self.assertEqual(lm._last_artist, "Band")
        self.assertEqual(lm._last_group_master, "RINCON_AA")

    def test_notify_with_old_sid_is_ignored(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._sid_av = "uuid:NEW"
        body = ("<e:propertyset xmlns:e=\"urn:schemas-upnp-org:event-1-0\"><e:property>"
                "<LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;"
                "&lt;TransportState val=&quot;PLAYING&quot;/&gt;"
                "&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>")
        applied = []
        lm._apply_notify_parsed = lambda parsed: applied.append(parsed)
        lm._dispatch_notify("av", body, "uuid:OLD")
        self.assertEqual(applied, [])
        lm._dispatch_notify("av", body, "uuid:NEW")
        self.assertEqual(len(applied), 1)
        # No SID yet (SUBSCRIBE in flight): the initial event is taken.
        lm._sid_av = ""
        lm._dispatch_notify("av", body, "uuid:ANY")
        self.assertEqual(len(applied), 2)

    def test_local_ip_prefers_route_towards_speaker(self):
        dests = []

        class FakeSock:
            def __init__(self, *_a):
                self.dest = None
            def connect(self, dest):
                dests.append(dest)
                if dest[0] == "8.8.8.8":
                    raise OSError("no default route")
                self.dest = dest
            def getsockname(self):
                return ("192.168.50.2", 0)
            def close(self):
                pass
        orig = self.player.socket.socket
        self.player.socket.socket = FakeSock
        try:
            self.assertEqual(self.player._get_local_lan_ip("192.168.50.20"), "192.168.50.2")
            self.assertEqual(dests, [("192.168.50.20", 1400)])
            dests.clear()
            # Isolated LAN, no target known: falls back to loopback.
            self.assertEqual(self.player._get_local_lan_ip(), "127.0.0.1")
            self.assertEqual(dests, [("8.8.8.8", 80)])
        finally:
            self.player.socket.socket = orig

    def test_tick_timer_rearmed_even_if_reload_fails(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._poll_interval_s = 30
        def boom(**_kw):
            raise RuntimeError("x")
        lm._reload_tunables = boom
        lm._run_detached = lambda fn: None
        class _T:
            changed = True
        class _F:
            changed = False
        lm.on_timer({"Tick": _T(), "Marquee": _F()})
        self.assertEqual(fw.timers["Tick"], 30)

    def test_action_play_sound_unknown_writes_error(self):
        """Unknown sound (empty library or out-of-range index) surfaces
        SOUND_NOT_FOUND on LastError without dispatching any SOAP."""
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        calls = []
        lm._soap = lambda *a, **kw: (calls.append(a) or (True, "", ""))
        lm._action_play_sound(1)
        self.assertEqual(calls, [])
        self.assertIn(b"SOUND_NOT_FOUND", fw.outputs.get("LastError", b""))

    def test_admin_api_add_sound_round_trip(self):
        """Upload via api_add_sound, list, then remove. Audio bytes
        survive a persist/load round-trip through the retentive store."""
        import base64 as b64
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_sounds"):
                with mod._registry_lock:
                    mod._sounds.clear()
        payload = b"\x52\x49\x46\x46\x10\x00\x00\x00WAVEfmt synthetic"
        r = lm.api_add_sound({
            "name": "Doorbell",
            "filename": "doorbell.wav",
            "mime": "audio/wav",
            "data_b64": b64.b64encode(payload).decode("ascii"),
        })
        self.assertEqual(r["sound"]["name"], "Doorbell")
        self.assertEqual(r["sound"]["size"], len(payload))
        self.assertEqual(r["sound"]["source"], "uploaded")
        # data_b64 must NOT round-trip through the public listing; the
        # built-in slow whoop is always listed too.
        listing = lm.api_list_sounds()
        self.assertEqual([x["source"] for x in listing["sounds"]], ["uploaded", "builtin"])
        self.assertNotIn("data_b64", listing["sounds"][0])
        # Module-level get_sound_bytes returns the bytes
        sid = r["sound"]["id"]
        self.assertEqual(self.admin.get_sound_bytes(sid), payload)
        # The bytes are a file; the saved registry holds what it is.
        with open(self.admin._sound_file(sid), "rb") as fh:
            self.assertEqual(fh.read(), payload)
        meta = saved_registry(self.admin, fw.stores)["sounds"]
        self.assertEqual([(m["id"], m["size"]) for m in meta], [(sid, len(payload))])
        self.assertNotIn("PersistedSounds", fw.stores)
        # Round-trip through the retentive store
        with self.admin._registry_lock:
            self.admin._sounds.clear()
        class _Slot:
            def __init__(self, v): self.value = v
        class _Store(dict):
            def __getitem__(self, k): return _Slot(fw.stores.get(k, b""))
        lm._load_persisted(_Store())
        self.assertEqual(self.admin.get_sound_bytes(sid), payload)
        # Remove: the file goes too.
        lm.api_remove_sound(sid)
        with self.admin._registry_lock:
            self.assertEqual([r for r in self.admin._sounds.values() if r.get("source") != "builtin"], [])
        self.assertFalse(os.path.exists(self.admin._sound_file(sid)))
        with self.assertRaises(ValueError):
            lm.api_remove_sound(self.admin.BUILTIN_WHOOP_ID)

    def test_admin_api_add_sound_rejects_oversized(self):
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        import base64 as b64
        too_big = b"\x00" * (self.admin.MAX_SOUND_BYTES + 1)
        with self.assertRaises(ValueError):
            lm.api_add_sound({
                "name": "Too big",
                "data_b64": b64.b64encode(too_big).decode("ascii"),
            })

    def test_action_step_preset_empty_library_writes_error(self):
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_stations"):
                with mod._registry_lock:
                    mod._stations.clear()
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._action_step_preset(+1)
        self.assertEqual(fw.outputs["LastError"], b"NO_PRESETS")

    def test_admin_get_player_record_by_ip_mac_uuid_name(self):
        """LBS 22000's ZoneName output sources via this helper. Must
        resolve by every identifier the integrator might use in Host."""
        with self.admin._registry_lock:
            self.admin._players["x"] = {
                "id": "x", "name": "lr", "zoneName": "Living Room",
                "ip": "10.0.0.50", "mac": "00:0e:58:ab:cd:ef",
                "uuid": "RINCON_AABBCC", "model": "PLAY:5", "source": "ssdp",
            }
        for spec in ("10.0.0.50", "00:0E:58:AB:CD:EF", "RINCON_AABBCC", "lr", "LR"):
            rec = self.admin.get_player_record(spec)
            self.assertIsNotNone(rec, spec)
            self.assertEqual(rec["zoneName"], "Living Room")
        self.assertIsNone(self.admin.get_player_record("nothing"))
        self.assertIsNone(self.admin.get_player_record(""))

    def test_player_fetches_zone_name_from_admin_registry(self):
        """Player module's _admin_player_record walks sys.modules for
        the Admin's get_player_record. With Admin loaded and a known
        player, zoneName must reach the Player as iso-8859-15 bytes."""
        with self.admin._registry_lock:
            self.admin._players["k"] = {
                "id": "k", "name": "", "zoneName": "Kitchen",
                "ip": "10.0.0.7", "mac": "", "uuid": "RINCON_KK",
                "model": "One", "source": "ssdp",
            }
        rec = self.player._admin_player_record("RINCON_KK")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["zoneName"], "Kitchen")
        # And the to_iso_bytes helper converts it correctly for set_output.
        self.assertEqual(self.player.to_iso_bytes("Kitchen"), b"Kitchen")

    def test_lookup_station_by_name_case_insensitive(self):
        """StartRadioName lookup goes through _lookup_station_via_admin
        with a string. Must match case-insensitively."""
        with self.admin._registry_lock:
            self.admin._stations["a"] = {
                "id": "a", "name": "BBC Radio 1", "uri": "http://r1", "metadata": "",
            }
        self.assertEqual(self.player._lookup_station_via_admin("BBC Radio 1")["uri"], "http://r1")
        self.assertEqual(self.player._lookup_station_via_admin("bbc radio 1")["uri"], "http://r1")
        self.assertEqual(self.player._lookup_station_via_admin("BBC RADIO 1")["uri"], "http://r1")
        self.assertIsNone(self.player._lookup_station_via_admin("unknown"))

    def test_lookup_station_via_admin_returns_none_when_empty(self):
        self.assertIsNone(self.player._lookup_station_via_admin(1))

    def test_normalize_state_returns_title_case_friendly(self):
        """All transport states surface as Title-cased English. ZPSTR_
        prefix is stripped; known codes map to nicer short forms
        (PAUSED_PLAYBACK -> Paused, not 'Paused playback'); unknown
        codes fall back to 'Sentence case' so future Sonos states
        still look readable instead of ALL_CAPS."""
        n = self.player._normalize_state
        self.assertEqual(n("PLAYING"), "Playing")
        self.assertEqual(n("PAUSED_PLAYBACK"), "Paused")
        self.assertEqual(n("STOPPED"), "Stopped")
        self.assertEqual(n("TRANSITIONING"), "Transitioning")
        self.assertEqual(n("NO_MEDIA_PRESENT"), "No media")
        self.assertEqual(n("ZPSTR_BUFFERING"), "Buffering")
        self.assertEqual(n("ZPSTR_CONNECTING"), "Connecting")
        self.assertEqual(n("ZPSTR_PLAYING_TV"), "Playing TV")
        # Unknown future state — generic sentence case.
        self.assertEqual(n("SOME_NEW_THING"), "Some new thing")
        self.assertEqual(n(""), "")
        self.assertEqual(n(None), "")

    def test_is_url_like_title(self):
        """Detection of URI-shaped strings Sonos sometimes leaks
        into dc:title or streamContent. Real titles must not match."""
        c = self.player._is_url_like_title
        # URL-shaped — should be flagged
        self.assertTrue(c("http://stream.example.com/r.mp3"))
        self.assertTrue(c("https://icecast.example.com/live"))
        self.assertTrue(c("x-rincon-mp3radio://stream"))
        self.assertTrue(c("x-sonosapi-stream:s24939?sid=254"))
        self.assertTrue(c("x-sonos-spotify:spotify:track:abc"))
        self.assertTrue(c("x-rincon:RINCON_AABBCC"))
        self.assertTrue(c("file:///jffs/settings/savedqueues.rsq"))
        # Real titles — must not be flagged
        self.assertFalse(c("Bohemian Rhapsody"))
        self.assertFalse(c("BBC Radio 1"))
        self.assertFalse(c("Live at Madison Square Garden"))
        self.assertFalse(c(""))
        self.assertFalse(c(None))

    def test_resolve_title_prefers_stream_content(self):
        """streamContent wins when present and human-readable —
        that's the ICY 'now playing' label radio sends."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._active_station_name = "BBC Radio 1"
        # streamContent says "Beatles - Yesterday", dc:title empty
        self.assertEqual(lm._resolve_title("", "Beatles - Yesterday"),
                         "Beatles - Yesterday")
        # streamContent says "Beatles - Yesterday", dc:title also set
        # — streamContent still wins.
        self.assertEqual(lm._resolve_title("Some Title", "Beatles - Yesterday"),
                         "Beatles - Yesterday")

    def test_resolve_title_falls_back_to_preset_when_url(self):
        """When Sonos leaks the stream URL into dc:title or
        streamContent (typical right after connect), the LBS must
        fall back to the active preset name — the visualisation
        should show 'BBC Radio 1' not 'http://stream.bbc.co.uk/…'."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._active_station_name = "BBC Radio 1"
        # Both fields URL-shaped → preset name
        self.assertEqual(
            lm._resolve_title("x-rincon-mp3radio://stream",
                              "http://stream.bbc.co.uk/r1.mp3"),
            "BBC Radio 1",
        )
        # streamContent URL, dc:title real → dc:title wins
        self.assertEqual(
            lm._resolve_title("BBC Radio 1 Live",
                              "x-rincon-mp3radio://stream"),
            "BBC Radio 1 Live",
        )
        # Both empty → preset name
        self.assertEqual(lm._resolve_title("", ""), "BBC Radio 1")

    def test_resolve_title_strips_loading_prefix_from_preset(self):
        """The 'Loading: ' marquee-style prefix that
        _mark_active_station_loading writes must NOT appear in the
        title fallback — the user wants the bare preset name."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._active_station_name = "Loading: BBC Radio 1"
        self.assertEqual(lm._resolve_title("", ""), "BBC Radio 1")

    def test_resolve_title_empty_when_no_metadata_no_preset(self):
        """No real title anywhere and no preset → empty string,
        rather than letting a URL through."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._active_station_name = ""
        self.assertEqual(
            lm._resolve_title("http://leaked", "x-sonosapi-stream:s1"),
            "",
        )

    def test_apply_notify_uses_preset_name_when_title_is_url(self):
        """End-to-end check for the NOTIFY path: a radio stream's
        first notify often carries the stream URL in streamContent
        before ICY metadata arrives. Title output must show the
        preset name, not the URL."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        # User just triggered the BBC Radio 1 preset.
        lm._active_station_name = "BBC Radio 1"
        # First notify after connect: streamContent contains the URL.
        lm._apply_notify_parsed({
            "state":         "PLAYING",
            "title":         "",
            "artist":        "",
            "album":         "",
            "streamContent": "x-rincon-mp3radio://stream.bbc.co.uk/r1.mp3",
            "trackUri":      "x-sonosapi-stream:s12345",
        })
        # Title is the preset name, not the URL.
        self.assertEqual(fw.outputs["Title"], b"BBC Radio 1")

    def test_friendly_title_passes_real_titles_through_unchanged(self):
        """Real track titles preserve their original casing — we don't
        want to title-case "Hey Jude" into "Hey jude" or any such
        thing. Only ZPSTR_ leaks get the cleanup treatment."""
        f = self.player._friendly_title
        # Real titles untouched.
        self.assertEqual(f("Hey Jude"), "Hey Jude")
        self.assertEqual(f("BBC Radio 1"), "BBC Radio 1")
        self.assertEqual(f("Live at Madison Square Garden"),
                         "Live at Madison Square Garden")
        self.assertEqual(f("lowercase song title"),
                         "lowercase song title")
        # ZPSTR_ leaks get the same friendly treatment as State.
        self.assertEqual(f("ZPSTR_BUFFERING"), "Buffering")
        self.assertEqual(f("ZPSTR_CONNECTING"), "Connecting")
        # Plain "PLAYING" appearing in dc:title also gets cleaned (it
        # would only happen if Sonos leaked a state into the title,
        # but cheap to handle).
        self.assertEqual(f("PLAYING"), "Playing")
        self.assertEqual(f(""), "")
        self.assertEqual(f(None), "")

    def test_is_group_join_uri_distinguishes_from_other_schemes(self):
        """Only bare x-rincon:RINCON_xxx is the group-join scheme. The
        sibling x-rincon-* hyphen-prefixed URIs all mean different
        things and must NOT match."""
        c = self.player._is_group_join_uri
        self.assertTrue(c("x-rincon:RINCON_AABBCC112233"))
        self.assertTrue(c("x-rincon:RINCON_ANY"))
        # Hyphen-prefixed variants are different schemes and must miss.
        self.assertFalse(c("x-rincon-stream:RINCON_AABB"))
        self.assertFalse(c("x-rincon-mp3radio://stream"))
        self.assertFalse(c("x-rincon-cpcontainer:1006206cspotify"))
        self.assertFalse(c("x-rincon-queue:RINCON_xx#0"))
        self.assertFalse(c("x-rincon-playlist:RINCON_xx#A:PL/foo"))
        # And every other scheme misses too.
        self.assertFalse(c("x-sonosapi-stream:s12345"))
        self.assertFalse(c("http://stream.example.com/r.mp3"))
        self.assertFalse(c(""))
        self.assertFalse(c(None))

    def test_action_start_radio_join_preset_skips_play(self):
        """A preset whose URI is x-rincon:RINCON_<master> must dispatch
        ONE SetAVTransportURI (the player becomes a slave) and NO Play
        — slaves auto-inherit the master's transport state, so calling
        Play would just error or duplicate. Verifies the join branch in
        _action_start_radio."""
        with self.admin._registry_lock:
            self.admin._stations.clear()
            self.admin._stations["j"] = {
                "id": "j", "name": "Join Kitchen", "type": "join",
                "uri": "x-rincon:RINCON_KITCHENAABB",
                "metadata": "",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        calls = []
        lm._soap = lambda s, a, e: (calls.append((a, e)) or (True, "", ""))
        lm._action_start_radio(1)
        actions = [a for (a, _e) in calls]
        # Exactly one SOAP, exactly SetAVTransportURI — no Play.
        self.assertEqual(actions, ["SetAVTransportURI"])
        self.assertIn("x-rincon:RINCON_KITCHENAABB", calls[0][1])
        # ActiveStation + ActiveStationName captured for the visualisation.
        self.assertEqual(fw.outputs["ActiveStation"], 1.0)
        self.assertEqual(fw.outputs["ActiveStationName"], b"Join Kitchen")

    def test_is_container_uri_recognises_playlist_schemes(self):
        """The dispatch from _action_start_radio uses _is_container_uri
        to decide between direct-play and queue-and-play. Container URIs
        from Spotify (cpcontainer), Sonos saved queues (jffs), and
        x-rincon-playlist must route through the queue path."""
        c = self.player._is_container_uri
        self.assertTrue(c("x-rincon-cpcontainer:1006206cspotify:playlist:abc"))
        self.assertTrue(c("file:///jffs/settings/savedqueues.rsq#3"))
        self.assertTrue(c("x-rincon-playlist:RINCON_xxx#A:PLAYLISTS/foo"))
        # Direct streams and tracks must NOT match — they keep the
        # existing direct-play path.
        self.assertFalse(c("x-sonosapi-stream:s24939?sid=254"))
        self.assertFalse(c("x-rincon-mp3radio://stream.example.com/r1.mp3"))
        self.assertFalse(c("x-sonos-spotify:spotify:track:abc"))
        self.assertFalse(c("http://stream.example.com/r1.mp3"))
        self.assertFalse(c(""))

    def test_play_via_queue_detaches_slave_first(self):
        """When the player is currently a slave (CurrentTrackURI =
        x-rincon:MASTER), queue operations get silently rejected
        because the slave's transport follows the master. The fix:
        BecomeCoordinatorOfStandaloneGroup must run BEFORE the queue
        dance so the player owns its own queue."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._uuid = "RINCON_THIS"
        lm._last_group_master = "RINCON_MASTER"  # currently a slave
        calls = []
        lm._soap = lambda s, a, e: (calls.append(a) or (True, "", ""))
        lm._play_via_queue(
            "x-rincon-cpcontainer:1006206cspotify:playlist:abc",
            "<DIDL-Lite/>",
            5, "My Playlist",
        )
        # BecomeCoordinatorOfStandaloneGroup MUST come first, before
        # any queue manipulation.
        self.assertEqual(calls[0], "BecomeCoordinatorOfStandaloneGroup")
        self.assertEqual(calls[1:], [
            "RemoveAllTracksFromQueue",
            "AddURIToQueue",
            "SetAVTransportURI",
            "Play",
        ])
        # And the optimistic slave-state clear happened — a chained
        # call this cycle wouldn't try to detach a second time.
        self.assertEqual(lm._last_group_master, "")

    def test_play_via_queue_skips_detach_when_already_standalone(self):
        """No wasted SOAP on a player that's already coordinator /
        standalone. _last_group_master = "" → skip the detach step."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._uuid = "RINCON_THIS"
        lm._last_group_master = ""
        calls = []
        lm._soap = lambda s, a, e: (calls.append(a) or (True, "", ""))
        lm._play_via_queue(
            "x-rincon-cpcontainer:foo",
            "",
            1, "Test",
        )
        self.assertNotIn("BecomeCoordinatorOfStandaloneGroup", calls)
        self.assertEqual(calls, [
            "RemoveAllTracksFromQueue",
            "AddURIToQueue",
            "SetAVTransportURI",
            "Play",
        ])

    def test_join_preset_sets_optimistic_slave_state(self):
        """A Join preset (x-rincon:UUID) dispatches SetAVTransportURI
        and the NOTIFY confirming the slave state can lag the action
        by ~1 s. Optimistically update _last_group_master so an
        immediately-following playlist trigger sees the slave state
        and detaches before queue ops."""
        with self.admin._registry_lock:
            self.admin._stations.clear()
            self.admin._stations["j"] = {
                "id": "j", "name": "Join Kitchen", "type": "join",
                "uri": "x-rincon:RINCON_KITCHEN", "metadata": "",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._last_group_master = ""  # we believe we're standalone
        lm._soap = lambda s, a, e: (True, "", "")
        lm._action_start_radio(1)
        # _last_group_master now reflects the new slave state
        # without waiting for the NOTIFY round-trip.
        self.assertEqual(lm._last_group_master, "RINCON_KITCHEN")

    def test_play_via_queue_calls_required_soap_actions(self):
        """Container playback must issue the queue-and-play SOAP sequence
        (RemoveAllTracksFromQueue → AddURIToQueue → SetAVTransportURI
        with the queue URI → Play). Direct SetAVTransportURI on a
        cpcontainer URI is a no-op on Sonos — that's why playlists
        didn't play before."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._uuid = "RINCON_TESTAA"  # short-circuit the UUID resolve

        calls = []
        def fake_soap(service, action, envelope):
            calls.append((service, action, envelope))
            return (True, "", "")
        lm._soap = fake_soap

        lm._play_via_queue(
            "x-rincon-cpcontainer:1006206cspotify:playlist:abc",
            "<DIDL-Lite>...spotify metadata...</DIDL-Lite>",
            "Test Playlist",
        )
        actions = [a for (_s, a, _e) in calls]
        self.assertEqual(actions, [
            "RemoveAllTracksFromQueue",
            "AddURIToQueue",
            "SetAVTransportURI",
            "Play",
        ])
        # The SetAVTransportURI must point at the player's own queue URI.
        set_envelope = calls[2][2]
        self.assertIn("x-rincon-queue:RINCON_TESTAA#0", set_envelope)
        # The AddURIToQueue payload must carry the cpcontainer URI AND
        # the music-service metadata (XML-escaped).
        add_envelope = calls[1][2]
        self.assertIn("x-rincon-cpcontainer:1006206cspotify:playlist:abc", add_envelope)
        self.assertIn("spotify metadata", add_envelope)

    def test_group_form_sends_xrincon_to_each_member(self):
        """GroupPreset on the player triggers SetAVTransportURI with
        x-rincon:<master-UUID> on every member, leaving the master
        alone. The action issues one SOAP per member; we capture the
        host each SOAP went to and verify nothing was sent to the
        master."""
        # Seed Admin with three players and a group.
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._groups.clear()
            for pid, ip, uuid in (("a", "10.0.0.10", "RINCON_AA"),
                                  ("b", "10.0.0.11", "RINCON_BB"),
                                  ("c", "10.0.0.12", "RINCON_CC")):
                self.admin._players[pid] = {
                    "id": pid, "name": pid, "zoneName": pid.upper(),
                    "ip": ip, "mac": "", "uuid": uuid, "model": "",
                    "source": "ssdp",
                }
            self.admin._groups["g1"] = {
                "id": "g1", "name": "All", "master": "a", "members": ["b", "c"],
            }

        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        # The trigger player can be ANY of them — doesn't matter; the
        # action loops over Admin's member list.
        lm._host_spec = "RINCON_BB"
        lm._host = "10.0.0.11"
        lm._peer_ok = lambda ip, uuid: True

        calls = []
        own_host_seen = set()
        def fake_soap(service, action, envelope, host=None):
            # Capture (target host, action, payload-substring).
            calls.append((host or lm._host, action, envelope))
            own_host_seen.add(lm._host)
            return (True, "", "")
        lm._soap = fake_soap

        lm._action_group_form(1)  # Form by index
        # The player's own host must never be swapped out mid-action:
        # other worker threads (tick, volume) read it concurrently.
        self.assertEqual(own_host_seen, {"10.0.0.11"})

        # Each member got exactly one SetAVTransportURI; master did not.
        member_hosts = {h for (h, a, _) in calls if a == "SetAVTransportURI"}
        self.assertEqual(member_hosts, {"10.0.0.11", "10.0.0.12"})
        self.assertNotIn("10.0.0.10", member_hosts)
        # Every join payload references the master's RINCON UUID.
        for _h, a, env in calls:
            if a == "SetAVTransportURI":
                self.assertIn("x-rincon:RINCON_AA", env)
        # Master was standalone: no detach needed.
        self.assertNotIn("BecomeCoordinatorOfStandaloneGroup",
                         [a for (_h, a, _e) in calls])

    def _group_fixture(self):
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._groups.clear()
            for pid, ip, uuid in (("a", "10.0.0.10", "RINCON_AA"),
                                  ("b", "10.0.0.11", "RINCON_BB"),
                                  ("c", "10.0.0.12", "RINCON_CC")):
                self.admin._players[pid] = {
                    "id": pid, "name": pid, "zoneName": pid.upper(),
                    "ip": ip, "mac": "", "uuid": uuid, "model": "",
                    "source": "ssdp",
                }
            self.admin._groups["g1"] = {
                "id": "g1", "name": "All", "master": "a", "members": ["b", "c"],
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.11"
        return fw, lm

    def test_group_form_skips_member_whose_ip_moved(self):
        """A member whose registry IP now answers with another UDN is
        never joined (it would pull the wrong room into the group)."""
        fw, lm = self._group_fixture()
        lm._peer_ok = lambda ip, uuid: ip != "10.0.0.12"
        hosts = []
        lm._soap = lambda s, a, e, host=None: (hosts.append((host, a)) or (True, "", ""))
        lm._action_group_form("All")
        self.assertNotIn(("10.0.0.12", "SetAVTransportURI"), hosts)
        self.assertIn(b"GROUP_PARTIAL: C (not reachable)", fw.outputs.get("LastError", b""))

    def test_group_form_unreachable_master_aborts(self):
        fw, lm = self._group_fixture()
        lm._peer_ok = lambda ip, uuid: ip != "10.0.0.10"
        hosts = []
        lm._soap = lambda s, a, e, host=None: (hosts.append((host, a)) or (True, "", ""))
        lm._action_group_form("All")
        self.assertEqual(hosts, [])
        self.assertIn(b"GROUP_MASTER_UNREACHABLE: A", fw.outputs.get("LastError", b""))

    def test_group_form_detaches_grouped_master(self):
        fw, lm = self._group_fixture()
        lm._peer_ok = lambda ip, uuid: True
        calls = []
        def soap(s, a, e, host=None):
            calls.append((host, a))
            if a == "GetMediaInfo":
                return (True, "<CurrentURI>x-rincon:RINCON_ZZ</CurrentURI>", "")
            return (True, "", "")
        lm._soap = soap
        lm._action_group_form("All")
        self.assertIn(("10.0.0.10", "BecomeCoordinatorOfStandaloneGroup"), calls)
        joins = [c for c in calls if c[1] == "SetAVTransportURI"]
        self.assertGreater(calls.index(("10.0.0.10", "BecomeCoordinatorOfStandaloneGroup")),
                           calls.index(("10.0.0.10", "GetMediaInfo")))
        self.assertEqual(len(joins), 2)

    def test_group_form_verifies_speakers_in_parallel(self):
        fw, lm = self._group_fixture()

        def slow_ok(ip, uuid):
            time.sleep(0.3)
            return True
        lm._peer_ok = slow_ok

        def soap(s, a, e, host=None):
            if a == "SetAVTransportURI":
                time.sleep(0.3)
            return (True, "", "")
        lm._soap = soap
        t0 = time.monotonic()
        lm._action_group_form("All")
        # Checks (3) and joins (2) each ~0.3 s in parallel: ~0.6 s;
        # one by one 1.5 s.
        self.assertLess(time.monotonic() - t0, 1.1)
        self.assertNotIn("LastError", fw.outputs)
        # A member whose join fails is still reported per name.
        lm._peer_ok = lambda ip, uuid: True
        lm._soap = lambda s, a, e, host=None: (
            (False, "", "701") if a == "SetAVTransportURI" and host == "10.0.0.11"
            else (True, "", ""))
        lm._action_group_form("All")
        err = str(fw.outputs.get("LastError"))
        self.assertIn("GROUP_PARTIAL", err)
        self.assertIn("(701)", err)
        # A fault only while joining together: the retry alone works.
        joins = []

        def busy_once(s, a, e, host=None):
            if a == "SetAVTransportURI":
                joins.append(host)
                if host == "10.0.0.11" and joins.count(host) == 1:
                    return (False, "", "800")
            return (True, "", "")
        lm._soap = busy_once
        fw.outputs.pop("LastError", None)
        lm._action_group_form("All")
        self.assertEqual(joins.count("10.0.0.11"), 2)
        self.assertNotIn("GROUP_PARTIAL", str(fw.outputs.get("LastError")))

    def test_member_transport_goes_to_coordinator(self):
        """Pause on a grouped member is sent to the coordinator."""
        fw, lm = self._group_fixture()
        lm._last_group_master = "RINCON_AA"
        lm._peer_ok = lambda ip, uuid: True
        calls = []
        lm._soap = lambda s, a, e, host=None: (calls.append((host, a)) or (True, "", ""))
        lm._action_pause()
        self.assertEqual(calls, [("10.0.0.10", "Pause")])
        # Standalone / coordinator itself: own host (host=None).
        calls.clear()
        lm._last_group_master = ""
        lm._action_pause()
        self.assertEqual(calls, [(None, "Pause")])
        # Unverified coordinator address: fall back to own host.
        calls.clear()
        lm._last_group_master = "RINCON_AA"
        lm._peer_ok = lambda ip, uuid: False
        lm._action_pause()
        self.assertEqual(calls, [(None, "Pause")])

    def test_peer_ok_checks_udn_and_caches(self):
        fw, lm = self._group_fixture()
        fetches = []
        def fetch(ip):
            fetches.append(ip)
            return "<root><UDN>uuid:RINCON_AA</UDN></root>"
        lm._fetch_device_xml = fetch
        self.assertTrue(lm._peer_ok("10.0.0.10", "RINCON_AA"))
        self.assertTrue(lm._peer_ok("10.0.0.10", "RINCON_AA"))
        self.assertEqual(fetches, ["10.0.0.10"])
        self.assertFalse(lm._peer_ok("10.0.0.10", "RINCON_BB"))
        self.assertFalse(lm._peer_ok("", "RINCON_AA"))
        self.assertFalse(lm._peer_ok("10.0.0.10", ""))

    def test_group_form_partial_failure_reports_error(self):
        """When some members can't be joined (resolve fails or SOAP
        returns an error) the action reports GROUP_PARTIAL in
        LastError but doesn't crash the worker."""
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._groups.clear()
            # Master present, one member present, one member missing.
            self.admin._players["m"] = {"id": "m", "name": "M",
                "zoneName": "Master", "ip": "10.0.0.1", "mac": "",
                "uuid": "RINCON_M", "model": "", "source": "ssdp"}
            self.admin._players["x"] = {"id": "x", "name": "X",
                "zoneName": "Slave", "ip": "10.0.0.2", "mac": "",
                "uuid": "RINCON_X", "model": "", "source": "ssdp"}
            # Members include 'ghost' which isn't in the registry —
            # api_add_group would normally block this, but the Admin
            # could be edited in-place too; defensive check needed.
            self.admin._groups["g"] = {
                "id": "g", "name": "G", "master": "m", "members": ["x", "ghost"],
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._peer_ok = lambda ip, uuid: True
        lm._soap = lambda *a, **kw: (True, "", "")
        lm._action_group_form("G")
        self.assertIn(b"GROUP_PARTIAL", fw.outputs.get("LastError", b""))

    def test_ungroup_sends_become_standalone(self):
        """Ungroup triggers BecomeCoordinatorOfStandaloneGroup on the
        player itself (not on any other player)."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.99"
        actions = []
        lm._soap = lambda s, a, e: (actions.append(a) or (True, "", ""))
        lm._action_ungroup()
        self.assertEqual(actions, ["BecomeCoordinatorOfStandaloneGroup"])

    def test_lookup_group_via_admin_returns_record(self):
        with self.admin._registry_lock:
            self.admin._players["a"] = {"id": "a", "name": "A", "zoneName": "A",
                "ip": "1.1.1.1", "mac": "", "uuid": "U_A", "model": "",
                "source": "ssdp"}
            self.admin._groups["g"] = {
                "id": "g", "name": "Test Group", "master": "a", "members": [],
            }
        rec = self.player._lookup_group_via_admin(1)
        self.assertEqual(rec["name"], "Test Group")
        rec = self.player._lookup_group_via_admin("test group")
        self.assertEqual(rec["master"], "a")
        self.assertIsNone(self.player._lookup_group_via_admin("nothing"))

    def test_play_via_queue_aborts_without_uuid(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.1"
        lm._uuid = ""
        # Stub _resolve_uuid to keep returning "" (admin absent + HTTP fails).
        lm._resolve_uuid = lambda: ""
        called = []
        lm._soap = lambda *a, **kw: called.append(a) or (True, "", "")
        lm._play_via_queue("x-rincon-cpcontainer:foo", "", 1)
        # No SOAP traffic emitted — we bailed early with PLAYLIST_NO_UUID.
        self.assertEqual(called, [])
        self.assertEqual(fw.outputs["LastError"], b"PLAYLIST_NO_UUID")

    def test_player_uses_admin_global_defaults_when_no_override(self):
        """Tunables come entirely from the Admin now. With no
        per-player override on the player record, _reload_config
        reads the project-wide defaults via get_player_tunables."""
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_player_defaults"):
                with mod._registry_lock:
                    mod._player_defaults.update({
                        "pollInterval": 25, "subTimeout": 900,
                        "httpTimeout":  7,  "callbackBase": "http://hs:8082",
                    })
                    mod._players.clear()  # no per-player record at all
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._reload_config(make_player_inputs(host="10.0.0.1"))
        self.assertEqual(lm._poll_interval_s, 25)
        self.assertEqual(lm._sub_timeout_s, 900)
        self.assertEqual(lm._http_timeout_s, 7)
        self.assertEqual(lm._callback_base, "http://hs:8082")

    def test_player_per_player_override_beats_global_default(self):
        """When the player record carries pollInterval / subTimeout /
        httpTimeout / callbackBase fields, those win over the
        project-wide defaults — same speaker tunes itself."""
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_player_defaults"):
                with mod._registry_lock:
                    mod._player_defaults.update({
                        "pollInterval": 60, "subTimeout": 1800,
                        "httpTimeout":  5,  "callbackBase": "http://global:8081",
                    })
                    mod._players.clear()
                    # The Host input matches this player's IP (10.0.0.1).
                    mod._players["lr"] = {
                        "id": "lr", "name": "Living Room",
                        "zoneName": "Living Room",
                        "ip": "10.0.0.1", "mac": "", "uuid": "RINCON_LR",
                        "model": "", "source": "ssdp",
                        "pollInterval": 30,
                        "subTimeout":   600,
                        "httpTimeout":  4,
                        "callbackBase": "http://override:9000",
                    }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._reload_config(make_player_inputs(host="10.0.0.1"))
        self.assertEqual(lm._poll_interval_s, 30)
        self.assertEqual(lm._sub_timeout_s, 600)
        self.assertEqual(lm._http_timeout_s, 4)
        self.assertEqual(lm._callback_base, "http://override:9000")

    def test_admin_tunables_include_marquee_max_length(self):
        """Project default + per-player override layering covers the
        marqueeMaxLength field same as PollInterval / SubTimeout /
        HttpTimeout / CallbackBase."""
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        # Project-wide default — must clamp to a minimum readable window.
        lm.api_set_player_defaults({"marqueeMaxLength": 20})
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._players["lr"] = {
                "id": "lr", "name": "lr", "zoneName": "Living Room",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_LR",
                "model": "", "source": "manual",
            }
        # No per-player override yet → fall through to project default.
        t = self.admin.get_player_tunables("RINCON_LR")
        self.assertEqual(t["marqueeMaxLength"], 20)
        # Per-player override beats the project default.
        lm.api_update_player("lr", {"marqueeMaxLength": 30})
        t = self.admin.get_player_tunables("RINCON_LR")
        self.assertEqual(t["marqueeMaxLength"], 30)
        # An explicit 0 switches the marquee off for this player only
        # (the UI promises "0 disables"), even with a project default.
        lm.api_update_player("lr", {"marqueeMaxLength": 0})
        t = self.admin.get_player_tunables("RINCON_LR")
        self.assertEqual(t["marqueeMaxLength"], 0)
        lm.api_update_player("lr", {"marqueeMaxLength": "0"})
        self.assertEqual(self.admin.get_player_tunables("RINCON_LR")["marqueeMaxLength"], 0)
        # An empty field clears the override → back to project default.
        lm.api_update_player("lr", {"marqueeMaxLength": ""})
        t = self.admin.get_player_tunables("RINCON_LR")
        self.assertEqual(t["marqueeMaxLength"], 20)
        # Minimum-window clamp at the API: a value below 4 is bumped
        # up so the marquee window is always readable.
        lm.api_set_player_defaults({"marqueeMaxLength": 2})
        self.assertGreaterEqual(self.admin.get_player_defaults()["marqueeMaxLength"], 4)

    def test_admin_api_update_player_stores_overrides(self):
        """api_update_player accepts the four override fields and
        stores them on the player record. Sending 0 / empty clears
        the override (back to project default)."""
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with self.admin._registry_lock:
            self.admin._players["lr"] = {
                "id": "lr", "name": "lr", "zoneName": "Living Room",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_LR",
                "model": "", "source": "manual",
            }
        lm.api_update_player("lr", {
            "pollInterval": 30, "subTimeout": 600,
            "httpTimeout":  4,  "callbackBase": "http://override:9000",
        })
        with self.admin._registry_lock:
            rec = self.admin._players["lr"]
            self.assertEqual(rec["pollInterval"], 30)
            self.assertEqual(rec["subTimeout"],   600)
            self.assertEqual(rec["httpTimeout"],  4)
            self.assertEqual(rec["callbackBase"], "http://override:9000")
        # get_player_tunables layers them on top of the project defaults.
        t = self.admin.get_player_tunables("RINCON_LR")
        self.assertEqual(t["pollInterval"], 30)
        self.assertEqual(t["callbackBase"], "http://override:9000")
        # Clear by sending 0 / empty
        lm.api_update_player("lr", {
            "pollInterval": 0, "subTimeout": 0,
            "httpTimeout":  0, "callbackBase": "",
        })
        with self.admin._registry_lock:
            rec = self.admin._players["lr"]
            self.assertNotIn("pollInterval", rec)
            self.assertNotIn("callbackBase", rec)

    def test_xml_escape_handles_uri_with_ampersand(self):
        """SetAVTransportURI URIs frequently contain & (cloud query params).
        The XML envelope embeds them in element content so they must be
        escaped to &amp; or the SOAP body is malformed."""
        escaped = self.player._xml_escape("x-sonosapi-stream:s1?sid=254&flags=8224")
        self.assertIn("&amp;", escaped)
        self.assertNotIn("&f", escaped)  # the literal & must be gone


class TestPlayerHostResolution(unittest.TestCase):
    """LBS 22000 reads the Admin registry when its Host isn't an IP."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        # Load admin first so its globals are available to the player module.
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_for_player")
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_for_admin")

    def setUp(self):
        with self.admin._registry_lock:
            self.admin._players.clear()

    def test_ip_literal_passes_through(self):
        self.assertEqual(self.player.resolve_host_spec("192.168.1.50"), "192.168.1.50")

    def test_name_resolved_via_admin_registry(self):
        with self.admin._registry_lock:
            self.admin._players["x"] = {
                "id": "x", "name": "studio", "ip": "10.0.0.99",
                "mac": "", "uuid": "", "model": "", "source": "manual",
            }
        self.assertEqual(self.player.resolve_host_spec("studio"), "10.0.0.99")

    def test_unresolvable_returns_empty(self):
        self.assertEqual(self.player.resolve_host_spec("nope"), "")

    def test_verify_host_identity_detects_mismatch(self):
        """IP-swap defense: when the IP resolved from the admin
        registry answers /xml/device_description.xml with a UDN that
        differs from the UUID this block is bound to, _tick_work must
        clear self._host and write HOST_IDENTITY_MISMATCH rather than
        proceed to control whatever different speaker took that IP."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.50"
        # No admin record present → verify compares against the spec.
        lm._fetch_device_xml = lambda *a: (
            "<root><device><UDN>uuid:RINCON_BBBB</UDN></device></root>"
        )
        self.assertFalse(lm._verify_host_identity())

    def test_verify_host_identity_confirms_match(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.50"
        lm._fetch_device_xml = lambda *a: (
            "<root><device><UDN>uuid:RINCON_AAAA</UDN></device></root>"
        )
        self.assertTrue(lm._verify_host_identity())

    def test_verify_host_identity_trusts_when_nothing_to_compare(self):
        """If no stable identity is known (admin has no record for
        this spec, no cached UUID, spec isn't a RINCON_* literal),
        the check must return True — otherwise a plain hand-added
        name-based config would be falsely rejected every tick."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "kitchen"
        lm._host = "10.0.0.50"
        lm._fetch_device_xml = lambda *a: (
            "<root><device><UDN>uuid:RINCON_BBBB</UDN></device></root>"
        )
        self.assertTrue(lm._verify_host_identity())

    def test_verify_host_identity_tolerates_network_failure(self):
        """A transient XML fetch failure must NOT fire a false
        mismatch — the speaker could just be briefly unreachable."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.50"
        lm._fetch_device_xml = lambda *a: ""
        # None = "couldn't check": not a mismatch, but not a pass either.
        self.assertIsNone(lm._verify_host_identity())
        # The command still goes out, but the IP stays unverified so the
        # next call checks again once the speaker answers.
        self.assertTrue(lm._gate_host("10.0.0.50"))
        self.assertEqual(lm._last_verified_host, "")

    def test_command_soap_blocked_on_identity_mismatch(self):
        """A KNX command right after a DHCP swap (on_calc re-resolved
        self._host to an IP now owned by another speaker) must not
        reach that speaker — the gate lives in _soap, not just the tick."""
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.50"
        lm._fetch_device_xml = lambda *a: (
            "<root><device><UDN>uuid:RINCON_BBBB</UDN></device></root>"
        )
        posted = []
        orig_http = self.player._http
        self.player._http = lambda *a, **kw: posted.append(a) or None
        try:
            ok, _body, err = lm._soap("AVTransport", "Play", self.player.ENV_PLAY)
        finally:
            self.player._http = orig_http
        self.assertFalse(ok)
        self.assertEqual(err, "HOST_IDENTITY_MISMATCH")
        self.assertEqual(posted, [])
        self.assertEqual(lm._host, "")

    def test_notify_listener_watchdog_rebinds_dead_thread(self):
        """Long-term stability: BaseHTTPServer.serve_forever can
        silently exit on an unhandled exception. The NOTIFY listener
        is CLASS-LEVEL (shared across all Player instances), so a
        single crash would blind every speaker in the project to
        events until the HomeServer restarts. The watchdog must
        detect the dead thread and rebind on the same port so active
        Sonos subscriptions keep delivering."""
        # Start with a fresh, clean listener module state.
        self.player._listener_lock.acquire()
        try:
            self.player._listener_started = False
            self.player._listener_server = None
            self.player._listener_thread = None
            self.player._listener_port = None
            self.player._listener_rebinds = 0
            self.player._listener_last_crash = ""
        finally:
            self.player._listener_lock.release()
        # First start: binds a live server.
        port = self.player._ensure_listener_started(0)
        self.assertIsNotNone(port)
        self.assertTrue(self.player._listener_started)
        live_thread = self.player._listener_thread
        self.assertIsNotNone(live_thread)
        self.assertTrue(live_thread.is_alive())
        first_server = self.player._listener_server
        # Kill the thread by shutting down the server from the outside,
        # as if serve_forever had thrown.
        first_server.shutdown()
        first_server.server_close()
        live_thread.join(timeout=2.0)
        self.assertFalse(live_thread.is_alive())
        # Watchdog call rebinds.
        rebound = self.player._ensure_listener_alive(0)
        self.assertIsNotNone(rebound)
        self.assertEqual(self.player._listener_rebinds, 1)
        new_thread = self.player._listener_thread
        self.assertIsNotNone(new_thread)
        self.assertIsNot(new_thread, live_thread)
        self.assertTrue(new_thread.is_alive())
        # Clean up the rebound server so later tests don't inherit it.
        try:
            self.player._listener_server.shutdown()
            self.player._listener_server.server_close()
        except Exception:
            pass

    def test_notify_listener_watchdog_leaves_live_thread_alone(self):
        """Steady-state cost: when the listener is up, repeated
        watchdog calls must NOT rebind — otherwise every player's
        tick would stomp on the live server. Idempotence is the
        point."""
        self.player._listener_lock.acquire()
        try:
            self.player._listener_started = False
            self.player._listener_server = None
            self.player._listener_thread = None
            self.player._listener_port = None
            self.player._listener_rebinds = 0
        finally:
            self.player._listener_lock.release()
        self.player._ensure_listener_started(0)
        thread_before = self.player._listener_thread
        server_before = self.player._listener_server
        # Three ticks' worth of watchdog calls — must not disturb the
        # live server.
        for _ in range(3):
            self.player._ensure_listener_alive(0)
        self.assertIs(self.player._listener_thread, thread_before)
        self.assertIs(self.player._listener_server, server_before)
        self.assertEqual(self.player._listener_rebinds, 0)
        try:
            self.player._listener_server.shutdown()
            self.player._listener_server.server_close()
        except Exception:
            pass

    def test_verify_host_identity_prefers_admin_record_uuid(self):
        """When admin has a UUID for this spec (e.g. spec is a MAC or
        name), verification compares against the admin record's UUID,
        not against the spec string itself."""
        with self.admin._registry_lock:
            self.admin._players["x"] = {
                "id": "x", "name": "kitchen", "zoneName": "Kitchen",
                "ip": "10.0.0.50", "mac": "", "uuid": "RINCON_AAAA",
                "model": "", "source": "ssdp",
            }
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "kitchen"
        lm._host = "10.0.0.50"
        lm._fetch_device_xml = lambda *a: (
            "<root><device><UDN>uuid:RINCON_WRONG</UDN></device></root>"
        )
        self.assertFalse(lm._verify_host_identity())


# ---------------------------------------------------------------------------
# LBS 22002 — Sonos Sound Enhancement (optional companion to LBS 22000).
# ---------------------------------------------------------------------------


def make_sound_inputs(host="10.0.0.1", **overrides):
    base = {
        "Host":           StubSlot(host),
        "SetBass":        StubSlot(0),
        "SetTreble":      StubSlot(0),
        "SetLoudness":    StubSlot(0),
        "SetNightMode":   StubSlot(0),
        "SetDialogMode":  StubSlot(0),
        "SetCrossfade":   StubSlot(0),
        "SetSleepTimer":      StubSlot(0),
        "SetTVMode":          StubSlot(0),
        "SetLED":             StubSlot(0),
        "SetGroupVolume":     StubSlot(0),
        "SetSurroundEnable":  StubSlot(0),
        "SetSurroundLevel":   StubSlot(0),
        "SetSubEnable":       StubSlot(0),
        "SetSubGain":         StubSlot(0),
        "SetTrueplay":        StubSlot(0),
    }
    base.update({k: (v if isinstance(v, StubSlot) else StubSlot(v))
                 for k, v in overrides.items()})
    return StubSlots(base)


class TestSonosSoundHelpers(unittest.TestCase):
    """Pure helpers — no framework needed."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(SOUND_PY, "sonos_sound_22002_helpers")

    def test_minutes_to_duration_formats_hh_mm_ss(self):
        m = self.mod.minutes_to_duration
        self.assertEqual(m(0),   "")     # 0 cancels the timer
        self.assertEqual(m(-5),  "")     # negative also cancels
        self.assertEqual(m(1),   "00:01:00")
        self.assertEqual(m(59),  "00:59:00")
        self.assertEqual(m(60),  "01:00:00")
        self.assertEqual(m(125), "02:05:00")
        # Sonos accepts at most 23:59:59; longer requests are clamped.
        self.assertEqual(m(1440),  "23:59:00")
        self.assertEqual(m(99999), "23:59:00")
        # Garbage in → empty out, doesn't raise
        self.assertEqual(m("abc"), "")
        self.assertEqual(m(None),  "")

    def test_duration_to_seconds_parses_sonos_format(self):
        d = self.mod.duration_to_seconds
        self.assertEqual(d(""),         0)
        self.assertEqual(d(None),       0)
        self.assertEqual(d("0:00:00"),  0)
        self.assertEqual(d("0:01:30"),  90)
        self.assertEqual(d("2:00:00"),  7200)
        self.assertEqual(d("garbage"),  0)
        self.assertEqual(d("1:2:3:4"),  0)

    def test_clamp_constrains_range(self):
        c = self.mod.clamp
        self.assertEqual(c(0,  -10, 10), 0)
        self.assertEqual(c(15, -10, 10), 10)
        self.assertEqual(c(-15,-10, 10), -10)
        self.assertEqual(c("abc", -10, 10), 0)


class TestSonosSoundLogicModule(unittest.TestCase):
    """LogicModule IO contract + action dispatch with a stubbed SOAP layer."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.mod = load_module(SOUND_PY, "sonos_sound_22002_lm")

    def _make(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        lm._http_timeout_s = 5
        # Run actions inline so each on_calc test is deterministic.
        lm._run_threaded = lambda fn: fn()
        lm._run_serial = lambda key, fn: fn()
        return fw, lm

    def test_sound_value_back_while_pending_is_sent(self):
        """Bass 0 -> 5 -> 0 quickly: the 5 is still queued, so the 0
        must be sent too (it equals only the last CONFIRMED value)."""
        fw, lm = self._make()
        lm._last_bass = 0
        queued = []
        lm._run_serial = lambda key, fn: queued.append((key, fn))
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetBass=StubSlot(5, changed=True)))
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetBass=StubSlot(0, changed=True)))
        self.assertEqual([k for k, _ in queued], ["SetBass", "SetBass"])
        # Echo of the requested value is still suppressed.
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetBass=StubSlot(0, changed=True)))
        self.assertEqual(len(queued), 2)
        # While pending, a poll that read the old speaker value does not
        # flip the output; after the command finished it does.
        lm._soap = lambda *a: (True, "", "")
        queued[1][1]()                       # the 0 runs and completes
        self.assertNotIn("SetBass", lm._pending)
        lm._poll_mark("SetBass", lm._mark_bass, 3)
        self.assertEqual(fw.outputs["Bass"], 3.0)
        lm._pending["SetBass"] = 7
        lm._poll_mark("SetBass", lm._mark_bass, 4)
        self.assertEqual(fw.outputs["Bass"], 3.0)

    def test_sound_shared_group_address_does_not_loop(self):
        fw, lm = self._make()
        lm._last_bass = 0
        queue, echoes, soap = [], [], []
        lm._run_serial = lambda key, fn: queue.append(fn)
        lm._soap = lambda s_, a, e: (soap.append(e) or (True, "", ""))
        orig = fw.set_output

        def bus(k, v):
            orig(k, v)
            if k == "Bass":
                echoes.append(int(v))
        fw.set_output = bus
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetBass=StubSlot(5, changed=True)))
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetBass=StubSlot(0, changed=True)))
        for _ in range(20):
            if not queue and not echoes:
                break
            if queue:
                queue.pop(0)()
            while echoes:
                lm.on_calc(make_sound_inputs(host="10.0.0.5",
                                             SetBass=StubSlot(echoes.pop(0), changed=True)))
        self.assertEqual(len(soap), 2)
        self.assertEqual(lm._pending, {})
        self.assertEqual(lm._last_bass, 0)

    def test_sound_refused_command_restores_output(self):
        fw, lm = self._make()
        lm._mark_night(0)
        queue = []
        lm._run_serial = lambda key, fn: queue.append(fn)
        lm._soap = lambda *a: (False, "", "402")
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetNightMode=StubSlot(1, changed=True)))
        fw.outputs["NightMode"] = 1             # the bus shows the request
        queue.pop(0)()
        self.assertEqual(lm._pending, {})
        self.assertEqual(fw.outputs["NightMode"], 0)

    def test_sound_switch_off_while_on_is_pending(self):
        fw, lm = self._make()
        lm._last_loudness = 0
        queued = []
        lm._run_serial = lambda key, fn: queued.append(key)
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetLoudness=StubSlot(1, changed=True)))
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetLoudness=StubSlot(0, changed=True)))
        self.assertEqual(queued, ["SetLoudness", "SetLoudness"])

    def test_sound_host_change_forgets_old_speaker(self):
        fw, lm = self._make()
        lm.on_calc(make_sound_inputs(host="10.0.0.5"))
        lm._uuid = "RINCON_OLD"
        lm._last_verified_host = "10.0.0.5"
        lm._last_bass = 4
        lm._last_sleep_remaining = 120
        lm.on_calc(make_sound_inputs(host="10.0.0.6"))
        self.assertEqual(lm._uuid, "")
        self.assertEqual(lm._last_verified_host, "")
        self.assertIsNone(lm._last_bass)
        self.assertEqual(lm._last_sleep_remaining, -1)
        self.assertEqual(fw.timers.get("Tick"), 1)

    def test_sound_battery_charging_on_charging_ring(self):
        fw, lm = self._make()

        class _Resp:
            status_code = 200
            text = ('<Data name="Level">80</Data>'
                    '<Data name="PowerSource">SONOS_CHARGING_RING</Data>')
        orig = self.mod._http
        self.mod._http = lambda *a, **k: _Resp()
        try:
            self.assertEqual(lm._fetch_battery_status(), (80, True))
            _Resp.text = _Resp.text.replace("SONOS_CHARGING_RING", "BATTERY")
            self.assertEqual(lm._fetch_battery_status(), (80, False))
        finally:
            self.mod._http = orig

    def test_sound_seteq_error_is_not_always_unsupported(self):
        fw, lm = self._make()
        lm._soap = lambda *a: (False, "", "UNREACHABLE")
        lm._action_set_eq("NightMode", 1, "NIGHTMODE_UNSUPPORTED")
        self.assertEqual(fw.outputs["LastError"], b"UNREACHABLE")
        lm._soap = lambda *a: (False, "", "402")
        lm._action_set_eq("NightMode", 1, "NIGHTMODE_UNSUPPORTED")
        self.assertEqual(fw.outputs["LastError"], b"NIGHTMODE_UNSUPPORTED")

    def test_sound_tv_mode_uuid_from_device_description(self):
        fw, lm = self._make()
        lm._host_spec = "10.0.0.5"
        lm._fetch_udn = lambda host: "RINCON_TV01400"
        calls = []
        lm._soap = lambda s, a, e: (calls.append((a, e)) or (True, "", ""))
        lm._action_switch_tv_mode()
        self.assertIn("x-sonos-htastream:RINCON_TV01400:spdif", calls[0][1])

    def test_sound_offline_when_host_unresolvable(self):
        fw, lm = self._make()
        lm._mark_online(True)
        lm._host_spec = ""
        lm._host = ""
        lm._tick_work()
        self.assertEqual(fw.outputs["Online"], 0)

    def test_sound_unreachable_tick_stops_after_first_call(self):
        fw, lm = self._make()
        lm._mark_online(True)
        calls = []
        lm._soap = lambda s, a, e: (calls.append(a) or (False, "", "UNREACHABLE"))
        lm._fetch_battery_status = lambda: (_ for _ in ()).throw(AssertionError("polled"))
        lm._last_verified_host = "10.0.0.5"
        lm._tick_work()
        self.assertEqual(calls, ["GetBass"])
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertEqual(lm._last_verified_host, "")

    def test_sound_timer_refreshes_tunables(self):
        fw, lm = self._make()
        lm._host_spec = "10.0.0.5"
        lm._run_threaded = lambda fn: None
        orig = self.mod._admin_player_tunables
        self.mod._admin_player_tunables = lambda spec: {"pollInterval": 30}
        try:
            lm.on_timer(StubSlots({"Tick": StubSlot(1, changed=True)}))
        finally:
            self.mod._admin_player_tunables = orig
        self.assertEqual(fw.timers["Tick"], 30)

    def test_sound_soap_blocked_on_identity_mismatch(self):
        """After a DHCP swap the IP may belong to another speaker; the
        Sound block must not change bass/night mode in the wrong room."""
        fw, lm = self._make()
        lm._uuid = "RINCON_AA"
        posted = []

        class _Resp:
            text = "<root><UDN>uuid:RINCON_BB</UDN></root>"
            status_code = 200
        orig = self.mod._http
        self.mod._http = lambda m, *a, **k: _Resp() if m == "GET" else (posted.append(a) or _Resp())
        try:
            ok, _b, err = lm._soap("RenderingControl", "SetBass", "<x/>")
        finally:
            self.mod._http = orig
        self.assertFalse(ok)
        self.assertEqual(err, "HOST_IDENTITY_MISMATCH")
        self.assertEqual(posted, [])
        self.assertEqual(lm._host, "")

    def test_sound_soap_verifies_once_then_caches(self):
        fw, lm = self._make()
        lm._uuid = "RINCON_AA"
        gets = []

        class _Resp:
            text = "<root><UDN>uuid:RINCON_AA</UDN></root>"
            status_code = 200
        orig = self.mod._http
        self.mod._http = lambda m, *a, **k: (gets.append(a) or _Resp()) if m == "GET" else _Resp()
        try:
            self.assertTrue(lm._soap("RenderingControl", "SetBass", "<x/>")[0])
            self.assertTrue(lm._soap("RenderingControl", "SetBass", "<x/>")[0])
        finally:
            self.mod._http = orig
        self.assertEqual(len(gets), 1)
        self.assertEqual(lm._last_verified_host, "10.0.0.5")

    def test_set_bass_clamps_and_dispatches(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5", SetBass=15)
        ins["SetBass"] = StubSlot(15, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls[0][1], "SetBass")
        self.assertIn("<DesiredBass>10</DesiredBass>", calls[0][2])
        self.assertEqual(fw.outputs["Bass"], 10.0)

    def test_set_treble_clamps_negative(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetTreble"] = StubSlot(-99, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls[0][1], "SetTreble")
        self.assertIn("<DesiredTreble>-10</DesiredTreble>", calls[0][2])
        self.assertEqual(fw.outputs["Treble"], -10.0)

    def test_set_loudness_dispatches(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetLoudness"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls[0][1], "SetLoudness")
        self.assertIn("<DesiredLoudness>1</DesiredLoudness>", calls[0][2])
        self.assertEqual(fw.outputs["Loudness"], 1)

    def test_set_nightmode_unsupported_writes_tagged_error(self):
        """Non-soundbar players reject SetEQ NightMode with a SOAP
        fault. The module must surface that as NIGHTMODE_UNSUPPORTED
        — clearer than a generic 'EQ failed' — so the integrator can
        diagnose the wiring."""
        fw, lm = self._make()
        # Stub SOAP to fail.
        lm._soap = lambda s, a, e: (False, "<errorCode>800</errorCode>", "800")
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetNightMode"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(fw.outputs["LastError"], b"NIGHTMODE_UNSUPPORTED")
        # NightMode output stays at init (no _mark_night call).
        self.assertNotIn("NightMode", fw.outputs)

    def test_set_dialogmode_success_marks_output(self):
        fw, lm = self._make()
        lm._soap = lambda s, a, e: (True, "", "")
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetDialogMode"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(fw.outputs["DialogMode"], 1)

    def test_set_crossfade_dispatches(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append(a) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetCrossfade"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        # Group membership is read first (crossfade belongs to the group).
        self.assertEqual(calls, ["GetMediaInfo", "SetCrossfadeMode"])
        self.assertEqual(fw.outputs["Crossfade"], 1)

    def test_set_sleep_timer_sends_hh_mm_ss(self):
        """SetSleepTimer minute value gets formatted as HH:MM:SS per
        Sonos's ConfigureSleepTimer contract. 0 cancels — sent as the
        empty NewSleepTimerDuration string."""
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSleepTimer"] = StubSlot(90, changed=True)
        lm.on_calc(ins)
        calls[:] = [c for c in calls if c[0] != "GetMediaInfo"]
        self.assertEqual(calls[0][0], "ConfigureSleepTimer")
        self.assertIn("<NewSleepTimerDuration>01:30:00</NewSleepTimerDuration>",
                      calls[0][1])
        # Cancellation
        calls.clear()
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSleepTimer"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        calls[:] = [c for c in calls if c[0] != "GetMediaInfo"]
        self.assertEqual(calls[0][0], "ConfigureSleepTimer")
        self.assertIn("<NewSleepTimerDuration></NewSleepTimerDuration>",
                      calls[0][1])

    def test_tick_polls_all_seven_and_sets_online(self):
        """A single Tick should poll every parameter and flip Online
        when at least one SOAP returned 200."""
        fw, lm = self._make()
        polls = []
        def fake_soap(service, action, envelope):
            polls.append(action)
            # Return believable payloads for each GET so the parsers
            # produce the expected outputs.
            if action == "GetBass":     return (True, "<CurrentBass>3</CurrentBass>", "")
            if action == "GetTreble":   return (True, "<CurrentTreble>-2</CurrentTreble>", "")
            if action == "GetLoudness": return (True, "<CurrentLoudness>1</CurrentLoudness>", "")
            if action == "GetEQ":
                # NightMode + DialogLevel — same response shape.
                return (True, "<CurrentValue>1</CurrentValue>", "")
            if action == "GetCrossfadeMode":
                return (True, "<CrossfadeMode>0</CrossfadeMode>", "")
            if action == "GetRemainingSleepTimerDuration":
                return (True, "<RemainingSleepTimerDuration>0:15:00</RemainingSleepTimerDuration>", "")
            return (True, "", "")
        lm._soap = fake_soap
        lm._tick_work()
        # All 7 GETs issued
        for needed in ("GetBass", "GetTreble", "GetLoudness", "GetEQ",
                       "GetCrossfadeMode", "GetRemainingSleepTimerDuration"):
            self.assertIn(needed, polls, needed)
        # Outputs reflect the parsed values
        self.assertEqual(fw.outputs["Bass"],         3.0)
        self.assertEqual(fw.outputs["Treble"],      -2.0)
        self.assertEqual(fw.outputs["Loudness"],     1)
        self.assertEqual(fw.outputs["NightMode"],    1)
        self.assertEqual(fw.outputs["DialogMode"],   1)
        self.assertEqual(fw.outputs["Crossfade"],    0)
        self.assertEqual(fw.outputs["SleepTimerRemaining"], 900.0)
        self.assertEqual(fw.outputs["Online"],       1)

    def test_group_member_sends_group_settings_to_coordinator(self):
        fw, lm = self._make()
        calls = []

        def soap(service, action, envelope, host=None):
            calls.append((action, host))
            if action == "GetMediaInfo":
                return (True, "<CurrentURI>x-rincon:RINCON_M01400</CurrentURI>", "")
            if action == "GetCrossfadeMode":
                return (True, "<CrossfadeMode>1</CrossfadeMode>", "")
            return (True, "", "")
        lm._soap = soap
        orig = self.mod._admin_player_record
        self.mod._admin_player_record = lambda spec: (
            {"ip": "10.0.0.9", "uuid": "RINCON_M01400"} if spec == "RINCON_M01400" else None)
        udn = {"10.0.0.9": "RINCON_M01400"}
        lm._fetch_udn = lambda ip: udn.get(ip, "")
        try:
            lm._tick_work()
            self.assertEqual(lm._group_master, "RINCON_M01400")
            self.assertIn(("GetCrossfadeMode", "10.0.0.9"), calls)
            self.assertIn(("GetRemainingSleepTimerDuration", "10.0.0.9"), calls)
            # A member's own group volume calls would only fault.
            self.assertNotIn("GetGroupVolume", [a for a, _h in calls])
            self.assertEqual(fw.outputs["Crossfade"], 1)
            calls.clear()
            lm._action_set_sleep_timer(30)
            self.assertEqual(calls, [("GetMediaInfo", None), ("ConfigureSleepTimer", "10.0.0.9")])
            # Registry address now belongs to another speaker: own host.
            udn["10.0.0.9"] = "RINCON_OTHER"
            lm._peer_cache.clear()
            calls.clear()
            lm._action_set_crossfade(1)
            self.assertEqual(calls, [("GetMediaInfo", None), ("SetCrossfadeMode", None)])
        finally:
            self.mod._admin_player_record = orig

    def test_group_volume_snapshot_follows_live_room_volume(self):
        fw, lm = self._make()
        vol = {"v": "0"}
        calls = []

        def soap(service, action, envelope, host=None):
            calls.append(action)
            if action == "GetVolume":
                return (True, "<CurrentVolume>%s</CurrentVolume>" % vol["v"], "")
            return (True, "<CurrentVolume>0</CurrentVolume>", "")
        lm._soap = soap
        # Rooms at 0 (e.g. "good night"): keep the old snapshot.
        lm._action_set_group_volume(30)
        self.assertEqual(calls, ["GetVolume", "SetGroupVolume"])
        # Raised in the Sonos app since: the poll snapshots again, even
        # though the last GroupVolume output was 0.
        lm._last_group_volume = 0
        vol["v"] = "25"
        calls.clear()
        lm._tick_work()
        i = calls.index("SnapshotGroupVolume")
        self.assertEqual(calls[i - 1], "GetVolume")
        self.assertEqual(calls[i + 1], "GetGroupVolume")

    def test_host_change_drops_queued_commands(self):
        fw = StubFramework()
        lm = self.mod.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        gate = threading.Event()
        lm._serial.submit(lambda: gate.wait(5))
        time.sleep(0.05)
        lm._serial.submit(lambda: None, "SetBass")
        lm._serial.submit(lambda: None, "SetTreble")
        self.assertEqual(lm._serial.pending(), 2)
        lm._host_spec = "10.0.0.5"
        lm._group_master = "RINCON_X"
        lm._forget_speaker()
        self.assertEqual(lm._serial.pending(), 0)
        self.assertEqual(lm._group_master, "")
        gate.set()

    def test_set_led_dispatches_on_off_strings(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetLED"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls[0][0], "DeviceProperties")
        self.assertEqual(calls[0][1], "SetLEDState")
        self.assertIn("<DesiredLEDState>On</DesiredLEDState>", calls[0][2])
        self.assertEqual(fw.outputs["LED"], 1)
        # 0 → Off
        calls.clear()
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetLED"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertIn("<DesiredLEDState>Off</DesiredLEDState>", calls[0][2])

    def test_set_group_volume_clamps_and_dispatches(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetGroupVolume"] = StubSlot(150, changed=True)  # over-range
        lm.on_calc(ins)
        # Fresh snapshot first, so SetGroupVolume scales today's room
        # ratios rather than those of an old snapshot.
        self.assertEqual([c[1] for c in calls],
                         ["GetVolume", "SnapshotGroupVolume", "SetGroupVolume"])
        self.assertEqual(calls[2][0], "GroupRenderingControl")
        self.assertIn("<DesiredVolume>100</DesiredVolume>", calls[2][2])
        self.assertEqual(fw.outputs["GroupVolume"], 100.0)

    def test_set_group_volume_non_coordinator_writes_tagged_error(self):
        """Sonos returns UPnP error 701 when SetGroupVolume is called
        on a non-coordinator. The module must surface this as
        GROUP_NOT_COORDINATOR so the integrator can wire the input
        to the right Player block."""
        fw, lm = self._make()
        lm._soap = lambda s, a, e: (False, "<errorCode>701</errorCode>", "701")
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetGroupVolume"] = StubSlot(40, changed=True)
        lm.on_calc(ins)
        self.assertEqual(fw.outputs["LastError"], b"GROUP_NOT_COORDINATOR")

    def test_set_surround_and_sub_eq_dispatches(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append(e) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSurroundEnable"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertIn("<EQType>SurroundEnable</EQType>", calls[0])
        self.assertEqual(fw.outputs["SurroundEnable"], 1)
        # Level clamps to -15..15
        calls.clear()
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSurroundLevel"] = StubSlot(99, changed=True)
        lm.on_calc(ins)
        self.assertIn("<EQType>SurroundLevel</EQType>", calls[0])
        self.assertIn("<DesiredValue>15</DesiredValue>", calls[0])
        self.assertEqual(fw.outputs["SurroundLevel"], 15.0)
        # SubGain clamps negative
        calls.clear()
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSubGain"] = StubSlot(-99, changed=True)
        lm.on_calc(ins)
        self.assertIn("<EQType>SubGain</EQType>", calls[0])
        self.assertIn("<DesiredValue>-15</DesiredValue>", calls[0])
        self.assertEqual(fw.outputs["SubGain"], -15.0)

    def test_set_surround_unsupported_writes_tagged_error(self):
        fw, lm = self._make()
        lm._soap = lambda s, a, e: (False, "<errorCode>800</errorCode>", "800")
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetSurroundEnable"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(fw.outputs["LastError"], b"SURROUND_UNSUPPORTED")

    def test_set_trueplay_dispatches_and_marks(self):
        fw, lm = self._make()
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetTrueplay"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls[0][1], "SetRoomCalibrationStatus")
        self.assertIn("<RoomCalibrationEnabled>1</RoomCalibrationEnabled>", calls[0][2])
        self.assertEqual(fw.outputs["Trueplay"], 1)

    def test_switch_tv_mode_uses_player_uuid(self):
        """TV mode URI carries the soundbar's RINCON UUID. The action
        must look this up via the Admin player registry; without a UUID
        we surface TV_NO_UUID rather than emitting an invalid URI."""
        # Seed an Admin player with a known UUID across every loaded
        # admin module (multiple are kept around in sys.modules from
        # earlier test classes).
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_players"):
                with mod._registry_lock:
                    mod._players.clear()
                    mod._players["beam"] = {
                        "id": "beam", "name": "Beam", "zoneName": "Living Room",
                        "ip": "10.0.0.5", "mac": "", "uuid": "RINCON_BEAMUUID",
                        "model": "Beam", "source": "ssdp",
                    }
        fw, lm = self._make()
        lm._host_spec = "RINCON_BEAMUUID"
        calls = []
        lm._soap = lambda s, a, e: (calls.append((s, a, e)) or (True, "", ""))
        ins = make_sound_inputs(host="RINCON_BEAMUUID")
        # Re-create with the UUID host since make_sound_inputs takes a
        # different signature than the default fixture.
        ins["SetTVMode"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        actions = [a for (_s, a, _e) in calls]
        # Expect SetAVTransportURI + Play.
        self.assertIn("SetAVTransportURI", actions)
        self.assertIn("Play", actions)
        # The URI must be the soundbar's UUID stream.
        seturi = [e for (_s, a, e) in calls if a == "SetAVTransportURI"][0]
        self.assertIn("x-sonos-htastream:RINCON_BEAMUUID:spdif", seturi)
        self.assertEqual(fw.outputs["TVMode"], 1)

    def test_switch_tv_mode_without_uuid_writes_error(self):
        # No Admin player records → UUID lookup returns nothing.
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if "sonos_admin" in mod_name and hasattr(mod, "_players"):
                with mod._registry_lock:
                    mod._players.clear()
        fw, lm = self._make()
        lm._host_spec = "10.0.0.5"
        lm._uuid = ""
        calls = []
        lm._soap = lambda *a, **kw: (calls.append(a) or (True, "", ""))
        ins = make_sound_inputs(host="10.0.0.5")
        ins["SetTVMode"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(calls, [])
        self.assertEqual(fw.outputs["LastError"], b"TV_NO_UUID")

    def test_fetch_battery_status_parses_xml(self):
        """The /status/batterystatus endpoint returns XML with <Data>
        rows. Helper must extract Level (percent) and PowerSource
        (charging boolean) and return None when the endpoint 404s
        (non-portable speaker)."""
        fw, lm = self._make()
        class _R:
            def __init__(self, status, body):
                self.status_code = status
                self.text = body
        # Stub the HTTP call to return a Move-style response.
        orig = self.mod._http
        try:
            self.mod._http = lambda *a, **kw: _R(200,
                '<ZPSupportInfo><LocalBatteryStatus>'
                '<Data name="Health">GREEN</Data>'
                '<Data name="Level">73</Data>'
                '<Data name="PowerSource">CHARGING</Data>'
                '</LocalBatteryStatus></ZPSupportInfo>')
            pct, charging = lm._fetch_battery_status()
            self.assertEqual(pct, 73)
            self.assertTrue(charging)
            # PowerSource=BATTERY → not charging
            self.mod._http = lambda *a, **kw: _R(200,
                '<ZPSupportInfo><LocalBatteryStatus>'
                '<Data name="Level">42</Data>'
                '<Data name="PowerSource">BATTERY</Data>'
                '</LocalBatteryStatus></ZPSupportInfo>')
            pct, charging = lm._fetch_battery_status()
            self.assertEqual(pct, 42)
            self.assertFalse(charging)
            # 404 → (None, None) — non-portable hardware
            self.mod._http = lambda *a, **kw: _R(404, "")
            pct, charging = lm._fetch_battery_status()
            self.assertIsNone(pct)
            self.assertIsNone(charging)
        finally:
            self.mod._http = orig

    def test_no_host_writes_error_without_soap(self):
        fw, lm = self._make()
        lm._host = ""
        calls = []
        lm._soap = lambda *a, **kw: (calls.append(a) or (True, "", ""))
        ins = make_sound_inputs(host="")
        ins["SetBass"] = StubSlot(3, changed=True)
        lm.on_calc(ins)
        # No SOAP because no host
        self.assertEqual(calls, [])
        self.assertEqual(fw.outputs["LastError"], b"NO_HOST_CONFIGURED")



class TestScaleAndRobustness(unittest.TestCase):
    """Large sites (schools, 100+ speakers, several VLANs / households):
    bounded threads, spread polling, no spoofed events, topology-based
    address refresh."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_scale")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_scale")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_scale")

    def _player(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    # ----- Player: NOTIFY -------------------------------------------------

    def test_notify_needs_own_sid_or_speaker_address(self):
        fw, lm = self._player()
        lm._host = "10.0.0.7"
        applied = []
        lm._apply_notify_parsed = lambda parsed: applied.append(parsed)
        body = ("<e:propertyset xmlns:e=\"urn:schemas-upnp-org:event-1-0\"><e:property>"
                "<LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;"
                "&lt;TransportState val=&quot;PLAYING&quot;/&gt;"
                "&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange></e:property></e:propertyset>")
        lm._sid_av = "uuid:MINE"
        lm._dispatch_notify("av", body, "", "10.0.0.7")         # no SID
        lm._dispatch_notify("av", body, "uuid:OTHER", "10.0.0.7")
        self.assertEqual(applied, [])
        lm._dispatch_notify("av", body, " uuid:MINE ", "10.0.0.99")
        self.assertEqual(len(applied), 1)
        # SUBSCRIBE still in flight (no SID yet): only from the speaker.
        lm._sid_av = ""
        lm._dispatch_notify("av", body, "uuid:X", "10.0.0.99")
        lm._dispatch_notify("av", body, "uuid:X", "")
        self.assertEqual(len(applied), 1)
        lm._dispatch_notify("av", body, "uuid:X", "10.0.0.7")
        self.assertEqual(len(applied), 2)

    def test_notify_server_is_bounded(self):
        srv = self.player._BoundedNotifyServer
        self.assertLessEqual(srv.MAX_HANDLERS, 64)
        self.assertGreaterEqual(srv.request_queue_size, 128)
        self.assertTrue(srv.daemon_threads)
        self.assertLessEqual(self.player.NOTIFY_MAX_BODY, 256 * 1024)

    # ----- Player: bounded parallel work and peer cache -------------------

    def test_parallel_runs_at_most_sixteen_at_once(self):
        fw, lm = self._player()
        lm._http_timeout_s = 2
        lock = threading.Lock()
        state = {"now": 0, "max": 0}

        def work(i):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.02)
            with lock:
                state["now"] -= 1
            if i == 7:
                raise RuntimeError("boom")
            return i * 2
        items = list(range(150)) + [3, 3]
        res = lm._parallel(work, items, default=-1)
        self.assertLessEqual(state["max"], lm.PARALLEL_MAX)
        self.assertGreater(state["max"], 1)
        self.assertEqual(len(res), 150)
        self.assertEqual(res[7], -1)
        self.assertEqual(res[149], 298)
        self.assertEqual(lm._parallel(work, [], default=-1), {})

    def test_peer_cache_evicts_oldest_instead_of_clearing(self):
        fw, lm = self._player()
        now = time.monotonic()
        for i in range(256):
            lm._peer_cache["10.1.{}.{}".format(i // 200, i % 200)] = ("U%d" % i, now - 256 + i)
        lm._fetch_device_xml = lambda ip: "<UDN>uuid:RINCON_NEW</UDN>"
        self.assertTrue(lm._peer_ok("10.9.9.9", "RINCON_NEW"))
        self.assertEqual(len(lm._peer_cache), 256)
        self.assertNotIn("10.1.0.0", lm._peer_cache)     # the oldest
        self.assertIn("10.1.0.1", lm._peer_cache)
        self.assertIn("10.9.9.9", lm._peer_cache)

    # ----- Player: timers ---------------------------------------------------

    def test_first_tick_is_spread_and_marquee_only_when_needed(self):
        ticks = set()
        for _ in range(40):
            fw, lm = self._player()
            lm.on_init(make_player_inputs(host="10.0.0.1"), {})
            self.assertTrue(5 <= fw.timers["Tick"] <= 65, fw.timers["Tick"])
            ticks.add(fw.timers["Tick"])
            self.assertNotIn("Marquee", fw.timers)
        self.assertGreater(len(ticks), 1)
        lm._max_text_length = 10
        lm._publish_text("Title", "short")
        self.assertNotIn("Marquee", fw.timers)
        lm._publish_text("Title", "a title that is far too long")
        self.assertEqual(fw.timers.get("Marquee"), 1)
        # The timer runs, re-arms while the text still scrolls ...
        fw.timers.clear()
        lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(1, changed=True)}))
        self.assertEqual(fw.timers.get("Marquee"), 1)
        # ... and stops once nothing is too long any more.
        lm._publish_text("Title", "short")
        fw.timers.clear()
        lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(1, changed=True)}))
        self.assertNotIn("Marquee", fw.timers)
        # Not armed twice while already pending.
        lm._publish_text("Title", "a title that is far too long")
        fw.timers.clear()
        lm._publish_text("Title", "another title that is far too long")
        self.assertNotIn("Marquee", fw.timers)

    # ----- Player: review fixes ---------------------------------------------

    def test_player_queue_uuid_follows_admin_record(self):
        """Speaker replaced under the same name: playlist presets must
        use the new UUID, not one cached since startup."""
        fw, lm = self._player()
        lm._host_spec, lm._host, lm._uuid = "Aula", "10.0.0.7", "RINCON_OLD"
        orig = self.player._admin_player_record
        self.player._admin_player_record = lambda spec: {"uuid": "RINCON_NEW", "ip": "10.0.0.7"}
        try:
            self.assertEqual(lm._resolve_uuid(), "RINCON_NEW")
        finally:
            self.player._admin_player_record = orig

    def test_player_setvolume_from_dpt5_is_rounded(self):
        fw, lm = self._player()
        lm.on_calc(make_player_inputs(host="10.0.0.1"))
        lm._last_volume = 33
        sent = []
        lm._run_wanted = lambda key, value, fn: sent.append((key, value))
        # 33 % went out as byte 84, comes back as 32.94: an echo.
        lm.on_calc(make_player_inputs(host="10.0.0.1", SetVolume=StubSlot(84 * 100 / 255, changed=True)))
        self.assertEqual(sent, [])
        lm.on_calc(make_player_inputs(host="10.0.0.1", SetVolume=StubSlot(29.8, changed=True)))
        self.assertEqual(sent, [("volume", 30)])

    def test_player_callback_uses_route_to_the_resolved_speaker(self):
        fw, lm = self._player()
        lm._host_spec, lm._host = "Aula", ""
        lm._callback_auto = True
        lm._notify_port = 8081
        asked = []
        mod = self.player
        orig = (mod.resolve_host_spec, mod._get_local_lan_ip, mod._ensure_listener_alive)
        mod.resolve_host_spec = lambda spec: "10.20.0.7"
        mod._get_local_lan_ip = lambda host: asked.append(host) or "10.20.0.2"
        mod._ensure_listener_alive = lambda *a, **k: None
        lm._check_host = lambda host: False
        try:
            lm._tick_work()
        finally:
            mod.resolve_host_spec, mod._get_local_lan_ip, mod._ensure_listener_alive = orig
        self.assertEqual(asked, ["10.20.0.7"])
        self.assertEqual(lm._callback_base, "http://10.20.0.2:8081")

    def test_player_peer_checks_side_by_side_keep_the_cache_sane(self):
        fw, lm = self._player()
        lm._http_timeout_s = 2
        lm._fetch_device_xml = lambda ip: "<UDN>uuid:U%s</UDN>" % ip.split(".")[-1]
        pairs = [("10.3.%d.%d" % (i // 200, i % 200), "U%d" % (i % 200)) for i in range(400)]
        ok = lm._verify_peers(pairs)
        self.assertEqual(len(ok), 400)
        self.assertLessEqual(len(lm._peer_cache), 256)

    def test_player_debug_shows_which_way_a_sound_went(self):
        fw, lm = self._player()
        lm._host = "10.0.0.5"
        orig = self.player._admin_sound_record
        self.player._admin_sound_record = lambda spec, host: {"url": "http://hs/s.wav", "name": "Bel"}
        lm._soap = lambda svc, action, env, **kw: (True, "", "")
        try:
            lm._action_play_sound(1)
        finally:
            self.player._admin_sound_record = orig
        self.assertEqual(fw._debug.fields.get("Sound path"), "AudioClip")

    def test_player_ignores_its_own_isplaying_echo_on_playpause(self):
        """IsPlaying and PlayPause on one KNX GA: the block's own
        IsPlaying telegram comes back on PlayPause. Within 2 s and with
        the same value it is an echo and must not fire Pause/Play
        (that toggled a speaker another user had just started); a real
        press later on, or with the other value, still goes through."""
        fw, lm = self._player()
        actions = []
        lm._action_play = lambda: actions.append("play")
        lm._action_pause = lambda: actions.append("pause")
        lm._run_control_threaded = lambda fn, key=None: fn()
        lm._host = "10.0.0.1"
        lm.on_calc(make_player_inputs(host="10.0.0.1"))
        lm._set_out("IsPlaying", 0)             # speaker paused elsewhere
        ins = make_player_inputs(host="10.0.0.1")
        ins["PlayPause"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, [])           # the echo is ignored
        ins = make_player_inputs(host="10.0.0.1")
        ins["PlayPause"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["play"])     # the other value is a press
        actions.clear()
        lm._set_out("IsPlaying", 1)
        lm._is_playing_sent[:] = [(v, t - 3.0) for v, t in lm._is_playing_sent]
        ins = make_player_inputs(host="10.0.0.1")   # 3 s later: a real press
        ins["PlayPause"] = StubSlot(1, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["play"])
        # Track change: 1 -> 0 -> 1 sent before either echo is back. Both
        # echoes are recognised in order; neither pauses the player.
        actions.clear()
        lm._is_playing_sent[:] = []
        lm._set_out("IsPlaying", 0)
        lm._set_out("IsPlaying", 1)
        for v in (0, 1):
            ins = make_player_inputs(host="10.0.0.1")
            ins["PlayPause"] = StubSlot(v, changed=True)
            lm.on_calc(ins)
        self.assertEqual(actions, [])
        # Echoes consumed: the next press is real.
        ins = make_player_inputs(host="10.0.0.1")
        ins["PlayPause"] = StubSlot(0, changed=True)
        lm.on_calc(ins)
        self.assertEqual(actions, ["pause"])

    def test_admin_counters_are_sent_only_when_they_change(self):
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        sent = []
        orig = fw.set_output

        def track(key, value):
            sent.append(key)
            orig(key, value)
        fw.set_output = track
        lm._publish_counters()
        first = list(sent)
        self.assertIn("PlayerCount", first)
        del sent[:]
        lm._publish_counters()
        self.assertEqual(sent, [])              # nothing changed, nothing sent
        lm._post_discovery([])
        lm._post_discovery([])
        self.assertEqual(sent.count("LastDiscoveryCount"), 1)

    # ----- Sound ----------------------------------------------------------

    def _sound(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        return fw, lm

    def test_sound_first_tick_is_spread(self):
        ticks = set()
        for _ in range(40):
            fw, lm = self._sound()
            lm.on_init(make_sound_inputs(host="10.0.0.5"), {})
            self.assertTrue(5 <= fw.timers["Tick"] <= 65)
            ticks.add(fw.timers["Tick"])
        self.assertGreater(len(ticks), 1)

    def test_sound_unsupported_eq_is_asked_again_only_now_and_then(self):
        fw, lm = self._sound()
        calls = []

        def soap(svc, action, env, *a, **kw):
            calls.append(env)
            if "NightMode" in env:
                return False, "", "402"
            return True, "<CurrentValue>1</CurrentValue>", ""
        lm._soap = soap
        lm._poll_no = 1
        self.assertEqual(lm._get_eq("NightMode")[2], "402")
        self.assertTrue(lm._get_eq("DialogLevel")[0])
        for n in range(2, 2 + lm.EQ_RETRY_POLLS - 1):
            lm._poll_no = n
            self.assertEqual(lm._get_eq("NightMode"), (False, "", "UNSUPPORTED"))
        self.assertEqual(sum("NightMode" in c for c in calls), 1)
        lm._poll_no = 1 + lm.EQ_RETRY_POLLS
        lm._get_eq("NightMode")
        self.assertEqual(sum("NightMode" in c for c in calls), 2)
        # A network error is not "unsupported".
        lm._eq_unsupported.clear()
        lm._soap = lambda *a, **kw: (False, "", "UNREACHABLE")
        lm._get_eq("NightMode")
        self.assertEqual(lm._eq_unsupported, {})

    def test_sound_battery_404_is_remembered(self):
        fw, lm = self._sound()
        gets = []

        class _R:
            status_code = 404
            text = ""
        S = self.sound
        orig = S._http
        S._http = lambda *a, **k: gets.append(a) or _R()
        try:
            lm._poll_no = 1
            self.assertEqual(lm._fetch_battery_status(), (None, None))
            lm._poll_no = 5
            self.assertEqual(lm._fetch_battery_status(), (None, None))
            self.assertEqual(len(gets), 1)
            lm._poll_no = 1 + lm.EQ_RETRY_POLLS
            lm._fetch_battery_status()
            self.assertEqual(len(gets), 2)
            # A new speaker starts without the mark.
            lm._forget_speaker()
            lm._poll_no += 1
            lm._fetch_battery_status()
            self.assertEqual(len(gets), 3)
        finally:
            S._http = orig

    def test_sound_host_change_drops_the_old_rooms_poll(self):
        """Room selector on the Host input: a poll still running for
        the old room must not put its values on the new room's outputs
        (nor make them the echo reference), and the quick re-poll for
        the new room must not be lost while the old one finishes."""
        fw, lm = self._sound()
        lm.on_init(make_sound_inputs(host="10.0.0.5"), {})
        lm._run_threaded = lambda fn: fn()
        started, release = threading.Event(), threading.Event()

        def soap(svc, action, env, host=None):
            if action == "GetBass" and not release.is_set():
                started.set()
                release.wait(5)
                return True, "<CurrentBass>8</CurrentBass>", ""
            return False, "", "UNREACHABLE"
        lm._soap = lambda *a, **k: (lm._stale() and (False, "", "STALE")) or soap(*a, **k)
        t = threading.Thread(target=lm._tick_guarded)
        t.start()
        self.assertTrue(started.wait(5))
        lm.on_calc(make_sound_inputs(host="10.0.0.6"))     # new room
        self.assertEqual(lm._host, "10.0.0.6")
        fw.timers.pop("Tick", None)
        lm._tick_guarded()                                  # lock still busy
        self.assertEqual(fw.timers.get("Tick"), 2)
        release.set()
        t.join(5)
        self.assertNotIn("Bass", fw.outputs)
        self.assertIsNone(lm._last_bass)
        self.assertEqual(lm._host, "10.0.0.6")

    def test_sound_refused_settings_show_zero(self):
        fw, lm = self._sound()
        lm._last_night, lm._last_sub_gain = 1, 5
        fw.outputs.update({"NightMode": 1, "SubGain": 5.0})

        def soap(svc, action, env, host=None):
            if action == "GetEQ":
                return False, "", "402"
            if action == "GetBass":
                return True, "<CurrentBass>0</CurrentBass>", ""
            return False, "", "x"
        lm._soap = soap
        lm._fetch_battery_status = lambda: (None, None)
        lm._tick_work()
        self.assertEqual(fw.outputs["NightMode"], 0)
        self.assertEqual(fw.outputs["SubGain"], 0.0)
        self.assertEqual(lm._last_night, 0)

    def test_sound_battery_gone_shows_zero(self):
        fw, lm = self._sound()
        lm._mark_battery(80, True)

        class _R:
            status_code = 404
            text = ""
        S = self.sound
        orig = S._http
        S._http = lambda *a, **k: _R()
        try:
            lm._fetch_battery_status()
        finally:
            S._http = orig
        self.assertEqual(fw.outputs["BatteryPercent"], 0.0)
        self.assertEqual(fw.outputs["BatteryCharging"], 0)

    def test_sound_group_volume_at_zero_is_no_reference(self):
        """Night scene: room at 0, so no snapshot. The group volume read
        (old snapshot, 25) must not be published nor block a morning
        SetGroupVolume 25."""
        fw, lm = self._sound()
        lm._last_group_volume = 25
        calls = []

        def soap(svc, action, env, host=None):
            calls.append(action)
            if action == "GetVolume":
                return True, "<CurrentVolume>0</CurrentVolume>", ""
            if action == "GetGroupVolume":
                return True, "<CurrentVolume>25</CurrentVolume>", ""
            if action == "GetBass":
                return True, "<CurrentBass>0</CurrentBass>", ""
            return False, "", "x"
        lm._soap = soap
        lm._fetch_battery_status = lambda: (None, None)
        lm._tick_work()
        self.assertNotIn("SnapshotGroupVolume", calls)
        self.assertNotIn("GetGroupVolume", calls)
        self.assertNotIn("GroupVolume", fw.outputs)
        self.assertIsNone(lm._last_group_volume)
        queued = []
        lm._run_serial = lambda key, fn: queued.append(key)
        lm.on_calc(make_sound_inputs(host="10.0.0.5", SetGroupVolume=StubSlot(25, changed=True)))
        self.assertEqual(queued, ["SetGroupVolume"])

    def test_sound_tv_mode_uses_current_admin_uuid(self):
        fw, lm = self._sound()
        lm._host_spec = "Woonkamer"
        lm._uuid = "RINCON_OLD"
        orig = self.sound._admin_player_record
        self.sound._admin_player_record = lambda spec: {"uuid": "RINCON_NEW", "ip": "10.0.0.5"}
        try:
            self.assertEqual(lm._resolve_uuid(), "RINCON_NEW")
        finally:
            self.sound._admin_player_record = orig

    def test_sound_sleep_timer_follows_fresh_group_membership(self):
        """Scene: ungroup the bedroom and set its sleep timer at once.
        The last poll still says "member of the living room"; the timer
        must go to the bedroom itself, not stop the living room."""
        fw, lm = self._sound()
        lm._group_master = "RINCON_LIVING"
        calls = []

        def soap(svc, action, env, host=None):
            calls.append((action, host))
            if action == "GetMediaInfo":
                return True, "<CurrentURI>x-rincon-queue:RINCON_BED#0</CurrentURI>", ""
            return True, "", ""
        lm._soap = soap
        orig = self.sound._admin_player_record
        self.sound._admin_player_record = lambda spec: {"ip": "10.0.0.9", "uuid": spec}
        lm._fetch_udn = lambda ip: "RINCON_LIVING"
        try:
            lm._action_set_sleep_timer(30)
        finally:
            self.sound._admin_player_record = orig
        self.assertEqual(calls, [("GetMediaInfo", None), ("ConfigureSleepTimer", None)])
        self.assertEqual(lm._group_master, "")

    # ----- Admin ----------------------------------------------------------

    def setUp(self):
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._ignored.clear()

    def test_admin_http_server_takes_a_school_bell(self):
        srv = self.admin._BoundedHTTPServer
        self.assertGreaterEqual(srv.MAX_HANDLERS, 64)
        self.assertGreaterEqual(srv.request_queue_size, 128)
        self.assertGreaterEqual(srv.SLOT_WAIT_S, 10)

    def _fake_ssdp(self, replies):
        mod = self

        class _Sock:
            sent = []

            def __init__(s, *a):
                pass

            def setsockopt(s, *a):
                pass

            def settimeout(s, *a):
                pass

            def sendto(s, msg, addr):
                _Sock.sent.append(msg)

            def close(s):
                pass

            def recvfrom(s, n):
                if replies:
                    return replies.pop(0)
                raise mod.admin.socket.timeout()
        return _Sock

    @staticmethod
    def _reply(ip, uuid, location="http://10.6.6.6:80/evil.xml"):
        return (("HTTP/1.1 200 OK\r\nST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n"
                 "USN: uuid:{}::urn:schemas-upnp-org:device:ZonePlayer:1\r\n"
                 "LOCATION: {}\r\n\r\n").format(uuid, location).encode(), (ip, 1900))

    def test_ssdp_ignores_location_and_skips_known_speakers(self):
        adm = self.admin
        replies = [self._reply("10.0.0.5", "RINCON_000E58AABBCC01400"),
                   self._reply("10.0.0.6", "RINCON_000E58AABBCC01401")]
        sock = self._fake_ssdp(replies)
        fetched = []
        orig = adm.socket.socket, adm._fetch_device_info
        adm.socket.socket = sock
        adm._fetch_device_info = lambda loc: fetched.append(loc) or {
            "model": "One", "zoneName": "Lokaal 1", "uuid": "RINCON_000E58AABBCC01401"}
        try:
            out = adm._ssdp_scan(timeout_sec=0.3,
                                 known={"RINCON_000E58AABBCC01400": "10.0.0.5"})
        finally:
            adm.socket.socket, adm._fetch_device_info = orig
        self.assertEqual(fetched, ["http://10.0.0.6:1400/xml/device_description.xml"])
        self.assertEqual(sorted(d["ip"] for d in out), ["10.0.0.5", "10.0.0.6"])
        # ssdp:all only as a fallback: answers came, so it was not sent.
        self.assertFalse(any(b"ssdp:all" in m for m in sock.sent))

    def test_ssdp_all_is_the_fallback_and_found_is_capped(self):
        adm = self.admin
        sock = self._fake_ssdp([])
        orig = adm.socket.socket
        adm.socket.socket = sock
        try:
            self.assertEqual(adm._ssdp_scan(timeout_sec=1.2), [])
        finally:
            adm.socket.socket = orig
        self.assertTrue(any(b"ssdp:all" in m for m in sock.sent))
        replies = [self._reply("10.1.{}.{}".format(i // 250, i % 250 + 1),
                               "RINCON_{:012X}01400".format(i)) for i in range(600)]
        sock = self._fake_ssdp(replies)
        orig = adm.socket.socket, adm._fetch_device_info
        adm.socket.socket = sock
        adm._fetch_device_info = lambda loc: {}
        try:
            out = adm._ssdp_scan(timeout_sec=1.0)
        finally:
            adm.socket.socket, adm._fetch_device_info = orig
        self.assertEqual(len(out), adm.SSDP_MAX_FOUND)

    def test_device_description_size_is_capped(self):
        adm = self.admin

        big = b"<UDN>uuid:RINCON_AA</UDN>" + b" " * (adm.DESCRIPTION_MAX_BYTES + 10)
        orig = adm.requests.get
        adm.requests.get = lambda *a, **k: _StreamResp(big)
        try:
            info = adm._fetch_device_info("http://10.0.0.1:1400/xml/device_description.xml")
        finally:
            adm.requests.get = orig
        self.assertEqual(info["uuid"], "")

    def test_topology_parses_addresses_names_and_hidden(self):
        adm = self.admin
        state = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_A">'
                 '<ZoneGroupMember UUID="RINCON_A" Location="http://10.2.0.5:1400/xml/device_description.xml" '
                 'ZoneName="Aula &amp; Hal"><Satellite UUID="RINCON_SUB" '
                 'Location="http://10.2.0.6:1400/xml/device_description.xml" ZoneName="Aula" Invisible="1"/>'
                 '</ZoneGroupMember></ZoneGroup></ZoneGroups></ZoneGroupState>')
        esc = state.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

        body = "<s:Envelope><ZoneGroupState>" + esc + "</ZoneGroupState></s:Envelope>"
        orig = adm._http
        adm._http = lambda *a, **k: _StreamResp(body)
        try:
            topo = adm._fetch_topology("10.2.0.5")
            hidden = adm._fetch_hidden_uuids("10.2.0.5")
        finally:
            adm._http = orig
        self.assertEqual(topo["RINCON_A"], {"ip": "10.2.0.5", "zoneName": "Aula & Hal", "hidden": False})
        self.assertEqual(topo["RINCON_SUB"]["ip"], "10.2.0.6")
        self.assertTrue(topo["RINCON_SUB"]["hidden"])
        self.assertEqual(hidden, {"RINCON_SUB"})

    def test_topologies_of_several_households_are_merged(self):
        adm = self.admin
        households = {
            "10.0.0.1": {"RINCON_A": {"ip": "10.0.0.1", "zoneName": "A", "hidden": False},
                         "RINCON_A2": {"ip": "10.0.0.2", "zoneName": "A2", "hidden": False}},
            "10.0.0.2": {"RINCON_A": {"ip": "10.0.0.1", "zoneName": "A", "hidden": False}},
            "10.5.0.1": {"RINCON_B": {"ip": "10.5.0.1", "zoneName": "B", "hidden": False},
                         "RINCON_BSUB": {"ip": "10.5.0.9", "zoneName": "B", "hidden": True}},
        }
        asked = []
        orig = adm._fetch_topology
        adm._fetch_topology = lambda ip, timeout=3, **_kw: asked.append(ip) or households.get(ip)
        try:
            topo = adm._read_topologies(["10.0.0.1", "10.0.0.2", "10.9.9.9", "10.5.0.1"],
                                        {"RINCON_A", "RINCON_A2", "RINCON_B"})
            self.assertEqual(set(topo), {"RINCON_A", "RINCON_A2", "RINCON_B", "RINCON_BSUB"})
            # 10.0.0.2 is covered by the first household: not asked.
            self.assertEqual(asked, ["10.0.0.1", "10.9.9.9", "10.5.0.1"])
            asked[:] = []
            adm._read_topologies(["10.9.9.%d" % i for i in range(40)], {"RINCON_GONE"})
            self.assertEqual(len(asked), 12)
        finally:
            adm._fetch_topology = orig

    def test_speaker_in_other_vlan_gets_new_address_from_topology(self):
        """DHCP gave a speaker in another VLAN (no SSDP there) a new
        address: the topology read through a reachable speaker finds
        it; it is taken only after the speaker at the new address names
        itself with the same UDN. New speakers of the household are
        added the same way."""
        adm = self.admin
        with adm._registry_lock:
            adm._players.update({
                "RINCON_A": {"id": "RINCON_A", "name": "", "uuid": "RINCON_A", "ip": "10.0.0.1",
                             "mac": "", "zoneName": "Aula", "source": "ssdp"},
                "RINCON_V": {"id": "RINCON_V", "name": "Lokaal 12", "uuid": "RINCON_V",
                             "ip": "10.20.0.50", "mac": "", "zoneName": "L12", "source": "manual"},
                "RINCON_W": {"id": "RINCON_W", "name": "", "uuid": "RINCON_W",
                             "ip": "10.20.0.60", "mac": "", "zoneName": "L13", "source": "ssdp"},
            })
        topo = {"RINCON_A": {"ip": "10.0.0.1", "zoneName": "Aula", "hidden": False},
                "RINCON_V": {"ip": "10.20.0.77", "zoneName": "Lokaal 12 (nieuw)", "hidden": False},
                "RINCON_W": {"ip": "10.20.0.88", "zoneName": "L13", "hidden": False},
                "RINCON_N": {"ip": "10.20.0.99", "zoneName": "Gym", "hidden": False},
                "RINCON_S": {"ip": "10.20.0.98", "zoneName": "Gym", "hidden": True}}
        udn = {"10.20.0.77": "RINCON_V", "10.20.0.88": "RINCON_SOMEONE_ELSE",
               "10.20.0.99": "RINCON_N", "10.20.0.98": "RINCON_S"}
        orig = (adm._ssdp_scan, adm._read_arp_table, adm._resolve_mac_for_ip,
                adm._fetch_topology, adm._fetch_device_info)
        adm._ssdp_scan = lambda timeout_sec=4, known=None: [
            {"ip": "10.0.0.1", "uuid": "RINCON_A", "model": "", "zoneName": ""}]
        adm._read_arp_table = lambda: {}
        adm._resolve_mac_for_ip = lambda ip: ""
        adm._fetch_topology = lambda ip, timeout=3, **_kw: topo if ip == "10.0.0.1" else None
        adm._fetch_device_info = lambda loc: {
            "uuid": udn.get(loc.split("//")[1].split(":")[0], ""), "model": "Era 100", "zoneName": ""}
        try:
            out = adm.scan_and_merge(timeout_sec=0)
        finally:
            (adm._ssdp_scan, adm._read_arp_table, adm._resolve_mac_for_ip,
             adm._fetch_topology, adm._fetch_device_info) = orig
        with adm._registry_lock:
            p = dict(adm._players)
        self.assertEqual(out[0]["zoneName"], "Aula")          # filled from topology
        self.assertEqual(p["RINCON_V"]["ip"], "10.20.0.77")
        self.assertEqual(p["RINCON_V"]["zoneName"], "Lokaal 12 (nieuw)")
        self.assertEqual(p["RINCON_V"]["source"], "manual")
        self.assertEqual(p["RINCON_V"]["name"], "Lokaal 12")
        self.assertEqual(p["RINCON_W"]["ip"], "10.20.0.60")    # UDN did not match
        self.assertEqual(p["RINCON_N"]["ip"], "10.20.0.99")
        self.assertEqual(p["RINCON_N"]["zoneName"], "Gym")
        self.assertNotIn("RINCON_S", p)                         # hidden: not added

    def test_topology_asks_last_good_speakers_first(self):
        adm = self.admin
        orig_sources = list(adm._topology_sources)
        try:
            adm._topology_sources = ["10.0.0.50", "10.9.9.9"]
            known = ["10.0.0.%d" % i for i in range(1, 60)]
            cand = adm._topology_candidates(["10.0.1.1"], known)
            self.assertEqual(cand[:2], ["10.0.0.50", "10.0.1.1"])   # 10.9.9.9 not in pool
            self.assertEqual(sorted(cand), sorted(set(known) | {"10.0.1.1"}))
            orders = {tuple(adm._topology_candidates([], known)) for _ in range(5)}
            self.assertGreater(len(orders), 1)                        # shuffled
            orig = adm._fetch_topology
            adm._fetch_topology = lambda ip, timeout=3, **kw: (
                {"RINCON_X": {"ip": ip, "zoneName": "", "hidden": False}} if ip == "10.0.0.7" else None)
            try:
                adm._read_topologies(["10.0.0.3", "10.0.0.7"], {"RINCON_X"})
            finally:
                adm._fetch_topology = orig
            self.assertEqual(adm._topology_sources, ["10.0.0.7"])
        finally:
            adm._topology_sources = orig_sources

    def _scan_with(self, ssdp, topo, udn):
        adm = self.admin
        orig = (adm._ssdp_scan, adm._read_arp_table, adm._resolve_mac_for_ip,
                adm._fetch_topology, adm._fetch_device_info)
        adm._ssdp_scan = lambda timeout_sec=4, known=None: [dict(d) for d in ssdp]
        adm._read_arp_table = lambda: {}
        adm._resolve_mac_for_ip = lambda ip: ""
        adm._fetch_topology = lambda ip, timeout=3, **kw: topo
        adm._fetch_device_info = lambda loc: {
            "uuid": udn.get(loc.split("//")[1].split(":")[0], ""), "model": "Era 100", "zoneName": ""}
        try:
            return adm.scan_and_merge(timeout_sec=0)
        finally:
            (adm._ssdp_scan, adm._read_arp_table, adm._resolve_mac_for_ip,
             adm._fetch_topology, adm._fetch_device_info) = orig

    def test_removed_player_is_not_added_again_by_scans(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm._sync_async = lambda: None
        ssdp = [{"ip": "10.0.0.1", "uuid": "RINCON_A", "model": "", "zoneName": ""}]
        topo = {"RINCON_A": {"ip": "10.0.0.1", "zoneName": "Aula", "hidden": False},
                "RINCON_V": {"ip": "10.20.0.5", "zoneName": "Lerarenkamer", "hidden": False}}
        udn = {"10.0.0.1": "RINCON_A", "10.20.0.5": "RINCON_V"}
        try:
            self._scan_with(ssdp, topo, udn)
            self.assertEqual(set(adm._players), {"RINCON_A", "RINCON_V"})
            lm.api_remove_player("RINCON_V")
            lm.api_remove_player("RINCON_A")
            self._scan_with(ssdp, topo, udn)
            self.assertEqual(adm._players, {})
            # Kept across a restart.
            snap = json.loads(lm._persist_snapshot())
            self.assertEqual(snap["ignored"], ["RINCON_A", "RINCON_V"])
            # Added back by hand: found by scans again.
            orig_get, orig_mac = adm._http, adm._resolve_mac_for_ip
            adm._http = lambda *a, **k: _StreamResp("<UDN>uuid:RINCON_A</UDN>")
            adm._resolve_mac_for_ip = lambda ip: ""
            try:
                lm.api_add_player({"ip": "10.0.0.1"})
            finally:
                adm._http, adm._resolve_mac_for_ip = orig_get, orig_mac
            self.assertNotIn("RINCON_A", adm._ignored)
            self.assertIn("RINCON_V", adm._ignored)
        finally:
            adm._ignored.clear()

    def test_ignored_list_survives_a_restart(self):
        adm = self.admin

        class _Slot:
            def __init__(self, v): self.value = v
        saved = json.dumps({"v": 1, "players": [], "ignored": ["RINCON_GONE"]})
        lm = adm.LogicModule(StubFramework())
        try:
            lm._load_persisted({"PersistedRegistry": _Slot(saved.encode())})
            self.assertIn("RINCON_GONE", adm._ignored)
        finally:
            adm._ignored.clear()

    def test_record_added_without_uuid_is_completed_not_duplicated(self):
        """Added by IP while the speaker was off (no UUID learned): the
        topology read must complete that record, keeping its name."""
        adm = self.admin
        with adm._registry_lock:
            adm._players["10.20.0.77"] = {"id": "10.20.0.77", "name": "Lokaal 12", "uuid": "",
                                          "ip": "10.20.0.77", "mac": "", "source": "manual"}
        ssdp = [{"ip": "10.0.0.1", "uuid": "RINCON_A", "model": "", "zoneName": ""}]
        topo = {"RINCON_A": {"ip": "10.0.0.1", "zoneName": "Aula", "hidden": False},
                "RINCON_V": {"ip": "10.20.0.77", "zoneName": "L12", "hidden": False}}
        self._scan_with(ssdp, topo, {"10.20.0.77": "RINCON_V"})
        with adm._registry_lock:
            recs = [p for p in adm._players.values() if p.get("ip") == "10.20.0.77"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["id"], "10.20.0.77")
        self.assertEqual(recs[0]["uuid"], "RINCON_V")
        self.assertEqual(recs[0]["name"], "Lokaal 12")

    def test_session_cookie_found_next_to_unparsable_cookies(self):
        adm = self.admin
        h = adm._AdminHandler.__new__(adm._AdminHandler)
        h.headers = {"Cookie": 'pref={"x":1}; other=a b; %s=TOK123; z="q' % adm.SESSION_COOKIE}
        self.assertEqual(h._session_token(), "TOK123")
        h.headers = {"Cookie": "pref=1"}
        self.assertEqual(h._session_token(), "")
        h.headers = {}
        self.assertEqual(h._session_token(), "")

    def test_admin_fallback_ports_stay_off_the_notify_ports(self):
        adm = self.admin
        self.assertFalse(set(adm.ADMIN_PORT_FALLBACKS) & {8081, 8082, 8083})
        tried = []

        class _Srv:
            def __init__(self, addr, handler):
                tried.append(addr[1])
                raise OSError("busy")
        orig = adm._BoundedHTTPServer
        adm._BoundedHTTPServer = _Srv
        lm = adm.LogicModule(StubFramework())
        lm._adopt_live_server = lambda: None
        try:
            self.assertIsNone(lm._start_server(8080))
        finally:
            adm._BoundedHTTPServer = orig
        self.assertEqual(tried, [8080, 8090, 8091, 8092, 0])

    def test_players_list_leaves_out_preset_metadata(self):
        adm = self.admin
        with adm._registry_lock:
            adm._players["RINCON_A"] = {
                "id": "RINCON_A", "name": "", "uuid": "RINCON_A", "ip": "10.0.0.1",
                "presets": [{"slot": 1, "name": "Spotify", "uri": "x-sonos-spotify:abc",
                             "metadata": "<DIDL-Lite>" + "x" * 500 + "</DIDL-Lite>"},
                            {"slot": 2, "name": "Radio", "uri": "x-rincon-mp3radio://r"}]}
        lm = adm.LogicModule(StubFramework())
        r = lm.api_list_players()
        pr = {p["slot"]: p for p in r["players"][0]["presets"]}
        self.assertEqual(pr[1]["metadata"], "")
        self.assertTrue(pr[1]["hasMeta"])
        self.assertFalse(pr[2]["hasMeta"])
        with adm._registry_lock:
            self.assertTrue(adm._players["RINCON_A"]["presets"][0]["metadata"])
        # Renaming in the UI (name + uri only) keeps the stored metadata.
        lm._sync_async = lambda: None
        lm.api_set_player_preset("RINCON_A", 1, {"name": "Spotify 2", "uri": "x-sonos-spotify:abc"})
        with adm._registry_lock:
            kept = [p for p in adm._players["RINCON_A"]["presets"] if p["slot"] == 1][0]
        self.assertTrue(kept["metadata"].startswith("<DIDL-Lite>"))
        self.assertEqual(kept["name"], "Spotify 2")


class TestLifecycleAndUiFixes(unittest.TestCase):
    """Long-running installs: errors that must stay visible, a block
    that stopped, a second Admin block or module copy, and the server
    side of the web UI fixes."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_life")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_life")

    def setUp(self):
        with self.admin._registry_lock:
            self.admin._players.clear()
            self.admin._stations.clear()
            self.admin._ignored.clear()

    def _admin(self):
        fw = StubFramework()
        lm = self.admin.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    # ----- Storage --------------------------------------------------------

    def test_failed_store_write_shows_and_clears(self):
        fw, lm = self._admin()
        orig = fw.set_store

        def broken(key, value):
            raise IOError("store full")
        fw.set_store = broken
        lm._persist()
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_FAILED: registry")
        self.assertEqual(fw._debug.fields.get("Persist failures"), 1.0)
        fw.set_store = orig
        lm._persist()               # the next call retries the write
        self.assertIsNotNone(saved_registry(self.admin, fw.stores))
        self.assertEqual(fw.outputs["LastError"], b"")

    def test_most_important_error_is_shown(self):
        fw, lm = self._admin()
        lm._write_error("DISCOVERY: timeout")
        lm._write_error("PORT_BIND_FAILED")
        self.assertEqual(fw.outputs["LastError"], b"PORT_BIND_FAILED")
        lm._write_error("PERSIST_FAILED: sounds")
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_FAILED: sounds")
        lm._clear_error("PERSIST_FAILED")
        self.assertEqual(fw.outputs["LastError"], b"PORT_BIND_FAILED")
        lm._clear_error("PORT_BIND_FAILED")
        self.assertEqual(fw.outputs["LastError"], b"DISCOVERY: timeout")

    # ----- A block that stopped / a second block -------------------------

    def test_changes_refused_when_the_block_stopped_ticking(self):
        fw, lm = self._admin()
        sent = []

        class _Handler:
            server = type("S", (), {})()

            def _err(self, status, code, message):
                sent.append((status, code))
        h = _Handler()
        h.server.admin = lm
        refuse = self.admin._AdminHandler._refuse_if_not_running
        self.assertFalse(refuse(h))                   # never started: fine
        lm._alive_at = time.monotonic()
        self.assertFalse(refuse(h))                   # ticking: fine
        lm._alive_at = time.monotonic() - 4 * 3600    # stopped long ago
        self.assertTrue(refuse(h))
        self.assertEqual(sent, [(503, "ADMIN_NOT_RUNNING")])
        self.assertTrue(lm.api_info()["notRunning"])

    def test_second_admin_block_is_reported(self):
        adm = self.admin
        adm._admin_beats.clear()
        fw_a, a = self._admin()
        fw_b, b = self._admin()
        a._init_at = b._init_at = time.monotonic() - 1
        ticks = {"Tick": StubSlot(1, changed=True)}
        a._spawn_discovery = b._spawn_discovery = lambda *x, **k: None
        try:
            a.on_timer(ticks)
            b.on_timer(ticks)
            a.on_timer(ticks)
            b.on_timer(ticks)
            a.on_timer(ticks)
            self.assertEqual(fw_a.outputs.get("LastError"), b"DUPLICATE_ADMIN")
            self.assertTrue(a.api_info()["duplicateAdmin"])
            # The block a project upload replaced does not tick any more:
            # once its beats are old, the warning goes.
            adm._admin_beats.pop(id(b), None)
            a.on_timer(ticks)
            self.assertEqual(fw_a.outputs.get("LastError"), b"")
        finally:
            adm._admin_beats.clear()

    def test_second_admin_block_with_another_interval_is_reported_on_both(self):
        """A block ticking every minute must not prune the entry of a
        block ticking every hour before it is counted."""
        adm = self.admin
        adm._admin_beats.clear()
        fw_a, a = self._admin()
        fw_b, b = self._admin()
        a._auto_discover_s, b._auto_discover_s = 60, 3600
        a._init_at = b._init_at = time.monotonic() - 1
        a._spawn_discovery = b._spawn_discovery = lambda *x, **k: None
        ticks = {"Tick": StubSlot(1, changed=True)}
        clock = [time.monotonic()]
        orig = adm.time.monotonic
        adm.time.monotonic = lambda: clock[0]
        try:
            b.on_timer(ticks)
            for minute in range(1, 121):
                clock[0] += 60
                a.on_timer(ticks)
                if minute % 60 == 0:
                    b.on_timer(ticks)
            self.assertEqual(fw_a.outputs.get("LastError"), b"DUPLICATE_ADMIN")
            self.assertEqual(fw_b.outputs.get("LastError"), b"DUPLICATE_ADMIN")
        finally:
            adm.time.monotonic = orig
            adm._admin_beats.clear()

    def test_stale_admin_still_lets_a_remote_user_log_in(self):
        fw, lm = self._admin()
        lm._alive_at = time.monotonic() - 4 * 3600
        sent = []

        class _Handler:
            server = type("S", (), {})()
            headers = {"Content-Length": "17"}

            def _refuse_if_not_running(self):
                return self.server.admin._is_stale()

            def _json_content_type_ok(self):
                return True

            def _read_json(self):
                return {"password": "x"}

            def _err(self, status, code, message):
                sent.append(status)
        h = _Handler()
        h.server.admin = lm
        read = self.admin._AdminHandler._read_mutation_body
        self.assertEqual(read(h, check_running=False), {"password": "x"})
        self.assertIsNone(read(h))

    def test_replaced_block_is_not_a_duplicate(self):
        adm = self.admin
        adm._admin_beats.clear()
        fw_old, old = self._admin()
        old._init_at = time.monotonic() - 100
        ticks = {"Tick": StubSlot(1, changed=True)}
        old._spawn_discovery = lambda *x, **k: None
        try:
            old.on_timer(ticks)
            old.on_timer(ticks)
            fw_new, new = self._admin()          # project upload
            new._init_at = time.monotonic()
            new._spawn_discovery = lambda *x, **k: None
            new.on_timer(ticks)
            new.on_timer(ticks)
            self.assertNotEqual(fw_new.outputs.get("LastError"), b"DUPLICATE_ADMIN")
        finally:
            adm._admin_beats.clear()

    # ----- Module copies --------------------------------------------------

    def test_lookups_ask_the_admin_copy_that_knows_the_player(self):
        other = load_module(ADMIN_PY, "sonos_admin_22001_life_other")
        try:
            with other._registry_lock:
                other._players.clear()
            other._player_defaults["pollInterval"] = 77
            with self.admin._registry_lock:
                self.admin._players["RINCON_LIFE"] = {
                    "id": "RINCON_LIFE", "uuid": "RINCON_LIFE", "ip": "10.9.0.1",
                    "name": "", "zoneName": "Hal", "mac": "", "pollInterval": 15}
            t = self.player._admin_player_tunables("RINCON_LIFE")
            self.assertEqual(t["pollInterval"], 15)
            mods = self.player._admin_modules("RINCON_LIFE")
            self.assertIs(mods[0], self.admin)
        finally:
            sys.modules.pop("sonos_admin_22001_life_other", None)

    def test_new_module_copy_takes_over_an_old_copys_server(self):
        adm = self.admin
        old = load_module(ADMIN_PY, "sonos_admin_22001_life_old")
        try:
            srv = old._BoundedHTTPServer(("127.0.0.1", 0), old._AdminHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            old._register_server("admin_http", srv)
            self.assertTrue(adm._retire_foreign_server("admin_http"))
            t.join(3)
            self.assertFalse(t.is_alive())
            # Its own server is left alone.
            self.assertFalse(old._retire_foreign_server("admin_http"))
        finally:
            sys.modules.pop("sonos_admin_22001_life_old", None)
            adm._shared_servers().pop("admin_http", None)

    # ----- Web UI, server side --------------------------------------------

    def test_readding_an_address_does_not_take_over_another_speaker(self):
        adm = self.admin
        fw, lm = self._admin()
        with adm._registry_lock:
            adm._players["10.0.0.99"] = {"id": "10.0.0.99", "name": "garage-amp", "uuid": "",
                                         "ip": "10.0.0.98", "mac": "", "source": "manual"}
        orig_get, orig_mac = adm.requests.get, adm._resolve_mac_for_ip
        orig_info = adm._fetch_device_info

        def offline(*a, **k):
            raise adm.requests.exceptions.RequestException("off")
        adm.requests.get = offline
        adm._resolve_mac_for_ip = lambda ip: ""
        adm._fetch_device_info = lambda url: {}
        try:
            lm.api_add_player({"ip": "10.0.0.99", "name": "shed"})
        finally:
            adm.requests.get, adm._resolve_mac_for_ip = orig_get, orig_mac
            adm._fetch_device_info = orig_info
        names = sorted((r["name"], r["ip"]) for r in adm._players.values())
        self.assertEqual(names, [("garage-amp", "10.0.0.98"), ("shed", "10.0.0.99")])
        # A Player block with Host = 10.0.0.99 gets the speaker there now.
        self.assertEqual(adm.get_player_record("10.0.0.99")["name"], "shed")

    def test_moved_speaker_keeps_its_presets_and_groups_when_its_address_is_reused(self):
        adm = self.admin
        fw, lm = self._admin()
        with adm._registry_lock:
            adm._players["10.0.0.5"] = {
                "id": "10.0.0.5", "name": "Kitchen", "uuid": "RINCON_A", "ip": "10.0.0.9",
                "mac": "", "source": "manual",
                "presets": [{"slot": 1, "name": "A-radio", "uri": "http://x/a", "metadata": ""}]}
            adm._players["RINCON_B"] = {"id": "RINCON_B", "name": "Hall", "uuid": "RINCON_B",
                                        "ip": "10.0.0.7", "mac": "", "source": "ssdp"}
            adm._groups["g1"] = {"id": "g1", "name": "G", "master": "10.0.0.5",
                                 "members": ["RINCON_B"], "num": 1}
            adm._groups["g2"] = {"id": "g2", "name": "H", "master": "RINCON_B",
                                 "members": ["10.0.0.5"], "num": 2}
        orig_get, orig_mac = adm.requests.get, adm._resolve_mac_for_ip
        orig_info = adm._fetch_device_info

        def offline(*a, **k):
            raise adm.requests.exceptions.RequestException("off")
        adm.requests.get = offline
        adm._resolve_mac_for_ip = lambda ip: ""
        adm._fetch_device_info = lambda url: {}
        try:
            lm.api_add_player({"ip": "10.0.0.5", "name": "Office"})
        finally:
            adm.requests.get, adm._resolve_mac_for_ip = orig_get, orig_mac
            adm._fetch_device_info = orig_info
            moved = adm._players.get("RINCON_A")
            groups = {k: dict(v) for k, v in adm._groups.items()}
            adm._groups.clear()
        self.assertEqual(moved["name"], "Kitchen")
        self.assertEqual(moved["presets"][0]["name"], "A-radio")
        self.assertEqual(adm._players["10.0.0.5"]["name"], "Office")
        self.assertEqual(groups["g1"]["master"], "RINCON_A")
        self.assertEqual(groups["g2"]["members"], ["RINCON_A"])
        self.assertEqual(adm.get_player_record("RINCON_A")["ip"], "10.0.0.9")

    def test_readding_the_same_address_updates_that_record(self):
        adm = self.admin
        fw, lm = self._admin()
        with adm._registry_lock:
            adm._players["RINCON_X"] = {"id": "RINCON_X", "name": "", "uuid": "RINCON_X",
                                        "ip": "10.0.0.50", "mac": "", "source": "ssdp"}
        orig_get, orig_mac = adm.requests.get, adm._resolve_mac_for_ip
        orig_info = adm._fetch_device_info

        def offline(*a, **k):
            raise adm.requests.exceptions.RequestException("off")
        adm.requests.get = offline
        adm._resolve_mac_for_ip = lambda ip: ""
        adm._fetch_device_info = lambda url: {}
        try:
            lm.api_add_player({"ip": "10.0.0.50", "name": "Aula"})
        finally:
            adm.requests.get, adm._resolve_mac_for_ip = orig_get, orig_mac
            adm._fetch_device_info = orig_info
        self.assertEqual(list(adm._players), ["RINCON_X"])
        self.assertEqual(adm._players["RINCON_X"]["name"], "Aula")

    def test_preset_cannot_lose_its_name_or_uri(self):
        fw, lm = self._admin()
        sid = lm.api_add_station({"name": "Radio", "uri": "http://x/r"})["station"]["id"]
        with self.assertRaises(ValueError):
            lm.api_update_station(sid, {"name": " "})
        with self.assertRaises(ValueError):
            lm.api_update_station(sid, {"uri": ""})
        self.assertEqual(self.admin._stations[sid]["name"], "Radio")

    def test_number_clash_names_the_number_typed(self):
        fw, lm = self._admin()
        lm.api_add_station({"name": "Bravo", "uri": "http://x/b"})
        sid = lm.api_add_station({"name": "Charlie", "uri": "http://x/c"})["station"]["id"]
        with self.assertRaises(ValueError) as cm:
            lm.api_update_station(sid, {"index": 11})
        self.assertIn("number 11 is already used by 'Bravo'", str(cm.exception))

    # ----- Player ---------------------------------------------------------

    def test_soap_answer_without_charset_is_read_as_utf8(self):
        """Titles with accents (GetPositionInfo) and favourite names
        (Browse) must not be garbled when a Sonos answers without a
        charset in its Content-Type."""
        P, A = self.player, self.admin
        body = ("<s:Envelope><s:Body><u:BrowseResponse><Result>"
                "&lt;DIDL-Lite&gt;&lt;item id=&quot;FV:2/1&quot;&gt;"
                "&lt;dc:title&gt;Radio \u00c9\u00e9n&lt;/dc:title&gt;"
                "&lt;res&gt;x-rincon-mp3radio://e/1&lt;/res&gt;&lt;/item&gt;&lt;/DIDL-Lite&gt;"
                "</Result><NumberReturned>1</NumberReturned><TotalMatches>1</TotalMatches>"
                "</u:BrowseResponse></s:Body></s:Envelope>")

        fw = StubFramework()
        lm = P.LogicModule(fw)
        lm._host = "10.0.0.5"
        lm._gate_host = lambda h: True
        orig_p, orig_a = P._http, A._http
        P._http = lambda *a, **k: P._HttpAnswer(200, {"Content-Type": "text/xml"},
                                                 body.encode("utf-8"))
        A._http = lambda *a, **k: A._HttpAnswer(200, {"Content-Type": "text/xml"},
                                                 body.encode("utf-8"))
        try:
            ok, got, _err = lm._soap("AVTransport", "GetPositionInfo", "<x/>")
            page = A._browse_page("10.0.0.5", "FV:2", 0, 100, 5)
        finally:
            P._http, A._http = orig_p, orig_a
        self.assertTrue(ok)
        self.assertIn("Radio \u00c9\u00e9n", got)
        self.assertEqual(page[0][0]["title"], "Radio \u00c9\u00e9n")

    def test_zone_name_without_admin_is_decoded(self):
        P = self.player

        fw = StubFramework()
        lm = P.LogicModule(fw)
        lm._host = "10.0.0.5"
        lm._host_spec = "10.0.0.5"
        orig_get, orig_rec = P._http, P._admin_player_record
        P._http = lambda *a, **k: P._HttpAnswer(
            200, {"Content-Type": "text/xml"},
            "<roomName>K\u00fcche &amp;amp; Bad</roomName>".encode("utf-8"))
        P._admin_player_record = lambda spec: None
        try:
            self.assertEqual(lm._fetch_zone_name(), "K\u00fcche &amp; Bad")
        finally:
            P._http, P._admin_player_record = orig_get, orig_rec


class TestHostileLanInput(unittest.TestCase):
    """Answers from a broken or hostile device on the LAN (the Admin
    asks every address that answers SSDP; anything can POST to the
    NOTIFY listener) must not stall the HomeServer's Python: re holds
    the GIL, so one slow pattern stops every logic module."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_hostile")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_hostile")

    def _timed(self, fn, *args):
        t0 = time.monotonic()
        out = fn(*args)
        self.assertLess(time.monotonic() - t0, 1.5)
        return out

    def test_topology_without_closing_brackets_is_parsed_quickly(self):
        A = self.admin
        bodies = [
            "<Satellite " * 40000,
            '<ZoneGroupMember UUID="RINCON_1" ' + "a" * 400000 + ">",
            "<ZoneGroupMember " + 'x="' * 100000,
        ]
        orig = A._http
        try:
            for body in bodies:
                A._http = lambda *a, **k: _StreamResp(body)
                out = self._timed(A._fetch_topology, "10.0.0.5")
                self.assertIsInstance(out, dict)
        finally:
            A._http = orig
        good = ('<ZoneGroupMember UUID="RINCON_A" Location="http://10.0.0.7:1400/x.xml" '
                'ZoneName="Keuken" /><Satellite UUID="RINCON_B" Invisible="1" '
                'Location="http://10.0.0.8:1400/x.xml" ZoneName="Keuken"/>')
        try:
            A._http = lambda *a, **k: _StreamResp(good)
            out = A._fetch_topology("10.0.0.5")
        finally:
            A._http = orig
        self.assertEqual(out["RINCON_A"]["ip"], "10.0.0.7")
        self.assertEqual(out["RINCON_A"]["zoneName"], "Keuken")
        self.assertTrue(out["RINCON_B"]["hidden"])

    def test_didl_without_closing_tags_is_parsed_quickly(self):
        A = self.admin
        for didl in ("<item>" * 40000, "<dc:title>" * 40000,
                     '<container id="SQ:1">' * 20000,
                     "<item><dc:title>" + "<res>" * 40000):
            self.assertEqual(self._timed(A._parse_didl_items, didl), [])
        self.assertEqual(self._timed(A._extract_tag, "<res>" * 40000, "res"), "")

    def test_didl_parsing_keeps_its_results(self):
        A = self.admin
        didl = ('<DIDL-Lite><item id="FV:2/1" parentID="FV:2">'
                '<dc:title>Radio &amp; Co</dc:title><upnp:class>object.item</upnp:class>'
                '<res protocolInfo="x">x-rincon-mp3radio://a/1</res>'
                '<r:resMD>&lt;upnp:class&gt;object.item.audioItem.audioBroadcast'
                '&lt;/upnp:class&gt;</r:resMD></item>'
                '<items><dc:title>not an item</dc:title></items>'
                '<item id="FV:2/2"><dc:title>no uri</dc:title><res/></item>'
                '<container id="SQ:3" parentID="SQ:"><dc:title>Lijst</dc:title>'
                '</container></DIDL-Lite>')
        items = A._parse_didl_items(didl)
        self.assertEqual([i["title"] for i in items], ["Radio & Co", "Lijst"])
        self.assertEqual(items[0]["uri"], "x-rincon-mp3radio://a/1")
        self.assertEqual(items[0]["class"], "object.item.audioItem.audioBroadcast")
        self.assertEqual(items[1]["uri"], "file:///jffs/settings/savedqueues.rsq#3")

    def test_notify_without_closing_tag_is_parsed_quickly(self):
        P = self.player
        body = "<LastChange>" * 21000
        self.assertEqual(self._timed(P.parse_notify, body), {})
        ok = ("<e:propertyset><LastChange>&lt;Event&gt;&lt;InstanceID val=&quot;0&quot;&gt;"
              "&lt;TransportState val=&quot;PLAYING&quot;/&gt;&lt;/InstanceID&gt;&lt;/Event&gt;"
              "</LastChange></e:propertyset>")
        self.assertEqual(P.parse_notify(ok).get("state"), "PLAYING")


class TestWebServerHardening(unittest.TestCase):
    """The admin web server faces the LAN without a login and the
    internet through the HS forwarding; the NOTIFY listener faces the
    LAN. Paths, logins, body sizes and connections are bounded."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_web")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_web")

    def tearDown(self):
        adm = self.admin
        adm.set_remote_password("")
        with adm._registry_lock:
            adm._web_access["hosts"] = ""
        with adm._auth_lock:
            adm._login_failures.clear()

    def _server(self):
        import http.client
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm.web_base_path = "sonos"
        lm.web_dest_port = 0
        port = lm._start_server(0)
        lm.web_dest_port = port

        def req(method, path, body=None, headers=None, raw_len=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            h = dict(headers or {})
            if body is not None and "Content-Type" not in h:
                h["Content-Type"] = "application/json"
            if raw_len is not None:
                # Announce a large body but send none: the server must
                # refuse on the header alone.
                conn.putrequest(method, path, skip_accept_encoding=True)
                for k, v in h.items():
                    conn.putheader(k, v)
                conn.putheader("Content-Length", str(raw_len))
                conn.endheaders()
            else:
                conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            data = r.read()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            hdrs["set-cookie-all"] = r.msg.get_all("Set-Cookie") or []
            conn.close()
            return r.status, data, hdrs

        def stop():
            lm.server.shutdown()
            lm.server.server_close()
            adm._http_holder.update(server=None, thread=None, port=0)
        return lm, req, stop

    # ----- paths ----------------------------------------------------------

    def test_double_slash_path_is_not_served(self):
        A = self.admin
        self.assertEqual(A._request_path("//evil.example/x?y=1"), "//evil.example/x")
        self.assertEqual(A._request_path("/sonos/?a=//b"), "/sonos/")
        self.assertEqual(A._request_path("http://10.0.0.2:8080/api/info?x"), "/api/info")
        self.assertEqual(A._request_path("*"), "*")
        A.set_remote_password("geheim123")
        # The router itself (newer Pythons already turn a leading "//"
        # into "/" before it gets here; the HomeServer's 3.9 may not).
        sent = []

        class _H:
            path = "//evil.example/"
            command = "GET"
            server = type("S", (), {"admin": None})()

            def _err(self, status, code, message):
                sent.append(status)
        h = _H()
        self.assertIsNone(A._AdminHandler._prepare(h))
        self.assertEqual(sent, [404])
        lm, req, stop = self._server()
        try:
            for p in ("//evil.example/", "//evil.example/sonos/"):
                st, body, _ = req("GET", p)
                self.assertNotEqual(st, 200)       # never the admin page
                self.assertNotIn(b"refreshPlayers", body)
            # Ordinary paths are unaffected.
            st, body, _ = req("GET", "/sonos/")
            self.assertEqual(st, 401)       # forwarded: login page
            self.assertIn(b"Log in", body)
        finally:
            stop()

    def test_page_script_never_takes_another_host_as_base(self):
        A = self.admin
        page = A._INDEX_HTML if hasattr(A, "_INDEX_HTML") else A._index_payload()[0].decode("utf-8")
        for src in (page, A._login_page()):
            self.assertIn("/^(\\/[\\w.~-]+)*$/.test(p)", src.replace("\\\\", "\\"))

    # ----- login brake ----------------------------------------------------

    def test_one_client_cannot_lock_out_another(self):
        A = self.admin
        A.set_remote_password("geheim123")
        for _ in range(A.LOGIN_FAIL_MAX):
            self.assertEqual(A.check_remote_password("fout", "203.0.113.5"), "bad")
        self.assertEqual(A.check_remote_password("geheim123", "203.0.113.5"), "locked")
        self.assertEqual(A.check_remote_password("geheim123", "198.51.100.7"), "ok")
        self.assertEqual(A.login_lock_state(), (A.LOGIN_FAIL_MAX, 0))

    def test_all_clients_together_hit_the_global_brake(self):
        A = self.admin
        A.set_remote_password("geheim123")
        for i in range(A.LOGIN_FAIL_MAX_GLOBAL):
            self.assertEqual(A.check_remote_password("fout", "203.0.113.%d" % i), "bad")
        self.assertEqual(A.check_remote_password("geheim123", "198.51.100.7"), "locked")
        n, locked_for = A.login_lock_state()
        self.assertEqual(n, A.LOGIN_FAIL_MAX_GLOBAL)
        self.assertGreater(locked_for, A.LOGIN_FAIL_WINDOW_S - 60)
        # A new password set on the LAN lets everybody in again.
        A.set_remote_password("nieuwgeheim1")
        self.assertEqual(A.login_lock_state(), (0, 0))
        self.assertEqual(A.check_remote_password("nieuwgeheim1", "198.51.100.7"), "ok")

    def test_login_brake_counts_the_forwarded_client(self):
        A = self.admin
        A.set_remote_password("geheim123")
        orig_delay = A.LOGIN_FAIL_DELAY_S
        A.LOGIN_FAIL_DELAY_S = 0
        lm, req, stop = self._server()
        try:
            bad = json.dumps({"password": "fout"})
            for _ in range(A.LOGIN_FAIL_MAX):
                st, _, _ = req("POST", "/sonos/login", bad,
                               {"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})
                self.assertEqual(st, 401)
            st, _, _ = req("POST", "/sonos/login", bad, {"X-Forwarded-For": "203.0.113.9"})
            self.assertEqual(st, 429)
            st, _, h = req("POST", "/sonos/login", json.dumps({"password": "geheim123"}),
                           {"X-Forwarded-For": "198.51.100.1"})
            self.assertEqual(st, 200)
            info = lm.api_get_remote_access()
            self.assertEqual(info["failedLogins"], A.LOGIN_FAIL_MAX)
            self.assertEqual(info["loginLockedFor"], 0)
        finally:
            A.LOGIN_FAIL_DELAY_S = orig_delay
            stop()

    # ----- bodies, cookies, logout ------------------------------------------

    def test_oversized_bodies_are_refused_before_reading(self):
        A = self.admin
        A.set_remote_password("geheim123")
        lm, req, stop = self._server()
        try:
            st, _, h = req("POST", "/login", headers={"Content-Type": "application/json"},
                           raw_len=A.LOGIN_MAX_BYTES + 1)
            self.assertEqual(st, 413)
            # LAN requests (no forwarding signal) need no login.
            lan = {"Content-Type": "application/json", "Host": "10.0.0.2:8080"}
            lm.server.admin.is_forwarded = lambda *a: False
            st, _, _ = req("POST", "/api/players", headers=lan, raw_len=A.JSON_MAX_BYTES + 1)
            self.assertEqual(st, 413)
            st, _, _ = req("PATCH", "/api/players/x", headers=lan, raw_len=A.JSON_MAX_BYTES + 1)
            self.assertEqual(st, 413)
            # A sound upload may be larger (base64 of up to 2 MB).
            big = json.dumps({"name": "x", "data": "A" * (A.JSON_MAX_BYTES + 10)})
            st, body, _ = req("POST", "/api/sounds", big, lan)
            self.assertNotEqual(st, 413, body)
        finally:
            stop()

    def test_session_cookie_is_scoped_to_the_base_path(self):
        A = self.admin
        A.set_remote_password("geheim123")
        lm, req, stop = self._server()
        try:
            good = json.dumps({"password": "geheim123"})
            st, _, h = req("POST", "/sonos/login", good)
            self.assertEqual(st, 200)
            self.assertIn("Path=/sonos/;", h["set-cookie"])
            # The HS stripped the prefix: the browser's path is unknown.
            st, _, h = req("POST", "/login", good)
            self.assertEqual(st, 200)
            self.assertIn("Path=/;", h["set-cookie"])
            cookie = h["set-cookie"].split(";")[0]
            # Logout needs JSON like every change...
            st, _, _ = req("POST", "/sonos/logout", "x",
                           {"Content-Type": "text/plain", "Cookie": cookie})
            self.assertEqual(st, 415)
            st, _, _ = req("GET", "/sonos/api/info", headers={"Cookie": cookie})
            self.assertEqual(st, 200)
            # ... and clears the cookie on both paths.
            st, _, h = req("POST", "/sonos/logout", "{}", {"Cookie": cookie})
            self.assertEqual(st, 200)
            paths = sorted(c.split("Path=")[1].split(";")[0] for c in h["set-cookie-all"])
            self.assertEqual(paths, ["/", "/sonos/"])
            st, _, _ = req("GET", "/sonos/api/info", headers={"Cookie": cookie})
            self.assertEqual(st, 401)
        finally:
            stop()

    def test_admin_page_cannot_be_framed_by_another_site(self):
        lm, req, stop = self._server()
        try:
            lm.server.admin.is_forwarded = lambda *a: False
            st, _, h = req("GET", "/", headers={"Host": "10.0.0.2:8080"})
            self.assertEqual(st, 200)
            self.assertEqual(h.get("x-frame-options"), "SAMEORIGIN")
            self.assertIn("frame-ancestors 'self'", h.get("content-security-policy", ""))
            st, _, h = req("GET", "/tile.html", headers={"Host": "10.0.0.2:8080"})
            self.assertEqual(st, 200)
            self.assertNotIn("x-frame-options", h)
        finally:
            stop()

    # ----- host names -----------------------------------------------------

    def test_host_list_refuses_a_whole_top_level_domain(self):
        A = self.admin
        self.assertEqual(A._parse_host_list(".nl, .school.nl, hs.school.nl, nl"),
                         [".school.nl", "hs.school.nl", "nl"])
        lm = A.LogicModule(StubFramework())
        lm._sync_async = lambda: None
        with self.assertRaises(ValueError):
            lm.api_set_remote_access({"allowedHosts": ".nl, hs.school.nl"})
        lm.api_set_remote_access({"allowedHosts": ".school.nl"})
        self.assertTrue(A.host_allowed("hs.school.nl"))
        self.assertFalse(A.host_allowed("attacker.nl"))

    def test_tile_output_escapes_the_host(self):
        A = self.admin
        frag = A._tile_fragment('http://a"onmouseover="x')
        self.assertNotIn('"onmouseover', frag)
        self.assertIn("&quot;onmouseover", frag)
        self.assertIsNone(A._admin_ui_location("a<b>"))
        self.assertIsNotNone(A._admin_ui_location("10.0.0.2:18080"))

    # ----- connections per address ------------------------------------------

    def test_admin_server_limits_connections_per_address(self):
        A = self.admin
        srv = A._BoundedHTTPServer.__new__(A._BoundedHTTPServer)
        srv._per_ip, srv._per_ip_lock = {}, threading.Lock()
        srv.admin = type("Adm", (), {"_lan_ip": "10.0.0.2"})()
        self.assertIsNone(srv._ip_key(("127.0.0.1", 1)))
        self.assertIsNone(srv._ip_key(("::ffff:10.0.0.2", 1)))
        key = srv._ip_key(("10.0.0.50", 1))
        self.assertEqual(key, "10.0.0.50")
        for _ in range(srv.PER_IP_MAX):
            self.assertTrue(srv._take_ip(key))
        self.assertFalse(srv._take_ip(key))
        self.assertTrue(srv._take_ip("10.0.0.51"))
        srv._give_ip(key)
        self.assertTrue(srv._take_ip(key))
        for _ in range(srv.PER_IP_MAX + 3):
            srv._give_ip(key)
        self.assertNotIn(key, srv._per_ip)

    def test_notify_listener_limits_connections_per_address(self):
        import socket as _socket
        P = self.player
        srv = P._BoundedNotifyServer(("127.0.0.1", 0), P._NotifyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        socks = []
        try:
            port = srv.server_address[1]
            for _ in range(srv.PER_IP_MAX):
                s = _socket.create_connection(("127.0.0.1", port), timeout=5)
                s.sendall(b"NOTIFY /upnp/x/av HTTP/1.1\r\n")     # never finished
                socks.append(s)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and srv._per_ip.get("127.0.0.1", 0) < srv.PER_IP_MAX:
                time.sleep(0.02)
            self.assertEqual(srv._per_ip.get("127.0.0.1"), srv.PER_IP_MAX)
            extra = _socket.create_connection(("127.0.0.1", port), timeout=5)
            socks.append(extra)
            extra.sendall(b"NOTIFY /upnp/x/av HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            self.assertEqual(extra.recv(100), b"")       # dropped, no answer
            self.assertGreaterEqual(srv.dropped_per_ip, 1)
        finally:
            for s in socks:
                s.close()
            srv.shutdown()
            srv.server_close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and srv._per_ip:
            time.sleep(0.02)
        self.assertEqual(srv._per_ip, {})


class _RawHttpServer:
    """A TCP server that runs ``script(conn, request_bytes)`` for every
    connection - for answers no real web server would send (trickled
    headers, endless bodies, zip bombs)."""

    def __init__(self, script):
        import socket as _socket
        self.script = script
        self.requests = []
        self.sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        self.sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, path="/x"):
        return "http://127.0.0.1:{}{}".format(self.port, path)

    def _accept(self):
        while not self.stopped:
            try:
                conn, _addr = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, _sep, rest = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                k, _c, v = line.partition(b":")
                if k.strip().lower() == b"content-length":
                    length = int(v.strip())
            while len(rest) < length:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                rest += chunk
            self.requests.append(head.decode("latin-1"))
            self.script(conn, head)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stopped = True
        self.sock.close()


def _answer_bytes(body, status="200 OK", headers=()):
    head = "HTTP/1.1 {}\r\nContent-Length: {}\r\n".format(status, len(body))
    for k, v in headers:
        head += "{}: {}\r\n".format(k, v)
    return head.encode("latin-1") + b"\r\n" + body


class TestHttpDeadline(unittest.TestCase):
    """Calls to the speakers have a total deadline - connect, headers
    and body - and a size cap. requests' timeout is per read only: a
    device sending a byte a second held a poll, the command queue or
    the discovery scan for as long as it kept sending."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_http")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_http")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_http")
        cls.mods = (cls.player, cls.admin, cls.sound)

    def _serve(self, script):
        srv = _RawHttpServer(script)
        self.addCleanup(srv.close)
        return srv

    def test_normal_answer(self):
        body = "<roomName>K\u00fcche</roomName>".encode("utf-8")
        srv = self._serve(lambda c, h: c.sendall(_answer_bytes(
            body, headers=[("Content-Type", "text/xml"), ("SID", "uuid:1")])))
        for mod in self.mods:
            r = mod._http("POST", srv.url("/MediaRenderer/x"), b"<e/>",
                          {"SOAPACTION": '"a#b"'}, timeout=2)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.text, "<roomName>K\u00fcche</roomName>")
            self.assertEqual(r.headers.get("sid"), "uuid:1")     # any case
        head = srv.requests[-1].lower()
        self.assertTrue(head.startswith("post /mediarenderer/x http/1.1"))
        self.assertIn("accept-encoding: identity", head)
        self.assertIn("soapaction: \"a#b\"", head)
        self.assertIn("content-length: 4", head)

    def test_trickled_headers_are_cut_at_the_deadline(self):
        def trickle(conn, head):
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            for _ in range(400):
                conn.sendall(b"X")
                time.sleep(0.02)
        srv = self._serve(trickle)
        for mod in self.mods:
            t0 = time.monotonic()
            self.assertIsNone(mod._http("GET", srv.url(), timeout=0.5, deadline_s=0.8))
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_trickled_body_is_cut_at_the_deadline(self):
        def trickle(conn, head):
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            for _ in range(400):
                conn.sendall(b"x")
                time.sleep(0.02)
        srv = self._serve(trickle)
        for mod in self.mods:
            t0 = time.monotonic()
            self.assertIsNone(mod._http("GET", srv.url(), timeout=0.5, deadline_s=0.8))
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_answer_without_length_that_never_ends_is_cut(self):
        def endless(conn, head):
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            for _ in range(400):
                conn.sendall(b"x" * 100)
                time.sleep(0.02)
        srv = self._serve(endless)
        t0 = time.monotonic()
        # Cut mid-body: never returned as if it were the whole answer.
        self.assertIsNone(self.player._http("GET", srv.url(), timeout=0.5, deadline_s=0.8))
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_oversized_and_compressed_answers(self):
        import gzip
        big = b"y" * (300 * 1024)
        bomb = gzip.compress(b"\0" * (64 * 1024 * 1024))
        small = gzip.compress(b"<a/>")
        answers = {
            "/big": _answer_bytes(big),
            "/bomb": _answer_bytes(bomb, headers=[("Content-Encoding", "gzip")]),
            "/small": _answer_bytes(small, headers=[("Content-Encoding", "gzip")]),
            "/br": _answer_bytes(b"x", headers=[("Content-Encoding", "br")]),
        }

        def script(conn, head):
            path = head.split(b" ")[1].decode()
            conn.sendall(answers[path])
        srv = self._serve(script)
        for mod in self.mods:
            self.assertIsNone(mod._http("GET", srv.url("/big"), max_bytes=256 * 1024))
            self.assertEqual(len(mod._http("GET", srv.url("/big")).content), len(big))
            self.assertIsNone(mod._http("GET", srv.url("/bomb"), max_bytes=4 * 1024 * 1024))
            self.assertEqual(mod._http("GET", srv.url("/small")).content, b"<a/>")
            self.assertIsNone(mod._http("GET", srv.url("/br")))

    def test_refused_and_bad_addresses(self):
        import socket as _socket
        s = _socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                       # nothing listens there now
        for mod in self.mods:
            self.assertIsNone(mod._http("GET", "http://127.0.0.1:{}/".format(port), timeout=1))
            self.assertIsNone(mod._http("GET", "https://127.0.0.1/"))
            self.assertIsNone(mod._http("GET", "http:///nohost"))
            self.assertIsNone(mod._http("GET", "http://[::1/"))

    def test_watchdog_cuts_and_then_goes_idle(self):
        P = self.player
        wd = P._HttpWatchdog()
        wd.IDLE_EXIT_S = 0.3
        shut = []

        class _Sock:
            def shutdown(self, how):
                shut.append(how)

        token = wd.watch(_Sock(), time.monotonic() + 0.05)
        kept = wd.watch(_Sock(), time.monotonic() + 30)
        time.sleep(0.3)
        self.assertTrue(wd.done(token))         # was cut
        self.assertFalse(wd.done(kept))         # finished in time
        self.assertEqual(len(shut), 1)
        deadline = time.monotonic() + 3
        while wd._thread is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(wd._thread)           # no thread while idle
        token = wd.watch(_Sock(), time.monotonic() + 0.05)
        time.sleep(0.3)
        self.assertTrue(wd.done(token))         # started again
        self.assertEqual(wd.cut_count, 2)

    def test_player_soap_and_subscribe_survive_a_trickling_speaker(self):
        P = self.player

        def trickle(conn, head):
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            for _ in range(400):
                conn.sendall(b"X")
                time.sleep(0.02)
        srv = self._serve(trickle)
        fw = StubFramework()
        lm = P.LogicModule(fw)
        lm._host = "127.0.0.1"
        lm._gate_host = lambda h: True
        lm._http_timeout_s = 0.4
        orig = P.SERVICE_PATHS["AVTransport"]
        url_port = srv.port
        orig_http = P._http
        # The speaker's port is 1400; point the call at the test server.
        P._http = lambda m, url, *a, **k: orig_http(
            m, url.replace(":1400", ":{}".format(url_port)), *a, **k)
        try:
            t0 = time.monotonic()
            ok, _b, err = lm._soap("AVTransport", "Play", P.ENV_PLAY)
            status, hdrs = lm._upnp("SUBSCRIBE", "/MediaRenderer/AVTransport/Event", {})
            self.assertLess(time.monotonic() - t0, 5.0)
        finally:
            P._http = orig_http
            P.SERVICE_PATHS["AVTransport"] = orig
        self.assertFalse(ok)
        self.assertEqual(err, "UNREACHABLE")
        self.assertIsNone(status)



class TestChaosRecovery(unittest.TestCase):
    """Found by driving the blocks against misbehaving speakers and
    registries: each must recover by itself, without a restart."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_chaos")
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_chaos")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_chaos")

    def setUp(self):
        with self.admin._registry_lock:
            self.admin._players.clear()
        self.addCleanup(self._clear_registry)

    def _clear_registry(self):
        with self.admin._registry_lock:
            self.admin._players.clear()

    def _register(self, name, ip, uuid=""):
        with self.admin._registry_lock:
            self.admin._players[name] = {
                "id": name, "name": name, "ip": ip, "mac": "", "uuid": uuid,
                "model": "", "source": "manual",
            }

    def _player(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    # ----- Command queue ----------------------------------------------

    def test_command_that_waited_too_long_is_dropped(self):
        """A speaker that hung for a minute must not get twenty stale
        presses carried out one after the other once it answers."""
        drops, overflow = [], []
        r = self.player._SerialRunner(lambda fn: fn(), "chaos-runner",
                                      on_drop=lambda: overflow.append(1),
                                      on_stale=lambda: drops.append(1))
        r.MAX_WAIT_S = 0.2
        gate = threading.Event()
        done = []
        r.submit(lambda: gate.wait(5))
        time.sleep(0.05)
        r.submit(lambda: done.append("pause"))
        r.submit(lambda: done.append("vol"), key="volume")
        time.sleep(0.35)
        gate.set()
        end = time.monotonic() + 3
        while r.pending() and time.monotonic() < end:
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(done, [])
        self.assertEqual(r.dropped, 2)
        self.assertEqual(len(drops), 2)
        self.assertEqual(overflow, [])
        # A fresh command runs normally afterwards.
        r.submit(lambda: done.append("play"))
        end = time.monotonic() + 3
        while not done and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(done, ["play"])

    # ----- Host no longer in the registry -----------------------------

    def test_player_host_removed_from_admin_goes_offline(self):
        """Speaker removed / renamed in the Admin: the block kept
        polling its last IP and showed whatever stands there now."""
        fw, lm = self._player()
        self._register("studio", "10.0.0.99")
        lm._host_spec = "studio"
        lm._host = "10.0.0.99"
        lm._callback_auto = False
        gated = []
        lm._check_host = lambda h: gated.append(h) or True
        lm._fetch_zone_name = lambda: ""
        lm._soap = lambda *a, **k: (False, "", "UNREACHABLE")
        lm._tick_work()
        self.assertEqual(lm._host, "10.0.0.99")
        self._clear_registry()
        # One miss is tolerated (a registry being reloaded) ...
        lm._tick_work()
        self.assertEqual(lm._host, "10.0.0.99")
        # ... two in a row mean it is gone.
        lm._tick_work()
        self.assertEqual(lm._host, "")
        self.assertEqual(fw.outputs["LastError"], b"NO_HOST_CONFIGURED")
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertEqual(len(gated), 2)
        # Back in the registry: it resumes.
        self._register("studio", "10.0.0.98")
        lm._tick_work()
        self.assertEqual(lm._host, "10.0.0.98")
        self.assertEqual(lm._unresolved_ticks, 0)

    def test_player_ip_host_is_never_cleared(self):
        fw, lm = self._player()
        lm._host_spec = "10.0.0.7"
        lm._host = "10.0.0.7"
        lm._callback_auto = False
        lm._check_host = lambda h: True
        lm._fetch_zone_name = lambda: ""
        lm._soap = lambda *a, **k: (False, "", "UNREACHABLE")
        for _ in range(3):
            lm._tick_work()
        self.assertEqual(lm._host, "10.0.0.7")

    def test_sound_host_removed_from_admin_goes_offline(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        self._register("tv", "10.0.0.77")
        lm._host_spec = "tv"
        lm._host = "10.0.0.77"
        lm._online = True
        posted = []
        lm._soap = lambda *a, **k: posted.append(a) or (False, "", "UNREACHABLE")
        lm._tick_work()
        self._clear_registry()
        lm._tick_work()
        self.assertEqual(lm._host, "10.0.0.77")
        lm._tick_work()
        self.assertEqual(lm._host, "")
        self.assertEqual(fw.outputs["LastError"], b"NO_HOST_CONFIGURED")
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertEqual(len(posted), 2)

    # ----- Identity re-check ------------------------------------------

    def test_player_rechecks_a_verified_address_after_a_while(self):
        """Two speakers swapping DHCP leases between two polls never
        look unreachable: the address must be checked again now and
        then, not only after an outage."""
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.50"
        udn = ["RINCON_AAAA"]
        fetched = []

        def fetch(*a):
            fetched.append(1)
            return "<root><UDN>uuid:{}</UDN></root>".format(udn[0])
        lm._fetch_device_xml = fetch
        self.assertTrue(lm._gate_host("10.0.0.50"))
        self.assertTrue(lm._gate_host("10.0.0.50"))
        self.assertEqual(len(fetched), 1)
        udn[0] = "RINCON_BBBB"
        lm._verified_at -= lm.REVERIFY_S + 1
        self.assertFalse(lm._gate_host("10.0.0.50"))
        self.assertEqual(len(fetched), 2)

    def test_sound_rechecks_a_verified_address_after_a_while(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.51"
        udn = ["RINCON_AAAA"]
        fetched = []
        lm._fetch_udn = lambda h: fetched.append(h) or udn[0]
        posts = []
        lm._post = lambda *a: posts.append(a[2]) or (True, "", "")
        self.assertTrue(lm._soap("RenderingControl", "GetBass", "")[0])
        self.assertTrue(lm._soap("RenderingControl", "GetBass", "")[0])
        self.assertEqual(len(fetched), 1)
        udn[0] = "RINCON_BBBB"
        lm._verified_at -= lm.REVERIFY_S + 1
        ok, _b, err = lm._soap("RenderingControl", "SetBass", "")
        self.assertFalse(ok)
        self.assertEqual(err, "HOST_IDENTITY_MISMATCH")
        self.assertEqual(posts, ["GetBass", "GetBass"])
        self.assertEqual(lm._host, "")

    # ----- Event subscriptions ----------------------------------------

    def _gena_player(self, answers):
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.60"
        lm._callback_base = "http://10.0.0.2:8081"
        lm._sub_callback_base = lm._callback_base
        calls = []

        def upnp(method, path, headers):
            calls.append((method, path, dict(headers)))
            return answers(method, headers)
        lm._upnp = upnp
        return fw, lm, calls

    def test_resubscribe_cancels_the_old_subscriptions(self):
        """Each Resubscribe press left one more pair of subscriptions
        on the speaker, sending events into the void until expiry."""
        n = [0]

        def answers(method, headers):
            if method == "UNSUBSCRIBE":
                return 200, {}
            n[0] += 1
            return 200, {"sid": "uuid:new-{}".format(n[0]), "timeout": "Second-1800"}
        fw, lm, calls = self._gena_player(answers)
        self._register("studio", "10.0.0.60", uuid="RINCON_AAAA")
        lm._sid_av, lm._sid_rc = "uuid:old-av", "uuid:old-rc"
        lm._sub_av_exp = lm._sub_rc_exp = time.monotonic() + 1000
        detached = []
        lm._run_detached = detached.append
        lm.on_calc(make_player_inputs(host="RINCON_AAAA",
                                      Resubscribe=StubSlot(1, changed=True)))
        self.assertEqual(len(detached), 1)
        detached[0]()
        unsub = [c[2]["SID"] for c in calls if c[0] == "UNSUBSCRIBE"]
        self.assertEqual(sorted(unsub), ["uuid:old-av", "uuid:old-rc"])
        self.assertEqual({lm._sid_av, lm._sid_rc}, {"uuid:new-1", "uuid:new-2"})
        fresh = [c for c in calls if c[0] == "SUBSCRIBE"]
        self.assertTrue(all("CALLBACK" in c[2] for c in fresh))

    def test_renewal_server_error_keeps_the_subscription(self):
        """A busy speaker (5xx) does not say the SID is unknown: a
        fresh SUBSCRIBE there left one more live subscription per
        failed renewal."""
        status = [503]

        def answers(method, headers):
            if "SID" in headers:
                return status[0], {}
            return 200, {"sid": "uuid:fresh", "timeout": "Second-1800"}
        fw, lm, calls = self._gena_player(answers)
        lm._sid_av = "uuid:keep"
        lm._sub_av_exp = time.monotonic() + 30      # renewal due, not expired
        lm._subscribe_or_renew("av", "AVTransport", "http://cb/av")
        self.assertEqual(lm._sid_av, "uuid:keep")
        self.assertEqual([c[0] for c in calls], ["SUBSCRIBE"])
        self.assertIn("SID", calls[0][2])
        # Still failing once it has expired: give up on it.
        lm._sub_av_exp = time.monotonic() - 1
        lm._subscribe_or_renew("av", "AVTransport", "http://cb/av")
        self.assertEqual(lm._sid_av, "uuid:fresh")
        # 412 (SID unknown, speaker rebooted): fresh one at once.
        status[0] = 412
        lm._sid_av = "uuid:gone"
        lm._sub_av_exp = time.monotonic() + 30
        lm._subscribe_or_renew("av", "AVTransport", "http://cb/av")
        self.assertEqual(lm._sid_av, "uuid:fresh")

    def test_poll_change_without_event_forces_a_renewal(self):
        """A speaker that rebooted between two polls forgot our
        subscriptions, while they looked valid here for up to half an
        hour: the room ran on polls only."""
        fw, lm = self._player()
        lm._sid_av, lm._sid_rc = "uuid:av", "uuid:rc"
        far = time.monotonic() + 1000
        lm._sub_av_exp = lm._sub_rc_exp = far
        t0 = time.monotonic()
        lm._check_events_alive("PLAYING", 20, False, t0)
        # Events reported the changes: nothing to do.
        lm._notify_av_at = lm._notify_rc_at = t0 + 1
        lm._check_events_alive("STOPPED", 25, False, t0 + 2)
        self.assertEqual((lm._renew_av_now, lm._renew_rc_now), (False, False))
        # Unchanged state, no events: nothing to do either.
        lm._check_events_alive("STOPPED", 25, False, t0 + 4)
        self.assertEqual((lm._renew_av_now, lm._renew_rc_now), (False, False))
        # Volume changed without an rc event: only rc is renewed.
        lm._check_events_alive("STOPPED", 30, False, t0 + 6)
        self.assertEqual((lm._renew_av_now, lm._renew_rc_now), (False, True))
        # State changed without an av event: av renewed too.
        lm._check_events_alive("PLAYING", 30, False, t0 + 8)
        self.assertTrue(lm._renew_av_now)
        # The expiry itself is left alone (see the 5xx test below).
        self.assertEqual((lm._sub_av_exp, lm._sub_rc_exp), (far, far))
        # The next tick renews both, and the flags are cleared.
        lm._host = "10.0.0.60"
        lm._host_spec = "RINCON_AAAA"
        lm._callback_base = lm._sub_callback_base = "http://10.0.0.2:8081"
        sent = []
        lm._upnp = lambda m, p, h: sent.append(dict(h)) or (
            200, {"sid": h.get("SID", ""), "timeout": "Second-1800"})
        lm._maintain_subscriptions()
        self.assertEqual(sorted(h["SID"] for h in sent), ["uuid:av", "uuid:rc"])
        self.assertEqual((lm._renew_av_now, lm._renew_rc_now), (False, False))

    def test_event_from_our_subscription_marks_it_alive(self):
        fw, lm = self._player()
        lm._sid_av = "uuid:av"
        lm._host = "10.0.0.60"
        lm._dispatch_notify("av", "<e:propertyset/>", sid="uuid:other")
        self.assertEqual(lm._notify_av_at, 0.0)
        lm._dispatch_notify("av", "<e:propertyset/>", sid="uuid:av")
        self.assertGreater(lm._notify_av_at, 0.0)

    # ----- PlaySound spam ---------------------------------------------

    def test_play_sound_requests_share_one_worker_latest_wins(self):
        """60 doorbell presses started 60 threads that each sent their
        clip; now one worker plays the newest request."""
        fw, lm = self._player()
        started = []
        lm._run_detached = started.append
        played = []
        lm._action_play_sound = played.append
        for i in range(1, 61):
            lm._request_sound(i)
        self.assertEqual(len(started), 1)
        started[0]()
        self.assertEqual(played, [60])
        self.assertFalse(lm._sound_worker_busy)
        # Idle again: the next press starts a worker.
        lm._request_sound(3)
        self.assertEqual(len(started), 2)

    def test_superseded_clip_sends_nothing_and_snapshot_is_restored(self):
        fw, lm = self._player()
        lm._host = "10.0.0.61"
        sent = []

        def soap(svc, action, env):
            sent.append(action)
            if action == "LoadAudioClip":
                return False, "", "UPnPError 401"
            return True, "", ""
        lm._soap = soap
        lm._snapshot_transport = lambda: {"currentUri": "x-rincon-mp3radio://r"}
        orig = self.player._admin_sound_record
        self.player._admin_sound_record = lambda *a, **k: {
            "url": "http://10.0.0.2/bell.mp3", "name": "bell"}
        self.addCleanup(setattr, self.player, "_admin_sound_record", orig)
        # A newer press is already waiting while this clip starts.
        lm._sound_request = 7
        lm._action_play_sound(1)
        self.assertEqual(sent, ["LoadAudioClip"])
        self.assertIsNotNone(lm._sound_snapshot)
        # The newer request then plays nothing (unknown sound): the
        # worker puts the radio back.
        restored = []
        lm._restore_transport = lambda snap, abort=None: restored.append(snap)
        lm._sound_request = None
        lm._sound_worker_busy = True
        lm._sound_worker()
        self.assertEqual(restored, [{"currentUri": "x-rincon-mp3radio://r"}])
        self.assertIsNone(lm._sound_snapshot)
        self.assertFalse(lm._sound_worker_busy)

    # ----- NaN / infinity telegrams -----------------------------------

    def test_player_ignores_nan_and_infinity(self):
        fw, lm = self._player()
        lm._host = "10.0.0.1"
        lm._last_volume = 30
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(key)
        merged = []
        lm._run_merged = lambda key, amount, make_fn: merged.append(amount)
        nan, inf = float("nan"), float("inf")
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(nan, changed=True)))
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(inf, changed=True)))
        self.assertEqual(queued, [])
        # A NaN VolStep must not break every later telegram.
        lm.on_calc(make_player_inputs(VolStep=StubSlot(nan, changed=True)))
        lm.on_calc(make_player_inputs(VolStep=StubSlot(nan),
                                      VolUp=StubSlot(1, changed=True)))
        lm.on_calc(make_player_inputs(VolStep=StubSlot(-inf),
                                      VolDown=StubSlot(1, changed=True)))
        self.assertEqual(merged, [2, -2])
        for name in ("StartRadio", "GroupPreset", "PlaySound"):
            lm.on_calc(make_player_inputs(**{name: StubSlot(nan, changed=True)}))
            lm.on_calc(make_player_inputs(**{name: StubSlot(inf, changed=True)}))
        lm.on_calc(make_player_inputs(SetVolume=StubSlot(40, changed=True)))
        self.assertEqual(queued, ["volume"])

    def test_sound_ignores_nan_and_infinity(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host = "10.0.0.5"
        queued = []
        lm._run_serial = lambda key, fn: queued.append(key)
        nan, inf = float("nan"), float("inf")
        for name in ("SetBass", "SetTreble", "SetGroupVolume",
                     "SetSurroundLevel", "SetSubGain"):
            lm.on_calc(make_sound_inputs(host="10.0.0.5",
                                         **{name: StubSlot(nan, changed=True)}))
            lm.on_calc(make_sound_inputs(host="10.0.0.5",
                                         **{name: StubSlot(-inf, changed=True)}))
        self.assertEqual(queued, [])
        # Sleep timer: infinity is no timer, not an exception.
        lm.on_calc(make_sound_inputs(host="10.0.0.5",
                                     SetSleepTimer=StubSlot(inf, changed=True)))
        self.assertEqual(queued, ["SetSleepTimer"])
        self.assertEqual(self.sound.minutes_to_duration(inf), "")
        lm.on_calc(make_sound_inputs(host="10.0.0.5",
                                     SetBass=StubSlot(3, changed=True)))
        self.assertEqual(queued, ["SetSleepTimer", "SetBass"])

    def test_admin_number_inputs_survive_nan_and_infinity(self):
        f = self.admin._int_input
        self.assertEqual(f(float("nan"), 300), 300)
        self.assertEqual(f(float("inf"), 300), 300)
        self.assertEqual(f(None, 4), 4)
        self.assertEqual(f(0, 4), 4)
        self.assertEqual(f("x", 4), 4)
        self.assertEqual(f(600.7, 300), 600)


class TestRound4bReviewFixes(unittest.TestCase):
    """Bugs a review found in the recovery code itself."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_r4b")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_r4b")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_r4b")

    def _player(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    def test_stale_drop_reaches_outputs_only_through_node_context(self):
        """The worker thread dropped stale commands and wrote outputs
        and the debug page itself - only node context may."""
        fw, lm = self._player()
        marshalled = []
        fw.run_in_context = lambda cb, params: marshalled.append(cb)
        lm._want_volume = 40
        lm._serial._on_stale()
        self.assertEqual(marshalled, [lm._note_cmd_dropped])
        self.assertEqual(fw.outputs, {})
        self.assertEqual(lm._want_volume, 40)

    def test_second_play_sound_press_does_not_wait_for_the_snapshot(self):
        """on_calc took the sound lock that the S1 fallback held for
        five SOAP calls: the second doorbell press stalled every logic
        module for as long as the speaker took to answer."""
        fw, lm = self._player()
        lm._host = "10.0.0.61"
        in_snapshot = threading.Event()

        def slow_snapshot():
            in_snapshot.set()
            time.sleep(0.6)
            return {"currentUri": "x-rincon-mp3radio://r"}
        lm._snapshot_transport = slow_snapshot
        lm._soap = lambda svc, action, env: (
            (False, "", "UPnPError 401") if action == "LoadAudioClip" else (True, "", ""))
        lm._wait_until_stopped = lambda timeout_s, abort: None
        lm._restore_transport = lambda snap, abort=None: None
        orig = self.player._admin_sound_record
        self.player._admin_sound_record = lambda *a, **k: {
            "url": "http://10.0.0.2/bell.mp3", "name": "bell"}
        self.addCleanup(setattr, self.player, "_admin_sound_record", orig)
        lm._run_detached = lambda fn: threading.Thread(target=fn, daemon=True).start()
        lm._request_sound(1)
        self.assertTrue(in_snapshot.wait(2))
        t0 = time.monotonic()
        lm._request_sound(2)
        self.assertLess(time.monotonic() - t0, 0.2)
        end = time.monotonic() + 5
        while lm._sound_worker_busy and time.monotonic() < end:
            time.sleep(0.02)
        self.assertFalse(lm._sound_worker_busy)
        self.assertIsNone(lm._sound_snapshot)

    def test_sound_worker_exit_never_starts_a_second_worker(self):
        """A press right as the worker finished made its cleanup start
        another worker next to the one the press started."""
        fw, lm = self._player()
        started = []
        lm._run_detached = started.append

        class HookLock(object):
            def __init__(self):
                self.lock = threading.Lock()
                self.hook = None

            def __enter__(self):
                self.lock.acquire()
                return self

            def __exit__(self, *exc):
                self.lock.release()
                hook, self.hook = self.hook, None
                if hook:
                    hook()
        lock = HookLock()
        lm._sound_lock = lock
        lm._sound_worker_busy = True
        # Right after the worker's last look at the queue, a press.
        lock.hook = lambda: lm._request_sound(5)
        lm._sound_worker()
        self.assertEqual(len(started), 1)
        self.assertTrue(lm._sound_worker_busy)
        self.assertEqual(lm._sound_request, 5)

    def test_failed_worker_start_leaves_play_sound_usable(self):
        fw, lm = self._player()

        def no_thread(fn):
            raise RuntimeError("can't start new thread")
        lm._run_detached = no_thread
        with self.assertRaises(RuntimeError):
            lm._request_sound(1)
        self.assertFalse(lm._sound_worker_busy)
        started = []
        lm._run_detached = started.append
        lm._request_sound(2)
        self.assertEqual(len(started), 1)

    def test_resubscribe_during_a_renewal_cancels_what_the_tick_holds(self):
        """A renewal in flight when Resubscribe was pressed put the old
        SID back; the worker then cancelled it on the speaker but kept
        it here - no events for up to 25 minutes."""
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.60"
        lm._callback_base = lm._sub_callback_base = "http://10.0.0.2:8081"
        n = [0]
        calls = []

        def upnp(method, path, headers):
            calls.append((method, dict(headers)))
            if method == "UNSUBSCRIBE":
                return 200, {}
            n[0] += 1
            return 200, {"sid": "uuid:new-{}".format(n[0]), "timeout": "Second-1800"}
        lm._upnp = upnp
        far = time.monotonic() + 1500
        lm._sid_av, lm._sid_rc = "uuid:old-av", "uuid:old-rc"
        lm._sub_av_exp = lm._sub_rc_exp = far
        old = (lm._sid_av, lm._sid_rc)
        lm._drop_subscriptions()                    # the press (on_calc)
        lm._sid_av, lm._sub_av_exp = "uuid:old-av", far    # renewal lands
        lm._sid_rc, lm._sub_rc_exp = "uuid:tick-rc", far   # tick made one
        lm._resubscribe_guarded(old)
        unsub = sorted(h["SID"] for m, h in calls if m == "UNSUBSCRIBE")
        self.assertEqual(unsub, ["uuid:old-av", "uuid:old-rc", "uuid:tick-rc"])
        self.assertEqual({lm._sid_av, lm._sid_rc}, {"uuid:new-1", "uuid:new-2"})

    def test_forced_renewal_answered_5xx_keeps_the_subscription(self):
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.60"
        lm._callback_base = lm._sub_callback_base = "http://10.0.0.2:8081"
        calls = []
        lm._upnp = lambda m, p, h: calls.append(dict(h)) or (503, {})
        far = time.monotonic() + 1500
        lm._sid_av, lm._sid_rc = "uuid:av", "uuid:rc"
        lm._sub_av_exp = lm._sub_rc_exp = far
        lm._renew_av_now = True                     # change without event
        lm._maintain_subscriptions()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get("SID"), "uuid:av")
        self.assertEqual(lm._sid_av, "uuid:av")
        self.assertEqual(lm._sub_av_exp, far)
        self.assertFalse(lm._renew_av_now)

    def test_watchdog_survives_a_failed_thread_start(self):
        for mod in (self.player, self.admin, self.sound):
            wd = mod._HttpWatchdog()
            real = mod.threading

            class NoStart(threading.Thread):
                def start(self):
                    raise RuntimeError("can't start new thread")
            mod.threading = types.SimpleNamespace(
                Thread=NoStart, Condition=real.Condition)
            try:
                tok = wd.watch(object(), time.monotonic() + 10)
            finally:
                mod.threading = real
            self.assertIsNone(wd._thread)
            self.assertFalse(wd.done(tok))
            tok = wd.watch(object(), time.monotonic() + 10)
            self.assertIsNotNone(wd._thread)
            self.assertFalse(wd.done(tok))


class TestChaosRetestFixes(unittest.TestCase):
    """Found when the chaos run was repeated on the recovery code."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_retest")
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_retest")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_retest")

    def _player(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    def test_player_poll_fails_at_the_first_unanswered_call(self):
        """Identity check due and no answer to the device description:
        the poll went on to the zone name and GetTransportInfo and
        waited out two more deadlines before Online dropped."""
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.70"
        lm._callback_auto = False
        lm._reachable = True
        lm._last_verified_host = "10.0.0.70"
        lm._verified_at = time.monotonic() - lm.REVERIFY_S - 1
        lm._fetch_device_xml = lambda *a: ""
        soap = []
        lm._soap = lambda *a, **k: soap.append(a[1]) or (False, "", "UNREACHABLE")
        lm._fetch_zone_name = lambda: soap.append("zone") or ""
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        lm._tick_work()
        self.assertEqual(soap, [])
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertFalse(lm._reachable)
        self.assertEqual(lm._last_verified_host, "")

    def test_sound_poll_fails_at_the_first_unanswered_call(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "10.0.0.71"         # an IP: no registry involved
        lm._uuid = "RINCON_AAAA"
        lm._host = "10.0.0.71"
        lm._online = True
        lm._fetch_udn = lambda h: ""
        posts = []
        lm._post = lambda *a: posts.append(a[2]) or (False, "", "UNREACHABLE")
        lm._tick_work()
        self.assertEqual(posts, [])
        self.assertEqual(fw.outputs["Online"], 0)
        # Another speaker at that address: error, still no poll.
        lm._fetch_udn = lambda h: "RINCON_BBBB"
        lm._tick_work()
        self.assertEqual(posts, [])
        self.assertEqual(fw.outputs["LastError"], b"HOST_IDENTITY_MISMATCH")

    def test_new_track_without_event_renews_av(self):
        """A playing speaker rarely changes state: after a restart its
        AV subscription stayed lost while track after track played."""
        fw, lm = self._player()
        lm._sid_av, lm._sid_rc = "uuid:av", "uuid:rc"
        t0 = time.monotonic()
        lm._check_events_alive("PLAYING", 20, False, t0, track=("x-sonos:1", "A", ""))
        lm._check_events_alive("PLAYING", 20, False, t0 + 2, track=None)
        self.assertFalse(lm._renew_av_now)
        lm._check_events_alive("PLAYING", 20, False, t0 + 4, track=("x-sonos:1", "A", ""))
        self.assertFalse(lm._renew_av_now)
        lm._check_events_alive("PLAYING", 20, False, t0 + 6, track=("x-sonos:2", "B", ""))
        self.assertTrue(lm._renew_av_now)
        self.assertFalse(lm._renew_rc_now)

    def test_unknown_subscription_renews_the_other_one_too(self):
        """A restarted speaker forgot both subscriptions; in a quiet
        room no poll ever showed the RenderingControl one was gone."""
        fw, lm = self._player()
        lm._host_spec = "RINCON_AAAA"
        lm._host = "10.0.0.72"
        lm._callback_base = lm._sub_callback_base = "http://10.0.0.2:8081"
        far = time.monotonic() + 1500
        lm._sid_av, lm._sid_rc = "uuid:av", "uuid:rc"
        lm._sub_av_exp = lm._sub_rc_exp = far
        calls = []

        def upnp(method, path, headers):
            calls.append((path, dict(headers)))
            if "SID" in headers:
                return 412, {}
            return 200, {"sid": "uuid:fresh-" + str(len(calls)), "timeout": "Second-1800"}
        lm._upnp = upnp
        lm._renew_av_now = True
        lm._maintain_subscriptions()
        self.assertTrue(lm._sid_av.startswith("uuid:fresh"))
        self.assertTrue(lm._sid_rc.startswith("uuid:fresh"))
        renewed = [h["SID"] for _p, h in calls if "SID" in h]
        self.assertEqual(renewed, ["uuid:av", "uuid:rc"])

    def test_watchdog_thread_restarts_after_dying(self):
        for mod in (self.player, self.admin, self.sound):
            wd = mod._HttpWatchdog()
            dead = threading.Thread(target=lambda: None)
            dead.start()
            dead.join()
            wd._thread = dead           # died without clearing itself
            tok = wd.watch(object(), time.monotonic() + 10)
            self.assertIsNot(wd._thread, dead)
            self.assertTrue(wd._thread.is_alive())
            self.assertFalse(wd.done(tok))

    def test_watchdog_stays_up_between_calls(self):
        """It ended at the first call to finish after a cut instead of
        after a minute without calls: a thread start per cut."""
        wd = self.player._HttpWatchdog()
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        tok = wd.watch(a, time.monotonic() + 0.05)
        time.sleep(0.3)
        self.assertTrue(wd.done(tok))           # it was cut
        first = wd._thread
        time.sleep(0.1)
        self.assertIs(wd._thread, first)
        self.assertTrue(first.is_alive())
        tok = wd.watch(b, time.monotonic() + 10)
        self.assertIs(wd._thread, first)
        self.assertFalse(wd.done(tok))


class TestMidPollHang(unittest.TestCase):
    """A speaker that answers the first read of a poll and then hangs:
    every later read waited out its own time limit (five reads, about
    80 s) while Online stayed 1."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_midpoll")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_midpoll")

    def _stub_http(self, mod, answers_first):
        calls = []
        ok_body = ("<s:Envelope><s:Body><u:R><CurrentTransportState>PLAYING"
                   "</CurrentTransportState><CurrentBass>3</CurrentBass>"
                   "</u:R></s:Body></s:Envelope>").encode("utf-8")

        def http(method, url, body=None, headers=None, **kw):
            action = (headers or {}).get("SOAPACTION", url)
            calls.append(action)
            if answers_first(action):
                return mod._HttpAnswer(200, {"Content-Type": "text/xml"}, ok_body)
            return None                 # cut off by the time limit
        orig = mod._http
        mod._http = http
        self.addCleanup(setattr, mod, "_http", orig)
        return calls

    def test_player_poll_stops_after_the_first_cut_read(self):
        P = self.player
        fw = StubFramework()
        lm = P.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "10.0.0.80"
        lm._host = "10.0.0.80"
        lm._callback_auto = False
        lm._callback_base = "http://10.0.0.2:8081"
        lm._check_host = lambda h: True
        lm._fetch_zone_name = lambda: ""
        subs = []
        lm._upnp = lambda *a: subs.append(a) or (None, {})
        calls = self._stub_http(P, lambda a: "GetTransportInfo" in a)
        lm._apply_status_poll(True, "PLAYING", 20, False, "", "")
        lm._tick_guarded()
        self.assertEqual(len(calls), 2)          # GetTransportInfo + one cut read
        self.assertEqual(fw.outputs["Online"], 0)
        self.assertFalse(lm._reachable)
        self.assertEqual(subs, [])
        # Commands outside the poll are not affected by it.
        lm._gate_host = lambda h: True
        ok, _b, err = lm._soap("AVTransport", "Play", P.ENV_PLAY)
        self.assertEqual(len(calls), 3)
        # The next poll starts afresh.
        lm._tick_guarded()
        self.assertEqual(len(calls), 5)

    def test_sound_poll_stops_after_the_first_cut_read(self):
        S = self.sound
        fw = StubFramework()
        lm = S.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec = "10.0.0.81"
        lm._host = "10.0.0.81"
        lm._online = True
        lm._check_host = lambda h: True
        calls = self._stub_http(S, lambda a: "GetBass" in a)
        lm._tick_guarded()
        self.assertEqual(len(calls), 2)          # GetBass + one cut read
        self.assertEqual(fw.outputs["Online"], 0)


class TestAdminPage(unittest.TestCase):
    """Structure of the admin page itself."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_page")
        cls.html = cls.admin.INDEX_HTML

    def test_ids_are_unique_and_index_links_resolve(self):
        """A section given the id of the player list (#players) made
        getElementById return the section, and the list stayed empty."""
        import re
        ids = re.findall(r'\sid="([^"]+)"', self.html)
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        self.assertEqual(dupes, [])
        links = re.findall(r'<a href="#([^"]+)"', self.html)
        self.assertGreaterEqual(len(links), 8)
        for target in links:
            self.assertIn(target, ids)

    def test_every_text_field_gets_the_page_style(self):
        """Fields without a type attribute fell outside the
        input[type=text] rule and showed in the browser's own style."""
        import re
        self.assertIn("input:not([type])", self.html)
        static = re.findall(r"<input\b[^>]*>", self.html.split("<script>")[0])
        for tag in static:
            self.assertRegex(tag, r'\stype="')

    def test_cloud_secret_is_not_shown_in_clear_text(self):
        self.assertIn('id="c-secret" type="password"', self.html)

    def test_header_shows_the_sonos_wordmark_inline(self):
        """The SONOS wordmark stands before the title, inline so it needs
        no request or login; the tile keeps its speaker icon."""
        import re
        self.assertNotIn("@@", self.html)
        header = re.search(r'<div class="header">(.*?)</div>', self.html, re.S).group(1)
        mark = self.admin._WORDMARK_HTML
        self.assertIn(mark, header)
        self.assertLess(header.index(mark), header.index("<h1>"))
        self.assertIn('aria-hidden="true"', mark)
        self.assertIn(">SONOS</span>", mark)
        self.assertTrue(self.admin._icon_svg().endswith(self.admin._SPEAKER_SVG))
        for page in (self.admin._login_page(), self.admin._remote_locked_page(),
                     self.admin._small_page("Not <found>", "x")):
            self.assertIn('<div class="hd">' + mark + "<h1>", page)
        self.assertIn("<h1>Not &lt;found&gt;</h1>", self.admin._small_page("Not <found>", "x"))

    def test_wordmark_is_text_that_sizes_its_own_box(self):
        """An SVG <text> in a fixed 24 px box was cut off at the bottom on
        Windows: the glyphs came out taller there. Plain text in a span
        has no fixed box to fall out of."""
        import re
        self.assertNotIn("<svg", self.admin._WORDMARK_HTML)
        for css in (self.html, self.admin._SMALL_PAGE_CSS):
            rules = re.findall(r"\.brand\s*\{([^}]*)\}", css)
            self.assertTrue(rules)
            for rule in rules:
                self.assertNotRegex(rule, r"(^|[;\s])(height|max-height|overflow)\s*:")

    def test_title_reads_admin_after_the_wordmark(self):
        """The wordmark already says SONOS, so the title shows "Admin";
        screen readers (which skip the wordmark) still hear "Sonos Admin"."""
        heading = '<h1><span class="vh">Sonos </span>Admin</h1>'
        self.assertIn(heading, self.html)
        self.assertIn(".vh {", self.html)
        for page in (self.admin._login_page(), self.admin._remote_locked_page()):
            self.assertIn(heading, page)
            self.assertIn(".vh{", page)
        self.assertIn("<title>Sonos Admin - Gira HomeServer</title>", self.html)


class TestRunningBlocks(unittest.TestCase):
    """The player cards show which speakers have a Sonos Player / Sound
    block in the project: the blocks report on every poll tick."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_blocks")
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_blocks")
        cls.sound = load_module(SOUND_PY, "sonos_sound_22002_blocks")

    def setUp(self):
        adm = self.admin
        with adm._blocks_lock:
            adm._blocks.clear()
        with adm._registry_lock:
            adm._players.clear()
            adm._players["RINCON_A"] = {"id": "RINCON_A", "name": "Kitchen",
                                        "uuid": "RINCON_A", "ip": "10.0.0.11",
                                        "mac": "", "presets": []}
            adm._players["RINCON_B"] = {"id": "RINCON_B", "name": "Living",
                                        "uuid": "RINCON_B", "ip": "10.0.0.12",
                                        "mac": "", "presets": []}

    def tearDown(self):
        with self.admin._registry_lock:
            self.admin._players.clear()
        with self.admin._blocks_lock:
            self.admin._blocks.clear()

    def _cards(self):
        r = self.admin.LogicModule(StubFramework()).api_list_players()
        return {p["id"]: p["blocks"] for p in r["players"]}

    def test_note_block_checks_its_input_and_never_raises(self):
        nb = self.admin.note_block
        self.assertFalse(nb("dimmer", "t1", "RINCON_A"))
        self.assertFalse(nb("player", "", "RINCON_A"))
        self.assertTrue(nb("player", "t1", "x" * 500, interval="soon"))
        self.assertTrue(nb("sound", "t2", object(), interval=float("nan")))
        self.assertTrue(nb("sound", "t3", None, interval=float("inf")))
        self.assertTrue(nb("player", "t4", "RINCON_A", interval=10 ** 9))
        e = self.admin._blocks
        self.assertEqual(len(e["player:t1"]["spec"]), 120)
        self.assertEqual(e["player:t1"]["interval"], 60)
        self.assertEqual(e["sound:t2"]["interval"], 60)
        self.assertEqual(e["sound:t3"]["spec"], "")
        self.assertEqual(e["player:t4"]["interval"], 86400)

    def test_cards_count_the_blocks_that_name_each_speaker(self):
        nb = self.admin.note_block
        nb("player", "p1", "RINCON_A")                     # by UUID
        nb("player", "p2", "kitchen")                       # by name, any case
        nb("sound", "s1", "10.0.0.12")                      # by IP
        nb("player", "p3", "", uuid="RINCON_B")             # verified UUID
        nb("player", "p4", "", host="10.0.0.12")            # the IP it uses
        self.assertEqual(self._cards(), {
            "RINCON_A": {"player": 2, "sound": 0},
            "RINCON_B": {"player": 2, "sound": 1},
        })
        # The same block reporting again is still one block.
        nb("player", "p1", "RINCON_A")
        self.assertEqual(self._cards()["RINCON_A"]["player"], 2)

    def test_card_lists_each_block_with_its_host(self):
        """The card names each block by its Host input as typed in the
        project, so the block can be found in Experte."""
        nb = self.admin.note_block
        nb("sound", "s1", "10.0.0.11")
        nb("player", "p2", "kitchen")
        nb("player", "p1", "RINCON_A")
        r = self.admin.LogicModule(StubFramework()).api_list_players()
        cards = {p["id"]: p["blockList"] for p in r["players"]}
        self.assertEqual(cards["RINCON_A"], [
            {"kind": "player", "host": "kitchen"},
            {"kind": "player", "host": "RINCON_A"},
            {"kind": "sound", "host": "10.0.0.11"},
        ])
        self.assertEqual(cards["RINCON_B"], [])
        # Bounded per card; the count stays complete.
        for i in range(self.admin.BLOCK_LIST_MAX + 5):
            nb("player", "x%d" % i, "Living")
        r = self.admin.LogicModule(StubFramework()).api_list_players()
        living = [p for p in r["players"] if p["id"] == "RINCON_B"][0]
        self.assertEqual(len(living["blockList"]), self.admin.BLOCK_LIST_MAX)
        self.assertEqual(living["blocks"]["player"], self.admin.BLOCK_LIST_MAX + 5)
        # The page escapes the Host values on the card too.
        js = self.admin.INDEX_HTML
        self.assertIn("function blockLine(", js)
        self.assertGreaterEqual(js.count("esc(b.host)"), 2)

    def test_speaker_without_a_block_shows_zero(self):
        self.admin.note_block("player", "p1", "RINCON_A")
        self.assertEqual(self._cards()["RINCON_B"], {"player": 0, "sound": 0})

    def test_unmatched_hosts_are_listed_under_diagnostics(self):
        nb = self.admin.note_block
        nb("player", "p1", "RINCON_A")
        nb("player", "p2", "kitchn")                         # typo
        nb("sound", "s1", "")                                # empty Host
        nb("player", "p3", "<b>x</b>")
        info = self.admin.LogicModule(StubFramework()).api_info()
        self.assertEqual(info["blockCount"], {"player": 3, "sound": 1})
        self.assertEqual(info["blocksUnmatched"], [
            {"kind": "player", "host": "<b>x</b>"},
            {"kind": "player", "host": "kitchn"},
            {"kind": "sound", "host": ""},
        ])
        # The page escapes the Host values it shows.
        self.assertIn("esc(b.host)", self.admin.INDEX_HTML)

    def test_a_removed_block_drops_out_after_missed_polls(self):
        nb = self.admin.note_block
        nb("player", "p1", "RINCON_A", interval=60)
        nb("player", "p2", "RINCON_A", interval=60)
        with self.admin._blocks_lock:
            # p2 stopped reporting: more than three polls + slack ago.
            self.admin._blocks["player:p2"]["seen"] -= self.admin._block_alive_s(60) + 1
            self.admin._blocks["player:p1"]["seen"] -= self.admin._block_alive_s(60) - 30
        self.assertEqual(self._cards()["RINCON_A"]["player"], 1)
        self.assertNotIn("player:p2", self.admin._blocks)

    def test_list_is_bounded(self):
        adm = self.admin
        orig = adm.BLOCKS_MAX
        adm.BLOCKS_MAX = 5
        try:
            for i in range(8):
                adm.note_block("player", "t%d" % i, "RINCON_A")
                with adm._blocks_lock:
                    adm._blocks["player:t%d" % i]["seen"] -= 8 - i   # t0 oldest
            self.assertLessEqual(len(adm._blocks), 5)
            self.assertIn("player:t7", adm._blocks)
            self.assertNotIn("player:t0", adm._blocks)
        finally:
            adm.BLOCKS_MAX = orig

    def test_player_block_reports_at_start_and_on_every_tick(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.on_init(make_player_inputs(host="RINCON_A"), {})
        lm._run_detached = lambda fn: None
        key = "player:" + lm._block_token
        e = self.admin._blocks[key]
        self.assertEqual((e["kind"], e["spec"]), ("player", "RINCON_A"))
        with self.admin._blocks_lock:
            e["seen"] -= 1000
        lm.on_timer(StubSlots({"Tick": StubSlot(1, changed=True), "Marquee": StubSlot(0)}))
        self.assertGreater(self.admin._blocks[key]["seen"], time.monotonic() - 5)
        self.assertEqual(self._cards()["RINCON_A"]["player"], 1)
        # Two blocks never share a token.
        other = self.player.LogicModule(StubFramework())
        self.assertNotEqual(other._block_token, lm._block_token)

    def test_sound_block_reports_at_start_and_on_every_tick(self):
        fw = StubFramework()
        lm = self.sound.LogicModule(fw)
        lm.on_init(make_sound_inputs(host="Living"), {})
        lm._run_threaded = lambda fn: None
        key = "sound:" + lm._block_token
        self.assertEqual(self.admin._blocks[key]["spec"], "Living")
        with self.admin._blocks_lock:
            self.admin._blocks[key]["seen"] -= 1000
        lm.on_timer(StubSlots({"Tick": StubSlot(1, changed=True)}))
        self.assertGreater(self.admin._blocks[key]["seen"], time.monotonic() - 5)
        self.assertEqual(self._cards()["RINCON_B"], {"player": 0, "sound": 1})

    def test_a_failing_admin_never_breaks_the_tick(self):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm._run_detached = lambda fn: None
        orig = self.admin.note_block
        self.admin.note_block = lambda *a, **k: 1 / 0
        try:
            lm.on_timer(StubSlots({"Tick": StubSlot(1, changed=True), "Marquee": StubSlot(0)}))
        finally:
            self.admin.note_block = orig
        self.assertIn("Tick", fw.timers)


def _xesc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class _FakeSpeaker:
    """A Sonos speaker as far as the alarm sees it: volume, mute, source
    and transport state, changed by the SOAP actions it gets."""

    RADIO = "x-sonosapi-stream:s24939?sid=254&flags=8224"
    RADIO_META = '<DIDL-Lite><item id="R:0/0/0"><dc:title>Radio 1</dc:title></item></DIDL-Lite>'

    def __init__(self, volume=20, mute=True, uri=RADIO, meta=RADIO_META,
                 state="PLAYING", unescape=None):
        self.volume, self.mute, self.uri, self.meta = volume, mute, uri, meta
        self.state = state
        self.track, self.rel = 1, "0:00:00"     # queue position
        self.limit = 100        # volume limit set in the Sonos app
        self.loads = True       # Play gets the clip going
        self.down = False
        self.fail = set()       # actions that answer with a SOAP fault
        self.calls = []
        self._unescape = unescape

    def soap(self, service, action, envelope, host=None):
        self.calls.append((action, envelope))
        if self.down:
            return False, "", "UNREACHABLE"
        if action in self.fail:
            return False, "", "UPNP_ERROR_402"

        def field(tag):
            m = re.search("<%s>(.*?)</%s>" % (tag, tag), envelope, re.S)
            return self._unescape(m.group(1)) if m else ""
        if action == "GetVolume":
            return True, "<CurrentVolume>%d</CurrentVolume>" % self.volume, ""
        if action == "GetMute":
            return True, "<CurrentMute>%d</CurrentMute>" % int(self.mute), ""
        if action == "GetMediaInfo":
            return True, ("<CurrentURI>%s</CurrentURI><CurrentURIMetaData>%s"
                          "</CurrentURIMetaData>" % (_xesc(self.uri), _xesc(self.meta))), ""
        if action == "GetTransportInfo":
            return True, "<CurrentTransportState>%s</CurrentTransportState>" % self.state, ""
        if action == "GetPositionInfo":
            return True, "<Track>%d</Track><RelTime>%s</RelTime>" % (self.track, self.rel), ""
        if action == "Seek":
            if field("Unit") == "TRACK_NR":
                self.track, self.rel = int(field("Target")), "0:00:00"
            elif not self.uri.startswith("x-rincon-queue:"):
                return False, "", "UPNP_ERROR_711"     # a stream cannot seek
            else:
                self.rel = field("Target")
            return True, "", ""
        if action == "BecomeCoordinatorOfStandaloneGroup":
            if self.uri.startswith("x-rincon:"):
                self.uri, self.meta, self.state = "x-rincon-queue:RINCON_AL1#0", "", "STOPPED"
        elif action == "SetAVTransportURI":
            self.uri, self.meta = field("CurrentURI"), field("CurrentURIMetaData")
            self.state = "STOPPED"
            self.track, self.rel = 1, "0:00:00"
        elif action == "Play":
            self.state = "PLAYING" if self.loads else "STOPPED"
        elif action == "Stop":
            self.state = "STOPPED"
            self.rel = "0:00:00"
        elif action == "SetVolume":
            self.volume = min(self.limit, int(field("DesiredVolume")))
        elif action == "SetMute":
            self.mute = field("DesiredMute") == "1"
        return True, "", ""

    def actions(self):
        return [a for a, _e in self.calls]

    def changes(self):
        return [a for a in self.actions() if not a.startswith("Get")]


class TestAlarm(unittest.TestCase):
    """Alarm input: while it is 1 the speaker plays the Admin's alarm
    sound over and over, out of its group, unmuted, at the alarm volume,
    and ignores every other command; at 0 it is put back as it was."""

    SPEC = "RINCON_AL1"
    CLIP = "/sounds/snd_w/slow-whoop.wav"

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.admin = load_module(ADMIN_PY, "sonos_admin_22001_alarm")
        cls.player = load_module(PLAYER_PY, "sonos_player_22000_alarm")

    def setUp(self):
        adm = self.admin
        self._defaults = dict(adm._player_defaults)
        self._ref = dict(adm._admin_instance_ref)
        self._grace = self.player.ALARM_START_GRACE_S
        with adm._registry_lock:
            adm._players.clear()
            adm._sounds.clear()
            adm._players[self.SPEC] = {"id": self.SPEC, "name": "Aula", "uuid": self.SPEC,
                                       "ip": "10.0.0.31", "mac": "", "presets": []}
            adm._players["RINCON_AL2"] = {"id": "RINCON_AL2", "name": "Gym", "uuid": "RINCON_AL2",
                                          "ip": "10.0.0.32", "mac": "", "presets": []}
            adm._sounds["snd_w"] = {"id": "snd_w", "name": "Slow whoop",
                                    "filename": "slow-whoop.wav", "mime": "audio/wav",
                                    "source": "uploaded", "size": 4, "_data": b"RIFF", "num": 1}
            adm._player_defaults["alarmSoundId"] = "snd_w"
            adm._player_defaults["alarmVolume"] = 60

        class _Live:
            listener_port = 8080
        adm._admin_instance_ref["instance"] = _Live()
        self.player._instances_by_host.clear()
        self.player._listener_started = True
        self.player._listener_port = 8081

    def tearDown(self):
        adm = self.admin
        self.player.ALARM_START_GRACE_S = self._grace
        with adm._registry_lock:
            adm._players.clear()
            adm._sounds.clear()
            adm._player_defaults.clear()
            adm._player_defaults.update(self._defaults)
        adm._admin_instance_ref.clear()
        adm._admin_instance_ref.update(self._ref)

    def _block(self, speaker=None):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        lm._host_spec, lm._host = self.SPEC, "10.0.0.31"
        sp = speaker or _FakeSpeaker()
        sp._unescape = self.player.unescape_xml
        lm._soap = sp.soap
        lm._resolve_uuid = lambda: self.SPEC
        lm._run_detached = lambda fn: lm._run_safely(fn)     # checks run inline
        return fw, lm, sp

    def _path(self, uri):
        return self.player._uri_path(uri)

    # --- taking the speaker over ---------------------------------------

    def test_alarm_takes_the_speaker_over(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=True, state="PLAYING"))
        lm._alarm_input(1)
        self.assertEqual(self._path(sp.uri), self.CLIP)
        self.assertEqual((sp.state, sp.volume, sp.mute), ("PLAYING", 60, False))
        self.assertIn("BecomeCoordinatorOfStandaloneGroup", sp.actions())
        # Put right, but not yet seen in order: AlarmActive waits.
        self.assertEqual(fw.outputs["AlarmActive"], 0)
        snap = lm._alarm_restore
        self.assertEqual((snap["volume"], snap["mute"], snap["uri"]),
                         (20, True, _FakeSpeaker.RADIO))
        self.assertEqual(snap["meta"], _FakeSpeaker.RADIO_META)
        self.assertEqual(json.loads(fw.stores["PersistedAlarm"].decode())["volume"], 20)
        self.assertEqual(fw.timers["Alarm"], self.player.ALARM_CHECK_S)
        # The next check finds everything in order and changes nothing.
        sp.calls.clear()
        lm._alarm_kick()
        self.assertEqual(sp.changes(), [])
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        self.assertEqual(fw._debug.fields["Alarm"], "on")

    def test_alarm_is_put_right_whatever_happens_to_it(self):
        self.player.ALARM_START_GRACE_S = 0
        fw, lm, sp = self._block()
        lm._alarm_input(1)
        lm._alarm_kick()
        cases = (
            ("the clip ended", lambda: setattr(sp, "state", "STOPPED"), "Play"),
            ("paused in the app", lambda: setattr(sp, "state", "PAUSED_PLAYBACK"), "Play"),
            ("other source", lambda: setattr(sp, "uri", _FakeSpeaker.RADIO), "SetAVTransportURI"),
            ("turned down", lambda: setattr(sp, "volume", 10), "SetVolume"),
            ("muted", lambda: setattr(sp, "mute", True), "SetMute"),
            ("grouped", lambda: setattr(lm, "_last_group_master", "RINCON_M"),
             "BecomeCoordinatorOfStandaloneGroup"),
        )
        for what, do, fix in cases:
            with self.subTest(what):
                sp.calls.clear()
                do()
                lm._alarm_kick()
                self.assertIn(fix, sp.changes())
                self.assertEqual((self._path(sp.uri), sp.state, sp.volume, sp.mute),
                                 (self.CLIP, "PLAYING", 60, False))
                # A restart is no fault: AlarmActive stays 1.
                self.assertEqual(fw.outputs["AlarmActive"], 1)

    def test_an_event_from_the_speaker_triggers_a_check(self):
        self.player.ALARM_START_GRACE_S = 0
        fw, lm, sp = self._block()
        lm._alarm_input(1)
        sp.calls.clear()
        sp.state = "STOPPED"
        lm._apply_notify_parsed({"state": "STOPPED"})
        self.assertIn("Play", sp.changes())

    def test_stopped_right_after_the_start_is_still_loading(self):
        fw, lm, sp = self._block()
        sp.loads = False        # the speaker never gets the file going
        lm._alarm_input(1)
        sp.calls.clear()
        lm._alarm_kick()
        self.assertNotIn("SetAVTransportURI", sp.actions())
        # Past the grace time it is started again; after three starts
        # without ever playing the integrator is told.
        self.player.ALARM_START_GRACE_S = 0
        lm._alarm_kick()
        lm._alarm_kick()
        self.assertEqual(sp.actions().count("SetAVTransportURI"), 2)
        self.assertEqual(fw.outputs["LastError"], b"ALARM_SOUND_NOT_PLAYING")
        self.assertEqual(fw.outputs["AlarmActive"], 0)

    def test_a_speaker_stuck_loading_gets_the_sound_again(self):
        self.player.ALARM_START_GRACE_S = 0
        fw, lm, sp = self._block()
        lm._alarm_input(1)
        sp.state = "TRANSITIONING"
        sp.calls.clear()
        lm._alarm_kick()
        lm._alarm_kick()
        self.assertNotIn("SetAVTransportURI", sp.actions())    # still loading
        g, since = lm._alarm_transition
        lm._alarm_transition = (g, since - self.player.ALARM_TRANSITION_MAX_S - 1)
        lm._alarm_kick()
        self.assertIn("SetAVTransportURI", sp.actions())
        self.assertEqual(sp.state, "PLAYING")

    def test_a_volume_the_speaker_keeps_lower_is_not_set_every_check(self):
        sp = _FakeSpeaker()
        sp.limit = 40           # volume limit in the Sonos app
        fw, lm, sp = self._block(sp)
        lm._alarm_input(1)
        self.assertEqual(sp.volume, 40)
        sp.calls.clear()
        lm._alarm_kick()
        self.assertNotIn("SetVolume", sp.actions())
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        # Once a minute it is tried again (the limit may be gone).
        g, kept, when = lm._alarm_vol_kept
        lm._alarm_vol_kept = (g, kept, when - self.player.ALARM_VOLUME_RETRY_S - 1)
        sp.limit = 100
        lm._alarm_kick()
        self.assertEqual(sp.volume, 60)

    def test_a_group_member_leaves_its_group(self):
        sp = _FakeSpeaker(uri="x-rincon:RINCON_MASTER", meta="")
        fw, lm, sp = self._block(sp)
        lm._last_group_master = "RINCON_MASTER"
        lm._alarm_input(1)
        self.assertIn("BecomeCoordinatorOfStandaloneGroup", sp.actions())
        self.assertEqual(lm._last_group_master, "")
        self.assertEqual(self._path(sp.uri), self.CLIP)

    # --- commands during the alarm -----------------------------------------

    def test_commands_are_ignored_while_the_alarm_is_on(self):
        fw, lm, sp = self._block()
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(fn)
        lm._run_merged = lambda *a, **k: queued.append(a)
        lm._request_sound = lambda idx: queued.append(idx)
        lm.on_calc(make_player_inputs(host=self.SPEC, Alarm=StubSlot(1, changed=True)))
        self.assertTrue(lm._alarm_on)
        lm.on_calc(make_player_inputs(
            host=self.SPEC, Alarm=StubSlot(1),
            Play=StubSlot(1, changed=True), SetVolume=StubSlot(5, changed=True),
            StartRadio=StubSlot(3, changed=True), PlaySound=StubSlot(2, changed=True),
            Ungroup=StubSlot(1, changed=True), PresetNextPrev=StubSlot(1, changed=True)))
        self.assertEqual(queued, [])
        self.assertEqual(fw._debug.counters["Commands ignored (alarm)"], 6)
        # Off again: commands work as before.
        lm.on_calc(make_player_inputs(host=self.SPEC, Alarm=StubSlot(0, changed=True)))
        lm.on_calc(make_player_inputs(host=self.SPEC, Play=StubSlot(1, changed=True)))
        self.assertEqual(len(queued), 1)

    def test_alarm_cancels_what_was_under_way(self):
        fw, lm, sp = self._block()
        v, g = lm._preset_version, lm._sound_gen
        lm._sound_request = 3
        lm._want_volume = 15
        lm._alarm_input(1)
        self.assertGreater(lm._preset_version, v)       # a preset half-way gives up
        self.assertGreater(lm._sound_gen, g)            # a clip does not restore
        self.assertIsNone(lm._sound_request)
        self.assertIsNone(lm._want_volume)

    # --- after the alarm -------------------------------------------------------

    def test_alarm_off_puts_the_speaker_back_without_playing(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=True))
        lm._alarm_input(1)
        lm._alarm_kick()
        sp.calls.clear()
        lm._alarm_input(0)
        self.assertEqual((sp.uri, sp.meta), (_FakeSpeaker.RADIO, _FakeSpeaker.RADIO_META))
        self.assertEqual(sp.state, "STOPPED")
        self.assertNotIn("Play", sp.actions())
        self.assertEqual((sp.volume, sp.mute), (20, True))
        self.assertIsNone(lm._alarm_restore)
        self.assertEqual(fw.stores["PersistedAlarm"], b"")
        self.assertEqual(fw.outputs["AlarmActive"], 0)
        self.assertEqual(fw._debug.fields["Alarm"], "off")

    def test_alarm_off_stops_the_sound_when_the_source_cannot_be_read(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20))
        lm._alarm_input(1)
        sp.fail.add("GetMediaInfo")
        lm._alarm_input(0)
        self.assertEqual(sp.state, "STOPPED")
        self.assertEqual(sp.uri, _FakeSpeaker.RADIO)
        self.assertEqual(sp.volume, 20)
        self.assertIsNone(lm._alarm_restore)

    def test_no_way_back_to_a_group_or_live_input(self):
        """A group join would join a group that may be playing, a TV or
        line-in input plays by itself: the speaker gets its own queue as
        source instead, so Play on it cannot bring the alarm back."""
        for uri in ("x-rincon:RINCON_MASTER", "x-sonos-htastream:RINCON_AL1:spdif", ""):
            with self.subTest(uri):
                fw, lm, sp = self._block(_FakeSpeaker(uri=uri, meta=""))
                lm._alarm_input(1)
                lm._alarm_input(0)
                self.assertEqual(sp.uri, "x-rincon-queue:RINCON_AL1#0")
                self.assertEqual(sp.state, "STOPPED")

    def test_without_an_alarm_sound_the_speaker_is_stopped_and_muted(self):
        with self.admin._registry_lock:
            self.admin._player_defaults["alarmSoundId"] = ""
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=False, state="PLAYING"))
        lm._alarm_input(1)
        self.assertEqual((sp.state, sp.mute, sp.volume, sp.uri),
                         ("STOPPED", True, 20, _FakeSpeaker.RADIO))
        self.assertEqual(fw.outputs["LastError"], b"ALARM_NO_SOUND")
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        sp.calls.clear()
        lm._alarm_input(0)
        self.assertFalse(sp.mute)
        self.assertNotIn("SetAVTransportURI", sp.actions())    # the music stays its source

    def test_an_unreachable_speaker_is_taken_over_when_it_answers(self):
        sp = _FakeSpeaker(volume=20)
        sp.down = True
        fw, lm, sp = self._block(sp)
        lm._alarm_input(1)
        self.assertIsNone(lm._alarm_restore)        # nothing read, nothing changed
        self.assertEqual(fw.outputs["LastError"], b"UNREACHABLE")
        sp.down = False
        lm._alarm_kick()
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        self.assertEqual(lm._alarm_restore["volume"], 20)
        sp.down = True
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 0)

    def test_a_second_alarm_before_the_restore_keeps_the_first_state(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20))
        lm._alarm_input(1)
        sp.down = True
        lm._alarm_input(0)                  # speaker gone: nothing put back yet
        self.assertEqual(lm._alarm_restore["volume"], 20)
        # Restore retries: every 5 s for a minute, then every minute.
        for _ in range(self.player.ALARM_RESTORE_FAST_TRIES):
            lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(0),
                                   "Alarm": StubSlot(1, changed=True)}))
        self.assertEqual(fw.timers["Alarm"], self.player.ALARM_RESTORE_SLOW_S)
        sp.down = False
        lm._alarm_input(1)                  # the speaker still plays at 60
        lm._alarm_input(0)
        self.assertEqual(sp.volume, 20)

    def test_restore_gives_up_after_a_day(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20))
        lm._alarm_input(1)
        sp.down = True
        lm._alarm_input(0)
        lm._alarm_restore_since -= self.player.ALARM_RESTORE_GIVE_UP_S + 1
        lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(0),
                               "Alarm": StubSlot(1, changed=True)}))
        self.assertIsNone(lm._alarm_restore)
        self.assertEqual(fw.stores["PersistedAlarm"], b"")
        self.assertEqual(fw.outputs["LastError"], b"ALARM_RESTORE_FAILED")

    # --- restarts ------------------------------------------------------------

    def _restarted(self, stored, alarm, speaker):
        fw = StubFramework()
        lm = self.player.LogicModule(fw)
        sp = speaker
        sp._unescape = self.player.unescape_xml
        lm._soap = sp.soap
        lm._resolve_uuid = lambda: self.SPEC
        lm._run_detached = lambda fn: lm._run_safely(fn)
        store = StubSlots({"PersistedAlarm": StubSlot(stored)})
        lm.on_init(make_player_inputs(host=self.SPEC, Alarm=StubSlot(alarm)), store)
        return fw, lm

    def test_restart_during_the_alarm_keeps_the_state_from_before(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20))
        lm._alarm_input(1)
        stored = fw.stores["PersistedAlarm"]
        fw2, lm2 = self._restarted(stored, 1, sp)       # speaker still at 60
        self.assertTrue(lm2._alarm_on)
        self.assertEqual(lm2._alarm_restore["volume"], 20)
        self.assertEqual(self._path(sp.uri), self.CLIP)
        lm2._alarm_input(0)
        self.assertEqual(sp.volume, 20)

    def test_restart_after_the_alarm_ended_puts_the_speaker_back(self):
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=True))
        lm._alarm_input(1)
        stored = fw.stores["PersistedAlarm"]
        fw2, lm2 = self._restarted(stored, 0, sp)
        self.assertFalse(lm2._alarm_on)
        self.assertIsNone(lm2._alarm_restore)
        self.assertEqual((sp.volume, sp.mute, sp.uri), (20, True, _FakeSpeaker.RADIO))
        self.assertEqual(fw2.stores["PersistedAlarm"], b"")

    def test_a_kept_state_of_another_speaker_is_dropped(self):
        stored = json.dumps({"spec": "RINCON_OTHER", "volume": 5}).encode()
        sp = _FakeSpeaker(volume=33)
        fw, lm = self._restarted(stored, 0, sp)
        self.assertIsNone(lm._alarm_restore)
        self.assertEqual(fw.stores["PersistedAlarm"], b"")
        self.assertEqual(sp.volume, 33)
        for junk in (b"{not json", b"[1,2]", b""):
            fw, lm = self._restarted(junk, 0, _FakeSpeaker())
            self.assertIsNone(lm._alarm_restore)

    # --- one check at a time ---------------------------------------------

    def test_a_running_check_is_not_doubled(self):
        fw, lm, sp = self._block()
        started = []
        lm._run_detached = lambda fn: started.append(fn)
        lm._alarm_input(1)
        lm._alarm_kick()
        lm._alarm_kick()
        self.assertEqual(len(started), 1)
        started[0]()                    # ends, and runs once more
        self.assertEqual(len(started), 2)
        started[1]()
        self.assertEqual(len(started), 2)
        # A check stuck past ALARM_PASS_STUCK_S no longer blocks.
        lm._alarm_kick()
        self.assertEqual(len(started), 3)
        lm._alarm_busy_since -= self.player.ALARM_PASS_STUCK_S + 1
        lm._alarm_kick()
        self.assertEqual(len(started), 4)
        started[2]()                    # the stuck one ends late: no effect
        self.assertIsNotNone(lm._alarm_token)

    def test_alarm_timer_runs_only_while_needed(self):
        fw, lm, sp = self._block()
        lm._alarm_input(0)
        self.assertNotIn("Alarm", fw.timers)
        lm._alarm_input(1)
        self.assertEqual(fw.timers.pop("Alarm"), self.player.ALARM_CHECK_S)
        lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(0),
                               "Alarm": StubSlot(1, changed=True)}))
        self.assertEqual(fw.timers.pop("Alarm"), self.player.ALARM_CHECK_S)
        lm._alarm_input(0)              # put back at once
        lm.on_timer(StubSlots({"Tick": StubSlot(0), "Marquee": StubSlot(0),
                               "Alarm": StubSlot(1, changed=True)}))
        self.assertNotIn("Alarm", fw.timers)

    # --- drill and test message -------------------------------------------

    DRILL = "/sounds/snd_d/drill.wav"
    TEST = "/sounds/snd_t/test.wav"

    def _drill_and_test_sounds(self, drill=True, test=True):
        adm = self.admin
        with adm._registry_lock:
            for sid, name, num, on in (("snd_d", "drill", 2, drill), ("snd_t", "test", 3, test)):
                adm._sounds[sid] = {"id": sid, "name": name, "filename": name + ".wav",
                                    "mime": "audio/wav", "source": "uploaded", "size": 4,
                                    "_data": b"RIFF", "num": num}
                adm._player_defaults[name + "SoundId"] = sid if on else ""

    def test_alarm_wins_over_a_drill_and_a_drill_over_a_test(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=True))
        lm._alarm_input(1, 3)
        self.assertEqual(self._path(sp.uri), self.TEST)
        self.assertEqual((sp.state, sp.volume, sp.mute), ("PLAYING", 60, False))
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        self.assertEqual(fw._debug.fields["Alarm"], "test")
        lm._alarm_input(1, 2)                       # a drill: its own sound
        self.assertEqual(self._path(sp.uri), self.DRILL)
        lm._alarm_input(1, 1)                       # the real alarm: at once
        self.assertEqual(self._path(sp.uri), self.CLIP)
        self.assertEqual(fw.outputs["AlarmActive"], 0)   # until seen playing
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        self.assertEqual(fw._debug.fields["Alarm"], "on")
        # The drill or test going off changes nothing while the alarm is on.
        sp.calls.clear()
        lm._alarm_input(0, 3)
        lm._alarm_input(0, 2)
        self.assertEqual(sp.changes(), [])
        self.assertEqual(self._path(sp.uri), self.CLIP)
        # The state kept is the one from before the test, not a sound.
        self.assertEqual((lm._alarm_restore["volume"], lm._alarm_restore["uri"]),
                         (20, _FakeSpeaker.RADIO))
        lm._alarm_input(0, 1)
        self.assertEqual((sp.uri, sp.state, sp.volume, sp.mute),
                         (_FakeSpeaker.RADIO, "STOPPED", 20, True))
        self.assertEqual(fw._debug.fields["Alarm"], "off")

    def test_alarm_off_falls_back_to_a_test_still_on(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(_FakeSpeaker(volume=20))
        lm._alarm_input(1, 3)
        lm._alarm_input(1, 1)
        lm._alarm_input(0, 1)
        self.assertTrue(lm._alarm_on)
        self.assertEqual(self._path(sp.uri), self.TEST)
        self.assertEqual(sp.volume, 60)
        lm._alarm_input(0, 3)
        self.assertEqual(sp.volume, 20)
        self.assertFalse(lm._alarm_on)

    def test_drill_without_a_sound_plays_the_alarm_sound_a_test_none(self):
        self._drill_and_test_sounds(drill=False, test=False)
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=False))
        lm._alarm_input(1, 2)
        self.assertEqual(self._path(sp.uri), self.CLIP)
        lm._alarm_input(0, 2)
        lm._alarm_input(1, 3)                       # no test sound: silent
        self.assertEqual((sp.state, sp.mute), ("STOPPED", True))
        self.assertEqual(fw.outputs["LastError"], b"ALARM_NO_SOUND")
        lm._alarm_input(0, 3)
        self.assertEqual(sp.mute, False)

    def test_a_lost_alarm_sound_plays_the_built_in_whoop(self):
        """The chosen sound's file is gone (a restart, a firmware update):
        the Admin's built-in slow whoop sounds instead, LastError says
        why; a test message without its sound only stops and mutes."""
        with self.admin._registry_lock:
            self.admin._sounds["snd_w"]["missing"] = True
            self.admin._sounds["snd_w"]["_data"] = b""
        fw, lm, sp = self._block()
        lm._alarm_input(1)
        self.assertEqual(self._path(sp.uri), "/sounds/builtin_whoop/slow-whoop.wav")
        self.assertEqual((sp.state, sp.volume, sp.mute), ("PLAYING", 60, False))
        self.assertEqual(fw.outputs["LastError"], b"ALARM_SOUND_NOT_FOUND")
        lm._alarm_kick()
        self.assertEqual(fw.outputs["AlarmActive"], 1)
        lm._alarm_input(0)
        with self.admin._registry_lock:
            self.admin._player_defaults["testSoundId"] = "snd_w"
        fw, lm, sp = self._block(_FakeSpeaker(state="PLAYING", mute=False))
        lm._alarm_input(1, 3)
        self.assertEqual((sp.state, sp.mute), ("STOPPED", True))
        self.assertEqual(fw.outputs["LastError"], b"ALARM_SOUND_NOT_FOUND")

    def test_the_kept_state_stays_below_what_a_store_keeps(self):
        """A store keeps 10,000 bytes across a restart: metadata full of
        non-ASCII titles (escaped six-fold in JSON) is dropped first."""
        meta = "<DIDL-Lite><dc:title>" + "\u00e9\u00e8\u00ea" * 600 + "</dc:title></DIDL-Lite>"
        fw, lm, sp = self._block(_FakeSpeaker(meta=meta[:4900]))
        lm._alarm_input(1)
        stored = fw.stores["PersistedAlarm"]
        self.assertLessEqual(len(stored), 9000)
        kept = json.loads(stored.decode())
        self.assertEqual((kept["meta"], kept["uri"], kept["volume"]), ("", _FakeSpeaker.RADIO, 20))
        self.assertEqual(lm._alarm_restore["meta"], meta[:4900])     # still in memory

    # --- after a test message the music goes on --------------------------

    QUEUE = "x-rincon-queue:RINCON_AL1#0"

    def _playing_queue(self, **kw):
        sp = _FakeSpeaker(volume=20, mute=False, uri=self.QUEUE, meta="", state="PLAYING", **kw)
        sp.track, sp.rel = 4, "0:01:23"
        return sp

    def test_after_a_test_message_the_music_goes_on(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1, 3)
        self.assertEqual(self._path(sp.uri), self.TEST)
        self.assertEqual(json.loads(fw.stores["PersistedAlarm"].decode())["worst"], 3)
        snap = lm._alarm_restore
        self.assertEqual((snap["state"], snap["track"], snap["rel"]), ("PLAYING", 4, "0:01:23"))
        lm._alarm_kick()
        sp.calls.clear()
        lm._alarm_input(0, 3)
        self.assertEqual((sp.uri, sp.track, sp.rel, sp.state), (self.QUEUE, 4, "0:01:23", "PLAYING"))
        self.assertEqual((sp.volume, sp.mute), (20, False))
        changes = sp.changes()
        self.assertEqual(changes[0], "SetAVTransportURI")
        # Play comes last, after the volume is back: no burst at 60.
        self.assertEqual(changes[-1], "Play")
        self.assertLess(changes.index("SetVolume"), changes.index("Play"))
        self.assertIsNone(lm._alarm_restore)
        self.assertEqual(lm._alarm_worst, 0)
        self.assertEqual(fw.stores["PersistedAlarm"], b"")
        self.assertEqual(fw._debug.fields["Alarm"], "off")

    def test_radio_goes_on_and_a_paused_speaker_stays_paused(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(_FakeSpeaker(volume=20, mute=False, state="PLAYING"))
        lm._alarm_input(1, 3)
        lm._alarm_input(0, 3)
        self.assertEqual((sp.uri, sp.meta, sp.state), (_FakeSpeaker.RADIO, _FakeSpeaker.RADIO_META, "PLAYING"))
        self.assertNotIn("Seek", sp.actions())            # nothing to seek in a stream
        for state in ("PAUSED_PLAYBACK", "STOPPED"):
            with self.subTest(state):
                fw, lm, sp = self._block(self._playing_queue())
                sp.state = state
                lm._alarm_input(1, 3)
                lm._alarm_input(0, 3)
                self.assertEqual((sp.uri, sp.track, sp.state), (self.QUEUE, 4, "STOPPED"))
                self.assertNotIn("Play", sp.changes()[-1:])

    def test_after_an_alarm_or_drill_the_speakers_stay_silent(self):
        """Also an alarm or a drill that came during the test: afterwards
        the building is being evacuated, no music."""
        self._drill_and_test_sounds()
        for steps in (((1, 1), (0, 1)), ((1, 2), (0, 2)), ((1, 3), (1, 1), (0, 1), (0, 3)),
                      ((1, 3), (1, 2), (0, 2), (0, 3))):
            with self.subTest(steps):
                fw, lm, sp = self._block(self._playing_queue())
                for value, mode in steps:
                    lm._alarm_input(value, mode)
                self.assertFalse(lm._alarm_on)
                self.assertEqual((sp.uri, sp.state, sp.volume), (self.QUEUE, "STOPPED", 20))
                self.assertIsNone(lm._alarm_restore)
                self.assertEqual(lm._alarm_worst, 0)
        # The next test after that resumes again.
        lm._alarm_input(1, 3)
        sp.state = "PLAYING"
        lm._alarm_restore["state"] = "PLAYING"
        lm._alarm_input(0, 3)
        self.assertEqual(sp.state, "PLAYING")

    def test_a_group_member_goes_back_into_its_group_after_a_test(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(_FakeSpeaker(uri="x-rincon:RINCON_MASTER", meta="", state="PLAYING"))
        lm._alarm_input(1, 3)
        self.assertEqual(self._path(sp.uri), self.TEST)
        lm._alarm_input(0, 3)
        self.assertEqual(sp.uri, "x-rincon:RINCON_MASTER")
        self.assertNotIn("Play", sp.changes()[-3:])     # it plays what its group plays
        # The group's coordinator gone: its own queue, silent.
        fw, lm, sp = self._block(_FakeSpeaker(uri="x-rincon:RINCON_GONE", meta="", state="PLAYING"))
        lm._alarm_input(1, 3)
        sp.fail.add("SetAVTransportURI")
        lm._alarm_input(0, 3)
        self.assertNotIn("Play", sp.actions()[-3:])
        self.assertIsNone(lm._alarm_restore)

    def test_a_test_without_a_sound_plays_on_where_it_was(self):
        self._drill_and_test_sounds(test=False)
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1, 3)
        self.assertEqual((sp.state, sp.mute, sp.uri), ("STOPPED", True, self.QUEUE))
        sp.calls.clear()
        lm._alarm_input(0, 3)
        self.assertNotIn("SetAVTransportURI", sp.actions())
        self.assertEqual((sp.state, sp.mute, sp.track, sp.rel), ("PLAYING", False, 4, "0:01:23"))
        changes = sp.changes()
        self.assertLess(changes.index("SetMute"), changes.index("Play"))

    def test_a_doorbell_clip_before_the_test_does_not_play_again(self):
        self._drill_and_test_sounds()
        bell = "http://10.0.0.5:8080/sounds/snd_b/bell.mp3"
        fw, lm, sp = self._block(_FakeSpeaker(uri=bell, meta="", state="PLAYING"))
        lm._alarm_input(1, 3)
        lm._alarm_input(0, 3)
        self.assertEqual(sp.state, "STOPPED")
        self.assertNotIn("Play", sp.actions()[-2:])

    # --- after an alarm or drill: silent, or play on -------------------

    def _resume_press(self, lm):
        lm.on_calc(make_player_inputs(host=self.SPEC, AlarmResume=StubSlot(1, changed=True)))

    def test_after_an_alarm_the_admin_can_let_the_music_play_on(self):
        self._drill_and_test_sounds()
        for after, kind in (("resume", 1), ("resume", 2), ("silent", 1)):
            with self.subTest(after=after, kind=kind):
                with self.admin._registry_lock:
                    self.admin._player_defaults["alarmAfter"] = after
                fw, lm, sp = self._block(self._playing_queue())
                lm._alarm_input(1, kind)
                lm._alarm_input(0, kind)
                if after == "resume":
                    self.assertEqual((sp.uri, sp.track, sp.rel, sp.state, sp.volume),
                                     (self.QUEUE, 4, "0:01:23", "PLAYING", 20))
                else:       # the queue back without playing (AlarmResume plays it on)
                    self.assertEqual((sp.uri, sp.state, sp.volume), (self.QUEUE, "STOPPED", 20))
        with self.admin._registry_lock:
            self.admin._player_defaults["alarmAfter"] = "silent"

    def test_alarm_resume_plays_on_what_was_playing(self):
        """Left silent after the alarm: a 1 on AlarmResume (a button)
        brings the music back as after a test message - the source, the
        track and position in a queue - at the volume already restored."""
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1)
        lm._alarm_input(0)
        self.assertEqual((sp.state, sp.track), ("STOPPED", 1))     # the queue back, from the start
        sp.volume = 25                                             # turned up after the alarm
        sp.calls.clear()
        self._resume_press(lm)
        self.assertEqual((sp.uri, sp.track, sp.rel, sp.state, sp.volume),
                         (self.QUEUE, 4, "0:01:23", "PLAYING", 25))
        self.assertNotIn("SetVolume", sp.actions())
        self.assertEqual(fw._debug.fields["Alarm"], "off (played on)")
        # Once: a second press does nothing.
        sp.state, sp.calls[:] = "STOPPED", []
        self._resume_press(lm)
        self.assertEqual(sp.changes(), [])
        self.assertEqual(fw._debug.fields["Alarm"], "off (nothing to play on)")

    def test_alarm_resume_brings_a_group_member_back(self):
        fw, lm, sp = self._block(_FakeSpeaker(uri="x-rincon:RINCON_MASTER", meta="", state="PLAYING"))
        lm._alarm_input(1)
        lm._alarm_input(0)
        self.assertEqual(sp.uri, "x-rincon-queue:RINCON_AL1#0")
        self._resume_press(lm)
        self.assertEqual(sp.uri, "x-rincon:RINCON_MASTER")
        self.assertNotIn("Play", sp.actions()[-2:])

    def test_alarm_resume_is_ignored_during_an_alarm_and_after_a_day(self):
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1)
        sp.calls.clear()
        self._resume_press(lm)
        self.assertNotIn("Play", sp.actions())
        self.assertEqual(self._path(sp.uri), self.CLIP)
        lm._alarm_input(0)
        lm._alarm_resumable = (lm._alarm_resumable[0],
                               lm._alarm_resumable[1] - self.player.ALARM_RESUME_KEEP_S - 1)
        sp.calls.clear()
        self._resume_press(lm)
        self.assertEqual(sp.changes(), [])
        # Paused before the alarm: nothing to play on.
        fw, lm, sp = self._block(self._playing_queue())
        sp.state = "PAUSED_PLAYBACK"
        lm._alarm_input(1)
        lm._alarm_input(0)
        self.assertIsNone(lm._alarm_resumable)
        # A new alarm replaces what could be played on.
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1)
        lm._alarm_input(0)
        self.assertIsNotNone(lm._alarm_resumable)
        lm._alarm_input(1)
        self.assertIsNone(lm._alarm_resumable)

    def test_alarm_resume_while_the_speaker_is_still_being_put_back(self):
        sp = self._playing_queue()
        fw, lm, sp = self._block(sp)
        lm._alarm_input(1)
        sp.down = True
        lm._alarm_input(0)
        self.assertIsNotNone(lm._alarm_restore)          # waiting for the speaker
        self._resume_press(lm)
        self.assertTrue(lm._alarm_resume_wanted)
        sp.down = False
        lm._alarm_on_timer()
        self.assertEqual((sp.uri, sp.track, sp.state, sp.volume), (self.QUEUE, 4, "PLAYING", 20))
        self.assertIsNone(lm._alarm_restore)
        self.assertFalse(lm._alarm_resume_wanted)

    def test_admin_alarm_after_setting(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm._sync_async = lambda: None
        self.assertEqual(adm._player_defaults["alarmAfter"], "silent")
        self.assertEqual(adm.get_alarm_settings()["after"], "silent")
        self.assertEqual(adm.get_alarm_settings(None, "test")["after"], "resume")
        with self.assertRaises(ValueError):
            lm.api_set_player_defaults({"alarmAfter": "loud", "alarmVolume": 90})
        self.assertEqual(adm._player_defaults["alarmVolume"], 60)          # nothing applied
        lm.api_set_player_defaults({"alarmAfter": "resume"})
        self.assertEqual(adm.get_alarm_settings(None, "drill")["after"], "resume")
        fw = StubFramework()
        lm2 = adm.LogicModule(fw)
        lm2._persist()
        self.assertEqual(saved_registry(adm, fw.stores)["defaults"]["alarmAfter"], "resume")
        with adm._registry_lock:
            adm._player_defaults["alarmAfter"] = "silent"
        lm2._load_persisted(_HsStore(fw.stores))
        self.assertEqual(adm._player_defaults["alarmAfter"], "resume")
        with adm._registry_lock:
            adm._player_defaults["alarmAfter"] = "silent"

    def test_a_restart_remembers_whether_it_was_only_a_test(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1, 3)
        stored = fw.stores["PersistedAlarm"]
        fw2, lm2 = self._restarted(stored, 0, sp)       # the test ended while the HS was down
        self.assertEqual((sp.uri, sp.track, sp.state, sp.volume), (self.QUEUE, 4, "PLAYING", 20))
        # An alarm on top of the test, then a restart: silent.
        fw, lm, sp = self._block(self._playing_queue())
        lm._alarm_input(1, 3)
        lm._alarm_input(1, 1)
        stored = fw.stores["PersistedAlarm"]
        self.assertEqual(json.loads(stored.decode())["worst"], 1)
        fw2, lm2 = self._restarted(stored, 0, sp)
        self.assertEqual((sp.uri, sp.state), (self.QUEUE, "STOPPED"))
        # Kept by an older version (no "worst"): silent too.
        old = json.loads(stored.decode())
        del old["worst"]
        sp = self._playing_queue()
        fw2, lm2 = self._restarted(json.dumps(old).encode(), 0, sp)
        self.assertNotIn("Play", sp.actions())

    def test_drill_and_test_inputs_on_the_block(self):
        self._drill_and_test_sounds()
        fw, lm, sp = self._block()
        lm.on_calc(make_player_inputs(host=self.SPEC, AlarmTest=StubSlot(1, changed=True)))
        self.assertEqual(self._path(sp.uri), self.TEST)
        # Two at once: one switch, to the one that wins.
        lm.on_calc(make_player_inputs(host=self.SPEC, AlarmTest=StubSlot(0, changed=True),
                                      AlarmDrill=StubSlot(1, changed=True)))
        self.assertEqual(self._path(sp.uri), self.DRILL)
        self.assertEqual(lm._alarm_mode, 2)
        # Commands are ignored during a drill too.
        queued = []
        lm._run_control_threaded = lambda fn, key=None: queued.append(fn)
        lm.on_calc(make_player_inputs(host=self.SPEC, AlarmDrill=StubSlot(1),
                                      Play=StubSlot(1, changed=True)))
        self.assertEqual(queued, [])
        # A restart during the drill sounds the drill right away.
        stored = fw.stores["PersistedAlarm"]
        fw2 = StubFramework()
        lm2 = self.player.LogicModule(fw2)
        lm2._soap, lm2._resolve_uuid = sp.soap, (lambda: self.SPEC)
        lm2._run_detached = lambda fn: lm2._run_safely(fn)
        sp.uri, sp.state = _FakeSpeaker.RADIO, "PLAYING"
        lm2.on_init(make_player_inputs(host=self.SPEC, AlarmDrill=StubSlot(1)),
                    StubSlots({"PersistedAlarm": StubSlot(stored)}))
        self.assertEqual(lm2._alarm_mode, 2)
        self.assertEqual(self._path(sp.uri), self.DRILL)

    def test_an_admin_without_drill_and_test_sounds(self):
        """A new Player block with an Admin from before 1.1.22."""
        calls = []

        class _OldAdmin:
            @staticmethod
            def get_alarm_settings(spec=None):
                calls.append(spec)
                return {"volume": 70, "soundId": "", "soundIndex": 0, "soundName": ""}
        orig = self.player._admin_modules
        self.player._admin_modules = lambda spec: [_OldAdmin]
        try:
            get = self.player._admin_alarm_settings
            self.assertEqual(get(self.SPEC, None, "alarm")["volume"], 70)
            self.assertEqual(get(self.SPEC, None, "drill")["volume"], 70)
            self.assertIsNone(get(self.SPEC, None, "test"))
        finally:
            self.player._admin_modules = orig
        self.assertEqual(calls, [self.SPEC, self.SPEC])

    # --- Admin -------------------------------------------------------------

    def test_admin_drill_and_test_sounds(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm._sync_async = lambda: None
        get = adm.get_alarm_settings
        self._drill_and_test_sounds(drill=False, test=False)
        self.assertEqual(get(self.SPEC, "drill")["soundId"], "snd_w")     # the alarm sound
        self.assertEqual(get(self.SPEC, "test")["soundIndex"], 0)
        self.assertEqual(get(self.SPEC, "bogus")["soundId"], "snd_w")
        lm.api_set_player_defaults({"drillSoundId": "snd_d", "testSoundId": "snd_t"})
        self.assertEqual(get(self.SPEC, "drill")["soundIndex"], 2)
        self.assertEqual(get(self.SPEC, "test")["soundName"], "test")
        lm.api_update_player(self.SPEC, {"alarmVolume": "85"})
        self.assertEqual(get(self.SPEC, "test")["volume"], 85)
        with self.assertRaises(ValueError):
            lm.api_set_player_defaults({"testSoundId": "snd_gone"})
        self.assertEqual(adm._player_defaults["testSoundId"], "snd_t")
        lm.api_remove_sound("snd_d")
        self.assertEqual(adm._player_defaults["drillSoundId"], "")
        self.assertEqual(get(self.SPEC, "drill")["soundId"], "snd_w")
        lm.api_remove_sound("snd_t")
        self.assertEqual(get(self.SPEC, "test")["soundId"], "")
        self.assertEqual(adm._player_defaults["alarmSoundId"], "snd_w")

    def test_admin_alarm_settings(self):
        adm = self.admin
        lm = adm.LogicModule(StubFramework())
        lm._sync_async = lambda: None
        get = adm.get_alarm_settings
        self.assertEqual(get(self.SPEC), {"volume": 60, "soundId": "snd_w", "fallback": False,
                                          "soundIndex": 1, "soundName": "Slow whoop", "after": "silent"})
        lm.api_set_player_defaults({"alarmVolume": 150})
        self.assertEqual(get(self.SPEC)["volume"], 100)
        lm.api_set_player_defaults({"alarmVolume": 0})
        self.assertEqual(get(self.SPEC)["volume"], adm.ALARM_VOLUME_DEFAULT)
        # A sound that is not there is refused, and nothing else changes.
        with self.assertRaises(ValueError):
            lm.api_set_player_defaults({"pollInterval": 99, "alarmSoundId": "snd_gone"})
        self.assertNotEqual(adm._player_defaults["pollInterval"], 99)
        # One room louder.
        lm.api_update_player(self.SPEC, {"alarmVolume": "85"})
        self.assertEqual(get(self.SPEC)["volume"], 85)
        self.assertEqual(get("RINCON_AL2")["volume"], 60)
        lm.api_update_player(self.SPEC, {"alarmVolume": 500})
        self.assertEqual(get(self.SPEC)["volume"], 100)
        lm.api_update_player(self.SPEC, {"alarmVolume": ""})
        self.assertNotIn("alarmVolume", adm._players[self.SPEC])
        # Removing the alarm sound leaves no dangling reference.
        lm.api_remove_sound("snd_w")
        self.assertEqual(get(self.SPEC)["soundId"], "")
        self.assertEqual(get(self.SPEC)["soundIndex"], 0)
        self.assertEqual(get(None)["volume"], 60)

    def test_admin_alarm_settings_survive_a_restart(self):
        adm = self.admin
        fw = StubFramework()
        lm = adm.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        with adm._registry_lock:
            adm._player_defaults["alarmVolume"] = 77
            adm._player_defaults["drillSoundId"] = "snd_w"
            adm._player_defaults["testSoundId"] = "snd_w"
        lm._persist()
        with adm._registry_lock:
            adm._player_defaults["alarmSoundId"] = ""
            adm._player_defaults["alarmVolume"] = 60
            adm._player_defaults["drillSoundId"] = adm._player_defaults["testSoundId"] = ""

        class _Slot:
            def __init__(self, v): self.value = v

        class _Store(dict):
            def __getitem__(self, k): return _Slot(fw.stores.get(k, b""))
        lm._load_persisted(_Store())
        self.assertEqual(adm._player_defaults["alarmSoundId"], "snd_w")
        self.assertEqual(adm._player_defaults["alarmVolume"], 77)
        self.assertEqual(adm._player_defaults["drillSoundId"], "snd_w")
        self.assertEqual(adm._player_defaults["testSoundId"], "snd_w")

    def test_admin_page_has_the_alarm_section(self):
        html = self.admin.INDEX_HTML
        for needle in ('href="#alarm-section"', 'id="alarm-section"', 'id="al-sound"',
                       'id="al-vol"', 'id="al-save"', 'data-field="alarmVolume"',
                       "Not a certified evacuation system", "/^(pd-|al-|c-|ra-hosts$)/",
                       "This is the alarm sound.", 'id="al-drill"', 'id="al-test"',
                       "drillSoundId: document", "testSoundId:  document",
                       "This is the drill sound.", "This is the test sound.",
                       "<code>AlarmDrill</code>"):
            self.assertIn(needle, html)

    def test_alarm_input_and_output_come_last(self):
        """New inputs / outputs go at the end: Experte numbers them in
        order, and wiring of an updated block must not shift."""
        cfg = json.loads((ROOT / "projects" / "sonos_player_hsl3" / "config.json").read_text())
        mod = cfg["module"]
        self.assertEqual([i["identifier"] for i in mod["inputs"][-5:]],
                         ["VolStep", "Alarm", "AlarmDrill", "AlarmTest", "AlarmResume"])
        self.assertEqual([key for _m, key, _k in self.player.ALARM_INPUTS],
                         ["Alarm", "AlarmDrill", "AlarmTest"])
        self.assertEqual(mod["outputs"][-1]["identifier"], "AlarmActive")
        self.assertEqual(mod["outputs"][-2]["identifier"], "Subscribed")
        self.assertIn("PersistedAlarm", [s["identifier"] for s in mod["stores"]])
        self.assertIn("Alarm", [t["identifier"] for t in mod["timers"]])
        for tr in mod["translations"]:
            self.assertEqual(len(tr["translation_inputs"]), len(mod["inputs"]))
            self.assertEqual(len(tr["translation_outputs"]), len(mod["outputs"]))

    @unittest.skipUnless(FFMPEG, "ffmpeg decodes the MP3")
    def test_slow_whoop_file_fits_the_sounds_library(self):
        path = ROOT / "sounds" / "slow-whoop-nen2575.mp3"
        data = path.read_bytes()
        self.assertLessEqual(len(data), self.admin.MAX_SOUND_BYTES)
        self.assertEqual(self.admin._sniff_audio_mime(data), "audio/mpeg")
        rate = 22050
        s = decode_mp3(path, rate)
        n = len(s)
        self.assertEqual(n, 32 * rate)          # exact: the LAME header drops the padding

        def freq(a, b):
            seg = s[int(a * rate):int(b * rate)]
            return sum(1 for i in range(1, len(seg)) if seg[i - 1] < 0 <= seg[i]) / (b - a)
        # 500 Hz rising to 1200 Hz in 3.5 s, then 0.5 s of silence; every 4 s.
        for start in (0.0, 4.0, 28.0):
            self.assertAlmostEqual(freq(start + 0.05, start + 0.15), 520, delta=15)
            self.assertAlmostEqual(freq(start + 3.35, start + 3.45), 1180, delta=15)
            self.assertLess(max(abs(x) for x in s[int((start + 3.55) * rate):int((start + 3.95) * rate)]), 330)
        self.assertLess(max(abs(x) for x in s), 0.85 * 32767)   # 0.8 plus a little MP3 overshoot

        # Square wave like an electronic sounder: odd harmonics at 1/k
        # (3rd -9.5 dB, 5th -14 dB), hardly any even ones. A pure sine
        # sounds flat next to a real sounder.
        import cmath

        def level(k, t0=1.0, win=0.04):
            f0 = 500 + 200 * (t0 + win / 2)     # the sweep's frequency mid-window
            seg = s[int(t0 * rate):int(t0 * rate) + int(win * rate)]
            return abs(sum(v * cmath.exp(-2j * math.pi * k * f0 * i / rate)
                           for i, v in enumerate(seg)))
        fund = level(1)
        db = {k: 20 * math.log10(level(k) / fund) for k in (2, 3, 5)}
        self.assertAlmostEqual(db[3], -9.5, delta=2)
        self.assertAlmostEqual(db[5], -14, delta=2)
        self.assertLess(db[2], -30)

    @unittest.skipUnless(FFMPEG, "ffmpeg decodes the MP3")
    def test_slow_whoop_file_is_what_the_script_writes(self):
        """The MP3 in the repo is scripts/make_slow_whoop.py with its
        defaults: the same samples, give or take what MP3 changes."""
        import tempfile
        spec = importlib.util.spec_from_file_location(
            "make_slow_whoop", ROOT / "scripts" / "make_slow_whoop.py")
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        self.assertEqual(gen.DEFAULT_OUT, ROOT / "sounds" / "slow-whoop-nen2575.mp3")
        want = gen.one_cycle() * 8
        got = decode_mp3(gen.DEFAULT_OUT)
        self.assertEqual(len(got), len(want))
        err = sum((a - b) ** 2 for a, b in zip(want, got))
        self.assertGreater(10 * math.log10(sum(a * a for a in want) / err), 20)
        with tempfile.TemporaryDirectory() as tmp:
            out, size = gen.write(Path(tmp) / "w.mp3")
            self.assertEqual(size, out.stat().st_size)
            self.assertLessEqual(size, self.admin.MAX_SOUND_BYTES)
            self.assertEqual(len(decode_mp3(out)), len(want))
            # 32 s does not fit as WAV any more: the Admin takes 1 MB.
            with self.assertRaises(ValueError) as cm:
                gen.write(Path(tmp) / "w.wav")
            self.assertIn("write .mp3", str(cm.exception))
            self.assertFalse((Path(tmp) / "w.wav").exists())
            out, size = gen.write(Path(tmp) / "short.wav", cycles=5)
            self.assertEqual(size, 5 * 4 * gen.RATE * 2 + 44)
        with self.assertRaises(ValueError):
            gen.one_cycle("triangle")


class _HsStore(dict):
    """The stores as a HomeServer gives them back after a restart: each
    value cut to its first 10,000 bytes (measured on the owner's
    HomeServer: set_store takes more without an error)."""

    def __init__(self, stores, keep=10000):
        dict.__init__(self, {k: (v[:keep] if isinstance(v, bytes) else v) for k, v in stores.items()})

    def __getitem__(self, k):
        return StubSlot(dict.get(self, k, b""))


class TestStorageOnTheHomeServer(unittest.TestCase):
    """The registry in two banks of stores below 10,000 bytes each, the
    sounds as files, the built-in slow whoop."""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault("requests", _make_requests_stub())
        cls.adm = load_module(ADMIN_PY, "sonos_admin_22001_storage")

    def setUp(self):
        adm = self.adm
        self._saved = {k: dict(getattr(adm, k)) for k in ("_players", "_stations", "_groups", "_sounds",
                                                          "_player_defaults")}
        with adm._registry_lock:
            for k in ("_players", "_stations", "_groups", "_sounds"):
                getattr(adm, k).clear()

    def tearDown(self):
        adm = self.adm
        with adm._registry_lock:
            for k, v in self._saved.items():
                getattr(adm, k).clear()
                getattr(adm, k).update(v)

    def _admin(self):
        fw = StubFramework()
        lm = self.adm.LogicModule(fw)
        lm.debug = fw.create_debug_section()
        return fw, lm

    def _restart(self, stores, keep=10000):
        """A new Admin block loading what the HomeServer kept."""
        adm = self.adm
        with adm._registry_lock:
            for k in ("_players", "_stations", "_groups", "_sounds"):
                getattr(adm, k).clear()
        fw, lm = self._admin()
        fw.stores.update(stores)
        lm._persist_blocked = True
        lm._load_persisted(_HsStore(stores, keep))
        if not lm._envelope_corrupt:
            lm._seed_persist_cache()
            lm._persist_blocked = False
        adm._ensure_builtin_sounds()
        lm._check_sounds()
        return fw, lm

    def _school(self, n=120):
        """n speakers with a household token each (it hardly packs: about
        100 bytes per speaker in the stores, so 120 take two pieces)."""
        adm = self.adm
        rnd = __import__("random").Random(n)
        with adm._registry_lock:
            for i in range(n):
                pid = "RINCON_%012X01400" % (0x5CAA00000000 + i)
                adm._players[pid] = {"id": pid, "uuid": pid, "ip": "10.20.%d.%d" % (i // 200, i % 200 + 10),
                                     "mac": "", "name": "", "zoneName": "Lokaal %d" % i, "model": "Era 100",
                                     "source": "ssdp", "token": "%064x" % rnd.getrandbits(256)}
            for k in range(30):
                adm._stations["s%d" % k] = {"id": "s%d" % k, "name": "Station %d" % k,
                                            "uri": "x-sonosapi-stream:s%d?sid=254" % k,
                                            "metadata": "<DIDL-Lite><item><dc:title>Station %d</dc:title>"
                                                        "</item></DIDL-Lite>" % k}

    def _upload(self, lm, name, data):
        return lm.api_add_sound({"name": name, "filename": name + ".mp3",
                                 "data_b64": base64.b64encode(data).decode()})["sound"]["id"]

    # --- the registry in banks -------------------------------------------

    def test_a_school_registry_survives_a_restart(self):
        """120 speakers and 30 stations: about 30 KB of JSON, three times
        what one store keeps. Packed into one bank of stores below 9,000
        bytes it comes back whole."""
        self._school()
        fw, lm = self._admin()
        lm._persist()
        raw = lm._persist_snapshot()
        self.assertGreater(len(raw), 20000)
        self.assertTrue(all(len(v) <= 9000 for v in fw.stores.values()))
        fw2, lm2 = self._restart(fw.stores)
        self.assertFalse(lm2._envelope_corrupt)
        self.assertEqual(len(self.adm._players), 120)
        self.assertEqual(len(self.adm._stations), 30)
        # What 1.1.24 wrote (one JSON store) did not: cut at 10,000 bytes.
        fw3, lm3 = self._restart({"PersistedRegistry": raw.encode()})
        self.assertTrue(lm3._envelope_corrupt)

    def test_banks_take_turns_and_keep_the_save_before(self):
        adm = self.adm
        self._school(120)                               # two pieces per save
        fw, lm = self._admin()
        lm._persist()                                   # save 1 in bank B
        with adm._registry_lock:
            adm._players["RINCON_5CAA0000000001400"]["zoneName"] = "Aula"
        # Save 2 into bank A fails after its first store.
        orig, calls = fw.set_store, []

        def flaky(key, value):
            calls.append(key)
            if len(calls) == 2:
                raise IOError("flash error")
            orig(key, value)
        fw.set_store = flaky
        lm._persist()
        self.assertEqual(fw.outputs["LastError"], b"PERSIST_FAILED: registry")
        fw2, lm2 = self._restart(fw.stores)
        self.assertEqual((lm2._sb_gen, lm2._sb_bank), (1, 1))      # save 1, bank B
        self.assertEqual(adm._players["RINCON_5CAA0000000001400"]["zoneName"], "Lokaal 0")
        # The next save goes into bank A again, as save 2.
        lm2._persist(user_change=True)
        with adm._registry_lock:
            adm._players["RINCON_5CAA0000000001400"]["zoneName"] = "Aula"
        lm2._persist()
        self.assertEqual((lm2._sb_gen, lm2._sb_bank), (2, 0))
        fw3, lm3 = self._restart(fw2.stores)
        self.assertEqual(adm._players["RINCON_5CAA0000000001400"]["zoneName"], "Aula")

    def test_a_save_kept_only_in_part_falls_back_to_the_one_before(self):
        adm = self.adm
        self._school(120)
        fw, lm = self._admin()
        lm._persist()                                   # save 1, bank B
        with adm._registry_lock:
            adm._players["RINCON_5CAA0000000001400"]["zoneName"] = "Aula"
        lm._persist()                                   # save 2, bank A (2 stores)
        self.assertTrue(fw.stores["PersistedPlayers"].startswith(b"SSB1 2 2 "))
        kept = dict(fw.stores)
        kept["PersistedPlayers"] = b""                  # flash got only the first store
        fw2, lm2 = self._restart(kept)
        self.assertEqual((lm2._sb_gen, lm2._sb_bank), (1, 1))
        self.assertEqual(adm._players["RINCON_5CAA0000000001400"]["zoneName"], "Lokaal 0")
        self.assertTrue(any("incomplete" in p for p in lm2._sb_problems))
        # A piece changed: the digest refuses it, the other bank loads.
        kept = dict(fw.stores)
        kept["PersistedRegistry"] = kept["PersistedRegistry"][:500] + b"A" + kept["PersistedRegistry"][501:]
        fw3, lm3 = self._restart(kept)
        self.assertEqual(lm3._sb_gen, 1)
        # Both banks damaged: start empty, overwrite nothing until a change.
        kept["PersistedGroups"] = kept["PersistedGroups"][:-10]
        fw4, lm4 = self._restart(kept)
        self.assertTrue(lm4._envelope_corrupt)
        self.assertEqual(adm._players, {})
        before = dict(fw4.stores)
        lm4._persist()
        self.assertEqual(fw4.stores, before)

    def test_too_large_a_registry_keeps_the_last_save(self):
        adm = self.adm
        fw, lm = self._admin()
        with adm._registry_lock:
            adm._players["p1"] = {"id": "p1", "uuid": "RINCON_P1", "ip": "10.0.0.1", "mac": "",
                                  "zoneName": "Keuken", "source": "manual"}
        lm._persist()
        with adm._registry_lock:
            adm._players["p1"]["notes"] = base64.b64encode(os.urandom(40000)).decode()
        lm._persist()
        self.assertTrue(fw.outputs["LastError"].startswith(b"PERSIST_FAILED: registry too large"))
        self.assertEqual(saved_registry(adm, fw.stores)["players"][0].get("notes"), None)

    def test_the_layout_before_moves_into_banks_and_files(self):
        """1.1.24: one JSON envelope, the sounds with their bytes in
        PersistedSounds. Read once, written into the banks and files at
        once; the sounds store is emptied after that."""
        adm = self.adm
        data = b"ID3" + bytes(range(256)) * 80         # its store above 10,000 bytes
        old_env = {"v": 1, "players": [{"id": "p1", "uuid": "RINCON_P1", "ip": "10.0.0.1",
                                        "mac": "", "zoneName": "Aula", "source": "ssdp"}],
                   "stations": [], "groups": [], "cloud": {}, "ignored": [],
                   "defaults": {"alarmSoundId": "snd_old", "alarmVolume": 70}, "access": {}}
        old_sounds = [{"id": "snd_old", "name": "Ontruiming", "filename": "o.mp3", "source": "uploaded",
                       "mime": "audio/mpeg", "num": 1, "size": len(data),
                       "data_b64": base64.b64encode(data).decode()}]
        stores = {"PersistedRegistry": json.dumps(old_env).encode(),
                  "PersistedSounds": json.dumps(old_sounds).encode()}
        fw, lm = self._restart(stores, keep=10 ** 9)    # not cut: no restart since the upload
        self.assertTrue(lm._sb_force)
        lm._persist()
        self.assertEqual(fw.stores["PersistedSounds"], b"")
        self.assertEqual(saved_registry(adm, fw.stores)["defaults"]["alarmSoundId"], "snd_old")
        with open(adm._sound_file("snd_old"), "rb") as fh:
            self.assertEqual(fh.read(), data)
        fw2, lm2 = self._restart(fw.stores)
        self.assertEqual(adm.get_sound_bytes("snd_old"), data)
        self.assertEqual(adm.get_alarm_settings()["soundIndex"], 1)
        # After a restart 1.1.24's sounds store was cut and is no use: the
        # registry still loads, the sounds are gone (they were already).
        stores["PersistedSounds"] = stores["PersistedSounds"][:10000]
        adm._remove_sound_file("snd_old")
        fw3, lm3 = self._restart(stores)
        self.assertEqual(list(adm._players), ["p1"])
        self.assertNotIn("snd_old", adm._sounds)

    def test_an_alarm_sound_lost_before_the_update_plays_the_whoop(self):
        """1.1.24 lost its sounds at every restart, but kept the alarm
        settings that chose them: the first start of 1.1.25 finds ids that
        are in no list. The alarm plays the built-in whoop, LastError says
        so, and the Alarm section can still be saved."""
        adm = self.adm
        old_env = {"v": 1, "players": [], "stations": [], "groups": [], "cloud": {}, "ignored": [],
                   "defaults": {"alarmSoundId": "snd_gone", "testSoundId": "snd_gone2", "alarmVolume": 70},
                   "access": {}}
        fw, lm = self._restart({"PersistedRegistry": json.dumps(old_env).encode(),
                                "PersistedSounds": b'[{"id":"snd_gone","name":"Ontruiming","data_b64":"SUQz'})
        self.assertEqual(fw.outputs["LastError"], b"SOUNDS_MISSING: 2 sounds lost at a restart; upload them again")
        cfg = adm.get_alarm_settings()
        self.assertEqual((cfg["soundIndex"], cfg["fallback"]), (adm.BUILTIN_WHOOP_NUM, True))
        self.assertEqual(adm.get_alarm_settings(None, "test")["soundIndex"], 0)
        lm.api_set_player_defaults({"alarmSoundId": "snd_gone", "alarmVolume": 75})    # unchanged: fine
        with self.assertRaises(ValueError):
            lm.api_set_player_defaults({"drillSoundId": "snd_other"})                   # not there: refused
        lm.api_set_player_defaults({"alarmSoundId": adm.BUILTIN_WHOOP_ID, "testSoundId": ""})
        self.assertEqual(fw.outputs["LastError"], b"")
        self.assertEqual(adm.get_alarm_settings()["fallback"], False)
        with self.assertRaises(ValueError):
            lm.api_set_player_defaults({"testSoundId": adm.BUILTIN_WHOOP_ID})

    # --- sounds as files -------------------------------------------------

    def test_sounds_come_back_from_their_files(self):
        adm = self.adm
        fw, lm = self._admin()
        a = b"ID3" + os.urandom(3000)
        b = b"ID3" + os.urandom(2000)
        sa, sb = self._upload(lm, "Bel", a), self._upload(lm, "Ontruiming", b)
        lm.api_set_player_defaults({"alarmSoundId": sb})
        self.assertNotIn("PersistedSounds", fw.stores)
        self.assertTrue(all(len(v) <= 9000 for v in fw.stores.values()))
        fw2, lm2 = self._restart(fw.stores)
        self.assertEqual((adm.get_sound_bytes(sa), adm.get_sound_bytes(sb)), (a, b))
        self.assertEqual(fw2.outputs.get("LastError", b""), b"")
        self.assertEqual(adm.get_sound(1)["name"], "Bel")
        adm._remove_sound_file(sa)
        adm._remove_sound_file(sb)

    def test_a_lost_file_is_shown_and_healed_by_uploading_it_again(self):
        adm = self.adm
        fw, lm = self._admin()
        data = b"ID3" + os.urandom(4000)
        sid = self._upload(lm, "Ontruiming", data)
        other = self._upload(lm, "Bel", b"ID3" + os.urandom(100))
        lm.api_set_player_defaults({"alarmSoundId": sid, "drillSoundId": sid, "testSoundId": sid})
        num = adm._sounds[sid]["num"]
        adm._remove_sound_file(sid)                     # a firmware update, say
        for d in adm._sound_dirs():
            with open(adm._sound_file(other, d), "ab") as fh:
                fh.write(b"x")                          # changed: does not match its digest
        fw2, lm2 = self._restart(fw.stores)
        listed = {x["id"]: x for x in lm2.api_list_sounds()["sounds"]}
        self.assertTrue(listed[sid]["missing"] and listed[other]["missing"])
        self.assertEqual(lm2.api_list_sounds()["missing"], 2)
        self.assertEqual(fw2.outputs["LastError"],
                         b"SOUNDS_MISSING: 2 sounds lost at a restart; upload them again")
        self.assertIsNone(adm.get_sound_bytes(sid))
        self.assertEqual(adm.get_sound_url(num, "10.0.0.2", 8080), "")
        # The alarm and the drill play the built-in whoop meanwhile; a test none.
        for kind in ("alarm", "drill"):
            cfg = adm.get_alarm_settings(None, kind)
            self.assertEqual((cfg["soundIndex"], cfg["fallback"], cfg["soundId"]),
                             (adm.BUILTIN_WHOOP_NUM, True, sid))
        self.assertEqual(adm.get_alarm_settings(None, "test")["soundIndex"], 0)
        # Uploaded again under its name: same id, number and alarm place.
        self.assertEqual(self._upload(lm2, "ontruiming", data), sid)
        self.assertEqual(adm._sounds[sid]["num"], num)
        self.assertNotIn("missing", adm._sounds[sid])
        self.assertEqual(adm.get_alarm_settings()["soundIndex"], num)
        lm2.api_remove_sound(other)
        self.assertEqual(fw2.outputs["LastError"], b"")
        fw3, lm3 = self._restart(fw2.stores)
        self.assertEqual(adm.get_sound_bytes(sid), data)
        adm._remove_sound_file(sid)

    def test_a_copy_that_is_gone_is_made_again_from_another(self):
        """Every sound goes to each directory; at the start one good copy
        is enough, and the others are written again. The debug page says
        how many copies each directory still had."""
        adm = self.adm
        fw, lm = self._admin()
        data = b"ID3" + os.urandom(3000)
        sid = self._upload(lm, "Ontruiming", data)
        dirs = adm._sound_dirs()
        self.assertEqual(len(dirs), 2)
        for d in dirs:
            self.assertTrue(os.path.basename(adm._sound_file(sid, d)).startswith("."))
            with open(adm._sound_file(sid, d), "rb") as fh:
                self.assertEqual(fh.read(), data)
        os.remove(adm._sound_file(sid, dirs[0]))         # this one wiped at the restart
        fw2, lm2 = self._restart(fw.stores)
        self.assertEqual(adm.get_sound_bytes(sid), data)
        self.assertEqual(fw2._debug.fields["Sound files at start"],
                         "1 sound; copies found: %s 0, %s 1" % (dirs[0], dirs[1]))
        with open(adm._sound_file(sid, dirs[0]), "rb") as fh:
            self.assertEqual(fh.read(), data)            # made again
        # One directory not writable: the other still takes the upload.
        real = adm.SOUND_DIRS
        try:
            adm.SOUND_DIRS = ("/proc/nonexistent/dir",) + tuple(dirs)
            sid2 = self._upload(lm2, "Bel", b"ID3" + b"\0" * 50)
            self.assertTrue(os.path.exists(adm._sound_file(sid2, dirs[1])))
        finally:
            adm.SOUND_DIRS = real
        adm._remove_sound_file(sid)
        adm._remove_sound_file(sid2)

    def test_files_of_1_1_25_are_moved_from_the_old_directory(self):
        adm = self.adm
        fw, lm = self._admin()
        data = b"ID3" + os.urandom(2000)
        sid = self._upload(lm, "Bel", data)
        os.makedirs(adm.SOUND_DIR_OLD, exist_ok=True)
        with open(adm._old_sound_file(sid), "wb") as fh:
            fh.write(data)
        for d in adm._sound_dirs():
            os.remove(adm._sound_file(sid, d))
        fw2, lm2 = self._restart(fw.stores)
        self.assertEqual(adm.get_sound_bytes(sid), data)
        self.assertTrue(all(os.path.exists(adm._sound_file(sid, d)) for d in adm._sound_dirs()))
        self.assertFalse(os.path.exists(adm._old_sound_file(sid)))
        adm._remove_sound_file(sid)

    def test_upload_again_on_a_row_restores_that_sound(self):
        adm = self.adm
        fw, lm = self._admin()
        data = b"ID3" + os.urandom(1000)
        sid = self._upload(lm, "Slow Whoop NEN2575 (Spoken NL / EN)", data)
        other = self._upload(lm, "Bel", b"ID3" + os.urandom(100))
        adm._remove_sound_file(sid)
        fw2, lm2 = self._restart(fw.stores)
        r = lm2.api_add_sound({"name": "whatever the browser sends", "filename": "x.mp3", "restoreId": sid,
                               "data_b64": base64.b64encode(data).decode()})
        self.assertEqual(r["sound"]["id"], sid)
        self.assertEqual(adm._sounds[sid]["name"], "whatever the browser sends")
        self.assertNotIn("missing", adm._sounds[sid])
        with self.assertRaises(ValueError):            # not missing: refused, nothing changed
            lm2.api_add_sound({"name": "Bel", "restoreId": other,
                               "data_b64": base64.b64encode(b"ID3xx").decode()})
        self.assertNotEqual(adm.get_sound_bytes(other), b"ID3xx")
        adm._remove_sound_file(sid)
        adm._remove_sound_file(other)

    def test_an_upload_the_homeserver_cannot_save_is_refused(self):
        adm = self.adm
        fw, lm = self._admin()
        with mock.patch.object(adm, "_write_sound_file", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ValueError) as cm:
                self._upload(lm, "Bel", b"ID3" + b"\0" * 100)
        self.assertIn("did not let the Admin save the file (Permission denied)", str(cm.exception))
        self.assertEqual([r for r in adm._sounds.values() if r.get("source") != "builtin"], [])

    # --- the built-in slow whoop -----------------------------------------

    def test_the_built_in_whoop_is_the_scripts_whoop(self):
        adm = self.adm
        spec = importlib.util.spec_from_file_location("msw_builtin", ROOT / "scripts" / "make_slow_whoop.py")
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        self.assertEqual(adm._whoop_cycle(), gen.one_cycle())
        wav = adm._builtin_whoop_wav()
        self.assertEqual(len(wav), adm.WHOOP_WAV_BYTES)
        self.assertEqual(adm._sniff_audio_mime(wav), "audio/wav")
        self.assertIs(adm._builtin_whoop_wav(), wav)     # made once
        adm._ensure_builtin_sounds()
        self.assertEqual(adm.get_sound_bytes(adm.BUILTIN_WHOOP_ID), wav)
        self.assertTrue(adm.get_sound_url(adm.BUILTIN_WHOOP_NUM, "10.0.0.2", 8080).endswith(
            "/sounds/builtin_whoop/slow-whoop.wav"))

    def test_the_built_in_whoop_takes_no_number_from_uploads(self):
        adm = self.adm
        fw, lm = self._admin()
        adm._ensure_builtin_sounds()
        sid = self._upload(lm, "Bel", b"ID3" + b"\0" * 100)
        self.assertEqual(adm._sounds[sid]["num"], 1)
        self.assertEqual(adm.get_sound_count(), 1)
        listed = lm.api_list_sounds()
        self.assertEqual([x["index"] for x in listed["sounds"]], [1, adm.BUILTIN_WHOOP_NUM])
        self.assertEqual(listed["usedBytes"], 103)
        with self.assertRaises(ValueError):
            lm.api_update_sound(adm.BUILTIN_WHOOP_ID, {"name": "Mine"})
        with self.assertRaises(ValueError):
            lm.api_update_sound(sid, {"index": adm.BUILTIN_WHOOP_NUM})
        self.assertNotIn("builtin", json.dumps(saved_registry(adm, fw.stores)["sounds"]))
        adm._remove_sound_file(sid)


class TestSlowWhoopSpeech(unittest.TestCase):
    """make_slow_whoop.py --speech: whoop cycles, then a spoken message
    from a recording, in one WAV the Player repeats."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "make_slow_whoop_speech", ROOT / "scripts" / "make_slow_whoop.py")
        cls.gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gen)

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _syllables(rate=22050, amps=(0.05, 0.4, 0.15, 0.9), hz=1000):
        """Speech stand-in: 0.5 s silence, tone bursts of different
        loudness, 0.5 s silence."""
        sig = [0.0] * (rate // 2)
        n = rate // 4
        for a in amps:
            sig += [a * math.sin(2 * math.pi * hz * i / rate) * math.sin(math.pi * i / n)
                    for i in range(n)]
            sig += [0.0] * (rate // 10)
        return sig + [0.0] * (rate // 2)

    def _read(self, path):
        import wave
        import struct
        with wave.open(str(path)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 22050))
            n = w.getnframes()
            return struct.unpack("<%dh" % n, w.readframes(n))

    @staticmethod
    def _tone(sig, hz, rate=22050):
        """Level of one frequency in sig (a single DFT bin)."""
        re_ = sum(v * math.cos(2 * math.pi * hz * i / rate) for i, v in enumerate(sig))
        im_ = sum(v * math.sin(2 * math.pi * hz * i / rate) for i, v in enumerate(sig))
        return math.hypot(re_, im_) / len(sig)

    def test_chime_is_a_ding_dong(self):
        g = self.gen
        c = g.chime()
        rate = g.RATE
        self.assertAlmostEqual(max(abs(v) for v in c), 1.0, places=6)
        self.assertEqual(len(c), int(1.9 * rate))
        ding, dong = c[int(0.05 * rate):int(0.45 * rate)], c[int(0.7 * rate):int(1.1 * rate)]
        self.assertGreater(self._tone(ding, 783.99), 4 * self._tone(ding, 659.25))
        self.assertGreater(self._tone(dong, 659.25), 2 * self._tone(dong, 783.99))
        self.assertLess(max(abs(v) for v in c[-int(0.05 * rate):]), 0.1)      # rings out

    def test_test_message_has_a_chime_instead_of_the_whoop(self):
        g = self.gen
        out, _ = g.write_with_speech(self.tmp / "t.wav", self._syllables(), whoops=0, with_chime=True)
        s = [v / 32767.0 for v in self._read(out)]
        rate = g.RATE
        lead = int(1.9 * rate) + int(round(g.SPEECH_GAP_S * rate))
        gong = s[:int(1.9 * rate)]
        self.assertGreater(self._tone(gong[:int(0.4 * rate)], 783.99), 0.05)
        # As loud as the words, as far as the peak allows.
        loudest = g.loudness([v * g.LEVEL for v in g.chime()])
        self.assertAlmostEqual(g.loudness(gong), min(loudest, g.loudness(s[lead:])), delta=1.0)
        self.assertLessEqual(max(abs(v) for v in gong), g.LEVEL + 1e-4)
        self.assertEqual(max(abs(v) for v in s[int(1.9 * rate):lead]), 0)
        # Without whoops or chime: the words straight away.
        out, _ = g.write_with_speech(self.tmp / "w.wav", self._syllables(), whoops=0)
        self.assertGreater(max(abs(v) for v in self._read(out)[:int(0.3 * rate)]), 0)

    @unittest.skipUnless(FFMPEG, "ffmpeg decodes the MP3")
    def test_spoken_sound_files_fit_the_sounds_library(self):
        g = self.gen
        rate = g.RATE
        adm = load_module(ADMIN_PY, "sonos_admin_22001_sounds_fit")
        self.assertEqual(sorted(p.suffix for p in (ROOT / "sounds").iterdir()), [".mp3"] * 7)
        total = (ROOT / "sounds" / "slow-whoop-nen2575.mp3").stat().st_size
        for name, whoop in (("slow-whoop-nen2575-spoken-nl.mp3", True),
                            ("slow-whoop-nen2575-drill-nl.mp3", True),
                            ("test-message-nl.mp3", False),
                            ("slow-whoop-nen2575-spoken-nl-en.mp3", True),
                            ("slow-whoop-nen2575-drill-nl-en.mp3", True),
                            ("test-message-nl-en.mp3", False)):
            with self.subTest(name):
                path = ROOT / "sounds" / name
                data = path.read_bytes()
                self.assertLessEqual(len(data), adm.MAX_SOUND_BYTES)
                self.assertEqual(adm._sniff_audio_mime(data), "audio/mpeg")
                both = name.endswith("-nl-en.mp3")
                total += len(data)
                s = [v / 32767.0 for v in decode_mp3(path, rate)]
                self.assertLessEqual(max(abs(v) for v in s), g.LEVEL + 0.05)   # MP3 overshoot
                self.assertEqual(max(abs(v) for v in s[-int(0.95 * rate):]), 0)   # loop pause
                head = s[int(0.05 * rate):int(0.45 * rate)]
                if whoop:
                    # Three whoops, 0.5 s pause each, then the words.
                    for k in range(3):
                        self.assertLess(max(abs(v) for v in s[int((4 * k + 3.55) * rate):
                                                              int((4 * k + 3.95) * rate)]), 0.01)
                    self.assertGreater(max(abs(v) for v in s[int(12.7 * rate):int(13.5 * rate)]), 0.3)
                    self.assertLess(self._tone(head, 783.99), 0.01)
                else:
                    # No whoop: a test message must not sound like the alarm.
                    self.assertGreater(self._tone(head, 783.99), 0.05)
                    self.assertLess(len(s), (25 if both else 20) * rate)
                # Dutch, then English: one pause of LANG_GAP_S between them.
                start = int((12 + g.SPEECH_GAP_S if whoop else 1.9 + g.SPEECH_GAP_S) * rate)
                gaps, run = [], 0
                for v in s[start:-int(1.1 * rate)]:
                    run = run + 1 if abs(v) < 0.003 else 0
                    if run == int(1.0 * rate):
                        gaps.append(1)
                self.assertEqual(len(gaps), 1 if both else 0)
        # All seven fit the library together, with room to spare.
        self.assertLessEqual(total, adm.MAX_SOUNDS_TOTAL_BYTES * 0.6)

    def test_a_second_language_after_the_first(self):
        g = self.gen
        rate = g.RATE
        quiet = [v * 0.1 for v in self._syllables()]
        out, _ = g.write_with_speech(self.tmp / "b.wav", [self._syllables(), quiet], whoops=1)
        s = [v / 32767.0 for v in self._read(out)]
        one = len(g.level_speech(self._syllables()))
        lead = int(round((4 + g.SPEECH_GAP_S) * rate))
        self.assertEqual(len(s), lead + 2 * one + int(round(g.LANG_GAP_S * rate))
                         + int(round(g.LOOP_GAP_S * rate)))
        first, second = s[lead:lead + one], s[lead + one + int(round(g.LANG_GAP_S * rate)):-int(rate)]
        self.assertEqual(max(abs(v) for v in s[lead + one:lead + one + int(round(g.LANG_GAP_S * rate))]), 0)
        # Each language levelled on its own: the quiet one as loud as the other.
        self.assertAlmostEqual(g.loudness(first), g.loudness(second), delta=0.5)
        # From files too (the command line gives a list of paths).
        import wave
        import struct
        paths = []
        for k, sig in enumerate((self._syllables(), quiet)):
            p = self.tmp / ("lang%d.wav" % k)
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(struct.pack("<%dh" % len(sig), *[int(v * 32000) for v in sig]))
            paths.append(str(p))
        out2, _ = g.write_with_speech(self.tmp / "c.wav", paths, whoops=1)
        self.assertEqual(len(self._read(out2)), len(s))
        with self.assertRaises(ValueError):
            g.write_with_speech(self.tmp / "d.wav", [], whoops=1)

    def test_spoken_message_script(self):
        """make_spoken_message.py with a stand-in for Piper: sentence by
        sentence, the voice's own silence cut, one fixed pause between."""
        import struct
        import types
        from unittest import mock
        spec = importlib.util.spec_from_file_location(
            "make_spoken_message", ROOT / "scripts" / "make_spoken_message.py")
        sm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sm)
        self.assertEqual(sm.sentences("Attentie, attentie. Gebruik geen lift!  Volg de BHV? "),
                         ["Attentie, attentie.", "Gebruik geen lift!", "Volg de BHV?"])
        for kind in ("alarm", "drill", "test"):
            self.assertTrue(sm.MESSAGES_NL[kind].isascii())
        self.assertIn("oefening", sm.MESSAGES_NL["drill"])
        self.assertEqual(set(sm.MESSAGES), {"nl", "en"})
        for lang in sm.MESSAGES:
            self.assertEqual(set(sm.MESSAGES[lang]), {"alarm", "drill", "test"})
            for kind, text in sm.MESSAGES[lang].items():
                self.assertTrue(text.isascii())
                self.assertEqual(len(sm.sentences(text)), len(sm.sentences(sm.MESSAGES_NL[kind])))
        self.assertIn("drill", sm.MESSAGES_EN["drill"])
        self.assertIn("no emergency", sm.MESSAGES_EN["test"])
        self.assertEqual(sm.seeds_for("1", 3), [1, 1, 1])
        self.assertEqual(sm.seeds_for("1,4", 3), [1, 4, 4])
        self.assertEqual(sm.seeds_for(2, 2), [2, 2])
        self.assertIn("geen noodsituatie", sm.MESSAGES_NL["test"])
        self.assertNotIn("geen noodsituatie", sm.MESSAGES_NL["alarm"])
        self.assertEqual(sm._trim([0, 0, 0]), [])
        said = []

        class _Voice:
            config = types.SimpleNamespace(sample_rate=sm.RATE)

            @staticmethod
            def load(path):
                return _Voice()

            def synthesize(self, sentence, syn_config=None):
                said.append((sentence, syn_config.length_scale))
                # 0.4 s of the voice's own silence around 0.2 s of sound.
                samples = [0] * 8820 + [8000] * 4410 + [0] * 8820
                yield types.SimpleNamespace(audio_int16_bytes=struct.pack("<%dh" % len(samples), *samples))
        fake = types.ModuleType("piper")
        fake.PiperVoice = _Voice
        fake.SynthesisConfig = lambda **k: types.SimpleNamespace(**k)
        with mock.patch.dict(sys.modules, {"piper": fake}):
            out = sm.speak("voice.onnx", sm.MESSAGES_NL["test"])
            _Voice.config = types.SimpleNamespace(sample_rate=16000)
            with self.assertRaises(ValueError):
                sm.speak("voice.onnx", "Test.")
        self.assertEqual([x[0] for x in said], sm.sentences(sm.MESSAGES_NL["test"]))
        self.assertEqual({x[1] for x in said}, {sm.LENGTH_SCALE})
        keep, pause = int(0.03 * sm.RATE), int(sm.PAUSE_S * sm.RATE)
        self.assertEqual(len(out), 4 * (4409 + 2 * keep) + 3 * pause)

        # Chatterbox: one seed per sentence, BHV spelled out, its own rate.
        generated = []

        class _Wav:
            def __init__(self, vals):
                self.vals = vals

            def reshape(self, n):
                return self

            def tolist(self):
                return self.vals

        class _Model:
            sr = 24000
            prompt = None

            @classmethod
            def from_pretrained(cls, device):
                return cls()

            def prepare_conditionals(self, path):
                _Model.prompt = path

            def generate(self, text, language_id=None):
                generated.append((text, language_id, seeds[-1]))
                return _Wav([0.0] * 2400 + [0.5] * 4800 + [0.0] * 2400)
        seeds = []
        torch = types.ModuleType("torch")
        torch.manual_seed = seeds.append
        mtl = types.ModuleType("chatterbox.mtl_tts")
        mtl.ChatterboxMultilingualTTS = _Model
        with mock.patch.dict(sys.modules, {"torch": torch, "chatterbox": types.ModuleType("chatterbox"),
                                           "chatterbox.mtl_tts": mtl}):
            out, rate = sm.speak_chatterbox(sm.MESSAGES_NL["alarm"], "nl", "pim.wav", "3,1")
        self.assertEqual(rate, 24000)
        self.assertEqual(_Model.prompt, "pim.wav")
        self.assertEqual(seeds, [3, 1, 1, 1, 1])
        self.assertEqual(generated[-1][0], "Volg de aanwijzingen van de B.H.V. op.")
        self.assertEqual({g_[1] for g_ in generated}, {"nl"})
        keep = int(0.03 * 24000)
        self.assertEqual(len(out), 5 * (4799 + 2 * keep) + 4 * int(sm.PAUSE_S * 24000))

    def test_whoops_then_words_then_a_pause(self):
        g = self.gen
        words = self._syllables()
        out, size = g.write_with_speech(self.tmp / "a.wav", words, whoops=2)
        s = self._read(out)
        rate = g.RATE
        lead = int(round((2 * 4 + g.SPEECH_GAP_S) * rate))
        self.assertEqual(max(abs(v) for v in s[int(3.55 * rate):int(3.95 * rate)]), 0)   # whoop pause
        self.assertGreater(max(abs(v) for v in s[int(4.1 * rate):int(7.4 * rate)]), 1000)  # 2nd whoop
        self.assertEqual(max(abs(v) for v in s[int(8.0 * rate):lead]), 0)                 # gap
        self.assertGreater(max(abs(v) for v in s[lead:lead + int(0.3 * rate)]), 0)        # words, trimmed
        self.assertEqual(max(abs(v) for v in s[-int(0.95 * rate):]), 0)                  # loop pause
        top = max(abs(v) for v in s[lead:])
        self.assertLessEqual(top, int(round(32767 * g.LEVEL)) + 1)
        self.assertGreater(top, 0.95 * 32767 * g.LEVEL)
        # The words are evened out: the quiet burst comes closer to the loud one.
        burst = int(0.25 * rate) + int(0.1 * rate)
        peaks = [max(abs(v) for v in s[lead + k * burst:lead + k * burst + int(0.25 * rate)])
                 for k in range(4)]
        self.assertGreater(peaks[0] / peaks[3], 0.15)       # 0.05 / 0.9 = 0.056 before

    def test_loudness_meter_follows_bs1770(self):
        g = self.gen
        sine = [math.sin(2 * math.pi * 997 * i / g.RATE) for i in range(g.RATE * 2)]
        self.assertAlmostEqual(g.loudness(sine), -3.01, delta=0.1)
        half = [v * 0.5 for v in sine]
        self.assertAlmostEqual(g.loudness(sine) - g.loudness(half), 6.02, delta=0.05)
        # Pauses do not count (only the blocks across their edges do a
        # little, as in BS.1770): the same tone with silence between.
        gappy = sine + [0.0] * (g.RATE * 2) + sine
        self.assertAlmostEqual(g.loudness(gappy), g.loudness(sine), delta=0.5)
        self.assertEqual(g.loudness([0.0] * g.RATE), -200.0)

    def test_limiter_keeps_the_peaks_down_smoothly(self):
        g = self.gen
        sig = [0.3 * math.sin(2 * math.pi * 300 * i / g.RATE) for i in range(g.RATE)]
        for i in range(10000, 10050):
            sig[i] *= 4                 # a peak 12 dB too loud
        out = g._limit(sig, 0.8)
        self.assertLessEqual(max(abs(v) for v in out), 0.8 + 1e-9)
        # Away from the peak nothing changes.
        self.assertEqual(out[:9000], sig[:9000])
        self.assertAlmostEqual(max(abs(v) for v in out[15000:]), 0.3, delta=0.002)
        # The gain glides: no step bigger than the signal itself could make.
        gains = [o / v for o, v in zip(out[9800:10300], sig[9800:10300]) if abs(v) > 0.05]
        self.assertLess(max(abs(a - b) for a, b in zip(gains, gains[1:])), 0.05)

    def test_whoop_balanced_by_loudness(self):
        g = self.gen

        def balance(db):
            out, _ = g.write_with_speech(self.tmp / "b.wav", self._syllables(), whoops=1, whoop_db=db)
            s = [v / 32767.0 for v in self._read(out)]
            lead = int(round((4 + g.SPEECH_GAP_S) * g.RATE))
            whoop = s[:int(3.5 * g.RATE)]
            return g.loudness(whoop) - g.loudness(s[lead:]), max(abs(v) for v in whoop)
        diff, _peak = balance(g.WHOOP_DB)
        self.assertAlmostEqual(diff, g.WHOOP_DB, delta=0.6)
        diff, _peak = balance(-3)
        self.assertAlmostEqual(diff, -3, delta=0.6)
        # Never louder than the whoop-only file.
        _diff, peak = balance(40)
        self.assertLessEqual(peak, g.LEVEL + 1e-4)

    def test_any_wav_recording_is_read(self):
        import wave
        import struct
        g = self.gen
        sig = self._syllables(rate=44100, amps=(0.4, 0.9))
        cases = {
            "s16_stereo_44k": (2, 2, 44100, lambda v: struct.pack("<hh", int(v * 30000), int(v * 30000))),
            "u8_mono_44k": (1, 1, 44100, lambda v: bytes([int(128 + v * 120)])),
            "s24_mono_44k": (1, 3, 44100, lambda v: int(v * 8000000).to_bytes(3, "little", signed=True)),
        }
        for name, (ch, width, rate, enc) in cases.items():
            with self.subTest(name):
                p = self.tmp / (name + ".wav")
                with wave.open(str(p), "wb") as w:
                    w.setnchannels(ch)
                    w.setsampwidth(width)
                    w.setframerate(rate)
                    w.writeframes(b"".join(enc(v) for v in sig))
                vals = g.read_speech(p)
                self.assertAlmostEqual(len(vals), len(sig) // 2, delta=2)
                # The 1 kHz tone is still 1 kHz after resampling.
                seg = vals[int(0.55 * 22050):int(0.70 * 22050)]
                zc = sum(1 for i in range(1, len(seg)) if seg[i - 1] < 0 <= seg[i]) / 0.15
                self.assertAlmostEqual(zc, 1000, delta=20)
        out, _ = g.write_with_speech(self.tmp / "o.wav", self.tmp / "s16_stereo_44k.wav", whoops=1)
        self.assertGreater(len(self._read(out)), 4 * 22050)

    def test_refuses_what_does_not_fit(self):
        from unittest import mock
        g = self.gen
        long_words = [0.3 * math.sin(i / 3.0) for i in range(22050 * 45)]
        with self.assertRaises(ValueError) as cm:
            g.write_with_speech(self.tmp / "c.wav", long_words)
        self.assertIn("too long", str(cm.exception))
        if FFMPEG:
            # As MP3 the same message fits (1 MB is about 2 minutes).
            out, size = g.write_with_speech(self.tmp / "c.mp3", long_words)
            self.assertLessEqual(size, g.MAX_BYTES)
            self.assertGreater(len(decode_mp3(out)), 45 * 22050)
            with mock.patch.object(g, "MAX_BYTES", 1000):
                with self.assertRaises(ValueError) as cm:
                    g.write_with_speech(self.tmp / "d.mp3", long_words)
                self.assertIn("as MP3", str(cm.exception))
            with mock.patch.object(g.shutil, "which", lambda _n: None):
                with self.assertRaises(ValueError) as cm:
                    g.write_with_speech(self.tmp / "e.mp3", self._syllables())
                self.assertIn("ffmpeg", str(cm.exception))
        for bad in ([], [0.0] * 500):
            with self.assertRaises(ValueError):
                g.write_with_speech(self.tmp / "d.wav", bad)
        p = self.tmp / "e.wav"
        p.write_bytes(b"not audio at all")
        with self.assertRaises(ValueError):     # ffmpeg cannot read it either
            g.read_speech(p)
        from unittest import mock
        with mock.patch.object(g.shutil, "which", lambda name: None):
            with self.assertRaises(ValueError) as cm:   # no ffmpeg: say what to do
                g.read_speech(p)
            self.assertIn("WAV", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
