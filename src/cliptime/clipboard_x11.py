from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from time import time_ns

from gi.repository import GLib
from Xlib import X, Xatom, display, error
from Xlib.ext import xfixes
from Xlib.protocol import event
from Xlib.xobject.drawable import Window

from cliptime.storage import MAX_CLIP_BYTES


TRANSFER_TIMEOUT_MS = 2000
PROPERTY_WORDS = MAX_CLIP_BYTES // 4


@dataclass
class Transfer:
    window: Window
    owner_id: int
    selection_time: int
    observed_ms: int
    epoch: int
    target: int
    timeout_id: int = 0
    incremental: bool = False
    atoms: list[int] = field(default_factory=list)
    text: bytearray = field(default_factory=bytearray)


@dataclass
class RestoredClip:
    window: Window
    clip_id: int
    payload: bytes
    latin1: bytes | None
    timestamp: int = X.CurrentTime


class Clipboard:
    def __init__(
        self,
        get_epoch: Callable[[], int | None],
        on_text: Callable[[str, int, int], None],
        on_disconnect: Callable[[], None],
    ):
        self.get_epoch = get_epoch
        self.on_text = on_text
        self.on_disconnect = on_disconnect
        self.display = display.Display()
        self.transfer: Transfer | None = None
        self.restored: RestoredClip | None = None
        try:
            if not self.display.has_extension('XFIXES'):
                raise ValueError('The X11 display does not provide XFixes')
            self.display.xfixes_query_version()
            self.root = self.display.screen().root
            atom = self.display.intern_atom
            self.selection = atom('CLIPBOARD')
            self.targets = atom('TARGETS')
            self.incr = atom('INCR')
            self.timestamp = atom('TIMESTAMP')
            self.multiple = atom('MULTIPLE')
            self.atom_pair = atom('ATOM_PAIR')
            self.property = atom('_CLIPTIME_SELECTION')
            self.text_targets = (atom('UTF8_STRING'), atom('text/plain;charset=utf-8'), atom('text/plain'))
            self.excluded_targets = {atom(name) for name in (
                'x-kde-passwordManagerHint', 'application/x-kde-passwordManagerHint',
                'x-special/gnome-copied-files', 'application/x-kde-cutselection',
            )}
            self.listener = self._new_window()
            self.display.xfixes_select_selection_input(
                self.listener, self.selection,
                xfixes.XFixesSetSelectionOwnerNotifyMask | xfixes.XFixesSelectionWindowDestroyNotifyMask
                | xfixes.XFixesSelectionClientCloseNotifyMask,
            )
            self.display.sync()
            self.source = GLib.io_add_watch(
                self.display.fileno(), GLib.PRIORITY_DEFAULT,
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_ready,
            )
        except Exception:
            self.display.close()
            raise

    def _new_window(self) -> Window:
        return self.root.create_window(0, 0, 1, 1, 0, X.CopyFromParent, event_mask=X.PropertyChangeMask)

    def _on_ready(self, _descriptor, condition) -> bool:
        try:
            if not condition & (GLib.IO_HUP | GLib.IO_ERR):
                self._drain()
                return GLib.SOURCE_CONTINUE
        except (OSError, error.ConnectionClosedError):
            pass
        self.source = None
        self.on_disconnect()
        return GLib.SOURCE_REMOVE

    def _drain(self, *, discard_captures: bool = False) -> None:
        try:
            while self.display.pending_events():
                message = self.display.next_event()
                if isinstance(message, xfixes.SelectionNotify):
                    self._owner_changed(message, discard_captures)
                elif message.type == X.SelectionNotify:
                    self._selection_received(message)
                elif message.type == X.PropertyNotify:
                    self._property_changed(message)
                elif message.type == X.SelectionRequest:
                    self._serve(message)
                elif message.type == X.SelectionClear and self.restored and message.window == self.restored.window:
                    self.release_restored()
        finally:
            self.display.flush()

    def discard_captures(self) -> None:
        self.cancel_capture()
        self.display.sync()
        self._drain(discard_captures=True)

    def _owner_changed(self, message, discard: bool) -> None:
        if message.selection != self.selection:
            return
        self.cancel_capture()
        if self.restored and message.owner == self.restored.window:
            self.restored.timestamp = message.selection_timestamp
            return
        if discard or not message.owner or message.sub_code != xfixes.XFixesSetSelectionOwnerNotify:
            return
        epoch = self.get_epoch()
        if epoch is None:
            return
        transfer = Transfer(
            self._new_window(), message.owner.id, message.timestamp, time_ns() // 1_000_000, epoch, self.targets,
        )
        self.transfer = transfer
        transfer.timeout_id = GLib.timeout_add(TRANSFER_TIMEOUT_MS, self._expire_transfer, transfer)
        self._request(transfer)

    def _request(self, transfer: Transfer) -> None:
        transfer.window.convert_selection(self.selection, transfer.target, self.property, transfer.selection_time)

    def _expire_transfer(self, transfer: Transfer) -> bool:
        transfer.timeout_id = 0
        self.cancel_capture()
        self.display.flush()
        return GLib.SOURCE_REMOVE

    def cancel_capture(self) -> None:
        if self.transfer is None:
            return
        transfer, self.transfer = self.transfer, None
        if transfer.timeout_id:
            GLib.source_remove(transfer.timeout_id)
        transfer.window.destroy()

    def _selection_received(self, message) -> None:
        transfer = self.transfer
        if transfer is None or message.requestor != transfer.window or message.selection != self.selection:
            return
        if message.target != transfer.target or message.time != transfer.selection_time:
            return
        if message.property != self.property:
            self.cancel_capture()
            return
        self._receive_property(transfer)

    def _property_changed(self, message) -> None:
        transfer = self.transfer
        if (transfer and transfer.incremental and message.window == transfer.window
                and message.atom == self.property and message.state == X.PropertyNewValue):
            self._receive_property(transfer)

    def _receive_property(self, transfer: Transfer) -> None:
        reply = transfer.window.get_property(self.property, X.AnyPropertyType, 0, PROPERTY_WORDS, delete=True)
        if reply is None or reply.bytes_after:
            self.cancel_capture()
            return
        if reply.property_type == self.incr and not transfer.incremental:
            if reply.format == 32 and len(reply.value) == 1 and reply.value[0] <= MAX_CLIP_BYTES:
                transfer.incremental = True
            else:
                self.cancel_capture()
            return
        if transfer.target == self.targets and reply.property_type == Xatom.ATOM and reply.format == 32:
            received, item_size = transfer.atoms, 4
        elif transfer.target in self.text_targets and reply.property_type in self.text_targets and reply.format == 8:
            received, item_size = transfer.text, 1
        else:
            self.cancel_capture()
            return
        if (len(received) + len(reply.value)) * item_size > MAX_CLIP_BYTES:
            self.cancel_capture()
            return
        received.extend(reply.value)
        if not transfer.incremental or not len(reply.value):
            self._complete(transfer)

    def _complete(self, transfer: Transfer) -> None:
        owner = self.display.get_selection_owner(self.selection)
        if not owner or owner.id != transfer.owner_id or self.get_epoch() != transfer.epoch:
            self.cancel_capture()
            return
        if transfer.target == self.targets:
            offered = set(transfer.atoms)
            target = next((atom for atom in self.text_targets if atom in offered), None)
            if target is None or offered & self.excluded_targets:
                self.cancel_capture()
                return
            transfer.target = target
            transfer.incremental = False
            transfer.atoms.clear()
            self._request(transfer)
            return
        self.cancel_capture()
        if transfer.text and b'\x00' not in transfer.text:
            try:
                body = transfer.text.decode('utf-8')
            except UnicodeDecodeError:
                return
            self.on_text(body, transfer.observed_ms, transfer.epoch)

    def restore(self, clip_id: int, body: str) -> bool:
        payload = body.encode('utf-8')
        try:
            latin1 = body.encode('latin-1')
        except UnicodeEncodeError:
            latin1 = None
        self.discard_captures()
        window = self._new_window()
        window.set_selection_owner(self.selection, X.CurrentTime)
        if self.display.get_selection_owner(self.selection) != window:
            window.destroy()
            self.display.flush()
            return False
        self.release_restored()
        self.restored = RestoredClip(window, clip_id, payload, latin1)
        self._drain()
        return self.restored is not None

    def _serve(self, request) -> None:
        restored = self.restored
        result_property = X.NONE
        if restored and request.owner == restored.window and request.selection == self.selection:
            time_delta = (request.time - restored.timestamp) & 0xffffffff
            if request.time and time_delta >= 0x80000000:
                self._notify_requestor(request, X.NONE)
                return
            destination = request.property or request.target
            if request.target == self.multiple and request.property:
                if self._serve_multiple(request.requestor, destination, restored):
                    result_property = destination
            elif self._write_target(request.requestor, destination, request.target, restored):
                result_property = destination
        self._notify_requestor(request, result_property)

    def _notify_requestor(self, request, result_property: int) -> None:
        request.requestor.send_event(event.SelectionNotify(
            time=request.time, requestor=request.requestor, selection=request.selection,
            target=request.target, property=result_property,
        ), onerror=error.CatchError(error.BadWindow))

    def _serve_multiple(self, window, destination: int, restored: RestoredClip) -> bool:
        try:
            reply = window.get_property(destination, self.atom_pair, 0, 128)
        except error.BadWindow:
            return False
        if reply is None or reply.bytes_after or reply.property_type != self.atom_pair or reply.format != 32 or len(reply.value) % 2:
            return False
        pairs = list(reply.value)
        for offset in range(0, len(pairs), 2):
            target, atom = pairs[offset:offset + 2]
            if not atom or atom == destination or not self._write_target(window, atom, target, restored):
                pairs[offset] = X.NONE
        window.change_property(destination, self.atom_pair, 32, pairs, onerror=error.CatchError(error.BadWindow))
        return True

    def _write_target(self, window, destination: int, target: int, restored: RestoredClip) -> bool:
        if target == self.targets:
            data = [self.targets, self.timestamp, self.multiple, *self.text_targets]
            if restored.latin1 is not None:
                data.append(Xatom.STRING)
            property_type, width = Xatom.ATOM, 32
        elif target == self.timestamp:
            property_type, width, data = Xatom.INTEGER, 32, [restored.timestamp]
        elif target in self.text_targets:
            property_type, width, data = target, 8, restored.payload
        elif target == Xatom.STRING and restored.latin1 is not None:
            property_type, width, data = target, 8, restored.latin1
        else:
            return False
        window.change_property(destination, property_type, width, data, onerror=error.CatchError(error.BadWindow))
        return True

    def release_restored(self) -> None:
        if self.restored:
            restored, self.restored = self.restored, None
            restored.window.destroy()
            self.display.flush()

    def close(self) -> None:
        if self.source is not None:
            GLib.source_remove(self.source)
        with suppress(error.ConnectionClosedError):
            self.cancel_capture()
        with suppress(error.ConnectionClosedError):
            self.display.close()
