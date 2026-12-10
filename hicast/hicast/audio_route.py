"""Route desktop sound to the board only, by switching output to a private null sink while mirroring.

The streamer captures the monitor of the *default* sink, so making the null sink the default sends
everything the apps play to the board and nothing to the laptop speakers. restore() puts it back.
"""
from __future__ import annotations

import logging
import shutil
import subprocess

log = logging.getLogger(__name__)

SINK = "hicast_board"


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


def route_to_board(settings: dict) -> None:
    """Make the null sink the default output. Remembers the real output in settings['speaker_sink']."""
    if not available():
        return
    current = _pactl("get-default-sink")
    if current and current != SINK:
        settings["speaker_sink"] = current
    if not _module_ids():
        _pactl("load-module", "module-null-sink", f"sink_name={SINK}",
               "sink_properties=device.description=hicast-board")
    _pactl("set-default-sink", SINK)
    _move_inputs(SINK)
    log.info("sound routed to the board (laptop output %s silenced)", settings.get("speaker_sink"))


def restore(settings: dict) -> None:
    """Send sound back to the laptop speakers and remove the null sink (safe to call anytime)."""
    if not available():
        return
    mods = _module_ids()
    if not mods and _pactl("get-default-sink") != SINK:
        return
    speaker = settings.get("speaker_sink")
    if speaker:
        _pactl("set-default-sink", speaker)
        _move_inputs(speaker)
    for m in mods:
        _pactl("unload-module", m)
    log.info("sound back on the laptop (%s)", speaker)
