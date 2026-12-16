"""PyInstaller runtime hook: alias stdlib ``sqlite3`` to ``sqlcipher3.dbapi2``.

Sortify intentionally excludes stdlib ``sqlite3`` / ``_sqlite3`` in
``smart-autosorter.spec`` so no unencrypted SQLite binary is bundled and all
application database access uses SQLCipher.  Third-party ML dependencies
(notably ``llama_cpp`` -> ``diskcache``) unconditionally execute
``import sqlite3`` at import time.

This hook runs only inside the frozen executable before ``smart_autosorter/main.py`` and
registers ``sqlcipher3.dbapi2`` as ``sys.modules["sqlite3"]`` when stdlib
``sqlite3`` is absent.
"""

from __future__ import annotations

import importlib.util
import sys


def install_sqlite3_alias() -> bool:
    """Alias ``sqlite3`` to ``sqlcipher3.dbapi2`` when stdlib ``sqlite3`` is absent.

    Returns ``True`` if the alias was installed, ``False`` otherwise.
    """
    if "sqlite3" in sys.modules:
        return False
    if importlib.util.find_spec("sqlite3") is not None:
        return False
    try:
        from sqlcipher3 import dbapi2 as sqlcipher_dbapi2
    except ImportError:
        return False
    sys.modules["sqlite3"] = sqlcipher_dbapi2
    return True


install_sqlite3_alias()
