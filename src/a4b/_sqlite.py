"""sqlite3, loaded before pyarrow.

A pip-installed pyarrow resolves libstdc++.so.6 from the system, and the first libstdc++ loaded serves the whole
process. Importing sqlite3 first lets the newer libstdc++ shipped with the interpreter win. If pyarrow was loaded
first and the system copy is too old, this fails with a clear message instead of a loader error.
"""

try:
    import sqlite3
except ImportError as exc:
    if "GLIBCXX" not in str(exc):
        raise
    raise ImportError(
        "sqlite3 cannot load because an older system libstdc++.so.6 was loaded first, most likely by importing "
        "pyarrow before sqlite3 or a4b. Import a4b (or sqlite3) before pyarrow in this process. "
        f"Loader error: {exc}"
    ) from exc

__all__ = ["sqlite3"]
