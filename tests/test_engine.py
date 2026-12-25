"""Run with: python -m unittest discover tests"""

import asyncio
import json
import plistlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import hidemyiphone as core
from fake_iphone import FakeIPhone
from pymobiledevice3.remote.xpc_message import XpcWrapper, create_xpc_wrapper, decode_xpc_object

REAL_TAILSCALE_IPS = core.tailscale_phone_ips  # FakeIPhone.install replaces it
PARIS, NYC = (48.85837, 2.29448), (40.758, -73.9855)


def wait_for(check, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        for target, value in (
            (core.Phone, {"STATE": root / "state.json", "TICK_S": 0.1, "RETRY_SCHEDULE": (0.2,), "LOCKED_RETRY_S": 0.2}),
            (core, {"data_dir": lambda: root}),
        ):
            for name, new in value.items():
                p = mock.patch.object(target, name, new)
                p.start()
                self.addCleanup(p.stop)

    def start(self, iphone):
        def patch(name, value):
            p = mock.patch.object(core, name, value)
            p.start()
            self.addCleanup(p.stop)

        iphone.install(patch)
        return self.launch()

    def launch(self):
        phone = core.phone = core.Phone()
        self.addCleanup(self.quit, phone)
        return phone

    def test_phone_app_gets_the_pairing_and_the_tools(self):
        iphone = FakeIPhone(tools=None)
        phone = self.start(iphone)
        with self.assertRaisesRegex(core.UserError, "Install hidemyiphone"):
            phone.run(phone.set_up_phone_app())
        iphone.apps = ["com.example.other", "app.hidemyiphone.TEAM123"]
        phone.run(phone.set_up_phone_app())
        record = iphone.files["app.hidemyiphone.TEAM123", "/Documents/pairing.plist"]
        self.assertEqual(plistlib.loads(record), {"HostID": "this computer"})
        self.assertEqual(iphone.tools, "current")
        self.assertEqual(iphone.requests, [])  # setting up doesn't touch the location

    def test_phone_app_is_only_offered_to_people_who_have_it(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        self.assertFalse(phone.run(phone.status())["device"]["phone_app"])
        iphone.unplug()
        phone.run(phone.status())
        iphone.apps, iphone.plugged = ["app.hidemyiphone"], True
        self.assertTrue(phone.run(phone.status())["device"]["phone_app"])
        phone.run(phone.set(*PARIS))
        self.assertTrue(phone.run(phone.status())["device"]["phone_app"])  # still known after connecting

    def test_phone_app_is_not_set_up_where_it_could_not_work(self):
        iphone = FakeIPhone(tools="old", ios="26.0")
        iphone.apps = ["app.hidemyiphone"]
        phone = self.start(iphone)
        phone.no_hold = True
        with self.assertRaisesRegex(core.UserError, "can't hold a location"):
            phone.run(phone.set_up_phone_app())
        self.assertEqual(iphone.files, {})

    def quit(self, phone):
        """The program exits without cleaning up."""

        async def cancel_everything():
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await phone._teardown()

        if phone.loop.is_running():
            phone.run(cancel_everything())
            phone.loop.call_soon_threadsafe(phone.loop.stop)
            wait_for(lambda: not phone.loop.is_running())
            phone.loop.close()

    def status(self, phone):
        return phone.run(phone.status())

    # -- held by the phone --

    def test_held_spot_survives_unplugging_and_quitting(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        s = self.status(phone)
        self.assertTrue(s["spoofing"] and s["held"])
        self.assertFalse(phone.needs_running)
        iphone.unplug()
        time.sleep(0.5)
        s = self.status(phone)
        self.assertTrue(s["held"])
        self.assertIsNone(s["wifi_error"])
        self.quit(phone)
        self.assertEqual(iphone.location(), PARIS)
        again = self.launch()
        self.assertTrue(self.status(again)["held"])

    def test_held_spot_leaves_the_phone_alone(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        iphone.unplug()
        n = iphone.connections
        time.sleep(1)
        self.assertEqual(iphone.connections, n)
        self.assertEqual(len(iphone.requests), 1)

    def test_restart_is_noticed_and_spot_put_back(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        iphone.unplug()
        time.sleep(0.3)
        iphone.restart()
        iphone.locked = iphone.plugged = True
        time.sleep(0.5)
        self.assertIsNone(iphone.location())
        iphone.locked = False
        self.assertTrue(wait_for(lambda: iphone.location() == PARIS))
        self.assertTrue(wait_for(lambda: self.status(phone)["held"]))

    def test_replug_without_restart_changes_nothing(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        iphone.unplug()
        time.sleep(0.3)
        iphone.plugged = True
        self.assertTrue(wait_for(lambda: iphone.connections == 2))
        time.sleep(0.3)
        self.assertEqual(len(iphone.requests), 1)

    def test_stop_out_of_reach_is_honest_and_finishes_later(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        iphone.unplug()
        time.sleep(0.3)
        with self.assertRaises(core.UserError) as e:
            phone.run(phone.clear())
        self.assertIn("still at the fake spot", str(e.exception))
        s = self.status(phone)
        self.assertTrue(s["spoofing"] and s["stop_requested"])
        self.quit(phone)
        phone = self.launch()  # the unfinished stop survives a restart of this program
        iphone.plugged = True
        self.assertTrue(wait_for(lambda: iphone.location() is None))
        self.assertTrue(wait_for(lambda: not self.status(phone)["spoofing"]))

    def test_wireless_change_and_stop(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        iphone.unplug()
        iphone.wireless = True
        time.sleep(0.3)
        phone.run(phone.set(*NYC))
        self.assertEqual(iphone.location(), NYC)
        phone.run(phone.clear())
        self.assertIsNone(iphone.location())

    def test_locked_phone_says_so(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        iphone.locked = True
        with self.assertRaises(core.Locked):
            phone.run(phone.set(*PARIS))

    # -- commands whose answer never arrives --

    def test_lost_answer_is_not_reported_as_real_location(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        iphone.lose_replies = 2
        with mock.patch.object(core.Phone, "TICK_S", 60):  # hold the watchdog back to see the moment itself
            time.sleep(0.3)
            with self.assertRaises(core.UserError):
                phone.run(phone.set(*PARIS))
            self.assertEqual(iphone.location(), PARIS)
            s = self.status(phone)
            self.assertTrue(s["spoofing"] and s["unsure"])
            iphone.unplug()
            with self.assertRaises(core.UserError):
                phone.run(phone.clear())
            self.assertTrue(self.status(phone)["stop_requested"])
        self.quit(phone)
        iphone.plugged = True
        phone = self.launch()
        self.assertTrue(wait_for(lambda: iphone.location() is None))

    def test_lost_answer_resolves_itself(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        iphone.lose_replies = 2
        with self.assertRaises(core.UserError):
            phone.run(phone.set(*PARIS))
        self.assertTrue(wait_for(lambda: self.status(phone)["held"] and not self.status(phone)["unsure"]))
        self.assertEqual(iphone.location(), PARIS)

    def test_stop_pressed_while_a_move_is_under_way(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        arrived = threading.Event()
        iphone.on_command = arrived.set
        move = threading.Thread(target=lambda: phone.run(phone.set(*PARIS)))
        move.start()
        arrived.wait(5)
        phone.run(phone.clear())
        move.join()
        self.assertIsNone(iphone.location())
        self.assertFalse(self.status(phone)["spoofing"])

    def test_cancelled_background_work_leaves_a_running_command_alone(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        arrived = threading.Event()
        iphone.on_command = arrived.set
        errors = []

        def move():
            try:
                phone.run(phone.set(*PARIS))
            except Exception as e:
                errors.append(e)

        async def queue_and_cancel():
            waiting = asyncio.create_task(phone._restore("usb"))
            await asyncio.sleep(0.05)
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

        t = threading.Thread(target=move)
        t.start()
        arrived.wait(5)
        phone.run(queue_and_cancel())
        t.join()
        self.assertEqual(errors, [])
        self.assertEqual(iphone.connections, 1)

    def test_refusal_after_a_lost_answer_still_falls_back(self):
        iphone = FakeIPhone()
        iphone.refuse_hold, iphone.lose_replies = True, 1
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        self.assertEqual(iphone.live, PARIS)

    # -- developer tools --

    def test_fresh_and_outdated_tools_get_loaded(self):
        for tools in (None, "outdated"):
            with self.subTest(tools=tools):
                iphone = FakeIPhone(tools=tools)
                phone = self.start(iphone)
                phone.run(phone.set(*PARIS))
                self.assertTrue(self.status(phone)["held"])
                self.quit(phone)
                core.Phone.STATE.unlink()

    def test_refused_hold_falls_back_to_live(self):
        iphone = FakeIPhone()
        iphone.refuse_hold = True
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        s = self.status(phone)
        self.assertTrue(s["spoofing"])
        self.assertFalse(s["held"])
        self.assertEqual(iphone.live, PARIS)
        self.assertTrue(phone.needs_running)
        iphone.drop()
        self.assertTrue(wait_for(lambda: iphone.live == PARIS), "live spot should be put back after a drop")
        phone.run(phone.clear())
        self.assertIsNone(iphone.location())

    # -- routes --

    ROUTE = [[40.0, -74.0], [40.001, -74.0], [40.002, -74.0]]  # about 222 m

    def test_held_route_plays_on_the_phone_alone(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.start_route(self.ROUTE, 100.0, "drive", "Test"))
        iphone.unplug()
        time.sleep(1)
        r = self.status(phone)["route"]
        self.assertGreater(r["done_m"], 50)
        self.assertAlmostEqual(iphone.location()[0], self.status(phone)["location"]["lat"], places=4)
        self.assertTrue(wait_for(lambda: self.status(phone)["route"] is None))
        self.assertEqual(self.status(phone)["location"], {"lat": 40.002, "lon": -74.0})
        self.assertEqual([a for a, _ in iphone.requests], ["startlocationsimulation"])

    def test_pause_resume_and_speed(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.start_route(self.ROUTE, 50.0, "drive", "Test"))
        time.sleep(1)
        phone.run(phone.control_route("pause"))
        here = iphone.location()
        before = self.status(phone)["route"]
        time.sleep(0.6)
        self.assertEqual(iphone.location(), here)
        self.assertEqual(self.status(phone)["route"]["done_m"], before["done_m"])
        phone.run(phone.control_route("resume"))
        phone.run(phone.control_route("speed", 200.0))
        after = self.status(phone)["route"]
        self.assertEqual(after["id"], before["id"])
        self.assertGreaterEqual(after["done_m"], before["done_m"])
        self.assertAlmostEqual(after["distance_m"], 222, delta=2)
        self.assertTrue(wait_for(lambda: self.status(phone)["route"] is None))

    def test_live_route_is_driven_from_here(self):
        iphone = FakeIPhone()
        iphone.refuse_hold = True
        phone = self.start(iphone)
        phone.run(phone.start_route(self.ROUTE, 60.0, "drive", "Test"))
        self.assertEqual(iphone.live, (40.0, -74.0))
        self.assertEqual(round(phone.session.location["lat"], 3), 40.0)  # what a heartbeat would re-send
        self.assertTrue(wait_for(lambda: 40.0 < iphone.live[0] < 40.002, 3))
        self.assertTrue(wait_for(lambda: iphone.live == (40.002, -74.0)))

    def test_restart_during_route_ends_it_where_it_was(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.start_route(self.ROUTE, 20.0, "drive", "Test"))
        iphone.unplug()
        time.sleep(0.5)
        iphone.restart()
        iphone.plugged = True
        self.assertTrue(wait_for(lambda: iphone.location() is not None))
        self.assertTrue(40.0 < iphone.location()[0] < 40.002)
        s = self.status(phone)
        self.assertIsNone(s["route"])
        self.assertIn("restarted", s["notice"])

    # -- timer and schedule --

    def test_auto_stop(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.set(*PARIS))
        phone.set_timer(0.01)
        self.assertTrue(phone.needs_running)
        self.assertTrue(wait_for(lambda: iphone.location() is None))
        self.assertIn("Auto-stop", self.status(phone)["notice"])

    def test_schedule_runs_and_late_ones_are_skipped(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        route = {"points": self.ROUTE, "speed_mps": 1.0, "mode": "walk", "label": "Walk"}
        phone.add_job(time.time() - 3600, route)
        self.assertTrue(wait_for(lambda: "Skipped" in (self.status(phone)["notice"] or "")))
        self.assertIsNone(iphone.location())
        phone.add_job(time.time() + 0.4, route)
        self.assertTrue(wait_for(lambda: iphone.location() is not None))
        self.assertEqual(self.status(phone)["jobs"], [])

    # -- choosing a wireless path --

    def race(self, lan, remote):
        """Run the Wi-Fi / Tailscale race with each path scripted as (seconds, result or exception)."""
        phone = self.start(FakeIPhone(plugged=False))
        closed = []

        def path(name, seconds, outcome):
            async def run():
                await asyncio.sleep(seconds)
                if isinstance(outcome, Exception):
                    raise outcome
                service = mock.Mock(close=mock.AsyncMock(side_effect=lambda: closed.append(name)))
                service.name = name
                return core.TunnelProvider(service)
            return run

        phone._lan_provider, phone._remote_provider = path("lan", *lan), path("remote", *remote)
        with mock.patch.object(core, "REMOTE_HEAD_START_S", 0.2):
            return phone.run(phone._wireless_provider(), 5).service.name, closed

    def test_wifi_wins_when_it_answers(self):
        self.assertEqual(self.race((0.05, "ok"), (0, "ok")), ("lan", []))

    def test_tailscale_takes_over_when_wifi_cannot(self):
        self.assertEqual(self.race((0.05, OSError()), (0.05, "ok"))[0], "remote")
        self.assertEqual(self.race((30, "ok"), (0.05, "ok"))[0], "remote")

    def test_locked_is_reported_over_not_found(self):
        with self.assertRaises(core.PasswordRequiredError):
            self.race((0.3, core.PasswordRequiredError()), (0, core.DeviceNotFoundError("x")))

    def test_tailscale_addresses(self):
        peers = {"Peer": {
            "a": {"OS": "iOS", "TailscaleIPs": ["fd7a::1", "100.1.1.1"]}, "b": {"OS": "linux", "TailscaleIPs": ["100.2.2.2"]},
        }}
        with mock.patch.object(core.shutil, "which", lambda _: "tailscale"):
            for out, want in ((json.dumps(peers), ["100.1.1.1", "fd7a::1"]), ("not json", []), ('{"Peer": null}', [])):
                with mock.patch.object(core.subprocess, "run", return_value=mock.Mock(stdout=out)):
                    self.assertEqual(REAL_TAILSCALE_IPS(), want)

    # -- pieces --

    def test_old_state_file_still_loads(self):
        core.Phone.STATE.write_text(json.dumps({"want": {"lat": 1.0, "lon": 2.0}, "udid": "x", "device": {"ios": "27.2"}}))
        phone = self.start(FakeIPhone(plugged=False))
        self.assertEqual(phone.want, {"lat": 1.0, "lon": 2.0})
        self.assertFalse(phone.held)

    def test_requests_encode_as_xpc(self):
        iphone = FakeIPhone()
        phone = self.start(iphone)
        phone.run(phone.start_route(self.ROUTE, 5.0, "walk", "Test"))
        phone.run(phone.set(*PARIS))
        play, spot = (
            decode_xpc_object(XpcWrapper.parse(create_xpc_wrapper(input_)).payload) for _, input_ in iphone.requests
        )
        # Every number must arrive as an XPC double; an int would be a different type on the wire.
        self.assertEqual(spot, {"latitude": PARIS[0], "longitude": PARIS[1]})
        self.assertEqual(play["pacing"], {"distance": {"_0": 5.0}})
        self.assertEqual(play["waypoints"][1], {"latitude": 40.001, "longitude": -74.0})
        for n in (play["speed"], play["pacing"]["distance"]["_0"], play["waypoints"][0]["latitude"]):
            self.assertIs(type(n), float)

    def test_route_math(self):
        here, ahead = core.split_route([[0.0, 179.9], [0.0, -179.9]], core.route_length([[0.0, 179.9], [0.0, 180.0]]))
        self.assertAlmostEqual(abs(here[1]), 180.0, places=6)
        self.assertEqual(len(ahead), 2)
        long = [[i / 10000, 0.0] for i in range(9000)]
        thinned = core.thin_route(long)
        self.assertLessEqual(len(thinned), core.MAX_ROUTE_POINTS)
        self.assertEqual((thinned[0], thinned[-1]), (long[0], long[-1]))

    def test_route_worked_out_by_the_page_is_used_and_kept(self):
        stops, points = [list(PARIS), list(NYC)], [list(PARIS), [45.0, -30.0], list(NYC)]
        with mock.patch.object(core.urllib.request, "urlopen", side_effect=AssertionError("asked a server")):
            plan = core.get_plan({"stops": stops, "mode": "walk", "points": points})
            self.assertIs(core.get_plan({"stops": stops, "mode": "walk"}), plan)  # as when starting it
        self.assertTrue(plan["on_roads"])
        self.assertEqual(len(plan["points"]), 3)
        with self.assertRaises(core.UserError):
            core.get_plan({"stops": stops, "mode": "walk", "points": [[91, 0], [0, 0]]})

    def test_closed_tips_stay_closed(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "data_dir", return_value=Path(d)):
            self.assertEqual(core.tips_seen(), [])
            core.tips_seen(add="tour")
            core.tips_seen(add="tour")
            core.tips_seen(add="made up")
            self.assertEqual(core.tips_seen(), ["tour"])

    def test_no_road_route_falls_back_to_straight_line(self):
        with mock.patch.object(core.urllib.request, "urlopen", side_effect=OSError):
            plan = core.plan_route([list(PARIS), list(NYC)], "walk")
        self.assertFalse(plan["on_roads"])
        self.assertEqual(len(plan["points"]), 2)


if __name__ == "__main__":
    unittest.main()
