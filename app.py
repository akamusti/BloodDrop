"""GTK 4 desktop interface for BloodDrop."""

import http.client
import logging
import os
from pathlib import Path
import sys
import threading
import time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from transport import Node, Protocol

ROOT = Path(__file__).resolve().parent


def label(text, style=None):
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_wrap(True)
    if style:
        widget.add_css_class(style)
    return widget


def human_size(size):
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


class BloodDrop(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="io.github.akamusti.BloodDrop")
        self.window = None
        self.node = None
        self.outgoing = False
        self.rows = {}
        self.row_signature = ()
        self.last_progress = 0
        self.progress_lock = threading.Lock()
        self.prompts = set()
        self.dialogs = {}

    def do_activate(self):
        if self.window is not None:
            self.window.present()
            return
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
        provider = Gtk.CssProvider()
        provider.load_from_path(str(ROOT / "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.window = Gtk.ApplicationWindow(application=self, title="BloodDrop")
        self.window.set_default_size(640, 620)
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        for side in ("top", "bottom", "start", "end"):
            getattr(frame, f"set_margin_{side}")(24)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(frame)
        self.window.set_child(scroller)

        brand = Gtk.Box(spacing=12)
        mark = Gtk.Image.new_from_file(str(ROOT / "blooddrop.svg"))
        mark.set_pixel_size(38)
        brand.append(mark)
        brand.append(label("BloodDrop", "wordmark"))
        frame.append(brand)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        panel.add_css_class("upload-panel")
        panel.append(label("Send files nearby", "hero-title"))
        panel.append(label("Choose a device, then drop files here or select them.", "muted"))
        self.choose = Gtk.Button(label="Choose files")
        self.choose.add_css_class("primary")
        self.choose.set_halign(Gtk.Align.START)
        self.choose.connect("clicked", self.choose_files)
        panel.append(self.choose)
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self.drop_files)
        panel.add_controller(drop)
        frame.append(panel)

        peers = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        peers.append(label("Nearby devices", "section-title"))
        self.devices = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.devices.add_css_class("devices")
        self.devices.connect("row-selected", lambda *_: self.refresh_button())
        peers.append(self.devices)
        self.empty = label("Listening for LocalSend devices on this network…", "muted")
        peers.append(self.empty)
        frame.append(peers)

        self.status = label("Starting BloodDrop…", "muted")
        self.progress = Gtk.ProgressBar()
        self.progress.set_visible(False)
        frame.append(self.progress)
        frame.append(self.status)

        state_base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        download_dir = Path(GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or Path.home())
        try:
            self.node = Node(Protocol(), state_base / "blooddrop", download_dir / "BloodDrop",
                             self.request_acceptance, self.event)
            self.node.start()
        except (OSError, ValueError) as error:
            self.update_event("error", f"Could not start BloodDrop: {error}")
        else:
            self.status.set_text(f"Ready to receive as {self.node.info['alias']}.")
            GLib.timeout_add(1000, self.refresh_devices)
        self.refresh_button()
        self.window.present()

    def refresh_devices(self):
        peers = self.node.nearby()
        signature = tuple((peer.fingerprint, peer.address, peer.info["port"], peer.info["alias"]) for peer in peers)
        if signature == self.row_signature:
            self.rows.update({peer.fingerprint: peer for peer in peers})
            return True
        selected = self.selected_peer()
        self.row_signature = signature
        self.rows = {peer.fingerprint: peer for peer in peers}
        while row := self.devices.get_row_at_index(0):
            self.devices.remove(row)
        for peer in peers:
            row = Gtk.ListBoxRow()
            row.peer_key = peer.fingerprint
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            content.add_css_class("device-row")
            content.append(label(peer.info["alias"], "device-name"))
            content.append(label(f"{peer.address} · Local network", "muted"))
            row.set_child(content)
            self.devices.append(row)
            if selected and peer.fingerprint == selected.fingerprint:
                self.devices.select_row(row)
        if len(peers) == 1 and not self.devices.get_selected_row():
            self.devices.select_row(self.devices.get_row_at_index(0))
        self.empty.set_visible(not peers)
        self.refresh_button()
        return True

    def selected_peer(self):
        row = self.devices.get_selected_row()
        return self.rows.get(row.peer_key) if row else None

    def refresh_button(self):
        self.choose.set_sensitive(bool(self.selected_peer()) and not self.outgoing)

    def choose_files(self, _button):
        peer = self.selected_peer()
        if not peer:
            return
        picker = Gtk.FileChooserNative.new(
            "Select files to send", self.window, Gtk.FileChooserAction.OPEN, "Send", "Cancel",
        )
        picker.set_select_multiple(True)
        self.picker = picker

        def chosen(dialog, response):
            if response == Gtk.ResponseType.ACCEPT:
                files = dialog.get_files()
                self.send_files(peer, [files.get_item(i) for i in range(files.get_n_items())])
            dialog.destroy()
            self.picker = None

        picker.connect("response", chosen)
        picker.show()

    def drop_files(self, _target, file_list, _x, _y):
        peer = self.selected_peer()
        if self.outgoing or not peer:
            return False
        self.send_files(peer, file_list.get_files())
        return True

    def send_files(self, peer, files):
        if self.outgoing:
            return
        locations = [file.get_path() for file in files]
        if not locations or any(path is None for path in locations):
            self.update_event("error", "Choose local files to send.")
            return
        self.outgoing = True
        self.refresh_button()
        self.update_event("waiting", f"Waiting for {peer.info['alias']} to accept…")

        def send():
            try:
                self.node.send(peer, [Path(path) for path in locations])
            except (ValueError, OSError, http.client.HTTPException) as error:
                self.event("error", str(error))
            finally:
                GLib.idle_add(self.finish_send)

        threading.Thread(target=send, daemon=True).start()

    def finish_send(self):
        self.outgoing = False
        self.refresh_button()

    def request_acceptance(self, alias, files):
        answer = threading.Event()
        result = []
        GLib.idle_add(self.show_offer, alias, files, answer, result)
        if not answer.wait(110):
            GLib.idle_add(self.dismiss_offer, answer)
        return bool(result and result[0])

    def show_offer(self, alias, files, answer, result):
        if self.node is None or self.node.stopped.is_set():
            answer.set()
            return
        self.prompts.add(answer)
        names = "\n".join(file["fileName"] for file in files[:6])
        if len(files) > 6:
            names += f"\n… and {len(files) - 6} more"
        size = human_size(sum(file["size"] for file in files))
        dialog = Gtk.MessageDialog(
            transient_for=self.window, modal=True,
            message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
            text=f"Receive {len(files)} file(s) from {alias}?",
            secondary_text=f"{names}\n\n{size} · Save to {self.node.downloads}",
        )
        dialog.add_button("Decline", Gtk.ResponseType.CANCEL)
        dialog.add_button("Accept", Gtk.ResponseType.ACCEPT).add_css_class("primary")
        self.dialogs[answer] = dialog

        def decided(_dialog, response):
            result.append(response == Gtk.ResponseType.ACCEPT)
            self.dismiss_offer(answer)
            answer.set()

        dialog.connect("response", decided)
        dialog.present()

    def dismiss_offer(self, answer):
        self.prompts.discard(answer)
        dialog = self.dialogs.pop(answer, None)
        if dialog:
            dialog.destroy()

    def event(self, kind, payload):
        if kind == "progress":
            with self.progress_lock:
                now = time.monotonic()
                if now - self.last_progress < 0.12:
                    return
                self.last_progress = now
        GLib.idle_add(self.update_event, kind, payload)

    def update_event(self, kind, payload):
        if kind == "progress":
            name, done, total = payload
            self.progress.set_visible(True)
            self.progress.set_fraction(done / total if total else 1.0)
            self.status.set_text(f"{name} · {human_size(done)} of {human_size(total)}")
        else:
            self.progress.set_visible(False)
            self.status.set_text(payload)
        if kind == "error":
            self.status.add_css_class("error-text")
        else:
            self.status.remove_css_class("error-text")

    def do_shutdown(self):
        for answer in tuple(self.prompts):
            self.dismiss_offer(answer)
            answer.set()
        if self.node:
            self.node.close()
        Gtk.Application.do_shutdown(self)


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("BLOODDROP_LOG_LEVEL", "WARNING"))
    raise SystemExit(BloodDrop().run(sys.argv))
