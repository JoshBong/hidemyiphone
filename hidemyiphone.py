"""hidemyiphone: set an iPhone's location from a map in your browser.

Run:  python hidemyiphone.py   then open http://localhost:8000
Set it up over a cable. On iOS 17+ the phone then holds the fake location by itself:
unplug it, close this program, leave the building. "Stop faking" (or restarting the
phone) brings the real location back. Older phones need this program to stay connected.
"""

import asyncio
import gzip
import ipaddress
import json
import math
import os
import platform
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import certifi
import ifaddr
from pymobiledevice3.bonjour import iter_browse_mobdev2, iter_browse_remotepairing
from pymobiledevice3.common import get_home_folder
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionTerminatedError,
    CoreDeviceError,
    DeviceFeatureNotSupportedError,
    DeviceNotFoundError,
    InvalidServiceError,
    MuxException,
    NoDeviceConnectedError,
    PairingDialogResponsePendingError,
    PasswordRequiredError,
    RemotePairingCompletedError,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import SERVICE_PORT, TcpLockdownClient, create_using_usbmux
from pymobiledevice3.osu.os_utils import get_os_utils
from pymobiledevice3.pair_records import (
    get_itunes_pairing_record,
    get_local_pairing_record,
    get_usbmux_pairing_record,
)
from pymobiledevice3.remote.core_device.location_service import LocationService
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.remote.siphash import validate_auth_tag
from pymobiledevice3.remote.tunnel_service import (
    PEER_ALT_IRK_KEY,
    CoreDeviceTunnelProxy,
    RemotePairingLockdownService,
    RemotePairingTunnelService,
)
from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel
from pymobiledevice3.service_connection import ServiceConnection
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.house_arrest import HouseArrestService
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.usbmux import list_devices

# The packaged Mac app's OpenSSL looks for CA certificates at the path of the machine that built it, so every
# HTTPS request (updates, city lookup, Maps links) failed on other Macs. Use the bundled certificates instead.
if getattr(sys, "frozen", False) and sys.platform == "darwin":
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())

HERE = Path(__file__).parent
ASSETS = Path(getattr(sys, "_MEIPASS", HERE))
HOST, PORT = "127.0.0.1", 8000
VERSION = "1.0.4"
SITE_URL = "https://hidemyiphone.joshhuang.me"
VERSION_URL = f"{SITE_URL}/version.json"
RELEASE_REPO = "JoshBong/hidemyiphone"
PHONE_APP_ID = "app.hidemyiphone"  # sideloading tools add their own suffix
UPDATE_CHECK_INTERVAL_S = 86400  # re-check once a day while running, besides at every start


def data_dir() -> Path:
    """User-writable config directory (app folder in dev, OS Application Support when packaged)."""
    if not getattr(sys, "frozen", False):
        return HERE
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "HideMyiPhone"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home()) / "HideMyiPhone"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "hidemyiphone"
    base.mkdir(parents=True, exist_ok=True)
    return base


MAX_PLACES = 100
MAX_RECENTS = 12
MAX_BODY_BYTES = 1 << 20  # a long route's points are the biggest thing the page sends
# The same page is also served from this website; when opened there it calls this program on localhost.
# Only these exact addresses may do that. Every other site is still refused.
WEBSITE_ORIGINS = {"https://hidemyiphone.joshhuang.me"}
# Extra host names this program answers to, for opening it from your phone through `tailscale serve`.
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("HIDEMYIPHONE_HOSTS", "").split(",") if h.strip()}
WIFI_TCP_TIMEOUT_S = 6.0  # pymobiledevice3 defaults to 1s, too short for a sleeping iPhone to wake
OSUTILS = get_os_utils()
_SKIP_IFACE_PREFIXES = ("lo", "utun", "tun", "tap", "awdl", "llw", "bridge", "ap", "gif", "stf", "anpi")
_DNSSD_HOST_RE = re.compile(r"can be reached at (\S+?):\d+")
SHORT_MAPS_HOSTS = {"maps.app.goo.gl", "goo.gl"}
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


class _ToolsLoaded(Exception):
    """Developer tools were just loaded on the phone; its new services only show up on a fresh connection."""


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _norm_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    parts = mac.strip().replace("-", ":").split(":")
    if len(parts) != 6:
        return None
    try:
        return ":".join(f"{int(p, 16):02x}" for p in parts)
    except ValueError:
        return None


def _set_gentle_keepalive(service: ServiceConnection | None) -> None:
    """Keep Wi-Fi TCP sockets alive across brief locked-phone radio pauses (45s tolerance)."""
    if service is None or service.writer is None:
        return
    sock = service.writer.get_extra_info("socket")
    if sock is None:
        return
    with suppress(OSError, TypeError, AttributeError):
        OSUTILS.set_keepalive(sock, after_idle_sec=15, interval_sec=5, max_fails=6)


# ---------------------------------------------------------------------------
# Wi-Fi discovery & direct TCP lockdown (100% public pymobiledevice3 APIs)
# ---------------------------------------------------------------------------


def _lan_network_info() -> tuple[set[str], list]:
    """Return (lan_ifaces, blocked_v6_nets) excluding loopback, VPN/tunnel, and Apple USB NCM links."""
    usb_ifaces = set()
    with suppress(Exception):
        for addr in (OSUTILS.usb_rsd_addresses() or {}).values():
            if "%" in addr:
                usb_ifaces.add(addr.split("%", 1)[1])

    lan_ifaces = set()
    blocked_v6_nets = []
    for ad in ifaddr.get_adapters():
        name, nice = ad.name, ad.nice_name or ad.name
        is_skipped = (
            name in usb_ifaces
            or nice in usb_ifaces
            or name.startswith(_SKIP_IFACE_PREFIXES)
            or nice.startswith(_SKIP_IFACE_PREFIXES)
        )
        has_routable = False
        for ip in ad.ips:
            raw = ip.ip if isinstance(ip.ip, str) else ip.ip[0]
            try:
                obj = ipaddress.ip_address(raw.split("%", 1)[0])
            except ValueError:
                continue
            if is_skipped:
                if obj.version == 6 and not obj.is_loopback and not obj.is_link_local:
                    with suppress(ValueError):
                        blocked_v6_nets.append(ipaddress.ip_network(f"{obj}/{ip.network_prefix}", strict=False))
                continue
            if not obj.is_loopback and not obj.is_link_local and not obj.is_unspecified:
                has_routable = True
        if has_routable and not is_skipped:
            lan_ifaces.add(name)
            lan_ifaces.add(nice)
    return lan_ifaces, blocked_v6_nets


def _addr_priority(addr: str, lan_ifaces: set[str], blocked_v6_nets: list) -> int | None:
    """Return sort priority (0=IPv4, 1=IPv6 link-local on LAN, 2=global IPv6), or None if not a LAN address."""
    if not addr:
        return None
    ip_part, sep, scope = addr.partition("%")
    try:
        obj = ipaddress.ip_address(ip_part)
    except ValueError:
        return None
    if obj.is_loopback or obj.is_unspecified or obj.is_multicast:
        return None
    if obj.version == 4:
        return None if obj.is_link_local else 0
    if obj.is_link_local:
        return 1 if (sep and scope in lan_ifaces) else None
    if sep and scope not in lan_ifaces:
        return None
    if any(obj in net for net in blocked_v6_nets):
        return None
    return 2


def _filter_sort_ips(ips, lan_ifaces=None, blocked_v6_nets=None) -> list[str]:
    if lan_ifaces is None or blocked_v6_nets is None:
        lan_ifaces, blocked_v6_nets = _lan_network_info()
    buckets: dict[int, list[str]] = {0: [], 1: [], 2: []}
    seen = set()
    for addr in ips:
        if not addr or addr in seen:
            continue
        prio = _addr_priority(addr, lan_ifaces, blocked_v6_nets)
        if prio is not None:
            seen.add(addr)
            buckets[prio].append(addr)
    return buckets[0] + buckets[1] + buckets[2]


@dataclass
class WifiInfo:
    """Everything captured over USB (or a prior Wi-Fi session) to find the phone without slow multicast."""

    ips: list[str] = field(default_factory=list)
    host: str | None = None
    mac: str | None = None  # current Private Wi-Fi MAC from BonjourFullServiceName
    hw_mac: str | None = None  # hardware WiFiAddress
    bonjour_instance: str | None = None

    @property
    def macs(self) -> set[str]:
        return {m for m in (_norm_mac(self.mac), _norm_mac(self.hw_mac)) if m}

    def remember(self, active_ip: str | None, extra_ips: list[str] = ()) -> None:
        merged = ([active_ip] if active_ip else []) + list(extra_ips) + list(self.ips)
        filtered = _filter_sort_ips(merged)
        if active_ip and active_ip in filtered:
            filtered.remove(active_ip)
            filtered.insert(0, active_ip)
        self.ips = filtered[:6]

    def to_dict(self) -> dict:
        return {
            "wifi_ip": self.ips[0] if self.ips else None,
            "wifi_ips": self.ips[:6],
            "wifi_host": self.host,
            "wifi_mac": self.mac,
            "hw_wifi_mac": self.hw_mac,
            "bonjour_instance": self.bonjour_instance,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WifiInfo":
        raw_ips = list(data.get("wifi_ips") or [])
        if data.get("wifi_ip") and data["wifi_ip"] not in raw_ips:
            raw_ips.insert(0, data["wifi_ip"])
        return cls(
            ips=_filter_sort_ips(raw_ips)[:6],
            host=data.get("wifi_host"),
            mac=_norm_mac(data.get("wifi_mac")),
            hw_mac=_norm_mac(data.get("hw_wifi_mac")),
            bonjour_instance=data.get("bonjour_instance"),
        )


def _resolve_mdns_host_sync(host: str) -> list[str]:
    """Resolve a .local hostname through the OS resolver (macOS mDNSResponder cache + Sleep Proxy)."""
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host.rstrip("."), SERVICE_PORT, type=socket.SOCK_STREAM)
    except OSError:
        return []
    out = []
    for family, _, _, _, sockaddr in infos:
        ip = sockaddr[0]
        if family == socket.AF_INET6 and ip.lower().startswith("fe80:") and len(sockaddr) >= 4 and sockaddr[3]:
            with suppress(OSError):
                ip = f"{ip}%{socket.if_indextoname(sockaddr[3])}"
        out.append(ip)
    return out


