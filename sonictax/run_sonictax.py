# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Run SonicTax locally with a permanent investor store."""
import argparse
import os
from pathlib import Path
import socket
from sqlite3 import Error as SQLiteError
import sys

from investor_store_lock import investor_store_lock
from investor_store_backup import RESET_STAGE


def default_data_directory():
    if sys.platform == 'win32':
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    elif sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        data_home = Path(os.environ.get('XDG_DATA_HOME', ''))
        base = data_home if data_home.is_absolute() else Path.home() / '.local' / 'share'
    return base / 'SonicTax'


def prepare_store(directory, initialize):
    database = directory / 'application.sqlite'
    for path in directory.rglob('*'):
        if (path.is_symlink() or path.is_junction() or
                (path.is_file() and path.stat().st_nlink != 1)):
            raise ValueError('The investor store must contain ordinary files and directories. '
                             'Copy linked data to an independent folder before opening it.')
    if initialize:
        if any(path.name != '.sonictax.lock' for path in directory.iterdir()):
            raise ValueError('Initialisation requires an empty investor folder. '
                             'Omit --initialize to open an existing store.')
        from cgt_db.application import open_application
        open_application(directory).close()
        print(f'Initialised a new investor store at {directory}', flush=True)
    else:
        if not database.is_file():
            raise ValueError('No application.sqlite in the selected investor folder. '
                             'Select an existing store or use --initialize with an empty folder.')
        from application_store import application_connection
        from cgt_db.database import SCHEMA_VERSION
        with application_connection(directory) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
        if version < SCHEMA_VERSION:
            from cgt_db.application import open_application
            open_application(directory).close()
        print(f'Opened the existing investor store at {directory}', flush=True)


def serve(directory, port):
    os.environ['NICEGUI_STORAGE_PATH'] = str(directory / '.sonictax-ui')
    os.environ['UK_CGT_HMRC_CACHE_DIRECTORY'] = str(directory / 'hmrc-monthly')
    os.environ['OTEL_SDK_DISABLED'] = 'true'
    os.environ.pop('NICEGUI_REDIS_URL', None)

    from nicegui import app, ui
    from cgt_matching.hmrc_monthly import prepare_cached_publications
    from holdings_pilot import PilotService
    from nicegui_holdings import make_page

    prepare_cached_publications()

    @app.get('/health')
    def health():
        return {'status': 'ok', 'app': 'SonicTax', 'mode': 'investor'}

    service = PilotService(directory)
    try:
        ui.run(make_page(service), host='127.0.0.1', port=port,
               title='SonicTax · UK Investment Tax Calculator', show=False,
               favicon=Path(__file__).resolve().parent / 'sonictax_static' / 'img' / 'favicon.ico',
               reload=False, on_air=False, tailwind=False, prod_js=True,
               language='en-GB', fastapi_docs=False, endpoint_documentation='none',
               reconnect_timeout=20.0, show_welcome_message=False)
    finally:
        service.close(wait=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-directory', type=Path, default=default_data_directory(),
                        help='Investor data folder (default: %(default)s)')
    parser.add_argument('--initialize', action='store_true',
                        help='Create a fresh store in an empty folder')
    parser.add_argument('--port', type=int, default=8528, help='Local port (default: %(default)s)')
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('Port must be between 1024 and 65535.')

    try:
        directory = args.data_directory.expanduser().resolve()
        if not args.initialize and not ((directory / 'application.sqlite').is_file() or (directory / RESET_STAGE).exists()):
            raise ValueError('No application.sqlite in the selected investor folder. '
                             'Select an existing store or use --initialize with an empty folder.')
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', args.port))
        if args.initialize:
            directory.mkdir(parents=True, exist_ok=True)
        with investor_store_lock(directory):
            if not args.initialize:
                from investor_reset import recover_interrupted_reset
                recover_interrupted_reset(directory)
            prepare_store(directory, args.initialize)
            serve(directory, args.port)
    except (ImportError, OSError, RuntimeError, SQLiteError, ValueError) as error:
        parser.exit(1, f'SonicTax could not start. {error}\n')


if __name__ == '__main__':
    main()
