"""The anonymised CloudKit records of `tests/icloud/fixtures/records.json`, by case."""

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).parents[1] / "icloud" / "fixtures" / "records.json"

type Record = dict[str, Any]


@cache
def _document() -> dict[str, Any]:
    return dict(json.loads(FIXTURE.read_text()))


def masters() -> list[Record]:
    return copy.deepcopy(_document()["masters"])


def assets() -> list[Record]:
    return copy.deepcopy(_document()["assets"])


def case(name: str) -> list[tuple[Record, Record | None]]:
    """The assets of a case, each with its master (None for a record that has none)."""
    by_name = {master["recordName"]: master for master in masters()}
    names = _document()["cases"][name]
    found = [asset for asset in assets() if asset["recordName"] in names]
    return [(asset, by_name.get(master_name(asset) or "")) for asset in found]


def one(name: str) -> tuple[Record, Record]:
    """The single asset of a case, and its master."""
    [(asset, master)] = case(name)
    assert master is not None
    return asset, master


def master_name(asset: Record) -> str | None:
    reference = asset["fields"].get("masterRef")
    return str(reference["value"]["recordName"]) if reference else None


def content(case_name: str, record: str, prefix: str) -> bytes:
    """What iCloud serves for a file of the fixture."""
    return f"fixture {case_name} {record} {prefix}".encode()


def cases() -> list[str]:
    return list(_document()["cases"])
