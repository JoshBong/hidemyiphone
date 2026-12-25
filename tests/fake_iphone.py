"""A pretend iPhone for testing without hardware.

It stands in at pymobiledevice3's boundary, so hidemyiphone's own connect, retry and watchdog code all runs. It
follows the rules iOS does: a held spot survives losing the connection but not a restart, a live one ends with its
session, and freshly loaded developer tools only show up on a new connection.
"""

import asyncio
import time
import uuid
from types import SimpleNamespace

import hidemyiphone as core
from pymobiledevice3.exceptions import AlreadyMountedError, DeviceNotFoundError, PasswordRequiredError

UDID = "00008140-000000000000001E"


class FakeIPhone:
    def __init__(self, ios="27.2.1", tools="current", plugged=True):
        self.udid, self.ios, self.tools, self.plugged = UDID, ios, tools, plugged
        self.wireless = False  # reachable without the cable
        self.locked = False
        self.refuse_hold = False
        self.lose_replies = 0  # carry out this many commands but lose the connection before answering
        self.on_command = None  # called when a command arrives
        self.boot_id = str(uuid.uuid4())
        self.held = None  # {"spot": (lat, lon)} or {"points": [...], "speed": m/s, "at": time}
        self.live = None
        self.requests = []  # every CoreDevice action the phone received
        self.connections = 0
        self.tunnels = []
        self.apps = []
        self.files = {}  # (app, path) -> bytes

    def restart(self):
        self.boot_id, self.held, self.live = str(uuid.uuid4()), None, None
        self.drop()

    def unplug(self):
        self.plugged = False
        self.drop()

    def drop(self):
        self.live = None
        for t in self.tunnels:
            t.rsd = None
        self.tunnels.clear()

    def location(self):
        """What apps on the phone would see; None is the real location."""
        if self.held and "points" in self.held:
            here, _ = core.split_route(self.held["points"], self.held["speed"] * (time.time() - self.held["at"]))
            return tuple(here)
        return self.held["spot"] if self.held else self.live

    def install(self, patch):
        """Replace what hidemyiphone imports from pymobiledevice3. patch(name, value) sets a module attribute."""
        phone = self

        async def list_devices():
            return [SimpleNamespace(serial=phone.udid, connection_type="USB")] if phone.plugged else []

        async def create_using_usbmux(**_):
            if not phone.plugged:
                raise core.NoDeviceConnectedError()
            if phone.locked:
                raise PasswordRequiredError()
            return FakeLockdown(phone)

        async def auto_mount(provider, replace=False):
            if phone.tools and not replace:
                raise AlreadyMountedError()
            phone.tools = "current"

        class Installed:
            def __init__(self, _):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get_apps(self, _):
                return dict.fromkeys(phone.apps, {})

        class Files(Installed):
            @classmethod
            async def create(cls, lockdown, bundle_id, documents_only):
                files = cls(lockdown)
                files.app = bundle_id
                return files

            async def set_file_contents(self, path, data):
                phone.files[self.app, path] = data

        patch("InstallationProxyService", Installed)
        patch("HouseArrestService", Files)
        patch("list_devices", list_devices)
        patch("create_using_usbmux", create_using_usbmux)
        patch("auto_mount", auto_mount)
        patch("UserspaceRsdTunnel", lambda **kw: FakeTunnel(phone, **kw))
        patch("DvtProvider", FakeDvt)
        patch("LocationSimulation", FakeLiveSimulation)
        patch("tailscale_phone_ips", lambda: [])


class FakeLockdown:
    def __init__(self, phone):
        self.phone, self.udid, self.product_version = phone, phone.udid, phone.ios
        self.all_values, self.display_name = {"DeviceName": "Test iPhone"}, "iPhone 16 Pro Max"
        self.wifi_mac_address = "aa:bb:cc:dd:ee:ff"
        self.pair_record = {"HostID": "this computer"}

    async def get_developer_mode_status(self):
        return True

    async def get_enable_wifi_connections(self):
        return True

    async def get_value(self, **_):
        return {}

    async def close(self):
        pass


class FakeTunnel:
    def __init__(self, phone, serial=None, provider_factory=None):
        self.phone, self.wireless, self.rsd = phone, provider_factory is not None, None

    async def aopen(self):
        p = self.phone
        if p.locked:
            raise PasswordRequiredError()
        if not (p.wireless if self.wireless else p.plugged):
            raise DeviceNotFoundError(p.udid)
        p.connections += 1
        p.tunnels.append(self)
        self.rsd = FakeRsd(p)
        return self.rsd

    async def aclose(self):
        if self.rsd is not None:
            self.phone.live = None
        self.rsd = None


class FakeRsd(core.RemoteServiceDiscoveryService):
    def __init__(self, phone):
        self.phone, self.udid = phone, phone.udid
        services = {}
        if phone.tools == "current":
            services[core.HeldLocation.SERVICE_NAME] = {
                "Port": "1", "Properties": {"Features": [core.HeldLocation.FEATURE]},
            }
        self.peer_info = {
            "Services": services, "Properties": {"BootSessionUUID": phone.boot_id, "OSVersion": phone.ios},
        }

    def start_remote_service(self, name):
        self.get_service_port(name)
        return FakeCoreDeviceConnection(self.phone)


class FakeCoreDeviceConnection:
    def __init__(self, phone):
        self.phone = phone

    async def connect(self):
        pass

    async def close(self):
        pass

    async def send_receive_request(self, request):
        p = self.phone
        action, input_ = request["CoreDevice.actionIdentifier"].rsplit(".", 1)[1], request["CoreDevice.input"]
        p.requests.append((action, input_))
        if p.on_command:
            p.on_command()
            await asyncio.sleep(0.2)
        lost, p.lose_replies = p.lose_replies > 0, max(0, p.lose_replies - 1)
        if p.refuse_hold:
            if lost:
                p.drop()
                raise core.ConnectionTerminatedError()
            return {"CoreDevice.error": {"code": 1, "userInfo": {"NSLocalizedDescription": "nope"}}}
        if action == "setsimulatedlocation":
            p.held = {"spot": (input_["latitude"], input_["longitude"])}
        elif action == "clearsimulatedlocation":
            p.held = None
        elif action == "startlocationsimulation":
            points = [[w["latitude"], w["longitude"]] for w in input_["waypoints"]]
            p.held = {"points": points, "speed": input_["speed"], "at": time.time()}
        else:
            raise AssertionError(action)
        if lost:
            p.drop()
            raise core.ConnectionTerminatedError()
        return {"CoreDevice.output": {}}


class FakeDvt:
    def __init__(self, provider):
        self.phone = provider.phone

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


class FakeLiveSimulation(FakeDvt):
    def __init__(self, dvt):
        self.phone = dvt.phone

    async def set(self, lat, lon):
        self.phone.live = (lat, lon)

    async def clear(self):
        self.phone.live = None
