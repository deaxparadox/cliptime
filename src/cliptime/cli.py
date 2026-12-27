import argparse
import sqlite3
import sys
from pathlib import Path

from cliptime.paths import history_path, model_cache
from cliptime.storage import open_history


def main() -> int:
    parser = argparse.ArgumentParser(prog='cliptime', description='Semantic Clipboard Time Machine')
    commands = parser.add_subparsers(dest='command', required=True)
    database = commands.add_parser('init-db', help='initialize the local history database')
    database.add_argument('--database', type=Path, default=history_path())
    commands.add_parser('model-install', help='download and verify the pinned model artifacts')
    benchmark = commands.add_parser('benchmark', help='evaluate search using synthetic clips')
    benchmark.add_argument('--lexical-only', action='store_true', help='run the baseline without an installed model')
    commands.add_parser('start', help='run the X11 clipboard watcher in the foreground')
    commands.add_parser('status', help='show watcher and recording status')
    commands.add_parser('stop', help='stop the watcher')
    commands.add_parser('pause', help='pause recording')
    commands.add_parser('resume', help='enable recording for new copies')
    commands.add_parser('history', help='list recorded clip IDs, dates, and sizes')
    restore = commands.add_parser('restore', help='return a saved clip to the clipboard')
    restore.add_argument('clip_id', type=int)
    delete = commands.add_parser('delete', help='delete a saved clip')
    delete.add_argument('clip_id', type=int)
    clear = commands.add_parser('clear-history', help='delete all saved clips')
    clear.add_argument('--yes', action='store_true', required=True, help='confirm deletion of all saved clips')
    args = parser.parse_args()
    try:
        if args.command == 'init-db':
            with open_history(args.database) as connection:
                integrity = connection.execute('PRAGMA quick_check').fetchone()[0]
                if integrity != 'ok':
                    raise ValueError(f'Database integrity check failed: {integrity}')
                version = connection.execute('PRAGMA user_version').fetchone()[0]
            print(f'Database ready at {args.database} (schema {version})')
            return 0
        if args.command == 'model-install':
            from cliptime.embeddings import install_model

            print(f'Model ready at {install_model(model_cache())}')
            return 0
        if args.command == 'benchmark':
            from cliptime.benchmark import print_report, run_benchmark
            from cliptime.embeddings import MiniLM

            embedder = None if args.lexical_only else MiniLM(model_cache())
            clip_count, results = run_benchmark(embedder)
            return 0 if print_report(results, clip_count, with_model=embedder is not None, output=sys.stdout) else 1

        from cliptime.desktop import run_command

        return run_command(args.command, getattr(args, 'clip_id', None))
    except (ImportError, OSError, ValueError, sqlite3.Error) as error:
        print(f'cliptime: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
