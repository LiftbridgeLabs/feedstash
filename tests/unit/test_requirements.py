"""requirements.txt is made from requirements.in: a change to one without the other must not go unnoticed."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
PIN = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==(\S+)", re.M)


def pins(name: str) -> dict[str, str]:
    return {re.sub(r"[-_.]+", "-", package).lower(): version for package, version in PIN.findall((ROOT / name).read_text())}


def test_the_locked_list_has_every_library_we_chose_at_the_version_we_chose():
    chosen, locked = pins("requirements.in"), pins("requirements.txt")
    assert chosen and {package: locked.get(package) for package in chosen} == chosen


def test_every_locked_library_has_a_checksum():
    entries = re.split(r"\n(?=[A-Za-z0-9])", (ROOT / "requirements.txt").read_text())
    without = [entry.split()[0] for entry in entries if not entry.startswith("#") and "--hash=sha256:" not in entry]
    assert not without
