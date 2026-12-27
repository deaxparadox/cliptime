import os
import signal
import sqlite3
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from time import time_ns

from gi.repository import Gio, GLib
from Xlib import error

from cliptime import storage
from cliptime.clipboard_x11 import Clipboard
from cliptime.paths import history_path


APPLICATION_ID = 'io.cliptime.App'


class Watcher:
    def __init__(self, resources: ExitStack, on_disconnect):
        if os.environ.get('XDG_SESSION_TYPE') == 'wayland':
            raise ValueError('Clipboard recording requires an X11 session')
        self.connection = resources.enter_context(storage.open_history(history_path()))
        self.last_capture_failed = False
        storage.expire_history(self.connection, time_ns() // 1_000_000)
        storage.prepare_index_jobs(self.connection, time_ns() // 1_000_000)
        self.clipboard = Clipboard(self.get_epoch, self.capture, on_disconnect)
        resources.callback(self.clipboard.close)
        timer = GLib.timeout_add_seconds(60, self.sweep)
        resources.callback(GLib.source_remove, timer)

    def get_epoch(self) -> int | None:
        try:
            return storage.recording_epoch(self.connection)
        except sqlite3.Error:
            self.last_capture_failed = True
            return None

    def capture(self, body: str, copied_ms: int, epoch: int) -> None:
        try:
            storage.record_clip(self.connection, body, copied_ms, epoch)
            self.last_capture_failed = False
        except (sqlite3.Error, ValueError):
            self.last_capture_failed = True

    def set_recording(self, enabled: bool) -> str:
        if enabled and self.get_epoch() is None:
            self.clipboard.discard_captures()
        storage.set_recording(self.connection, enabled)
        if not enabled:
            self.clipboard.discard_captures()
        return 'Recording enabled.' if enabled else 'Recording paused.'

    def expire(self) -> None:
        storage.expire_history(self.connection, time_ns() // 1_000_000)
        restored = self.clipboard.restored
        if restored and not self.connection.execute('SELECT 1 FROM clips WHERE id = ?', (restored.clip_id,)).fetchone():
            self.clipboard.release_restored()

    def sweep(self) -> bool:
        try:
            self.expire()
        except sqlite3.Error:
            self.last_capture_failed = True
        return GLib.SOURCE_CONTINUE

    def status(self) -> str:
        row = self.connection.execute(
            '''SELECT (SELECT count(*) FROM clips),
                      (SELECT count(*) FROM embedding_jobs WHERE state = 'pending')''',
        ).fetchone()
        recording = 'enabled' if self.get_epoch() is not None else 'paused'
        message = f'Watcher running. Recording {recording}. Saved clips {row[0]}. Pending embeddings {row[1]}.'
        if self.last_capture_failed:
            message += ' A recent history write failed.'
        return message

    def history(self) -> str:
        self.expire()
        rows = self.connection.execute(
            'SELECT id, last_copied_ms, byte_size FROM clips ORDER BY last_copied_ms DESC, id DESC',
        )
        lines = ['ID\tLast copied\tBytes']
        for clip_id, copied_ms, byte_size in rows:
            copied = datetime.fromtimestamp(copied_ms / 1000, timezone.utc).astimezone()
            lines.append(f'{clip_id}\t{copied.isoformat(timespec="milliseconds")}\t{byte_size}')
        return '\n'.join(lines) if len(lines) > 1 else 'History is empty.'

    def restore(self, clip_id: int) -> str:
        self.expire()
        row = self.connection.execute('SELECT body FROM clips WHERE id = ?', (clip_id,)).fetchone()
        if row is None:
            raise ValueError(f'Clip {clip_id} is missing or expired')
        if not self.clipboard.restore(clip_id, row['body']):
            raise ValueError('Could not claim the X11 clipboard')
        return f'Restored clip {clip_id} to the clipboard.'

    def delete(self, clip_id: int) -> str:
        if not storage.delete_clip(self.connection, clip_id):
            raise ValueError(f'Clip {clip_id} does not exist')
        if self.clipboard.restored and self.clipboard.restored.clip_id == clip_id:
            self.clipboard.release_restored()
        return f'Deleted clip {clip_id}.'

    def clear(self) -> str:
        self.clipboard.discard_captures()
        count = storage.clear_history(self.connection)
        self.clipboard.release_restored()
        return f'Cleared {count} saved clips.'


def run_command(command: str, clip_id: int | None = None) -> int:
    flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE
    if command != 'start':
        flags |= Gio.ApplicationFlags.IS_LAUNCHER
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            owner = bus.call_sync(
                'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'NameHasOwner',
                GLib.Variant('(s)', (APPLICATION_ID,)), None, Gio.DBusCallFlags.NONE, 5000, None,
            ).unpack()[0]
        except GLib.Error as exc:
            print(f'cliptime: desktop D-Bus session unavailable ({exc.message})', file=sys.stderr)
            return 1
        if not owner:
            if command in ('status', 'stop'):
                print('Watcher stopped.')
                return 0
            print('cliptime: Start the watcher first with `cliptime start`', file=sys.stderr)
            return 1

    application = Gio.Application(application_id=APPLICATION_ID, flags=flags)
    watcher = None
    with ExitStack() as resources:
        def stop():
            application.quit()
            return GLib.SOURCE_CONTINUE

        def handle_command(_application, command_line):
            nonlocal watcher
            _, action, *arguments = command_line.get_arguments()
            try:
                if action == 'start':
                    if watcher is None:
                        if not application.get_dbus_connection():
                            raise ValueError('A desktop D-Bus session is required')
                        with ExitStack() as startup:
                            watcher = Watcher(startup, application.quit)
                            resources.enter_context(startup.pop_all())
                        for signum in (signal.SIGINT, signal.SIGTERM):
                            source = GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, stop)
                            resources.callback(GLib.source_remove, source)
                        application.hold()
                    reply = watcher.status()
                elif watcher is None:
                    if action not in ('status', 'stop'):
                        raise ValueError('Start the watcher first with `cliptime start`')
                    reply = 'Watcher stopped.'
                else:
                    match action:
                        case 'status':
                            reply = watcher.status()
                        case 'stop':
                            reply = 'Watcher stopping.'
                            GLib.idle_add(application.quit)
                        case 'pause' | 'resume':
                            reply = watcher.set_recording(action == 'resume')
                        case 'history':
                            reply = watcher.history()
                        case 'restore' | 'delete':
                            value = int(arguments[0]) if len(arguments) == 1 else 0
                            if not 0 < value <= 2**63 - 1:
                                raise ValueError('Enter a valid clip ID')
                            reply = watcher.restore(value) if action == 'restore' else watcher.delete(value)
                        case 'clear-history':
                            reply = watcher.clear()
                        case _:
                            raise ValueError('Unknown watcher command')
                command_line.print_literal(reply + '\n')
                return 0
            except (OSError, ValueError, sqlite3.Error, error.DisplayError, error.ConnectionClosedError) as exc:
                command_line.printerr_literal(f'cliptime: {exc}\n')
                return 1

        application.connect('command-line', handle_command)
        args = ['cliptime', command]
        if clip_id is not None:
            args.append(str(clip_id))
        return application.run(args)