def _neighbor_ips_sync(macs: set[str], lan_ifaces: set[str]) -> list[str]:
    """Read OS ARP / NDP tables to find current LAN IPs for the phone's Wi-Fi MAC(s)."""
    if not macs:
        return []
    found = []
    if sys.platform == "darwin":
        with suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                m = re.search(r"\((\d+\.\d+\.\d+\.\d+)\)\s+at\s+([0-9a-fA-F:]+)\s+on\s+(\S+)", line)
                if m and _norm_mac(m.group(2)) in macs and m.group(3) in lan_ifaces:
                    found.append(m.group(1))
        with suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(["ndp", "-an"], capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[1] != "(incomplete)" and _norm_mac(parts[1]) in macs:
                    if parts[2] in lan_ifaces:
                        found.append(parts[0])
    elif sys.platform == "win32":
        with suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and _norm_mac(parts[1]) in macs:
                    found.append(parts[0])
    else:
        with suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(["ip", "neigh", "show"], capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                parts = line.split()
                if "lladdr" in parts and "dev" in parts:
                    ip = parts[0]
                    dev = parts[parts.index("dev") + 1]
                    mac = _norm_mac(parts[parts.index("lladdr") + 1])
                    if mac in macs and dev in lan_ifaces:
                        found.append(f"{ip}%{dev}" if ip.lower().startswith("fe80:") else ip)
    return found


async def _dnssd_resolve_host(instance: str, timeout: float = 1.5) -> str | None:
    """Resolve a Bonjour instance to its .local hostname via macOS mDNSResponder."""
    if sys.platform != "darwin" or not instance or not shutil.which("dns-sd"):
        return None
    proc = await asyncio.create_subprocess_exec(
        "dns-sd", "-L", instance, "_apple-mobdev2._tcp", "local.",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            line = await asyncio.wait_for(proc.stdout.readline(), rem)
            if not line:
                return None
            m = _DNSSD_HOST_RE.search(line.decode(errors="replace"))
            if m:
                return m.group(1).rstrip(".")
    except asyncio.TimeoutError:
        return None
    finally:
        with suppress(ProcessLookupError):
            proc.terminate()
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), 1)


async def _gather_wifi_candidates(wifi: WifiInfo) -> tuple[list[str], str | None]:
    """Gather LAN-filtered candidate IPs from cache, ARP/NDP, OS .local resolver, and macOS dns-sd."""
    lan_ifaces, blocked_v6 = _lan_network_info()
    candidates = list(wifi.ips)
    host = wifi.host

    if wifi.macs:
        candidates.extend(await asyncio.to_thread(_neighbor_ips_sync, wifi.macs, lan_ifaces))

    resolved_from_host = []
    if host:
        with suppress(asyncio.TimeoutError):
            resolved_from_host = await asyncio.wait_for(asyncio.to_thread(_resolve_mdns_host_sync, host), 2.5)
            candidates.extend(resolved_from_host)

    # On macOS, resolve the Bonjour instance to a .local host if we don't know it yet or it yielded no IPs.
    if wifi.bonjour_instance and (not host or not resolved_from_host):
        found_host = await _dnssd_resolve_host(wifi.bonjour_instance, timeout=1.5)
        if found_host:
            host = found_host
            with suppress(asyncio.TimeoutError):
                candidates.extend(await asyncio.wait_for(asyncio.to_thread(_resolve_mdns_host_sync, host), 2.5))

    return _filter_sort_ips(candidates, lan_ifaces, blocked_v6), host


async def _load_pair_records(udid: str) -> list[dict]:
    """Load known lockdown pair records for this UDID using public pymobiledevice3 APIs."""
    records = []
    seen_hosts = set()
    for rec in (
        await get_usbmux_pairing_record(udid),
        get_itunes_pairing_record(udid),
        get_local_pairing_record(udid, get_home_folder()),
    ):
        if not rec or "HostID" not in rec or rec["HostID"] in seen_hosts:
            continue
        seen_hosts.add(rec["HostID"])
        records.append(rec)
    return records


class _WifiLockdown(TcpLockdownClient):
    """TcpLockdownClient with a real wake timeout and gentle keepalive on every Wi-Fi service socket."""

    async def create_service_connection(self, port, ssl_context=None, strip_ssl=False):
        service = await ServiceConnection.create_using_tcp(
            self.hostname,
            port,
            keep_alive=False,
            ssl_context=ssl_context,
            strip_ssl=strip_ssl,
            create_connection_timeout=WIFI_TCP_TIMEOUT_S,
        )
        _set_gentle_keepalive(service)
        return service


async def _connect_tcp_lockdown(ip: str, udid: str, records: list[dict]) -> _WifiLockdown:
    last_locked = None
    for pair_record in records:
        service = await ServiceConnection.create_using_tcp(
            ip, SERVICE_PORT, keep_alive=False, create_connection_timeout=WIFI_TCP_TIMEOUT_S
        )
        _set_gentle_keepalive(service)
        try:
            lockdown = await _WifiLockdown.create(
                service,
                identifier=udid,
                autopair=False,
                pair_record=pair_record,
                port=SERVICE_PORT,
                hostname=ip,
                keep_alive=False,
            )
        except PasswordRequiredError as e:
            await service.close()
            last_locked = e
            continue
        except BaseException:
            await service.close()
            raise
        if lockdown.paired and lockdown.udid == udid:
            return lockdown
        await lockdown.close()
    if last_locked is not None:
        raise last_locked
    raise DeviceNotFoundError(udid, f"Device at {ip} did not accept our pair record")


async def _race_tcp_lockdown(ips: list[str], udid: str, records: list[dict]) -> tuple[str | None, _WifiLockdown | None]:
    """Race direct unicast TCP connects so a sleeping phone wakes without stalling behind dead IPs."""
    if not ips or not records:
        return None, None
    tasks = {asyncio.create_task(_connect_tcp_lockdown(ip, udid, records)): ip for ip in ips[:6]}
    pending = set(tasks)
    locked_err = None
    winner = (None, None)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                ip = tasks[t]
                try:
                    ld = t.result()
                except PasswordRequiredError as e:
                    locked_err = e
                    continue
                except BaseException:
                    continue
                if winner[0] is None:
                    winner = (ip, ld)
                else:
                    with suppress(Exception):
                        await ld.close()
            if winner[0] is not None:
                break
    finally:
        for t in pending:
            t.cancel()
        if pending:
            for r in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(r, TcpLockdownClient):
                    with suppress(Exception):
                        await r.close()
    if winner[0] is not None:
        return winner
    if locked_err is not None:
        raise locked_err
    return None, None


async def connect_wifi_lockdown(udid: str, wifi: WifiInfo) -> tuple[str, _WifiLockdown, dict]:
    """Connect to a paired iPhone over Wi-Fi without relying on flaky raw multicast.

    1. Direct unicast TCP wake to cached + ARP/NDP + OS .local IPs (6s connect timeout).
    2. Cold-network raw mDNS fallback (filtered to LAN interfaces so USB NCM IPs are never used).
    Raises PasswordRequiredError immediately once the phone itself refuses due to lock state.
    """
    records = await _load_pair_records(udid)
    if not records:
        raise DeviceNotFoundError(udid, "No Wi-Fi pairing record for this iPhone. Plug it in once.")

    candidates, host = await _gather_wifi_candidates(wifi)
    meta: dict = {"host": host, "extra_ips": candidates}

    # 1. Fast path: parallel direct unicast TCP wake
    if candidates:
        ip, lockdown = await _race_tcp_lockdown(candidates, udid, records)
        if lockdown is not None:
            return ip, lockdown, meta

    # 2. Cold-network fallback: raw mDNS browse (useful on Windows/Linux or after switching Wi-Fi networks)
    lan_ifaces, blocked_v6 = _lan_network_info()
    try:
        answers = iter_browse_mobdev2(timeout=4.0)
        try:
            async for answer in answers:
                if "@" not in answer.instance:
                    continue
                mac = _norm_mac(answer.instance.split("@", 1)[0])
                addrs = _filter_sort_ips([a.full_ip for a in answer.addresses], lan_ifaces, blocked_v6)
                if not addrs:
                    continue
                ip, lockdown = await _race_tcp_lockdown(addrs, udid, records)
                if lockdown is None:
                    continue
                meta["host"] = answer.host.rstrip(".") if answer.host else host
                meta["mac"] = mac or wifi.mac
                meta["bonjour_instance"] = answer.instance.removesuffix("._apple-mobdev2._tcp.local.")
                meta["extra_ips"] = addrs + candidates
                return ip, lockdown, meta
        finally:
            await answers.aclose()
    except OSError:
        pass

    raise DeviceNotFoundError(udid, "iPhone not found on this Wi-Fi")


# ---------------------------------------------------------------------------
# Phone-held simulation: iOS runs the fake location itself, nothing has to stay connected
# ---------------------------------------------------------------------------


class HeldLocation(LocationService):
    """Hands a spot or a whole route to the phone, which keeps it until told otherwise or restarted.

    This is what Xcode's `devicectl device simulate location` uses. The older DVT service (LocationSimulation)
    ends as soon as its connection does. How to call it was learned from github.com/meekwilliam/changemylocation.
    """

    FEATURE = "com.apple.coredevice.feature.simulatelocation"

    @classmethod
    def offered_by(cls, provider) -> bool:
        if not isinstance(provider, RemoteServiceDiscoveryService):
            return False
        try:
            provider.require_feature(cls.SERVICE_NAME, cls.FEATURE)
            return True
        except (InvalidServiceError, DeviceFeatureNotSupportedError):
            return False

    async def _act(self, action: str, input_: dict) -> None:
        await self.invoke(self.FEATURE, input_, action_identifier=f"com.apple.coredevice.action.{action}")

    async def set(self, lat: float, lon: float) -> None:
        await self._act("setsimulatedlocation", {"latitude": float(lat), "longitude": float(lon)})

    async def clear(self) -> None:
        await self._act("clearsimulatedlocation", {})

    async def play(self, points: list, speed_mps: float) -> None:
        await self._act("startlocationsimulation", {
            "waypoints": [{"latitude": float(la), "longitude": float(lo)} for la, lo in points],
            "speed": float(speed_mps),
            "pacing": {"distance": {"_0": ROUTE_STEP_M}},
        })


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

ROUTE_STEP_M = 5.0  # how often the phone reports a new position while moving
MAX_ROUTE_POINTS = 1500
MAX_STOPS = 10
MAX_SPEED_KMH = 1000
# mode -> (road network on routing.openstreetmap.de, usual speed in km/h)
ROUTE_MODES = {"walk": ("foot", 5.0), "bike": ("bike", 16.0), "drive": ("car", 45.0)}


def _metres(a, b) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dlon = math.radians(b[1] - a[1])
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlon / 2) ** 2
    return 2 * 6_371_008.8 * math.asin(min(1.0, math.sqrt(h)))


def _wrap_lon(lon: float) -> float:
    return (lon + 180) % 360 - 180


def thin_route(points: list) -> list:
    """Drop points a few metres apart and cap the total; the phone only needs the turns."""
    kept = [points[0]]
    for p in points[1:-1]:
        if _metres(kept[-1], p) >= 3:
            kept.append(p)
    if len(kept) >= MAX_ROUTE_POINTS:
        step = math.ceil(len(kept) / (MAX_ROUTE_POINTS - 1))
        kept = kept[::step]
    kept.append(points[-1])
    return [[round(la, 6), round(lo, 6)] for la, lo in kept]


def route_length(points: list) -> float:
    return sum(_metres(a, b) for a, b in zip(points, points[1:]))


