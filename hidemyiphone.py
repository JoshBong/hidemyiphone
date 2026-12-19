"""hidemyiphone: set an iPhone's location from a map in your browser.

Run:  python hidemyiphone.py   then open http://localhost:8000
Set it up over a cable. The fake location holds while this runs; if you unplug,
it carries on over Wi-Fi while the phone is on the same network and this computer
stays awake. Ctrl+C (or "Back to real") restores the real location.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    DeviceNotFoundError,
    NoDeviceConnectedError,
    PairingDialogResponsePendingError,
    PasswordRequiredError,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import create_using_mobdev2, create_using_usbmux, get_mobdev2_lockdowns
from pymobiledevice3.remote.tunnel_service import CoreDeviceTunnelProxy
from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.usbmux import list_devices

HERE = Path(__file__).parent
HOST, PORT = "127.0.0.1", 8000
MAX_PLACES = 5
# Saved spots a fresh install starts with. Your own list lives in places.json (not in git).
DEFAULT_PLACES = {
    "Eiffel Tower": [48.85837, 2.29448],
    "Times Square": [40.758, -73.9855],
    "Shibuya Crossing": [35.65952, 139.70055],
    "Taipei 101": [25.03396, 121.56447],
}


class UserError(Exception):
    """Something the person has to fix on the phone; shown as-is in the page."""

    code = "user"


class Locked(UserError):
    """iOS refuses developer connections while the phone is locked (always true right after a restart)."""

    code = "locked"


async def _wifi_tunnel_provider(phone):
    """Reach a phone we've paired with over USB through the network (mobdev2), the way tunneld does.

    Tries the address that worked last time first (works even where the network hides device
    discovery), then falls back to discovering the phone on the network.
    """
    lockdown = None
    if phone.wifi_ip:
        try:
            # short timeout: a phone that left the network would otherwise hang the connect for a minute
            lockdown = await asyncio.wait_for(create_using_mobdev2(hostname=phone.wifi_ip, udid=phone.udid), 5)
        except Exception:
            lockdown = None
    if lockdown is None:
        found = get_mobdev2_lockdowns(udid=phone.udid, only_paired=True, timeout=6)
        try:
            async for ip, candidate in found:
                lockdown, phone.wifi_ip = candidate, ip
                break
        finally:
            await found.aclose()
        if lockdown is None:
            raise DeviceNotFoundError(phone.udid, "iPhone not found on this Wi-Fi")
        phone._save_state()
    try:
        return TunnelProvider(await CoreDeviceTunnelProxy.create(lockdown), lockdown)
    except BaseException:
        await lockdown.close()
        raise


class Phone:
    """One open location-simulation session on the iPhone, over USB or Wi-Fi.

    On iOS 17+ the fake location only lasts while the session stays open, so we keep
    it open and reuse it for every move. If the cable is pulled while a location is
    faked, we reconnect over Wi-Fi (same network, Mac awake) and put the spot back.
    All device I/O runs on one asyncio loop in a background thread. A watchdog on that
    loop (not the browser) notices dropped connections and puts the spot back, so it
    keeps working with the tab closed or in the background.
    """

    TICK_S = 3  # how often the watchdog looks
    RETRY_S = 15  # wait between failed reconnect attempts
    HEARTBEAT_S = 30  # how often a live session is checked
    SET_TIMEOUT_S = 10  # a phone that doesn't answer a move in this long is treated as gone
    CONNECT_TIMEOUT_S = 150  # the first connect can download Apple's developer image

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.lock = None
        self.stack = None
        self.sim = None
        self.transport = None  # "usb" | "wifi" while a session is open
        self.location = None  # what the phone is showing right now
        self.want = None  # what you asked for; survives a pulled cable or a restart so it can be put back
        self.udid = None  # last phone that was ready over USB (Wi-Fi needs its pairing)
        self.device = None  # last known name / model / iOS
        self.restoring = False
        self.wifi_error = None  # why the spot isn't back on yet (shown in the page)
        self.next_try = 0.0
        self.last_beat = 0.0
        self.had_usb = False
        self.last_tick_wall = time.time()
        self.wifi_ip = None  # phone's address on the Wi-Fi, from the last time we reached it there
        self.probed = {}  # serial -> device info, so we only ask the phone once per plug-in
        self.revealed = set()  # serials we've already un-hidden the Developer Mode switch on
        self._load_state()
        asyncio.run_coroutine_threadsafe(self._watch(), self.loop)

    # The wanted spot and phone id survive a server restart, so the fake location comes straight back.
    STATE = HERE / "state.json"

    def _load_state(self):
        try:
            s = json.loads(self.STATE.read_text())
            self.want, self.udid, self.device = s.get("want"), s.get("udid"), s.get("device")
            self.wifi_ip = s.get("wifi_ip")
        except (OSError, ValueError):
            pass

    def _save_state(self):
        try:
            self.STATE.write_text(json.dumps(
                {"want": self.want, "udid": self.udid, "device": self.device, "wifi_ip": self.wifi_ip}))
        except OSError:
            pass

    def run(self, coro, timeout=180):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _guard(self):
        if self.lock is None:
            self.lock = asyncio.Lock()
        return self.lock

    async def _connect(self, transport):
        stack = AsyncExitStack()
        try:
            if transport == "usb":
                try:
                    lockdown = await create_using_usbmux(pair_timeout=0)
                except NoDeviceConnectedError:
                    raise UserError("No iPhone found. Plug it in with a cable and unlock it.")
                except PairingDialogResponsePendingError:
                    raise UserError("Unlock the phone and tap Trust, then try again.")
                except UserDeniedPairingError:
                    raise UserError("The phone said Don't Trust. Unplug, replug, and tap Trust.")
                stack.push_async_callback(lockdown.close)
                if not await lockdown.get_developer_mode_status():
                    raise UserError(
                        "Developer Mode is off. On the phone: Settings > Privacy & Security > "
                        "Developer Mode, turn it on, restart, and confirm."
                    )
                provider = lockdown
                if int(lockdown.product_version.split(".")[0]) >= 17:
                    tunnel = UserspaceRsdTunnel(serial=lockdown.udid)
                    provider = await tunnel.aopen()
                    stack.push_async_callback(tunnel.aclose)
            else:
                tunnel = UserspaceRsdTunnel(provider_factory=lambda: _wifi_tunnel_provider(self))
                provider = await tunnel.aopen()
                stack.push_async_callback(tunnel.aclose)

            try:
                await auto_mount(provider)  # first run downloads the developer image
            except AlreadyMountedError:
                pass

            dvt = await stack.enter_async_context(DvtProvider(provider))
            self.sim = await stack.enter_async_context(LocationSimulation(dvt))
            self.stack, self.transport = stack, transport
            self.last_beat = time.monotonic()
        except BaseException:
            await stack.aclose()
            raise

    async def _teardown(self):
        stack, self.stack, self.sim, self.location, self.transport = self.stack, None, None, None, None
        if stack:
            try:
                await asyncio.wait_for(stack.aclose(), 5)
            except BaseException:
                pass  # phone already gone

    @staticmethod
    async def _usb_present():
        return any(d.connection_type == "USB" for d in await list_devices())

    async def set(self, lat, lon):
        async with await self._guard():
            try:
                for attempt in (1, 2):
                    if self.sim is None:
                        usb = await self._usb_present()
                        await asyncio.wait_for(
                            self._connect("usb" if usb or not self.udid else "wifi"), self.CONNECT_TIMEOUT_S)
                    try:
                        await asyncio.wait_for(self.sim.set(lat, lon), self.SET_TIMEOUT_S)
                        self.location = self.want = {"lat": lat, "lon": lon}
                        self.last_beat = time.monotonic()
                        self.wifi_error = None
                        self._save_state()
                        return
                    except Exception:
                        await self._teardown()  # stale session (cable pulled, phone gone): reconnect once
                        if attempt == 2:
                            raise
            except PasswordRequiredError:
                raise Locked("Unlock your iPhone and keep it on the home screen for a few seconds.")
            except asyncio.TimeoutError:
                await self._teardown()
                raise UserError("Your iPhone stopped answering. Check the cable or Wi-Fi, then try again.")

    async def clear(self):
        async with await self._guard():
            self.want = None
            self.wifi_error = None
            self._save_state()
            if self.sim is not None:
                try:
                    await self.sim.clear()
                except Exception:
                    pass
            await self._teardown()

    async def _watch(self):
        """Watchdog: runs for the life of the server, with or without a browser tab open."""
        while True:
            try:
                await self._tick()
            except Exception:
                pass  # never let one bad tick stop the watchdog
            await asyncio.sleep(self.TICK_S)

    async def _tick(self):
        usb = await self._usb_present()
        now, wall = time.monotonic(), time.time()
        woke = wall - self.last_tick_wall > self.TICK_S + 10  # computer was asleep: sessions are likely dead
        self.last_tick_wall = wall
        if usb and not self.had_usb:
            self.next_try = 0.0  # cable just went in: reconnect now, don't wait out the retry delay
        self.had_usb = usb

        if self.sim is not None:
            if self.transport == "usb" and not usb:
                async with await self._guard():
                    if self.transport == "usb":
                        await self._teardown()  # cable came out; that session is dead
                self.next_try = 0.0
            elif woke or now - self.last_beat > self.HEARTBEAT_S:
                await self._heartbeat()
        if self.want and self.sim is None and time.monotonic() >= self.next_try:
            await self._restore("usb" if usb else "wifi")

    async def _restore(self, transport):
        """A spot is wanted but no session is open (cable pulled, restart, sleep): put it back."""
        self.restoring = True
        try:
            async with await self._guard():
                if self.sim is not None or not self.want or (transport == "wifi" and not self.udid):
                    return  # a click already reconnected, or there's nothing to restore
                try:
                    await asyncio.wait_for(self._connect(transport), self.CONNECT_TIMEOUT_S)
                    await asyncio.wait_for(self.sim.set(self.want["lat"], self.want["lon"]), self.SET_TIMEOUT_S)
                    self.location = dict(self.want)
                    self.last_beat = time.monotonic()
                    self.wifi_error = None
                except PasswordRequiredError:
                    self.wifi_error = "Your iPhone is locked. Unlock it for a few seconds to put your fake spot back."
                except UserError as e:
                    self.wifi_error = str(e)
                except Exception as e:
                    self.wifi_error = (
                        f"Couldn't put your fake spot back yet, retrying. ({type(e).__name__})"
                        if transport == "usb" else
                        "Can't reach your iPhone over Wi-Fi. Unlock it for a few seconds (a locked iPhone hides "
                        "from Wi-Fi), keep it on the same Wi-Fi as this computer, or plug it back in. "
                        f"({type(e).__name__})"
                    )
                if self.location is None:
                    await self._teardown()
                    self.next_try = time.monotonic() + self.RETRY_S
        finally:
            self.restoring = False

    async def _heartbeat(self):
        """Nothing tells us when a phone silently drops off, so re-send the spot now and then.

        No answer within the timeout means the session is dead: drop it so the watchdog reconnects.
        """
        async with await self._guard():
            if self.sim is None or not self.location:
                return
            try:
                await asyncio.wait_for(
                    self.sim.set(self.location["lat"], self.location["lon"]), self.SET_TIMEOUT_S)
                self.last_beat = time.monotonic()
            except Exception:
                await self._teardown()
                self.next_try = 0.0

    async def _enable_wifi(self, lockdown):
        """Let this computer reach the phone over Wi-Fi later (the "connect via network" switch)."""
        try:
            if not await lockdown.get_enable_wifi_connections():
                await lockdown.set_enable_wifi_connections(True)
        except Exception:
            pass  # not fatal: Wi-Fi fallback just won't work

    async def _probe(self, serial):
        """Name, iOS version and readiness of a just-plugged phone. Also triggers the Trust prompt."""
        try:
            lockdown = await create_using_usbmux(serial=serial, pair_timeout=0)
        except (PairingDialogResponsePendingError, PasswordRequiredError):
            return {"needs": "trust"}
        except UserDeniedPairingError:
            return {"needs": "retrust"}
        try:
            info = {
                "name": lockdown.all_values.get("DeviceName"),
                "model": lockdown.display_name,
                "ios": lockdown.product_version,
            }
            if not await lockdown.get_developer_mode_status():
                info["needs"] = "developer_mode"
                if serial in self.revealed:
                    return info
                self.revealed.add(serial)
                try:
                    # The Developer Mode switch is hidden in Settings until a dev tool asks for it.
                    await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                except Exception:
                    pass  # already visible, or this iOS doesn't need it
            else:
                self.probed[serial] = info  # only cache a phone that's ready to go
                self.udid, self.device = lockdown.udid, info
                self._save_state()
                await self._enable_wifi(lockdown)
            return info
        finally:
            await lockdown.close()

    async def status(self):
        """What the page shows. Read-only apart from identifying a newly plugged-in phone;
        reconnecting is the watchdog's job, so this never waits on a busy connection."""
        devices = [d for d in await list_devices() if d.connection_type == "USB"]
        if devices:
            serial = devices[0].serial
            device = self.probed.get(serial)
            if device is None:
                try:
                    device = await self._probe(serial)
                except Exception as e:
                    device = {"needs": "unknown", "error": f"{type(e).__name__}: {e}"}
        else:
            self.probed.clear()
            device = self.device

        # A USB session with the cable out is dead even if the watchdog hasn't cleaned it up yet.
        alive = self.sim is not None and (self.transport == "wifi" or bool(devices))
        if alive:
            connection = self.transport
        elif devices:
            connection = "usb"
        elif self.want and (self.restoring or not self.wifi_error):
            connection = "wifi-connecting"
        else:
            connection = "none"
        spoofing = alive and self.location is not None
        return {
            "plugged_in": bool(devices),
            "connection": connection,
            "wifi_error": None if spoofing else self.wifi_error,
            "spoofing": spoofing,
            "wanted": self.want,
            "location": self.location if spoofing else None,
            "device": device,
        }


