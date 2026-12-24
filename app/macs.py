"""The one MAC normaliser (2.9).

Storage keys are the uppercase colonised form, AA:BB:CC:DD:EE:FF. Until
2.9 three modules each wrapped the same rule — ingest's `_format_mac`
(93 call sites in main.py, every one behind its own function-body
import), the MCP tools' `_norm_mac` and the Ecowitt cloud poller's
`_normalize_mac` — and the wrappers differed only in what they did with
junk (pass it through, raise, return None). `format_mac` is the rule and
`is_mac` is the check; the two wrappers that refuse junk compose them.

A leaf: imports nothing from the package, so anything may import it at
module top.
"""
from __future__ import annotations

import re

_COMPACT = re.compile(r"[0-9A-Fa-f]{12}")
_COLONISED = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")
MAC_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")     # the canonical form


def format_mac(raw: str | None) -> str:
    """AA:BB:CC:DD:EE:FF for a 12-hex MAC in any letter case, compact OR
    already colonised (`aa:bb:...` must not become a second device key).
    Anything else passes through unchanged: a hub id that is not a MAC
    (an Ecowitt serial, a custom source's name) is a valid device key
    too. None and "" are ""."""
    if raw and _COMPACT.fullmatch(raw):
        return ":".join(raw[i:i + 2].upper() for i in range(0, 12, 2))
    if raw and _COLONISED.fullmatch(raw):
        return raw.upper()
    return raw or ""


def is_mac(value: object) -> bool:
    """True only for the canonical form `format_mac` produces."""
    return isinstance(value, str) and MAC_RE.fullmatch(value) is not None
