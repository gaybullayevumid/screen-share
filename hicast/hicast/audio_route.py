"""Choose where desktop sound plays while mirroring: on the board or on the laptop, switchable live.

While mirroring, hicast creates a private null sink and always captures *its* monitor for the board.
- board:  the null sink is the default output, so apps play into it -> heard on the board only.
- laptop: the real speakers are the default output again, so the null sink (and the board) is silent.
Switching only moves the default output and the playing streams, so the stream never restarts.
restore() puts the speakers back and removes the null sink.
"""
from __future__ import annotations

import logging
import shutil
import subprocess

log = logging.getLogger(__name__)

SINK = "hicast_board"
MONITOR = SINK + ".monitor"


def _pactl(*args: str) -> str:
    try:
        return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("pactl %s: %s", args[0], e)
        return ""


def available() -> bool:
    return shutil.which("pactl") is not None


def _module_ids() -> list[str]:
    out = _pactl("list", "short", "modules")
    return [ln.split("\t")[0] for ln in out.splitlines() if "module-null-sink" in ln and f"sink_name={SINK}" in ln]


def _move_inputs(sink: str) -> None:
    for ln in _pactl("list", "short", "sink-inputs").splitlines():
        _pactl("move-sink-input", ln.split("\t")[0], sink)


def prepare(settings: dict) -> str:
    """Create the null sink (if needed) and remember the real speakers. Returns the source to capture."""
    if not available():
        return ""
    current = _pactl("get-default-sink")
    if current and current != SINK:
        settings["speaker_sink"] = current
    if not _module_ids():
        _pactl("load-module", "module-null-sink", f"sink_name={SINK}",
               "sink_properties=device.description=hicast-board")
    return MONITOR


def to_board(settings: dict) -> None:
    if not available():
        return
    _pactl("set-default-sink", SINK)
    _move_inputs(SINK)
    log.info("sound on the board (laptop output %s silent)", settings.get("speaker_sink"))


def to_laptop(settings: dict) -> None:
    if not available():
        return
    speaker = settings.get("speaker_sink")
    if speaker and _pactl("get-default-sink") == SINK:
        _pactl("set-default-sink", speaker)
        _move_inputs(speaker)
        log.info("sound on the laptop (%s)", speaker)


def restore(settings: dict) -> None:
    """Send sound back to the laptop speakers and remove the null sink (safe to call anytime)."""
    if not available():
        return
    mods = _module_ids()
    if not mods and _pactl("get-default-sink") != SINK:
        return
    to_laptop(settings)
    for m in mods:
        _pactl("unload-module", m)
