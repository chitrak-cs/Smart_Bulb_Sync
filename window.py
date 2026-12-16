#!/usr/bin/python3
"""The app window: the web UI in its own GTK window, with its own name and dock icon.

Runs on the system Python, because GTK isn't available inside .venv.
Closing the window leaves the background service (and the lights) running.
"""
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2

NAME = "wipro-lights"


def activate(app, url):
    if app.get_windows():                          # already open: just bring it forward
        app.get_windows()[0].present()
        return
    win = Gtk.ApplicationWindow(application=app, title="Wipro Lights")
    win.set_default_size(1180, 820)
    win.set_icon_name(NAME)
    view = WebKit2.WebView()
    view.load_uri(url)
    win.add(view)
    win.show_all()


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765/"
    GLib.set_prgname(NAME)                         # becomes the window class the dock matches on
    Gdk.set_program_class(NAME)
    app = Gtk.Application(application_id="io.github.wiprolights", flags=Gio.ApplicationFlags.FLAGS_NONE)
    app.connect("activate", activate, url)
    app.run([])
