# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Start a public Windows SonicTax store and open its verified local server."""

import argparse
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
from importlib import import_module
from pathlib import Path
from secrets import token_hex
import os
import signal
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import webbrowser

from investor_store_backup import copy_verified_store, ordinary
from investor_store_lock import investor_store_lock
from run_sonictax import prepare_store, serve


MODES = {'investor': ('SonicTaxInvestor', 8531), 'demo': ('SonicTaxDemo', 8530)}


def save_upgrade_backup(directory, root):
    root.mkdir(exist_ok=True)
    ordinary(root)
    with TemporaryDirectory(prefix='.building-', dir=root) as temporary:
        work = Path(temporary)
        target = work / 'verified'
        target.mkdir()
        copy_verified_store(directory, target, work)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup = root / f'{stamp}-{token_hex(4)}'
        target.rename(backup)
    print(f'Verified upgrade backup saved at {backup}', flush=True)


def open_store(directory, backup_root):
    from application_store import application_connection
    from cgt_db.database import SCHEMA_VERSION
    from investor_reset import recover_interrupted_reset

    recover_interrupted_reset(directory)
    database = directory / 'application.sqlite'
    if not database.exists() and not database.is_symlink():
        prepare_store(directory, initialize=True)
        return
    for path in directory.glob('application.sqlite*'):
        ordinary(path)
    with application_connection(directory) as db:
        version = db.execute('PRAGMA user_version').fetchone()[0]
    if version < SCHEMA_VERSION:
        save_upgrade_backup(directory, backup_root)
    prepare_store(directory, initialize=False)


def open_when_ready(port, token, stop):
    url = f'http://127.0.0.1:{port}/'
    deadline = monotonic() + 90
    while not stop.is_set() and monotonic() < deadline:
        connection = HTTPConnection('127.0.0.1', port, timeout=1)
        try:
            connection.request('GET', f'/sonictax-ready/{token}')
            with connection.getresponse() as response:
                if (response.status == 204 and response.getheader('X-SonicTax-Ready') == token
                        and not stop.is_set()):
                    print(f'SonicTax is ready at {url}  (Ctrl+C to stop)', flush=True)
                    try:
                        opened = webbrowser.open(url)
                    except (OSError, webbrowser.Error):
                        opened = False
                    if not opened:
                        print(f'Open {url} in your browser.', flush=True)
                    return
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        stop.wait(0.2)
    if not stop.is_set():
        print('SonicTax did not respond to its startup check within 90 seconds. '
              'Check the messages in this window or press Ctrl+C and try again.', flush=True)


def start(directory, port, backup_root):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(('127.0.0.1', port))
        except OSError as error:
            raise ValueError(f'Local port {port} is unavailable. If SonicTax is already open, '
                             'use its browser tab or stop it with Ctrl+C. '
                             'See the installation guide to choose another port.') from error

    directory.mkdir(parents=True, exist_ok=True)
    ordinary(directory)
    with investor_store_lock(directory):
        # NiceGUI reads its storage configuration on import.
        os.environ['NICEGUI_STORAGE_PATH'] = str(directory / '.sonictax-ui')
        os.environ['OTEL_SDK_DISABLED'] = 'true'
        os.environ.pop('NICEGUI_REDIS_URL', None)
        from fastapi import Response
        from nicegui import app
        for name in ('holdings_pilot', 'nicegui_holdings'):
            import_module(name)
        open_store(directory, backup_root)

        token = token_hex(16)

        @app.get(f'/sonictax-ready/{token}', status_code=204, include_in_schema=False)
        def ready():
            return Response(status_code=204, headers={'X-SonicTax-Ready': token})

        stop = Event()
        browser = Thread(target=open_when_ready, args=(port, token, stop), daemon=True)
        browser.start()
        try:
            serve(directory, port)
        finally:
            stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=MODES)
    parser.add_argument('--data-directory', type=Path)
    parser.add_argument('--port', type=int)
    args = parser.parse_args()

    if sys.platform != 'win32':
        parser.error('This launcher is for Windows. See the manual instructions.')
    if args.mode == 'demo' and args.data_directory is not None:
        parser.error('The demo always opens its dedicated SonicTaxDemo data folder.')
    name, default_port = MODES[args.mode]
    port = default_port if args.port is None else args.port
    other_mode = 'investor' if args.mode == 'demo' else 'demo'
    other_name, other_port = MODES[other_mode]
    if not 1024 <= port <= 65535 or port in {8528, other_port}:
        parser.error(f'Choose a port from 1024 through 65535 other than 8528 or {other_port}.')
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    directory = (args.data_directory or base / name).expanduser().absolute()
    try:
        backup_root = directory.with_name(directory.name + '-upgrade-backups')
        protected = (Path(__file__).resolve().parents[1], (base / other_name).resolve(),
                     (base / 'SonicTax').resolve())
        for candidate in (directory.resolve(), backup_root.resolve()):
            if any(candidate.is_relative_to(path) or path.is_relative_to(candidate)
                   for path in protected):
                parser.error('Choose a data folder whose store and upgrade backups are separate '
                             'from the program, the other mode and the original default store.')
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
        start(directory, port, backup_root)
    except KeyboardInterrupt:
        return
    except ImportError as error:
        parser.exit(1, f'SonicTax needs its installed dependencies. '
                       f'Run Install SonicTax.cmd again. {error}\n')
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'SonicTax could not start. {error}\n')


if __name__ == '__main__':
    main()
