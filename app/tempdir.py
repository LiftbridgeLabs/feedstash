"""Somewhere to write temporary files (an export's .zip, an upload too big to hold in memory).

A container whose own files are locked read-only has no /tmp unless whoever runs it adds one. Python then finds
nowhere to write, and the export and larger uploads fail. The data folder is always writable, so a folder inside
it stands in.
"""

import logging
import tempfile
from pathlib import Path

log = logging.getLogger("feedstash")


def ensure(fallback: Path) -> None:
    """Leaves the system's temporary folder alone when there is one (TMPDIR included); otherwise uses `fallback`,
    emptied of whatever an earlier run left behind."""
    try:
        tempfile.gettempdir()
        return
    except OSError:  # "No usable temporary directory found"
        pass
    fallback.mkdir(parents=True, exist_ok=True)
    for leftover in fallback.iterdir():
        if leftover.is_file():
            leftover.unlink(missing_ok=True)
    tempfile.tempdir = str(fallback)
    log.warning("No temporary folder in this container; using %s", fallback)
