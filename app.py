"""Native desktop wrapper for hidemyiphone (macOS & Windows).

Runs the local hidemyiphone HTTP server in a background thread, opens index.html
inside a lightweight OS-native WebView window (pywebview), and adds a native
menu-bar / system-tray item. When the phone holds the fake location by itself,
closing or quitting is safe. When something still needs this program (an older
phone, a timer, a schedule), closing the window tucks it away instead.
"""

from contextlib import suppress
import json
import os
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser


def _smoke_flag() -> str | None:
    for arg in sys.argv[1:]:
        if arg == "--smoke-test":
            return ""
        if arg.startswith("--smoke-test="):
            return arg.split("=", 1)[1]
    return None


def _run_smoke_test(out_path: str) -> None:
    """Verify frozen bundle imports and packaged assets without opening UI or Win32 error dialogs."""
    try:
        import hidemyiphone as core
        import webview  # noqa: F401
        if sys.platform == "darwin":
            from AppKit import NSStatusBar  # noqa: F401
            from PyObjCTools import AppHelper  # noqa: F401
        elif sys.platform == "win32":
            import pystray  # noqa: F401
        for name in ("index.html", "router.js", "places.tsv.gz", "site/map.js"):
            assert (core.ASSETS / name).is_file(), f"Missing bundled {name} in {core.ASSETS}"
        assert core.data_dir().is_dir(), "Could not create user data directory"
        msg = f"SMOKE OK (frozen={getattr(sys, 'frozen', False)}, assets={core.ASSETS}, data={core.data_dir()})\n"
        if out_path:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(msg)
        elif sys.stdout is not None:
            sys.stdout.write(msg)
            sys.stdout.flush()
        os._exit(0)
    except BaseException:
        tb = traceback.format_exc()
        if out_path:
            with suppress(OSError):
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(tb)
        elif sys.stderr is not None:
            with suppress(Exception):
                sys.stderr.write(tb)
                sys.stderr.flush()
        os._exit(1)


if _smoke_flag() is not None:
    _run_smoke_test(_smoke_flag() or "")

import hidemyiphone as core


def _try_focus_existing(port: int) -> str:
    """Return 'focused' if a running desktop app raised its window, 'browser' if CLI server is up, else 'none'."""
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/focus",
            data=b"{}",
            method="POST",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=1.5) as r:
            if r.status == 200:
                data = json.loads(r.read().decode() or "{}")
                return "focused" if data.get("focused") else "browser"
    except Exception:
        pass
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/status", headers={"Host": f"127.0.0.1:{port}"})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            if r.status == 200:
                return "browser"
    except Exception:
        pass
    return "none"


def _status_summary(phone: core.Phone | None) -> tuple[str, str, bool]:
    """Return (tray_short_label, menu_status_line, is_faking)."""
    if phone is None:
        return "HideMyiPhone", "Starting…", False
    if phone.stop_requested:
        return "◐ Stopping", "Stops as soon as your iPhone is reachable", True
    if phone.unsure and phone.want:
        return "◐ Checking", "Not sure your iPhone got that, retrying", True
    if phone.held:
        spot = phone.position()
        doing = "On a route" if phone.route else "Holding"
        return "● Held", f"{doing} · {spot['lat']:.4f}, {spot['lon']:.4f} · safe to quit", True
    sess = phone.session
    alive = sess is not None and sess.alive
    loc = sess.location if alive else None
    if alive and loc is not None:
        via = "Wi‑Fi" if sess.transport == "wifi" else "Cable"
        return f"● {via}", f"Faking over {via} · {loc['lat']:.4f}, {loc['lon']:.4f}", True
    if phone.want:
        if phone.wifi_error and "locked" in phone.wifi_error.lower():
            return "◐ Locked", "Phone locked · retrying every 5s", True
        return "◐ Reconnecting", "Reconnecting to your iPhone…", True
    return "○ Idle", "Not faking", False


