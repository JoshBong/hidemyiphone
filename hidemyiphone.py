"""hidemyiphone: set an iPhone's location from a map in your browser.

Run:  python hidemyiphone.py   then open http://localhost:8000
Set it up over a cable. The fake location holds while this runs; if you unplug,
it carries on over Wi-Fi while the phone is on the same network and this computer
stays awake. Ctrl+C (or "Back to real") restores the real location.
"""

import asyncio
import ipaddress
import json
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
import webbrowser
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ifaddr
from pymobiledevice3.bonjour import iter_browse_mobdev2
from pymobiledevice3.common import get_home_folder
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionTerminatedError,
    DeviceNotFoundError,
    MuxException,
    NoDeviceConnectedError,
    PairingDialogResponsePendingError,
    PasswordRequiredError,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import SERVICE_PORT, TcpLockdownClient, create_using_usbmux
from pymobiledevice3.osu.os_utils import get_os_utils
from pymobiledevice3.pair_records import (
    get_itunes_pairing_record,
    get_local_pairing_record,
    get_usbmux_pairing_record,
)
from pymobiledevice3.remote.tunnel_service import CoreDeviceTunnelProxy
from pymobiledevice3.remote.userspace_tunnel import TunnelProvider, UserspaceRsdTunnel
from pymobiledevice3.service_connection import ServiceConnection
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.usbmux import list_devices

HERE = Path(__file__).parent
ASSETS = Path(getattr(sys, "_MEIPASS", HERE))
HOST, PORT = "127.0.0.1", 8000
VERSION = "1.0.2"
SITE_URL = "https://hidemyiphone.joshhuang.me"
VERSION_URL = f"{SITE_URL}/version.json"
RELEASE_REPO = "JoshBong/hidemyiphone"
UPDATE_CHECK_INTERVAL_S = 900  # re-check every 15 minutes while running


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
MAX_PLACES = 5
MAX_BODY_BYTES = 65536
# The same page is also served from this website; when opened there it calls this program on localhost.
# Only these exact addresses may do that. Every other site is still refused.
WEBSITE_ORIGINS = {"https://hidemyiphone.joshhuang.me"}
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
# Phone session & background watchdog
# ---------------------------------------------------------------------------