phone = None  # created in main(), after we know no other copy is already running
places_lock = threading.Lock()


SHORT_MAPS_HOSTS = {"maps.app.goo.gl", "goo.gl"}


def resolve_maps_link(url):
    """Follow a shortened Google Maps share link to the full URL (which has the coordinates in it).

    Only Google's Maps short-link hosts are followed, so this can't be used to fetch arbitrary URLs.
    """
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or parts.hostname not in SHORT_MAPS_HOSTS:
        raise UserError("Only Google Maps share links (maps.app.goo.gl/…) can be opened.")
    if parts.hostname == "goo.gl" and not parts.path.startswith("/maps"):
        raise UserError("Only Google Maps share links (maps.app.goo.gl/…) can be opened.")
    req = urllib.request.Request(url.strip(), headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.geturl()
    except Exception:
        raise UserError("Couldn't open that Google Maps link. Check your internet, or paste the coordinates instead.")


def edit_places(change):
    """Apply change() to places.json and return the updated dict. change=None just reads it."""
    with places_lock:
        path = HERE / "places.json"
        try:
            places = json.loads(path.read_text())
            if not isinstance(places, dict):
                places = {}
        except FileNotFoundError:
            places = dict(DEFAULT_PLACES)  # first run: start with a few to try
        except (OSError, ValueError):
            places = {}  # hand-edited into something unreadable: start empty
        if change is not None:
            change(places)
            path.write_text(json.dumps(places, indent=2, ensure_ascii=False) + "\n")
        return places


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _local_only(self):
        """Only this computer's own page may talk to the server.

        Without this, any website open in the browser could send requests to localhost and move
        the phone. Host must be us (blocks DNS rebinding); a cross-site Origin is refused.
        """
        ours = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") in ours and (not origin or urllib.parse.urlsplit(origin).netloc in ours):
            return True
        self._send(403, {"error": "This page isn't allowed to control hidemyiphone."})
        return False

    def do_GET(self):
        if not self._local_only():
            return
        self.path = self.path.split("?", 1)[0]
        if self.path in ("/", "/index.html"):
            self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/places":
            self._send(200, edit_places(None))
        elif self.path == "/api/status":
            self._api(lambda: None)
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            self._post(body)
        except (ValueError, KeyError, TypeError):
            self._send(400, {"error": "That request didn't make sense."})

    def _post(self, body):
        if self.path == "/api/set":
            lat, lon = float(body["lat"]), float(body["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return self._send(400, {"error": "Coordinates out of range."})
            self._api(lambda: phone.run(phone.set(lat, lon)))
        elif self.path == "/api/clear":
            self._api(lambda: phone.run(phone.clear()))
        elif self.path == "/api/places/save":
            name = str(body.get("name", "")).strip()[:40]
            lat, lon = float(body["lat"]), float(body["lon"])
            if not name or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return self._send(400, {"error": "Give the spot a name."})

            def save(p):
                if name not in p and len(p) >= MAX_PLACES:
                    raise UserError(f"You can save {MAX_PLACES} spots. Remove one (×) to save this one.")
                p[name] = [round(lat, 6), round(lon, 6)]

            self._places(save)
        elif self.path == "/api/places/rename":
            old, new = str(body.get("old", "")), str(body.get("new", "")).strip()[:40]

            def rename(p):
                if not new:
                    raise UserError("A spot needs a name.")
                if new != old and new in p:
                    raise UserError(f"You already have a spot called {new}.")
                items = [(new if k == old else k, v) for k, v in p.items()]  # keep its place in the list
                p.clear()
                p.update(items)

            self._places(rename)
        elif self.path == "/api/resolve-link":
            try:
                self._send(200, {"url": resolve_maps_link(str(body.get("url", "")))})
            except UserError as e:
                self._send(409, {"error": str(e), "code": e.code})
        elif self.path == "/api/places/delete":
            self._places(lambda p: p.pop(str(body.get("name")), None))
        else:
            self._send(404, {"error": "not found"})

    def _places(self, change):
        try:
            self._send(200, edit_places(change))
        except UserError as e:
            self._send(409, {"error": str(e), "code": e.code})

    def _api(self, fn):
        """Run fn, then reply with fresh status (or the error)."""
        try:
            fn()
            self._send(200, phone.run(phone.status(), timeout=10))
        except UserError as e:
            self._send(409, {"error": str(e), "code": e.code})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})


def keep_awake():
    """Stop this computer from idle-sleeping while the server runs (sleep would drop the phone session).

    Closing a laptop lid still sleeps it on every OS unless it's on power with an external display.
    """
    pid = str(os.getpid())
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        # -i: no idle sleep, -s: no system sleep while on AC power; exits when we do (-w)
        subprocess.Popen(["caffeinate", "-i", "-s", "-w", pid])
        return "macOS caffeinate"
    if sys.platform == "win32":
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)  # cleared on exit
        return "Windows SetThreadExecutionState"
    if shutil.which("systemd-inhibit") and shutil.which("tail"):
        # holds a sleep/idle inhibitor for as long as our process lives
        subprocess.Popen([
            "systemd-inhibit", "--what=sleep:idle", "--who=hidemyiphone", "--why=Faking iPhone location",
            "--mode=block", "tail", f"--pid={pid}", "-f", "/dev/null",
        ])
        return "systemd-inhibit"
    return None


class Server(ThreadingHTTPServer):
    # On Windows, address reuse would let a second copy bind the same port and fight over the phone.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def main():
    url = f"http://localhost:{PORT}"
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        sys.exit(f"Port {PORT} is busy. hidemyiphone is probably already running: open {url}")
    global phone
    phone = Phone()
    print(f"hidemyiphone running at {url}  (Ctrl+C to stop and restore your real location)")
    how = keep_awake()
    print(f"Keeping this computer awake ({how})." if how else
          "Couldn't stop this computer from sleeping. Change its sleep settings so the fake location doesn't drop.")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nRestoring real location...")
        try:
            phone.run(phone.clear(), timeout=15)
        except Exception:
            pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