def _setup_macos_menubar(window, phone_ref, on_stop, on_quit, on_leave, on_terminate, tray_ready: threading.Event):
    """Attach a native NSStatusBar menu inside pywebview's Cocoa NSApplication loop."""
    try:
        import objc
        from AppKit import (
            NSApp,
            NSMenu,
            NSMenuItem,
            NSObject,
            NSStatusBar,
            NSVariableStatusItemLength,
        )
        from PyObjCTools import AppHelper
    except Exception:
        return None

    state = {"item": None, "status_item": None, "stop_item": None, "delegate": None, "app_delegate": None}

    def _show_window():
        with suppress(Exception):
            window.show()
            window.restore()
        with suppress(Exception):
            NSApp.activateIgnoringOtherApps_(True)

    class _AppDelegate(NSObject):
        """Replaces pywebview's app delegate, which handles Quit exactly like closing the window. While faking that
        hid the window and cancelled the quit, so ⌘Q, logging out and the updater's "quit" all did nothing."""

        def applicationShouldTerminate_(self, _app):
            on_terminate()
            return 1  # NSTerminateNow

        def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible):
            # Opening the app again from the Dock or Spotlight brings back a hidden window.
            _show_window()
            return True

        def applicationSupportsSecureRestorableState_(self, _app):
            return True

    class _TrayDelegate(NSObject):
        def openMap_(self, _sender):
            _show_window()

        def stopFaking_(self, _sender):
            threading.Thread(target=on_stop, daemon=True).start()

        def quitApp_(self, _sender):
            threading.Thread(target=on_quit, daemon=True).start()

        def leaveApp_(self, _sender):
            threading.Thread(target=on_leave, daemon=True).start()

    def _init_on_main():
        app_delegate = _AppDelegate.alloc().init()
        state["app_delegate"] = app_delegate  # NSApp only keeps a weak reference
        NSApp.setDelegate_(app_delegate)

        delegate = _TrayDelegate.alloc().init()
        status_bar = NSStatusBar.systemStatusBar()
        item = status_bar.statusItemWithLength_(NSVariableStatusItemLength)
        item.button().setTitle_("○ HideMyiPhone")

        menu = NSMenu.alloc().init()
        status_mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Not faking", None, "")
        status_mi.setEnabled_(False)
        menu.addItem_(status_mi)
        menu.addItem_(NSMenuItem.separatorItem())

        open_mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Open Map", "openMap:", "")
        open_mi.setTarget_(delegate)
        menu.addItem_(open_mi)

        stop_mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Back to real location", "stopFaking:", "")
        stop_mi.setTarget_(delegate)
        stop_mi.setEnabled_(False)
        menu.addItem_(stop_mi)

        menu.addItem_(NSMenuItem.separatorItem())

        quit_mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Back to real & Quit", "quitApp:", "")
        quit_mi.setTarget_(delegate)
        menu.addItem_(quit_mi)

        leave_mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Quit", "leaveApp:", "")
        leave_mi.setTarget_(delegate)
        menu.addItem_(leave_mi)

        item.setMenu_(menu)
        state.update({"item": item, "status_item": status_mi, "stop_item": stop_mi, "delegate": delegate})
        tray_ready.set()

    AppHelper.callAfter(_init_on_main)

    def _updater():
        last = None
        while not state.get("stopped"):
            short, detail, active = _status_summary(phone_ref())
            snap = (short, detail, active)
            if snap != last and state["item"] is not None:
                last = snap

                def _apply(s=short, d=detail, a=active):
                    if state["item"] is not None:
                        state["item"].button().setTitle_(s)
                        state["status_item"].setTitle_(d)
                        state["stop_item"].setEnabled_(a)

                with suppress(Exception):
                    AppHelper.callAfter(_apply)
            time.sleep(2)

    threading.Thread(target=_updater, daemon=True).start()

    def _cleanup():
        state["stopped"] = True
        if state["item"] is not None:
            with suppress(Exception):
                AppHelper.callAfter(lambda: NSStatusBar.systemStatusBar().removeStatusItem_(state["item"]))

    return _cleanup


