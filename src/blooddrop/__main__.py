"""BloodDrop's Fedora desktop application."""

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
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from . import __version__
from .transport import Node, Protocol, SendCancelled, SendControl

ASSETS = Path(__file__).resolve().parent / "assets"


def text(value, style=None, *, wrap=True):
    widget = Gtk.Label(label=value, xalign=0)
    widget.set_wrap(wrap)
    if not wrap:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
    if style:
        widget.add_css_class(style)
    return widget


def column(spacing=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def icon(name, size=18):
    widget = Gtk.Image.new_from_icon_name(name)
    widget.set_pixel_size(size)
    return widget


def action(title, symbol, style=None):
    widget = Gtk.Button()
    contents = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
    contents.append(icon(symbol))
    contents.append(Gtk.Label(label=title))
    widget.set_child(contents)
    if style:
        widget.add_css_class(style)
    return widget


def human_size(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


class BloodDrop(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="io.github.akamusti.BloodDrop")
        self.window = None
        self.node = None
        self.outgoing = False
        self.send_control = None
        self.paths = []
        self.rows = {}
        self.row_signature = ()
        self.last_progress = 0
        self.progress_sample = ("", 0, 0.0)
        self.progress_lock = threading.Lock()
        self.offer_answer = None

    def do_activate(self):
        if self.window is not None:
            self.window.present()
            return

        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", True)
        provider = Gtk.CssProvider()
        provider.load_from_path(str(ASSETS / "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self.window = Gtk.ApplicationWindow(application=self, title="BloodDrop")
        self.window.set_default_size(900, 620)
        self.window.set_size_request(620, 460)

        layout = column()
        self.window.set_child(layout)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(self.page(self.send_page()), "send")
        self.stack.add_named(self.page(self.receive_page()), "receive")
        self.window.set_titlebar(self.top_bar())
        layout.append(self.stack)
        layout.append(self.transfer_bar())

        state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "blooddrop"
        downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        self.downloads = Path(downloads or Path.home()) / "BloodDrop"
        try:
            self.node = self.create_node(state, self.downloads)
            self.node.start()
        except (OSError, ValueError) as error:
            self.update_event("error", f"Could not start BloodDrop: {error}")
            self.network.set_label("Offline")
            self.node = None
        else:
            self.device_name.set_text(self.node.info["alias"])
            self.location.set_text(str(self.downloads))
            self.network.set_label("Listening")
            self.network.add_css_class("online")
            self.status.set_text(f"Visible as {self.node.info['alias']}")
            GLib.timeout_add(750, self.refresh_devices)
        self.refresh_actions()
        self.window.present()

    def create_node(self, state, downloads):
        return Node(Protocol(), state, downloads, self.request_acceptance, self.event)

    def page(self, content):
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(content)
        content.add_css_class("page")
        return scroll

    def top_bar(self):
        bar = Gtk.HeaderBar()
        bar.add_css_class("top-bar")
        brand = Gtk.Box(spacing=9)
        mark = Gtk.Image.new_from_file(str(ASSETS / "blooddrop.svg"))
        mark.set_pixel_size(29)
        brand.append(mark)
        brand.append(text("BloodDrop", "wordmark"))
        bar.pack_start(brand)

        tabs = Gtk.Box(spacing=3)
        tabs.add_css_class("tabs")
        self.send_tab = Gtk.ToggleButton(label="Send")
        self.receive_tab = Gtk.ToggleButton(label="Receive")
        self.receive_tab.set_group(self.send_tab)
        self.send_tab.set_active(True)
        for tab, page in ((self.send_tab, "send"), (self.receive_tab, "receive")):
            tab.connect("toggled", self.switch_page, page)
            tabs.append(tab)
        bar.set_title_widget(tabs)

        right = Gtk.Box()
        self.network = Gtk.Label(label="Starting")
        self.network.add_css_class("network")
        right.append(self.network)
        bar.pack_end(right)
        return bar

    def switch_page(self, tab, page):
        if tab.get_active():
            self.stack.set_visible_child_name(page)

    def send_page(self):
        content = column(16)
        content.append(text("Send files", "title"))
        grid = Gtk.Box(spacing=16, homogeneous=True)
        grid.append(self.file_panel())
        grid.append(self.device_panel())
        content.append(grid)
        return content

    def file_panel(self):
        panel = column(12)
        panel.add_css_class("panel")
        heading = Gtk.Box(spacing=8)
        title = text("Files", "section-title")
        title.set_hexpand(True)
        heading.append(title)
        self.clear = Gtk.Button(label="Clear")
        self.clear.add_css_class("quiet")
        self.clear.connect("clicked", self.clear_selection)
        heading.append(self.clear)
        panel.append(heading)

        drop = column(10)
        drop.set_valign(Gtk.Align.START)
        drop.add_css_class("drop-zone")
        marker = icon("folder-download-symbolic", 27)
        marker.set_halign(Gtk.Align.CENTER)
        marker.add_css_class("drop-icon")
        drop.append(marker)
        self.file_summary = Gtk.Label(label="Drop files here")
        self.file_summary.add_css_class("drop-title")
        drop.append(self.file_summary)
        self.choose = action("Choose files", "list-add-symbolic", "secondary")
        self.choose.set_halign(Gtk.Align.CENTER)
        self.choose.connect("clicked", self.choose_files)
        drop.append(self.choose)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("drop", self.drop_files)
        drop.add_controller(target)
        panel.append(drop)

        self.file_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        file_scroll = Gtk.ScrolledWindow()
        file_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        file_scroll.set_max_content_height(124)
        file_scroll.set_propagate_natural_height(True)
        file_scroll.set_child(self.file_list)
        panel.append(file_scroll)
        return panel

    def device_panel(self):
        panel = column(12)
        panel.add_css_class("panel")
        title = text("Nearby devices", "section-title")
        title.set_size_request(-1, 31)
        panel.append(title)
        self.devices = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.devices.add_css_class("device-list")
        self.devices.connect("row-selected", lambda *_: self.refresh_actions())
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_max_content_height(200)
        scroll.set_propagate_natural_height(True)
        scroll.set_child(self.devices)
        panel.append(scroll)
        self.empty = column(9)
        mark = icon("network-wireless-symbolic", 26)
        mark.add_css_class("device-icon")
        mark.set_halign(Gtk.Align.START)
        self.empty.append(mark)
        self.empty.append(text("Looking for devices", "device-name"))
        self.empty.append(text("Open LocalSend on a device connected to the same Wi-Fi.", "muted"))
        panel.append(self.empty)
        panel.append(Gtk.Box(vexpand=True))
        self.send_button = action("Send files", "document-send-symbolic", "primary")
        self.send_button.set_margin_top(4)
        self.send_button.connect("clicked", self.send_selected)
        panel.append(self.send_button)
        return panel

    def receive_page(self):
        content = column(16)
        content.append(text("Receive files", "title"))
        panel = column(13)
        panel.add_css_class("receiver")
        panel.append(icon("computer-symbolic", 33))
        alias = Gtk.Label(label="Starting BloodDrop")
        alias.add_css_class("receive-name")
        panel.append(alias)
        self.device_name = alias
        hint = Gtk.Label(label="Select this device in LocalSend.")
        hint.add_css_class("muted")
        panel.append(hint)
        content.append(panel)

        self.incoming = Gtk.Box(spacing=14)
        self.incoming.add_css_class("incoming")
        self.incoming.set_visible(False)
        details = column(5)
        details.set_hexpand(True)
        self.offer_title = text("", "section-title")
        self.offer_details = text("", "muted")
        details.append(self.offer_title)
        details.append(self.offer_details)
        self.incoming.append(details)
        for title, accepted, style in (("Decline", False, "secondary"), ("Accept", True, "primary")):
            button = Gtk.Button(label=title, valign=Gtk.Align.CENTER)
            button.add_css_class(style)
            button.connect("clicked", lambda _button, answer=accepted: self.answer_offer(answer))
            self.incoming.append(button)
        content.append(self.incoming)

        destination = Gtk.Box(spacing=12)
        destination.add_css_class("panel")
        labels = column(4)
        labels.set_hexpand(True)
        labels.append(text("Save location", "section-title"))
        self.location = text("", "muted")
        labels.append(self.location)
        destination.append(labels)
        folder = action("Open folder", "folder-open-symbolic", "secondary")
        folder.connect("clicked", self.open_downloads)
        destination.append(folder)
        content.append(destination)
        return content

    def transfer_bar(self):
        bar = column(8)
        bar.add_css_class("transfer-bar")
        self.progress = Gtk.ProgressBar()
        self.progress.set_visible(False)
        bar.append(self.progress)
        line = Gtk.Box(spacing=12)
        self.status = text("Starting BloodDrop…", "muted")
        self.status.set_hexpand(True)
        line.append(self.status)
        self.rate = text("", "rate", wrap=False)
        self.rate.set_visible(False)
        line.append(self.rate)
        self.cancel_button = action("Cancel", "process-stop-symbolic", "secondary")
        self.cancel_button.set_visible(False)
        self.cancel_button.connect("clicked", self.cancel_send)
        line.append(self.cancel_button)
        bar.append(line)
        return bar

    def refresh_devices(self):
        peers = self.node.nearby()
        signature = tuple((p.fingerprint, p.address, p.info["port"], p.info["alias"]) for p in peers)
        if signature == self.row_signature:
            self.rows.update({p.fingerprint: p for p in peers})
            return True
        old = self.selected_peer()
        self.row_signature = signature
        self.rows = {p.fingerprint: p for p in peers}
        while row := self.devices.get_row_at_index(0):
            self.devices.remove(row)
        for peer in peers:
            row = Gtk.ListBoxRow()
            row.peer_key = peer.fingerprint
            line = Gtk.Box(spacing=10)
            line.add_css_class("device-row")
            mobile = peer.info.get("deviceType") == "mobile"
            symbol = icon("phone-symbolic" if mobile else "computer-symbolic", 20)
            symbol.add_css_class("device-icon")
            line.append(symbol)
            details = column(2)
            details.set_hexpand(True)
            details.append(text(peer.info["alias"], "device-name", wrap=False))
            details.append(text("Phone" if mobile else peer.address, "muted", wrap=False))
            line.append(details)
            line.append(icon("go-next-symbolic", 14))
            row.set_child(line)
            self.devices.append(row)
            if old and peer.fingerprint == old.fingerprint:
                self.devices.select_row(row)
        if len(peers) == 1 and not self.devices.get_selected_row():
            self.devices.select_row(self.devices.get_row_at_index(0))
        self.empty.set_visible(not peers)
        self.refresh_actions()
        return True

    def selected_peer(self):
        row = self.devices.get_selected_row()
        return self.rows.get(row.peer_key) if row else None

    def refresh_actions(self):
        self.choose.set_sensitive(not self.outgoing)
        self.clear.set_visible(bool(self.paths))
        self.clear.set_sensitive(not self.outgoing)
        self.send_button.set_sensitive(bool(self.node and self.paths and self.selected_peer()) and not self.outgoing)

    def choose_files(self, _button):
        self.picker = Gtk.FileChooserNative.new(
            "Choose files", self.window, Gtk.FileChooserAction.OPEN, "Add files", "Cancel",
        )
        self.picker.set_select_multiple(True)

        def chosen(dialog, response):
            if response == Gtk.ResponseType.ACCEPT:
                files = dialog.get_files()
                self.add_files(files.get_item(i) for i in range(files.get_n_items()))
            dialog.destroy()
            self.picker = None

        self.picker.connect("response", chosen)
        self.picker.show()

    def drop_files(self, _target, file_list, _x, _y):
        return self.add_files(file_list.get_files())

    def add_files(self, files):
        if self.outgoing:
            return False
        pending = []
        try:
            for file in files:
                native = file.get_path()
                if not native or not Path(native).is_file():
                    raise ValueError("Choose local files to send.")
                path = Path(native)
                if path not in self.paths and path not in pending:
                    pending.append(path)
            if len(self.paths) + len(pending) > 256:
                raise ValueError("Select up to 256 files per transfer.")
        except (OSError, ValueError) as error:
            self.update_event("error", str(error))
            return False
        self.paths.extend(pending)
        self.refresh_files()
        return True

    def clear_selection(self, _button):
        self.paths.clear()
        self.refresh_files()

    def remove_file(self, _button, path):
        if not self.outgoing:
            self.paths.remove(path)
            self.refresh_files()

    def refresh_files(self):
        while child := self.file_list.get_first_child():
            self.file_list.remove(child)
        count = len(self.paths)
        self.file_summary.set_text(f"{count} {'file' if count == 1 else 'files'} selected" if count else "Drop files here")
        for path in self.paths:
            line = Gtk.Box(spacing=8)
            line.add_css_class("file-row")
            line.append(icon("text-x-generic-symbolic", 16))
            name = text(path.name, wrap=False)
            name.set_hexpand(True)
            line.append(name)
            remove = Gtk.Button.new_from_icon_name("list-remove-symbolic")
            remove.add_css_class("quiet")
            remove.set_tooltip_text(f"Remove {path.name}")
            remove.connect("clicked", self.remove_file, path)
            line.append(remove)
            self.file_list.append(line)
        self.refresh_actions()

    def send_selected(self, _button):
        peer = self.selected_peer()
        if self.outgoing or not peer or not self.paths:
            return
        paths = list(self.paths)
        self.outgoing = True
        control = SendControl()
        self.send_control = control
        self.cancel_button.set_sensitive(True)
        self.cancel_button.set_visible(True)
        self.refresh_actions()
        self.update_event("waiting", f"Waiting for {peer.info['alias']} to accept…")

        def send():
            success = False
            try:
                self.node.send(peer, paths, control)
                success = True
            except SendCancelled:
                self.event("cancelled", "Transfer cancelled.")
            except http.client.RemoteDisconnected:
                self.event("error", "The device closed the connection. Keep LocalSend open and try again.")
            except (ValueError, OSError, http.client.HTTPException) as error:
                self.event("error", str(error))
            finally:
                GLib.idle_add(self.finish_send, success)

        threading.Thread(target=send, daemon=True).start()

    def cancel_send(self, _button):
        if self.send_control is not None:
            self.cancel_button.set_sensitive(False)
            self.update_event("waiting", "Cancelling transfer…")
            self.send_control.cancel()

    def finish_send(self, success):
        self.outgoing = False
        self.send_control = None
        self.cancel_button.set_visible(False)
        if success:
            self.paths.clear()
        self.refresh_files()

    def open_downloads(self, _button):
        try:
            self.downloads.mkdir(parents=True, exist_ok=True)
            Gio.AppInfo.launch_default_for_uri(self.downloads.as_uri(), None)
        except (GLib.Error, OSError) as error:
            self.update_event("error", f"Could not open the folder: {error}")

    def request_acceptance(self, alias, files):
        ready = threading.Event()
        decision = []
        GLib.idle_add(self.show_offer, alias, files, ready, decision)
        if not ready.wait(110):
            GLib.idle_add(self.expire_offer, ready)
        return bool(decision and decision[0])

    def show_offer(self, alias, files, ready, decision):
        if self.node is None or self.node.stopped.is_set():
            ready.set()
            return
        self.offer_answer = (ready, decision)
        count = len(files)
        names = "\n".join(file["fileName"] for file in files[:5])
        if count > 5:
            names += f"\n…and {count - 5} more"
        size = human_size(sum(file["size"] for file in files))
        self.offer_title.set_text(f"{count} {'file' if count == 1 else 'files'} from {alias}")
        self.offer_details.set_text(f"{size}\n{names}")
        self.incoming.set_visible(True)
        self.receive_tab.set_active(True)
        self.window.present()

    def expire_offer(self, ready):
        if self.offer_answer and self.offer_answer[0] is ready:
            self.answer_offer(False)

    def answer_offer(self, accepted):
        if self.offer_answer:
            ready, decision = self.offer_answer
            self.offer_answer = None
            self.incoming.set_visible(False)
            decision.append(accepted)
            ready.set()
            self.update_event("waiting", "Preparing to receive…" if accepted else "Transfer declined.")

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
            if self.send_control is not None and self.send_control.cancelled:
                return
            name, done, total = payload
            now = time.monotonic()
            previous, size, moment = self.progress_sample
            pace = (done - size) / (now - moment) if name == previous and done >= size and now > moment else 0
            self.progress_sample = (name, done, now)
            self.progress.set_visible(True)
            self.progress.set_fraction(done / total if total else 1.0)
            self.status.set_text(f"{name}  •  {human_size(done)} of {human_size(total)}")
            self.rate.set_visible(pace > 0)
            if pace > 0:
                self.rate.set_text(f"{human_size(pace)}/s")
        else:
            self.progress_sample = ("", 0, 0.0)
            self.progress.set_visible(False)
            self.rate.set_visible(False)
            self.status.set_text(payload)
        if kind == "error":
            self.status.add_css_class("error-text")
        else:
            self.status.remove_css_class("error-text")

    def do_shutdown(self):
        if self.send_control is not None:
            self.send_control.cancel()
        if self.offer_answer:
            self.answer_offer(False)
        if self.node:
            self.node.close()
        Gtk.Application.do_shutdown(self)


if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        print(f"BloodDrop {__version__}")
        raise SystemExit(0)
    logging.basicConfig(level=os.environ.get("BLOODDROP_LOG_LEVEL", "WARNING"))
    raise SystemExit(BloodDrop().run(sys.argv))