@dataclass
class Session:
    """One live location-simulation session and its owned resources."""

    stack: AsyncExitStack
    tunnel: UserspaceRsdTunnel | None
    sim: LocationSimulation
    transport: str  # "usb" | "wifi"
    location: dict | None = None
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
    """Manages one iPhone location-simulation session over USB or Wi-Fi.

    On iOS 17+ the fake location lasts only while the DVT session stays open, so we keep
    one Session alive and reuse it for every move. All device I/O runs on one asyncio loop
    in a background thread; a non-blocking watchdog notices dropped cables/tunnels and
    restores the wanted spot automatically, with or without the browser tab open.
    """

    TICK_S = 3
    RETRY_SCHEDULE = (4, 6, 8, 10)
    LOCKED_RETRY_S = 5
    HEARTBEAT_USB_S = 30
    HEARTBEAT_WIFI_S = 20
    SET_TIMEOUT_S = 12
    CONNECT_TIMEOUT_S = 150  # first USB connect can download Apple's developer image
    WIFI_CONNECT_TIMEOUT_S = 25
    STATE = data_dir() / "state.json"

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self._lock: asyncio.Lock | None = None
        self._probe_lock: asyncio.Lock | None = None
        self.session: Session | None = None
        self.want: dict | None = None
        self.udid: str | None = None
        self.device: dict | None = None
        self.wifi = WifiInfo()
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
        self._snapshot_task: asyncio.Task | None = None
        self._load_state()
        asyncio.run_coroutine_threadsafe(self._watch(), self.loop)

    def _load_state(self) -> None:
        try:
            s = json.loads(self.STATE.read_text())
            self.want, self.udid, self.device = s.get("want"), s.get("udid"), s.get("device")
            self.wifi = WifiInfo.from_dict(s)
        except (OSError, ValueError):
            pass

    def _save_state(self) -> None:
        try:
            payload = {
                "want": self.want,
                "udid": self.udid,
                "device": self.device,
                **self.wifi.to_dict(),
            }
            _atomic_write(self.STATE, json.dumps(payload))
        except OSError:
            pass

    def _select_udid(self, udid: str) -> None:
        if self.udid and self.udid != udid:
            self.wifi = WifiInfo()
        self.udid = udid

    def _apply_wifi_meta(self, active_ip: str | None, meta: dict) -> None:
        if meta.get("host"):
            self.wifi.host = meta["host"]
        if meta.get("mac"):
            self.wifi.mac = meta["mac"]
        if meta.get("bonjour_instance"):
            self.wifi.bonjour_instance = meta["bonjour_instance"]
        self.wifi.remember(active_ip, meta.get("extra_ips") or ())
        self._save_state()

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

    async def _open_session(self, transport: str) -> Session:
        timeout = self.CONNECT_TIMEOUT_S if transport == "usb" else self.WIFI_CONNECT_TIMEOUT_S
        task = asyncio.create_task(self._connect(transport))
        self._connect_task = task
        try:
            return await asyncio.wait_for(task, timeout)
        finally:
            if self._connect_task is task:
                self._connect_task = None

    async def _wifi_provider(self) -> TunnelProvider:
        assert self.udid is not None
        ip, lockdown, meta = await connect_wifi_lockdown(self.udid, self.wifi)
        self._apply_wifi_meta(ip, meta)
        try:
            proxy = await CoreDeviceTunnelProxy.create(lockdown)
            return TunnelProvider(proxy, lockdown)
        except BaseException:
            await lockdown.close()
            raise

    async def _connect(self, transport: str) -> Session:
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
                    tunnel = UserspaceRsdTunnel(provider_factory=self._wifi_provider)
                    provider = await tunnel.aopen()
                    stack.push_async_callback(tunnel.aclose)

            # On a locked Wi-Fi reconnect, the DDI is usually already mounted; if auto_mount is refused
            # while locked, still try DvtProvider before giving up with the mount error.
            mount_err = None
            try:
                await auto_mount(provider)
            except AlreadyMountedError:
                pass
            except Exception as e:
                if transport == "wifi":
                    mount_err = e
                else:
                    raise

            try:
                dvt = await stack.enter_async_context(DvtProvider(provider))
                sim = await stack.enter_async_context(LocationSimulation(dvt))
            except Exception:
                if mount_err is not None:
                    raise mount_err
                raise

            self.fail_count = 0
            return Session(stack=stack, tunnel=tunnel, sim=sim, transport=transport)
        except BaseException:
            with suppress(BaseException):
                await asyncio.wait_for(stack.aclose(), 5)
            if tunnel is not None:
                with suppress(BaseException):
                    await asyncio.wait_for(tunnel.aclose(), 5)
            raise

    async def set(self, lat: float, lon: float) -> None:
        await self._cancel_task(self._restore_task)
        async with await self._guard():
            try:
                for attempt in (1, 2):
                    if not self._session_alive():
                        await self._teardown()
                        usb = bool(await self._usb_devices())
                        transport = "usb" if usb or not self.udid else "wifi"
                        self.session = await self._open_session(transport)
                    try:
                        await asyncio.wait_for(self.session.sim.set(lat, lon), self.SET_TIMEOUT_S)
                        spot = {"lat": lat, "lon": lon}
                        self.session.location = spot
                        self.session.last_beat = time.monotonic()
                        self.want = spot
                        self.wifi_error = None
                        self.fail_count = 0
                        self._save_state()
                        return
                    except PasswordRequiredError:
                        await self._teardown()
                        raise
                    except asyncio.CancelledError:
                        await self._teardown()
                        raise
                    except Exception:
                        await self._teardown()
                        if attempt == 2:
                            raise
            except asyncio.CancelledError:
                raise UserError("Cancelled.")
            except PasswordRequiredError:
                raise Locked("Unlock your iPhone and keep it on the home screen for a few seconds.")
            except (DeviceNotFoundError, NoDeviceConnectedError):
                await self._teardown()
                raise UserError(
                    "Can't reach your iPhone over Wi-Fi. Keep it on the same Wi-Fi, unlock it briefly, or plug it in."
                )
            except asyncio.TimeoutError:
                await self._teardown()
                raise UserError("Your iPhone stopped answering. Check the cable or Wi-Fi, then try again.")
            except (ConnectionTerminatedError, OSError):
                await self._teardown()
                raise UserError("Lost connection to your iPhone. Check the cable or Wi-Fi, then try again.")

    async def clear(self) -> None:
        # Clear wanted state immediately and abort any slow connect/restore so Stop faking & Ctrl+C stay instant.
        self.want = None
        self.wifi_error = None
        self.fail_count = 0
        self._save_state()
        await self._cancel_task(self._restore_task)
        await self._cancel_task(self._connect_task)
        async with await self._guard():
            self.want = None
            self.wifi_error = None
            self._save_state()
            if self._session_alive():
                with suppress(Exception):
                    await asyncio.wait_for(self.session.sim.clear(), 5)
            await self._teardown()

    async def _watch(self) -> None:
        """Watchdog: runs for the life of the server, with or without a browser tab open."""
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
            # Cable just plugged in while trying Wi-Fi: abort Wi-Fi immediately so USB takes over.
            if self._restore_task and not self._restore_task.done() and self._restore_transport == "wifi":
                await self._cancel_task(self._restore_task)
        self.had_usb = usb

        if self.session is not None:
            dead_usb = self.session.transport == "usb" and not usb
            if dead_usb or not self.session.alive:
                async with await self._guard():
                    if self.session is not None and (
                        (self.session.transport == "usb" and not usb) or not self.session.alive
                    ):
                        await self._teardown()
                self.next_try = 0.0
                self.fail_count = 0
            else:
                hb_interval = self.HEARTBEAT_WIFI_S if self.session.transport == "wifi" else self.HEARTBEAT_USB_S
                if woke or now - self.session.last_beat > hb_interval:
                    await self._heartbeat()
                    self.last_tick_wall = time.time()

        restore_busy = self._restore_task is not None and not self._restore_task.done()
        if self.want and self.session is None and not restore_busy and time.monotonic() >= self.next_try:
            transport = "usb" if usb else "wifi"
            if transport == "usb" or self.udid:
                self._restore_transport = transport
                self._restore_task = asyncio.create_task(self._restore(transport))

    async def _restore(self, transport: str) -> None:
        """Background reconnect when a spot is wanted but no session is open."""
        self.restoring = True
        try:
            async with await self._guard():
                if self._session_alive() or not self.want or (transport == "wifi" and not self.udid):
                    return
                await self._teardown()
                locked = False
                try:
                    self.session = await self._open_session(transport)
                    await asyncio.wait_for(
                        self.session.sim.set(self.want["lat"], self.want["lon"]), self.SET_TIMEOUT_S
                    )
                    self.session.location = dict(self.want)
                    self.session.last_beat = time.monotonic()
                    self.wifi_error = None
                    self.fail_count = 0
                    return
                except asyncio.CancelledError:
                    await self._teardown()
                    return
                except PasswordRequiredError:
                    locked = True
                    self.wifi_error = "Your iPhone is locked. Unlock it for a few seconds to put your fake spot back."
                except UserError as e:
                    self.wifi_error = str(e)
                except Exception as e:
                    self.wifi_error = (
                        f"Couldn't put your fake spot back yet, retrying. ({type(e).__name__})"
                        if transport == "usb"
                        else "Can't reach your iPhone over Wi-Fi. Keep it on the same Wi-Fi as this computer, "
                        f"unlock it briefly if it's in deep sleep, or plug it back in. ({type(e).__name__})"
                    )
                await self._teardown()
                if locked:
                    delay = self.LOCKED_RETRY_S
                else:
                    delay = self.RETRY_SCHEDULE[min(self.fail_count, len(self.RETRY_SCHEDULE) - 1)]
                    self.fail_count += 1
                self.next_try = time.monotonic() + delay
        except asyncio.CancelledError:
            await self._teardown()
        finally:
            self.restoring = False

    async def _heartbeat(self) -> None:
        """Keep the session warm and detect silent drops; tolerate one brief locked-phone Wi-Fi timeout."""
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
        if self._snapshot_task is None or self._snapshot_task.done():
            self._snapshot_task = asyncio.create_task(self._snapshot_wifi(lockdown.udid))

    async def _snapshot_wifi(self, expected_udid: str) -> None:
        """Resolve and save the phone's Wi-Fi LAN IPs & .local hostname while it is awake on USB."""
        with suppress(Exception):
            ips, host = await _gather_wifi_candidates(self.wifi)
            if self.udid != expected_udid:
                return
            if host:
                self.wifi.host = host
            if ips:
                self.wifi.remember(ips[0], ips)
            self._save_state()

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
        if alive:
            connection = session.transport
        elif serial is not None:
            connection = "usb"
        elif self.want and (self.restoring or not self.wifi_error):
            connection = "wifi-connecting"
        else:
            connection = "none"
        location = session.location if alive else None
        spoofing = alive and location is not None
        return {
            "plugged_in": serial is not None,
            "connection": connection,
            "wifi_ready": bool(self.wifi.ips),
            "driver_missing": driver_missing,
            "wifi_error": None if spoofing else self.wifi_error,
            "spoofing": spoofing,
            "wanted": self.want,
            "location": location,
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
        ours = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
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
            self._api(lambda: phone.run(phone.set(lat, lon)))
        elif self.path == "/api/clear":
            self._api(lambda: phone.run(phone.clear()))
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

    def _places(self, change) -> None:
        try:
            self._send(200, edit_places(change), no_store=True)
        except UserError as e:
            self._send(409, {"error": str(e), "code": e.code}, no_store=True)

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
    """Restore real location (optional) and close the HTTP server cleanly."""
    if restore_real and phone is not None:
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
    print(f"hidemyiphone running at {url}  (Ctrl+C to stop and restore your real location)")
    print(
        f"Keeping this computer awake ({how})."
        if how
        else "Couldn't stop this computer from sleeping. Change its sleep settings so the fake location doesn't drop."
    )
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nRestoring real location...")
        with suppress(Exception):
            if phone is not None:
                phone.run(phone.clear(), timeout=15)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