def split_route(points: list, done_m: float) -> tuple[list, list]:
    """Return (position after done_m metres, the points still ahead starting from that position)."""
    for i, (a, b) in enumerate(zip(points, points[1:])):
        leg = _metres(a, b)
        if done_m < leg:
            f = done_m / leg
            # Go the short way round when a leg crosses the date line.
            dlon = _wrap_lon(b[1] - a[1])
            here = [a[0] + (b[0] - a[0]) * f, _wrap_lon(a[1] + dlon * f)]
            return here, [here, *points[i + 1:]]
        done_m -= leg
    return list(points[-1]), [points[-1]]


def plan_route(stops: list, mode: str) -> dict:
    """Ask a public server for a route along real roads; straight lines if there is none.

    Only the backup: normally the page works out the route itself (router.js) and sends it along.
    """
    network = ROUTE_MODES[mode][0]
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in stops)
    # Full street detail for anything local; a simplified line is plenty for a cross-country drive.
    detail = "full" if route_length(stops) < 300_000 else "simplified"
    url = (
        f"https://routing.openstreetmap.de/routed-{network}/route/v1/driving/{coords}"
        f"?overview={detail}&geometries=geojson"
    )
    points, on_roads = [list(s) for s in stops], False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"hidemyiphone/{VERSION} (+{SITE_URL})"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read(16_000_000).decode())
        line = [[float(lat), float(lon)] for lon, lat in data["routes"][0]["geometry"]["coordinates"]]
        if len(line) >= 2:
            points, on_roads = line, True
    except Exception:
        pass
    return make_plan(points, mode, on_roads)


def make_plan(points: list, mode: str, on_roads: bool) -> dict:
    points = thin_route(points)
    return {
        "points": points, "distance_m": route_length(points), "on_roads": on_roads, "speed_kmh": ROUTE_MODES[mode][1],
    }


# ---------------------------------------------------------------------------
# RemotePairing: reaches the phone where lockdown over Wi-Fi can't, e.g. through Tailscale
# ---------------------------------------------------------------------------

REMOTE_PORT = 49152  # where RemotePairing usually listens; the phone's Bonjour record names the real one
REMOTE_HEAD_START_S = 2.5
_TAILSCALE_CLIS = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
    r"C:\Program Files\Tailscale\tailscale.exe",
)


def remote_record_path(udid: str) -> Path:
    return data_dir() / f"remote_{re.sub(r'[^0-9A-Za-z-]', '', udid)}.plist"


class _OurPairRecord:
    """Keeps our RemotePairing record in our own folder, under an identity that never changes.

    pymobiledevice3 derives this computer's identity from its hostname. Many networks rename a laptop as it
    joins, and the phone then stops recognising it.
    """

    @property
    def pair_record_path(self) -> Path:
        return remote_record_path(self.remote_identifier)

    def save_pair_record(self) -> None:
        super().save_pair_record()
        path = self.pair_record_path
        record = plistlib.loads(path.read_bytes())
        record["host_identifier"] = self.identifier
        path.write_bytes(plistlib.dumps(record))
        with suppress(OSError):
            path.chmod(0o600)


class _RemotePairOverUsb(_OurPairRecord, RemotePairingLockdownService):
    pass


class _RemoteTunnel(_OurPairRecord, RemotePairingTunnelService):
    pass


async def pair_remote(lockdown) -> None:
    """Create or check our RemotePairing record. Over a trusted cable iOS does this without asking."""
    service = await _RemotePairOverUsb.create(lockdown)
    try:
        if not service.pair_record_path.exists():
            service.identifier = str(uuid.uuid4()).upper()
        with suppress(RemotePairingCompletedError):
            await service.connect(autopair=True)
    finally:
        await service.close()


async def find_remote_port(udid: str, timeout: float = 4.0) -> int | None:
    """Read the phone's RemotePairing port from its Bonjour record, which only a paired computer can recognise."""
    try:
        alt_irk = plistlib.loads(remote_record_path(udid).read_bytes())[PEER_ALT_IRK_KEY]
    except (OSError, KeyError, ValueError):
        return None
    answers = iter_browse_remotepairing(timeout=timeout)
    try:
        async for answer in answers:
            ident, tag = answer.properties.get("identifier"), answer.properties.get("authTag")
            if ident and tag and validate_auth_tag(alt_irk, ident, tag):
                return answer.port
    except OSError:
        pass
    finally:
        await answers.aclose()
    return None