def _setup_windows_tray(window, phone_ref, on_stop, on_quit, on_leave, tray_ready: threading.Event):
    """Run a native Windows system tray icon alongside Edge WebView2."""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return None

    def _make_icon(color: str):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((6, 6, 58, 58), fill=color, outline="#ffffff", width=6)
        return img

    icons = {"active": _make_icon("#30d158"), "warn": _make_icon("#ff9f0a"), "idle": _make_icon("#0a84ff")}

    def _show(_icon=None, _item=None):
        with suppress(Exception):
            window.show()
            window.restore()

    menu = pystray.Menu(
        pystray.MenuItem("Open Map", _show, default=True),
        pystray.MenuItem("Back to real location", lambda _i, _m: threading.Thread(target=on_stop, daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Back to real & Quit", lambda _i, _m: threading.Thread(target=on_quit, daemon=True).start()),
        pystray.MenuItem("Quit", lambda _i, _m: threading.Thread(target=on_leave, daemon=True).start()),
    )
    tray = pystray.Icon("HideMyiPhone", icons["idle"], "HideMyiPhone", menu)
    stopped = threading.Event()

    def _run_tray():
        tray_ready.set()
        with suppress(Exception):
            tray.run()

    def _updater():
        last = None
        while not stopped.is_set():
            short, detail, active = _status_summary(phone_ref())
            key = "warn" if short.startswith("◐") else ("active" if active else "idle")
            if (key, detail) != last:
                last = (key, detail)
                with suppress(Exception):
                    tray.icon = icons[key]
                    tray.title = f"HideMyiPhone — {detail}"
            time.sleep(2)

    threading.Thread(target=_run_tray, daemon=True).start()
    threading.Thread(target=_updater, daemon=True).start()

    def _cleanup():
        stopped.set()
        with suppress(Exception):
            tray.stop()

    return _cleanup


def main() -> None:
    try:
        import webview
    except ImportError:
        # Dev environment without desktop deps: fall back cleanly to browser mode.
        core.main()
        return

    try:
        server, phone, _ = core.start_server(core.HOST, core.PORT)
    except OSError:
        existing = _try_focus_existing(core.PORT)
        if existing == "focused":
            return
        if existing == "browser":
            webbrowser.open(f"http://localhost:{core.PORT}")
            return
        raise

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    quitting = threading.Event()
    tray_ready = threading.Event()
    cleaned_up = threading.Event()
    tray_cleanup = [None]

    url = f"http://127.0.0.1:{core.PORT}"
    window = webview.create_window(
        "HideMyiPhone",
        url,
        width=1140,
        height=740,
        min_size=(760, 520),
    )

    def _focus_window():
        def _show():
            with suppress(Exception):
                window.show()
                window.restore()
            if sys.platform == "darwin":
                with suppress(Exception):
                    from AppKit import NSApp
                    NSApp.activateIgnoringOtherApps_(True)

        if sys.platform == "darwin":
            try:
                from PyObjCTools import AppHelper
                AppHelper.callAfter(_show)
                return
            except Exception:
                pass
        _show()

    def _stop_faking():
        with suppress(Exception):
            phone.run(phone.clear(), timeout=90)

    def _quit_app(restore_real: bool = True):
        if quitting.is_set():
            return
        if restore_real and (phone.held or phone.unsure):
            try:
                phone.run(phone.clear(), timeout=90)
            except Exception:
                _focus_window()  # the phone is out of reach and still faking: stay open, the page says what to do
                return
        quitting.set()
        if not cleaned_up.is_set():
            cleaned_up.set()
            core.stop_server(server, restore_real=restore_real)
        if tray_cleanup[0] is not None:
            with suppress(Exception):
                tray_cleanup[0]()
        with suppress(Exception):
            window.destroy()

    def _leave_app():
        _quit_app(restore_real=not phone.held)

    def _on_terminate():
        """⌘Q, logout or an external "quit". Runs on the main thread, right before the process exits."""
        quitting.set()
        if not cleaned_up.is_set():
            cleaned_up.set()
            core.stop_server(server, restore_real=True)

    core.focus_callback = _focus_window
    core.quit_callback = _quit_app

    def _on_closing():
        # Hide to the menu bar / tray instead of quitting while something still needs this program.
        if not quitting.is_set() and phone.needs_running and tray_ready.is_set():
            with suppress(Exception):
                window.hide()
            return False
        quitting.set()
        return True

    window.events.closing += _on_closing

    def _on_ready():
        if sys.platform == "darwin":
            tray_cleanup[0] = _setup_macos_menubar(
                window, lambda: phone, _stop_faking, _quit_app, _leave_app, _on_terminate, tray_ready
            )
        elif sys.platform == "win32":
            tray_cleanup[0] = _setup_windows_tray(
                window, lambda: phone, _stop_faking, _quit_app, _leave_app, tray_ready
            )

    try:
        webview.start(_on_ready)
    finally:
        quitting.set()
        if tray_cleanup[0] is not None:
            with suppress(Exception):
                tray_cleanup[0]()
        if not cleaned_up.is_set():
            cleaned_up.set()
            core.stop_server(server, restore_real=True)


if __name__ == "__main__":
    main()
