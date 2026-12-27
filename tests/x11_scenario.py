"""Synthetic clipboard publisher and end-to-end scenario for an isolated X11 session."""

import os
import select
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from time import monotonic, sleep, time_ns

from Xlib import X, Xatom, display, error
from Xlib.protocol import event

from cliptime.paths import history_path
from cliptime.storage import DAY_MS, save_clip, open_history


def invoke(*args, check=True):
    return subprocess.run(
        [sys.executable, '-m', 'cliptime.cli', *args], capture_output=True, text=True, timeout=5, check=check,
    )


@contextmanager
def running_watcher():
    process = subprocess.Popen([sys.executable, '-m', 'cliptime.cli', 'start'], stdout=subprocess.DEVNULL)
    try:
        deadline = monotonic() + 4
        while 'Watcher running' not in invoke('status').stdout:
            assert process.poll() is None and monotonic() < deadline, 'Watcher did not start'
            sleep(0.025)
        yield
    finally:
        invoke('stop', check=False)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        assert process.returncode == 0


def clips():
    with closing(sqlite3.connect(history_path())) as db:
        return db.execute('SELECT id, body, last_copied_ms FROM clips ORDER BY id').fetchall()


class Publisher:
    def __init__(self):
        self.display = display.Display()
        self.window = self.display.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self.clipboard = self.display.intern_atom('CLIPBOARD')
        self.targets = self.display.intern_atom('TARGETS')
        self.utf8 = self.display.intern_atom('UTF8_STRING')
        self.incr = self.display.intern_atom('INCR')
        self.requests = []
        self.outgoing = None

    def claim(self, data, *extra_targets, selection=None, chunks=None, hold=False, advertise_text=True):
        self.requests.clear()
        self.data = data
        self.offered = [self.targets, *extra_targets]
        if advertise_text:
            self.offered.append(self.utf8)
        self.chunks = chunks
        self.hold = hold
        self.outgoing = None
        self.window.set_selection_owner(selection or self.clipboard, X.CurrentTime)
        self.display.sync()

    def pump(self, predicate=None):
        deadline = monotonic() + (2 if predicate is not None else 0.25)
        while True:
            while self.display.pending_events():
                message = self.display.next_event()
                if message.type == X.SelectionRequest:
                    self._reply(message)
                elif self.outgoing and not self.hold and message.type == X.PropertyNotify:
                    requestor, property_atom, remaining = self.outgoing
                    if message.window == requestor and message.atom == property_atom and message.state == X.PropertyDelete:
                        data = next(remaining, None)
                        requestor.change_property(property_atom, self.utf8, 8, data or b'', onerror=error.CatchError(error.BadWindow))
                        if data is None:
                            self.outgoing = None
                self.display.flush()
            if predicate and predicate():
                return
            remaining = deadline - monotonic()
            if remaining <= 0:
                assert predicate is None, f'Timed out waiting for clipboard event. Requested targets: {self.requests}'
                return
            select.select([self.display.fileno()], [], [], min(remaining, 0.015))

    def _reply(self, message):
        self.requests.append(message.target)
        if message.target == self.targets:
            message.requestor.change_property(message.property, Xatom.ATOM, 32, self.offered)
        elif self.chunks is not None:
            message.requestor.change_attributes(event_mask=X.PropertyChangeMask)
            self.outgoing = (message.requestor, message.property, iter(self.chunks))
            message.requestor.change_property(message.property, self.incr, 32, [len(self.data)])
        else:
            message.requestor.change_property(message.property, self.utf8, 8, self.data)
        message.requestor.send_event(event.SelectionNotify(
            time=message.time, requestor=message.requestor, selection=message.selection,
            target=message.target, property=message.property,
        ))