def tailscale_phone_ips() -> list[str]:
    """Tailscale addresses of the iPhones/iPads on your tailnet (IPv4 first); empty without Tailscale."""
    cli = shutil.which("tailscale") or next((c for c in _TAILSCALE_CLIS if os.path.exists(c)), None)
    if cli is None:
        return []
    try:
        out = subprocess.run(
            [cli, "status", "--json"], capture_output=True, text=True, timeout=4,
            env={**os.environ, "TAILSCALE_BE_CLI": "1"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        peers = (json.loads(out).get("Peer") or {}).values()
        ips = [ip for p in peers if p.get("OS") == "iOS" for ip in p.get("TailscaleIPs") or []]
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return []
    return sorted(ips, key=lambda ip: ":" in ip)


async def _answers(addrs: list[tuple[str, int]], timeout: float = 3.0) -> bool:
    """Whether any of these addresses accepts a TCP connection right now."""

    async def one(host, port):
        _, writer = await asyncio.open_connection(host, port)
        writer.close()

    tasks = [asyncio.create_task(one(h, p)) for h, p in addrs]
    try:
        for t in asyncio.as_completed(tasks, timeout=timeout):
            with suppress(OSError):
                await t
                return True
    except asyncio.TimeoutError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return False


# ---------------------------------------------------------------------------
# Phone session & background watchdog
# ---------------------------------------------------------------------------


@dataclass
class Session:
    """One live connection to the phone and the simulation service we talk to over it."""

    stack: AsyncExitStack
    tunnel: UserspaceRsdTunnel | None
    sim: HeldLocation | LocationSimulation
    transport: str  # "usb" | "wifi"
    held: bool = False  # the phone keeps the spot itself (HeldLocation), so losing this session doesn't matter
    boot_id: str | None = None  # changes when the phone restarts, which is what ends a held spot
    tailnet: bool = False  # wireless session that came in through Tailscale
    location: dict | None = None  # live (not held) sessions only: what this session is feeding the phone
    last_beat: float = field(default_factory=time.monotonic)

    @property
    def alive(self) -> bool:
        return self.tunnel is None or self.tunnel.rsd is not None

    async def aclose(self) -> None:
        with suppress(BaseException):
            await asyncio.wait_for(self.stack.aclose(), 5)
        # Always release the process-global UserspaceRsdTunnel singleton even if stack.aclose timed out.
        if self.tunnel is not None:
            with suppress(BaseException):
                await asyncio.wait_for(self.tunnel.aclose(), 5)


class Phone:
    """Fakes one iPhone's location over USB, Wi-Fi or Tailscale.

    iOS 17+ with current developer tools: the phone holds a spot or plays a route by itself ("held"), so we only
    connect to change something. Otherwise the fake location lasts only while the DVT session stays open ("live"):
    we keep one Session alive, and a watchdog reconnects and puts the spot back when it drops.

    All device I/O runs on one asyncio loop in a background thread.
    """

    TICK_S = 3
    RETRY_SCHEDULE = (4, 6, 8, 10)
    LOCKED_RETRY_S = 5
    HEARTBEAT_USB_S = 30
    HEARTBEAT_WIFI_S = 20
    IDLE_WIRELESS_S = 60  # a held spot needs no connection, so don't keep the phone's radio busy
    WIRELESS_CHECK_S = 30
    SET_TIMEOUT_S = 12
    CONNECT_TIMEOUT_S = 150  # first USB connect can download Apple's developer image
    WIFI_CONNECT_TIMEOUT_S = 40
    LATE_JOB_S = 600  # a scheduled route this late (computer was asleep) is skipped, not started
    STATE = data_dir() / "state.json"

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self._lock: asyncio.Lock | None = None
        self._probe_lock: asyncio.Lock | None = None
        self.session: Session | None = None
        self.want: dict | None = None  # where the phone should be (a route's last point while it plays)
        self.held = False  # the phone confirmed it is holding `want` / playing `route` by itself
        self.unsure = False  # a hold/stop was sent but never answered: the phone may or may not have done it
        self.boot_id: str | None = None
        self.verify_hold = False  # phone came back on the cable: check it didn't restart meanwhile
        self.stop_requested = False  # a held spot must be cleared as soon as the phone can be reached
        self.route: dict | None = None
        self.stop_at: float | None = None
        self.jobs: list[dict] = []
        self.notice: str | None = None
        self.no_hold = False  # this phone refused HeldLocation; use the live service
        self.udid: str | None = None
        self.device: dict | None = None
        self.wifi = WifiInfo()
        self.remote_port: int | None = None
        self.reach = {"wifi": False, "tailscale": False}  # checked while on the cable, not guessed
        self.tailnet_session = False
        self.restoring = False
        self.wifi_error: str | None = None
        self.next_try = 0.0
        self.fail_count = 0
        self.had_usb = False
        self.last_tick_wall = time.time()
        self.probed: dict[str, dict] = {}
        self.revealed: set[str] = set()
        self._restore_task: asyncio.Task | None = None
        self._restore_transport: str | None = None
        self._connect_task: asyncio.Task | None = None
        self._check_task: asyncio.Task | None = None
        self._job_task: asyncio.Task | None = None
        self._drive_task: asyncio.Task | None = None
        self._next_check = 0.0
        self._port_checked = False
        self._swapped_tools = False
        self._load_state()
        asyncio.run_coroutine_threadsafe(self._watch(), self.loop)

    # -- saved state -------------------------------------------------------

    def _load_state(self) -> None:
        try:
            s = json.loads(self.STATE.read_text())
            self.want, self.udid, self.device = s.get("want"), s.get("udid"), s.get("device")
            self.wifi = WifiInfo.from_dict(s)
            self.remote_port = s.get("remote_port")
            self.held, self.boot_id = bool(s.get("held")), s.get("boot_id")
            self.unsure = bool(s.get("unsure"))
            self.stop_requested = bool(s.get("stop_requested"))
            self.route, self.stop_at = s.get("route"), s.get("stop_at")
            self.jobs = list(s.get("jobs") or [])
        except (OSError, ValueError):
            pass

    def _save_state(self) -> None:
        try:
            payload = {
                "want": self.want,
                "udid": self.udid,
                "device": self.device,
                "held": self.held,
                "unsure": self.unsure,
                "boot_id": self.boot_id,
                "stop_requested": self.stop_requested,
                "route": self.route,
                "stop_at": self.stop_at,
                "jobs": self.jobs,
                "remote_port": self.remote_port,
                **self.wifi.to_dict(),
            }
            _atomic_write(self.STATE, json.dumps(payload))
        except OSError:
            pass

    def _select_udid(self, udid: str) -> None:
        if self.udid and self.udid != udid:
            # A different phone: nothing we remember about the old one's spot or addresses applies.
            self.wifi = WifiInfo()
            self.remote_port = None
            self.reach = {"wifi": False, "tailscale": False}
            if self.held or self.unsure:
                name = (self.device or {}).get("name") or "Your other iPhone"
                self.notice = f"{name} is still holding its fake spot. Restart it to bring its real location back."
            self._forget_spot()
            self.no_hold = self._swapped_tools = False
        self.udid = udid

    def _forget_spot(self) -> None:
        self.want = self.route = self.stop_at = self.boot_id = self.wifi_error = None
        self.held = self.unsure = self.verify_hold = self.stop_requested = False
        self.fail_count = 0
        self._save_state()

    def _apply_wifi_meta(self, active_ip: str | None, meta: dict) -> None:
        if meta.get("host"):
            self.wifi.host = meta["host"]
        if meta.get("mac"):
            self.wifi.mac = meta["mac"]
        if meta.get("bonjour_instance"):
            self.wifi.bonjour_instance = meta["bonjour_instance"]
        self.wifi.remember(active_ip, meta.get("extra_ips") or ())
        self._save_state()

    # -- small helpers -----------------------------------------------------

    def run(self, coro, timeout=180):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _guard(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _get_probe_lock(self) -> asyncio.Lock:
        if self._probe_lock is None:
            self._probe_lock = asyncio.Lock()
        return self._probe_lock

    def _session_alive(self) -> bool:
        return self.session is not None and self.session.alive

    @property
    def needs_running(self) -> bool:
        """Whether quitting now would drop something: a live spoof, a timer, a schedule or an unfinished stop."""
        return bool((self.want and not self.held) or self.stop_at or self.jobs or self.stop_requested)

    def route_done_m(self) -> float:
        r = self.route
        moved = 0.0 if r["paused"] else max(0.0, time.time() - r["started_at"]) * r["speed_mps"]
        return min(r["distance_m"], r["done_m"] + moved)

    def position(self) -> dict | None:
        """Where the phone should be right now (estimated along the route while one plays)."""
        if self.route:
            (lat, lon), _ = split_route(self.route["points"], self.route_done_m())
            return {"lat": lat, "lon": lon}
        return self.want

    async def _teardown(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            await session.aclose()

    async def _usb_devices_checked(self) -> tuple[list, bool]:
        try:
            devs = [d for d in await list_devices() if d.connection_type == "USB"]
            return devs, False
        except (MuxException, ConnectionRefusedError, FileNotFoundError, OSError):
            return [], sys.platform == "win32"

    async def _usb_devices(self) -> list:
        devs, _ = await self._usb_devices_checked()
        return devs

    def _pick_usb_serial(self, devices: list) -> str | None:
        if not devices:
            return None
        if self.udid:
            for d in devices:
                if d.serial == self.udid:
                    return d.serial
        return devices[0].serial

    async def _cancel_task(self, task: asyncio.Task | None) -> None:
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(task), 5)

    def _unreachable(self) -> str:
        if self.reach["tailscale"]:
            return (
                "Can't reach your iPhone. Check that Tailscale is on and the phone has joined a Wi-Fi network "
                "(any network works), or plug it in."
            )
        return (
            "Can't reach your iPhone. Put it on the same Wi-Fi as this computer and unlock it, or plug it in. "
            "Campus and hotel Wi-Fi often block this; Tailscale on both devices gets around it."
        )

    # -- connecting --------------------------------------------------------

    async def _open_session(self, transport: str) -> Session:
        timeout = self.CONNECT_TIMEOUT_S if transport == "usb" else self.WIFI_CONNECT_TIMEOUT_S
        for attempt in (1, 2, 3):
            task = asyncio.create_task(self._connect(transport, may_reload_tools=attempt < 3))
            self._connect_task = task
            try:
                session = await asyncio.wait_for(task, timeout)
                break
            except _ToolsLoaded:
                continue
            finally:
                if self._connect_task is task:
                    self._connect_task = None
        if (self.held or self.unsure) and session.boot_id and self.boot_id and session.boot_id != self.boot_id:
            # The phone restarted since we set this, and a restart ends the simulation.
            if self.route:
                self.want = self.position()
                self.route = None
                self.notice = "Your iPhone restarted, which ended the route. Its last spot was put back."
            self.held = self.unsure = False
            if self.stop_requested:
                self._forget_spot()
        self.verify_hold = False
        return session

    async def _lan_provider(self) -> TunnelProvider:
        ip, lockdown, meta = await connect_wifi_lockdown(self.udid, self.wifi)
        self._apply_wifi_meta(ip, meta)
        try:
            return TunnelProvider(await CoreDeviceTunnelProxy.create(lockdown), lockdown)
        except BaseException:
            await lockdown.close()
            raise

    async def _remote_provider(self) -> TunnelProvider:
        """RemotePairing to the phone's Tailscale address, or its Wi-Fi one if iOS won't serve lockdown there."""
        if not remote_record_path(self.udid).exists():
            raise DeviceNotFoundError(self.udid, "Not set up for Tailscale yet. Plug it in once.")
        tail_ips = await asyncio.to_thread(tailscale_phone_ips)
        ports = list(dict.fromkeys(p for p in (self.remote_port, REMOTE_PORT) if p))
        addrs = [(ip, port) for ip in [*tail_ips, *self.wifi.ips[:3]] for port in ports]
        answering = await asyncio.gather(*(_answers([a], 5) for a in addrs))
        for (ip, port), up in zip(addrs, answering):
            if not up:
                continue
            service = _RemoteTunnel(self.udid, ip, port, connect_timeout=5)
            try:
                await asyncio.wait_for(service.connect(), 12)
            except BaseException as e:
                await service.close()
                if isinstance(e, Exception):
                    continue  # another device, or a stale record: try the next address
                raise
            self.remote_port, self.tailnet_session = port, ip in tail_ips
            return TunnelProvider(service)
        raise DeviceNotFoundError(self.udid, "iPhone not found over Tailscale")

    async def _wireless_provider(self) -> TunnelProvider:
        """Try the same Wi-Fi first, then RemotePairing alongside it; the first to connect wins."""
        self.tailnet_session = False
        lan = asyncio.create_task(self._lan_provider())
        pending, errors, winner = {lan}, [], None
        try:
            await asyncio.wait({lan}, timeout=REMOTE_HEAD_START_S)
            if not lan.done() or lan.exception():
                pending.add(asyncio.create_task(self._remote_provider()))
            while pending and winner is None:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if t.exception():
                        errors.append(t.exception())
                    elif winner is None:
                        winner = t.result()
                    else:
                        await self._close_provider(t.result())
        finally:
            for t in pending:
                t.cancel()
            for r in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(r, TunnelProvider):
                    await self._close_provider(r)
        if winner is not None:
            return winner
        # "It's locked" is something the person can fix, so prefer it over "not found".
        raise next((e for e in errors if isinstance(e, PasswordRequiredError)), errors[0])

    @staticmethod
    async def _close_provider(provider: TunnelProvider) -> None:
        with suppress(Exception):
            await provider.service.close()
        if provider.lockdown is not None:
            with suppress(Exception):
                await provider.lockdown.close()

    async def _load_tools(self, provider, transport: str, may_reload: bool) -> Exception | None:
        """Make sure Apple's developer tools are on the phone. Returns a mount error worth raising later, if any."""
        try:
            await auto_mount(provider)
        except AlreadyMountedError:
            rsd = isinstance(provider, RemoteServiceDiscoveryService)
            if (
                rsd and transport == "usb" and may_reload and not self._swapped_tools
                and not HeldLocation.offered_by(provider)
            ):
                # An older image (say, from an old Xcode) is loaded, without the service that lets the phone hold
                # a spot. Try the current one, once; if that fails we carry on with the live service.
                self._swapped_tools = True
                with suppress(Exception):
                    await auto_mount(provider, replace=True)
                raise _ToolsLoaded
            return None
        except Exception as e:
            # On a locked Wi-Fi reconnect the image is usually already there; try the services before giving up.
            if transport == "wifi":
                return e
            raise
        if isinstance(provider, RemoteServiceDiscoveryService) and may_reload:
            raise _ToolsLoaded
        return None

    async def _connect(self, transport: str, may_reload_tools: bool = True) -> Session:
        stack = AsyncExitStack()
        tunnel = None
        try:
            if transport == "usb":
                serial = self._pick_usb_serial(await self._usb_devices())
                try:
                    lockdown = await create_using_usbmux(serial=serial, connection_type="USB", pair_timeout=0)
                except NoDeviceConnectedError:
                    raise UserError("No iPhone found. Plug it in with a cable and unlock it.")
                except PairingDialogResponsePendingError:
                    raise UserError("Unlock the phone and tap Trust, then try again.")
                except UserDeniedPairingError:
                    raise UserError("The phone said Don't Trust. Unplug, replug, and tap Trust.")
                try:
                    if not await lockdown.get_developer_mode_status():
                        raise UserError(
                            "Developer Mode is off. On the phone: Settings > Privacy & Security > "
                            "Developer Mode, turn it on, restart, and confirm."
                        )
                    udid = lockdown.udid
                    info = {
                        **self.probed.get(udid, {}),
                        "name": lockdown.all_values.get("DeviceName"),
                        "model": lockdown.display_name,
                        "ios": lockdown.product_version,
                    }
                    self._select_udid(udid)
                    self.device = info
                    self.probed[udid] = info
                    major = int(lockdown.product_version.split(".")[0])
                    await self._prepare_wifi(lockdown)
                except BaseException:
                    await lockdown.close()
                    raise

                if major >= 17:
                    await lockdown.close()
                    tunnel = UserspaceRsdTunnel(serial=udid)
                    provider = await tunnel.aopen()
                    stack.push_async_callback(tunnel.aclose)
                else:
                    stack.push_async_callback(lockdown.close)
                    provider = lockdown
            else:
                ios_major = int(str((self.device or {}).get("ios", "17")).split(".")[0])
                if ios_major < 17:
                    assert self.udid is not None
                    ip, lockdown, meta = await connect_wifi_lockdown(self.udid, self.wifi)
                    self._apply_wifi_meta(ip, meta)
                    stack.push_async_callback(lockdown.close)
                    provider = lockdown
                else:
                    tunnel = UserspaceRsdTunnel(provider_factory=self._wireless_provider)
                    provider = await tunnel.aopen()
                    stack.push_async_callback(tunnel.aclose)

            mount_err = await self._load_tools(provider, transport, may_reload_tools)
            session = Session(stack=stack, tunnel=tunnel, sim=None, transport=transport)
            session.tailnet = transport == "wifi" and self.tailnet_session
            if isinstance(provider, RemoteServiceDiscoveryService):
                boot_id = (provider.peer_info or {}).get("Properties", {}).get("BootSessionUUID")
                session.boot_id = str(boot_id) if boot_id else None
            try:
                if not self.no_hold and HeldLocation.offered_by(provider):
                    session.sim = await stack.enter_async_context(HeldLocation(provider))
                    session.held = True
                else:
                    dvt = await stack.enter_async_context(DvtProvider(provider))
                    session.sim = await stack.enter_async_context(LocationSimulation(dvt))
            except Exception:
                if mount_err is not None:
                    raise mount_err
                raise

            self.fail_count = 0
            return session
        except BaseException:
            with suppress(BaseException):
                await asyncio.wait_for(stack.aclose(), 5)
            if tunnel is not None:
                with suppress(BaseException):
                    await asyncio.wait_for(tunnel.aclose(), 5)
            raise

    # -- commands ----------------------------------------------------------

    async def _send(self, action) -> None:
        """Run `await action(session)` on the open session.

        A phone that holds spots by itself may carry out a command whose answer gets lost with the connection. So
        from sending until the answer, on disk too, we don't know what it did, and must not claim we do.
        """
        if self.session.held:
            before, self.unsure, self.boot_id = self.unsure, True, self.session.boot_id
            self._save_state()
            try:
                await asyncio.wait_for(action(self.session), self.SET_TIMEOUT_S)
            except CoreDeviceError:
                self.unsure = before  # that is an answer: it refused
                raise
        else:
            await asyncio.wait_for(action(self.session), self.SET_TIMEOUT_S)
        self.session.last_beat = time.monotonic()

    async def _command(self, action, want: dict | None = None, route: dict | None = None) -> None:
        """Send a command, connecting first if needed. Call with the guard held.

        If it's left unknown whether the phone took it, remember `want`, so the watchdog keeps sending until sure.
        """
        try:
            await self._attempt(action)
        except Exception as e:
            if self.unsure and want is not None:
                self.want, self.route, self.held = want, route, False
                self._save_state()
                if isinstance(e, UserError):
                    raise type(e)(f"{e} The phone may have moved anyway, so this keeps trying until it's sure.")
            raise

    async def _attempt(self, action) -> None:
        try:
            attempt = 0
            while True:
                attempt += 1
                if not self._session_alive():
                    await self._teardown()
                    usb = bool(await self._usb_devices())
                    self.session = await self._open_session("usb" if usb or not self.udid else "wifi")
                try:
                    await self._send(action)
                    self.wifi_error = None
                    self.fail_count = 0
                    return
                except (PasswordRequiredError, asyncio.CancelledError):
                    await self._teardown()
                    raise
                except Exception as e:
                    refused = isinstance(e, CoreDeviceError) and self.session is not None and self.session.held
                    await self._teardown()
                    if refused:
                        self.no_hold = True  # the phone understood but won't hold it: use the live service instead
                    elif attempt >= 2:
                        raise
        except asyncio.CancelledError:
            raise UserError("Cancelled.")
        except PasswordRequiredError:
            raise Locked("Unlock your iPhone and keep it on the home screen for a few seconds.")
        except (DeviceNotFoundError, NoDeviceConnectedError):
            await self._teardown()
            raise UserError(self._unreachable())
        except asyncio.TimeoutError:
            await self._teardown()
            raise UserError("Your iPhone stopped answering. Check the cable or Wi-Fi, then try again.")
        except (ConnectionTerminatedError, OSError):
            await self._teardown()
            raise UserError("Lost connection to your iPhone. Check the cable or Wi-Fi, then try again.")

    def _applied(self, spot: dict, route: dict | None = None) -> None:
        """Record what the phone just accepted."""
        self.want, self.route = spot, route
        self.held, self.boot_id = self.session.held, self.session.boot_id
        self.session.location = None if self.session.held else self.position()
        self.unsure = self.stop_requested = self.verify_hold = False
        self._save_state()
        if route and not self.held and (self._drive_task is None or self._drive_task.done()):
            self._drive_task = asyncio.create_task(self._drive(route))

    async def _hold(self, lat: float, lon: float) -> None:
        spot = {"lat": lat, "lon": lon}
        async with await self._guard():
            await self._command(lambda s: s.sim.set(lat, lon), want=spot)
            self._applied(spot)

    async def set(self, lat: float, lon: float) -> None:
        await self._cancel_task(self._restore_task)
        self.notice = None
        await self._hold(lat, lon)

    async def start_route(self, points: list, speed_mps: float, mode: str, label: str) -> None:
        await self._cancel_task(self._restore_task)
        self.notice = None
        await self._play({"points": points, "speed_mps": speed_mps, "mode": mode, "label": label})

    async def _play(self, route: dict) -> None:
        """Start (or restart) a route from the first of its points."""

        async def go(s: Session):
            if s.held:
                await s.sim.play(route["points"], route["speed_mps"])
            else:
                await s.sim.set(*route["points"][0])

        def started() -> dict:
            return {
                "id": time.time(), "before_m": 0.0, **route, "distance_m": route_length(route["points"]), "done_m": 0.0,
                "started_at": time.time(), "paused": False,
            }

        lat, lon = route["points"][-1]
        end = {"lat": lat, "lon": lon}
        async with await self._guard():
            await self._command(go, want=end, route=started())
            self._applied(end, started())

    async def _drive(self, route: dict) -> None:
        """Live service only: walk the phone along the route ourselves, once a second."""
        while self.route and not self.held:
            await asyncio.sleep(1)
            route = self.route
            if not route or self.held or route["paused"] or not self._session_alive() or self.session.held:
                continue
            done = self.route_done_m()
            here, _ = split_route(route["points"], done)
            async with await self._guard():
                if self.route is not route or not self._session_alive():
                    continue
                try:
                    await asyncio.wait_for(self.session.sim.set(*here), self.SET_TIMEOUT_S)
                    self.session.location = {"lat": here[0], "lon": here[1]}
                    self.session.last_beat = time.monotonic()
                except Exception:
                    await self._teardown()
                    self.next_try = 0.0
                    continue
            if done >= route["distance_m"]:
                self.route = None
                self._save_state()

    async def control_route(self, action: str, speed_mps: float | None = None) -> None:
        """Pause, resume, or change the speed of the current route."""
        if not self.route:
            raise UserError("No route is running.")
        await self._cancel_task(self._restore_task)
        old, done = self.route, self.route_done_m()
        here, ahead = split_route(old["points"], done)
        if len(ahead) < 2:
            raise UserError("The route has already finished.")
        rest = {
            **old, "points": ahead, "before_m": old["before_m"] + done, "speed_mps": speed_mps or old["speed_mps"],
        }
        if action == "pause" or (action == "speed" and old["paused"]):
            # iOS has no pause, so hold the phone where it is by now and keep the rest for later.
            lat, lon = ahead[-1]
            end, paused = {"lat": lat, "lon": lon}, {
                **rest, "distance_m": route_length(ahead), "done_m": 0.0, "paused": True,
            }
            async with await self._guard():
                await self._command(lambda s: s.sim.set(*here), want=end, route=paused)
                self._applied(end, paused)
        else:
            await self._play(rest)

    async def clear(self) -> None:
        await self._cancel_task(self._restore_task)
        await self._cancel_task(self._connect_task)
        if self.held or self.unsure:
            self.stop_requested = True
            self._save_state()
        else:
            self._forget_spot()
        async with await self._guard():
            # Look again: a move that was under way when Stop was pressed may have reached the phone since.
            if not (self.held or self.unsure):
                # The live service stops by itself without us, so this never has to wait for the phone.
                self._forget_spot()
                if self._session_alive():
                    with suppress(Exception):
                        await asyncio.wait_for(self.session.sim.clear(), 5)
                await self._teardown()
                return
            self.stop_requested = True
            self.stop_at = None
            self._save_state()
            try:
                await self._command(lambda s: s.sim.clear())
            except UserError as e:
                self.next_try = time.monotonic() + self.RETRY_SCHEDULE[0]
                self.wifi_error = (
                    f"Your iPhone is still at the fake spot. {e}" if isinstance(e, Locked) else
                    "Your iPhone is out of reach, so it's still at the fake spot. Plug it in or bring it back to this "
                    "Wi-Fi and it stops by itself. Restarting the phone also works."
                )
                raise type(e)(self.wifi_error)
            self._forget_spot()

    def set_timer(self, minutes: float) -> None:
        self.stop_at = time.time() + minutes * 60 if minutes and self.want else None
        self._save_state()

    def add_job(self, at: float, route: dict) -> None:
        job_id = max((j["id"] for j in self.jobs), default=0) + 1
        self.jobs = sorted([*self.jobs, {"id": job_id, "at": at, "route": route}], key=lambda j: j["at"])
        self._save_state()

    def delete_job(self, job_id: int) -> None:
        self.jobs = [j for j in self.jobs if j["id"] != job_id]
        self._save_state()

    # -- watchdog ----------------------------------------------------------

    async def _watch(self) -> None:
        """Watchdog: runs for the life of the server, with or without a browser tab open."""
        if self.route and not self.held:
            self._drive_task = asyncio.create_task(self._drive(self.route))
        while True:
            try:
                await self._tick()
            except Exception:
                pass
            await asyncio.sleep(self.TICK_S)

    async def _tick(self) -> None:
        usb = bool(await self._usb_devices())
        now, wall = time.monotonic(), time.time()
        woke = wall - self.last_tick_wall > self.TICK_S + 10
        self.last_tick_wall = wall

        if usb and not self.had_usb:
            self.next_try = 0.0
            self.fail_count = 0
            self.verify_hold = self.held
            self._next_check = 0.0
            self._port_checked = False
            # Cable just plugged in while trying Wi-Fi: abort Wi-Fi immediately so USB takes over.
            if self._restore_task and not self._restore_task.done() and self._restore_transport == "wifi":
                await self._cancel_task(self._restore_task)
        self.had_usb = usb

        if self.route and self.held and not self.route["paused"] and self.route_done_m() >= self.route["distance_m"]:
            self.route = None  # the phone stays at the last point
            self._save_state()
        self._run_due_work(wall)

        if self.session is not None:
            dead_usb = self.session.transport == "usb" and not usb
            idle = self.session.held and self.session.transport == "wifi" and (
                now - self.session.last_beat > self.IDLE_WIRELESS_S
            )
            if dead_usb or idle or not self.session.alive:
                async with await self._guard():
                    if self.session is not None and (idle or dead_usb or not self.session.alive):
                        await self._teardown()
                self.next_try = 0.0
                self.fail_count = 0
            elif not self.session.held:
                hb_interval = self.HEARTBEAT_WIFI_S if self.session.transport == "wifi" else self.HEARTBEAT_USB_S
                if woke or now - self.session.last_beat > hb_interval:
                    await self._heartbeat()
                    self.last_tick_wall = time.time()

        restore_busy = self._restore_task is not None and not self._restore_task.done()
        pending = self.stop_requested or (self.want and (not self.held or (self.verify_hold and usb)))
        session_ok = self._session_alive() and not self.stop_requested
        if pending and not session_ok and not restore_busy and time.monotonic() >= self.next_try:
            transport = "usb" if usb else "wifi"
            if transport == "usb" or self.udid:
                self._restore_transport = transport
                self._restore_task = asyncio.create_task(self._restore(transport))

        check_busy = self._check_task is not None and not self._check_task.done()
        if usb and self.udid in self.probed and not check_busy and time.monotonic() >= self._next_check:
            self._check_task = asyncio.create_task(self._check_wireless(self.udid))

    def _run_due_work(self, wall: float) -> None:
        """Auto-stop timer and scheduled routes."""
        if self._job_task is not None and not self._job_task.done():
            return
        if self.stop_at and wall >= self.stop_at:
            self.stop_at = None
            self._save_state()
            self._job_task = asyncio.create_task(self._timed_stop())
            return
        due = [j for j in self.jobs if j["at"] <= wall]
        if due:
            self.jobs = [j for j in self.jobs if j["at"] > wall]
            self._save_state()
            self._job_task = asyncio.create_task(self._run_job(due[-1], wall))

    async def _timed_stop(self) -> None:
        with suppress(UserError):  # out of reach: stop_requested stays set and the watchdog keeps trying
            await self.clear()
            self.notice = "Auto-stop: your iPhone is back to its real location."

    async def _run_job(self, job: dict, wall: float) -> None:
        r = job["route"]
        if wall - job["at"] > self.LATE_JOB_S:
            self.notice = f"Skipped a scheduled route ({r['label']}): this computer was asleep or off at the time."
            return
        try:
            await self.start_route(r["points"], r["speed_mps"], r["mode"], r["label"])
        except UserError as e:
            self.notice = f"A scheduled route ({r['label']}) didn't start. {e}"

    async def _restore(self, transport: str) -> None:
        """Background work that needs the phone: finish a stop, check a held spot, or put a live one back."""
        self.restoring = True
        try:
            async with await self._guard():
                if not (self.want or self.stop_requested) or (transport == "wifi" and not self.udid):
                    return
                locked = False
                try:
                    if not self._session_alive():
                        await self._teardown()
                        self.session = await self._open_session(transport)
                    if self.stop_requested:
                        await self._send(lambda s: s.sim.clear())
                        self._forget_spot()
                        self.notice = "Your iPhone is back to its real location."
                        return
                    if not self.want or self.held:
                        return
                    here = self.position()
                    if self.route and self.session.held:
                        # A live route we can now hand to the phone.
                        _, ahead = split_route(self.route["points"], self.route_done_m())
                        if len(ahead) > 1 and not self.route["paused"]:
                            here = {"lat": ahead[-1][0], "lon": ahead[-1][1]}
                            speed = self.route["speed_mps"]
                            await self._send(lambda s: s.sim.play(ahead, speed))
                            self._applied(here, self.route)
                            return
                    await self._send(lambda s: s.sim.set(here["lat"], here["lon"]))
                    self._applied(self.want, self.route)
                    self.wifi_error = None
                    self.fail_count = 0
                    return
                except asyncio.CancelledError:
                    await self._teardown()
                    return
                except CoreDeviceError:
                    self.no_hold = True
                    self.wifi_error = "Your iPhone won't hold this by itself. Switching to the live connection."
                except PasswordRequiredError:
                    locked = True
                    self.wifi_error = "Your iPhone is locked. Unlock it for a few seconds to finish."
                except UserError as e:
                    self.wifi_error = str(e)
                except Exception as e:
                    self.wifi_error = self.wifi_error if self.stop_requested and self.wifi_error else (
                        f"Couldn't reach your iPhone yet, retrying. ({type(e).__name__})"
                        if transport == "usb"
                        else f"{self._unreachable()} ({type(e).__name__})"
                    )
                await self._teardown()
                if locked:
                    delay = self.LOCKED_RETRY_S
                else:
                    delay = self.RETRY_SCHEDULE[min(self.fail_count, len(self.RETRY_SCHEDULE) - 1)]
                    self.fail_count += 1
                self.next_try = time.monotonic() + delay
        except asyncio.CancelledError:
            pass  # cancelled while waiting for its turn: the open session is some other command's, so leave it alone
        finally:
            self.restoring = False

    async def _heartbeat(self) -> None:
        """Live sessions only: keep warm and detect silent drops; tolerate one brief locked-phone Wi-Fi timeout."""
        async with await self._guard():
            if not self._session_alive() or not self.session.location:
                if self.session is not None:
                    await self._teardown()
                    self.next_try = 0.0
                return
            loc = self.session.location
            for attempt in (1, 2):
                try:
                    await asyncio.wait_for(self.session.sim.set(loc["lat"], loc["lon"]), self.SET_TIMEOUT_S)
                    self.session.last_beat = time.monotonic()
                    return
                except asyncio.TimeoutError:
                    if attempt == 1 and self.session.transport == "wifi" and self._session_alive():
                        continue
                    await self._teardown()
                    self.next_try = 0.0
                    return
                except Exception:
                    await self._teardown()
                    self.next_try = 0.0
                    return

    # -- setup while the phone is on the cable -------------------------------

    async def _prepare_wifi(self, lockdown) -> None:
        """Enable Wi-Fi lockdown and capture MAC / Bonjour identity while the phone is awake on USB."""
        with suppress(Exception):
            if not await lockdown.get_enable_wifi_connections():
                await lockdown.set_enable_wifi_connections(True)

        hw_mac = _norm_mac(lockdown.wifi_mac_address)
        if hw_mac:
            self.wifi.hw_mac = hw_mac

        with suppress(Exception):
            wl = await lockdown.get_value(domain="com.apple.mobile.wireless_lockdown")
            if isinstance(wl, dict):
                full_svc = wl.get("BonjourFullServiceName")
                if isinstance(full_svc, str) and "@" in full_svc:
                    priv_mac = _norm_mac(full_svc.split("@", 1)[0])
                    if priv_mac:
                        self.wifi.mac = priv_mac
                    self.wifi.bonjour_instance = full_svc.removesuffix("._apple-mobdev2._tcp.local.")
        self._save_state()

    @staticmethod
    async def _find_phone_app(lockdown) -> str | None:
        async with InstallationProxyService(lockdown) as installed:
            apps = await installed.get_apps("User")
        return next((a for a in apps if a == PHONE_APP_ID or a.startswith(PHONE_APP_ID + ".")), None)

    async def set_up_phone_app(self) -> None:
        """Let hidemyiphone on the phone work without a computer from now on.

        It needs Apple's developer tools, which connecting installs, and this computer's pairing record.
        """
        serial = self._pick_usb_serial(await self._usb_devices())
        if serial is None:
            raise UserError("Plug your iPhone in first.")
        async with await self._guard():
            try:
                lockdown = await create_using_usbmux(serial=serial, connection_type="USB", pair_timeout=0)
                try:
                    app = await self._find_phone_app(lockdown)
                    if app is None:
                        raise UserError("Install hidemyiphone on your iPhone first, then try again.")
                    if not (self._session_alive() and self.session.transport == "usb"):
                        await self._teardown()
                        self.session = await self._open_session("usb")
                    if not self.session.held:
                        raise UserError("This iOS version can't hold a location by itself, which the iPhone app needs.")
                    async with await HouseArrestService.create(lockdown, app, documents_only=True) as files:
                        await files.set_file_contents("/Documents/pairing.plist", plistlib.dumps(lockdown.pair_record))
                    self.notice = "Your iPhone app is ready. You can unplug and change your location on the phone itself."
                finally:
                    await lockdown.close()
            except PasswordRequiredError:
                raise Locked("Unlock your iPhone, then try again.")

    async def _check_wireless(self, udid: str) -> None:
        """While on the cable, set up RemotePairing and find out which wireless routes really work right now."""
        try:
            ios_major = int(str((self.device or {}).get("ios", "0")).split(".")[0])
            if ios_major >= 17 and not remote_record_path(udid).exists():
                with suppress(Exception):
                    lockdown = await create_using_usbmux(serial=udid, connection_type="USB", pair_timeout=0)
                    try:
                        await asyncio.wait_for(pair_remote(lockdown), 10)
                    finally:
                        await lockdown.close()
            paired = remote_record_path(udid).exists()
            if paired and not self._port_checked:
                self._port_checked = True
                self.remote_port = await find_remote_port(udid) or self.remote_port

            ips, host = await _gather_wifi_candidates(self.wifi)
            tail_ips = await asyncio.to_thread(tailscale_phone_ips) if paired else []
            ports = list(dict.fromkeys(p for p in (self.remote_port, REMOTE_PORT) if p))
            wifi_ok = await _answers([(ip, SERVICE_PORT) for ip in ips[:6]]) if ips else False
            tail_ok = await _answers([(ip, p) for ip in tail_ips for p in ports]) if tail_ips else False
            if self.udid != udid:
                return
            if host:
                self.wifi.host = host
            if wifi_ok:
                self.wifi.remember(None, ips)
            self.reach = {"wifi": wifi_ok, "tailscale": tail_ok}
            self._save_state()
        except Exception:
            pass
        finally:
            self._next_check = time.monotonic() + self.WIRELESS_CHECK_S

    async def _probe(self, serial: str) -> dict:
        """Read name, iOS version, and setup readiness of a plugged-in phone (triggers Trust if unpaired)."""
        async with await self._get_probe_lock():
            cached = self.probed.get(serial)
            if cached is not None:
                return cached
            try:
                lockdown = await asyncio.wait_for(
                    create_using_usbmux(serial=serial, connection_type="USB", pair_timeout=0), 6
                )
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
                    if serial not in self.revealed:
                        self.revealed.add(serial)
                        with suppress(Exception):
                            await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                else:
                    self.probed[serial] = info
                    self._select_udid(lockdown.udid)
                    self.device = info
                    await self._prepare_wifi(lockdown)
                    with suppress(Exception):  # only decides whether the page offers to set it up
                        info["phone_app"] = await asyncio.wait_for(self._find_phone_app(lockdown), 5) is not None
                return info
            finally:
                await lockdown.close()

    async def status(self) -> dict:
        """Read-only snapshot for the page (plus one-time probe when a cable is first plugged in)."""
        devices, driver_missing = await self._usb_devices_checked()
        serial = self._pick_usb_serial(devices)
        if serial is not None:
            device = self.probed.get(serial)
            if device is None:
                try:
                    device = await self._probe(serial)
                except Exception as e:
                    device = {"needs": "unknown", "error": f"{type(e).__name__}: {e}"}
        else:
            self.probed.clear()
            device = self.device

        session = self.session
        alive = session is not None and session.alive and (session.transport == "wifi" or serial is not None)
        live = alive and session.location is not None
        maybe = self.unsure and not live
        spoofing = bool(self.want) and (self.held or maybe or live)
        if alive:
            connection = session.transport
        elif serial is not None:
            connection = "usb"
        elif self.want and not self.held and not maybe and (self.restoring or not self.wifi_error):
            connection = "wifi-connecting"
        else:
            connection = "none"
        route = None
        if self.route:
            r = self.route
            route = {
                "id": r["id"], "label": r["label"], "mode": r["mode"], "paused": r["paused"],
                "speed_kmh": round(r["speed_mps"] * 3.6, 1),
                "distance_m": round(r["before_m"] + r["distance_m"]),
                "done_m": round(r["before_m"] + self.route_done_m()),
            }
        return {
            "plugged_in": serial is not None,
            "connection": connection,
            "via_tailscale": bool(alive and session.tailnet),
            "wifi_ready": self.reach["wifi"],
            "tailscale_ready": self.reach["tailscale"],
            "can_try_wireless": bool(self.udid and (self.wifi.ips or remote_record_path(self.udid).exists())),
            "driver_missing": driver_missing,
            "wifi_error": self.wifi_error if self.stop_requested or not spoofing else None,
            "spoofing": spoofing,
            "held": spoofing and (self.held or maybe),
            "unsure": spoofing and maybe,
            "stop_requested": self.stop_requested,
            "wanted": self.want,
            "location": self.position() if spoofing else None,
            "route": route if spoofing else None,
            "stop_at": self.stop_at,
            "jobs": [
                {"id": j["id"], "at": j["at"], "label": j["route"]["label"], "mode": j["route"]["mode"]}
                for j in self.jobs
            ],
            "notice": self.notice,
            "device": device,
            "version": VERSION,
            "update": update_info,
            "update_status": update_status,
            "can_self_update": bool(getattr(sys, "frozen", False)),
        }


# ---------------------------------------------------------------------------
# Local HTTP API, saved places, approximate location, self-updater, entry point
# ---------------------------------------------------------------------------

phone: Phone | None = None
places_lock = threading.Lock()
update_lock = threading.Lock()
update_info: dict | None = None
update_status: dict | None = None  # {"state": "downloading"|"restarting"|"failed", "version": str, "error"?: str}
approx_location_cache: dict | None = None
focus_callback = None
quit_callback = None


def _parse_ver(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(v))
    return tuple(int(n) for n in nums) if nums else (0,)


def get_approx_location() -> dict:
    """Zero-permission city-level computer location via HTTPS IP lookup (cached for the session)."""
    global approx_location_cache
    if approx_location_cache is not None:
        return approx_location_cache
    providers = (
        ("https://get.geojs.io/v1/ip/geo.json", "latitude", "longitude", "city"),
        ("https://ipwho.is/", "latitude", "longitude", "city"),
    )
    for url, lat_k, lon_k, city_k in providers:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"hidemyiphone/{VERSION}"})
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.loads(r.read(8192).decode())
            lat, lon = float(data[lat_k]), float(data[lon_k])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                city = str(data.get(city_k) or "").strip()
                approx_location_cache = {"lat": lat, "lon": lon, "city": city}
                return approx_location_cache
        except Exception:
            continue
    return {}


def check_for_update(auto_apply: bool = False) -> dict | None:
    """Fetch version.json (non-fatal if offline); when frozen and auto_apply=True, force-update automatically."""
    global update_info
    try:
        req = urllib.request.Request(VERSION_URL, headers={"User-Agent": f"hidemyiphone/{VERSION}"})
        with urllib.request.urlopen(req, timeout=4) as r:
            data = json.loads(r.read(8192).decode())
        latest = str(data.get("version") or "").strip()
        if latest and _parse_ver(latest) > _parse_ver(VERSION):
            update_info = {
                "version": latest,
                "notes": str(data.get("notes") or "").strip(),
                "url": str(data.get("url") or SITE_URL),
            }
            if auto_apply and getattr(sys, "frozen", False):
                threading.Thread(target=_auto_apply_update, args=(latest,), daemon=True).start()
        else:
            update_info = None
    except Exception:
        pass
    return update_info


def _auto_apply_update(target_version: str) -> None:
    # Restarting would drop a live spoof, a timer or a schedule. We check again tomorrow, or at the next start.
    if phone is not None and phone.needs_running:
        return
    with suppress(Exception):
        trigger_self_update(target_version)


def _update_watcher() -> None:
    """Check immediately on startup and periodically while running, forcing updates when packaged."""
    time.sleep(1.2)
    while True:
        check_for_update(auto_apply=True)
        time.sleep(UPDATE_CHECK_INTERVAL_S)


def _release_asset_url(asset: str, target_version: str | None) -> str:
    if target_version:
        tag = target_version if target_version.startswith("v") else f"v{target_version}"
        return f"https://github.com/{RELEASE_REPO}/releases/download/{tag}/{asset}"
    return f"https://github.com/{RELEASE_REPO}/releases/latest/download/{asset}"


def trigger_self_update(target_version: str | None = None) -> dict:
    """Download and verify the target packaged build, then swap & relaunch preserving state.json."""
    global update_status
    if not getattr(sys, "frozen", False):
        raise UserError("Running from source. Run 'git pull' in your hidemyiphone folder to update.")

    target = target_version or (update_info or {}).get("version")
    if not update_lock.acquire(blocking=False):
        return {"updating": True}

    try:
        update_status = {"state": "downloading", "version": target or "latest"}

        if sys.platform == "darwin":
            arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "x64"
            asset = f"HideMyiPhone-mac-{arch}.zip"
            exe = Path(sys.executable).resolve()
            app_bundle = next(
                (p for p in exe.parents if p.suffix == ".app"),
                Path.home() / "Applications" / "HideMyiPhone.app",
            )
            tmp = Path(tempfile.mkdtemp(prefix="hidemyiphone-upd-"))
            zip_path = tmp / asset
            extract_dir = tmp / "out"
            try:
                url = _release_asset_url(asset, target)
                req = urllib.request.Request(url, headers={"User-Agent": f"hidemyiphone/{VERSION}"})
                with urllib.request.urlopen(req, timeout=60) as r, zip_path.open("wb") as f:
                    shutil.copyfileobj(r, f)
                subprocess.run(["ditto", "-x", "-k", str(zip_path), str(extract_dir)], check=True)
                new_app = extract_dir / "HideMyiPhone.app"
                if not new_app.is_dir():
                    raise RuntimeError("Archive did not contain HideMyiPhone.app")
                # Guard against infinite restart loops if a tag asset ever carried an older version.
                plist_p = new_app / "Contents" / "Info.plist"
                if plist_p.is_file():
                    with plist_p.open("rb") as pf:
                        new_ver = str(plistlib.load(pf).get("CFBundleShortVersionString") or "")
                    if new_ver and _parse_ver(new_ver) <= _parse_ver(VERSION):
                        raise RuntimeError(f"Downloaded version {new_ver} is not newer than {VERSION}")
            except Exception as e:
                shutil.rmtree(tmp, ignore_errors=True)
                update_status = {"state": "failed", "version": target or "latest", "error": str(e)}
                raise UserError(f"Couldn't download update ({type(e).__name__}). We'll retry shortly.")

            update_status = {"state": "restarting", "version": target or "latest"}
            if phone is not None:
                with suppress(Exception):
                    phone.run(phone._teardown(), timeout=6)
            pid = os.getpid()
            script = (
                f"i=0; while kill -0 {pid} 2>/dev/null && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done\n"
                f'rm -rf "{app_bundle}" && mv "{new_app}" "{app_bundle}"\n'
                f'xattr -dr com.apple.quarantine "{app_bundle}" 2>/dev/null || true\n'
                f'open "{app_bundle}"\n'
                f'rm -rf "{tmp}"\n'
            )
            subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True)
            if quit_callback is not None:
                threading.Timer(0.3, lambda: quit_callback(restore_real=False)).start()
            return {"updating": True}

        if sys.platform == "win32":
            asset = "HideMyiPhone-win-x64.exe"
            exe = Path(sys.executable).resolve()
            new_exe = exe.with_suffix(".exe.new")
            try:
                url = _release_asset_url(asset, target)
                req = urllib.request.Request(url, headers={"User-Agent": f"hidemyiphone/{VERSION}"})
                with urllib.request.urlopen(req, timeout=60) as r, new_exe.open("wb") as f:
                    shutil.copyfileobj(r, f)
                if new_exe.read_bytes()[:2] != b"MZ":
                    raise RuntimeError("Invalid executable download")
            except Exception as e:
                with suppress(OSError):
                    new_exe.unlink()
                update_status = {"state": "failed", "version": target or "latest", "error": str(e)}
                raise UserError(f"Couldn't download update ({type(e).__name__}). We'll retry shortly.")

            update_status = {"state": "restarting", "version": target or "latest"}
            if phone is not None:
                with suppress(Exception):
                    phone.run(phone._teardown(), timeout=6)
            bat = Path(tempfile.gettempdir()) / f"hidemyiphone-upd-{os.getpid()}.bat"
            bat.write_text(
                "@echo off\r\n"
                f':wait\r\ntasklist /FI "PID eq {os.getpid()}" | find "{os.getpid()}" >nul && (timeout /t 1 /nobreak >nul & goto wait)\r\n'
                f'move /Y "{new_exe}" "{exe}" >nul\r\n'
                f'start "" "{exe}"\r\n'
                'del "%~f0"\r\n'
            )
            subprocess.Popen(["cmd", "/c", str(bat)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if quit_callback is not None:
                threading.Timer(0.3, lambda: quit_callback(restore_real=False)).start()
            return {"updating": True}

        raise UserError(f"Download the latest version at {SITE_URL}.")
    finally:
        if (update_status or {}).get("state") != "restarting":
            update_lock.release()


def resolve_maps_link(url: str) -> str:
    """Follow a shortened Google Maps share link to the full URL (which has coordinates in it)."""
    cleaned = url.strip()
    if len(cleaned) > 2048:
        raise UserError("That link is too long. Paste the coordinates instead.")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or parts.hostname not in SHORT_MAPS_HOSTS:
        raise UserError("Only Google Maps share links (maps.app.goo.gl/…) can be opened.")
    if parts.hostname == "goo.gl" and not parts.path.startswith("/maps"):
        raise UserError("Only Google Maps share links (maps.app.goo.gl/…) can be opened.")
    req = urllib.request.Request(cleaned, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.geturl()
    except Exception:
        raise UserError("Couldn't open that Google Maps link. Check your internet, or paste the coordinates instead.")


def edit_recents(add: dict | None = None, clear: bool = False) -> list:
    """Spots used lately, newest first. Kept only on this computer."""
    with places_lock:
        path = data_dir() / "recents.json"
        try:
            recents = json.loads(path.read_text())
            recents = recents if isinstance(recents, list) else []
        except (OSError, ValueError):
            recents = []
        if clear:
            recents = []
        if add:
            same = lambda r: abs(r["lat"] - add["lat"]) < 1e-5 and abs(r["lon"] - add["lon"]) < 1e-5  # noqa: E731
            recents = [add, *(r for r in recents if not same(r))][:MAX_RECENTS]
        if clear or add:
            _atomic_write(path, json.dumps(recents, ensure_ascii=False))
        return recents


def tips_seen(add: str | None = None) -> list:
    """One-time tips you've closed. The desktop app's window forgets its browser storage, so they're kept here."""
    with places_lock:
        path = data_dir() / "seen.json"
        try:
            seen = json.loads(path.read_text())
            seen = seen if isinstance(seen, list) else []
        except (OSError, ValueError):
            seen = []
        if add in ("tour", "findmy") and add not in seen:
            seen.append(add)
            _atomic_write(path, json.dumps(seen))
        return seen


def _coords(lat, lon) -> tuple[float, float]:
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise UserError("Coordinates out of range.")
    return lat, lon


last_plan: tuple | None = None  # (stops, mode, plan): starting a route reuses the one just shown on the map


def get_plan(body: dict) -> dict:
    global last_plan
    mode = str(body.get("mode"))
    if mode not in ROUTE_MODES:
        raise UserError("Pick walk, bike or drive.")
    stops = [list(_coords(*stop)) for stop in body["stops"]]
    if not 2 <= len(stops) <= MAX_STOPS:
        raise UserError(f"A route needs 2 to {MAX_STOPS} stops.")
    points = body.get("points")
    if points or last_plan is None or last_plan[:2] != (stops, mode):
        if points:
            plan = make_plan([list(_coords(*p)) for p in points], mode, on_roads=True)
        else:
            plan = plan_route(stops, mode)
        if plan["distance_m"] < 1:
            raise UserError("Those stops are in the same place.")
        last_plan = (stops, mode, plan)
    return last_plan[2]


def _speed_mps(kmh) -> float:
    kmh = float(kmh)
    if not 0.5 <= kmh <= MAX_SPEED_KMH:
        raise UserError(f"Speed must be between 0.5 and {MAX_SPEED_KMH} km/h.")
    return kmh / 3.6


def start_route(body: dict) -> None:
    """Start a planned route now, or schedule it when the request has a time."""
    plan = get_plan(body)
    speed = _speed_mps(body.get("speed_kmh") or plan["speed_kmh"])
    mode, label = str(body["mode"]), (str(body.get("label") or "").strip()[:60] or "Route")
    if body.get("at") is None:
        phone.run(phone.start_route(plan["points"], speed, mode, label))
        return
    at = float(body["at"])
    if not time.time() < at < time.time() + 366 * 86400:
        raise UserError("Pick a time in the future.")
    route = {"points": plan["points"], "speed_mps": speed, "mode": mode, "label": label}
    phone.loop.call_soon_threadsafe(phone.add_job, at, route)


def edit_places(change) -> dict:
    """Apply change() to places.json and return the updated dict. change=None just reads it."""
    with places_lock:
        path = data_dir() / "places.json"
        try:
            places = json.loads(path.read_text())
            if not isinstance(places, dict):
                places = {}
        except FileNotFoundError:
            places = dict(DEFAULT_PLACES)
        except (OSError, ValueError):
            places = {}
        if change is not None:
            change(places)
            _atomic_write(path, json.dumps(places, indent=2, ensure_ascii=False) + "\n")
        return places


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code: int, body, ctype: str = "application/json", no_store: bool = False) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if no_store:
                self.send_header("Cache-Control", "no-store")
            self._website_headers()
            self.end_headers()
            self.wfile.write(data)

    def _website_headers(self) -> None:
        """Let the browser hand our answer to the page when that page is our own website copy."""
        origin = self.headers.get("Origin")
        if origin in WEBSITE_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

    def _local_only(self) -> bool:
        """Refuse cross-site requests and DNS rebinding so other tabs can't move the phone.

        Allowed: our own localhost page, and the website copy of it (WEBSITE_ORIGINS).
        """
        ours = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"} | EXTRA_HOSTS
        origin = self.headers.get("Origin")
        allowed = not origin or urllib.parse.urlsplit(origin).netloc in ours or origin in WEBSITE_ORIGINS
        if self.headers.get("Host") in ours and allowed:
            return True
        self._send(403, {"error": "This page isn't allowed to control hidemyiphone."}, no_store=True)
        return False

    def do_OPTIONS(self):
        """The browser's check before a website may call a program on this computer."""
        if not self._local_only():
            return
        with suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(204)
            self._website_headers()
            if self.headers.get("Origin") in WEBSITE_ORIGINS:
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        if not self._local_only():
            return
        self.path = self.path.split("?", 1)[0]
        if self.path in ("/", "/index.html"):
            self._send(200, (ASSETS / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path in ("/map.js", "/router.js"):
            script = ASSETS / ("site/map.js" if self.path == "/map.js" else "router.js")
            self._send(200, script.read_bytes(), "text/javascript; charset=utf-8", no_store=True)
        elif self.path == "/places.tsv":
            self._send(200, gzip.decompress((ASSETS / "places.tsv.gz").read_bytes()), "text/plain; charset=utf-8")
        elif self.path == "/api/ping":
            self._send(
                200,
                {"ok": True, "version": VERSION, "desktop": focus_callback is not None, "update": update_info},
                no_store=True,
            )
        elif self.path == "/api/approx-location":
            self._send(200, get_approx_location(), no_store=True)
        elif self.path == "/api/places":
            self._send(200, edit_places(None), no_store=True)
        elif self.path == "/api/recents":
            self._send(200, edit_recents(), no_store=True)
        elif self.path == "/api/seen":
            self._send(200, tips_seen(), no_store=True)
        elif self.path == "/api/route":
            self._send(200, {"points": (phone.route or {}).get("points", [])}, no_store=True)
        elif self.path == "/api/status":
            self._api(lambda: None)
        else:
            self._send(404, {"error": "not found"}, no_store=True)

    def do_POST(self):
        if not self._local_only():
            return
        self.path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not (0 <= length <= MAX_BODY_BYTES):
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            self._post(body)
        except (ValueError, KeyError, TypeError):
            self._send(400, {"error": "That request didn't make sense."}, no_store=True)

    def _post(self, body: dict) -> None:
        assert phone is not None
        if self.path == "/api/set":
            lat, lon = float(body["lat"]), float(body["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return self._send(400, {"error": "Coordinates out of range."}, no_store=True)
            label = str(body.get("label") or "").strip()[:60]

            def move():
                phone.run(phone.set(lat, lon))
                edit_recents(add={"lat": round(lat, 6), "lon": round(lon, 6), "label": label, "at": int(time.time())})

            self._api(move)
        elif self.path == "/api/clear":
            self._api(lambda: phone.run(phone.clear()))
        elif self.path == "/api/route/plan":
            self._answer(lambda: get_plan(body))
        elif self.path == "/api/route/start":
            self._api(lambda: start_route(body))
        elif self.path == "/api/route/control":
            action = str(body["action"])
            if action not in ("pause", "resume", "speed"):
                raise ValueError
            speed = _speed_mps(body["speed_kmh"]) if action == "speed" else None
            self._api(lambda: phone.run(phone.control_route(action, speed)))
        elif self.path == "/api/timer":
            minutes = float(body["minutes"])
            if not 0 <= minutes <= 7 * 24 * 60:
                raise ValueError
            self._api(lambda: phone.loop.call_soon_threadsafe(phone.set_timer, minutes))
        elif self.path == "/api/schedule/delete":
            job_id = int(body["id"])
            self._api(lambda: phone.loop.call_soon_threadsafe(phone.delete_job, job_id))
        elif self.path == "/api/recents/clear":
            self._send(200, edit_recents(clear=True), no_store=True)
        elif self.path == "/api/seen":
            self._send(200, tips_seen(add=body["tip"]), no_store=True)
        elif self.path == "/api/phone-app":
            self._api(lambda: phone.run(phone.set_up_phone_app()))
        elif self.path == "/api/notice/dismiss":
            phone.notice = None
            self._api(lambda: None)
        elif self.path == "/api/focus":
            focused = False
            if focus_callback is not None:
                with suppress(Exception):
                    focus_callback()
                    focused = True
            self._send(200, {"focused": focused}, no_store=True)
        elif self.path == "/api/update":
            try:
                self._send(200, trigger_self_update(), no_store=True)
            except UserError as e:
                self._send(409, {"error": str(e), "code": e.code}, no_store=True)
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"}, no_store=True)
        elif self.path == "/api/check-update":
            self._send(200, {"version": VERSION, "update": check_for_update(auto_apply=True)}, no_store=True)
        elif self.path == "/api/places/save":
            name = str(body.get("name", "")).strip()[:40]
            lat, lon = float(body["lat"]), float(body["lon"])
            if not name or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return self._send(400, {"error": "Give the spot a name."}, no_store=True)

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
                items = [(new if k == old else k, v) for k, v in p.items()]
                p.clear()
                p.update(items)

            self._places(rename)
        elif self.path == "/api/resolve-link":
            try:
                self._send(200, {"url": resolve_maps_link(str(body.get("url", "")))}, no_store=True)
            except UserError as e:
                self._send(409, {"error": str(e), "code": e.code}, no_store=True)
        elif self.path == "/api/places/delete":
            self._places(lambda p: p.pop(str(body.get("name")), None))
        else:
            self._send(404, {"error": "not found"}, no_store=True)

    def _answer(self, fn) -> None:
        try:
            self._send(200, fn(), no_store=True)
        except UserError as e:
            self._send(409, {"error": str(e), "code": e.code}, no_store=True)

    def _places(self, change) -> None:
        self._answer(lambda: edit_places(change))

    def _api(self, fn) -> None:
        assert phone is not None
        try:
            fn()
            self._send(200, phone.run(phone.status(), timeout=10), no_store=True)
        except UserError as e:
            self._send(409, {"error": str(e), "code": e.code}, no_store=True)
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"}, no_store=True)


def keep_awake() -> str | None:
    """Stop this computer from idle-sleeping while the server runs (sleep drops the phone session)."""
    pid = str(os.getpid())
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-s", "-w", pid])
        return "macOS caffeinate"
    if sys.platform == "win32":
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        return "Windows SetThreadExecutionState"
    if shutil.which("systemd-inhibit") and shutil.which("tail"):
        subprocess.Popen([
            "systemd-inhibit", "--what=sleep:idle", "--who=hidemyiphone", "--why=Faking iPhone location",
            "--mode=block", "tail", f"--pid={pid}", "-f", "/dev/null",
        ])
        return "systemd-inhibit"
    return None


class Server(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def start_server(host: str = HOST, port: int = PORT) -> tuple[Server, Phone, str | None]:
    """Bind the local HTTP server, start the Phone watchdog, and enable sleep prevention."""
    global phone, PORT
    server = Server((host, port), Handler)
    PORT = server.server_address[1]
    phone = Phone()
    how = keep_awake()
    threading.Thread(target=_update_watcher, daemon=True).start()
    return server, phone, how


def stop_server(server: Server | None, restore_real: bool = True) -> None:
    """Close the HTTP server cleanly. A spot the phone holds by itself stays; a live one is handed back first."""
    if restore_real and phone is not None and not phone.held:
        with suppress(Exception):
            phone.run(phone.clear(), timeout=15)
    if server is not None:
        with suppress(Exception):
            server.shutdown()
        with suppress(Exception):
            server.server_close()


def main() -> None:
    url = f"http://localhost:{PORT}"
    try:
        server, _, how = start_server(HOST, PORT)
    except OSError:
        sys.exit(f"Port {PORT} is busy. hidemyiphone is probably already running: open {url}")
    print(f"hidemyiphone running at {url}  (Ctrl+C to quit)")
    print(
        f"Keeping this computer awake ({how})."
        if how
        else "Couldn't stop this computer from sleeping. Change its sleep settings so the fake location doesn't drop."
    )
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if phone is not None and phone.held:
            print("\nYour iPhone keeps its fake spot. Run this again and press Stop, or restart the phone, to end it.")
        else:
            print("\nRestoring real location...")
            with suppress(Exception):
                phone.run(phone.clear(), timeout=15)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
