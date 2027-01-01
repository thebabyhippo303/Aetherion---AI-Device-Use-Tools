# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import unittest
import contextlib
import io
import json
import os
import socket
import struct
import tempfile
import shutil
from pathlib import Path
from collections import deque
from unittest.mock import patch
import server
from pointer_motion import PhysicalMotion

import agnostic as a
from PIL import Image


class Proof(unittest.TestCase):
    def test_own_input_does_not_erase_recent_person(self):
        activity = a.Activity()
        self.assertTrue(activity.sample(500, 30)["active"])
        activity.mark(600)
        self.assertEqual(activity.sample(610, 8), dict(idle_ms=8, active=True, last_input_was_ours=False))
        self.assertFalse(activity.sample(6000, 5398)["active"])
        self.assertFalse(activity.sample(6010, 2)["last_input_was_ours"])
    def test_overlap_and_single_channel(self):
        first = Image.new("RGB", (5,2))
        last = first.copy()
        last.paste("red", (0,0,3,2))
        last.putpixel((4,1), (0,0,1))
        mask = a.ignore_mask(first.size, [[0,0,2,2],[1,0,3,2]])
        strip, metrics = a.proof_images(first,last,mask)
        self.assertEqual(metrics, dict(changed=True, changed_bbox=(4,1,5,2), changed_fraction=.25))
        self.assertEqual(strip.getpixel((9,1)), (0,0,1))
        self.assertIsNone(a.proof_images(first,last,a.ignore_mask(first.size, [[0,0,5,2]]))[1]["changed_bbox"])


