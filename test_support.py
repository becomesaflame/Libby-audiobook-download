"""Shared test setup."""
import atexit
import shutil
import tempfile

import libby_download as ld


def isolate_claims():
    """Point the per-book claims at a throwaway folder so tests never touch ./locks."""
    folder = tempfile.mkdtemp(prefix='claims-')
    ld.CLAIMS_DIR = folder
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder
