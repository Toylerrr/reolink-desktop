"""The weekly recording schedule in the device's Record settings (Baichuan command 81 reads, 82 writes).

The settings hold one table per recording type: a text of '0' and '1' with a digit per hour, Sunday 0:00 first.
The commands and the table format follow reolink-native-linux (MIT, https://github.com/TodesengelX/reolink-native-linux).
"""
from __future__ import annotations

from typing import Iterator
from xml.etree import ElementTree as XML

GET_CMD, SET_CMD = 81, 82
DAYS = 7


def is_table(text: str) -> bool:
    """A table we understand: whole days of zeros and ones."""
    return bool(text) and len(text) % DAYS == 0 and set(text) <= {"0", "1"}


def _tables(root: XML.Element) -> Iterator[tuple[str, XML.Element]]:
    for item in root.iter():
        kind, table = item.findtext("type"), item.find("valueTable")
        if kind and kind.strip() and table is not None and is_table((table.text or "").strip()):
            yield kind.strip(), table


def read_tables(xml: str) -> dict[str, str]:
    """Recording type -> table. Empty if the device has no schedule we can edit."""
    return {kind: (table.text or "").strip() for kind, table in _tables(XML.fromstring(xml))}


def replace_tables(xml: str, changes: dict[str, str]) -> str:
    """The same settings with some tables replaced and everything else left as the device sent it."""
    root = XML.fromstring(xml)
    current = dict(_tables(root))
    for kind, table in changes.items():
        if kind not in current:
            raise ValueError(f"the device has no {kind} schedule")
        if not is_table(table) or len(table) != len((current[kind].text or "").strip()):
            raise ValueError(f"the {kind} schedule has the wrong size")
        current[kind].text = table
    return '<?xml version="1.0" encoding="UTF-8" ?>\n' + XML.tostring(root, encoding="unicode")