class Sequence(unittest.TestCase):
    def test_every_published_spelling_resolves_in_chords(self):
        desk = server.Desktop()
        table = server.call_tool("list_keys",{})
        for canonical,aliases in table["aliases"].items():
            for spelling in [canonical,*aliases]:
                server.validate_held([spelling])
                parts = a.chord_parts("ctrl+"+spelling.swapcase())
                self.assertEqual([desk.keysym(k) for k in parts],
                                 [desk.keysym("Control"),desk.keysym(canonical)])
        self.assertEqual(desk.keysym("z"),ord("z"))
        self.assertEqual(desk.keysym("Z"),ord("Z"))

    def run_hold(self, takeover=None, pointer=False):
        clock = [10.]
        activity = a.Activity()
        sent = []
        def ms():
            return round(clock[0]*1000)
        def send(key, down):
            activity.key(self, key, down, ms(), (500,30), (0,0))
            sent.append((key, down, ms()))
        def check():
            last = 0
            if sent:
                last = 10000
                if ms() >= 10500:
                    last = 10500 + (ms()-10500)//30*30
            if takeover and not pointer:
                for event in (takeover if isinstance(takeover, tuple) else (takeover,)):
                    if ms() >= event:
                        last = max(last, event)
            pos = (1,0) if pointer and takeover and ms() >= takeover else (0,0)
            if activity.sample(ms(), ms()-last, pos)["active"]:
                raise a.StopInput("user_active")
        plan = a.sequence_plan([dict(hold=["Down"], duration_ms=4000)], str)
        r = a.run_sequence(plan, send, check, lambda:clock[0], lambda s:clock.__setitem__(0,clock[0]+s))
        return r, sent, activity

    def test_four_second_autorepeat_completes_and_next_input_is_allowed(self):
        r, sent, activity = self.run_hold()
        self.assertEqual((r["steps_done"], r["stop_reason"]), (1,"completed"))
        self.assertEqual(sent, [("Down",True,10000), ("Down",False,14000)])
        self.assertFalse(activity.sample(14331,331)["active"])

    def test_one_off_cadence_reset_does_not_stop_hold(self):
        r, sent, activity = self.run_hold(11500)
        self.assertEqual((r["steps_done"], r["stop_reason"]), (1,"completed"))
        self.assertFalse(activity.sample(14001,1)["active"])

    def test_two_off_cadence_resets_stop_and_release(self):
        r, sent, activity = self.run_hold((11500,11530))
        self.assertEqual((r["steps_done"], r["stop_reason"]), (0,"user_active"))
        self.assertEqual(sent[-1][:2], ("Down",False))
        self.assertLessEqual(sent[-1][2]-11530, 10)
        self.assertFalse(activity.sample(11600,11600-sent[-1][2])["last_input_was_ours"])

    def test_pointer_on_repeat_tick_stops_and_releases(self):
        r, sent, _ = self.run_hold(11490, pointer=True)
        self.assertEqual(r["stop_reason"], "user_active")
        self.assertEqual(sent[-1][:2], ("Down",False))

    def replay_hold(self, fixture, *, sample_each_event=True, start=None, duration=4000):
        rows = [s for s in Path(__file__).with_name(fixture).read_text().splitlines() if not s.startswith("#")]
        if start is not None:
            rows = rows[rows.index(start):]
        events = deque(int(row.split()[0].replace(".", "")) for row in rows)
        origin = events[0]
        events = deque(stamp-origin for stamp in events)
        activity = a.Activity()
        clock, last, dispatched = [0.], [-10000], []
        def now():
            return round(clock[0]*1000)
        def advance(s):
            clock[0] += s
            while events and events[0] <= now():
                last[0] = events.popleft()
                if sample_each_event:
                    activity.sample(last[0], 0)
        def check():
            if activity.sample(now(),now()-last[0])["active"]:
                raise a.StopInput("user_active")
        def send(k, down):
            activity.key(self,k,down,now(),(500,30))
            dispatched.append((down,now()))
        plan = a.sequence_plan([dict(hold=[rows[0].split()[2]],duration_ms=duration)],str)
        result = a.run_sequence(plan,send,check,lambda:clock[0],advance)
        outside = next(int(row.split()[0].replace(".", ""))-origin for row in rows if row.endswith("down space"))
        return result, dispatched, activity, events, last, advance, outside

    def test_recorded_tk_resets_four_second_hold_then_external_space(self):
        # This original trace ends with the DRIVER'S early key-up at 3837ms.
        # Its remaining 163ms have no held key and therefore no expected ticks.
        duration = 3837
        result, dispatched, activity, events, last, advance, _ = self.replay_hold(
            "real-hold-4s.fixture", duration=duration)
        self.assertEqual((result["steps_done"],result["stop_reason"]), (1,"completed"))
        self.assertEqual(dispatched, [(True,0),(False,duration)])
        self.assertEqual(len(events), 2)  # outside space press and release
        self.assertFalse(activity.sample(duration+68,1)["active"])  # late queued repeat
        self.assertFalse(activity.sample(duration+500,433)["active"])
        advance(3)
        self.assertFalse(events)
        self.assertTrue(activity.sample(last[0]+4999,4999)["active"])
        self.assertFalse(activity.sample(last[0]+5000,5000)["active"])

    def test_recorded_space_displaces_left_repeat(self):
        for each in (True, False):  # exact event stream and normal sequence idle polling
            with self.subTest(sample_each_event=each):
                result, sent, activity, _, _, _, outside = self.replay_hold(
                    "real-person-during-hold.fixture", sample_each_event=each)
                self.assertEqual((result["steps_done"],result["stop_reason"]), (0,"user_active"))
                self.assertEqual([down for down,_ in sent], [True,False])
                self.assertTrue(0 < sent[-1][1]-outside <= 150, (outside,sent))
                self.assertTrue(activity.sample(sent[-1][1]+1,1)["active"])
                self.assertFalse(activity.sample(sent[-1][1]+5000,5000)["active"])

    def test_recorded_on_cadence_space_and_plain_controls(self):
        fixture = "real-person-missed-once.fixture"
        for start in ("1796078900.005 down Down", "1796078904.026 down Down"):
            result, sent, *_ = self.replay_hold(fixture, start=start, sample_each_event=False)
            self.assertEqual(result["stop_reason"], "completed")
            self.assertEqual(sent, [(True,0),(False,4000)])
        for each in (True,False):
            result, sent, activity, _, _, _, space = self.replay_hold(
                fixture, start="1796078909.191 down Left", sample_each_event=each)
            self.assertEqual((result["steps_done"], result["stop_reason"]), (0,"user_active"))
            self.assertEqual([down for down,_ in sent], [True,False])
            self.assertLessEqual(sent[-1][1]-space,100)
            self.assertGreater(sent[-1][1]-space,60)
            self.assertTrue(activity.sample(sent[-1][1]+1,1)["active"])

    def test_missing_first_tick_and_driver_tap_displacing_old_holder(self):
        activity = a.Activity()
        activity.key(self,"Left",True,1000,(500,30))
        self.assertFalse(activity.sample(1566,566)["active"])
        self.assertTrue(activity.sample(1567,567)["active"])
        activity = a.Activity()
        activity.key(self,"Left",True,1000,(500,30))
        activity.sample(1500,0)
        activity.key(self,"x",True,1520,(500,30))
        activity.key(self,"x",False,1530)
        self.assertFalse(activity.sample(2500,970)["active"])

    def test_no_repeat_when_disabled_or_session_closed(self):
        for settings, closed in [(None,False), ((500,30),True)]:
            activity = a.Activity()
            activity.key(self, "Down", True, 1000, settings)
            if closed:
                activity.forget(self, 1200)
            self.assertTrue(activity.sample(1501,1)["active"])

    def test_follow_replacement_and_expiry(self):
        old = {"id":"a", "app":"Game", "pid":3}
        other = {**old,"id":"b"}
        f = a.Follow(old, [old,other])
        self.assertIsNone(f.poll([other], 10))
        self.assertIsNone(f.poll([other,{"app":"Other","id":"c"}], 12))
        new = {**old,"id":"new","app":"dialog"}
        self.assertEqual(f.poll([other,new], 19), new)
        self.assertIs(f.poll([new], 20.01), False)
    def test_shared_key_and_tap(self):
        now, events = [0], []
        def tick(t):
            now[0] += t
        plan = a.sequence_plan([{"hold": ["D"], "duration_ms": 4, "after_ms": 2,
                                 "tap": {"keys": ["X"], "hold_ms": 1, "every_ms": 2}},
                                {"hold": ["D", "L"], "duration_ms": 1}], str)
        r = a.run_sequence(plan, lambda k,v: events.append((k,v)), lambda: None,
                           lambda: now[0], tick)
        self.assertEqual(r["timeline"][1]["t_ms"], 6)
        self.assertEqual(events, [('D',1), ('X',1), ('X',0), ('X',1), ('X',0),
                                  ('L',1), ('L',0), ('D',0)])

    def test_interrupt_releases_chord(self):
        events = []
        def check():
            if len(events) == 2:
                raise a.StopInput("user_active")
        plan = a.sequence_plan([{"hold":["A","B"], "duration_ms":50}], str)
        r = a.run_sequence(plan, lambda k,v: events.append((k,v)), check)
        self.assertEqual(r["stop_reason"], "user_active")
        self.assertEqual(events[-2:], [('B',False), ('A',False)])