def exercise_watcher(owner):
    text = '  café λ 🚀\nsecond line\n'
    with running_watcher():
        assert 'Recording paused' in invoke('status').stdout
        owner.claim(b'while paused')
        owner.pump()
        assert owner.requests == [] and not clips()

        invoke('resume')
        owner.pump()
        assert owner.requests == [] and not clips()
        owner.claim(b'primary selection', selection=Xatom.PRIMARY)
        owner.pump()
        assert owner.requests == [] and not clips()

        for excluded in ('x-kde-passwordManagerHint', 'x-special/gnome-copied-files'):
            owner.claim(b'excluded', owner.display.intern_atom(excluded))
            owner.pump(lambda: owner.targets in owner.requests)
            owner.pump()
            assert owner.requests == [owner.targets] and not clips()

        owner.claim(b'unsupported', owner.display.intern_atom('image/png'), advertise_text=False)
        owner.pump(lambda: owner.targets in owner.requests)
        owner.pump()
        assert owner.requests == [owner.targets] and not clips()

        for invalid in (b'', b'\xff', b'invalid\0text', b'z' * 65537):
            owner.claim(invalid)
            owner.pump(lambda: owner.utf8 in owner.requests)
            owner.pump()
            assert not clips()

        owner.claim(b'a', chunks=[b'a' * 32768, b'b' * 32768, b'c'])
        owner.pump(lambda: owner.utf8 in owner.requests)
        owner.pump()
        assert not clips()

        owner.claim(text.encode())
        owner.pump(lambda: len(clips()) == 1)
        clip_id, body, first_time = clips()[0]
        assert body == text
        owner.claim(text.encode())
        owner.pump(lambda: clips()[0][2] > first_time)
        assert len(clips()) == 1 and clips()[0][0] == clip_id
        before_restore = clips()
        assert 'Restored' in invoke('restore', str(clip_id)).stdout
        assert subprocess.check_output(['xclip', '-selection', 'clipboard', '-out'], timeout=5) == text.encode()
        assert clips() == before_restore

        data = b'incremental sample\n' + b'x' * (65536 - len(b'incremental sample\n'))
        owner.claim(data, chunks=[data[:32768], data[32768:]])
        owner.pump(lambda: len(clips()) == 2)
        large_clip = clips()[-1]
        assert large_clip[1].encode() == data
        invoke('restore', str(large_clip[0]))
        assert subprocess.check_output(['xclip', '-selection', 'clipboard', '-out'], timeout=5) == data
        invoke('delete', str(large_clip[0]))
        assert not owner.display.get_selection_owner(owner.clipboard)

        for command, arguments in (('pause', ()), ('clear-history', ('--yes',))):
            owner.claim(b'stale transfer', chunks=[b'stale transfer'], hold=True)
            owner.pump(lambda: owner.outgoing is not None)
            invoke(command, *arguments)
            owner.hold = False
            owner.pump()
            assert all(row[1] != 'stale transfer' for row in clips())
            if command == 'pause':
                invoke('resume')

        assert invoke('clear-history', check=False).returncode != 0
        assert not clips()
        owner.claim(b'copy superseded before it was served', chunks=[b'superseded'], hold=True)
        owner.pump(lambda: owner.outgoing is not None)
        owner.claim(b'persist on restart')
        owner.pump(lambda: len(clips()) == 1)
        assert clips()[0][1] == 'persist on restart'
        with open_history(history_path()) as db:
            save_clip(db, 'already expired', time_ns() // 1_000_000 - 31 * DAY_MS)

    with running_watcher():
        assert 'Recording enabled' in invoke('status').stdout
        assert [record[1] for record in clips()] == ['persist on restart']
        assert 'Pending embeddings 1' in invoke('status').stdout


if __name__ == '__main__':
    parent_bus = os.environ.get('CLIPTIME_TEST_PARENT_BUS')
    parent_display = os.environ.get('CLIPTIME_TEST_PARENT_DISPLAY')
    if parent_bus is None or parent_display is None or not os.environ.get('XDG_DATA_HOME') or history_path().exists():
        raise SystemExit('Run this scenario using pytest and an empty test data directory.')
    if os.environ.get('DBUS_SESSION_BUS_ADDRESS') in (None, parent_bus) or os.environ.get('DISPLAY') in (None, parent_display):
        raise SystemExit('The scenario requires a separate X11 display and D-Bus session.')
    owner = Publisher()
    with closing(owner.display):
        exercise_watcher(owner)
