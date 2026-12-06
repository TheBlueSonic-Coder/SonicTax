# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Process-lifetime lock shared by the local SonicTax launchers."""
from contextlib import contextmanager
import os


@contextmanager
def investor_store_lock(directory):
    lock_path = directory / '.sonictax.lock'
    if lock_path.is_symlink() or (lock_path.exists() and
                                  (not lock_path.is_file() or lock_path.stat().st_nlink != 1)):
        raise ValueError('The investor store lock must be an ordinary local file.')
    # Keep the file in place. Deleting it could give two processes different locks.
    # Closing the descriptor releases the lock, including after an interrupted run.
    with lock_path.open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('Cannot lock this investor store. Close any other SonicTax instance '
                             'using it and check that the folder is writable.') from error
        yield
