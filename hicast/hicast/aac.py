"""Tiny ctypes wrapper around libfdk-aac for AAC-ELD / AAC-LC raw frames.

GStreamer's fdkaacenc cannot produce AAC-ELD, which is what the EShare receiver expects
(audioFormat 0x01000000, 480 samples per frame; see PROTOCOL.md §5).
"""
from __future__ import annotations

import ctypes
import ctypes.util

# FDK enums (aacenc_lib.h)
AACENC_AOT = 0x0100
AACENC_BITRATE = 0x0101
AACENC_BITRATEMODE = 0x0102
AACENC_SAMPLERATE = 0x0103
AACENC_SBR_MODE = 0x0104
AACENC_GRANULE_LENGTH = 0x0105
AACENC_CHANNELMODE = 0x0106
AACENC_AFTERBURNER = 0x0200
AACENC_TRANSMUX = 0x0300

IN_AUDIO_DATA = 0
OUT_BITSTREAM_DATA = 3

AOT_AAC_LC = 2
AOT_ER_AAC_ELD = 39


class _BufDesc(ctypes.Structure):
    _fields_ = [("numBufs", ctypes.c_int),
                ("bufs", ctypes.POINTER(ctypes.c_void_p)),
                ("bufferIdentifiers", ctypes.POINTER(ctypes.c_int)),
                ("bufSizes", ctypes.POINTER(ctypes.c_int)),
                ("bufElSizes", ctypes.POINTER(ctypes.c_int))]


class _InArgs(ctypes.Structure):
    _fields_ = [("numInSamples", ctypes.c_int), ("numAncBytes", ctypes.c_int)]


class _OutArgs(ctypes.Structure):
    _fields_ = [("numOutBytes", ctypes.c_int), ("numInSamples", ctypes.c_int),
                ("numAncBytes", ctypes.c_int), ("bitResState", ctypes.c_int)]


class AacError(Exception):
    pass


def _lib():
    name = ctypes.util.find_library("fdk-aac") or "libfdk-aac.so.2"
    try:
        return ctypes.CDLL(name)
    except OSError as e:
        raise AacError(f"libfdk-aac not found ({e}); install libfdk-aac2") from e


class AacEncoder:
    """Encode interleaved S16LE stereo PCM, one frame (frame_samples per channel) at a time."""

    def __init__(self, eld: bool = True, sample_rate: int = 44100, channels: int = 2, bitrate: int = 96000):
        self.lib = _lib()
        self.channels = channels
        self.frame_samples = 480 if eld else 1024
        self.frame_bytes = self.frame_samples * channels * 2
        self.handle = ctypes.c_void_p()
        if self.lib.aacEncOpen(ctypes.byref(self.handle), 0, channels) != 0:
            raise AacError("aacEncOpen failed")
        setp = self.lib.aacEncoder_SetParam
        params = [
            (AACENC_AOT, AOT_ER_AAC_ELD if eld else AOT_AAC_LC),
            (AACENC_SAMPLERATE, sample_rate),
            (AACENC_CHANNELMODE, channels),
            (AACENC_BITRATE, bitrate),
            (AACENC_TRANSMUX, 0),  # raw access units, no ADTS
            (AACENC_AFTERBURNER, 1),
        ]
        if eld:
            params += [(AACENC_GRANULE_LENGTH, 480)]  # SBR is off by default for ELD
        for key, val in params:
            if setp(self.handle, key, val) != 0:
                raise AacError(f"aacEncoder_SetParam 0x{key:x}={val} failed")
        if self.lib.aacEncEncode(self.handle, None, None, None, None) != 0:
            raise AacError("aacEncEncode init failed")
        self._out = ctypes.create_string_buffer(4096)

    def encode(self, pcm: bytes) -> bytes:
        """pcm must be exactly frame_bytes long; returns one raw AAC frame (may be empty while priming)."""
        inbuf = ctypes.create_string_buffer(pcm, len(pcm))
        in_ptr = (ctypes.c_void_p * 1)(ctypes.cast(inbuf, ctypes.c_void_p))
        in_id = (ctypes.c_int * 1)(IN_AUDIO_DATA)
        in_size = (ctypes.c_int * 1)(len(pcm))
        in_el = (ctypes.c_int * 1)(2)
        in_desc = _BufDesc(1, in_ptr, in_id, in_size, in_el)

        out_ptr = (ctypes.c_void_p * 1)(ctypes.cast(self._out, ctypes.c_void_p))
        out_id = (ctypes.c_int * 1)(OUT_BITSTREAM_DATA)
        out_size = (ctypes.c_int * 1)(len(self._out))
        out_el = (ctypes.c_int * 1)(1)
        out_desc = _BufDesc(1, out_ptr, out_id, out_size, out_el)

        in_args = _InArgs(len(pcm) // 2, 0)
        out_args = _OutArgs()
        err = self.lib.aacEncEncode(self.handle, ctypes.byref(in_desc), ctypes.byref(out_desc),
                                    ctypes.byref(in_args), ctypes.byref(out_args))
        if err != 0:
            raise AacError(f"aacEncEncode error 0x{err:x}")
        return self._out.raw[:out_args.numOutBytes]

    def close(self) -> None:
        if self.handle:
            self.lib.aacEncClose(ctypes.byref(self.handle))
            self.handle = ctypes.c_void_p()