class WindowPolicy(unittest.TestCase):
    def test_broadcast_release_error_attempts_entire_chord_without_refocus(self):
        from unittest.mock import Mock
        d = server.Desktop()
        d.window_id = "initial"
        d.session = Mock()
        edges = []
        def dispatch(sym,down):
            edges.append((d.window_id,int(sym),bool(down)))
            if not down and int(sym)==ord("x"):
                raise server.dbus.DBusException("release not confirmed")
        d.session.NotifyKeyboardKeysym.side_effect = dispatch
        with patch.object(server,"DESKTOP",d),patch.object(d,"target",return_value={}), \
                patch.object(d,"broadcast_focus") as focus,patch.object(d,"check_target"), \
                patch.object(d,"check_input"),patch.object(d,"ensure"):
            result = server.call_tool("broadcast_keys",dict(window_ids=["first","second"],keys=["ctrl+x"],hold_ms=20))
        self.assertEqual(result["stop_reason"],"key_release_failed")
        self.assertEqual(edges,[("first",d.keysym("ctrl"),True),("first",ord("x"),True),
                                ("first",ord("x"),False),("first",d.keysym("ctrl"),False)])
        focus.assert_called_once()

    def test_broadcast_focus_at_delayed_key_delivery(self):
        from unittest.mock import Mock
        d = server.Desktop()
        d.session = Mock()
        now, focus, queued, delivered = [0.], ["original"], [], []
        d.window_id = "original"
        def advance(seconds):
            now[0] += seconds
            while queued and queued[0][0] <= now[0]:
                _,sym,down = queued.pop(0)
                delivered.append((focus[0],sym,down))
        def select():
            focus[0] = d.window_id
        d.session.NotifyKeyboardKeysym.side_effect = lambda sym,down:queued.append((now[0]+.025,int(sym),down))
        with patch.object(server,"DESKTOP",d),patch.object(d,"broadcast_focus",side_effect=select), \
                patch.object(d,"target",side_effect=lambda **kw:select() if kw else {}), \
                patch.object(d,"ensure"),patch.object(d,"check_target"),patch.object(d,"check_input"), \
                patch.object(d,"user_state",return_value={"active":False}), \
                patch.object(server.time,"monotonic",side_effect=lambda:now[0]),patch.object(server.time,"sleep",advance):
            server.call_tool("broadcast_keys",dict(window_ids=["one","two"],keys=["q","w"],hold_ms=40,gap_ms=20))
        self.assertEqual(queued,[])
        self.assertEqual(delivered,[(w,ord(k),v) for w in ("one","two") for k in "qw" for v in (True,False)])
        self.assertEqual(focus,["original"])

    def test_broadcast_skips_bad_frames_then_raises_only_named_window(self):
        d = server.Desktop()
        base = dict(rect=[0,0,80,90],screen=[100,100],visible=True,minimized=False,
                    focused=False,covered=True,broadcast_focus=True)
        windows = {key:dict(base,id=key) for key in ("original","min","off","ok")}
        windows["min"].update(visible=False,minimized=True)
        windows["off"]["rect"] = [-1,0,80,90]
        raised = []
        def bridge(op, ident):
            if op == "broadcast_focus":
                raised.append(ident)
                windows[ident].update(covered=False,focused=True)
            else:
                self.assertEqual(op,"inspect")
            return windows[ident]
        # Exercise MCP preflight too: the original attachment is covered.
        with patch.object(server,"DESKTOP",d), patch.dict(server.ATTACHMENTS,{"bcast":"original"}), \
                patch.object(d,"window_request",side_effect=bridge),patch.object(d,"user_state",return_value={"active":False}), \
                patch.object(d,"press_key",return_value={"sent":True}) as send,patch.object(server,"reply") as reply:
            server.handle(dict(method="tools/call",id=730,params={"name":"broadcast_keys","_meta":{
                "aetherion/sessionID":"bcast"},"arguments":{"window_ids":["min","off","ok"],"keys":["x"]}}))
            result = json.loads(reply.call_args.args[1]["content"][0]["text"])
        server.CALL_SCOPES.pop(730,None)
        self.assertEqual(result["windows"],[{"window_id":"min","sent":0,"error":"target_minimized"},
                         {"window_id":"off","sent":0,"error":"target_offscreen"},{"window_id":"ok","sent":1}])
        self.assertEqual(raised, ["ok"])
        send.assert_called_once()

    def test_broadcast_takeover_releases_and_does_not_restore_focus(self):
        from unittest.mock import Mock
        d = server.Desktop()
        d.window_id = "original"
        d.session = Mock()
        edges = []
        d.session.NotifyKeyboardKeysym.side_effect = lambda sym,down:edges.append(bool(down))
        w = dict(rect=[0,0,80,90],screen=[100,100],visible=True,focused=False,covered=True)
        def bridge(op, ident):
            self.assertEqual(ident,"first")
            if op == "focus": w.update(focused=True,covered=False)
            else: self.assertEqual(op,"inspect")
            return w
        with patch.object(server,"DESKTOP",d),patch.object(d,"window_request",side_effect=bridge), \
                patch.object(d,"ensure"),patch.object(d,"user_state",side_effect=lambda:{"active":bool(edges)}):
            result = server.call_tool("broadcast_keys",dict(window_ids=["first","second"],keys=["x"],hold_ms=80))
        self.assertEqual(edges,[True,False])
        self.assertEqual(result["stop_reason"],"user_active")
        self.assertEqual(result["windows"],[dict(window_id="first",sent=0,error="user_active")])
        self.assertEqual(d.window_id,"original")

    @unittest.skipUnless(shutil.which("ydotool"), "requires installed ydotool CLI")
    def test_scroll_emits_vertical_wheel_on_private_socket(self):
        # Actual ydotool binary, private datagram sink, no ydotoold/uinput.
        d = server.Desktop()
        w = dict(rect=[10,20,100,50],screen=[400,400],covered=False,monitors=1)
        for ident,dx,dy in [(None,2,3),("fixture",-1,-2)]:
            d.window_id = ident
            with tempfile.TemporaryDirectory(prefix="acu-") as directory, socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
                path = os.path.abspath(directory+"/w")
                sock.bind(path)
                sock.settimeout(.5)
                with patch.dict(os.environ,{"AETHERION_CU_YDOTOOL_SOCKET":path}), \
                        patch.object(d,"target",return_value=w), patch.object(d,"scale",return_value=1), \
                        patch.object(d,"move") as move, patch.object(d,"check_input"), patch.object(d,"check_target"), \
                        patch.object(d,"ensure",side_effect=AssertionError("unexpected smooth-axis path")):
                    self.assertEqual(d.scroll(dx,dy)["wheel_dispatch"],"ydotool")
                    if ident: move.assert_called_once_with(60,45)
                    else: move.assert_not_called()
                events = [struct.unpack("@llHHi",sock.recv(256))[2:] for _ in range(3)]
                self.assertEqual(events,[(2,6,dx),(2,8,-dy),(0,0,0)])  # REL_HWHEEL, REL_WHEEL, SYN_REPORT

    def test_scroll_without_service_preserves_live_dbus_dispatch(self):
        from unittest.mock import Mock
        d = server.Desktop()
        d.session = Mock()
        with patch.object(Path,"is_socket",return_value=False),patch.object(d,"ensure") as ensure:
            self.assertEqual(d.scroll(0,3)["wheel_dispatch"],"mutter")
        ensure.assert_called_once_with()
        d.session.NotifyPointerAxis.assert_called_once_with(server.dbus.Double(0),server.dbus.Double(3),server.dbus.UInt32(0))

    def test_attached_fraction_click_uses_window_guard_not_desktop_click(self):
        w = dict(id="a",rect=[30,40,100,50],screen=[400,400],covered=False,monitors=1)
        d = server.Desktop()
        d.window_id = "a"
        with patch.object(server,"DESKTOP",d), patch.object(d,"scale",return_value=1), \
                patch.object(d,"window_request",return_value=w), patch.object(d,"app_click") as click:
            server.call_tool("click",dict(space="window_fraction",x=1,y=.5))
        self.assertEqual(click.call_args.args[:3],(99,25,{"window_id":"a","region":[30,40,130,90]}))

    def test_fraction_receipt_matches_decorated_frame(self):
        d = server.Desktop()
        d.window_id = "a"
        state = dict(id="a", rect=[10,20,600,476],screen=[1024,768],monitors=1,covered=False)
        with patch.object(server,"DESKTOP",d), patch.object(d,"window_request",return_value=state), \
                patch.object(d,"target",return_value=state), patch.object(d,"scale",return_value=1), \
                patch.object(d,"click",return_value={"clicks_sent":1}) as click:
            result = server.call_tool("click",dict(space="window_fraction",x=.5,y=.5))
        self.assertEqual(result["frame_box"],[10,20,610,496])
        self.assertEqual(click.call_args.args[:2],(310,258))

    def test_attached_scroll_stops_on_popup_geometry_change(self):
        d = server.Desktop()
        d.window_id = "a"
        w = dict(rect=[30,40,100,50],screen=[400,400],covered=False,monitors=1)
        popup = {**w,"popups":[{"rect":[40,50,30,20]}]}
        with patch.object(d,"scale",return_value=1), patch.object(d,"target",side_effect=[popup,w]), \
                patch.object(d,"move") as move, patch.object(d,"ensure") as ensure:
            with self.assertRaisesRegex(ValueError,"moved"):
                d.scroll(0,3)
            move.assert_called_once_with(55,60)
            ensure.assert_not_called()

    def test_text_first_and_legacy_explicit_override(self):
        with patch.dict(os.environ,{"AETHERION_CU_LEGACY_IMAGES":"0"}):
            self.assertTrue(server.default_image("latest_frame"))
            self.assertFalse(server.default_image("inspect_ui"))
            with patch.object(server.Image,"open") as opened:
                server.tool_content("inspect_ui",{},{"marks_path":"fixture.webp"})
                opened.assert_not_called()
        with patch.dict(os.environ,{"AETHERION_CU_LEGACY_IMAGES":"1"}):
            self.assertTrue(server.default_image("inspect_ui"))
            with patch.object(server.Image,"open") as opened:
                server.tool_content("inspect_ui",{"return_image":False},{"marks_path":"fixture.webp"})
                opened.assert_not_called()

    def test_fraction_points_boxes_and_nested_live_args(self):
        token = {"region":[10,20,210,120]}
        args = dict(actions=[{"click":{"x":1,"y":.5,"capture":token}}],
                    stop=dict(region=[.1,.2,1,1]),ignore_regions=[[0,0,.01,.01]])
        out = a.fractions(args,(101,53))
        self.assertEqual(out["actions"][0]["click"],dict(x=199,y=50,capture=token))
        self.assertIs(out["actions"][0]["click"]["capture"],token)
        self.assertEqual(out["stop"]["region"],[10,10,101,53])
        self.assertEqual(out["ignore_regions"],[[0,0,2,1]])
        self.assertEqual(a.fractions({"dx":-1,"dy":1},(30,40),nudge=True),{"dx":-30,"dy":40})
        for invalid in (dict(x=1.1),dict(region=[0,0,0,1]),dict(region_space={})):
            with self.assertRaises(ValueError):
                a.fractions(invalid,(100,100))

    def test_launch_passes_argv_unexpanded_and_reports_new_window(self):
        new = {"id":"b","app":"test"}
        with patch.object(server.DESKTOP,"window_request",side_effect=[[],[new]]), \
                patch.object(server.DESKTOP,"check_input"), patch.object(server.subprocess,"Popen") as popen:
            result = server.call_tool("launch_app",dict(command="app",args=["x; y"],wait_window_ms=0))
        self.assertEqual(popen.call_args.args[0], ["app","x; y"])
        self.assertEqual(result["new_windows"][0]["id"], "b")

    def test_close_returns_dialog_without_detaching(self):
        w = dict(id="a",visible=True,covered=False, app="test")
        with patch.object(server.DESKTOP,"window_request",side_effect=[[w],w,[w,{**w,"id":"d"}]]), \
                patch.object(server.DESKTOP,"check_input"):
            result = server.call_tool("close_window",dict(window_id="a",wait_ms=0))
        self.assertFalse(result["closed"])
        self.assertEqual([v["id"] for v in result["new_windows"]], ["d"])

    def test_real_motion_wins_over_repeat_even_without_cursor_displacement(self):
        # Feed one synthetic Linux input_event through a pipe, not /dev/input.
        motion = PhysicalMotion()
        r, w = os.pipe2(os.O_NONBLOCK)
        try:
            with patch.object(motion,"start"):
                activity = a.Activity(motion)
                activity.key(self, 1, True, 1000, (500,30))
            motion.fds.add(r)
            os.write(w,motion.event.pack(0,0,2,0,-1))
            state = activity.sample(1500,0)
            self.assertTrue(state["active"])
            self.assertFalse(state["last_input_was_ours"])
        finally:
            os.close(w)
            os.close(r)

    def test_dispatch_tracks_settings_and_session_cleanup(self):
        from unittest.mock import Mock
        activity, raw, desk = a.Activity(), Mock(), Mock()
        wrapped = server.InputSession(desk, raw)
        with patch.object(server,"ACTIVITY",activity), patch.object(server.live,"now",return_value=1000), \
                patch.object(server,"keyboard_repeat",return_value=(600,40)):
            wrapped.NotifyKeyboardKeysym(65364, True)
            self.assertFalse(activity.sample(1600,0)["active"])
            wrapped.Stop()
            self.assertFalse(activity.holding())
            self.assertTrue(activity.sample(1640,0)["active"])

    def test_old_bridge_covered_mcp_error_names_cover(self):
        window = dict(id="a", title="CU TEST", focused=False, visible=True, covered=True, rect=[0,0,50,50])
        cover = {**window,"id":"b","title":"CU COVER","focused":True,"covered":False}
        hidden = {**cover, "id":"c", "title":"hidden", "visible":False}
        behind = {**window,"id":"d","title":"behind"}
        def bridge(op, ident=None):
            return window if op == "inspect" else [behind,window,cover,hidden] if op == "list" else self.fail(op)
        with patch.dict(server.ATTACHMENTS, {"policy":"a"}), \
                patch.object(server.Desktop, "window_request", side_effect=bridge), \
                patch.object(server.Desktop, "user_state", return_value={}), contextlib.redirect_stdout(io.StringIO()) as out:
            server.handle({"method":"tools/call","id":8,"params":{"name":"app_screenshot",
                           "_meta":{"aetherion/sessionID":"policy"},"arguments":{}}})
        result = json.loads(out.getvalue())["result"]
        body = json.loads(result["content"][0]["text"])
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"],"extension_needed")
        self.assertNotIn("Traceback",body["error"])
        self.assertEqual(body["state"]["target"]["covered_by"],["CU COVER"])

    @unittest.skipUnless(os.environ.get("AETHERION_CU_PRESENCE") == "1", "per-call presence check is opt-in via AETHERION_CU_PRESENCE=1")
    def test_mcp_yield_reports_target_and_zero_dispatch(self):
        window = dict(id="a", focused=True, visible=True, covered=False)
        with patch.dict(server.ATTACHMENTS, {"policy":"a"}), \
                patch.object(server.Desktop, "window_request", return_value=window) as bridge, \
                patch.object(server.Desktop, "user_state", return_value=dict(idle_ms=42,active=True,last_input_was_ours=False)), \
                patch.object(server.Desktop, "ensure") as connect, contextlib.redirect_stdout(io.StringIO()) as out:
            server.handle({"method":"tools/call", "id":7, "params":{
                "_meta":{"aetherion/sessionID":"policy"}, "name":"input_sequence",
                "arguments":{"steps":[{"hold":["Left"],"duration_ms":80}]}}})
            result = json.loads(out.getvalue())["result"]
            body = json.loads(result["content"][0]["text"])
            self.assertTrue(result["isError"])
            self.assertEqual((body["code"],body["steps_done"],body["timeline"]), ("user_active",0,[]))
            self.assertEqual(body["state"]["target"]["window_id"], "a")
            self.assertTrue(body["state"]["user"]["active"])
            bridge.assert_called_once_with("inspect","a")
            connect.assert_not_called()

    def test_read_covered_old_bridge_never_focuses_or_crops(self):
        d = server.Desktop()
        d.window_id = "a"
        with patch.object(d, "window_request", return_value={"visible":True,"covered":True}) as bridge, \
                patch.object(d, "screenshot") as crop:
            with self.assertRaisesRegex(RuntimeError, "updated GNOME extension"):
                d.app_screenshot()
            bridge.assert_called_once_with("inspect","a")
            crop.assert_not_called()

    def test_coverage_blocks_focus(self):
        d = server.Desktop()
        d.window_id = "a"
        with patch.object(d, "user_state", return_value={"active":False}), \
                patch.object(d, "window_request", return_value={"visible":True,"covered":True}) as bridge:
            with self.assertRaisesRegex(a.StopInput, "target_covered"):
                d.target(activate=True)
            bridge.assert_called_once_with("inspect","a")

    def test_person_blocks_focus_before_window_request(self):
        d = server.Desktop()
        d.window_id = "a"
        with patch.object(d, "user_state", return_value={"active":True}), patch.object(d,"window_request") as bridge:
            with self.assertRaisesRegex(a.StopInput,"user_active"):
                d.target(activate=True)
            bridge.assert_not_called()
