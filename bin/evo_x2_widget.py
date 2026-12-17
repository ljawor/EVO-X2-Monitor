#!/usr/bin/env python3
"""EVO-X2 desktop widget — a macOS-style widget on the desktop.

Rounded translucent card that lives just BELOW normal app windows (above the
desktop, below everything you open), follows you across Spaces, no Dock icon,
no Cmd-Tab entry. Drag it anywhere; position/size/pin/refresh-rate survive
restarts (~/.evo-x2-widget.json). Header strip:
⟳ refresh-rate picker · 📌 float above everything · × quit.

    .venv/bin/python bin/evo_x2_widget.py

Full-size version in any browser: http://127.0.0.1:8765/
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import webview  # noqa: E402

import widget_core as core  # noqa: E402

CONF = os.path.expanduser("~/.evo-x2-widget.json")


def load_conf():
    try:
        with open(CONF) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_conf(**kw):
    c = load_conf() | kw
    with open(CONF, "w") as f:
        json.dump(c, f, indent=1)


class Api:
    """Methods the widget page calls via window.pywebview.api.*"""

    def __init__(self):
        self.win = None
        self.pinned = False
        self.nswindow = None

    def set_interval(self, seconds):
        """Rate pick: core changes the stream now, this method owns persistence."""
        seconds = core.set_interval(int(seconds))
        save_conf(interval=seconds)
        return seconds

    def _apply_level(self):
        import AppKit
        import Quartz
        if self.nswindow is None:
            return
        if self.pinned:
            level = AppKit.NSStatusWindowLevel
            behavior = self.nswindow.collectionBehavior() & ~AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        else:
            # One level BELOW normal windows: above the desktop/Finder layer
            # (so it still receives mouse events — the desktop-icon layer is
            # covered by Finder's own window and swallows clicks), below every
            # app window, like a real macOS desktop widget.
            level = Quartz.CGWindowLevelForKey(Quartz.kCGNormalWindowLevelKey) - 1
            behavior = (AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                        | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        self.nswindow.setLevel_(level)
        self.nswindow.setCollectionBehavior_(behavior)

    def toggle_pin(self):
        self.pinned = not self.pinned
        self._apply_level()
        save_conf(pin=self.pinned)
        return self.pinned

    def get_pin(self):
        return self.pinned

    def quit(self):
        from AppKit import NSApplication  # pyobjc ships with pywebview
        NSApplication.sharedApplication().terminate_(None)


def get_ns_window(win):
    """Reach the real NSWindow through pywebview's cocoa internals."""
    try:
        from webview.platforms import cocoa
        view = cocoa.BrowserView.instances.get(win.uid)
        return getattr(view, "window", None)
    except Exception:  # noqa: BLE001
        return None


def place_window(nsw, conf):
    """Restore the panel's saved spot in GLOBAL coordinates, and keep it visible.

    Do NOT hand x/y to webview.create_window: pywebview's cocoa move() adds
    `screen.origin` to the given point, where `screen` is whatever
    NSScreen.mainScreen() is at that moment. With a second display attached and
    focus on it, that turned a saved x=407 into 2967 (primary width added) and
    the panel appeared to vanish. Place the NSWindow here instead: pick the
    display that owns the saved top-left point, clamp into its visible frame,
    and fall back to the primary when that display is no longer attached.
    """
    import AppKit
    from AppKit import NSScreen

    screens = NSScreen.screens()
    if not screens:
        return
    ph = screens[0].frame().size.height  # conf stores CG coords: y from primary top

    def cg_frame(s):
        f = s.frame()
        return f.origin.x, ph - (f.origin.y + f.size.height), f.size.width, f.size.height

    def cg_visible(s):
        v = s.visibleFrame()
        return v.origin.x, ph - (v.origin.y + v.size.height), v.size.width, v.size.height

    f = nsw.frame()
    w, h = int(f.size.width), int(f.size.height)
    sx, sy = conf.get("x"), conf.get("y")
    has_pos = isinstance(sx, int) and isinstance(sy, int)

    target = None
    if has_pos:
        for s in screens:
            fx, fy, fw, fh = cg_frame(s)
            if fx <= sx < fx + fw and fy <= sy < fy + fh:
                target = s
                break
    placed = target is not None
    if target is None:
        target = screens[0]

    vx, vy, vw, vh = cg_visible(target)
    w, h = min(w, int(vw)), min(h, int(vh))
    if placed:
        x = max(int(vx), min(int(sx), int(vx + vw - w)))
        y = max(int(vy), min(int(sy), int(vy + vh - h)))
    else:  # no save, or the display that held it is gone
        x, y = int(vx + vw - w - 50), int(vy + 60)

    nsw.setFrame_display_(AppKit.NSMakeRect(x, ph - y - h, w, h), True)
    print(f"placed at {x},{y} {w}x{h} on screen {screens.index(target)}"
          f"{'' if placed else ' (saved spot unavailable)'}", file=sys.stderr)


