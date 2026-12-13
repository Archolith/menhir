"""Cue detection and resolver prompt construction.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import os.path
import traceback
from datetime import date
from menhir.infrastructure.anchored_time_core import _log, CUES, SYSTEM, INSTRUCTIONS

def _frames(exc: BaseException, limit: int = 8) -> str:
    """Innermost-first ``file:line:function`` frames of ``exc``. Never its message: messages can
    carry fact text."""
    tb = traceback.extract_tb(exc.__traceback__)[-limit:]
    return " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in reversed(tb))


def _swallowed(where: str, exc: BaseException) -> None:
    """Debug line for an input-driven exception turned into "unusable" (class and frames only)."""
    _log.debug("anchored_time: %s unusable (%s) at %s", where, type(exc).__name__, _frames(exc))


def _clean_str(value: str) -> str:
    """``value`` without lone surrogates, which the Neo4j packer cannot encode."""
    return value.encode("utf-8", "replace").decode("utf-8")


def detect(text: str) -> list[str]:
    return [k for k, rx in CUES.items() if rx.search(text or "")]


def build_messages(turn: str, speech_date: str, facts: list[str]) -> list[dict]:
    d = date.fromisoformat(speech_date[:10])
    listed = "\n".join(f"{i}. {f}" for i, f in enumerate(facts))
    user = (f"{INSTRUCTIONS}\nNow the real input.\nSPEECH_TIME: {d.isoformat()} ({d.strftime('%A')})\n"
            f"TURN: {turn}\nFACTS:\n{listed}\nOUTPUT:")
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