def main():
    import socket
    with socket.socket() as s:  # single instance: the shortcut is safe to spam
        if s.connect_ex(("127.0.0.1", core.PORT)) == 0:
            print("EVO-X2 widget is already running")
            return
    conf = load_conf()
    from AppKit import NSScreen
    screen = NSScreen.mainScreen().frame()
    sw, sh = int(screen.size.width), int(screen.size.height)
    core.CFG["interval"] = int(conf.get("interval", core.CFG.get("interval", 2)))
    # A rate change can also arrive over HTTP (the browser dashboard has no bridge): persist it
    # here so both paths write the same ~/.evo-x2-widget.json.
    core.CFG["on_change"] = lambda s: save_conf(interval=s)
    api = Api()
    core.start()
    win = webview.create_window(
        "EVO-X2", f"http://127.0.0.1:{core.PORT}/?widget=1",
        width=conf.get("w", 400), height=conf.get("h", min(sh - 140, 860)),
        frameless=True, on_top=False, resizable=True,
        easy_drag=True, transparent=True, vibrancy=True, js_api=api)
    api.win = win
    api.pinned = bool(conf.get("pin", False))

    promoted = threading.Event()
    frosted = threading.Event()

    def apply_frost():
        """Dark vibrancy material under the web view. Best-effort ON PURPOSE.

        Looks-only, so a pyobjc/pywebview view-tree change must degrade to a
        plain translucent panel — never raise. The view only exists once the
        web view is attached, so an empty search is retried, not fatal.
        """
        if frosted.is_set():
            return
        import AppKit
        nsw = api.nswindow
        if nsw is None:
            return
        try:
            nsw.setAppearance_(AppKit.NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))

            def _vibes(view):
                for v in view.subviews():
                    # pyobjc maps `isKindOfClass:` to `isKindOfClass_`, and older
                    # releases omit it entirely; isinstance is the stable check.
                    if isinstance(v, AppKit.NSVisualEffectView):
                        yield v
                    yield from _vibes(v)

            views = list(_vibes(nsw.contentView()))
            if not views:
                return  # web view not attached yet — the retry loop tries again
            for v in views:
                v.setMaterial_(AppKit.NSVisualEffectMaterialUnderWindowBackground)
            frosted.set()
            print(f"frost applied to {len(views)} vibrancy view(s)", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            frosted.set()  # don't spam the log; the panel just stays flat
            print(f"frost unavailable, continuing without vibrancy: {exc}", file=sys.stderr)

    def promote_to_desktop_widget():
        # no Dock icon, no Cmd-Tab; unpinned it sits just below all app
        # windows, like a real macOS desktop widget.
        #
        # Runs from the `loaded` event AND from a polling thread, because the
        # event alone is unreliable: pywebview swallows exceptions raised in
        # `loaded` handlers, so a miss leaves the panel as a normal window at
        # whatever spot NSScreen.mainScreen() chose — looking "gone" with the
        # process, port and collector all healthy.
        if promoted.is_set():
            return
        import AppKit
        AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        nsw = api.nswindow or get_ns_window(win)
        if nsw is None:
            return  # not constructed yet; the polling thread retries
        promoted.set()
        api.nswindow = nsw
        try:
            place_window(nsw, conf)
        except Exception as exc:  # noqa: BLE001 — never lose the level to a placement bug
            print(f"placement failed, keeping pywebview's spot: {exc}", file=sys.stderr)
        api._apply_level()
        nsw.setOpaque_(False)
        nsw.setBackgroundColor_(AppKit.NSColor.clearColor())
        print("promoted to desktop widget", file=sys.stderr)
        apply_frost()

    win.events.loaded += promote_to_desktop_widget
    win.events.loaded += apply_frost

    def remember():
        # pywebview has no get_positions() in this version; read the NSWindow.
        # Cocoa is bottom-left origin; conf stores CG-style top-left coords.
        # Flip against screens()[0] (owns the global origin) — mainScreen is
        # whichever display has key focus, wrong on multi-display setups.
        try:
            nsw = api.nswindow or get_ns_window(win)
            if nsw is None:
                return
            f = nsw.frame()
            sh = NSScreen.screens()[0].frame().size.height
            save_conf(x=int(f.origin.x), y=int(sh - f.origin.y - f.size.height),
                      w=int(f.size.width), h=int(f.size.height))
        except Exception:  # noqa: BLE001 — geometry save is best-effort
            pass

    win.events.closed += remember

    # The × button hard-terminates the app (no closed handler runs), so keep
    # geometry fresh in conf from a daemon thread instead.
    # (threading is imported at module level — a local re-import here would make
    # the name unbound for every earlier use inside main().)
    import time as _t
    from PyObjCTools import AppHelper  # dispatch onto the main thread

    def promote_retry():
        """Belt and braces for the `loaded` event: poll until window + frost exist."""
        for _ in range(60):  # ~12 s, then give up and leave the panel as-is
            if promoted.is_set() and frosted.is_set():
                return
            try:
                if not promoted.is_set():
                    AppHelper.callAfter(promote_to_desktop_widget)
                else:
                    AppHelper.callAfter(apply_frost)
            except Exception:  # noqa: BLE001 — main-thread dispatch is best-effort
                pass
            _t.sleep(0.2)

    threading.Thread(target=promote_retry, daemon=True).start()

    def autosave():
        last = None
        while True:
            _t.sleep(5)
            try:
                # Only save a spot WE placed. Before promotion the window is
                # wherever pywebview centred it, and saving that poisoned conf
                # with a position on the display mainScreen() happened to be.
                if not promoted.is_set() or api.nswindow is None:
                    continue
                f = api.nswindow.frame()
                sh = NSScreen.screens()[0].frame().size.height
                geo = dict(x=int(f.origin.x), y=int(sh - f.origin.y - f.size.height),
                           w=int(f.size.width), h=int(f.size.height))
                if geo != last:
                    save_conf(**geo)
                    last = geo
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=autosave, daemon=True).start()
    webview.start()


if __name__ == "__main__":
    main()
