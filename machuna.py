#!/usr/bin/env python3
"""
MacHuna for macOS
Translates broadcast media assets between formats: MOV, MP4, MXF, TGA sequences,
and still images to/from Grass Valley Kahuna .SWS, K-Frame EIF, K-Frame TGA, Sony TGA, and QuickTime MOV.

Requirements:
    brew install ffmpeg   (or: https://ffmpeg.org/download.html)
    pip3 install pillow numpy

Usage:
    python3 machuna.py --gui
    python3 machuna.py --convert /path/to/file.mov --number 42 --dest /path/to/destination
"""

import argparse
import errno
import gc
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import threading
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext
except ImportError:
    tk = None

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    HAS_DND = False  # Disabled -- tkdnd native library incompatible with Homebrew Python/Tk on Apple Silicon
except (ImportError, Exception):
    HAS_DND = False

VERSION = "1.25.1"


# Work folders in the system temp are named with this process (2.16.0, found
# by the M1, 2026-12-01): a conversion killed part way (End task, a crash, a
# power cut) left fill.v210, key.v210 and audio.pcm there, 16.6 GB for a
# 30-second SWS, and Windows never clears its temp. The bridge, on start,
# removes those whose process has gone (`_sweep_stopped_bridges`).
def work_prefix(what: str = '') -> str:
    """'machuna-<pid>-<what>': the start of every temp work name."""
    return f"machuna-{os.getpid()}-{what}"


def _work_folder(what: str = ''):
    """A temp work folder, removed when done, named for the sweep."""
    return tempfile.TemporaryDirectory(prefix=work_prefix(what))

# ─────────────────────────────────────────────────────────────
#  SWS format constants (reverse-engineered from binary analysis)
# ─────────────────────────────────────────────────────────────

SWS_MAGIC       = b'S&W Kahuna Still'   # confirmed - used for both stills AND clips
SWS_VERSION     = b'9.6 Release 1'
SWS_COPYRIGHT   = b'Copyright (c) : Grass Valley 2021'
SWS_HEADER_SIZE = 512
OFF_DATA_START  = 0x19C   # where the video planes begin; not always 512


def sws_data_offset(raw: bytes) -> int:
    """Where the video planes start, read from the header rather than assumed.

    MacHuna writes SWS_HEADER_SIZE here and most files say 512, so this was
    never read back - but some K-Watch files carry a 3072-byte header. Reading
    those from 512 starts every frame 2560 bytes early, which is exactly half a
    v210 line, and the picture appears split down the middle with the halves
    swapped. Falls back to 512 for anything implausible.
    """
    try:
        off = struct.unpack_from('>I', raw, OFF_DATA_START)[0]
    except Exception:
        return SWS_HEADER_SIZE
    if SWS_HEADER_SIZE <= off <= (1 << 20) and off % 4 == 0:
        return off
    return SWS_HEADER_SIZE

# Video standard codes (offset 0x188 in header)
# Video standard codes confirmed by hex analysis of K-Watch reference files (2026-05-09).
# Both 0x188 (standard code) and 0x18C (format variant) confirmed for all listed standards.
# The 0x8000 bit flags interlaced scanning -- all interlaced standards use 0xc923,
# all progressive standards use 0x4923. Confirmed by P->I transcode analysis (2026-05-09).
# Unverified standards (1080p29.97, 1080p30, 2160p variants) removed from dropdown pending
# confirmation against K-Watch reference files. See DEVELOPMENT_NOTES.md roadmap.
# 720p (1280-wide) withdrawn in v1.6.8: the SWS *output* was never verified on hardware
# and the v210 plane_size maths is wrong for non-48-multiple widths, so it produced
# corrupt files. This is a "broken + unverifiable export" withdrawal, NOT an "obsolete
# format" one: 720p/59.94 is still actively broadcast (ABC/Fox and affiliates, 2026), so
# it is a genuine candidate for proper reinstatement once a K-Watch 720p reference file
# and hardware to verify against are available. 720p/50 has little real-world demand.
VIDEO_STANDARDS = {
    '1080i50':   0xc923,   # confirmed -- 0x8000 = interlaced flag
    '1080i5994': 0xc923,   # confirmed -- 0x8000 = interlaced flag
    '1080i60':   0xc923,   # confirmed by pattern -- 0x8000 = interlaced flag
    '1080p25':   0x4923,   # confirmed
    '1080p50':   0x4923,   # confirmed
    '1080p5994': 0x4923,   # confirmed
    '1080p60':   0x4923,   # confirmed
}

# Format variant field (0x18C) -- Kahuna internal standard index, confirmed by
# hex analysis of K-Watch reference files (2026-05-09). Not a flags field.
FORMAT_VARIANTS = {
    '1080i50':   0x08,   # confirmed
    '1080i5994': 0x05,   # confirmed
    '1080i60':   0x04,   # confirmed
    '1080p25':   0x13,   # confirmed
    '1080p50':   0x18,   # confirmed
    '1080p5994': 0x17,   # confirmed
    '1080p60':   0x16,   # confirmed
}

# Reverse lookup: format variant value -> fps. All variant values are unique so
# this gives an unambiguous fps reading. Used by SWSHeader and HulaSWSHeader.
FORMAT_VARIANT_FPS = {
    0x08: 25.0,    # 1080i50   -- 25 frames/sec (50 fields/sec)
    0x05: 29.97,   # 1080i5994 -- 29.97 frames/sec (59.94 fields/sec)
    0x04: 30.0,    # 1080i60   -- 30 frames/sec (60 fields/sec)
    0x13: 25.0,    # 1080p25
    0x18: 50.0,    # 1080p50
    0x17: 59.94,   # 1080p5994
    0x16: 60.0,    # 1080p60
}

# Human-readable standard names for display, keyed by format variant (0x18C).
FORMAT_VARIANT_DISPLAY = {
    0x08: '1080i/50',   0x05: '1080i/59.94', 0x04: '1080i/60',
    0x13: '1080p/25',   0x18: '1080p/50',    0x17: '1080p/59.94',
    0x16: '1080p/60',
}


def _p_to_i_field_map(source_fps: float, video_standard: str,
                      field_order: str = 'TFF') -> str:
    """Decide how a *progressive* source maps onto an *interlaced* standard.

    Returns the ffmpeg filter to weave the source into interlaced frames, or raises
    ValueError with a user-facing message when the mapping is not valid. Shared by
    every progressive→interlaced path that knows its source frame rate (video clips,
    SWS→SWS, and clip→TGA) so the rate decision lives in one place.

    An interlaced standard has a *frame* rate (25 / 29.97 / 30) and a *field* rate of
    double that (50 / 59.94 / 60). Field-weaving pairs of progressive frames is
    correct ONLY when the source runs at the field rate — genuine 50Hz interlaced
    motion (50p→1080i50, 59.94p→1080i5994, 60p→1080i60). That weave is
    hardware-confirmed and unchanged.

    field_order ('TFF'/'BFF') picks which field leads. It defaults to TFF, the SMPTE
    standard for 1080i HD, so every caller that does not pass it keeps exactly the
    hardware-confirmed behaviour. Only the Sony TGA path overrides it, from the UI's
    field-order toggle.

    A same-rate progressive source (25p→1080i50, 30p→1080i60) would be halved by the
    weave and play at 2× speed. Instead each frame is kept whole, both fields from
    the same picture: PsF, the usual way 25p travels on a 50i system. The answer is
    '' (no filter): the frame count and the pictures are the source's own. It was
    refused until v1.19.0 (a PC tester could not read the refusal, 2026-10-28;
    decision 67). Field order makes no difference to a PsF frame. Any other rate
    needs frame-rate standards conversion, which MacHuna does not do, so it is
    blocked. This guarantees the p→i path never silently produces a wrong-speed clip.
    """
    frame_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]  # 25 / 29.97 / 30
    field_fps = frame_fps * 2                                        # 50 / 59.94 / 60
    TOL = 0.5
    if abs(source_fps - field_fps) <= TOL:
        # Double-rate source → genuine interlaced motion. Weave pairs (count halves).
        return ('tinterlace=mode=interleave_bottom' if field_order == 'BFF'
                else 'tinterlace=mode=interleave_top')
    if abs(source_fps - frame_fps) <= TOL:
        return ''   # PsF: each progressive frame is one interlaced frame, as it is
    raise ValueError(
        f"source is {source_fps:.2f}fps, which is incompatible with {video_standard} "
        f"({field_fps:.0f} fields/sec). MacHuna does not do frame-rate standards "
        f"conversion — convert the source to {field_fps:.0f}p (or {frame_fps:.0f}p) first.")


def _family_note(src_fps: float, out_fps: float):
    """59.94 and 60 are one family (David, 2026-10-08): material at one may go
    to a standard at the other with its frames untouched, playing 0.1% fast or
    slow - invisible on a clip. Returns the log line saying so, or None."""
    if abs(src_fps - out_fps) < 0.01 or abs(src_fps - out_fps) > 0.5:
        return None
    return (f"  Note: {src_fps:.2f}fps material on a {out_fps:.2f}fps standard - plays "
            f"0.1% {'fast' if out_fps > src_fps else 'slow'} (59.94 and 60 are one family)")


def _exact_fps(fps: float):
    """A frame rate as an exact fraction: 30000/1001 and 60000/1001 for 29.97
    and 59.94 (and 24000/1001), so frame arithmetic never drifts."""
    from fractions import Fraction
    for num in (24000, 30000, 60000):
        if abs(fps - num / 1001) < 0.01:
            return Fraction(num, 1001)
    return Fraction(fps).limit_denominator(1001)


def _pick_frames(n: int, src_fps: float, dst_fps: float) -> list:
    """Decision H (David, 2026-10-08): the one frame-selection rule. Output
    frame k shows source frame floor(k x source rate / output rate) - the frame
    on screen at that moment, so frame 0 is always first - and there are
    round(n x output rate / source rate) of them, halves rounded up so the last
    source frame is not dropped. Exact NTSC fractions throughout. Every route
    that converts a progressive rate uses this."""
    import math
    from fractions import Fraction
    if n <= 0:
        return []
    s, d = _exact_fps(src_fps), _exact_fps(dst_fps)
    if s == d:
        return list(range(n))
    count = max(1, math.floor(n * d / s + Fraction(1, 2)))
    return [min(math.floor(k * s / d), n - 1) for k in range(count)]


def _remap_v210(path: str, plane_size: int, index: list):
    """Rewrite a raw v210 file so it holds the frames listed in index, in
    that order (a frame may repeat). Used with _pick_frames."""
    tmp = path + '.remap'
    with open(path, 'rb') as src, open(tmp, 'wb') as out:
        for i in index:
            src.seek(i * plane_size)
            out.write(src.read(plane_size))
    os.replace(tmp, path)


def _retime_tga_folder(folder: str, pattern: str, start: int,
                       src_fps: float, dst_fps: float, log=print) -> int:
    """Decision H for a folder of TGAs written one per source frame: keep the
    frames _pick_frames chooses, in order, named from `pattern` (a path with
    %04d) counting from `start`. A frame shown twice is copied. Returns the
    number of TGAs. The TGA routes used to stop at one TGA per source frame,
    so a 25p clip on a 50p desk played at twice the speed (David, 2026-10-29)."""
    names = sorted(n for n in os.listdir(folder)
                   if n.lower().endswith('.tga') and not n.startswith('.'))
    index = _pick_frames(len(names), src_fps, dst_fps)
    if index == list(range(len(names))):
        return len(names)
    hold = os.path.join(folder, '.retime')
    os.makedirs(hold)
    for n in names:
        os.replace(os.path.join(folder, n), os.path.join(hold, n))
    last = {i: k for k, i in enumerate(index)}
    for k, i in enumerate(index):
        src, dst = os.path.join(hold, names[i]), pattern % (start + k)
        if last[i] == k:
            os.replace(src, dst)
        else:
            shutil.copyfile(src, dst)
    shutil.rmtree(hold)
    log(f"  Frames picked by time: {len(names)} @ {src_fps:g} → "
        f"{len(index)} @ {dst_fps:g}fps, duration kept")
    return len(index)


def _interlaced_rate_note(name: str, source_fps: float, video_standard: str):
    """An interlaced source on an interlaced standard, as convert_clip decides
    it: the same rate goes through, 59.94 and 60 are one family (returns the
    note to log), and any other rate is refused."""
    target_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
    if abs(source_fps - target_fps) < 0.01:
        return None
    note = _family_note(source_fps, target_fps)
    if note:
        return note
    raise ValueError(
        f"{name}: source is interlaced at {source_fps:.2f}fps and "
        f"{video_standard} runs at {target_fps:.2f}fps. MacHuna does not convert "
        f"one interlaced rate to another - convert the source to the target rate first.")


def _i_to_p_plan(source_fps: float, video_standard: str, parity: str = None):
    """The deinterlace an interlaced source needs for a progressive standard:
    (yadif filter, the rate it produces, the target rate). The rate change
    that may still be needed is the caller's - by _pick_frames where the
    frames pass through Python, or ffmpeg's fps filter in _i_to_p_filter."""
    target_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
    p = f':parity={parity}' if parity else ''
    TOL = 0.5   # 59.94 and 60 are broadcast-equivalent; same tolerance as _p_to_i_field_map
    if target_fps > source_fps + TOL:
        # Target above the source frame rate: bob, so each field becomes a frame.
        return f'yadif=mode=send_field{p}', source_fps * 2, target_fps
    # Target at or below the source frame rate: one frame out per frame in,
    # discarding the second field.
    return f'yadif=mode=send_frame{p}', source_fps, target_fps


def _i_to_p_filter(source_fps: float, video_standard: str, parity: str = None) -> str:
    """Decide how an *interlaced* source maps onto a *progressive* standard.

    Returns the ffmpeg filter chain that deinterlaces the source and lands it on the
    target standard's frame rate. Shared by every interlaced→progressive path that
    knows its source frame rate (video clips, SWS→SWS and clip→TGA) so the rate
    decision lives in one place — the mirror of _p_to_i_field_map for the opposite
    direction.

    An interlaced source carries two fields per frame, so bob-deinterlacing (yadif
    send_field) doubles the frame count. That alone is correct only when the target
    progressive rate is exactly double the source frame rate (i50→p50, i5994→p5994).
    Any other pairing needs an explicit fps resample on top, or the output carries
    the wrong number of frames for the rate it claims and plays at the wrong speed:
    i50→p60 would put 50 frames of motion per second into a 60fps standard, and
    i5994→p25 would put 29.97 into 25.

    parity ('tff'/'bff') is for callers whose ffmpeg input is a concat of still
    frames, which carries no field-order metadata for yadif to read. Callers with a
    real video input leave it unset so yadif uses the stream's own flags.
    """
    vf, produced_fps, target_fps = _i_to_p_plan(source_fps, video_standard, parity)
    if abs(produced_fps - target_fps) > 0.5:
        # Deinterlacing alone has landed on the wrong rate — resample to the target
        # so the clip keeps real time (i50→p60, i5994→p50, i5994→p25).
        # round=up picks the frame on screen at each output moment, as
        # _pick_frames does; ffmpeg's default (nearest) does not at 59.94 <-> 50
        # (tested 2026-10-08). It can add one frame at the very end. Only the
        # TGA-sequence routes, which ffmpeg writes directly, rely on this.
        vf += f',fps={_fps_expr(target_fps)}:round=up'
    return vf


FAT32_LIMIT = 4 * 1024 * 1024 * 1024  # 4 GB
SWS_SPLIT_CHUNK = 2 * 1024 * 1024 * 1024  # each part of a split SWS (K-Watch's size)

_current_ffmpeg_proc = None
_ffmpeg_proc_lock = __import__('threading').Lock()


# ─────────────────────────────────────────────────────────────
#  Header builder
# ─────────────────────────────────────────────────────────────

# ── SWS audio layout (settled 2026-10-09) ────────────────────────────────────
#
# What K-Watch writes, and a live Kahuna plays: 48 kHz, 32 bytes a sample in
# eight 4-byte slots. Each slot is [lead][16-bit sample, big-endian][0x00];
# programme left in slot 1, right in slot 2, slots 3-8 silent. The lead byte in
# K-Watch's files is packing debris (a neighbour's low byte) and carries
# nothing; MacHuna writes 0. Proved against three K-Watch conversions made on
# 2026-10-09 (KNOCKOUT and two tone probes, all played correctly on a Kahuna):
# the sample bytes match the sources exactly.
#
# Until v1.12.4 MacHuna wrote 16 channels of 16-bit LITTLE-endian with left
# on channel 1 and right on 3 - an earlier hex analysis read K-Watch's file one
# byte out of step, where the big-endian samples look like little-endian ones
# on those channels. A Kahuna then heard roughly the top 8 bits of each
# sample, and only the first 5,760 samples (see 0x1C0 in build_sws_header).
SWS_AUDIO_BYTES_PER_SAMPLE = 32
_SWS_LEGACY_SAMPLE_FIELD   = 0x1680     # what MacHuna wrote at 0x1C0-0x1C3 before


def _sws_audio_pack(left16, right16) -> bytes:
    """Left and right 16-bit samples as SWS audio bytes, the K-Watch layout."""
    left = np.asarray(left16, np.int64) & 0xFFFF
    right = np.asarray(right16, np.int64) & 0xFFFF
    out = np.zeros((len(left), SWS_AUDIO_BYTES_PER_SAMPLE), np.uint8)
    out[:, 1], out[:, 2] = left >> 8, left & 0xFF
    out[:, 5], out[:, 6] = right >> 8, right & 0xFF
    return out.tobytes()


def _sws_audio_is_legacy(block, header: bytes) -> bool:
    """True for audio written by MacHuna before v1.12.4. Those files say
    0x1680 at 0x1C0 (MacHuna's old constant) and, in their little-endian
    16-channel layout, bytes 2-3 and 6-7 of every sample are always zero; in
    the K-Watch layout bytes 2 and 6 carry each sample's low byte."""
    if len(header) < 0x1C4 or struct.unpack_from('>I', header, 0x1C0)[0] != _SWS_LEGACY_SAMPLE_FIELD:
        return False
    if block.size == 0:
        return False
    return not block[:, [2, 3, 6, 7]].any() and bool(block[:, [0, 1, 4, 5]].any())


def _sws_audio_unpack(raw: bytes, header: bytes):
    """SWS audio bytes as (n, 2) int16 left/right, from the K-Watch layout or
    from a file written by an older MacHuna."""
    block = np.frombuffer(raw[:len(raw) // SWS_AUDIO_BYTES_PER_SAMPLE * SWS_AUDIO_BYTES_PER_SAMPLE],
                          np.uint8).reshape(-1, SWS_AUDIO_BYTES_PER_SAMPLE)
    if _sws_audio_is_legacy(block, header):
        a = block.view('<i2').reshape(-1, 16)
        return np.stack([a[:, 0], a[:, 2]], 1).astype(np.int16)
    # The header holds the true count; K-Watch pads the section with silence
    # to a whole 512 bytes (a user's Kahuna Manager SWS, 2026-10-11), and so does MacHuna.
    count = struct.unpack_from('>I', header, 0x1C0)[0] if len(header) >= 0x1C4 else 0
    if 0 < count < len(block):
        block = block[:count]
    b = block.astype(np.int32)
    left = ((b[:, 1] << 8) | b[:, 2]).astype(np.uint16).view(np.int16)
    right = ((b[:, 5] << 8) | b[:, 6]).astype(np.uint16).view(np.int16)
    return np.stack([left, right], 1)


def read_sws_stereo16(sws_path: str):
    """An SWS's programme audio as interleaved little-endian s16 stereo bytes
    at 48 kHz, or None if it has none. For MacHuna 2.x's player bridge, which
    used to read the layout itself (and so assumed the wrong one)."""
    h = SWSHeader(sws_path)
    if not h.has_audio:
        return None
    # A split SWS carries its sound at the end of the stream (v1.13.1).
    f = SplitReader(h.parts) if getattr(h, 'parts', None) else open(sws_path, 'rb')
    try:
        head = f.read(SWS_HEADER_SIZE)
        f.seek(h.audio_offset)
        raw = f.read(max(0, h.total_size - h.audio_offset))
    finally:
        f.close()
    lr = _sws_audio_unpack(raw, head)
    return lr.astype('<i2').tobytes() if lr.size else None


def build_sws_header(source_filename: str,
                     clip_name: str,
                     width: int,
                     height: int,
                     frame_count: int,
                     plane_size: int,
                     video_standard: str = '1080p50',
                     play_rate: float = 1.0,
                     is_still: bool = True,
                     fps: float = 25.0,
                     has_audio: bool = False,
                     has_key: bool = True,
                     auto_play: bool = False,
                     loop_play: bool = False,
                     audio_samples: int = None) -> bytes:
    """Build a 512-byte SWS file header.

    audio_samples: the sound's own length in samples, which an SWS keeps
             whatever the picture's length (Kahuna Manager, 2026-10-11). The
             section is padded to a whole 16 samples, as K-Watch pads it.
             None: frame_count x samples-per-frame, as before.

    has_key: if False (ignore alpha / no key plane written), 0x1A8 and 0x1B4
             are zeroed and audio offset is calculated after fill only,
             matching confirmed K-Watch behaviour.

    auto_play: sets bit 2 (0x04) of the low byte at 0x188 (confirmed by hex analysis).
    loop_play: sets bit 3 (0x08) of the low byte at 0x188 (confirmed by hex analysis).
    """

    std_code = VIDEO_STANDARDS.get(video_standard, 0x4923)
    if auto_play:
        std_code |= 0x04
    if loop_play:
        std_code |= 0x08
    now_str  = datetime.now().strftime('%a %b %d %H:%M:%S %Y').encode('ascii')

    # Audio (settled 2026-10-09 against K-Watch files that play on a live
    # Kahuna): SWS_AUDIO_BYTES_PER_SAMPLE bytes a sample, and the total number
    # of samples at 0x1C0. MacHuna used to write a constant 0x1680 at 0x1C2,
    # copied from a reference whose audio happened to be 5,760 samples long, so
    # a Kahuna played the first eighth of a second of every clip.
    samples_per_frame    = round(48000 / fps)
    if not has_audio:
        audio_samples    = 0
        audio_data_size  = 0
    elif audio_samples is None:
        audio_samples    = samples_per_frame * frame_count
        audio_data_size  = audio_samples * SWS_AUDIO_BYTES_PER_SAMPLE
    else:
        audio_data_size  = _sws_padded_samples(audio_samples) * SWS_AUDIO_BYTES_PER_SAMPLE

    # Audio offset is after fill+key if key present, fill only if not
    # Confirmed by hex analysis of K-Watch no-alpha reference file
    planes_size  = plane_size * frame_count * (2 if has_key else 1)
    audio_offset = SWS_HEADER_SIZE + planes_size
    total_size   = audio_offset + audio_data_size

    hdr = bytearray(SWS_HEADER_SIZE)

    # 0x000  Magic string (16 bytes) — always 'S&W Kahuna Still' even for clips
    hdr[0x00:0x10] = SWS_MAGIC

    # 0x020  Source filename (64 bytes, null-padded)
    src = source_filename.encode('ascii', 'replace')[:63]
    hdr[0x20:0x20 + len(src)] = src

    # 0x0EB  Version string (with leading null byte as seen in originals)
    hdr[0xEB] = 0x00
    ver = SWS_VERSION
    hdr[0xEC:0xEC + len(ver)] = ver

    # 0x0FC  Clip name = source filename stem: what a Kahuna lists. 11 at
    # most, so a null is left at 0x107 before the copyright. K-Watch and
    # Kahuna Manager both write it here, with 0x0FB zero. MacHuna wrote it at
    # 0x0FB until v1.19.0, and the desk listed every name without its first
    # letter (a PC tester's Kahuna, 2026-10-28).
    cname = clip_name.encode('ascii', 'replace')[:11]
    hdr[0xFC:0xFC + len(cname)] = cname

    # 0x108  Copyright string
    hdr[0x108:0x108 + len(SWS_COPYRIGHT)] = SWS_COPYRIGHT

    # 0x148  Creation timestamp (32 bytes)
    ts = now_str[:31]
    hdr[0x148:0x148 + len(ts)] = ts

    # 0x168  Modification timestamp (32 bytes)
    hdr[0x168:0x168 + len(ts)] = ts

    # 0x188  Video standard code (uint32 big-endian)
    struct.pack_into('>I', hdr, 0x188, std_code)

    struct.pack_into('>I', hdr, 0x18C, FORMAT_VARIANTS.get(video_standard, 0x18))

    # 0x190  Width (uint32 BE)
    struct.pack_into('>I', hdr, 0x190, width)

    # 0x194  Height fill (uint32 BE)
    struct.pack_into('>I', hdr, 0x194, height)

    # 0x198  Height key (uint32 BE)
    struct.pack_into('>I', hdr, 0x198, height)

    # 0x19C  Header size (uint32 BE) = 512
    struct.pack_into('>I', hdr, 0x19C, SWS_HEADER_SIZE)

    # 0x1A0  Fill plane size = one frame's worth of v210 data
    struct.pack_into('>I', hdr, 0x1A0, plane_size)

    # 0x1A4  Frame count (uint32 BE)
    struct.pack_into('>I', hdr, 0x1A4, frame_count)

    # 0x1A8  Play count -- frame count if key present, 0 if no key plane
    # Confirmed: K-Watch zeros this field when no key plane is written
    struct.pack_into('>I', hdr, 0x1A8, frame_count if has_key else 0)

    # 0x1B0  Play rate (float32 BE) = 1.0
    struct.pack_into('>f', hdr, 0x1B0, play_rate)

    # 0x1B4  (plane_size * frame_count + header_size) / 32 -- zeroed if no key plane
    # Confirmed: K-Watch zeros this field when no key plane is written
    val_1b4 = (plane_size * frame_count + SWS_HEADER_SIZE) // 32 if has_key else 0
    struct.pack_into('>I', hdr, 0x1B4, val_1b4)

    # 0x1C0  Audio sample count (uint32 BE), 0 if no audio. A Kahuna plays this
    # many samples and no more (K-Watch: 81,600 for 1.7 s; 2026-10-09).
    struct.pack_into('>I', hdr, 0x1C0, audio_samples)

    # 0x1CC  Total file size = header + planes + audio data.
    # The total size as a 32-bit number: over 4 GB it WRAPS, as K-Watch's does
    # (962 unsplit and 966 split, 2026-10-11). It used to be capped at
    # 0xFFFFFFFF, which K-Watch never writes.
    struct.pack_into('>I', hdr, 0x1CC, total_size & 0xFFFFFFFF)

    # 0x1E8  Audio data offset / 32 (0 if no audio)
    struct.pack_into('>I', hdr, 0x1E8, (audio_offset // 32) if has_audio else 0)

    # 0x1EC  Audio format flag: 0x03000000 (0 if no audio)
    struct.pack_into('>I', hdr, 0x1EC, 0x03000000 if has_audio else 0)

    return bytes(hdr)


# ─────────────────────────────────────────────────────────────
#  FFmpeg helpers
# ─────────────────────────────────────────────────────────────

SWS_DESK_NAME_LIMIT = 11      # 0x0FC, what a Kahuna lists as Name
SWS_DESCRIPTION_LIMIT = 32    # 0x020, of which a Kahuna shows 32 (desk, 2026-10-31)
_MEDIA_ENDINGS = ('.mov', '.mp4', '.m4v', '.mxf', '.avi', '.mkv', '.webm', '.mpg', '.mpeg',
                  '.png', '.tga', '.tif', '.tiff', '.jpg', '.jpeg', '.bmp', '.gif', '.dpx',
                  '.exr', '.psd', '.heic', '.sws', '.eif', '.wav')


def _sws_text(text, limit: int) -> str:
    """Printable ASCII ("?" for anything else), trimmed, cut to `limit`."""
    t = ''.join(c if ' ' <= c <= '~' else '?' for c in (text or '')).strip()
    return t[:limit].rstrip()


def _without_ending(name: str) -> str:
    """A file's name without a media ending ("CLIP50P.mov" -> "CLIP50P"):
    a Kahuna shows the Description as text, and the ending says nothing."""
    base = name or ''
    if base.lower().endswith(_MEDIA_ENDINGS):
        base = base[:base.rfind('.')]
    return base


def _sws_desk_description(typed, fallback: str) -> str:
    """What a Kahuna shows as Description (0x020; Swift decision 71): the
    description typed for the row, case and spaces kept, 32 at most; or,
    left empty, the row's own name without its ending. Until 2.9.1 this was
    always the source's file name, ending included, as K-Watch writes it."""
    return (_sws_text(typed, SWS_DESCRIPTION_LIMIT)
            or _sws_text(_without_ending(fallback), SWS_DESCRIPTION_LIMIT))


def _sws_desk_name_from(text: str) -> str:
    """A Name (11) taken from a longer description: its first 11
    characters, ending at a whole word when a space falls far enough in
    ("Home team line-up" -> "Home team", not "Home team l"); otherwise
    simply cut. MacHuna-Swift's `Item.deskName(from:)` is the same rule."""
    t = (text or '').strip()
    if len(t) <= SWS_DESK_NAME_LIMIT:
        return t
    cut = t[:SWS_DESK_NAME_LIMIT]
    if t[SWS_DESK_NAME_LIMIT] == ' ':
        return cut.rstrip()
    i = cut.rfind(' ')
    return cut[:i].rstrip() if i >= 4 else cut


def sws_desk_fields(path) -> tuple:
    """An SWS's own (Name, Description): 0x0FC and 0x020, the Description
    without a media ending. Split files are read as one. ('', '') if the
    file cannot be read."""
    try:
        with open_sws(path) as f:
            raw = f.read(0x108)
    except Exception:
        return '', ''
    field = lambda a, b: raw[a:b].split(b'\0')[0].decode('ascii', 'replace').strip()
    # MacHuna wrote the name at 0x0FB until v1.19.0 (0x0FB is zero in K-Watch's
    # files and in later MacHuna's), so an old one's is read from there.
    name = field(0xFB, 0x107) if len(raw) > 0xFB and raw[0xFB] else field(0xFC, 0x108)
    return name, _without_ending(field(0x20, 0xEB))


def _sws_names(description, desk_description, own_description: str, own_name: str = '') -> tuple:
    """(Name, Description) for an SWS route (Swift decision 71). Each is
    typed or the row's own, and neither follows the other (David's test,
    2026-11-01: Source name, then Desk name, then Description). The row's own
    Name is an SWS source's listed name, or else taken from the row's own
    description."""
    desc = _sws_desk_description(desk_description, own_description)
    own = own_name or _sws_desk_name_from(_sws_desk_description(None, own_description))
    return _sws_clip_name(description, own), desc


def _sws_clip_name(description, fallback: str) -> str:
    """The name a Kahuna lists for an SWS (0x0FC; `build_sws_header` cuts it
    to 11): the description typed for the row, case and spaces kept, as
    K-Watch and Kahuna Manager write it; or, left empty, the row's own name
    (release 2, item 10, David 2026-10-29)."""
    return (description or '').strip() or fallback


def _get_ffmpeg_path(binary: str = 'ffmpeg') -> str:
    """Return the path to ffmpeg/ffprobe.
    
    When running as a PyInstaller .app bundle, look inside the bundle first.
    Falls back to the system PATH (Homebrew etc.) when running as a script.
    """
    if getattr(sys, 'frozen', False):
        # PyInstaller extracts binaries to sys._MEIPASS at runtime. On Windows
        # the file is ffmpeg.exe (for a PC fork; a Mac is unchanged).
        names = [binary + '.exe', binary] if sys.platform.startswith('win') else [binary]
        for name in names:
            bundled = os.path.join(sys._MEIPASS, name)
            if os.path.exists(bundled):
                return bundled
    return binary


class ConversionStopped(RuntimeError):
    """Stop was asked for (`request_stop`): the step in hand is incomplete, so
    the route must stop there rather than use it. Raised by `_run_ffmpeg` and
    by the long processing loops; nothing else raises it."""


# Stop, for the whole engine (MacHuna 2.6.0). Until then Stop only killed the
# ffmpeg that happened to be running, and the routes went on with its cut-short
# output, or with a long processing step of their own: a clip to SWS ran on and
# wrote its file (David pressed Stop and "nothing happened").
_stop_requested = __import__('threading').Event()


def request_stop():
    """Stop the conversion in progress: kill its ffmpeg, start no more, and
    make the long processing loops stop. Until clear_stop()."""
    _stop_requested.set()
    _kill_current_ffmpeg()


def clear_stop():
    _stop_requested.clear()


def _check_stop():
    if _stop_requested.is_set():
        raise ConversionStopped("Stopped.")


def _run_ffmpeg(cmd, capture_output=True, check=False):
    import subprocess as _sp
    global _current_ffmpeg_proc
    # stdin=DEVNULL on every child process (2026-10-15): ffmpeg reads its
    # input for keys ('q' stops it and still reports success), and an
    # inherited input is the bridge's request pipe. On a Mac it ate requests'
    # bytes and a 'q' cut a job short; on Windows ffmpeg hung after finishing.
    _check_stop()       # no new ffmpeg once Stop has been asked for
    with _ffmpeg_proc_lock:
        proc = _sp.Popen(cmd, stdout=_sp.PIPE, stderr=_sp.PIPE, stdin=_sp.DEVNULL)
        _current_ffmpeg_proc = proc
    stdout, stderr = proc.communicate()
    with _ffmpeg_proc_lock:
        _current_ffmpeg_proc = None
    if getattr(proc, '_machuna_stopped', False):
        # Killed by Stop: the step's output is cut short, so the route must
        # not go on and use it as if it were whole (MacHuna 2.6.0).
        raise ConversionStopped("Stopped.")
    result = _sp.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    if check and proc.returncode != 0:
        raise _sp.CalledProcessError(proc.returncode, cmd, stdout, stderr)
    return result

def _kill_current_ffmpeg():
    global _current_ffmpeg_proc
    with _ffmpeg_proc_lock:
        proc = _current_ffmpeg_proc
        if proc is not None:
            proc._machuna_stopped = True    # _run_ffmpeg then raises ConversionStopped
    if proc is not None:
        try: proc.kill()
        except Exception: pass

def check_ffmpeg():
    """Raise if ffmpeg is not found."""
    try:
        subprocess.run([_get_ffmpeg_path('ffmpeg'), '-version'], capture_output=True, check=True, stdin=subprocess.DEVNULL)
    except (FileNotFoundError, subprocess.CalledProcessError):
        # The apps carry their own FFmpeg, so a user only gets here if that
        # copy is missing; the Homebrew hint is for running from source.
        if getattr(sys, 'frozen', False):
            raise RuntimeError(
                "MacHuna's own copy of FFmpeg is missing or damaged. "
                "Reinstall MacHuna from dnsvision.tv/machuna.")
        raise RuntimeError(
            "ffmpeg not found. Install with: brew install ffmpeg\n"
            "Or download from https://ffmpeg.org/download.html"
        )


def get_video_info(input_path: str) -> dict:
    """Return dict with width, height, fps, frame_count, has_alpha."""
    if input_path.lower().endswith('.tga'):
        # A TGA has no signature, so ffprobe guesses its format from the
        # contents - and a frame filled with the byte 9 reads as CD+G karaoke
        # graphics, 300x216 (found 2026-10-08). PIL reads TGA headers directly.
        with Image.open(input_path) as img:
            alpha = img.mode in ('RGBA', 'LA') or 'transparency' in img.info
            return {'width': img.width, 'height': img.height, 'fps': 25.0,
                    'frame_count': 1, 'has_alpha': alpha, 'has_audio': False,
                    'is_interlaced': False, 'color_space': 'unknown'}
    cmd = [
        _get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
        '-show_streams', '-show_format', input_path
    ]
    # UTF-8 named, never the locale's: ffprobe writes UTF-8, and a Windows
    # code page cannot read a clip named in Cyrillic (found 2026-10-15).
    result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', check=True, stdin=subprocess.DEVNULL)
    import json
    data = json.loads(result.stdout)

    info = {'width': 0, 'height': 0, 'fps': 25.0, 'frame_count': 1, 'has_alpha': False, 'has_audio': False, 'is_interlaced': False}

    for stream in data.get('streams', []):
        if stream.get('codec_type') == 'video':
            info['width'] = stream.get('width', 0)
            info['height'] = stream.get('height', 0)
            # Sample aspect: a pixel's width over its height (1440x1080 HDV
            # and 720x576 widescreen are 16:9 on screen with SAR 4:3 and
            # 64:45). Decides where a picture sits in the frame (`_fit_on_frame`).
            try:
                sn, sd = (stream.get('sample_aspect_ratio') or '1:1').split(':')
                info['sar'] = float(sn) / float(sd) if float(sn) > 0 and float(sd) > 0 else 1.0
            except (ValueError, ZeroDivisionError):
                info['sar'] = 1.0

            # Frame rate
            fps_str = stream.get('r_frame_rate', '25/1')
            try:
                num, den = fps_str.split('/')
                info['fps'] = float(num) / float(den)
            except Exception:
                info['fps'] = 25.0

            # Frame count
            nb = stream.get('nb_frames')
            if nb:
                info['frame_count'] = int(nb)
            else:
                dur = float(data.get('format', {}).get('duration', 0))
                info['frame_count'] = max(1, int(dur * info['fps']))

            # Alpha detection
            pix_fmt = stream.get('pix_fmt', '')
            info['has_alpha'] = 'a' in pix_fmt or pix_fmt in (
                'rgba', 'bgra', 'yuva420p', 'yuva422p', 'yuva444p'
            )
            if input_path.lower().endswith('.png'):
                # 'a' in pix_fmt calls "gray" and "pal8" keyed, so a plain
                # greyscale or palette PNG was given a key, and a key could not
                # be extracted from it (2026-10-28). The PNG's own header says:
                # an alpha channel, or a palette or grey with transparency (tRNS).
                with Image.open(input_path) as img:
                    info['has_alpha'] = bool(img.has_transparency_data)

            # Colour matrix label, as written in the file ('unknown' if none)
            info['color_space'] = stream.get('color_space') or 'unknown'
            # and its transfer (SDR, HLG or PQ), for the HDR refusals
            info['color_transfer'] = stream.get('color_transfer') or 'unknown'
            info['color_primaries'] = stream.get('color_primaries') or 'unknown'

            # Interlace detection
            field_order = stream.get('field_order', 'progressive')
            info['is_interlaced'] = field_order not in ('progressive', 'unknown', '')
            # Field-coded (PAFF) H.264 can report r_frame_rate at the FIELD rate
            # (50/1 for 25i) with an average of 25/1. For interlaced material a
            # rate exactly twice the average is the field rate; use the frame
            # rate, or v1.12.1's interlaced-rate refusal would reject it
            # (second review, 2026-10-08).
            if info['is_interlaced']:
                try:
                    an, ad = stream.get('avg_frame_rate', '0/0').split('/')
                    avg = float(an) / float(ad) if float(ad) else 0.0
                    if avg and abs(info['fps'] - 2 * avg) < 0.01 * avg:
                        info['fps'] = avg
                        if not nb:
                            info['frame_count'] = max(1, int(dur * avg))
                except Exception:
                    pass
            # A TGA's alpha is read from its pixel format (bgra vs bgr24), not
            # assumed: assuming it made 24-bit TGA sequences fail to convert to
            # SWS (Fable black-box pass, 2026-10-08).

        elif stream.get('codec_type') == 'audio':
            if not info['has_audio']:
                # First audio stream: the one the pan filters below read.
                info['audio_channels'] = int(stream.get('channels') or 0)
            info.setdefault('audio_streams', []).append(int(stream.get('channels') or 0))
            info['has_audio'] = True

    return info


def _fit_on_frame(w: int, h: int, sar: float = 1.0, whole: bool = False):
    """Where a picture sits in a 1920x1080 frame (decision 68.2, a PC tester's
    report, 2026-10-28). Until v1.20.0 every desk format stretched every
    picture to fill the frame: a 608x32 strip, a 200x200 logo, 4:3 video.

    None when the picture is 16:9 on screen (sample aspect included, so 1440x1080
    HDV and 720x576 widescreen still fill): the caller scales to 1920x1080
    exactly as it always has, so those outputs are unchanged.

    Otherwise (sw, sh, x, y): scale to sw x sh square pixels and place it at
    (x, y). A still or sequence (whole=True) keeps its own size when it fits,
    as Kahuna Manager places a graphic, and is shrunk to fit when it does not;
    a clip is fitted (bars). Centred on even rows and columns, so an
    interlaced picture keeps its field order. A picture kept at its own size
    is not resized at all, not even by a pixel.
    """
    sar = sar or 1.0
    dw = w * sar
    if abs(dw / h - 16 / 9) <= 0.01 * 16 / 9:
        return None
    if whole and sar == 1.0 and w <= 1920 and h <= 1080:
        sw, sh = w, h
    else:
        k = min(1920 / dw, 1080 / h) if not whole or dw > 1920 or h > 1080 else 1.0
        sw = min(1920, max(2, int(round(dw * k / 2)) * 2))
        sh = min(1080, max(2, int(round(h * k / 2)) * 2))
    return sw, sh, (1920 - sw) // 4 * 2, (1080 - sh) // 4 * 2


def _fit_filter(fit, interlaced: bool = False, clear: bool = False, bitexact: bool = False) -> str:
    """The ffmpeg filters that put a picture where `_fit_on_frame` says: scaled
    if its size changes (each field on its own when interlaced), then padded
    to 1920x1080 with black. Padding a key with black makes it clear there,
    so a keyed picture is transparent around it; a picture with no key gets
    black around it and no key (David, option a). `clear` pads with
    transparent black, for a picture that carries its key in its own alpha
    (the TGA outputs); `bitexact` keeps those routes' cross-processor scaling."""
    sw, sh, x, y = fit
    parts = [f'scale={sw}:{sh}' + (':interl=1' if interlaced else '')
             + (':flags=bitexact' if bitexact else '') + ',setsar=1']
    if (sw, sh) != (1920, 1080):
        parts.append(f'pad=1920:1080:{x}:{y}:' + ('black@0' if clear else 'black'))
    return ','.join(parts)


def convert_to_v210(input_path: str, output_path: str,
                    extract_alpha: bool = False,
                    width: int = 0, height: int = 0,
                    vf_extra: str = '', interlaced: bool = False,
                    assume_709: bool = False, fit=None, lut=None):
    """Convert input to raw v210 using ffmpeg, then byte-swap to big-endian.

    lut: (cube, levels) from `_lut_for`, or None. With one, the fill is
    decoded at 16-bit 4:4:4 through the same filters, the LUT applied to each
    pixel's own colour, and only then reduced to 4:2:2 (`_fill_through_lut`):
    applied after 4:2:2, a broadcaster's textured card came out 4.5% of
    pixels more than 2 codes from their own HDR version (2026-11-14). The key
    never goes through it. Without one, nothing here changes.

    ffmpeg outputs v210 as little-endian 32-bit words.
    Kahuna expects big-endian 32-bit words.
    We swap each 4-byte word after conversion.
    vf_extra: additional ffmpeg video filter appended to the chain (e.g. tinterlace=...)
    """
    vf_key = 'alphaextract,format=gray'

    ffmpeg = _get_ffmpeg_path('ffmpeg')
    cmd_fill = [ffmpeg, '-y', '-i', input_path]
    # An untagged HD source is labelled BT.709 first, so it is not converted as
    # if it were SD colour (fill only: a key carries no colour).
    vf_parts = [_UNTAGGED_HD_AS_709] if assume_709 else []
    # interlaced: scale each field on its own, or resizing blends the two
    # moments in time together (2026-10-08).
    # fit (decision 68.2): a picture that is not 16:9 is placed in the frame by
    # `_fit_on_frame` instead of being stretched to width x height. The same
    # filters go on the key below, so picture and key move together.
    scale = _fit_filter(fit, interlaced) if fit else \
        f'scale={width}:{height}' + (':interl=1' if interlaced else '')
    sized = bool(fit) or bool(width and height)
    if sized:
        vf_parts.append(scale)
    if vf_extra:
        vf_parts.append(vf_extra)
    if vf_parts:
        cmd_fill += ['-vf', ','.join(vf_parts)]
    if lut:
        out_w, out_h = (width, height) if sized else \
            (get_video_info(input_path)['width'], get_video_info(input_path)['height'])
        _fill_through_lut(cmd_fill + ['-colorspace', 'bt709', '-color_range', 'tv'],
                          output_path, out_w, out_h, *lut)
    else:
        cmd_fill += ['-colorspace', 'bt709', '-color_range', 'tv', '-f', 'rawvideo', '-vcodec', 'v210', output_path]
        _run_ffmpeg(cmd_fill, check=True)
    _byteswap_v210(output_path)

    if extract_alpha:
        alpha_path = output_path + '.alpha.raw'
        # Extract alpha, convert to clean limited-range luma (64=black, 940=white)
        # vf_extra (e.g. tinterlace) must be appended so key frame count matches fill.
        vf_key = 'alphaextract,format=yuv420p,colorspace=bt709,scale=out_range=tv'
        # Scale the key exactly as the fill. Without this a keyed source that was
        # not already the output size gave a source-sized key under a scaled
        # fill, and EIF output crashed reading past its end (found 2026-10-08).
        if sized:
            vf_key += f',{scale}'
        if vf_extra:
            vf_key += f',{vf_extra}'
        cmd_key = [ffmpeg, '-y', '-i', input_path,
                   '-vf', vf_key,
                   '-f', 'rawvideo', '-vcodec', 'v210', alpha_path]
        result = _run_ffmpeg(cmd_key)
        if result.returncode != 0 or not os.path.exists(alpha_path) or os.path.getsize(alpha_path) == 0:
            # Simpler fallback
            vf_key_fallback = 'alphaextract'
            if sized:
                # The first chain fails on a source with no colour label, landing
                # here. Unscaled, ffmpeg's own conversion to v210 puts the key in
                # legal range; an explicit resize skips that, and a hard edge
                # overshot to 4-1016. State the range conversion (Fable, 2026-10-08).
                # 16-bit grey, not 8: through 8-bit, partial transparency came
                # out up to 5 levels off the source alpha (found by the
                # regression run on David's real material, 2026-10-08).
                # Legal range is then held by _clamp_v210_key below, so a hard
                # edge cannot overshoot as the Fable pass found.
                vf_key_fallback += f',{scale},format=gray16le,scale=out_range=tv'
            if vf_extra:
                vf_key_fallback += f',{vf_extra}'
            cmd_key = [ffmpeg, '-y', '-i', input_path,
                       '-vf', vf_key_fallback,
                       '-f', 'rawvideo', '-vcodec', 'v210', alpha_path]
            _run_ffmpeg(cmd_key, check=True)
            if sized:
                _clamp_v210_key(alpha_path)
        _byteswap_v210(alpha_path)
        return alpha_path
    return None


def _clamp_v210_key(path: str, lo: int = 64, hi: int = 940):
    """Hold every 10-bit sample of a little-endian v210 KEY plane in legal
    range, in place and in blocks. A key's chroma is neutral (512), so only
    the key level itself can move. Done here rather than with an ffmpeg
    filter: `limiter` in the 16-bit key chain turned clear areas opaque
    (measured 2026-10-08)."""
    import numpy as np
    if os.path.getsize(path) < 4:
        return
    data = np.memmap(path, dtype='<u4', mode='r+')
    step = 16 * 1024 * 1024
    for i in range(0, len(data), step):
        w = data[i:i + step]
        out = w & np.uint32(0xC0000000)
        for shift in (0, 10, 20):
            v = (w >> np.uint32(shift)) & np.uint32(0x3FF)
            out |= np.clip(v, lo, hi).astype(np.uint32) << np.uint32(shift)
        data[i:i + step] = out
    data.flush()
    del data


def _byteswap_v210(path: str):
    """Swap bytes within each 32-bit word in a raw v210 file (LE -> BE)."""
    import numpy as np
    # In place and in 64 MB blocks, so memory does not grow with the clip
    # (third review, 2026-10-08: a 1 GB plane took 1.2 GB more RAM).
    if os.path.getsize(path) < 4:
        return
    data = np.memmap(path, dtype='<u4', mode='r+')
    step = 16 * 1024 * 1024
    for i in range(0, len(data), step):
        _check_stop()
        data[i:i + step] = data[i:i + step].byteswap()
    data.flush()
    del data


# ── Clear frames (David, 2026-10-12; MacHuna 2.x decision 54) ──────────────
# Creative sometimes supply wipes that start on the first frame of vision and
# end frozen on the last, so a desk shows the graphic while the clip is cued
# and holds it after it ends. One frame added at the start, the end or both,
# black with the key fully OFF, lets the desk sit invisibly on it. A keyless
# output has no key to turn off, so there the frame is simply black. A frame at
# the start delays the sound by one frame of silence, so it stays in sync.

CLEAR_FRAME_CHOICES = ('start', 'end', 'both')


def _clear_counts(clear) -> tuple:
    """(frames at the start, frames at the end) for a clear_frames choice:
    None or '' for none, else 'start', 'end' or 'both'."""
    if not clear:
        return 0, 0
    if clear not in CLEAR_FRAME_CHOICES:
        raise ValueError(f"clear_frames must be one of {CLEAR_FRAME_CHOICES}, not {clear!r}")
    return int(clear in ('start', 'both')), int(clear in ('end', 'both'))


def _clear_v210_frame(width: int, height: int) -> bytes:
    """One big-endian v210 frame of black (Y 64, Cb/Cr 512): black fill, and
    equally a key fully off. The same bytes ffmpeg writes for black."""
    words = _v210_plane_size(width, height) // 4
    group = [512 | 64 << 10 | 512 << 20, 64 | 512 << 10 | 64 << 20,
             512 | 64 << 10 | 512 << 20, 64 | 512 << 10 | 64 << 20]
    return np.tile(np.array(group, '<u4'), words // 4).astype('>u4').tobytes()


def _pad_file(path: str, start_bytes: bytes, end_bytes: bytes):
    """Put bytes in front of and after a file's contents, streaming, so a clip
    of any size costs no more memory than one frame."""
    if start_bytes:
        tmp = path + '.pad'
        with open(tmp, 'wb') as out, open(path, 'rb') as src:
            out.write(start_bytes)
            shutil.copyfileobj(src, out, 16 * 1024 * 1024)
        os.replace(tmp, path)
    if end_bytes:
        with open(path, 'ab') as out:
            out.write(end_bytes)


def _add_clear_planes(fill_raw: str, key_raw, width: int, height: int, clear, log=print) -> int:
    """Add clear frames to raw BE v210 fill (and key) planes; returns how many.
    The fill gets black and the key gets key-off - the same bytes. With no key
    plane the added frame is black, which is all a keyless clip can be."""
    start, end = _clear_counts(clear)
    if not (start or end):
        return 0
    frame = _clear_v210_frame(width, height)
    for raw in (fill_raw, key_raw):
        if raw:
            _pad_file(raw, frame * start, frame * end)
    where = {(1, 0): 'at the start', (0, 1): 'at the end', (1, 1): 'at the start and end'}[(start, end)]
    log(f"  Added a {'clear' if key_raw else 'black'} frame {where}")
    return start + end


def _clear_eif_frame(keyed: bool) -> bytes:
    """One EIF frame of black with the key off (64), or, for a keyless source,
    black with the key full on (940): a black frame, which is all a keyless
    clip can be. The three 360-row units, little-endian words K<<20|Y<<10|C."""
    word = (64 if keyed else 940) << 20 | 64 << 10 | 512
    return np.full(3 * _EIF_UNIT_BYTES // 4, word, '<u4').tobytes()


def _delay_sound(stereo, fps: float, clear):
    """The sound with one frame of silence in front of it when a clear frame
    goes at the start, so it stays in sync with the picture."""
    start, _ = _clear_counts(clear)
    if not start or stereo is None or len(stereo) == 0:
        return stereo
    silence = np.zeros((_samples_per_frame(fps) * start, 2), dtype=np.asarray(stereo).dtype)
    return np.concatenate([silence, np.asarray(stereo)])


def write_sws(dest_path: str,
              fill_raw: str,
              key_raw: Optional[str],
              header: bytes,
              split_fat32: bool = True,
              frame_count: int = 1,
              audio_raw: Optional[str] = None,
              log=print):
    """Write the final .SWS file (or split folder if > 4GB).
    
    Structure (confirmed from PC binary analysis):
      header
      fill_frame1, fill_frame2, ..., fill_frameN
      key_frame1,  key_frame2,  ..., key_frameN
      audio_data  (if present)
    """

    fill_size  = os.path.getsize(fill_raw)
    key_size   = os.path.getsize(key_raw) if key_raw else 0
    audio_size = os.path.getsize(audio_raw) if audio_raw else 0
    total      = SWS_HEADER_SIZE + fill_size + key_size + audio_size

    try:
        if split_fat32 and total > FAT32_LIMIT:
            # A split SWS keeps its sound (K-Watch's 961, 2026-10-11): it is the
            # same stream, sound last, cut into parts. Decision F left it out while
            # that layout was unknown.
            _write_sws_split(dest_path, fill_raw, key_raw, header, frame_count, log=log,
                             audio_raw=audio_raw)
        else:
            with open(dest_path, 'wb') as out:
                out.write(header)
                _copy_file(fill_raw, out)
                if key_raw:
                    _copy_file(key_raw, out)
                if audio_raw:
                    _copy_file(audio_raw, out)
            log(f"  Written: {dest_path}  ({total:,} bytes)")
    except ConversionStopped:
        # Never leave a cut-short clip under a real name. The name was checked
        # free before the batch, so what is removed is this write alone.
        if os.path.isdir(dest_path):
            shutil.rmtree(dest_path, ignore_errors=True)
        elif os.path.exists(dest_path):
            os.remove(dest_path)
        raise


def _copy_file(src: str, dest_fh):
    with open(src, 'rb') as f:
        while chunk := f.read(1024 * 1024):
            _check_stop()
            dest_fh.write(chunk)


def _write_sws_split(dest_folder: str, fill_raw: str, key_raw: Optional[str],
                     header: bytes, frame_count: int = 1, log=print,
                     audio_raw: Optional[str] = None):
    """Split large SWS into 2GB FAT32-safe chunks inside a named folder.

    Chunk format (confirmed by hex analysis of K-Watch reference split files):
      - Folder named <clip_number>.SWS
      - Chunk filenames: 01_OF_03._XX, 02_OF_03._XX, 03_OF_03._XX ...
      - Chunk 1: patched 512-byte header + video data, exactly 2GB
      - Chunks 2..N-1: raw video data only, exactly 2GB each
      - Final chunk: raw video data only, remainder (any size)

    The parts are the ordinary SWS stream cut into 2 GB pieces:
      header | all fill frames | all key frames | sound
    and the header is unchanged: 0x1CC is the whole stream's size, wrapped at
    4 GB, as in an unsplit file. Measured against
    K-Watch's own split of a keyed clip with sound (961, 2026-10-11): the sound
    sits at the end, so in the last part, with 0x1C0/0x1E8/0x1EC as usual.

    0x1A8 and 0x1B4 are NOT blanked. Until v1.13.1 they were, because the
    reference splits had them blank - but those clips had no key, which is the
    only reason K-Watch blanks them. Every keyed split MacHuna wrote said it had
    no key.
    """
    CHUNK_SIZE = SWS_SPLIT_CHUNK         # exactly 2GB per chunk

    os.makedirs(dest_folder, exist_ok=True)

    # Calculate total data size so we know the final chunk size in advance.
    fill_size  = os.path.getsize(fill_raw)
    key_size   = os.path.getsize(key_raw) if key_raw else 0
    audio_size = os.path.getsize(audio_raw) if audio_raw else 0
    total_data = SWS_HEADER_SIZE + fill_size + key_size + audio_size

    # Number of chunks
    n_chunks = (total_data + CHUNK_SIZE - 1) // CHUNK_SIZE

    # Final chunk size = total minus all full preceding chunks
    full_chunks_size = (n_chunks - 1) * CHUNK_SIZE
    final_chunk_size = total_data - full_chunks_size

    # 0x1CC is the whole stream's size as a 32-bit number, wrapping past
    # 4 GB, split or not - so the split changes nothing in the header. Up to
    # three parts that equals the final part's size, which is what MacHuna
    # wrote until K-Watch's 6-part 966 showed the difference (2026-10-11).
    hdr = bytearray(header)
    struct.pack_into('>I', hdr, 0x1CC, total_data & 0xFFFFFFFF)
    hdr = bytes(hdr)

    log(f"  Split: {n_chunks} chunks  ({total_data:,} bytes total, "
        f"final chunk {final_chunk_size:,} bytes)")

    # Stream data source: header, all fill frames, all key frames, the sound.
    # Never held entirely in memory -- written chunk by chunk to disk.
    def data_source():
        yield hdr
        with open(fill_raw, 'rb') as f:
            while block := f.read(1024 * 1024):
                yield block
        for raw in (key_raw, audio_raw):
            if raw:
                with open(raw, 'rb') as f:
                    while block := f.read(1024 * 1024):
                        yield block

    chunk_idx  = 0
    bytes_in_chunk = 0
    out_fh     = None
    buf        = b''

    def open_next_chunk():
        nonlocal chunk_idx, bytes_in_chunk, out_fh
        if out_fh:
            out_fh.close()
        chunk_idx += 1
        name = f"{chunk_idx:02d}_OF_{n_chunks:02d}._XX"
        path = os.path.join(dest_folder, name)
        out_fh = open(path, 'wb')
        bytes_in_chunk = 0
        return path

    current_path = open_next_chunk()

    for block in data_source():
        buf += block
        while buf:
            space = CHUNK_SIZE - bytes_in_chunk
            to_write = buf[:space]
            out_fh.write(to_write)
            bytes_in_chunk += len(to_write)
            buf = buf[len(to_write):]

            if bytes_in_chunk == CHUNK_SIZE and chunk_idx < n_chunks:
                log(f"  Written chunk {chunk_idx:02d}: {current_path}  ({bytes_in_chunk:,} bytes)")
                current_path = open_next_chunk()

    if out_fh:
        out_fh.close()
        log(f"  Written chunk {chunk_idx:02d}: {current_path}  ({bytes_in_chunk:,} bytes)")


# ─────────────────────────────────────────────────────────────
#  High-level converters
# ─────────────────────────────────────────────────────────────

def convert_still(input_path: str, file_number: int, dest_dir: str,
                  video_standard: str = '1080i50',
                  split_fat32: bool = True,
                  delete_source: bool = False,
                  log=print,
                  ignore_alpha: bool = False,
                  auto_play: bool = False,
                  loop_play: bool = False,
                  description: str = None,
                  desk_description: str = None,
                  lut: dict = None):
    """Convert a single TGA/PNG/BMP/JPG still to .SWS. description: the name a
    Kahuna lists (`_sws_clip_name`); empty, the file's name. desk_description:
    what a Kahuna shows as Description (0x020; `_sws_names`)."""

    log(f"Converting still: {os.path.basename(input_path)}")
    lutc = _lut_for(lut, log)     # decision 78: the fill only
    info = get_video_info(input_path)
    w, h = info['width'], info['height']
    _interlaced_standards = {'1080i50', '1080i5994', '1080i60'}
    if video_standard in _interlaced_standards:
        log(f"  Note: still image stored as progressive data in an interlaced ({video_standard}) wrapper — normal for graphics.")

    with _work_folder() as tmp:
        fill_raw = os.path.join(tmp, 'fill.v210')
        key_raw  = None

        has_alpha = info['has_alpha'] and not ignore_alpha
        log(f"  Size: {w}x{h}, has_alpha={info['has_alpha']}{' (ignored)' if ignore_alpha and info['has_alpha'] else ''}")
        rescale = (w, h) != (1920, 1080)            # decision G
        # Decision 68.2: a still that is not 16:9 is centred at its own size.
        fit = _fit_on_frame(w, h, info.get('sar', 1.0), whole=True) if rescale else None
        if fit:
            log(f"  {w}×{h} is not 16:9: placed at {fit[0]}×{fit[1]}, centred in 1920×1080")
        # A grey or palette PNG is read as its TGA twin would be
        # (`_open_frame`): in 2.7.0 grey and palette stills failed to convert,
        # and a grey-with-alpha still's key edges sat a pixel out (2026-10-28).
        read_path = input_path
        if input_path.lower().endswith('.png'):
            plain = os.path.join(tmp, 'still.png')
            if _png_frame_for_ffmpeg(input_path, plain):
                read_path = plain
        key_raw = convert_to_v210(read_path, fill_raw, extract_alpha=has_alpha, fit=fit,
                                  width=1920 if rescale else 0, height=1080 if rescale else 0,
                                  lut=lutc)
        if rescale:
            log(f"  Scaling {w}×{h} → 1920×1080")
            w, h = 1920, 1080
        if ignore_alpha:
            # No key plane written at all -- matches K-Watch behaviour
            actual_key = None
        elif key_raw is None:
            # No alpha in the source means no key to write. MacHuna used to
            # generate a flat plane here, copying K-Watch. Confirmed on a live
            # Kahuna 2026-09-18: that plane loads as a black key and keys out
            # to nothing - never usable, and it doubled the file size for
            # nothing. A key plane is written
            # only when there is a real key. See DEVELOPMENT_NOTES "White Key".
            actual_key = None
        else:
            actual_key = os.path.join(tmp, 'key.v210')
            os.rename(fill_raw + '.alpha.raw', actual_key)

        plane_size = os.path.getsize(fill_raw)
        # The file's name, as for a clip: "<number>_1_000" until item 10,
        # a name with no source behind it (MacHuna's first version).
        clip_name, desk_desc = _sws_names(description, desk_description, Path(input_path).stem)

        hdr = build_sws_header(
            source_filename=desk_desc,
            clip_name=clip_name,
            width=w, height=h,
            frame_count=1,
            plane_size=plane_size,
            video_standard=video_standard,
            is_still=True,
            has_key=(actual_key is not None),
            auto_play=auto_play,
            loop_play=loop_play,
        )

        dest_path = os.path.join(dest_dir, f"{file_number}.SWS")
        write_sws(dest_path, fill_raw, actual_key, hdr, split_fat32, frame_count=1, log=log)

    if delete_source:
        os.remove(input_path)
        log(f"  Deleted source: {input_path}")

    log(f"  Done → {dest_path}")
    return dest_path


def _is_dual_mono(info: dict) -> bool:
    """A mono first audio track with a second track beside it - common in
    broadcast ProRes: track 1 is left, track 2 is right (decision E)."""
    streams = info.get('audio_streams') or []
    return len(streams) > 1 and streams[0] == 1


def _programme_audio_filter(info: dict, layout: str, left: str, right: str):
    """ffmpeg arguments that take a single-track source's programme left and
    right into `layout` on output channels `left` and `right` (e.g. '16c', 'c0',
    'c2'). Stereo or more: the first two channels. Mono: the one channel to both
    sides (David, 2026-10-08). Dual mono is NOT handled here - see
    _dual_mono_stereo24 - because ffmpeg's merge reorders channels by their
    labels (second review, 2026-10-08). Returns (args, output_label)."""
    streams = info.get('audio_streams') or [info.get('audio_channels') or 2]
    src = "c0" if streams[0] == 1 else "c1"
    graph = f"[0:a:0]pan={layout}|{left}=c0|{right}={src}[aout]"
    return ['-filter_complex', graph, '-map', '[aout]'], '[aout]'


def _track_channel0_24(input_path: str, track: int):
    """The first channel of one audio track, as signed 24-bit values at 48kHz.
    Decoded on its own, so no merge can reorder it."""
    with _work_folder() as tmp:
        raw = os.path.join(tmp, f'track{track}.s32')
        result = _run_ffmpeg([_get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error',
                              '-i', input_path, '-vn', '-map', f'0:a:{track}',
                              '-af', 'pan=mono|c0=c0', '-ar', str(EAF_SAMPLE_RATE),
                              '-c:a', 'pcm_s32le', '-f', 's32le', raw])
        if result.returncode != 0 or not os.path.exists(raw):
            return None
        return np.fromfile(raw, dtype='<i4').astype(np.int64) >> 8


def _dual_mono_stereo24(input_path: str):
    """Dual mono as 24-bit left/right: track 1 left, track 2 right (its first
    channel if it is stereo). Each track is decoded separately and the shorter
    is padded with silence, so neither is cut short or reordered."""
    left, right = _track_channel0_24(input_path, 0), _track_channel0_24(input_path, 1)
    if left is None or right is None:
        return None
    n = max(len(left), len(right))
    out = np.zeros((n, 2), dtype=np.int64)
    out[:len(left), 0] = left
    out[:len(right), 1] = right
    return out


_UNTAGGED_HD_AS_709 = 'setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709'
# The colour conversion to RGB done by an explicit scale filter with bitexact
# set, so it rounds the same on every processor. Without it ffmpeg's scaler
# takes a CPU-specific shortcut on Intel/AMD and a 10-bit 4:2:2 clip's TGA
# differs from the Mac's by up to 3 levels of 255 (the parity kit, 2026-10-17).
# On Apple silicon it changes nothing. It must be inside the filter: the global
# -sws_flags does not reach the scaler ffmpeg inserts for a format change.
_SCALE_BITEXACT = 'scale=flags=bitexact'


def _assume_709(info: dict) -> bool:
    """An HD video clip with no colour label is BT.709 - the industry
    convention. Left unlabelled, ffmpeg took it as SD colour (BT.601) and
    converted it, shifting saturated colours exactly as the K-Frame's own
    import does (Fable black-box pass, 2026-10-08). Untagged SD stays SD, and
    is properly converted when scaled up. Labelled files are taken at their
    label."""
    return (info.get('color_space', 'unknown') in ('unknown', 'unspecified', '')
            and info.get('height', 0) >= 720)


def _assume_709_and_say(info: dict, log=print) -> bool:
    """`_assume_709`, said in the log. K-Watch and the K-Frame import take an
    unlabelled HD clip as SD colour; MacHuna takes it as HD, so the two can
    look different on a desk. David (2026-10-12) kept HD and asked for the log
    to say so, so the difference is never a surprise."""
    assume = _assume_709(info)
    if assume:
        log("  Source has no colour label, treated as HD colour (BT.709)")
    return assume


def _is_hdr_labelled(info: dict) -> bool:
    """A clip labelled BT.2020 colour: HDR (HLG or PQ) material."""
    return info.get('color_space', '') in ('bt2020nc', 'bt2020c')


def _keep_values_and_say(info: dict, log=print) -> bool:
    """For routes whose output holds the clip's own Y'CbCr values and no colour
    label (SWS, EIF): True when the source must be relabelled BT.709 first so
    ffmpeg leaves its values alone. An unlabelled HD clip (`_assume_709`), and,
    since 2026-11-11, a clip labelled BT.2020: asking for a BT.709 output made
    ffmpeg convert an HDR clip's colours, and an HDR desk then read the
    converted values as BT.2020 (a K-Frame user's report). Its values now go
    through exactly as they came in; whites and greys were never affected.
    Not for routes that make RGB (TGA), which must read BT.2020 as BT.2020."""
    if _is_hdr_labelled(info):
        log("  Source is labelled HDR (BT.2020): its colour values are kept exactly as they are")
        return True
    return _assume_709_and_say(info, log)


# ── HDR: a user's own LUT (Swift decision 78, 2026-11-14) ────────────────────
#
# MacHuna ships no LUT. The user adds the .cube their broadcaster uses; it is
# applied to the FILL only (ITU-R BT.2408: an SDR key is used directly). The
# maths was settled on a broadcaster's real SDR clip, its HLG version made by
# their own chain, and the BBC LUT that chain uses: the clip's Y'CbCr as
# R'G'B', the LUT read with 0..1 = codes 0..1023 ("full range") in and out,
# reproduced their HLG clip to a quarter of a code on average (the other
# mappings tried were 9-17 codes off). "Video range" (0..1 = 64..940) is the
# other choice, for LUTs made that way.

_CICP_MATRIX = {1: 'bt709', 9: 'bt2020nc'}
_CICP_TRANSFER = {1: 'bt709', 6: 'bt709', 14: 'bt709', 16: 'smpte2084', 18: 'arib-std-b67'}
_CICP_PRIMARIES = {1: 'bt709', 9: 'bt2020'}
_MATRIX_K = {'bt709': (0.2126, 0.0722), 'bt2020nc': (0.2627, 0.0593)}
_TRANSFER_WORD = {'bt709': 'SDR', 'arib-std-b67': 'HLG', 'smpte2084': 'PQ'}


def read_cube(path: str) -> dict:
    """Read and check a 3D .cube LUT, and what its header says about itself.

    Returns size, table (numpy, [b][g][r][rgb]), domain_min/max, title,
    notice (copyright and licence lines, shown to the user), levels ('full',
    'video' or None when the file does not say), does ('SDR → HLG' etc. or
    None), input_matrix / output_matrix ('bt709' or 'bt2020nc'), and
    output_transfer / output_primaries (to label a MOV; None if unknown).
    A file MacHuna cannot use raises ValueError in plain words, before it
    can be used: a LUT applied half-read would be wrong without saying so."""
    import numpy as np
    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        raise ValueError(f"Could not read the LUT file ({e.strerror}).") from None
    # Notepad and other Windows tools save with a byte-order mark (UTF-8, or
    # UTF-16); without this a good LUT so saved was refused as damaged.
    text = raw.decode('utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig',
                      errors='replace')
    size, rows, title, comments = None, [], '', []
    dmin, dmax = [0.0, 0.0, 0.0], [1.0, 1.0, 1.0]
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#'):
            comments.append(line[1:].strip())
            continue
        word = line.split()[0].upper()
        if word == 'LUT_1D_SIZE':
            raise ValueError("This is a 1D LUT, which only changes brightness curves. "
                             "MacHuna needs a 3D LUT (a .cube with a LUT_3D_SIZE line).")
        try:
            if word == 'LUT_3D_SIZE':
                size = int(line.split()[1])
            elif word == 'TITLE':
                title = line[5:].strip().strip('"')
            elif word == 'DOMAIN_MIN':
                dmin = [float(v) for v in line.split()[1:4]]
            elif word == 'DOMAIN_MAX':
                dmax = [float(v) for v in line.split()[1:4]]
            elif word == 'LUT_3D_INPUT_RANGE':
                lo, hi = (float(v) for v in line.split()[1:3])
                dmin, dmax = [lo] * 3, [hi] * 3
            else:
                vals = [float(v) for v in line.split()]
                if len(vals) != 3:
                    raise ValueError
                rows.append(vals)
        except (ValueError, IndexError):
            raise ValueError(f"Line {n} of the LUT file is not something a .cube can hold: "
                             f"\"{line[:40]}\". The file may be damaged.") from None
    if size is None:
        raise ValueError("This file has no LUT_3D_SIZE line, so it is not a 3D LUT MacHuna can use.")
    if not 2 <= size <= 256:
        raise ValueError(f"The LUT says its size is {size}; a 3D LUT is between 2 and 256.")
    if len(rows) != size ** 3:
        raise ValueError(f"A LUT of size {size} holds {size ** 3:,} entries, but this file has "
                         f"{len(rows):,}. It may have been cut short when it was copied.")
    table = np.array(rows, dtype=np.float64).reshape(size, size, size, 3)
    if not np.isfinite(table).all() or any(hi <= lo for lo, hi in zip(dmin, dmax)):
        raise ValueError("The LUT holds values MacHuna cannot use. The file may be damaged.")

    def cicp(which):
        for c in comments:
            mt = re.match(rf'{which}\s+CICP\s*:\s*(\d+)\s+(\d+)\s+(\d+)', c, re.I)
            if mt:
                return tuple(int(v) for v in mt.groups())   # primaries, matrix, transfer
        return None
    cin, cout = cicp('INPUT'), cicp('OUTPUT')
    # What the title says it does: "SDR to HLG", "SDR_TO_HLG", "HLG 203->SDR",
    # "PQ 145 NITS->SDR", "SDR > HLG". A broadcaster's LUTs (standardluts.tv)
    # say it only there, with no CICP lines; a side named HLG or PQ is then
    # BT.2020, as their tables are. CICP lines, where present, win.
    mt = re.search(r'(?<![A-Za-z])(SDR|HLG|PQ)(?:[\s_-]*\d+)?(?:[\s_-]*NITS?)?'
                   r'[\s_-]*(?:>|→|TO(?![A-Za-z]))[\s_-]*(SDR|HLG|PQ)(?![A-Za-z])', title, re.I)
    said_in, said_out = (mt.group(1).upper(), mt.group(2).upper()) if mt else (None, None)
    word_tf = {'SDR': 'bt709', 'HLG': 'arib-std-b67', 'PQ': 'smpte2084'}
    word_matrix = {'SDR': 'bt709', 'HLG': 'bt2020nc', 'PQ': 'bt2020nc'}
    word_primaries = {'SDR': 'bt709', 'HLG': 'bt2020', 'PQ': 'bt2020'}
    in_matrix = (_CICP_MATRIX.get(cin[1], 'bt709') if cin else
                 word_matrix.get(said_in, 'bt709'))
    out_matrix = (_CICP_MATRIX.get(cout[1], in_matrix) if cout else
                  word_matrix.get(said_out, in_matrix))
    in_tf = _CICP_TRANSFER.get(cin[2]) if cin else word_tf.get(said_in)
    out_tf = _CICP_TRANSFER.get(cout[2]) if cout else word_tf.get(said_out)
    out_primaries = _CICP_PRIMARIES.get(cout[0]) if cout else word_primaries.get(said_out)
    does = None
    if in_tf and out_tf and in_tf != out_tf:
        does = f"{_TRANSFER_WORD[in_tf]} → {_TRANSFER_WORD[out_tf]}"
    elif said_in:
        does = f"{said_in} → {said_out}"
    said = ' '.join(comments).lower()
    levels = ('full' if 'full range' in said else
              'video' if any(w in said for w in ('legal range', 'narrow range', 'video range')) else None)
    notice = ' '.join(c.split(':', 1)[1].strip() for c in comments
                      if c.lower().startswith(('copyright', 'licence', 'license')) and ':' in c)
    return {'size': size, 'table': table, 'domain_min': dmin, 'domain_max': dmax,
            'title': title, 'notice': notice, 'levels': levels, 'does': does,
            'input_matrix': in_matrix, 'output_matrix': out_matrix,
            'input_transfer': in_tf, 'output_transfer': out_tf,
            'output_primaries': out_primaries}


# Tetrahedral interpolation's six cases, in the order they are tried (the
# first that holds wins, so ties fall as they always have): which of the
# fractions (fr, fg, fb) is each weight, and the two corners between c000 and
# c111 as (dr, dg, db).
_TET_CASE_W = ((0, 1, 2), (0, 2, 1), (2, 0, 1), (1, 0, 2), (1, 2, 0), (2, 1, 0))
_TET_CASE_P1 = ((1, 0, 0), (1, 0, 0), (0, 0, 1), (0, 1, 0), (0, 1, 0), (0, 0, 1))
_TET_CASE_P2 = ((1, 1, 0), (1, 0, 1), (1, 0, 1), (1, 1, 0), (0, 1, 1), (0, 1, 1))


def _tet_case_of():
    """The case for each answer to (fr >= fg, fg >= fb, fr >= fb), as 4/2/1:
    the six tests are those three and their opposites, so their first match
    is fixed by the three alone."""
    import numpy as np
    out = []
    for code in range(8):
        A, B, C = bool(code & 4), bool(code & 2), bool(code & 1)
        tests = (A and B, C and not B, not C and A, not A and C, B and not C, not B and not A)
        out.append(tests.index(True) if True in tests else 0)
    return np.array(out)


_TET_CASE_OF = _tet_case_of()


def _cube_tetrahedral(table, rgb, chunk: int = 1 << 16):
    """rgb (N, 3) in 0..1 through table [b][g][r] by tetrahedral interpolation,
    the method broadcast LUT boxes use; a value on a grid point comes out as
    the table's own value. Outside 0..1 is clipped, as in any LUT.

    Each point's case is found once and its corners read from the flat table
    in one pass, `chunk` points at a time (2026-11-15: about ten times faster
    than masking each case in turn over the whole frame, in a fraction of the
    memory, and bit for bit the same: the same sums in the same order)."""
    import numpy as np
    n = table.shape[0]
    flat = table.reshape(-1, 3)
    w_of = np.array(_TET_CASE_W)
    step = lambda corners: np.array([db * n * n + dg * n + dr for dr, dg, db in corners])
    p1, p2, far = step(_TET_CASE_P1), step(_TET_CASE_P2), n * n + n + 1
    out = np.empty(np.shape(rgb), dtype=np.float64)
    for s in range(0, len(rgb), chunk):
        x = np.clip(rgb[s:s + chunk], 0.0, 1.0) * (n - 1)
        i = np.minimum(np.floor(x).astype(np.int64), n - 2)
        f = x - i
        fr, fg, fb = f[:, 0], f[:, 1], f[:, 2]
        case = _TET_CASE_OF[(fr >= fg).view(np.uint8) * 4 + (fg >= fb).view(np.uint8) * 2
                            + (fr >= fb).view(np.uint8)]
        base = (i[:, 2] * n + i[:, 1]) * n + i[:, 0]
        w = np.take(f.ravel(), np.arange(0, 3 * len(f), 3)[:, None] + w_of[case])
        c000, c111 = np.take(flat, base, axis=0), np.take(flat, base + far, axis=0)
        a, c = np.take(flat, base + p1[case], axis=0), np.take(flat, base + p2[case], axis=0)
        out[s:s + chunk] = c000 + w[:, 0:1] * (a - c000) + w[:, 1:2] * (c - a) + w[:, 2:3] * (c111 - c)
    return out


def _first_of_each(keys):
    """What np.unique(keys, return_index=True, return_inverse=True) gives
    after the keys: where each distinct key first appears, and for every
    element which distinct key it is (in ascending key order). About four
    times faster for a frame: the element's position rides in the low bits
    of one plain sort, so the first of each key sorts first. Keys that would
    not fit beside the position go to np.unique itself."""
    import numpy as np
    keys = np.asarray(keys).ravel()
    n = len(keys)
    ib = max(1, (n - 1).bit_length())
    if n == 0 or keys.min() < 0 or int(keys.max()) >= 1 << (64 - ib):
        _, first, back = np.unique(keys, return_index=True, return_inverse=True)
        return first, back.ravel()
    comp = np.sort((keys.astype(np.uint64) << np.uint64(ib)) | np.arange(n, dtype=np.uint64))
    pos = (comp & np.uint64((1 << ib) - 1)).astype(np.int64)
    k = comp >> np.uint64(ib)
    new = np.empty(n, dtype=bool)
    new[0] = True
    np.not_equal(k[1:], k[:-1], out=new[1:])
    back = np.empty(n, dtype=np.int64)
    back[pos] = np.cumsum(new) - 1
    return pos[new], back


def apply_cube_ycbcr(y, cb, cr, cube: dict, levels: str):
    """A LUT applied to Y'CbCr fill values in 10-bit code units (floats,
    any shape; 12-bit sources divided by 4). Decoded with the LUT's input
    matrix, read at `levels` ('full': 0..1 = codes 0..1023; 'video': 0..1 =
    64..940), encoded with its output matrix. Returns new (y, cb, cr) as
    floats; rounding and clipping to the output's depth is the caller's.
    Worked out once per distinct colour: graphics hold few."""
    import numpy as np
    if levels not in ('full', 'video'):
        raise ValueError(f"levels must be 'full' or 'video', not {levels!r}")
    shape = np.shape(y)
    y, cb, cr = (np.asarray(v, dtype=np.float64).ravel() for v in (y, cb, cr))
    keys = (np.rint(y * 16).astype(np.int64) << 28) | (np.rint(cb * 16).astype(np.int64) << 14) \
        | np.rint(cr * 16).astype(np.int64)
    first, back = _first_of_each(keys)
    y, cb, cr = y[first], cb[first], cr[first]

    kr, kb = _MATRIX_K[cube['input_matrix']]
    Y, Cb, Cr = (y - 64) / 876, (cb - 512) / 896, (cr - 512) / 896
    R = Y + 2 * (1 - kr) * Cr
    B = Y + 2 * (1 - kb) * Cb
    G = (Y - kr * R - kb * B) / (1 - kr - kb)
    rgb = np.stack([R, G, B], axis=1)
    if levels == 'full':
        rgb = (rgb * 876 + 64) / 1023
    lo, hi = np.array(cube['domain_min']), np.array(cube['domain_max'])
    out = _cube_lookup(cube, (rgb - lo) / (hi - lo))
    if levels == 'full':
        out = (out * 1023 - 64) / 876
    kr, kb = _MATRIX_K[cube['output_matrix']]
    R, G, B = out[:, 0], out[:, 1], out[:, 2]
    Y = kr * R + (1 - kr - kb) * G + kb * B
    res = (Y * 876 + 64, (B - Y) / (2 * (1 - kb)) * 896 + 512, (R - Y) / (2 * (1 - kr)) * 896 + 512)
    return tuple(v[back].reshape(shape) for v in res)


def _cube_lookup(cube: dict, rgb):
    """A LUT's answer for R'G'B' in its own 0..1 domain: MacHuna's own maths
    worked out exactly, or a file's table by tetrahedral interpolation."""
    if cube.get('maths'):
        return cube['maths'](rgb)
    return _cube_tetrahedral(cube['table'], rgb)


# ── HDR to SDR with no LUT: "MacHuna's own" (Swift decision 79, 2026-11-16) ──
#
# Measured against a broadcaster's SDR original and their own HLG render of it
# (the BBC LUT): scene light by HLG's inverse OETF, HLG 75% (BT.2408 reference
# white) as SDR white, BT.2020 to BT.709 primaries, each channel clipped, then
# the curve 1/2.297, which gives back the BBC LUT's greys exactly. Their real
# clip came back 1.6 levels (of 255) out on average; the textbook route is
# about 4.5. An approximation, said so to the user: a matching HDR to SDR LUT
# is always better. PQ is brought to HLG's scene light by BT.2100's inverse
# OOTF at 1000 cd/m2, so one picture in PQ or HLG comes out the same.
_OWN_TRANSFER = {'HLG': 'arib-std-b67', 'PQ': 'smpte2084'}
# BT.2020 to BT.709 linear, from the two standards' primaries and D65 to 12
# places: each row sums to 1, so greys stay exactly grey.
_M2020_TO_709 = ((1.660491002108, -0.587641138789, -0.072849863320),
                 (-0.124550474522, 1.132899897126, -0.008349422604),
                 (-0.018150763355, -0.100578898008, 1.118729661363))
_HLG_A, _HLG_B, _HLG_C = 0.17883277, 0.28466892, 0.55991073
_OWN_CURVE = 2.297


def _hlg_scene(e):
    import numpy as np
    e = np.clip(e, 0.0, 1.0)
    return np.where(e <= 0.5, e * e / 3, (np.exp((e - _HLG_C) / _HLG_A) + _HLG_B) / 12)


def _pq_scene(e):
    """PQ signal to the scene light HLG would carry for the same picture."""
    import numpy as np
    m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
    p = np.power(np.clip(e, 0.0, 1.0), 1 / m2)
    fd = np.power(np.maximum(p - c1, 0) / (c2 - c3 * p), 1 / m1) * 10.0     # display light, 1 = 1000 cd/m2
    yd = fd @ np.array([0.2627, 0.6780, 0.0593])
    return fd * np.power(np.maximum(yd, 1e-12), (1 - 1.2) / 1.2)[..., None]


def machunas_own_to_sdr(rgb, transfer: str):
    """MacHuna's own HDR to SDR: BT.2100 HLG or PQ R'G'B' (0..1 = codes
    64..940, BT.2020) to SDR BT.709 R'G'B' (same scale), for each colour as
    given, exactly. Shared by conversion and the player's HDR view."""
    import numpy as np
    if transfer not in _OWN_TRANSFER:
        raise ValueError(f"MacHuna's own conversion is from HLG or PQ, not {transfer!r}.")
    rgb = np.asarray(rgb, dtype=np.float64)
    scene = _hlg_scene(rgb) if transfer == 'HLG' else _pq_scene(rgb)
    white = float(_hlg_scene(np.array(0.75)))
    lin = np.clip((scene / white) @ np.array(_M2020_TO_709).T, 0.0, 1.0)
    return np.power(lin, 1 / _OWN_CURVE)


def _own_cube(transfer: str) -> dict:
    """MacHuna's own, as the dict a read .cube gives, so every route takes
    it unchanged. Its domain is video levels (0..1 = 64..940) in and out."""
    if transfer not in _OWN_TRANSFER:
        raise ValueError(f"MacHuna's own conversion is from HLG or PQ, not {transfer!r}.")
    return {'size': 0, 'table': None, 'maths': lambda x: machunas_own_to_sdr(x, transfer),
            'domain_min': [0.0, 0.0, 0.0], 'domain_max': [1.0, 1.0, 1.0],
            'title': f"MacHuna's own {transfer} to SDR", 'notice': '', 'levels': 'video',
            'does': f'{transfer} → SDR', 'input_matrix': 'bt2020nc', 'output_matrix': 'bt709',
            'input_transfer': _OWN_TRANSFER[transfer], 'output_transfer': 'bt709',
            'output_primaries': 'bt709'}


_VIEW_DECODES = {'rgb': None, 'bt2020': None, 'bt709': 'bt709', 'bt601': 'bt601'}
_MATRIX_K_601 = (0.299, 0.114)


def hdr_view_table(lut: dict, out_path: str, decoded_as: str = 'rgb', floored: bool = False,
                   log=print) -> str:
    """The player's HDR view (Swift decision 79): for every 8-bit R'G'B' a
    player frame can hold, the SDR colour to show, written to `out_path` as
    16,777,216 RGBA entries (A 255), entry R<<16 | G<<8 | B. Swift maps the
    file and looks each pixel of the fill up as it is shown. `lut`: MacHuna's
    own {'own': 'HLG'|'PQ'} or the user's HDR to SDR {'path','levels','name'},
    the same maths conversion uses.

    `decoded_as`: how the frame was decoded to RGB. 'rgb' (TGA, PNG) and
    'bt2020' (a MOV ffmpeg decoded by its BT.2020 label) are the picture's
    own R'G'B'. 'bt709' / 'bt601' (SWS and EIF, which the engine decodes
    with BT.709; an unlabelled MOV ffmpeg decodes as BT.601) are put back to
    Y'CbCr with that matrix and read again as BT.2020, folded into the table
    so it costs nothing per frame. `floored`: the decoder rounded down
    (`_yuv_to_rgb8`), so each value stands for the middle of its step."""
    import numpy as np
    if decoded_as not in _VIEW_DECODES:
        raise ValueError(f"decoded_as must be one of {sorted(_VIEW_DECODES)}, not {decoded_as!r}")
    cube, levels = _lut_for(lut, log)
    codes = (np.arange(256) + (0.5 if floored else 0.0)) / 255.0
    matrix = _VIEW_DECODES[decoded_as]
    g, b = np.meshgrid(codes, codes, indexing='ij')
    g, b = g.ravel(), b.ravel()
    out = np.empty((256, 65536, 4), np.uint8)
    out[..., 3] = 255
    for r in range(256):
        _check_stop()
        rgb = np.stack([np.full(g.size, codes[r]), g, b], -1)
        if matrix:
            kr, kb = _MATRIX_K['bt709'] if matrix == 'bt709' else _MATRIX_K_601
            Y = kr * rgb[:, 0] + (1 - kr - kb) * rgb[:, 1] + kb * rgb[:, 2]
            Cb, Cr = (rgb[:, 2] - Y) / (2 * (1 - kb)), (rgb[:, 0] - Y) / (2 * (1 - kr))
            kr, kb = _MATRIX_K['bt2020nc']
            R, B = Y + 2 * (1 - kr) * Cr, Y + 2 * (1 - kb) * Cb
            rgb = np.stack([R, (Y - kr * R - kb * B) / (1 - kr - kb), B], -1)
        res = apply_cube_rgb(rgb, cube, levels)
        out[r, :, :3] = np.clip(np.rint(res * 255.0), 0, 255).astype(np.uint8)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    part = out_path + '.part'
    out.tofile(part)
    os.replace(part, out_path)
    return out_path


# Not 'bt2020-10'/'bt2020-12': broadcast HEVC HLG often says that, with HLG only in
# an SEI, and was refused as SDR (the 2.12.0 review); it says neither, so unknown.
_SDR_TRANSFERS = ('bt709', 'smpte170m', 'bt470bg', 'bt470m', 'gamma22', 'gamma28', 'iec61966-2-1')


def _clip_transfer(info: dict):
    """What a clip's transfer label says it is: 'SDR', 'HLG', 'PQ', or None
    if it has none. A matrix label alone does not count: ffmpeg writes one
    on clips that say nothing else."""
    tf = info.get('color_transfer', 'unknown')
    if tf in ('arib-std-b67', 'smpte2084'):
        return _TRANSFER_WORD[tf]
    return 'SDR' if tf in _SDR_TRANSFERS else None


def _lut_for(lut, log=print, info: dict = None, source: str = ''):
    """The route's chosen LUT, `lut` = {'path', 'levels', 'name'} from the
    app's preset, or {'own': 'HLG' | 'PQ', 'name'} for MacHuna's own HDR to
    SDR (decision 79), read and checked, and said in the log by name; None
    when there is none. Returns (cube, levels) for the route.

    info: the source's `get_video_info`, when it has a colour label. Refused
    before anything is written, as converting would ruin the picture: a
    clip labelled BT.2020 (already HDR) given a LUT that expects SDR
    (decision 78); a clip labelled SDR given one that expects HLG or PQ; a
    clip labelled PQ given one that expects HLG, and the other way round."""
    if not lut:
        return None
    if lut.get('own'):
        cube, levels = _own_cube(lut['own']), 'video'
        name = lut.get('name') or "MacHuna's own"
    else:
        cube, levels = read_cube(lut['path']), lut['levels']
        name = lut.get('name') or os.path.basename(lut['path'])
    clip = os.path.basename(source) or 'This clip'
    if info and _is_hdr_labelled(info) and cube.get('input_transfer') == 'bt709':
        raise ValueError(f"{clip} is already HDR (labelled BT.2020), "
                         f"and {name} expects SDR. Nothing was converted.")
    wants = _TRANSFER_WORD.get(cube.get('input_transfer'))
    has = _clip_transfer(info) if info else None
    if wants in ('HLG', 'PQ') and has == 'SDR':
        raise ValueError(f"{clip} is already SDR, and {name} expects {wants}. "
                         f"Nothing was converted.")
    if wants in ('HLG', 'PQ') and has in ('HLG', 'PQ') and has != wants:
        raise ValueError(f"{clip} is labelled {has}, and {name} expects {wants}. Nothing was converted.")
    if lut.get('own'):
        log(f"  HDR: {name} ({cube['does']}), MacHuna's own calculation, picture only (the key is untouched)")
    else:
        log(f"  HDR: {name}"
            f"{' (' + cube['does'] + ')' if cube['does'] else ''}, "
            f"{'full' if levels == 'full' else 'video'} range, picture only (the key is untouched)")
    return cube, levels


def _v210_layout(width: int, height: int):
    padded_w = ((width + 47) // 48) * 48
    line_words = ((padded_w * 8 // 3 + 127) // 128) * 128 // 4
    return padded_w // 6, line_words


def _v210_unpack(words, width: int, height: int):
    """One frame of v210 (32-bit words as numbers) to Y (h, width) and Cb, Cr
    (h, width/2), 10-bit codes."""
    import numpy as np
    groups, line_words = _v210_layout(width, height)
    f = np.asarray(words).reshape(height, line_words)[:, :groups * 4].reshape(height, groups, 4)
    a, b, c = f & 0x3FF, (f >> 10) & 0x3FF, (f >> 20) & 0x3FF
    # word 0: Cb0 Y0 Cr0 / 1: Y1 Cb1 Y2 / 2: Cr1 Y3 Cb2 / 3: Y4 Cr2 Y5
    Y = np.stack([b[..., 0], a[..., 1], c[..., 1], b[..., 2], a[..., 3], c[..., 3]], axis=2)
    Cb = np.stack([a[..., 0], b[..., 1], c[..., 2]], axis=2)
    Cr = np.stack([c[..., 0], a[..., 2], b[..., 3]], axis=2)
    return (Y.reshape(height, groups * 6)[:, :width], Cb.reshape(height, groups * 3)[:, :width // 2],
            Cr.reshape(height, groups * 3)[:, :width // 2])


def _v210_pack(words, Y, Cb, Cr, width: int, height: int):
    """Y, Cb, Cr (as from `_v210_unpack`) written back into `words` in place;
    a line's padding beyond the picture is left as it was."""
    import numpy as np
    groups, line_words = _v210_layout(width, height)
    f = words.reshape(height, line_words)[:, :groups * 4].reshape(height, groups, 4)
    a, b, c = f & 0x3FF, (f >> 10) & 0x3FF, (f >> 20) & 0x3FF
    Yf = np.stack([b[..., 0], a[..., 1], c[..., 1], b[..., 2], a[..., 3], c[..., 3]], axis=2).reshape(height, -1)
    Cbf = np.stack([a[..., 0], b[..., 1], c[..., 2]], axis=2).reshape(height, -1)
    Crf = np.stack([c[..., 0], a[..., 2], b[..., 3]], axis=2).reshape(height, -1)
    Yf[:, :width], Cbf[:, :width // 2], Crf[:, :width // 2] = Y, Cb, Cr
    Yf, Cbf, Crf = (v.reshape(height, groups, -1).astype(np.uint32) for v in (Yf, Cbf, Crf))
    top = f & ~np.uint32(0x3FFFFFFF)
    f[..., 0] = top[..., 0] | Cbf[..., 0] | Yf[..., 0] << 10 | Crf[..., 0] << 20
    f[..., 1] = top[..., 1] | Yf[..., 1] | Cbf[..., 1] << 10 | Yf[..., 2] << 20
    f[..., 2] = top[..., 2] | Crf[..., 1] | Yf[..., 3] << 10 | Cbf[..., 2] << 20
    f[..., 3] = top[..., 3] | Yf[..., 4] | Crf[..., 2] << 10 | Yf[..., 5] << 20
    words.reshape(height, line_words)[:, :groups * 4] = f.reshape(height, groups * 4)
    return words


def _lut_ycbcr_422(Y, Cb, Cr, cube: dict, levels: str):
    """A LUT on a 4:2:2 picture whose 4:4:4 is gone (an SWS or EIF source):
    each pixel's colour is its own sample where it has one and the mean of
    its neighbours where it does not; the new colour is kept where the
    samples are. Floats in, floats out."""
    import numpy as np
    nxt = lambda c: np.concatenate([c[:, 1:], c[:, -1:]], axis=1)
    cb = np.empty(Y.shape); cr = np.empty(Y.shape)
    cb[:, 0::2], cr[:, 0::2] = Cb, Cr
    cb[:, 1::2], cr[:, 1::2] = (Cb + nxt(Cb)) / 2, (Cr + nxt(Cr)) / 2
    y2, cb2, cr2 = apply_cube_ycbcr(Y, cb, cr, cube, levels)
    return y2, cb2[:, 0::2], cr2[:, 0::2]


def apply_cube_rgb(rgb, cube: dict, levels: str):
    """A LUT on R'G'B' (floats 0..1, any shape ending in 3): what a TGA
    holds. The LUT acts on R'G'B' itself, so no colour matrix comes into it;
    read at `levels` as `apply_cube_ycbcr` reads its R'G'B'. Floats out."""
    import numpy as np
    if levels not in ('full', 'video'):
        raise ValueError(f"levels must be 'full' or 'video', not {levels!r}")
    rgb = np.asarray(rgb, dtype=np.float64)
    shape = rgb.shape
    flat = rgb.reshape(-1, 3)
    first, back = _first_of_each(np.rint(flat * 4080).astype(np.int64) @ np.array([1 << 26, 1 << 13, 1]))
    x = flat[first]
    if levels == 'full':
        x = (x * 876 + 64) / 1023
    lo, hi = np.array(cube['domain_min']), np.array(cube['domain_max'])
    out = _cube_lookup(cube, (x - lo) / (hi - lo))
    if levels == 'full':
        out = (out * 1023 - 64) / 876
    return out[back].reshape(shape)


def _lut_workers() -> int:
    """How many frames go through a LUT at once (2026-11-15). Measured on the
    M5: four threads gave 2.2 times one thread's speed and more gave nothing,
    because the work is bound by memory, not the processor. Each frame in
    hand needs about 370 MB, so four keep an 8 GB PC comfortable."""
    return max(1, min(4, (os.cpu_count() or 2) - 1))


def _in_order(work, items, workers: int = None):
    """work(item) for each of `items`, several at once on threads, the
    results given back in the items' order. `items` is read here, on the
    caller's thread, so a file or pipe is only ever read from one thread and
    Stop is checked as each item is read; the caller writes each result, so
    nothing is written from a thread. At most `workers` + 1 items are in hand.
    Once the caller stops (Stop, or an error), nothing more starts and frames
    already started are dropped as they finish. With one worker, plain map."""
    workers = workers or _lut_workers()
    if workers == 1:
        for item in items:
            yield work(item)
        return
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(workers, thread_name_prefix='machuna-lut')
    pending = deque()
    try:
        for item in items:
            pending.append(pool.submit(work, item))
            if len(pending) > workers:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


_TGA_FOOTER = b'TRUEVISION-XFILE.\x00'
_LUT_TGA_NOTE = ("  HDR to TGA: the frames hold the LUT's R'G'B' (HDR). How a desk turns a TGA into "
                 "its own colour has not yet been checked with HDR on a desk.")


def _lut_tga_folder(folder: str, cube: dict, levels: str, log=print) -> int:
    """A LUT on the colour of every TGA in `folder` (decision 78, item 4c),
    alpha untouched. Every TGA route ends in such a folder, so this one step
    serves them all. The header is kept byte for byte; a compressed (RLE)
    frame is written back uncompressed, the form both desks were proven with
    (K-Frame TGA and Sony TGA from an SWS), so only its type byte changes. A
    TGA 2.0 footer with no extension area is kept; anything else MacHuna did
    not write is refused rather than guessed. Stop is checked per frame.
    Returns the number of frames changed."""
    import numpy as np
    from PIL import Image
    names = sorted(f for f in os.listdir(folder) if f.lower().endswith('.tga'))

    def frames():
        for name in names:
            _check_stop()
            yield name

    def work(name):
        path = os.path.join(folder, name)
        raw = Path(path).read_bytes()
        idlen, cmap, kind, bpp, desc = raw[0], raw[1], raw[2], raw[16], raw[17]
        w, h = struct.unpack_from('<HH', raw, 12)
        if cmap != 0 or kind not in (2, 10) or bpp not in (24, 32):
            raise ValueError(f"{name}: a TGA MacHuna did not write (type {kind}, {bpp}-bit), so HDR "
                             f"cannot be applied to it.")
        tail = b''
        if raw.endswith(_TGA_FOOTER):
            ext_off, dev_off = struct.unpack_from('<II', raw, len(raw) - 26)
            if ext_off or dev_off:
                raise ValueError(f"{name}: its TGA footer points to extra areas MacHuna does not keep.")
            tail = raw[-26:]
        with Image.open(path) as img:
            img.load()
            pix = np.array(img.convert('RGBA' if bpp == 32 else 'RGB'))
        if not desc & 0x20:                     # stored bottom row first
            pix = pix[::-1]
        rgb = apply_cube_rgb(pix[..., :3].astype(np.float64) / 255.0, cube, levels)
        pix = pix.copy()
        pix[..., :3] = np.clip(np.rint(rgb * 255.0), 0, 255).astype(np.uint8)
        order = [2, 1, 0, 3] if bpp == 32 else [2, 1, 0]      # TGA stores BGR(A)
        body = np.ascontiguousarray(pix[..., order]).tobytes()
        head = bytearray(raw[:18 + idlen])
        head[2] = 2
        return path, bytes(head) + body + tail

    for path, data in _in_order(work, frames()):
        tmp = path + '.lut'
        Path(tmp).write_bytes(data)
        os.replace(tmp, path)
    return len(names)


def lut_tga_folder(folder: str, lut, log=print) -> int:
    """The bridge's LUT step for a finished TGA folder (decision 78, item 4c):
    `lut` is {'path', 'levels', 'name'} or None. Said in the log, with the
    note that HDR to TGA is not yet checked on a desk."""
    lutc = _lut_for(lut, log)
    if not lutc:
        return 0
    log(_LUT_TGA_NOTE)
    return _lut_tga_folder(folder, *lutc, log=log)


def lut_refuses(lut, source: str, kind: str) -> None:
    """Before a row starts: the already-HDR refusal, for every route at once.
    A clip labelled BT.2020 given a LUT that expects SDR raises ValueError."""
    if lut and kind == 'clip':
        _lut_for(lut, lambda *a: None, get_video_info(source), source)


def _lut_colour(cube: dict) -> tuple:
    """The label a file made through `cube` must carry: (primaries, transfer,
    matrix) as its header states its output (an SDR to HLG LUT: bt2020,
    arib-std-b67, bt2020nc), BT.709 where it does not say."""
    return (cube.get('output_primaries') or 'bt709', cube.get('output_transfer') or 'bt709',
            cube.get('output_matrix') or 'bt709')


def _lut_rgba_file(path: str, width: int, height: int, cube: dict, levels: str):
    """A LUT on the colour of every frame of a raw 8-bit RGBA file, in place;
    alpha untouched (SWS and EIF to MOV, before clear frames and the encode).
    Stop is checked on every frame."""
    import numpy as np
    frame = width * height * 4
    frames = os.path.getsize(path) // frame
    data = np.memmap(path, dtype=np.uint8, mode='r+')

    def read():
        for i in range(frames):
            _check_stop()
            yield i, np.array(data[i * frame:(i + 1) * frame]).reshape(height, width, 4)

    def work(item):
        i, px = item
        rgb = apply_cube_rgb(px[..., :3].astype(np.float64) / 255.0, cube, levels)
        px[..., :3] = np.clip(np.rint(rgb * 255.0), 0, 255).astype(np.uint8)
        return i, px

    try:
        for i, px in _in_order(work, read()):
            data[i * frame:(i + 1) * frame] = px.reshape(-1)
        data.flush()
    finally:
        del data


def _rgba_through_lut(cmd_decode: list, cmd_encode: list, width: int, height: int,
                      cube: dict, levels: str):
    """`cmd_decode` writes 16-bit RGBA frames to its output (`-`); each goes
    through the LUT (colour only) into `cmd_encode`, which reads them from
    its input. Stop is checked on every frame; both ffmpegs are ended
    whatever happens."""
    import numpy as np
    import subprocess as _sp
    dec = _sp.Popen(cmd_decode, stdout=_sp.PIPE, stderr=_sp.DEVNULL, stdin=_sp.DEVNULL)
    enc = _sp.Popen(cmd_encode, stdin=_sp.PIPE, stdout=_sp.DEVNULL, stderr=_sp.PIPE)
    frame = width * height * 4 * 2

    def read():
        while True:
            _check_stop()
            buf = dec.stdout.read(frame)
            if len(buf) < frame:
                return
            yield buf

    def work(buf):
        px = np.frombuffer(buf, '<u2').reshape(height, width, 4).copy()
        rgb = apply_cube_rgb(px[..., :3].astype(np.float64) / 65535.0, cube, levels)
        px[..., :3] = np.clip(np.rint(rgb * 65535.0), 0, 65535).astype('<u2')
        return px.tobytes()

    try:
        for out in _in_order(work, read()):
            enc.stdin.write(out)
        enc.stdin.close()
        if dec.wait() != 0 or enc.wait() != 0:
            raise RuntimeError("The HDR step could not make this MOV"
                               + (f": {enc.stderr.read().decode('utf-8', 'replace').strip()[-200:]}"
                                  if enc.stderr else "."))
    finally:
        for proc in (dec, enc):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


_LUT_422_NOTE = ("  HDR from an SWS or EIF: its colour is already halved (4:2:2), so fine colour "
                 "detail can differ slightly from an HDR version made from the original clip. "
                 "For the closest match, convert the original.")


def _lut_v210_file(path: str, width: int, height: int, cube: dict, levels: str):
    """A LUT on every frame of a raw big-endian v210 FILL file, in place (SWS
    and EIF sources: their 4:4:4 is gone, so `_lut_ycbcr_422`). Stop is
    checked on every frame. The key is a different file and never comes here."""
    import numpy as np
    plane = _v210_plane_size(width, height)
    frames = os.path.getsize(path) // plane
    data = np.memmap(path, dtype='>u4', mode='r+')

    def read():
        for i in range(frames):
            _check_stop()
            yield i, np.array(data[i * plane // 4:(i + 1) * plane // 4]).astype(np.uint32)

    def work(item):
        i, words = item
        Y, Cb, Cr = (v.astype(np.float64) for v in _v210_unpack(words, width, height))
        y2, cb2, cr2 = _lut_ycbcr_422(Y, Cb, Cr, cube, levels)
        to10 = lambda v: np.clip(np.rint(v), 4, 1019).astype(np.uint32)
        _v210_pack(words, to10(y2), to10(cb2), to10(cr2), width, height)
        return i, words

    try:
        for i, words in _in_order(work, read()):
            data[i * plane // 4:(i + 1) * plane // 4] = words
        data.flush()
    finally:
        del data


def _fill_through_lut(cmd_decode: list, output_path: str, width: int, height: int,
                      cube: dict, levels: str):
    """`cmd_decode` (ffmpeg up to its output options) decoded to 16-bit 4:4:4,
    every frame through the LUT, then a second ffmpeg reduces it to v210 as
    the route would have. The LUT's result is handed back at 16 bits, so the
    one reduction to 10 bits is ffmpeg's own, as without a LUT (rounding it
    here first changed 2-3% of values by a code; ffmpeg alone gives the same
    v210 from 16-bit 4:4:4 as straight from the source, checked). Each frame is checked against Stop, and both
    ffmpegs are ended whatever happens."""
    import numpy as np
    import subprocess as _sp
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    dec = _sp.Popen(cmd_decode + ['-f', 'rawvideo', '-pix_fmt', 'yuv444p16le', '-'],
                    stdout=_sp.PIPE, stderr=_sp.DEVNULL, stdin=_sp.DEVNULL)
    enc = _sp.Popen([ffmpeg, '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'yuv444p16le',
                     '-s', f'{width}x{height}', '-i', '-',
                     # The values are BT.709-coded and limited range already:
                     # labelled so, ffmpeg leaves them as they are.
                     '-vf', 'setparams=colorspace=bt709:range=tv',
                     '-colorspace', 'bt709', '-color_range', 'tv',
                     '-f', 'rawvideo', '-vcodec', 'v210', output_path],
                    stdin=_sp.PIPE, stdout=_sp.DEVNULL, stderr=_sp.PIPE)
    frame = width * height * 3 * 2

    def read():
        while True:
            _check_stop()
            buf = dec.stdout.read(frame)
            if len(buf) < frame:
                return
            yield buf

    def work(buf):
        p = np.frombuffer(buf, '<u2').reshape(3, height, width).astype(np.float64) / 64
        y, cb, cr = apply_cube_ycbcr(p[0], p[1], p[2], cube, levels)
        out = np.stack([y, cb, cr])
        return np.clip(np.rint(out * 64), 4 * 64, 1019 * 64 + 63).astype('<u2').tobytes()

    try:
        for out in _in_order(work, read()):
            enc.stdin.write(out)
        enc.stdin.close()
        if dec.wait() != 0 or enc.wait() != 0:
            raise RuntimeError("The HDR step could not convert this clip"
                               + (f": {enc.stderr.read().decode('utf-8', 'replace').strip()[-200:]}"
                                  if enc.stderr else "."))
    finally:
        for proc in (dec, enc):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _v210_plane_size(width: int, height: int) -> int:
    """Bytes in one v210 frame as ffmpeg writes it: each line padded to a
    multiple of 128 bytes (48 pixels). The old ((w+5)//6)*16 agreed only when
    the width was a multiple of 48 (second review, 2026-10-08)."""
    return ((width + 47) // 48) * 128 * height


def _fps_expr(fps: float) -> str:
    """A frame rate as ffmpeg should be given it: the exact NTSC fractions for
    29.97/59.94 (rounded decimals drift by about a frame every quarter hour)."""
    for exact in (24000 / 1001, 30000 / 1001, 60000 / 1001):
        if abs(fps - exact) < 0.01:
            return f"{round(exact * 1001)}/1001"
    return f"{fps:g}"


def convert_clip(input_path: str, file_number: int, dest_dir: str,
                 video_standard: str = '1080i50',
                 split_fat32: bool = True,
                 delete_source: bool = False,
                 log=print,
                 ignore_alpha: bool = False,
                 include_audio: bool = True,
                 auto_play: bool = False,
                 loop_play: bool = False,
                 sound_file: str = None,
                 clear_frames: str = None,
                 description: str = None,
                 desk_description: str = None,
                 lut: dict = None):
    """Convert a MOV/MP4/AVI/etc video clip to .SWS.

    lut: {'path', 'levels', 'name'}, a LUT for the fill (Swift decision 78),
    applied after every other step; None for none.

    description: the name a Kahuna lists (`_sws_clip_name`); empty, the file's.
    desk_description: what a Kahuna shows as Description (0x020, 32; Swift
    decision 71); empty, the row's own name without its ending (`_sws_names`).

    clear_frames: 'start', 'end' or 'both' adds a clear frame there (decision
    54); the sound moves one frame later with a frame at the start.

    sound_file: a sound to carry instead of the clip's own (David,
    2026-10-11); used whatever include_audio says. Either way the SWS keeps
    the sound's own length (_write_sws_sound)."""

    log(f"Converting clip: {os.path.basename(input_path)}")
    chosen = _sound_file_stereo24(sound_file, log) if sound_file else None
    info = get_video_info(input_path)
    lutc = _lut_for(lut, log, info, input_path)     # decision 78; refuses an HDR clip an SDR LUT
    w, h, fps = info['width'], info['height'], info['fps']
    frame_count = info['frame_count']

    _interlaced_standards = {'1080i50', '1080i5994', '1080i60'}
    do_p_to_i = video_standard in _interlaced_standards and not info['is_interlaced']
    do_i_to_p = info['is_interlaced'] and video_standard not in _interlaced_standards
    remap_from = None   # the rate of the decoded frames, when they need picking

    if do_p_to_i:
        # Weave pairs of progressive frames into interlaced frames (TFF).
        # _p_to_i_field_map only permits this when the source runs at the interlaced
        # field rate (double the frame rate); a same-rate or cross-rate source raises
        # so we never silently halve the duration / double the speed.
        # Frame count halves; fps becomes the interlaced frame rate (50p→25fps@1080i50).
        # Field order TFF is SMPTE standard for 1080i HD -- confirm on Kahuna hardware.
        vf_tinterlace      = _p_to_i_field_map(fps, video_standard)
        output_fps         = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
        output_frame_count = frame_count // 2
        if vf_tinterlace == '':
            # PsF (decision 67): a frame-rate source keeps every frame whole.
            output_frame_count = frame_count
            log(f"  Progressive at the frame rate of {video_standard}: each frame kept whole "
                f"(PsF), {frame_count} frames @ {output_fps:.2f}fps")
            note = _family_note(fps, output_fps)
        else:
            if frame_count < 2:
                # One frame cannot make a pair; weaving gave an SWS with no frames
                # (Fable black-box pass, 2026-10-08). Keep it as it is, as EIF to
                # SWS does.
                vf_tinterlace, output_frame_count = '', 1
                log("  A single frame - kept as it is (nothing to weave)")
            log(f"  Transcoding progressive→interlaced (TFF): {frame_count} frames @ {fps:.2f}fps → {output_frame_count} frames @ {output_fps:.2f}fps")
            note = _family_note(fps / 2, output_fps)
        if note:
            log(note)
    elif do_i_to_p:
        # Deinterlace interlaced source to progressive output.
        # The SWS format variant determines playback fps, so we must produce the
        # correct number of frames for that fps — not the source frame rate.
        target_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
        output_fps = target_fps
        # _i_to_p_filter bobs or drops fields as the rates require and appends an
        # fps resample whenever deinterlacing alone would miss the target, so the
        # output always lands on target_fps and the frame count follows from it.
        # Deinterlace only; any rate change after it is made by _pick_frames
        # once the frames are out (decision H).
        vf_tinterlace, produced_fps, _t = _i_to_p_plan(fps, video_standard)
        if abs(produced_fps - target_fps) > 0.5:
            remap_from = produced_fps
        output_frame_count = int(round(frame_count * target_fps / fps))
        log(f"  Transcoding interlaced→progressive: {frame_count} frames @ {fps:.2f}fps → ~{output_frame_count} frames @ {output_fps:.2f}fps")
    else:
        target_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
        if abs(fps - target_fps) < 0.01:
            vf_tinterlace      = ''
            output_frame_count = frame_count
            output_fps         = fps
        elif info['is_interlaced'] and _family_note(fps, target_fps):
            # 59.94 and 60 are one family (David, 2026-10-08): the woven
            # frames go through as they are.
            vf_tinterlace      = ''
            output_frame_count = frame_count
            output_fps         = target_fps
            log(_family_note(fps, target_fps))
        elif info['is_interlaced']:
            # Interlaced to another interlaced rate is a field-rate standards
            # conversion; refused, as progressive to interlaced already is.
            raise ValueError(
                f"{os.path.basename(input_path)}: source is interlaced at {fps:.2f}fps and "
                f"{video_standard} runs at {target_fps:.2f}fps. MacHuna does not convert "
                f"one interlaced rate to another - convert the source to the target rate first.")
        else:
            # Decision A (David, 2026-10-08): convert the rate, dropping or
            # repeating frames, so the clip keeps its duration and its audio
            # fits. It used to keep every frame and stamp the standard's rate,
            # so 25p on a 1080p50 SWS played at double speed.
            vf_tinterlace      = ''
            remap_from         = fps      # frames picked by _pick_frames (decision H)
            output_fps         = target_fps
            output_frame_count = int(round(frame_count * target_fps / fps))
            log(f"  Frame rate {fps:.2f} → {target_fps:.2f}fps: {frame_count} frames → "
                f"~{output_frame_count} frames, duration kept")

    has_alpha = info['has_alpha'] and not ignore_alpha
    will_include_audio = include_audio and info['has_audio']
    log(f"  Size: {w}x{h}  FPS: {fps:.2f}  Frames: {frame_count}  has_alpha={info['has_alpha']}{' (ignored)' if ignore_alpha and info['has_alpha'] else ''}  audio={info['has_audio']}{' (included)' if will_include_audio else ' (excluded)' if info['has_audio'] else ''}")

    with _work_folder() as tmp:
        fill_raw   = os.path.join(tmp, 'fill.v210')
        actual_key = None
        audio_raw  = None

        # Decision G (David, 2026-10-08): every SWS is 1920x1080, as every
        # standard MacHuna offers is. Full-HD sources are not touched.
        rescale = (w, h) != (1920, 1080)
        # Decision 68.2: a clip that is not 16:9 on screen is fitted, not stretched.
        fit = _fit_on_frame(w, h, info.get('sar', 1.0)) if rescale else None
        if fit:
            log(f"  {w}×{h} is not 16:9 on screen: fitted at {fit[0]}×{fit[1]}, centred in 1920×1080")
        key_raw = convert_to_v210(input_path, fill_raw, extract_alpha=has_alpha, vf_extra=vf_tinterlace,
                                  width=1920 if rescale else 0, height=1080 if rescale else 0, fit=fit,
                                  interlaced=rescale and info.get('is_interlaced', False),
                                  assume_709=_keep_values_and_say(info, log),
                                  lut=lutc)
        if rescale:
            log(f"  Scaling {w}×{h} → 1920×1080")
            w, h = 1920, 1080
        if ignore_alpha:
            # No key plane written at all -- matches K-Watch behaviour
            actual_key = None
        elif key_raw:
            actual_key = os.path.join(tmp, 'key.v210')
            os.rename(fill_raw + '.alpha.raw', actual_key)
        else:
            # No alpha in the source means no key to write. MacHuna used to
            # generate a flat plane here, copying K-Watch. Confirmed on a live
            # Kahuna 2026-09-18: that plane loads as a black key and keys out
            # to nothing - never usable, and it doubled the file size for
            # nothing. A key plane is written
            # only when there is a real key. See DEVELOPMENT_NOTES "White Key".
            actual_key = None

        # v210 plane_size is exact from dimensions: ceil(width/6)*16*height
        # Derive actual frame count from file size -- more reliable than ffprobe estimate,
        # especially after tinterlace which may output a different count than frame_count//2.
        plane_size         = _v210_plane_size(w, h)
        output_frame_count = os.path.getsize(fill_raw) // plane_size
        if remap_from is not None and output_frame_count:
            index = _pick_frames(output_frame_count, remap_from, output_fps)
            for raw in (fill_raw, actual_key):
                if raw:
                    _remap_v210(raw, plane_size, index)
            log(f"  Frames picked by time: {output_frame_count} @ {remap_from:g} → "
                f"{len(index)} @ {output_fps:g}fps")
            output_frame_count = len(index)
        if output_frame_count == 0:
            raise ValueError(f"{os.path.basename(input_path)}: the conversion produced no "
                             f"frames, so nothing was written.")
        output_frame_count += _add_clear_planes(fill_raw, actual_key, w, h, clear_frames, log)

        # The sound, at its own length (Kahuna Manager, 2026-10-11): a chosen
        # sound file, or the clip's own if it is wanted and there is one.
        audio_samples = None
        stereo = chosen if chosen is not None else (
            _source_stereo24(input_path) if will_include_audio else None)
        stereo = _delay_sound(stereo, output_fps, clear_frames)
        if will_include_audio and chosen is None and stereo is None:
            log(f"  Audio extraction failed -- writing without audio")
        if stereo is not None and len(stereo):
            audio_raw = os.path.join(tmp, 'audio.pcm')
            audio_samples = _write_sws_sound(audio_raw, stereo)
            log(f"  Sound: {audio_samples / EAF_SAMPLE_RATE:.2f}s, picture: "
                f"{output_frame_count / output_fps:.2f}s")

        clip_name, desk_desc = _sws_names(description, desk_description, Path(input_path).stem)

        hdr = build_sws_header(
            source_filename=desk_desc,
            clip_name=clip_name,
            width=w, height=h,
            frame_count=output_frame_count,
            plane_size=plane_size,
            video_standard=video_standard,
            is_still=False,
            fps=output_fps,
            has_audio=(audio_raw is not None),
            has_key=(actual_key is not None),
            auto_play=auto_play,
            loop_play=loop_play,
            audio_samples=audio_samples,
        )

        dest_path = os.path.join(dest_dir, f"{file_number}.SWS")
        write_sws(dest_path, fill_raw, actual_key, hdr, split_fat32,
                  frame_count=output_frame_count, audio_raw=audio_raw, log=log)

    if delete_source:
        os.remove(input_path)
        log(f"  Deleted source: {input_path}")

    log(f"  Done → {dest_path}")
    return dest_path


# Single images. A lone .tga is a still too; a TGA SEQUENCE reaches EIF through
# convert_tga_seq_to_eif, not convert_clip_to_eif.
_STILL_EXTS = {'.png', '.bmp', '.jpg', '.jpeg', '.tif', '.tiff', '.tga'}


def _frame_has_key(path: str) -> bool:
    """Whether a frame file carries transparency: an alpha channel, or (a PNG)
    a palette, grey or colour made transparent by its header (tRNS)."""
    with Image.open(path) as img:
        return 'A' in img.getbands() or bool(img.has_transparency_data)


def _png_plain(src: str) -> bool:
    """True when a PNG frame is RGBA, or RGB with no transparency, at 8 or 16
    bits: ffmpeg reads it exactly as 2.7.0 did (16-bit keeps its precision,
    within 5 of 1023 of an 8-bit TGA of the same picture), and Pillow keeps the
    top byte of 16-bit colour, as a TGA twin would hold it."""
    with Image.open(src) as img:
        return img.mode == 'RGBA' or (img.mode == 'RGB' and not img.has_transparency_data)


def _open_frame(path: str):
    """A sequence frame or still as a Pillow image that reads as its TGA twin.

    A plain frame (`_png_plain`) is opened as it is. Any other PNG (2026-10-28)
    is brought to 8-bit RGB, or RGBA when it carries transparency. Measured
    against TGA twins with the engine's own SWS decoder, as stills in 2.7.0:
    grey, palette, palette-with-transparency and 16-bit grey PNGs failed to
    convert (a key was looked for in "gray" and "pal8"; ffmpeg cannot take a
    key from a palette), and a grey-with-alpha PNG's key sat one pixel out at
    its left and right edges (920 pixels of 2 million in the test picture: not
    visible in the player). Read this way, each matches its twin exactly.
    16-bit grey is reduced to its top byte here (v * 257 >> 8 == v), because
    Pillow's own conversion clips it to white."""
    if not path.lower().endswith('.png') or _png_plain(path):
        return Image.open(path)
    with Image.open(path) as img:
        keyed = 'A' in img.getbands() or bool(img.has_transparency_data)
        if img.mode.startswith('I'):            # 16-bit grey
            out = Image.fromarray((np.asarray(img).astype(np.uint32) >> 8).astype(np.uint8))
        else:                                   # grey, grey+alpha, palette, a transparent colour
            out = img.convert('RGBA')
        return out.convert('RGBA' if keyed else 'RGB')


def _png_frame_for_ffmpeg(src: str, dst: str) -> bool:
    """Write a PNG frame that is not plain (see `_open_frame`) as plain 8-bit
    RGB or RGBA for ffmpeg, and say so. A rendered sequence of plain frames is
    linked as it is, so it costs nothing extra."""
    if _png_plain(src):
        return False
    _open_frame(src).save(dst, compress_level=1)
    return True


def _tga_input_args(tga_files: list, tmp: str, framerate: str = '25') -> list:
    """ffmpeg input arguments for a list of TGA frames, IN THE ORDER GIVEN,
    read explicitly as TGA. A TGA has no signature, so letting ffmpeg probe
    each file (the concat demuxer did) let a frame of solid dark grey (byte 9)
    be read as CD+G karaoke graphics (2026-10-08). Numbered links in `tmp`
    feed the image2 demuxer with the targa decoder forced.

    An ordinary Windows user may not make symbolic links (WinError 1314,
    found 2026-10-15), so a refused symlink falls back to a hard link, and a
    refused hard link (frames on another drive, such as a memory stick) to a
    copy. ffmpeg reads the same bytes whichever way. On a Mac the symlink
    always succeeds."""
    seq_dir = os.path.join(tmp, 'seq')
    os.makedirs(seq_dir, exist_ok=True)
    # A PNG sequence (2026-10-28) is read with the PNG decoder, forced the same
    # way; a sequence is one kind, so the first frame says which.
    ext = '.png' if tga_files and tga_files[0].lower().endswith('.png') else '.tga'
    for n, tga in enumerate(tga_files):
        src, dst = os.path.abspath(tga), os.path.join(seq_dir, f'{n:06d}{ext}')
        if ext == '.png' and _png_frame_for_ffmpeg(src, dst):
            continue
        try:
            os.symlink(src, dst)
        except OSError:
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
    return ['-f', 'image2', '-framerate', str(framerate), '-start_number', '0',
            '-c:v', 'png' if ext == '.png' else 'targa', '-i', os.path.join(seq_dir, f'%06d{ext}')]


# ---------------------------------------------------------------------------
# A separate key (decision 68.3, 2026-10-28). A fill and a key that live apart
# (a sequence and its _KEY folder, a clip and a matte) are merged into ONE
# keyed source first, which every existing route already converts: the routes
# themselves are untouched, so a row with no separate key converts exactly as
# before. The fill's picture passes through bit for bit (measured: a 10-bit
# 4:2:2 fill, every plane identical); the key is read by brightness, white
# solid and black clear, and replaces any key the fill had of its own.
# ---------------------------------------------------------------------------

def separate_key_info(path: str, files: Optional[list] = None) -> dict:
    """Frames and stored size of a fill or a key: a sequence (its `files`), a
    still picture, or a clip. A still is one frame."""
    if files:
        with Image.open(files[0]) as img:
            return {'frames': len(files), 'width': img.width, 'height': img.height}
    if Path(path).suffix.lower() in _STILL_EXTS:
        with Image.open(path) as img:
            return {'frames': 1, 'width': img.width, 'height': img.height}
    if Path(path).suffix.lower() == '.eif':
        return _desk_frames_info('eif', path)
    if Path(path).suffix.lower() == '.sws' or resolve_split(path):
        return _desk_frames_info('sws', path)
    info = get_video_info(path)
    return {'frames': info['frame_count'], 'width': info['width'], 'height': info['height']}


def separate_key_problem(fill: dict, key: dict) -> Optional[str]:
    """Why this key cannot go with this fill, in the user's words, or None.
    The same size, and the same length or a one-frame key (used for every
    frame); anything else is refused with both counts shown (David)."""
    if (fill['width'], fill['height']) != (key['width'], key['height']):
        return (f"The fill is {fill['width']}×{fill['height']} and the key is "
                f"{key['width']}×{key['height']}. They need to be the same size.")
    if key['frames'] != 1 and key['frames'] != fill['frames']:
        return (f"The fill is {fill['frames']} frames and the key is {key['frames']}. "
                f"They need to match, or the key must be one frame.")
    return None


def _colour_label_args(s: dict) -> list:
    """A clip's colour labels as encoder options, so a copy is labelled as
    its source. ffmpeg reads the RGB matrix as "gbr" but its encoder only
    parses "rgb": copied as read, a ProRes 4444 labelled that way stopped
    the key merge with exit status 234 (a user's wipe, 2026-10-29)."""
    args = []
    for opt, field in (('-colorspace', 'color_space'), ('-color_primaries', 'color_primaries'),
                       ('-color_trc', 'color_transfer'), ('-color_range', 'color_range')):
        value = s.get(field)
        if value and value not in ('unknown', 'reserved'):
            args += [opt, 'rgb' if (field, value) == ('color_space', 'gbr') else value]
    return args


def _first_video_stream(path: str) -> dict:
    """ffprobe's first video stream of a file, as a dict."""
    import json
    out = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                          '-show_streams', '-select_streams', 'v:0', path],
                         capture_output=True, text=True, encoding='utf-8', check=True,
                         stdin=subprocess.DEVNULL)
    streams = json.loads(out.stdout).get('streams') or [{}]
    return streams[0]


# The lossless intermediate (FFV1) takes these with a key; a fill in any other
# layout goes to 4:4:4 16-bit, which holds it without loss of precision.
_FFV1_KEYED = {'yuva420p', 'yuva422p', 'yuva444p', 'yuva420p9le', 'yuva422p9le', 'yuva444p9le',
               'yuva420p10le', 'yuva422p10le', 'yuva444p10le', 'yuva422p12le', 'yuva444p12le',
               'yuva420p16le', 'yuva422p16le', 'yuva444p16le'}


def _key_planes(fill_fmt: str, keyed_fmt: str) -> str:
    """mergeplanes: the fill's three planes, then the key's first as the fourth."""
    return ('mergeplanes=map0s=0:map0p=0:map1s=0:map1p=1:map2s=0:map2p=2:'
            f'map3s=1:map3p=0:format={keyed_fmt}')


def _key_to_rgb(depth16: bool) -> str:
    """A key in planar RGB: its brightness (full range) in all three planes,
    so plane 0 is the key whatever colour it was drawn in."""
    return 'format=gray16le,format=gbrp16le' if depth16 else 'format=gray,format=gbrp'


def _key_to_yuv(base_fmt: str) -> str:
    """A key in the fill's own YUV layout, its Y stretched from video levels
    to the full range an alpha plane uses (black 0, white the top)."""
    bits = 16 if '16' in base_fmt else 12 if '12' in base_fmt else 10 if '10' in base_fmt \
        else 9 if '9' in base_fmt else 8
    lo, span, top = 16 << (bits - 8), 219 << (bits - 8), (1 << bits) - 1
    return f"format={base_fmt},lutyuv=y='clip(floor((val-{lo})*{top}/{span}+0.5),0,{top})'"


def _key_loop(key_path: str, key_files: Optional[list]) -> str:
    """A one-frame key repeated for every frame of the fill: without it the
    merge stopped after the first frame (measured). The fill's end ends it."""
    one = (len(key_files) == 1 if key_files else
           separate_key_info(key_path)['frames'] == 1)
    return 'loop=loop=-1:size=1:start=0,' if one else ''


def _key_input_args(key_path: str, key_files: Optional[list], tmp: str) -> list:
    """ffmpeg input arguments for a key: a sequence, a still, or a clip.
    TGA and PNG are read with the engine's own reader (`_tga_input_args`)."""
    if key_files:
        return _tga_input_args(key_files, os.path.join(tmp, 'key'))
    if Path(key_path).suffix.lower() in ('.tga', '.png'):
        return _tga_input_args([key_path], os.path.join(tmp, 'key'))
    return ['-i', key_path]


def separate_key_uses_alpha(key_path: str, key_files: Optional[list] = None) -> bool:
    """Whether a chosen key's own alpha is the key, rather than its
    brightness: it has an alpha with clear areas on its first, middle or last
    frame (David, 2026-10-29: a keyed MOV chosen as a key "looks like garbage";
    taking its key is what was meant). A matte exported as 32 bits with a
    solid alpha is still read by its brightness."""
    if key_files or Path(key_path).suffix.lower() in _STILL_EXTS:
        frames = list(key_files) if key_files else [key_path]
        for f in {frames[0], frames[len(frames) // 2], frames[-1]}:
            if _frame_has_key(f):
                with _open_frame(f) as img:
                    if img.convert('RGBA').getchannel('A').getextrema()[0] < 255:
                        return True
        return False
    info = get_video_info(key_path)
    if not info['has_alpha']:
        return False
    n = max(1, info['frame_count'])
    pick = '+'.join(f'eq(n\\,{i})' for i in sorted({0, n // 2, n - 1}))
    raw = subprocess.run([_get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', key_path,
                          '-vf', f'select={pick},alphaextract,format=gray', '-fps_mode', 'passthrough',
                          '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                         capture_output=True, stdin=subprocess.DEVNULL).stdout
    return bool(raw) and min(raw) < 255


def _key_from_alpha(key_path: str, key_files: Optional[list], work_dir: str):
    """The key to read by brightness: the chosen one, or, when its own alpha is
    the key (`separate_key_uses_alpha`), that alpha as a grey matte written
    into `work_dir` exactly (frames as `save_key` writes them; a clip lossless,
    FFV1 at video levels). Returns (key_path, key_files)."""
    if not separate_key_uses_alpha(key_path, key_files):
        return key_path, key_files
    kind = ('sequence' if key_files else
            'still' if Path(key_path).suffix.lower() in _STILL_EXTS else 'clip')
    base = Path(os.path.dirname(key_path) if key_files else key_path).stem + '_ALPHA'
    out = os.path.join(work_dir, base + ('.mkv' if kind == 'clip' else
                                         '' if kind == 'sequence' else
                                         '.tga' if key_path.lower().endswith('.tga') else '.png'))
    save_key(kind, key_path, key_files, out, base, log=lambda *a: None, _lossless=True)
    if kind == 'sequence':
        return None, sorted(os.path.join(out, f) for f in os.listdir(out))
    return out, None


# A key for an SWS or an EIF (decision 68.3, part 2). The working copy keeps
# the fill byte for byte and its sound; only the key changes. An SWS holds its
# key as v210 planes after the fill, an EIF in bits 29:20 of every pixel word.
# The ordinary routes then convert the copy as any keyed SWS or EIF.

_DESK_KINDS = ('sws', 'eif')


def _desk_frames_info(kind: str, path: str) -> dict:
    """Frames and size of an SWS or EIF, from its header."""
    if kind == 'eif':
        return {'frames': EIFHeader(path).frame_count, 'width': 1920, 'height': 1080}
    h = SWSHeader(path)
    return {'frames': h.frame_count, 'width': h.width, 'height': h.height}


def _key_y10(key_path: str, key_files: Optional[list], n: int, width: int, height: int):
    """The key's brightness as an SWS or EIF holds a key, black 64 to white
    940: one (height, width) array a frame for `n` frames, a one-frame key
    repeated. Mapped here, because ffmpeg's own conversion gave white 937 for
    a grey PNG and 940 for an RGB one (measured 2026-10-29). Grey has
    R = G = B; a coloured key counts by its BT.709 luma."""
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    one = _key_loop(key_path, key_files) != ''
    tmp = tempfile.mkdtemp(prefix=work_prefix('keyy-'))
    proc = None
    try:
        # Read at the key's own depth and scaled here: ffmpeg widening 8 bits
        # to 16 made white 65283, not 65535, and a 10-bit clip's 940 came back
        # 937 through RGB (measured 2026-10-29). A video-levels clip gives its
        # own luma (exact as 16 bits: Y10 << 6); a picture or an RGB clip its
        # brightness, a picture's grey being full range.
        first = key_files[0] if key_files else key_path
        s = _first_video_stream(first)
        fmt = s.get('pix_fmt') or ''
        picture = bool(key_files) or Path(key_path).suffix.lower() in _STILL_EXTS
        luma_direct = (not picture and fmt.startswith('yuv') and not fmt.startswith('yuvj')
                       and s.get('color_range') != 'pc')
        deep = luma_direct or any(t in fmt for t in ('48', '64', '10', '12', '14', '16'))
        top, dtype = (65535, '<u2') if deep else (255, 'u1')
        out_fmt = 'yuv444p16le' if luma_direct else ('rgb48le' if deep else 'rgb24')
        cmd = ([ffmpeg, '-v', 'error'] + _key_input_args(key_path, key_files, tmp) +
               ['-map', '0:v:0', '-frames:v', '1' if one else str(n)] +
               (['-vf', 'scale=in_range=pc:out_range=pc'] if picture else []) +
               ['-sws_flags', 'accurate_rnd+full_chroma_int',
                '-f', 'rawvideo', '-pix_fmt', out_fmt, '-'])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        size, y = width * height * 3 * (2 if deep else 1), None
        for i in range(n):
            if y is None or not one:
                _check_stop()
                buf = proc.stdout.read(size)
                if len(buf) != size:
                    raise ValueError(f"The key ended before frame {i + 1}.")
                if luma_direct:
                    luma = np.frombuffer(buf, '<u2')[:width * height].reshape(height, width)
                    y10 = (luma.astype(np.uint32) + 32) >> 6
                else:
                    rgb = np.frombuffer(buf, dtype).reshape(height, width, 3).astype(np.uint32)
                    lum = (rgb[..., 0] * 2126 + rgb[..., 1] * 7152 + rgb[..., 2] * 722 + 5000) // 10000
                    y10 = 64 + (lum * 876 + top // 2) // top
                y = np.clip(y10, 64, 940).astype(np.uint16)
            yield y
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
            proc.stdout.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _y10_to_v210_be(y, width: int, height: int) -> bytes:
    """One key plane as an SWS holds it: big-endian v210, the key as Y, the
    colour at 512, each line padded to 128 bytes (`_v210_plane_size`)."""
    padded = ((width + 47) // 48) * 48
    Y = np.full((height, padded), 64, np.uint32)
    Y[:, :width] = y
    Y = Y.reshape(height, padded // 6, 6)
    C = np.full(Y.shape[:2], 512, np.uint32)
    w = np.stack([C | (Y[..., 0] << 10) | (C << 20),
                  Y[..., 1] | (C << 10) | (Y[..., 2] << 20),
                  C | (Y[..., 3] << 10) | (C << 20),
                  Y[..., 4] | (C << 10) | (Y[..., 5] << 20)], axis=2)
    return w.reshape(height, -1).astype('<u4').byteswap().tobytes()


def _sws_key_y10(path: str):
    """An SWS's own key, frame by frame, as Y (64 to 940)."""
    h = SWSHeader(path)
    n, ps = h.frame_count, h.plane_size
    with open_sws(path) as f:
        for i in range(n):
            _check_stop()
            f.seek(h.data_offset + ps * (n + i))
            raw = f.read(ps)
            if len(raw) != ps:
                raise ValueError(f"{os.path.basename(path)} is shorter than its header says")
            yield np.rint(_v210_plane_to_yuv(raw, h.width, h.height, 1)[0][..., 0]).astype(np.uint16)


def _eif_key_y10(path: str):
    """An EIF's own key, frame by frame (bits 29:20 of every word)."""
    h = EIFHeader(path)
    with open(path, 'rb') as f:
        f.seek(h.video_start)
        for _ in range(h.frame_count):
            _check_stop()
            words = np.frombuffer(f.read(3 * _EIF_UNIT_BYTES), '<u4').reshape(1080, 1920)
            yield ((words >> 20) & 0x3FF).astype(np.uint16)


def _sws_with_key(path: str, keys, work_dir: str, log=print) -> str:
    """A copy of the SWS at `path` in `work_dir`, same name, with `keys` (Y
    arrays, one a frame) as its key planes, or with no key when `keys` is
    None. Fill planes and sound are copied byte for byte; the header is the
    source's, its key and sound fields set for the new layout as
    `build_sws_header` sets them, and its planes starting at 512."""
    h = SWSHeader(path)
    n, ps = h.frame_count, h.plane_size
    if n == 0 or ps != _v210_plane_size(h.width, h.height):
        raise ValueError(f"{os.path.basename(path)}: its planes cannot be read safely "
                         f"(plane size {ps:,} for {h.width}×{h.height}).")
    stem = Path(h.parts[0]).parent.stem if h.parts else Path(path).stem
    with open_sws(path) as f:
        hdr = bytearray(f.read(SWS_HEADER_SIZE))
    tmp = os.path.join(work_dir, 'planes')
    os.makedirs(tmp, exist_ok=True)
    fill = os.path.join(tmp, 'fill.v210')
    _copy_range(path, h.data_offset, ps * n, fill)
    key = None
    if keys is not None:
        key = os.path.join(tmp, 'key.v210')
        with open(key, 'wb') as out:
            for y in keys:
                out.write(_y10_to_v210_be(y, h.width, h.height))
    audio = None
    if h.has_audio:
        audio = os.path.join(tmp, 'audio.raw')
        _copy_range(path, h.audio_offset, h.total_size - h.audio_offset, audio)
    audio_offset = SWS_HEADER_SIZE + ps * n * (2 if key else 1)
    total = audio_offset + (os.path.getsize(audio) if audio else 0)
    struct.pack_into('>I', hdr, OFF_DATA_START, SWS_HEADER_SIZE)
    struct.pack_into('>I', hdr, OFF_PLAY_CNT, n if key else 0)
    struct.pack_into('>I', hdr, 0x1B4, (ps * n + SWS_HEADER_SIZE) // 32 if key else 0)
    struct.pack_into('>I', hdr, 0x1CC, total & 0xFFFFFFFF)
    struct.pack_into('>I', hdr, OFF_AUD_OFF, audio_offset // 32 if audio else 0)
    out = os.path.join(work_dir, stem + '.SWS')
    write_sws(out, fill, key, bytes(hdr), split_fat32=_volume_is_fat(work_dir),
              frame_count=n, audio_raw=audio, log=lambda *a: None)
    shutil.rmtree(tmp, ignore_errors=True)
    return out


def _eif_with_key(path: str, keys, work_dir: str, log=print) -> str:
    """A copy of the EIF at `path` in `work_dir`, same name, with `keys` as
    its key, or solid (940, as Ignore key writes) when `keys` is None. Only
    bits 29:20 of each word change; its .eaf sound is copied beside it."""
    h = EIFHeader(path)
    out = os.path.join(work_dir, Path(path).name)
    mask = np.uint32(~(0x3FF << 20) & 0xFFFFFFFF)
    with open(path, 'rb') as f, open(out, 'wb') as o:
        o.write(f.read(h.video_start))
        for _ in range(h.frame_count):
            _check_stop()
            words = np.frombuffer(f.read(3 * _EIF_UNIT_BYTES), '<u4').reshape(1080, 1920)
            k = (next(keys).astype(np.uint32) if keys is not None
                 else np.uint32(940))
            o.write(((words & mask) | (k << 20)).astype('<u4').tobytes())
        shutil.copyfileobj(f, o, 16 * 1024 * 1024)
    eaf = eaf_path_for(path)
    if os.path.exists(eaf):
        shutil.copyfile(eaf, eaf_path_for(out))
    return out


_KEY_SLIP_MOST = 10


def _slip_key(key_path: str, key_files: Optional[list], offset: int, frames: int,
              work_dir: str, log=print):
    """Key slip (Mac 2.12.0, David 2026-11-15): the key moved `offset` whole
    frames against its fill, as a lossless copy of exactly `frames` frames.
    Later (+N): the first N frames have no key (black, fully see-through) and
    the key's last N frames are dropped; earlier (-N): its first N dropped and
    the last N black. The key's own picture format and colour labels are kept
    (FFV1): a lossy copy was measurably off (ProRes, up to 7 of 876, decision
    70). Returns (key_path, None) for the merge to read as a clip."""
    offset = int(offset)
    if abs(offset) > _KEY_SLIP_MOST:
        raise ValueError(f"A key can be slipped up to {_KEY_SLIP_MOST} frames either way.")
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    tmp = os.path.join(work_dir, 'slip-inputs')
    os.makedirs(tmp, exist_ok=True)
    args = _key_input_args(key_path, key_files, tmp)
    n = abs(offset)
    if offset > 0:
        vf = f'tpad=start={n}:start_mode=add:color=black,trim=end_frame={frames}'
    else:
        vf = (f'trim=start_frame={n},setpts=PTS-STARTPTS,'
              f'tpad=stop={n}:stop_mode=add:color=black,trim=end_frame={frames}')
    labels = [] if key_files or Path(key_path).suffix.lower() in _STILL_EXTS \
        else _colour_label_args(_first_video_stream(key_path))
    out = os.path.join(work_dir, 'SLIPPED_KEY.mkv')
    _run_ffmpeg([ffmpeg, '-y'] + args + ['-map', '0:v:0', '-an', '-sn', '-vf', vf, '-frames:v', str(frames),
                                         '-fps_mode', 'passthrough', '-c:v', 'ffv1', '-level', '3']
                + labels + [out], check=True)
    log(f"  Key slipped {offset:+d} frame{'s' if n != 1 else ''} "
        f"({'later' if offset > 0 else 'earlier'}); the fill does not move")
    return out, None


def merge_separate_key(kind: str, path: str, files: Optional[list],
                       key_path: str, key_files: Optional[list], work_dir: str,
                       log=print, key_offset: int = 0) -> dict:
    """The fill with the key merged in, written into `work_dir`, for the
    ordinary routes to convert. Returns {'path', 'files'} in the fill's terms:
    a sequence comes back as frames of the same names (keyed TGAs, or 16-bit
    PNGs for a 16-bit PNG fill), a still as one, a clip as a lossless keyed
    clip of the same name keeping its rate, field order, colour tag, pixel
    shape and sound. Refuses a key that does not fit (`separate_key_problem`):
    checked again here, as the files may have changed since they were chosen."""
    key_path, key_files = _key_from_alpha(key_path, key_files, work_dir)
    key_path = key_path or key_files[0]
    fill_info = (_desk_frames_info(kind, path) if kind in _DESK_KINDS
                 else separate_key_info(path, files))
    key_offset = int(key_offset or 0)
    key_info = separate_key_info(key_path, key_files)
    problem = separate_key_problem(fill_info, key_info)
    if problem:
        raise ValueError(problem)
    # Key slip (Mac 2.12.0): the key alone, shifted against the fill, before
    # the merge as ever. Offset 0 never comes here, so today's merge stands.
    if key_offset and key_info['frames'] > 1:
        key_path, key_files = _slip_key(key_path, key_files, key_offset, fill_info['frames'],
                                        work_dir, log)
    elif abs(int(key_offset)) > _KEY_SLIP_MOST:
        raise ValueError(f"A key can be slipped up to {_KEY_SLIP_MOST} frames either way.")
    if kind in _DESK_KINDS:
        keys = _key_y10(key_path, key_files, fill_info['frames'],
                        fill_info['width'], fill_info['height'])
        try:
            out = (_eif_with_key if kind == 'eif' else _sws_with_key)(path, keys, work_dir, log)
        finally:
            keys.close()
        log(f"  Key: {os.path.basename(key_path)} put into {os.path.basename(path)} "
            f"({fill_info['frames']} frames)")
        return {'path': out, 'files': None}
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    tmp = os.path.join(work_dir, 'inputs')
    os.makedirs(tmp, exist_ok=True)
    key_args = _key_input_args(key_path, key_files, tmp)

    if kind == 'clip':
        s = _first_video_stream(path)
        fmt = (s.get('pix_fmt') or '').replace('yuva', 'yuv')
        keyed = fmt.replace('yuv', 'yuva', 1)
        if fmt.startswith('yuv') and not fmt.startswith('yuvj') and keyed in _FFV1_KEYED:
            base = fmt
        elif any(t in fmt for t in ('rgb', 'bgr', 'gbr')):
            deep = any(t in fmt for t in ('48', '64', '10', '12', '14', '16'))
            base, keyed = ('gbrp16le', 'gbrap16le') if deep else ('gbrp', 'gbrap')
        else:
            base, keyed = 'yuv444p16le', 'yuva444p16le'
        rgb = base.startswith('gbrp')
        rate = s.get('r_frame_rate') or '25/1'
        num, den = (rate.split('/') + ['1'])[:2]
        sar = (s.get('sample_aspect_ratio') or '1:1').replace(':', '/')
        if sar.startswith('0'):
            sar = '1'
        order = s.get('field_order', 'progressive')
        setfield = (',setfield=tff' if order in ('tt', 'tb') else
                    ',setfield=bff' if order in ('bb', 'bt') else '')
        key_chain = _key_to_rgb(base == 'gbrp16le') if rgb else _key_to_yuv(base)
        # The key tagged as the fill is (range, matrix, primaries, transfer):
        # tagged differently, ffmpeg converts it to match before merging, and
        # black came out 64, not 0 (a fill tagged tv and BT.709, 2026-10-28).
        # Its values are already what we want.
        # All four, "unknown" where the fill has none: a fill with no range
        # label and a key labelled tv (Save Key's mattes are) had the key
        # squeezed again, 119 to 872 in the SWS (2026-10-29).
        tags = ':'.join(f'{opt}={s[field] if s.get(field) not in (None, "", "reserved") else "unknown"}'
                        for opt, field in (
            ('range', 'color_range'), ('colorspace', 'color_space'),
            ('color_primaries', 'color_primaries'), ('color_trc', 'color_transfer')))
        # The key's frame times counted in the fill's own frames (settb): a
        # still read at 25 fps put on a 50p fill had its times rounded to
        # 1/25 s, and the merge made one frame more than the fill (85 became
        # 86, a user's wipe, 2026-10-29).
        # The same pixel shape stated on both: a clip that records none (0:1)
        # left the fill unset and the key 1:1, and ffmpeg refused to merge
        # them (exit 234, 2026-10-28). Unset is square, so 1:1 is what it is.
        graph = (f'[0:v]setsar={sar},setpts=PTS-STARTPTS,format={base}[f];'
                 f'[1:v]setsar={sar},{_key_loop(key_path, key_files)}settb={den}/{num},setpts=N*{den}/({num}*TB),'
                 f'{key_chain}{",setparams=" + tags if tags else ""}[k];'
                 f'[f][k]{_key_planes(base, keyed)}{setfield}[v]')
        out = os.path.join(work_dir, Path(path).stem + '.mov')
        cmd = [ffmpeg, '-y', '-i', path] + key_args + [
            '-filter_complex', graph, '-map', '[v]', '-map', '0:a?',
            '-c:v', 'ffv1', '-level', '3',
            '-pix_fmt', 'bgra' if keyed == 'gbrap' else keyed,
            '-af', 'asetpts=PTS-STARTPTS', '-c:a', 'pcm_s24le']
        if setfield:
            cmd += ['-flags', '+ildct', '-field_order', 'tt' if 'tff' in setfield else 'bb']
        cmd += _colour_label_args(s) + ['-movflags', '+write_colr', out]
        _run_ffmpeg(cmd, check=True)
        log(f"  Key: {os.path.basename(key_path) if key_path else 'sequence'} merged into "
            f"{os.path.basename(path)} ({fill_info['frames']} frames)")
        return {'path': out, 'files': None}

    # A sequence or a still: frames of RGB, the key as their alpha.
    frames = list(files) if files else [path]
    first = frames[0]
    deep = first.lower().endswith('.png') and any(
        t in (_first_video_stream(first).get('pix_fmt') or '') for t in ('48', '64', '16'))
    if first.lower().endswith(('.tga', '.png')):
        fill_args = _tga_input_args(frames, os.path.join(tmp, 'fill'))
    else:
        fill_args = ['-i', first]
    base, keyed = ('gbrp16le', 'gbrap16le') if deep else ('gbrp', 'gbrap')
    graph = (f'[0:v]setsar=1,setpts=N/(25*TB),format={base}[f];'
             f'[1:v]setsar=1,{_key_loop(key_path, key_files)}settb=1/25,setpts=N/(25*TB),{_key_to_rgb(deep)}[k];'
             f'[f][k]{_key_planes(base, keyed)}[v]')
    # Written numbered into one folder, then renamed into another: renamed in
    # place, a fill named like the numbers would overwrite frames not yet moved.
    raw_dir, out_dir = os.path.join(work_dir, 'numbered'), os.path.join(work_dir, 'frames')
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    ext = '.png' if deep else '.tga'
    cmd = [ffmpeg, '-y'] + fill_args + key_args + [
        '-filter_complex', graph, '-map', '[v]', '-frames:v', str(len(frames)),
        '-pix_fmt', 'rgba64be' if deep else 'bgra']
    if not deep:
        cmd += ['-c:v', 'targa', '-rle', '0']
    cmd += ['-start_number', '0', os.path.join(raw_dir, f'%06d{ext}')]
    _run_ffmpeg(cmd, check=True)
    made = []
    for n, src in enumerate(frames):
        dst = os.path.join(out_dir, Path(src).stem + ext)
        os.rename(os.path.join(raw_dir, f'{n:06d}{ext}'), dst)
        made.append(dst)
    log(f"  Key merged into {len(made)} frame(s) of {Path(first).stem}")
    return {'path': made[0], 'files': made if files else None}


def strip_own_key(kind: str, path: str, files: Optional[list], work_dir: str,
                  log=print) -> dict:
    """The fill with its own key taken away, written into `work_dir`, for the
    ordinary routes to convert as a file that never had one (decision 68.3,
    Remove Key). The counterpart of `merge_separate_key`, and returns the same
    {'path', 'files'}: a sequence as frames of the same names (TGAs, or 16-bit
    PNGs for a 16-bit PNG fill), a still as one, a clip as a lossless clip of
    the same name keeping its rate, frame count, field order, colour tag,
    pixel shape and sound. The colour is untouched; only the key goes. An SWS
    comes back with no key plane, an EIF solid (key 940, as Ignore key writes
    one): the fill and sound byte for byte either way."""
    if kind in _DESK_KINDS:
        out = (_eif_with_key if kind == 'eif' else _sws_with_key)(path, None, work_dir, log)
        log(f"  Key removed from {os.path.basename(path)}")
        return {'path': out, 'files': None}
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    if kind == 'clip':
        s = _first_video_stream(path)
        fmt = s.get('pix_fmt') or ''
        if fmt.startswith('yuva') and fmt.replace('yuva', 'yuv', 1) in (
                'yuv420p', 'yuv422p', 'yuv444p', 'yuv420p9le', 'yuv422p9le', 'yuv444p9le',
                'yuv420p10le', 'yuv422p10le', 'yuv444p10le', 'yuv422p12le', 'yuv444p12le',
                'yuv420p16le', 'yuv422p16le', 'yuv444p16le'):
            base = fmt.replace('yuva', 'yuv', 1)
        elif any(t in fmt for t in ('rgb', 'bgr', 'gbr', 'argb', 'abgr')):
            deep = any(t in fmt for t in ('48', '64', '10', '12', '14', '16'))
            base = 'gbrp16le' if deep else 'bgr0'
        else:
            base = 'yuv444p16le'
        sar = (s.get('sample_aspect_ratio') or '1:1').replace(':', '/')
        if sar.startswith('0'):
            sar = '1'
        order = s.get('field_order', 'progressive')
        setfield = (',setfield=tff' if order in ('tt', 'tb') else
                    ',setfield=bff' if order in ('bb', 'bt') else '')
        out = os.path.join(work_dir, Path(path).stem + '.mov')
        cmd = [ffmpeg, '-y', '-i', path,
               '-vf', f'setsar={sar},setpts=PTS-STARTPTS,format={base}{setfield}',
               '-map', '0:v:0', '-map', '0:a?',
               '-c:v', 'ffv1', '-level', '3', '-pix_fmt', base,
               '-af', 'asetpts=PTS-STARTPTS', '-c:a', 'pcm_s24le']
        if setfield:
            cmd += ['-flags', '+ildct', '-field_order', 'tt' if 'tff' in setfield else 'bb']
        cmd += _colour_label_args(s) + ['-movflags', '+write_colr', out]
        _run_ffmpeg(cmd, check=True)
        log(f"  Key removed from {os.path.basename(path)}")
        return {'path': out, 'files': None}

    # A sequence or a still: the same frames in RGB, without their alpha.
    frames = list(files) if files else [path]
    first = frames[0]
    deep = first.lower().endswith('.png') and any(
        t in (_first_video_stream(first).get('pix_fmt') or '') for t in ('48', '64', '16'))
    tmp = os.path.join(work_dir, 'inputs')
    os.makedirs(tmp, exist_ok=True)
    if first.lower().endswith(('.tga', '.png')):
        fill_args = _tga_input_args(frames, os.path.join(tmp, 'fill'))
    else:
        fill_args = ['-i', first]
    raw_dir, out_dir = os.path.join(work_dir, 'numbered'), os.path.join(work_dir, 'frames')
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    ext = '.png' if deep else '.tga'
    cmd = [ffmpeg, '-y'] + fill_args + [
        '-vf', f'setsar=1,setpts=N/(25*TB),format={"gbrp16le" if deep else "gbrp"}',
        '-frames:v', str(len(frames)), '-pix_fmt', 'rgb48be' if deep else 'bgr24']
    if not deep:
        cmd += ['-c:v', 'targa', '-rle', '0']
    cmd += ['-start_number', '0', os.path.join(raw_dir, f'%06d{ext}')]
    _run_ffmpeg(cmd, check=True)
    made = []
    for n, src in enumerate(frames):
        dst = os.path.join(out_dir, Path(src).stem + ext)
        os.rename(os.path.join(raw_dir, f'{n:06d}{ext}'), dst)
        made.append(dst)
    log(f"  Key removed from {len(made)} frame(s) of {Path(first).stem}")
    return {'path': made[0], 'files': made if files else None}


def save_key(kind: str, path: str, files: Optional[list], out: str, base: str,
             key_path: Optional[str] = None, key_files: Optional[list] = None,
             log=print, _lossless: bool = False, key_offset: int = 0) -> dict:
    """The key a row will use, saved on its own as grey pictures (white
    solid, black clear): the form `merge_separate_key` reads a key in, so a
    saved key can be changed elsewhere and brought back (decision 68.3, Save
    Key As). The key is the fill's own, or `key_path` when one was chosen for
    the row (merged first, so it is the key exactly as it will be used).

    A sequence is written as the folder `out`, its frames named `base`_ and
    the fill's own frame numbers (TGAs, or 16-bit PNGs for 16-bit PNG
    frames); a still as the file `out` (TGA for a TGA, else PNG); a clip as a
    ProRes 422 HQ matte at `out`, keeping rate, frame count, field order and
    pixel shape. Returns {'path', 'frames'}. Nothing is ever written over."""
    if os.path.lexists(out):
        raise ValueError(f"{os.path.basename(out)} is already there.")
    work = tempfile.mkdtemp(prefix=work_prefix('key-'))
    try:
        if key_path:
            merged = merge_separate_key(kind, path, files, key_path, key_files, work, log=log,
                                        key_offset=key_offset)
            path, files = merged['path'], merged['files']
        ffmpeg = _get_ffmpeg_path('ffmpeg')
        if kind in _DESK_KINDS:
            return _save_desk_key(kind, path, out, ffmpeg, log)
        if kind == 'clip':
            if not get_video_info(path)['has_alpha']:
                raise ValueError(f"{os.path.basename(path)} has no key to save.")
            s = _first_video_stream(path)
            sar = (s.get('sample_aspect_ratio') or '1:1').replace(':', '/')
            if sar.startswith('0'):
                sar = '1'
            order = s.get('field_order', 'progressive')
            field = 'tff' if order in ('tt', 'tb') else 'bff' if order in ('bb', 'bt') else ''
            frames = _write_matte(_clip_alpha_y10(path), s['width'], s['height'],
                                  s.get('r_frame_rate') or '25/1', out, field, sar, _lossless)
            log(f"  Key saved: {os.path.basename(out)} ({frames} frames)")
            return {'path': out, 'frames': frames}

        frames = list(files) if files else [path]
        if not _frame_has_key(frames[0]):
            raise ValueError(f"{os.path.basename(frames[0])} has no key to save.")
        deep = frames[0].lower().endswith('.png') and any(
            t in (_first_video_stream(frames[0]).get('pix_fmt') or '') for t in ('48', '64', '16'))
        if files:
            os.makedirs(out)
            targets = []
            for n, src in enumerate(frames):
                digits = re.search(r'(\d+)$', Path(src).stem)
                number = digits.group(1) if digits else f'{n + 1:04d}'
                targets.append(os.path.join(out, f"{base}_{number}{'.png' if deep else '.tga'}"))
        else:
            targets = [out]
        for src, dst in zip(frames, targets):
            if deep:
                _run_ffmpeg([ffmpeg, '-y', '-i', src, '-vf', 'alphaextract,format=gray16be,format=rgb48be',
                             '-pix_fmt', 'rgb48be', dst], check=True)
            else:
                with _open_frame(src) as img:
                    a = img.convert('RGBA').getchannel('A')
                    Image.merge('RGB', (a, a, a)).save(dst)
        log(f"  Key saved: {os.path.basename(out)} ({len(targets)} frame(s))")
        return {'path': out, 'frames': len(targets)}
    except Exception:
        if os.path.isdir(out):
            shutil.rmtree(out, ignore_errors=True)
        elif os.path.isfile(out):
            os.remove(out)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _clip_alpha_y10(path: str):
    """A clip's own key, frame by frame, as Y (64 to 940): its alpha read at
    16 bits (exact from 8- and 12-bit alpha, measured 2026-10-29) and mapped
    here. ffmpeg's own grey-to-video conversion put a mid grey 2 of 876 high."""
    s = _first_video_stream(path)
    w, h = int(s['width']), int(s['height'])
    proc = subprocess.Popen([_get_ffmpeg_path('ffmpeg'), '-v', 'error', '-i', path, '-map', '0:v:0',
                             '-vf', 'alphaextract', '-f', 'rawvideo', '-pix_fmt', 'gray16le', '-'],
                            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while True:
            _check_stop()
            buf = proc.stdout.read(w * h * 2)
            if len(buf) < w * h * 2:
                break
            a = np.frombuffer(buf, '<u2').reshape(h, w).astype(np.uint32)
            yield (64 + (a * 876 + 32767) // 65535).astype(np.uint16)
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def _write_matte(keys, width: int, height: int, rate: str, out: str, field: str = '',
                 sar: str = '1', lossless: bool = False) -> int:
    """A key as a matte clip at `out`: each frame's Y (64 to 940) written as it
    is, the colour at 512, at `rate`, top or bottom field first when `field`
    says so. ProRes 422 HQ for Save Key As; lossless FFV1 for a working copy.
    Returns the frames written."""
    cmd = [_get_ffmpeg_path('ffmpeg'), '-v', 'error', '-y', '-f', 'rawvideo',
           '-pix_fmt', 'yuv422p10le', '-s', f'{width}x{height}', '-framerate', rate, '-i', '-',
           '-vf', f'setsar={sar},setparams=range=tv:colorspace=bt709:color_primaries=bt709:'
                  f'color_trc=bt709' + (f',setfield={field}' if field else ''),
           '-an'] + (['-c:v', 'ffv1', '-level', '3'] if lossless else
                     ['-c:v', 'prores_ks', '-profile:v', '3']) + [
           '-color_range', 'tv', '-colorspace', 'bt709', '-color_primaries', 'bt709',
           '-color_trc', 'bt709']
    if field:
        cmd += ['-flags', '+ildct+ilme', '-field_order', 'tt' if field == 'tff' else 'bb']
    cmd += [out]
    chroma = np.full((height, (width + 1) // 2), 512, '<u2').tobytes() * 2
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    n = 0
    try:
        for y in keys:
            proc.stdin.write(y.astype('<u2').tobytes() + chroma)
            n += 1
        proc.stdin.close()
        err = proc.stderr.read()
        if proc.wait() != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, None, err)
    finally:
        keys.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if n == 0:
        raise ValueError(f"{os.path.basename(out)}: no frames to save.")
    return n


def _save_desk_key(kind: str, path: str, out: str, ffmpeg: str, log=print) -> dict:
    """An SWS's or EIF's key as a ProRes 422 HQ matte at `out`: its key values
    written as Y unchanged (they are already 64 to 940), at the file's rate
    and, for an interlaced SWS, top field first."""
    if kind == 'sws':
        h = SWSHeader(path)
        if not h.has_key:
            raise ValueError(f"{os.path.basename(path)} has no key to save.")
        width, height, fps, field = h.width, h.height, h.fps, 'tff' if 'i' in h.standard else ''
        keys = _sws_key_y10(path)
    else:
        h = EIFHeader(path)
        width, height, fps, field = 1920, 1080, h.fps, ''
        keys = _eif_key_y10(path)
    n = _write_matte(keys, width, height, _fps_expr(fps), out, field)
    log(f"  Key saved: {os.path.basename(out)} ({n} frames)")
    return {'path': out, 'frames': n}


def convert_tga_sequence(tga_files: list, file_number: int, dest_dir: str,
                         video_standard: str = '1080i50',
                         split_fat32: bool = True,
                         delete_source: bool = False,
                         log=print,
                         ignore_alpha: bool = False,
                         auto_play: bool = False,
                         loop_play: bool = False,
                         write_log: bool = True,
                         source_interlaced: bool = False,
                         _vf_override: str = None,
                         clip_name_override: str = None,
                         _audio_stereo24=None,
                         sound_file: str = None,
                         clear_frames: str = None,
                         source_rate: str = None,
                         description: str = None,
                         desk_description: str = None,
                         lut: dict = None):
    """Convert a numbered TGA sequence into a single multi-frame .SWS clip.

    description: the name a Kahuna lists (`_sws_clip_name`); empty, the
    sequence's own name (`_sequence_name`), as the list shows it.
    desk_description: what a Kahuna shows as Description (0x020, 32; Swift
    decision 71); empty, the row's own name without its ending (`_sws_names`).

    source_rate (decision 67, the TGA rate): how many TGAs make one second.
    'field' (50 for a 50Hz desk): woven in pairs for an interlaced standard, one
    per frame for a progressive one; the old source_interlaced=False.
    'interlaced' (25i): each TGA holds two fields; source_interlaced=True.
    'frame' (25p): each TGA is one whole picture: one per frame for an
    interlaced standard (PsF) or a 25/29.97/30p one, each TGA twice for a
    50/59.94/60p one. None: from source_interlaced, as before.

    sound_file: a sound to go with the sequence, as Kahuna Manager's Add
    Audio does (David, 2026-10-11). Kept at its own length (_write_sws_sound).

    _audio_stereo24: internal - sound already decoded, as 24-bit left/right.
    A TGA sequence has none of its own.

    clip_name_override: use this as the output header's clip name instead of the
    first frame's stem. Needed for SWS→SWS, where the intermediate frames are named
    0001.tga etc. and would otherwise overwrite the source's real clip name.
    """

    log(f"Converting TGA sequence: {len(tga_files)} frames → {file_number}.SWS")
    if sound_file:
        _audio_stereo24 = _sound_file_stereo24(sound_file, log)
    info = get_video_info(tga_files[0])
    w, h = info['width'], info['height']
    has_alpha = info['has_alpha'] and not ignore_alpha

    _interlaced_standards = {'1080i50', '1080i5994', '1080i60'}
    if source_rate is None:
        source_rate = 'interlaced' if source_interlaced else 'field'
    source_interlaced = source_rate == 'interlaced'
    whole_frames = source_rate == 'frame'
    if whole_frames and video_standard not in _interlaced_standards \
            and FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]] > 30.0:
        # 25p TGAs for a 50p desk: each shown twice, exactly as if every TGA
        # were there two times (the proven one-TGA-per-frame route).
        tga_files = [f for f in sorted(tga_files) for _ in (0, 1)]
        log(f"  25p TGAs for {video_standard}: each shown twice")
    frame_count = len(tga_files)
    # p→i: field-weave progressive frames into interlaced output
    do_p_to_i = video_standard in _interlaced_standards and source_rate == 'field'
    # i→p: source is interlaced (25/29.97/30fps) but target is progressive (50/59.94/60fps)
    #       deinterlace with yadif (send_field) — one interlaced frame yields two progressive fields
    do_i_to_p = source_interlaced and video_standard not in _interlaced_standards

    if _vf_override is not None:
        vf_tinterlace = _vf_override
        do_i_to_p = False   # suppress frame duplication in concat file
    elif do_p_to_i:
        # Raw TGA piles carry no frame rate, so we cannot rate-check them the way the
        # clip/SWS paths do (via _p_to_i_field_map). A progressive TGA sequence bound
        # for an interlaced standard is deliberately assumed to be a double-rate field
        # stream (e.g. 50 frames → 25 interlaced) and weaved. Same-rate 25p TGA renders
        # are a parked case (no UI to declare their rate yet). Note: the SWS→SWS path
        # does NOT reach here for its weave — it passes an explicit _vf_override above,
        # already rate-checked against the source SWS header's fps.
        vf_tinterlace = 'tinterlace=mode=interleave_top'
        log(f"  Progressive→interlaced (TFF): {frame_count} frames → {frame_count // 2} frames")
        if frame_count < 2:
            vf_tinterlace = None
            log("  A single frame - kept as it is (nothing to weave)")
    elif do_i_to_p and FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]] <= 30.0:
        # Decision B (David, 2026-10-08): a progressive standard at the FRAME rate
        # (25/29.97/30p) gets one deinterlaced frame per interlaced frame. Splitting
        # into fields here doubled the frames and played at half speed.
        vf_tinterlace = 'yadif=mode=send_frame:parity=tff'
        do_i_to_p = False
        log(f"  Interlaced→progressive (yadif, one frame each, TFF): {frame_count} frames")
    elif do_i_to_p:
        # Deinterlace with yadif (send_field, TFF per SMPTE 274M). Concat frames carry no
        # field metadata, so parity is set explicitly. yadif doubles the frame count the
        # correct way — no frame duplication (matches the EIF and SWS→SWS i→p paths).
        vf_tinterlace = 'yadif=mode=send_field:parity=tff'
        do_i_to_p = False   # yadif handles the doubling; do not duplicate frames in concat
        log(f"  Interlaced→progressive (yadif, TFF): {frame_count} frames → {frame_count * 2} frames")
    elif source_interlaced and video_standard in _interlaced_standards:
        vf_tinterlace = None
        log(f"  Source frames already interlaced — passing through as {video_standard}")
    elif whole_frames and video_standard in _interlaced_standards:
        vf_tinterlace = None
        log(f"  25p TGAs: each kept whole (PsF) as {video_standard}")
    else:
        vf_tinterlace = None

    with _work_folder() as tmp:
        # Numbered links to the frames, read as TGA explicitly. Letting ffmpeg
        # probe each file let a frame of solid dark grey (byte 9) be read as
        # CD+G graphics (2026-10-08). Same order and 25fps timing as before.
        tga_input = _tga_input_args(sorted(tga_files), tmp)

        fill_raw = os.path.join(tmp, 'fill.v210')
        ffmpeg = _get_ffmpeg_path('ffmpeg')
        # Decision G (David, 2026-10-08): every SWS is 1920x1080. Scaled ahead of
        # any interlace filter, one field at a time for interlaced frames.
        scale_vf = ''
        if (w, h) != (1920, 1080):
            # Decision 68.2: a sequence that is not 16:9 is centred at its own
            # size (a graphic, as Kahuna Manager places it), not stretched.
            fit = _fit_on_frame(w, h, whole=True)
            if fit:
                scale_vf = _fit_filter(fit, source_interlaced)
                log(f"  {w}×{h} is not 16:9: placed at {fit[0]}×{fit[1]}, centred in 1920×1080")
            else:
                scale_vf = 'scale=1920:1080' + (':interl=1' if source_interlaced else '')
                log(f"  Scaling {w}×{h} → 1920×1080")
        fill_vf = ','.join(f for f in (scale_vf, vf_tinterlace) if f)
        cmd = [ffmpeg, '-y'] + tga_input
        if fill_vf:
            cmd += ['-vf', fill_vf]
        if not vf_tinterlace and not do_i_to_p:
            cmd += ['-frames:v', str(frame_count)]
        # BT.709 stated (2026-11-14): with no matrix named ffmpeg converted the
        # frames' RGB with SD's BT.601, so a sequence's saturated colours were
        # shifted on a Kahuna (pure red 324 where BT.709 is 250); the same
        # frames to K-Frame EIF were right. Neutrals were never affected.
        cmd += ['-colorspace', 'bt709', '-color_range', 'tv']
        lutc = _lut_for(lut, log)
        if lutc:
            # Decision 78: through the LUT at 16-bit 4:4:4.
            _fill_through_lut(cmd, fill_raw, 1920 if scale_vf else w, 1080 if scale_vf else h, *lutc)
        else:
            cmd += ['-f', 'rawvideo', '-vcodec', 'v210', fill_raw]
            _run_ffmpeg(cmd, check=True)

        # Key/alpha
        actual_key = None
        if ignore_alpha:
            # No key plane written at all -- matches K-Watch behaviour
            actual_key = None
        elif has_alpha:
            key_raw = os.path.join(tmp, 'key.v210')
            vf_key1 = 'alphaextract,format=yuv420p,colorspace=bt709,scale=out_range=tv'
            vf_key2 = 'alphaextract'
            if scale_vf:
                vf_key1 += f',{scale_vf}'
                # As in convert_to_v210: a resize skips ffmpeg's own conversion
                # to legal range, so state it (Fable pass, 2026-10-08).
                vf_key2 += f',{scale_vf},format=gray,scale=out_range=tv,format=yuv420p'
            if vf_tinterlace:
                vf_key1 += f',{vf_tinterlace}'
                vf_key2 += f',{vf_tinterlace}'
            cmd_key = [ffmpeg, '-y'] + tga_input + [
                       '-vf', vf_key1,
                       '-f', 'rawvideo', '-vcodec', 'v210', key_raw]
            result = _run_ffmpeg(cmd_key)
            if result.returncode != 0 or not os.path.exists(key_raw) or os.path.getsize(key_raw) == 0:
                cmd_key = [ffmpeg, '-y'] + tga_input + [
                           '-vf', vf_key2,
                           '-f', 'rawvideo', '-vcodec', 'v210', key_raw]
                _run_ffmpeg(cmd_key, check=True)
            _byteswap_v210(key_raw)
            actual_key = key_raw
        else:
            # No alpha in the source means no key to write. MacHuna used to
            # generate a flat plane here, copying K-Watch. Confirmed on a live
            # Kahuna 2026-09-18: that plane loads as a black key and keys out
            # to nothing - never usable, and it doubled the file size for
            # nothing. A key plane is written
            # only when there is a real key. See DEVELOPMENT_NOTES "White Key".
            actual_key = None

        _byteswap_v210(fill_raw)

        # Derive actual output frame count from file size — reliable after tinterlace.
        if scale_vf:
            w, h = 1920, 1080
        plane_size         = _v210_plane_size(w, h)
        output_frame_count = os.path.getsize(fill_raw) // plane_size
        if output_frame_count == 0:
            raise ValueError("The TGA sequence produced no frames, so nothing was written.")
        log(f"  plane_size: {plane_size:,}  output frames: {output_frame_count}")
        output_frame_count += _add_clear_planes(fill_raw, actual_key, w, h, clear_frames, log)
        # The sequence's name: until item 10 it was the first frame's
        # ("PROMO3_60_0001", listed as "PROMO3_60_000"; "0001" for frames
        # numbered only).
        first_stem = Path(tga_files[0]).stem
        numbered = _GENERIC_TGA_RE.match(first_stem)
        clip_name, desk_desc = _sws_names(description, desk_description,
                                          clip_name_override or _sequence_name(
            numbered.group(1) if numbered else first_stem, tga_files[0]))
        log(f"  clip name: {clip_name}   key: {'yes' if actual_key is not None else 'none'}")

        out_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
        _audio_stereo24 = _delay_sound(_audio_stereo24, out_fps, clear_frames)
        audio_raw = audio_samples = None
        if _audio_stereo24 is not None and len(_audio_stereo24):
            audio_raw = os.path.join(tmp, 'audio.pcm')
            audio_samples = _write_sws_sound(audio_raw, _audio_stereo24)
            log(f"  Sound: {audio_samples / EAF_SAMPLE_RATE:.2f}s, picture: "
                f"{output_frame_count / out_fps:.2f}s")

        hdr = build_sws_header(
            source_filename=desk_desc,
            clip_name=clip_name,
            width=w, height=h,
            frame_count=output_frame_count,
            plane_size=plane_size,
            video_standard=video_standard,
            is_still=False,
            fps=out_fps,
            has_audio=audio_raw is not None,
            has_key=(actual_key is not None),
            auto_play=auto_play,
            loop_play=loop_play,
            audio_samples=audio_samples,
        )

        dest_path = os.path.join(dest_dir, f"{file_number}.SWS")
        write_sws(dest_path, fill_raw, actual_key, hdr, split_fat32,
                  frame_count=output_frame_count, audio_raw=audio_raw, log=log)

    if delete_source:
        for f in tga_files:
            os.remove(f)

    log(f"  Done → {dest_path}")

    if write_log:
        first_name = Path(tga_files[0]).stem
        seq_id = first_name.split('_')[0] if '_' in first_name else first_name
        date_str = datetime.now().strftime('%d-%m-%Y')
        log_filename = f"MacHuna_Log_{file_number}_{seq_id}_{date_str}.txt"
        log_path = os.path.join(dest_dir, log_filename)
        try:
            with open(log_path, 'w', encoding='utf-8') as lf:
                lf.write(f"MacHuna Conversion Log\n")
                lf.write(f"{'=' * 40}\n")
                lf.write(f"Date: {datetime.now().strftime('%d %b %Y')}\n")
                lf.write(f"Standard: {video_standard}\n")
                lf.write(f"{'=' * 40}\n\n")
                lf.write(f"{file_number:4d}  {seq_id}  [OK]\n")
            log(f"  Conversion log saved: {log_filename}")
        except Exception as e:
            log(f"  Could not write log file: {e}")

    return dest_path



def _copy_range(src_path: str, offset: int, length: int, dst_path: str):
    """Copy length bytes from offset in src_path to a new file, in chunks."""
    with open_sws(src_path) as f, open(dst_path, 'wb') as out:
        f.seek(offset)
        left = length
        while left:
            chunk = f.read(min(left, 64 * 1024 * 1024))
            if not chunk:
                raise ValueError(f"{os.path.basename(src_path)} is shorter than its header says")
            out.write(chunk)
            left -= len(chunk)


def _weave_v210(path: str, plane_size: int, height: int, field_order: str = 'TFF') -> int:
    """Weave pairs of progressive v210 frames into interlaced ones, losslessly:
    each v210 line stands alone, so the lines are copied as they are. TFF takes
    the even lines from the first frame of each pair and the odd lines from the
    second, exactly as ffmpeg's tinterlace=interleave_top (checked 2026-10-08);
    BFF the other way. An odd last frame is dropped. Returns the frame count."""
    n_out = (os.path.getsize(path) // plane_size) // 2
    stride = plane_size // height
    tmp = path + '.weave'
    with open(path, 'rb') as f, open(tmp, 'wb') as out:
        for k in range(n_out):
            f.seek(2 * k * plane_size)
            a = np.frombuffer(f.read(plane_size), np.uint8).reshape(height, stride)
            b = np.frombuffer(f.read(plane_size), np.uint8).reshape(height, stride)
            o = a.copy()
            if field_order == 'BFF':
                o[0::2] = b[0::2]
            else:
                o[1::2] = b[1::2]
            out.write(o.tobytes())
    os.replace(tmp, path)
    return n_out


def _v210_through_ffmpeg(path: str, width: int, height: int, fps: float, vf: str):
    """Run a raw big-endian v210 file through an ffmpeg filter and back,
    10-bit 4:2:2 all the way: ffmpeg reads v210 itself, so nothing passes
    through 8-bit or RGB."""
    out = path + '.ff'
    _byteswap_v210(path)                    # ffmpeg's v210 is little-endian
    _run_ffmpeg([_get_ffmpeg_path('ffmpeg'), '-y', '-f', 'v210',
                 '-video_size', f'{width}x{height}', '-framerate', _fps_expr(fps),
                 '-i', path, '-vf', vf, '-f', 'rawvideo', '-c:v', 'v210', out], check=True)
    _byteswap_v210(out)
    os.replace(out, path)


def convert_sws_to_sws(sws_path: str, file_number: int, dest_dir: str,
                       video_standard: str, split_fat32: bool = True, log=print,
                       ignore_alpha: bool = False, auto_play: bool = False,
                       loop_play: bool = False, include_audio: bool = True,
                       sound_file: str = None, clear_frames: str = None,
                       description: str = None,
                       desk_description: str = None,
                       lut: dict = None) -> str:
    """Re-encode an SWS to another standard, keeping its audio.

    lut: a LUT for the fill (Swift decision 78), applied after the picture's
    other steps (scale, deinterlace, weave, frame picking); the key never.

    description: the name a Kahuna lists (`_sws_clip_name`); empty, the file's.
    desk_description: what a Kahuna shows as Description (0x020, 32; Swift
    decision 71); empty, the row's own name without its ending (`_sws_names`).

    sound_file: a sound to carry instead of the SWS's own (2026-10-11). Either
    way the sound keeps its own length (_write_sws_sound).

    The routing was written out twice - in the Tk GUI and in MacHuna 2.0's
    bridge - and both dropped the audio. It lives here now, once (2026-10-08).
    The duration is kept on every route (a rate change is converted, decision
    A), so the source's programme audio carries across unchanged.

    Decision K (David, 2026-10-08): 10-bit throughout. The planes are taken
    from the source as they are. A passthrough, a frame pick (decision H) and a
    weave copy the source's own bytes; deinterlacing and scaling a source that
    is not 1920x1080 run ffmpeg on the v210 itself. It used to go through 8-bit
    TGAs, which lost precision and clipped colours RGB cannot hold.
    """
    src = HulaSWSHeader(sws_path)
    src_interlaced = 'i' in src.standard
    out_interlaced = 'i' in video_standard
    out_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
    same_rate = abs(src.fps - out_fps) < 0.01
    stem = Path(sws_path).stem
    n = src.frame_count
    if n == 0:
        raise ValueError(f"{Path(sws_path).name} holds no frames")
    if src.plane_size != _v210_plane_size(src.width, src.height):
        # Lines are read at the standard 128-byte v210 stride; another plane
        # size would be mis-read and lose frames silently (third review).
        raise ValueError(f"{Path(sws_path).name}: its header plane size ({src.plane_size:,}) is "
                         f"not the v210 size for {src.width}×{src.height}, so it cannot be read safely.")
    # Follow the source's key state; ignore_alpha drops it.
    keep_key = src.has_key and not ignore_alpha

    # Decide the route (and refuse what cannot be done) before any work.
    if src_interlaced and out_interlaced:
        # Already woven. Weaving again halved the clip and mixed fields from
        # different frames (matrix + review, 2026-10-08). Same rate passes
        # through; another interlaced rate is a field-rate standards
        # conversion, refused as progressive-to-interlaced is.
        if not same_rate and not _family_note(src.fps, out_fps):
            raise ValueError(
                f"{Path(sws_path).name} is {src.standard} and cannot become "
                f"{video_standard}: MacHuna does not convert one interlaced rate "
                f"to another. Convert the source to the target rate first.")
        route = 'passthrough'
        log(f"  {stem}: {src.standard} → {video_standard} (interlaced, passed through)")
        if not same_rate:
            log(_family_note(src.fps, out_fps))
    elif src_interlaced:
        route = 'deinterlace'
        log(f"  {stem}: {src.standard} → {video_standard} (interlaced→progressive via yadif)")
    elif out_interlaced:
        # Weave only if the source runs at the field rate; at the frame rate
        # each frame is kept whole (PsF, decision 67); any other rate is
        # refused, not doubled.
        if _p_to_i_field_map(src.fps, video_standard) == '':
            route = 'passthrough'
            if _family_note(src.fps, out_fps):
                log(_family_note(src.fps, out_fps))
            log(f"  {stem}: {src.standard} → {video_standard} (each frame kept whole: PsF)")
        else:
            if _family_note(src.fps / 2, out_fps):
                log(_family_note(src.fps / 2, out_fps))
            route = 'weave' if n >= 2 else 'passthrough'
            log(f"  {stem}: {src.standard} → {video_standard} (progressive→interlaced TFF)"
                if n >= 2 else f"  {stem}: a single frame - kept as it is (nothing to weave)")
    elif not same_rate:
        route = 'pick'
    else:
        route = 'passthrough'
        log(f"  {stem}: {src.standard} → {video_standard} (passthrough)")

    if sound_file:
        stereo = _sound_file_stereo24(sound_file, log)
    else:
        stereo = _sws_stereo24(sws_path) if include_audio else None
    W, H = src.width, src.height
    with _work_folder() as tmp:
        fill = os.path.join(tmp, 'fill.v210')
        key  = os.path.join(tmp, 'key.v210') if keep_key else None
        _copy_range(sws_path, src.data_offset, src.plane_size * n, fill)
        if key:
            _copy_range(sws_path, src.data_offset + src.plane_size * n, src.plane_size * n, key)
        planes = [p for p in (fill, key) if p]

        # Decision G: every SWS is 1920x1080. A source that is not is scaled
        # in 10-bit - a field at a time if it is interlaced and stays so; one
        # being deinterlaced is scaled after yadif, as a progressive picture.
        rescale = (W, H) != (1920, 1080)
        if rescale and route != 'deinterlace':
            for p in planes:
                _v210_through_ffmpeg(p, W, H, src.fps,
                                     'scale=1920:1080' + (':interl=1' if src_interlaced else ''))
            log(f"  Scaling {W}×{H} → 1920×1080")
            W, H = 1920, 1080
        plane_size = _v210_plane_size(W, H)

        rate = src.fps    # the rate of the frames in hand
        if route == 'passthrough' and _family_note(src.fps, out_fps):
            rate = out_fps    # 59.94 <-> 60: frames go through untouched
        if route == 'deinterlace':
            vf, rate, _t = _i_to_p_plan(src.fps, video_standard, parity='tff')
            if rescale:
                vf += ',scale=1920:1080'
            for p in planes:
                _v210_through_ffmpeg(p, W, H, src.fps, vf)
            if rescale:
                log(f"  Scaling {W}×{H} → 1920×1080")
                W, H = 1920, 1080
                plane_size = _v210_plane_size(W, H)
            if abs(rate - out_fps) <= 0.5:   # 59.94 and 60 are one family
                rate = out_fps
        elif route == 'weave':
            for p in planes:
                _weave_v210(p, plane_size, H)
            rate = out_fps

        count = os.path.getsize(fill) // plane_size
        if abs(rate - out_fps) >= 0.01 and count:
            index = _pick_frames(count, rate, out_fps)
            for p in planes:
                _remap_v210(p, plane_size, index)
            if route == 'pick':
                log(f"  {stem}: {src.standard} → {video_standard} (frame rate {src.fps:g} → "
                    f"{out_fps:g}: {count} → {len(index)} frames, duration kept)")
            count = len(index)
        if count == 0:
            raise ValueError(f"{Path(sws_path).name}: the conversion produced no frames, "
                             f"so nothing was written.")
        lutc = _lut_for(lut, log)
        if lutc:
            log(_LUT_422_NOTE)
            _lut_v210_file(fill, W, H, *lutc)
        count += _add_clear_planes(fill, key, W, H, clear_frames, log)
        stereo = _delay_sound(stereo, out_fps, clear_frames)

        audio_raw = audio_samples = None
        if stereo is not None and len(stereo):
            audio_raw = os.path.join(tmp, 'audio.pcm')
            audio_samples = _write_sws_sound(audio_raw, stereo)
            log(f"  {stem}: sound {audio_samples / EAF_SAMPLE_RATE:.2f}s, "
                f"picture {count / out_fps:.2f}s")
        # An SWS keeps its own Name and Description unless others are typed
        # (Swift decision 71); until 2.9.1 it was named by its number.
        own_name, own_desc = sws_desk_fields(sws_path)
        clip_name, desk_desc = _sws_names(description, desk_description, own_desc or stem, own_name)
        log(f"  clip name: {clip_name}   key: {'yes' if key else 'none'}   frames: {count}")
        hdr = build_sws_header(
            source_filename=desk_desc,
            clip_name=clip_name,
            width=W, height=H,
            frame_count=count,
            plane_size=plane_size,
            video_standard=video_standard,
            is_still=False,
            fps=out_fps,
            has_audio=audio_raw is not None,
            has_key=key is not None,
            auto_play=auto_play,
            loop_play=loop_play,
            audio_samples=audio_samples,
        )
        dest_path = os.path.join(dest_dir, f"{file_number}.SWS")
        write_sws(dest_path, fill, key, hdr, split_fat32,
                  frame_count=count, audio_raw=audio_raw, log=log)
    log(f"  Done → {dest_path}")
    return dest_path


# ─────────────────────────────────────────────────────────────
#  EIF output converters
# ─────────────────────────────────────────────────────────────

_EIF_HDR_SIZE   = 18260       # = 0x4754 = video_start
_EIF_UNIT_ROWS  = 360         # rows per unit
_EIF_UNIT_COLS  = 1920        # columns (fixed for EIF)
_EIF_UNIT_BYTES = 2_764_800   # 360 rows × 1920 px × 4 bytes/px
_EIF_PLANE_SIZE = 5_529_600   # v210 frame bytes at 1920×1080

# 40-byte extension block inside audio strl LIST (identical in all real EIF files).
# Contains audio format info (48kHz/16-bit/stereo) followed by 'JUNK' FOURCC.
_EIF_AUDIO_EXT = bytes.fromhex(
    '0100000080bb000000ee0200040010004c495354'
    'c4f365006d6f766900000000008000004a554e4b'
)


_FAT_LARGEST_FILE = 0xFFFFFFFF     # 4 GB less one byte


def _volume_is_fat(path: str) -> bool:
    """Is `path` (or the folder it will be made in) on a FAT drive - FAT32,
    FAT16 or FAT12, which hold no file over 4 GB? exFAT is not FAT here.

    Asked of the file system itself (macOS statfs, Windows
    GetVolumeInformationW), never guessed from a name. False when it cannot
    tell; a write past 4 GB would then fail on its own."""
    p = os.path.abspath(path)
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    try:
        import ctypes
        if sys.platform == 'darwin':
            buf = ctypes.create_string_buffer(2400)      # struct statfs (64-bit), with room
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.statfs(os.fsencode(p), buf) != 0:
                return False
            # f_fstypename[16] follows 72 bytes of counts and ids
            return buf.raw[72:88].split(b'\0')[0].decode() == 'msdos'
        if sys.platform == 'win32':
            k32 = ctypes.windll.kernel32
            root = ctypes.create_unicode_buffer(261)
            if not k32.GetVolumePathNameW(p, root, 261):
                return False
            name = ctypes.create_unicode_buffer(261)
            if not k32.GetVolumeInformationW(root, None, 0, None, None, None, name, 261):
                return False
            return name.value.upper() in ('FAT', 'FAT12', 'FAT16', 'FAT32')
    except Exception:
        return False
    return False


def _eif_description(description, fallback: str) -> str:
    """The clip name an EIF carries, which a K-Frame shows as its description:
    the typed description if there is one, else the file name (as it always
    was), in capitals and at most 31 characters. A K-Frame user asked to type
    a shorter one than a long source name (2026-10-27)."""
    text = (description or '').strip() or fallback
    return text[:31].upper()


def _build_eif_header(clip_name: str, frame_count: int, fps: float,
                       has_audio: bool = False, dest_dir: str = None) -> bytes:
    """Build 18260-byte EIF file header (Grass Valley K-Frame format).

    Confirmed on a live K-Frame on 2026-10-07, at 50fps and (with the 0x064
    rate-code fix) at 25fps/50i, with and without an .eaf.
    """
    is_25  = abs(fps - 25.0) <= abs(fps - 50.0)
    dur_us = 40000 if is_25 else 20000
    fps_i  = 25    if is_25 else 50
    # 0x060 bit 2 announces a companion .eaf: 0x07 with one, 0x03 without, in
    # every desk-made file. Was set by frame rate, which held only because the
    # 50fps references happened to have no audio. Desk session 2026-10-07.
    flags  = 0x07  if has_audio else 0x03
    unk064 = 0x84  if is_25 else 0xA4
    # 8-byte movi chunk identifier (fps-dependent, confirmed from real EIF files)
    movi_tag = b'RIFFRIFF' if is_25 else b'\x00\x02\x01\x04\x00\x02\x01\x04'

    video_end = _EIF_HDR_SIZE + frame_count * 3 * _EIF_UNIT_BYTES
    if video_end > _FAT_LARGEST_FILE and dest_dir and _volume_is_fat(dest_dir):
        # A FAT drive cannot hold a file over 4 GB, so an EIF there can be at
        # most this many 1080 frames. Off FAT there is no limit: a K-Frame
        # exported a 1440-frame, 11.9 GB clip to exFAT and played it back to
        # the end (David, 2026-10-20). Refused before anything is written.
        most = (_FAT_LARGEST_FILE - _EIF_HDR_SIZE) // (3 * _EIF_UNIT_BYTES)
        raise ValueError(
            f"This clip is {frame_count:,} frames, too long for an EIF on a FAT32 drive: "
            f"FAT32 holds files up to 4 GB, which is {most} frames (about {most / 50:.1f} "
            f"seconds at 50fps, {most / 25:.1f} at 25). Use an exFAT stick, which a K-Frame "
            f"reads, or QuickTime MOV. Nothing was written.")

    buf = bytearray(_EIF_HDR_SIZE)

    # ── EIF-specific metadata section (0x000–0x0DB) ──
    struct.pack_into('<I', buf, 0x000, 0x0004A5EB)          # magic
    name_b = clip_name.encode('ascii', errors='replace')[:31]
    buf[0x004:0x004 + len(name_b)] = name_b                 # clip name
    struct.pack_into('<I', buf, 0x060, flags)
    # Rate code: 0x10484 at 25fps, 0x104A4 at 50fps in every desk-made file.
    # Was 0x104A4 | unk064, and 0xA4 | 0x84 == 0xA4, so 25fps clips carried the
    # 50fps code and played too fast on a K-Frame (desk session 2026-10-07).
    struct.pack_into('<I', buf, 0x064, 0x00010400 | unk064)
    struct.pack_into('<I', buf, 0x06C, frame_count)
    struct.pack_into('<I', buf, 0x070, _EIF_HDR_SIZE)        # video_start
    # 32 bits: past 4 GB it WRAPS, exactly as a K-Frame writes it (its own
    # 11.9 GB export, 2026-10-20). No reader uses it; they go by 0x06C.
    struct.pack_into('<I', buf, 0x080, video_end & 0xFFFFFFFF)
    struct.pack_into('<I', buf, 0x0A8, 0x002D0050)           # thumbnail 80×45
    struct.pack_into('<I', buf, 0x0AC, 1)                    # thumbnail frame count
    struct.pack_into('<I', buf, 0x0B0, 0x00010000)
    struct.pack_into('<I', buf, 0x0B4, 0x000000DC)           # AVI RIFF start = 220

    # ── Embedded AVI RIFF (0x0DC–0x4753) ──
    # RIFF header — size field left as 0 (K-Frame uses EIF fields directly)
    buf[0x0DC:0x0E4] = b'RIFF\x00\x00\x00\x00'
    buf[0x0E4:0x0E8] = b'AVI '

    # hdrl LIST: size 0x138 = 312
    buf[0x0E8:0x0EC] = b'LIST'
    struct.pack_into('<I', buf, 0x0EC, 0x138)
    buf[0x0F0:0x0F4] = b'hdrl'

    # avih chunk (56 bytes)
    buf[0x0F4:0x0F8] = b'avih'
    struct.pack_into('<I', buf, 0x0F8, 56)
    struct.pack_into('<I', buf, 0x0FC, dur_us)               # dwMicroSecPerFrame
    struct.pack_into('<I', buf, 0x100, 0x000C9450)           # dwMaxBytesPerSec
    struct.pack_into('<I', buf, 0x108, 0x00000810)           # dwFlags
    struct.pack_into('<I', buf, 0x10C, 1)                    # dwTotalFrames
    struct.pack_into('<I', buf, 0x114, 2)                    # dwStreams
    struct.pack_into('<I', buf, 0x118, 0x0015CD68)           # dwSuggestedBufferSize
    struct.pack_into('<I', buf, 0x11C, 80)                   # dwWidth
    struct.pack_into('<I', buf, 0x120, 45)                   # dwHeight

    # Video strl LIST: size 0x74 = 116
    buf[0x134:0x138] = b'LIST'
    struct.pack_into('<I', buf, 0x138, 0x74)
    buf[0x13C:0x140] = b'strl'
    buf[0x140:0x144] = b'strh'
    struct.pack_into('<I', buf, 0x144, 56)
    buf[0x148:0x14C] = b'vids'
    struct.pack_into('<I', buf, 0x15C, 1)                    # dwScale
    struct.pack_into('<I', buf, 0x160, fps_i)                # dwRate
    struct.pack_into('<I', buf, 0x168, 1)                    # dwLength (thumbnail)
    struct.pack_into('<I', buf, 0x16C, 10800)                # dwSuggestedBufferSize
    struct.pack_into('<H', buf, 0x17C, 80)                   # rcFrame right
    struct.pack_into('<H', buf, 0x17E, 45)                   # rcFrame bottom

    # Video strf (BITMAPINFOHEADER, 40 bytes)
    buf[0x180:0x184] = b'strf'
    struct.pack_into('<I', buf, 0x184, 40)
    struct.pack_into('<I', buf, 0x188, 40)                   # biSize
    struct.pack_into('<I', buf, 0x18C, 80)                   # biWidth
    struct.pack_into('<I', buf, 0x190, 45)                   # biHeight
    struct.pack_into('<H', buf, 0x194, 1)                    # biPlanes
    struct.pack_into('<H', buf, 0x196, 24)                   # biBitCount (RGB24)
    struct.pack_into('<I', buf, 0x19C, 10800)                # biSizeImage

    # Audio strl LIST: size 0x70 = 112
    buf[0x1B0:0x1B4] = b'LIST'
    struct.pack_into('<I', buf, 0x1B4, 0x70)
    buf[0x1B8:0x1BC] = b'strl'
    buf[0x1BC:0x1C0] = b'strh'
    struct.pack_into('<I', buf, 0x1C0, 56)
    buf[0x1C4:0x1C8] = b'auds'
    buf[0x1C8:0x1CC] = b'    '                              # fccHandler (4 spaces, as in real files)
    struct.pack_into('<I', buf, 0x1D8, 1)                    # dwScale
    struct.pack_into('<I', buf, 0x1DC, 48000)                # dwRate
    struct.pack_into('<I', buf, 0x1E8, 0x10B0)               # dwSuggestedBufferSize
    struct.pack_into('<I', buf, 0x1F0, 4)                    # dwSampleSize

    # Audio strf (empty)
    buf[0x1FC:0x200] = b'strf'

    # Audio extension + 'JUNK' FOURCC (40 constant bytes, confirmed from all real EIF files)
    buf[0x204:0x22C] = _EIF_AUDIO_EXT
    struct.pack_into('<I', buf, 0x22C, 1696)                 # JUNK size

    # movi LIST: size 0x2A3C = 10812; chunk tag (8 bytes) + 10800-byte black thumbnail
    buf[0x8D0:0x8D4] = b'LIST'
    struct.pack_into('<I', buf, 0x8D4, 10812)
    buf[0x8D8:0x8DC] = b'movi'
    buf[0x8DC:0x8E4] = movi_tag                             # fps-dependent chunk identifier

    return bytes(buf)


def _encode_eif_frame_from_yuv(yuv, key_yuv=None) -> tuple:
    """Encode float32 YCbCr (1080×1920×3, 10-bit limited range) to EIF unit bytes.

    yuv:     shape (1080, 1920, 3), Y/Cb/Cr in [64, 940/960] range
    key_yuv: same shape, Y channel used as key (64=transparent, 940=opaque), or None (white)
    Returns: (unit0_bytes, unit1_bytes, unit2_bytes) each _EIF_UNIT_BYTES long
    """
    H, W = 1080, 1920
    Y  = np.clip(np.round(yuv[:, :, 0]), 64, 940).astype(np.int32)
    Cb = np.clip(np.round(yuv[:, :, 1]), 64, 960).astype(np.int32)
    Cr = np.clip(np.round(yuv[:, :, 2]), 64, 960).astype(np.int32)
    K  = (np.clip(np.round(key_yuv[:, :, 0]), 64, 940).astype(np.int32)
          if key_yuv is not None else np.full((H, W), 940, dtype=np.int32))
    C  = np.empty((H, W), dtype=np.int32)
    C[:, 0::2] = Cb[:, 0::2]   # even columns: Cb
    C[:, 1::2] = Cr[:, 0::2]   # odd columns: Cr from the even column to the left
    words = ((K << 20) | (Y << 10) | C).astype(np.dtype('<u4'))
    data  = words.tobytes()
    u     = _EIF_UNIT_BYTES
    return data[:u], data[u:2*u], data[2*u:]


def _encode_eif_frame_from_rgba(rgba, lut=None) -> tuple:
    """Encode 1080×1920 RGBA (or RGB) uint8 to EIF unit bytes via BT.709 encoding.

    Values are ROUNDED, and colour is halved to 4:2:2 with a [1,2,1]/4 filter
    centred on the sample kept (co-sited, as BT.709 4:2:2 is). Until 2026-10-08
    this truncated and simply picked every other pixel's colour: every
    RGB-sourced EIF was about half a level dark, and colour aliased at sharp
    edges. Measured against the desk-proven MOV route on the same picture, the
    brightness error fell about sevenfold and the edge colour error halved.

    Returns: (unit0_bytes, unit1_bytes, unit2_bytes) each _EIF_UNIT_BYTES long
    """
    H, W = 1080, 1920
    r = rgba[:, :, 0].astype(np.float64) / 255.0
    g = rgba[:, :, 1].astype(np.float64) / 255.0
    b = rgba[:, :, 2].astype(np.float64) / 255.0
    yn  = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cbn = (b - yn) / 1.8556
    crn = (r - yn) / 1.5748
    if lut:
        # Decision 78: each pixel's own colour through the LUT before the
        # colour is halved to 4:2:2; values then in the LUT's output coding.
        y2, cb2, cr2 = apply_cube_ycbcr(yn * 876.0 + 64.0, cbn * 896.0 + 512.0, crn * 896.0 + 512.0, *lut)
        yn, cbn, crn = (y2 - 64.0) / 876.0, (cb2 - 512.0) / 896.0, (cr2 - 512.0) / 896.0
    Y  = np.clip(np.rint(yn * 876.0 + 64.0), 64, 940).astype(np.int32)

    def _cosited(c):
        """[1,2,1]/4 along each row, edges repeated, keeping the even samples."""
        left  = np.concatenate([c[:, :1], c[:, :-1]], axis=1)
        right = np.concatenate([c[:, 1:], c[:, -1:]], axis=1)
        return ((left + 2.0 * c + right) / 4.0)[:, 0::2]

    Cb = np.clip(np.rint(_cosited(cbn * 896.0 + 512.0)), 64, 960).astype(np.int32)
    Cr = np.clip(np.rint(_cosited(crn * 896.0 + 512.0)), 64, 960).astype(np.int32)
    if rgba.shape[2] == 4:
        K = np.clip(np.rint(rgba[:, :, 3].astype(np.float64) / 255.0 * 876.0 + 64.0),
                    64, 940).astype(np.int32)
    else:
        K = np.full((H, W), 940, dtype=np.int32)
    C  = np.empty((H, W), dtype=np.int32)
    C[:, 0::2] = Cb
    C[:, 1::2] = Cr
    words = ((K << 20) | (Y << 10) | C).astype(np.dtype('<u4'))
    data  = words.tobytes()
    u     = _EIF_UNIT_BYTES
    return data[:u], data[u:2*u], data[2*u:]


def _eif_tail(fps: float) -> bytes:
    """128-byte tail sentinel matching the fps-specific pattern used by real Kayenne files."""
    pat = b'\x52\x49\x46\x46' if abs(fps - 25.0) <= abs(fps - 50.0) else b'\x00\x02\x01\x04'
    return pat * 32


def convert_clip_to_eif(input_path: str, dest_dir: str, log=print,
                         cancel_event=None, out_name: str = None,
                         include_audio: bool = True,
                         sound_file: str = None,
                         clear_frames: str = None,
                         description: str = None,
                         lut: dict = None) -> str:
    """Convert a video clip (MOV/MP4/etc.) to K-Frame EIF format, with its
    .eaf audio when the source has sound. Confirmed on a live K-Frame,
    2026-10-07. sound_file: a sound to carry instead (2026-10-11), fitted to
    the picture as every .eaf is. description: what the K-Frame shows for the
    clip; blank means the file name (`_eif_description`).
    """
    if Path(input_path).suffix.lower() in _STILL_EXTS:
        # Settled: stills convert to Kahuna SWS only. The apps block this; the
        # engine wrote a one-frame EIF anyway (Fable pass, 2026-10-08).
        raise ValueError(f"{os.path.basename(input_path)} is a still. Stills convert to "
                         f"Kahuna SWS only.")
    log(f"Converting to EIF: {os.path.basename(input_path)}")
    chosen = _sound_file_stereo24(sound_file, log) if sound_file else None
    info   = get_video_info(input_path)
    lutc   = _lut_for(lut, log, info, input_path)    # decision 78; refuses an HDR clip an SDR LUT
    fps_in = info['fps']
    fps    = 25.0 if abs(fps_in - 25.0) <= abs(fps_in - 50.0) else 50.0
    cross_rate = abs(fps_in - fps) >= 0.01
    if cross_rate and info.get('is_interlaced', False):
        # As SWS to EIF (decision A): interlaced at another rate has no EIF form.
        raise ValueError(
            f"{os.path.basename(input_path)} is interlaced at {fps_in:.2f}fps; K-Frame EIF "
            f"stores interlaced material only at 25fps (50i). Convert it to 50i first.")
    if abs(fps_in - fps) > 1.0:
        log(f"  Note: source {fps_in:.3g}fps → EIF {fps:.0f}fps")

    stem      = Path(input_path).stem
    clip_name = _eif_description(description, stem)
    dest_path = os.path.join(dest_dir, (out_name or stem) + '.eif')

    with _work_folder() as tmp:
        fill_v210 = os.path.join(tmp, 'fill.v210')
        # A source not already at 25/50 is converted to the EIF rate so the
        # frames written match the fps in the header (Fix 14), the same frames
        # for fill and key. They are picked by _pick_frames (decision H), not
        # ffmpeg's fps filter, which chose differently at 59.94/29.97.
        # Decision 68.2: a clip that is not 16:9 on screen is fitted, not stretched.
        fit = _fit_on_frame(info['width'], info['height'], info.get('sar', 1.0)) \
            if (info['width'], info['height']) != (1920, 1080) else None
        if fit:
            log(f"  {info['width']}×{info['height']} is not 16:9 on screen: fitted at "
                f"{fit[0]}×{fit[1]}, centred in 1920×1080")
        key_path  = convert_to_v210(input_path, fill_v210,
                                    width=1920, height=1080, fit=fit,
                                    extract_alpha=info['has_alpha'],
                                    interlaced=info.get('is_interlaced', False) and
                                    (info['width'], info['height']) != (1920, 1080),
                                    assume_709=_keep_values_and_say(info, log),
                                    lut=lutc)   # decision 78: the fill only
        frame_count = os.path.getsize(fill_v210) // _EIF_PLANE_SIZE
        if cross_rate and frame_count:
            index = _pick_frames(frame_count, fps_in, fps)
            for raw in (fill_v210, key_path):
                if raw:
                    _remap_v210(raw, _EIF_PLANE_SIZE, index)
            frame_count = len(index)
        if frame_count == 0:
            raise ValueError("No complete frames extracted from source.")

        log(f"  {info['width']}×{info['height']} @ {fps_in:.3g}fps → "
            f"EIF 1920×1080 @ {fps:.0f}fps, {frame_count} frame(s)")

        stereo = chosen
        if stereo is None and include_audio:
            stereo = _source_stereo24(input_path)
        elif stereo is not None and _fitted_sound_note(stereo, frame_count, fps):
            log(_fitted_sound_note(stereo, frame_count, fps))
        # Decision 54: clear frames, and the sound one frame later with one at the start.
        starts, ends = _clear_counts(clear_frames)
        clear = _clear_eif_frame(bool(key_path)) if starts or ends else b''
        stereo = _delay_sound(stereo, fps, clear_frames)
        header = _build_eif_header(clip_name, frame_count + starts + ends, fps,
                                   has_audio=stereo is not None, dest_dir=dest_dir)
        try:
            key_fh = open(key_path, 'rb') if key_path else None
            try:
                with open(fill_v210, 'rb') as fill_fh, _open_eif_output(dest_path) as out:
                    out.write(header)
                    out.write(clear * starts)
                    for i in range(frame_count):
                        if cancel_event and cancel_event.is_set():
                            raise _EifCancelled()
                        yuv  = _v210_plane_to_yuv(fill_fh.read(_EIF_PLANE_SIZE), 1920, 1080, 1)[0]
                        kyuv = (_v210_plane_to_yuv(key_fh.read(_EIF_PLANE_SIZE), 1920, 1080, 1)[0]
                                if key_fh else None)
                        u0, u1, u2 = _encode_eif_frame_from_yuv(yuv, kyuv)
                        out.write(u0); out.write(u1); out.write(u2)
                        if (i + 1) % 10 == 0 or i + 1 == frame_count:
                            log(f"  Frame {i + 1}/{frame_count}")
                    out.write(clear * ends)
                    out.write(_eif_tail(fps))
            finally:
                if key_fh:
                    key_fh.close()
            _commit_eif(dest_path, stereo, frame_count + starts + ends, fps, log)
        except BaseException as e:
            _abandon_eif(dest_path, e, log)
            if isinstance(e, _EifCancelled):
                return None
            raise

    log(f"  Done → {dest_path}")
    return dest_path


def convert_tga_seq_to_eif(tga_files: list, dest_dir: str, clip_name: str,
                             fps: float, log=print, cancel_event=None,
                             out_name: str = None,
                             source_interlaced: bool = False,
                             sound_file: str = None,
                             clear_frames: str = None,
                             description: str = None,
                             source_rate: str = None,
                             interlaced_out: bool = False,
                             lut: dict = None) -> str:
    """Convert a TGA sequence to K-Frame EIF format, with sound_file in an
    .eaf if given (2026-10-11), fitted to the picture as the K-Frame does.
    description: what the K-Frame shows; blank means clip_name, as before.

    source_rate (decision 67, the TGA rate), with interlaced_out saying whether
    the desk is interlaced: 'field' (50) is woven in pairs for an interlaced
    desk, top field from the first TGA, as every other format does (until
    v1.19.0 an EIF took one TGA per frame at 25, so a 50p render played at half
    speed on a 50i K-Frame), and one per frame for a progressive one;
    'interlaced' (25i) as source_interlaced=True; 'frame' (25p) one per frame,
    or each TGA twice for a 50p desk. None: from source_interlaced, as before.

    An interlaced sequence is written the way a K-Frame stores 50i: the woven
    frames as they are, at 25fps. Desk session 2026-10-07: the desk's own
    import of a 50i MOV stored woven 25fps frames, and MacHuna's woven 25fps
    EIF played correctly on a 1080i 25Hz desk. (This route used to deinterlace
    to 50fps progressive, which disagreed with both and with the MOV route.)
    """
    stereo = _sound_file_stereo24(sound_file, log) if sound_file else None
    lutc = _lut_for(lut, log)     # decision 78: each pixel's colour, before 4:2:2
    if source_rate is None:
        source_rate = 'interlaced' if source_interlaced else 'field'
    source_interlaced = source_rate == 'interlaced'
    fps = 25.0 if abs(fps - 25.0) <= abs(fps - 50.0) else 50.0
    if source_interlaced and fps != 25.0:
        log("  Interlaced source: written at 25fps, the frame rate of 50i")
    if source_interlaced:
        fps = 25.0
    dest_path = os.path.join(dest_dir, (out_name or clip_name) + '.eif')

    # What each EIF frame is made of: one TGA, or a woven pair (top, bottom).
    if source_rate == 'field' and interlaced_out and fps == 25.0 and len(tga_files) >= 2:
        plan = [(tga_files[2 * k], tga_files[2 * k + 1]) for k in range(len(tga_files) // 2)]
        log(f"  50 TGAs a second for an interlaced desk: woven in pairs (TFF), "
            f"{len(tga_files)} TGAs → {len(plan)} frames")
    elif source_rate == 'frame' and fps == 50.0:
        plan = [(f,) for f in tga_files for _ in (0, 1)]
        log("  25p TGAs for a 50p desk: each shown twice")
    else:
        plan = [(f,) for f in tga_files]

    frame_count = len(plan)
    log(f"Converting TGA sequence to EIF: {frame_count} frame(s) @ {fps:.0f}fps"
        f"{' (interlaced, fields kept as they are)' if source_interlaced else ''}"
        f" → {os.path.basename(dest_path)}")
    if stereo is not None and _fitted_sound_note(stereo, frame_count, fps):
        log(_fitted_sound_note(stereo, frame_count, fps))
    # Decision 54: clear frames, and the sound one frame later with one at the start.
    starts, ends = _clear_counts(clear_frames)
    keyed = bool(tga_files) and _frame_has_key(tga_files[0])
    clear = _clear_eif_frame(keyed) if starts or ends else b''
    stereo = _delay_sound(stereo, fps, clear_frames)
    header = _build_eif_header(_eif_description(description, clip_name),
                               frame_count + starts + ends, fps,
                               has_audio=stereo is not None, dest_dir=dest_dir)
    try:
        with _open_eif_output(dest_path) as out_fh:
            out_fh.write(header)
            out_fh.write(clear * starts)
            def rgba_of(path):
                img = _open_frame(path)   # a PNG reads exactly as its TGA twin
                fit = _fit_on_frame(*img.size, whole=True) if img.size != (1920, 1080) else None
                if fit:
                    # Decision 68.2: not 16:9, so centred at its own size (shrunk
                    # if bigger), on transparent if the frames have a key and on
                    # black with no key if they do not; fields scaled apart.
                    sw, sh, x, y = fit
                    a = np.asarray(img.convert('RGBA'))
                    if (sw, sh) != img.size:
                        if source_interlaced:
                            a2 = np.empty((sh, sw, 4), dtype=np.uint8)
                            a2[0::2] = np.asarray(Image.fromarray(a[0::2], 'RGBA').resize((sw, sh // 2), Image.BILINEAR))
                            a2[1::2] = np.asarray(Image.fromarray(a[1::2], 'RGBA').resize((sw, sh // 2), Image.BILINEAR))
                            a = a2
                        else:
                            a = np.asarray(Image.fromarray(a, 'RGBA').resize((sw, sh), Image.BILINEAR))
                    canvas = np.zeros((1080, 1920, 4), dtype=np.uint8)
                    if not keyed:
                        canvas[..., 3] = 255
                    canvas[y:y + sh, x:x + sw] = a
                    return canvas
                if img.size != (1920, 1080):
                    if source_interlaced:
                        # Scale each field on its own, then weave them back, so the
                        # two moments in time never blend into each other.
                        a = np.asarray(img.convert('RGBA'))
                        top = np.asarray(Image.fromarray(a[0::2], 'RGBA').resize((1920, 540), Image.BILINEAR))
                        bot = np.asarray(Image.fromarray(a[1::2], 'RGBA').resize((1920, 540), Image.BILINEAR))
                        woven = np.empty((1080, 1920, 4), dtype=np.uint8)
                        woven[0::2], woven[1::2] = top, bot
                        img = Image.fromarray(woven, 'RGBA')
                    else:
                        img = img.resize((1920, 1080), Image.BILINEAR)
                return np.array(img.convert('RGBA'))

            def frames():
                for frame in plan:
                    if cancel_event and cancel_event.is_set():
                        raise _EifCancelled()
                    yield frame

            def encode(frame):
                rgba = rgba_of(frame[0])
                if len(frame) == 2:
                    # Woven (TFF): the bottom field's lines from the next TGA.
                    rgba[1::2] = rgba_of(frame[1])[1::2]
                return _encode_eif_frame_from_rgba(rgba, lut=lutc)

            # With a LUT, several frames at once (`_in_order`); without, one by one as ever.
            for i, (u0, u1, u2) in enumerate(_in_order(encode, frames(), None if lutc else 1)):
                out_fh.write(u0); out_fh.write(u1); out_fh.write(u2)
                if (i + 1) % 10 == 0 or i + 1 == frame_count:
                    log(f"  Frame {i + 1}/{frame_count}")
            out_fh.write(clear * ends)
            out_fh.write(_eif_tail(fps))
        # Without a sound file a TGA sequence has none, so a stale companion goes.
        _commit_eif(dest_path, stereo, frame_count + starts + ends, fps, log)
    except BaseException as e:
        _abandon_eif(dest_path, e, log)
        if isinstance(e, _EifCancelled):
            return None
        raise
    log(f"  Done → {dest_path}")
    return dest_path


def convert_still_to_eif(input_path: str, dest_dir: str, out_name: str,
                         fps: float = 50.0, log=print, cancel_event=None,
                         description: str = None, lut: dict = None) -> str:
    """A still to K-Frame EIF (Swift decision 69): a ONE-FRAME EIF, which a
    K-Frame lists as a still, as its own PNG import (desk session 2026-11-05;
    the desk also exports a still as a one-frame EIF). Made from the picture's
    RGB through `convert_tga_seq_to_eif`, the route that keyed identically to
    the desk's own import: never through an ffmpeg movie, whose default
    conversion is BT.601. Not 16:9: placed, as a sequence frame is (68.2).
    description: what the K-Frame shows; blank, the file's name. No sound and
    no clear frames: either would make it a clip. None if cancelled."""
    log(f"Converting still to EIF: {os.path.basename(input_path)}")
    stem = Path(input_path).stem
    with _work_folder() as tmp:
        read_path = input_path
        with Image.open(input_path) as img:
            wide = img.mode.startswith('I') and not input_path.lower().endswith('.png')
        if wide:
            # A 16-bit grey TIFF: Pillow's own conversion clips it to white, so
            # it is read as a 16-bit grey PNG is (`_open_frame`).
            read_path = os.path.join(tmp, stem + '.png')
            with Image.open(input_path) as img:
                img.save(read_path)
        return convert_tga_seq_to_eif([read_path], dest_dir, stem, fps, log=log,
                                      cancel_event=cancel_event, out_name=out_name,
                                      source_rate='field', interlaced_out=False,
                                      description=description, lut=lut)


def convert_sws_to_eif(sws_path: str, dest_dir: str,
                        log=print, cancel_event=None, out_name: str = None,
                        include_audio: bool = True,
                        sound_file: str = None,
                        clear_frames: str = None,
                        description: str = None,
                        lut: dict = None) -> str:
    """Convert a Kahuna SWS clip to K-Frame EIF format, carrying its audio
    into an .eaf. Same header and picture encoder as the desk-confirmed MOV
    route. sound_file: a sound to carry instead (2026-10-11), fitted to the
    picture. description: what the K-Frame shows; blank means the SWS's own
    Description (`sws_desk_fields`), else its Name, else its file name.
    """
    chosen = _sound_file_stereo24(sound_file, log) if sound_file else None
    h    = HulaSWSHeader(sws_path)
    log(f"  {h}")
    lutc = _lut_for(lut, log)     # decision 78: the fill only
    if lutc:
        log(_LUT_422_NOTE)
    fps  = 25.0 if abs(h.fps - 25.0) <= abs(h.fps - 50.0) else 50.0
    stem = Path(sws_path).stem
    dest_path = os.path.join(dest_dir, (out_name or stem) + '.eif')
    # Decision A (David, 2026-10-08): EIF runs at 25 or 50fps only. A source at
    # another progressive rate (59.94/60) is converted by picking frames by
    # time, so the clip keeps its duration and its audio fits; it used to map
    # frames 1:1 and play at the wrong speed. An interlaced source at another
    # rate has no EIF equivalent and is refused.
    if abs(h.fps - fps) >= 0.01:
        if 'i' in h.standard:
            raise ValueError(
                f"{Path(sws_path).name} is {h.standard}; K-Frame EIF stores interlaced "
                f"material only at 25fps (50i). Convert it to 1080i50 first.")
        src_index = _pick_frames(h.frame_count, h.fps, fps)
        out_count = len(src_index)
        log(f"  Frame rate {h.fps:.2f} → {fps:.0f}fps: {h.frame_count} → {out_count} frames, "
            f"duration kept")
    else:
        out_count = h.frame_count
        src_index = list(range(h.frame_count))
    log(f"  {out_count} frame(s) @ {fps:.0f}fps → {os.path.basename(dest_path)}")

    need_resize = (h.width != 1920 or h.height != 1080)
    if need_resize:
        log(f"  Scaling {h.width}×{h.height} → 1920×1080")

    stereo   = chosen if chosen is not None else (
        _sws_stereo24(sws_path) if include_audio else None)
    if stereo is not None and _fitted_sound_note(stereo, out_count, fps):
        log(_fitted_sound_note(stereo, out_count, fps))
    # Decision 54: clear frames, and the sound one frame later with one at the start.
    starts, ends = _clear_counts(clear_frames)
    clear = _clear_eif_frame(bool(h.has_key)) if starts or ends else b''
    stereo = _delay_sound(stereo, fps, clear_frames)
    # Blank, the SWS's own Description, else its Name, else its number (2.9.1,
    # David's test 2026-11-01: it gave its number).
    own_name, own_desc = sws_desk_fields(sws_path)
    header   = _build_eif_header(_eif_description(description, own_desc or own_name or stem),
                                 out_count + starts + ends, fps,
                                 has_audio=stereo is not None, dest_dir=dest_dir)
    fill_off = h.data_offset
    key_off  = h.data_offset + h.plane_size * h.frame_count

    try:
        with open_sws(sws_path) as sws_fh, _open_eif_output(dest_path) as out:
            out.write(header)
            out.write(clear * starts)
            def planes():
                for i in src_index:
                    if cancel_event and cancel_event.is_set():
                        raise _EifCancelled()
                    sws_fh.seek(fill_off + i * h.plane_size)
                    fill = sws_fh.read(h.plane_size)
                    key = None
                    if h.has_key:
                        sws_fh.seek(key_off + i * h.plane_size)
                        key = sws_fh.read(h.plane_size)
                    yield fill, key

            def encode(item):
                fill_yuv = _v210_plane_to_yuv(item[0], h.width, h.height, 1)[0]
                key_yuv  = None
                if item[1] is not None:
                    key_yuv = _v210_plane_to_yuv(item[1], h.width, h.height, 1)[0]

                if need_resize:
                    rgb   = _yuv_to_rgb8(fill_yuv)
                    alpha = _yuv_to_gray8(key_yuv) if key_yuv is not None else None
                    rgb   = np.array(Image.fromarray(rgb, 'RGB').resize((1920, 1080), Image.BILINEAR))
                    if alpha is not None:
                        alpha = np.array(Image.fromarray(alpha, 'L').resize((1920, 1080), Image.BILINEAR))
                        rgba  = np.dstack([rgb, alpha])
                    else:
                        rgba  = np.dstack([rgb, np.full((1080, 1920), 255, np.uint8)])
                    u0, u1, u2 = _encode_eif_frame_from_rgba(rgba, lut=lutc)
                else:
                    if lutc:
                        # Decision 78: each co-sited sample's own colour (the
                        # 4:2:2 the SWS holds), the key untouched.
                        y2, cb2, cr2 = _lut_ycbcr_422(fill_yuv[..., 0].astype(np.float64),
                                                      fill_yuv[:, 0::2, 1].astype(np.float64),
                                                      fill_yuv[:, 0::2, 2].astype(np.float64), *lutc)
                        fill_yuv = np.stack([y2, np.repeat(cb2, 2, axis=1),
                                             np.repeat(cr2, 2, axis=1)], axis=-1)
                    u0, u1, u2 = _encode_eif_frame_from_yuv(fill_yuv, key_yuv)
                return u0, u1, u2

            # With a LUT, several frames at once (`_in_order`); without, one by one as ever.
            for n, (u0, u1, u2) in enumerate(_in_order(encode, planes(), None if lutc else 1)):
                out.write(u0); out.write(u1); out.write(u2)
                if (n + 1) % 10 == 0 or n + 1 == out_count:
                    log(f"  Frame {n + 1}/{out_count}")
            out.write(clear * ends)
            out.write(_eif_tail(fps))
        _commit_eif(dest_path, stereo, out_count + starts + ends, fps, log)
    except BaseException as e:
        _abandon_eif(dest_path, e, log)
        if isinstance(e, _EifCancelled):
            return None
        raise

    log(f"  Done → {dest_path}")
    return dest_path


def convert_eif_to_eif(eif_path: str, dest_dir: str, out_name: str, log=print,
                       cancel_event=None, include_audio: bool = True, sound_file: str = None,
                       clear_frames: str = None, description: str = None,
                       lut: dict = None, key_changed: bool = False) -> str:
    """A K-Frame EIF to a K-Frame EIF when something changes (Swift decision
    80, 2.12.0), redoing only what changed. A user wanted to add a sound to an
    EIF; EIF to EIF had been gone since v1.6.2, when it silently wrote nothing.

    Every picture word is copied byte for byte unless HDR (`lut`, the same
    4:2:2 step as SWS to EIF, the key never touched) or clear frames change
    the picture. The header is the SOURCE's own, with only what changes
    rewritten: the description (0x004), the .eaf flag (bit 2 of 0x060), the
    frame count (0x06C) and the video end (0x080); a K-Frame's own header bytes
    and the file's tail survive. The sound: a chosen sound fitted to the
    picture, else the source's .eaf (copied byte for byte, or delayed a frame
    behind a clear frame at the start), else none. Nothing changing is refused:
    nothing is written. Atomic, as every EIF write (decision L)."""
    h = EIFHeader(eif_path)
    log(f"  EIF {os.path.basename(eif_path)}: {h.frame_count} frame(s) @ {h.fps:g}fps")
    src_eaf = eaf_path_for(eif_path)
    own_sound = os.path.exists(src_eaf)
    typed = (description or '').strip()
    new_name = _eif_description(typed, h.clip_name) if typed else None
    starts, ends = _clear_counts(clear_frames)
    keeps_sound = sound_file is None and (include_audio == own_sound or not own_sound)
    # `key_changed`: the bridge merged in or removed a key (`eif_path` is then
    # its own new EIF), which is a change even with nothing else.
    if (not lut and not starts and not ends and keeps_sound and not key_changed
            and (new_name is None or new_name == h.clip_name)):
        raise ValueError(f"{os.path.basename(eif_path)}: nothing to change. It is already a "
                         f"K-Frame EIF and no setting changes it, so nothing was written.")
    chosen = _sound_file_stereo24(sound_file, log) if sound_file else None
    lutc = _lut_for(lut, log)
    if lutc:
        log(_LUT_422_NOTE)
    fps = 25.0 if abs(h.fps - 25.0) <= abs(h.fps - 50.0) else 50.0
    frame = 3 * _EIF_UNIT_BYTES
    count = h.frame_count + starts + ends
    with open(eif_path, 'rb') as f:
        head = bytearray(f.read(h.video_start))
        f.seek(h.video_start + h.frame_count * frame)
        tail = f.read()
    # Sound: chosen, else the source's own (bytes kept unless delayed), else none.
    copy_eaf = chosen is None and include_audio and own_sound and not starts and not ends
    stereo = chosen if chosen is not None else (
        _read_eaf_words(src_eaf, log) if include_audio and own_sound and not copy_eaf else None)
    stereo = _delay_sound(stereo, fps, clear_frames)
    has_audio = stereo is not None or copy_eaf
    if new_name is not None:
        head[0x004:0x024] = bytes(32)
        name_b = new_name.encode('ascii', errors='replace')[:31]
        head[0x004:0x004 + len(name_b)] = name_b
    flags = struct.unpack_from('<I', head, 0x060)[0]
    struct.pack_into('<I', head, 0x060, (flags | 0x04) if has_audio else (flags & ~0x04))
    struct.pack_into('<I', head, 0x06C, count)
    struct.pack_into('<I', head, 0x080, (h.video_start + count * frame) & 0xFFFFFFFF)
    dest_path = os.path.join(dest_dir, out_name + '.eif')
    # Asked of the disk, not compared as text: the Mac's and Windows' disks
    # ignore case, so CASE.EIF to number 'case' is the same file.
    if os.path.exists(dest_path) and os.path.samefile(dest_path, eif_path):
        # Found by the 2.12.0 review: written over itself, the source's .eaf
        # went as 'stale' before it was copied, and both files were lost.
        raise ValueError(f"{os.path.basename(eif_path)} would be written over itself: choose another "
                         f"number or folder. Nothing was written.")
    clear = _clear_eif_frame(True) if starts or ends else b''

    def units():
        with open(eif_path, 'rb') as f:
            f.seek(h.video_start)
            for _ in range(h.frame_count):
                if cancel_event and cancel_event.is_set():
                    raise _EifCancelled()
                _check_stop()
                yield f.read(frame)

    def through_lut(raw):
        w = np.frombuffer(raw, '<u4').reshape(3 * 360, 1920)
        K, Y, C = (w >> 20) & 0x3FF, (w >> 10) & 0x3FF, w & 0x3FF
        y2, cb2, cr2 = _lut_ycbcr_422(Y.astype(np.float64), C[:, 0::2].astype(np.float64),
                                      C[:, 1::2].astype(np.float64), *lutc)
        to10 = lambda v: np.clip(np.rint(v), 4, 1019).astype(np.uint32)
        C2 = np.empty_like(C)
        C2[:, 0::2], C2[:, 1::2] = to10(cb2), to10(cr2)
        return ((K << 20) | (to10(y2) << 10) | C2).astype('<u4').tobytes()

    try:
        # A write test before any work, as the other EIF routes (FAT limit).
        _build_eif_header('X', count, fps, dest_dir=dest_dir)
        with _open_eif_output(dest_path) as out:
            out.write(bytes(head))
            out.write(clear * starts)
            for n, raw in enumerate(_in_order(through_lut, units()) if lutc else units()):
                out.write(raw)
                if (n + 1) % 10 == 0 or n + 1 == h.frame_count:
                    log(f"  Frame {n + 1}/{h.frame_count}" + (" (through HDR)" if lutc else " (copied)"))
            out.write(clear * ends)
            out.write(tail)
        _commit_eif(dest_path, stereo, count, fps, log)
        if copy_eaf:
            try:
                shutil.copyfile(src_eaf, eaf_path_for(dest_path))
            except BaseException:
                _drop(dest_path)
                raise
            log(f"  Audio → {os.path.basename(eaf_path_for(dest_path))} (the source's own, copied)")
    except BaseException as e:
        _abandon_eif(dest_path, e, log)
        if isinstance(e, (_EifCancelled, ConversionStopped)):
            return None
        raise
    log(f"  Done → {dest_path}")
    return dest_path


def _eif_frame_to_v210be(u0: bytes, u1: bytes, u2: bytes):
    """Convert 3 EIF units to v210 BE (fill, key) for one 1920×1080 frame."""
    ROWS, WIDTH, G = 360, 1920, 320  # G = 1920/6 v210 groups per row

    fill_chunks = []
    key_chunks  = []
    for raw in (u0, u1, u2):
        words = np.frombuffer(raw, dtype='<u4').reshape(ROWS, WIDTH).astype(np.uint32)
        K = (words >> 20) & 0x3FF
        Y = (words >> 10) & 0x3FF
        C = (words >>  0) & 0x3FF

        Y = Y.reshape(ROWS, G, 6)
        C = C.reshape(ROWS, G, 6)  # C[:,g,0]=Cb0, C[:,g,1]=Cr0, C[:,g,2]=Cb2, …
        K = K.reshape(ROWS, G, 6)

        Cb0, Cr0 = C[:,:,0], C[:,:,1]
        Cb2, Cr2 = C[:,:,2], C[:,:,3]
        Cb4, Cr4 = C[:,:,4], C[:,:,5]
        Y0,Y1,Y2,Y3,Y4,Y5 = Y[:,:,0],Y[:,:,1],Y[:,:,2],Y[:,:,3],Y[:,:,4],Y[:,:,5]

        w0 = Cb0 | (Y0 << 10) | (Cr0 << 20)
        w1 = Y1  | (Cb2 << 10) | (Y2 << 20)
        w2 = Cr2 | (Y3 << 10)  | (Cb4 << 20)
        w3 = Y4  | (Cr4 << 10) | (Y5 << 20)
        fill_le = np.stack([w0,w1,w2,w3], axis=2).reshape(ROWS, G*4).astype('<u4')
        fill_chunks.append(fill_le.byteswap().tobytes())

        KY0,KY1,KY2,KY3,KY4,KY5 = K[:,:,0],K[:,:,1],K[:,:,2],K[:,:,3],K[:,:,4],K[:,:,5]
        KC = np.full((ROWS, G), 512, dtype=np.uint32)
        kw0 = KC  | (KY0 << 10) | (KC  << 20)
        kw1 = KY1 | (KC  << 10) | (KY2 << 20)
        kw2 = KC  | (KY3 << 10) | (KC  << 20)
        kw3 = KY4 | (KC  << 10) | (KY5 << 20)
        key_le = np.stack([kw0,kw1,kw2,kw3], axis=2).reshape(ROWS, G*4).astype('<u4')
        key_chunks.append(key_le.byteswap().tobytes())

    return b''.join(fill_chunks), b''.join(key_chunks)


def convert_eif_to_sws(eif_path: str, file_number: int, dest_dir: str,
                        video_standard: str = '1080p25',
                        split_fat32: bool = True,
                        log=print, cancel_event=None,
                        include_audio: bool = True,
                        sound_file: str = None,
                        clear_frames: str = None,
                        description: str = None,
                        desk_description: str = None,
                        lut: dict = None) -> str:
    """Convert a K-Frame EIF clip to Kahuna SWS format, with its .eaf audio,
    or with sound_file instead (2026-10-11), kept at its own length.

    The chosen standard is honoured (decision D, David 2026-10-08; it used to
    be ignored, so a 25fps EIF - usually woven 50i on a K-Frame - always became
    1080p25):
      25fps EIF -> 1080p25 or 1080i50: frames as they are
      50fps EIF -> 1080p50 as they are; 1080i50 by weaving pairs of frames (TFF)
      another progressive rate: frames picked by time, duration kept (decision A)
      another interlaced rate: refused
    Picture data is repacked losslessly; weaving works on whole lines. The key
    is always kept: an EIF always stores one, and a key that is opaque
    throughout may be an intended full-frame key (decision C, to drop it, was
    reverted by David the same day: "always retain an alpha if there is one").
    description / desk_description: the Name and Description a Kahuna shows
    (`_sws_names`); empty, the EIF's own description.
    """
    h = EIFHeader(eif_path)
    chosen = _sound_file_stereo24(sound_file, log) if sound_file else None
    eif_fps = 50.0 if abs(h.fps - 50.0) < 1.0 else 25.0
    out_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[video_standard]]
    n = h.frame_count
    if 'i' in video_standard:
        if abs(out_fps - 25.0) > 0.01:
            raise ValueError(
                f"{os.path.basename(eif_path)} is a {eif_fps:.0f}fps EIF and cannot become "
                f"{video_standard}: MacHuna does not convert between 50Hz and 60Hz "
                f"interlaced standards. Choose 1080i50 or a progressive standard.")
        if eif_fps == 50.0 and n == 1:
            # One frame cannot make a pair; weaving gave an SWS with no frames
            # at all (second review, 2026-10-08). Keep it as it is.
            plan = [(0,)]
            how = "a single frame, kept as it is (nothing to weave)"
        elif eif_fps == 50.0:
            plan = [(2 * k, 2 * k + 1) for k in range(n // 2)]
            how = "woven in pairs (TFF)"
            if n % 2:
                log(f"  Odd frame count ({n}) - last frame left out of the weave")
        else:
            plan = [(k,) for k in range(n)]
            how = "frames as they are (woven 50i)"
    elif abs(out_fps - eif_fps) < 0.01:
        plan = [(k,) for k in range(n)]
        how = "frames as they are"
    else:
        plan = [(i,) for i in _pick_frames(n, eif_fps, out_fps)]
        out_count = len(plan)
        how = f"frame rate {eif_fps:.0f} → {out_fps:g}fps, duration kept"
    out_count = len(plan)
    log(f"Converting EIF to SWS: {os.path.basename(eif_path)}")
    log(f"  {n} frame(s) @ {eif_fps:.0f}fps → {out_count} frame(s) {video_standard}, {how}")

    plane_size = _EIF_PLANE_SIZE  # 1920×1080 v210
    row_bytes  = plane_size // 1080

    with _work_folder() as tmp:
        fill_path = os.path.join(tmp, 'fill.v210')
        key_path  = os.path.join(tmp, 'key.v210')
        cache = {}

        def frame(idx):
            if idx not in cache:
                cache.clear()
                eif_fh.seek(h.video_start + idx * 3 * _EIF_UNIT_BYTES)
                units = eif_fh.read(3 * _EIF_UNIT_BYTES)
                u = _EIF_UNIT_BYTES
                cache[idx] = _eif_frame_to_v210be(units[:u], units[u:2 * u], units[2 * u:])
            return cache[idx]

        def weave(a, b):
            out = bytearray(plane_size)
            for row in range(1080):
                src = a if row % 2 == 0 else b          # TFF: top field from the first
                out[row * row_bytes:(row + 1) * row_bytes] = src[row * row_bytes:(row + 1) * row_bytes]
            return bytes(out)

        with open(eif_path, 'rb') as eif_fh, \
             open(fill_path, 'wb') as fill_fh, \
             open(key_path,  'wb') as key_fh:
            for o, srcs in enumerate(plan):
                if cancel_event and cancel_event.is_set():
                    log("  Cancelled.")
                    return None      # nothing written: the SWS is only assembled at the end
                if len(srcs) == 1:
                    fill_be, key_be = frame(srcs[0])
                else:
                    fa, ka = frame(srcs[0])
                    fb, kb = frame(srcs[1])
                    fill_be, key_be = weave(fa, fb), weave(ka, kb)
                fill_fh.write(fill_be)
                key_fh.write(key_be)
                if (o + 1) % 10 == 0 or o + 1 == out_count:
                    log(f"  Frame {o + 1}/{out_count}")

        lutc = _lut_for(lut, log)       # decision 78: the fill only, after any weave
        if lutc:
            log(_LUT_422_NOTE)
            _lut_v210_file(fill_path, 1920, 1080, *lutc)
        out_count += _add_clear_planes(fill_path, key_path, 1920, 1080, clear_frames, log)
        clip_name, desk_desc = _sws_names(description, desk_description,
                                          h.clip_name or Path(eif_path).stem)
        audio_raw = audio_samples = None
        stereo = chosen
        if stereo is None and include_audio:
            stereo = _read_eaf_words(eaf_path_for(eif_path), log=log)
        stereo = _delay_sound(stereo, out_fps, clear_frames)
        if stereo is not None and len(stereo):
            audio_raw = os.path.join(tmp, 'audio.pcm')
            audio_samples = _write_sws_sound(audio_raw, stereo)
        hdr = build_sws_header(
            source_filename=desk_desc,
            clip_name=clip_name,
            width=1920, height=1080,
            frame_count=out_count,
            plane_size=plane_size,
            video_standard=video_standard,
            is_still=(out_count == 1),
            fps=out_fps,
            has_audio=audio_raw is not None,
            has_key=True,
            audio_samples=audio_samples,
        )
        dest_path = os.path.join(dest_dir, f"{file_number}.SWS")
        write_sws(dest_path, fill_path, key_path, hdr, split_fat32,
                  frame_count=out_count, audio_raw=audio_raw, log=log)

    log(f"  Done → {dest_path}")
    return dest_path


# ─────────────────────────────────────────────────────────────
#  File naming parser (K-Watch conventions)
# ─────────────────────────────────────────────────────────────

# Matches generic TGA sequence frames: base name + optional separator + frame number
# Covers: shot_0001.tga  shot.0001.tga  shot-0001.tga  LOGO0000.tga  0001.tga
# The base may be EMPTY: frames named only with numbers (000.tga ... 229.tga)
# are one sequence. It was `.+?`, which took the first digit as the base and
# split such a folder at every hundred (a PC tester, 2026-10-28).
_GENERIC_TGA_RE = re.compile(r'^(.*?)(?:[._-]?)(\d+)$')
GENERIC_TGA_QUIET_SECS = 3.0


def _sequence_name(base: str, first_frame: str) -> str:
    """What a sequence is called: its base without trailing separators, or,
    for frames named only with numbers, the folder they are in. Sony's `#`
    (`CLIP#000000.tga`, XVS-9000 exports and SCZ frames) is a separator too
    (2.13.0 change list item 13)."""
    name = (base or '').rstrip('._- #')
    return name or os.path.basename(os.path.dirname(os.path.abspath(first_frame))) or 'CLIP'

# ─────────────────────────────────────────────────────────────
#  Video Player
#  Integrated from SWSPlayer companion app (DNSVision/SWSPlayer).
#  Launched as a tk.Toplevel child window from the MacHuna GUI.
# ─────────────────────────────────────────────────────────────

try:
    import sounddevice as sd
    HAS_AUDIO = True
except ImportError:
    HAS_AUDIO = False

import numpy as np
from PIL import Image, ImageTk

# Header field offsets (player read side -- matches build_sws_header write side)
OFF_MAGIC       = 0x000
OFF_STD_CODE    = 0x188
OFF_FMT_VARIANT = 0x18C
OFF_WIDTH       = 0x190
OFF_HEIGHT   = 0x194
OFF_PLANE_SZ = 0x1A0
OFF_FRAMES   = 0x1A4
OFF_PLAY_CNT = 0x1A8
OFF_AUD_FSZ  = 0x1C2
OFF_AUD_OFF  = 0x1E8
OFF_AUD_FMT  = 0x1EC

# FPS lookup from video standard code (flag bits stripped before lookup)
STD_CODE_FPS = {
    0x4923: 50.0,
    0x4921: 59.94,
    0x4925: 25.0,
    0x4813: 50.0,
    0x4814: 59.94,
    0x4817: 50.0,
    0x4816: 59.94,
}

# Panel display size for quad layout
PANEL_W = 480
PANEL_H = 270


def _fmt_timecode(frame_count: int, fps: float) -> str:
    """Return compact wall-clock duration, omitting leading zero HH: or HH:MM: sections."""
    if not fps:
        return "--"
    total = frame_count / fps
    hh = int(total // 3600)
    mm = int((total % 3600) // 60)
    ss = total % 60
    if hh:
        return f"{hh:02d}:{mm:02d}:{ss:05.2f}s"
    if mm:
        return f"{mm:02d}:{ss:05.2f}s"
    return f"{ss:.2f}s"


# ─────────────────────────────────────────────────────────────
#  Split SWS files
#
#  A clip over 4GB is written as a FOLDER named <n>.SWS containing
#  01_OF_03._XX, 02_OF_03._XX ... Each chunk is exactly 2GB except the last.
#  Concatenated they are one ordinary SWS stream: header | fill | key.
#
#  The player could not open these at all: the macOS file dialog treats the
#  folder as somewhere to navigate into, so the user ended up selecting a single
#  chunk - and only the first has a header.
# ─────────────────────────────────────────────────────────────

_SPLIT_PART_RE = re.compile(r'^(\d+)_OF_(\d+)\._XX$', re.I)


def split_parts(folder: str) -> list:
    """Ordered chunk paths for a split-SWS folder, or [] if it is not one.

    Ordered by the number in the filename rather than by sort order, and only
    returned if the set is complete - a missing chunk means a truncated clip,
    and silently playing the parts that survived would be worse than refusing.
    """
    if not os.path.isdir(folder):
        return []
    found = {}
    expected = None
    for name in os.listdir(folder):
        hit = _SPLIT_PART_RE.match(name)
        if not hit:
            continue
        idx, total = int(hit.group(1)), int(hit.group(2))
        if expected is None:
            expected = total
        elif expected != total:
            return []                      # chunks disagree about the total
        found[idx] = os.path.join(folder, name)
    if not found or expected is None:
        return []
    if sorted(found) != list(range(1, expected + 1)):
        return []                          # incomplete set
    return [found[i] for i in range(1, expected + 1)]


def resolve_split(path: str) -> list:
    """Chunks for `path`, whether it names the folder or any part inside it.

    Accepts either because the file dialog cannot select a folder with an
    extension - it navigates into it - so the user reaches a chunk, not the
    clip. Returns [] for anything that is not part of a split.
    """
    if os.path.isdir(path):
        return split_parts(path)
    if os.path.isfile(path) and _SPLIT_PART_RE.match(os.path.basename(path)):
        return split_parts(os.path.dirname(path))
    return []


def open_sws(path: str):
    """An SWS opened for reading, whether one file or a split folder of 2 GB
    parts (or any part inside it): the parts read as one stream. Every route
    that converts FROM an SWS opens it here, so a split clip converts as well
    as it plays (David, 2026-10-12)."""
    parts = resolve_split(path)
    return SplitReader(parts) if parts else open(path, 'rb')


def sws_size(path: str) -> int:
    """An SWS's whole size, a split one's parts added together."""
    parts = resolve_split(path)
    return sum(os.path.getsize(p) for p in parts) if parts else os.path.getsize(path)


class SplitReader:
    """Read a split SWS as though the chunks were one file.

    Only seek/read/close are implemented, which is all the loader uses.
    """

    def __init__(self, paths: list):
        self.paths = list(paths)
        self.sizes = [os.path.getsize(p) for p in self.paths]
        self.total = sum(self.sizes)
        self._pos  = 0
        self._fh   = None
        self._open = -1

    def _use(self, i):
        if self._open != i:
            if self._fh:
                self._fh.close()
            self._fh   = open(self.paths[i], 'rb')
            self._open = i
        return self._fh

    def seek(self, pos, whence=0):
        self._pos = pos if whence == 0 else (
            self._pos + pos if whence == 1 else self.total + pos)
        return self._pos

    def tell(self):
        return self._pos

    def read(self, n=-1):
        if n < 0:
            n = self.total - self._pos
        out  = bytearray()
        left = n
        while left > 0 and self._pos < self.total:
            off, i = self._pos, 0
            while off >= self.sizes[i]:
                off -= self.sizes[i]
                i += 1
            take = min(left, self.sizes[i] - off)
            f = self._use(i)
            f.seek(off)
            got = f.read(take)
            if not got:
                break
            out += got
            self._pos += len(got)
            left      -= len(got)
        return bytes(out)

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None
            self._open = -1

    def __enter__(self):  return self
    def __exit__(self, *a):  self.close()


class SWSHeader:
    """Parsed SWS file header (player read side)."""

    def __init__(self, path: str):
        self.parts = resolve_split(path)
        if self.parts:
            reader = SplitReader(self.parts)
            raw, self.total_size = reader.read(SWS_HEADER_SIZE), reader.total
            reader.close()
        else:
            with open(path, 'rb') as f:
                raw = f.read(SWS_HEADER_SIZE)
            self.total_size = os.path.getsize(path)
        if len(raw) < SWS_HEADER_SIZE:
            raise ValueError("File too small to be a valid SWS file.")
        magic = raw[OFF_MAGIC:OFF_MAGIC + 16]
        if magic != SWS_MAGIC:
            raise ValueError(f"Not a valid SWS file (bad magic: {magic!r})")

        self.data_offset = sws_data_offset(raw)
        self.std_code    = struct.unpack_from('>I', raw, OFF_STD_CODE)[0]
        self.width       = struct.unpack_from('>I', raw, OFF_WIDTH)[0]
        self.height      = struct.unpack_from('>I', raw, OFF_HEIGHT)[0]
        self.plane_size  = struct.unpack_from('>I', raw, OFF_PLANE_SZ)[0]
        self.frame_count = struct.unpack_from('>I', raw, OFF_FRAMES)[0]
        self.play_count  = struct.unpack_from('>I', raw, OFF_PLAY_CNT)[0]

        aud_frame_size   = struct.unpack_from('>H', raw, OFF_AUD_FSZ)[0]
        aud_offset_div32 = struct.unpack_from('>I', raw, OFF_AUD_OFF)[0]
        aud_fmt          = struct.unpack_from('>I', raw, OFF_AUD_FMT)[0]

        # Use audio offset and format flag to detect audio -- more robust than
        # checking aud_frame_size == 0x1680, which varies between workflows.
        self.has_audio    = (aud_offset_div32 > 0 and aud_fmt == 0x03000000)
        self.audio_offset = aud_offset_div32 * 32 if self.has_audio else 0

        # A split written by MacHuna before v1.13.1 blanked 0x1A8 even with a
        # key, so play_count cannot answer this for a split. The size can:
        # header + fill, or header + fill + key - counted up to the sound, which
        # a split keeps at the end of the stream since v1.13.1 (and K-Watch's
        # always did).
        if self.parts:
            end = self.audio_offset if self.has_audio else self.total_size
            planes = (end - self.data_offset) // max(1, self.plane_size)
            self.has_key = self.play_count > 0 or planes > self.frame_count
        else:
            self.has_key = (self.play_count > 0)
        fmt_variant       = struct.unpack_from('>I', raw, OFF_FMT_VARIANT)[0]
        self.fps          = self._get_fps(self.std_code, fmt_variant)
        self.standard     = FORMAT_VARIANT_DISPLAY.get(fmt_variant, f'0x{fmt_variant:02x}')
        self.auto_play    = bool(self.std_code & 0x04)
        self.loop_play    = bool(self.std_code & 0x08)

    @staticmethod
    def _get_fps(std_code: int, fmt_variant: int = 0) -> float:
        if fmt_variant in FORMAT_VARIANT_FPS:
            return FORMAT_VARIANT_FPS[fmt_variant]
        # Fallback for third-party files with unrecognised format variant
        low16 = std_code & 0xFFFF
        if low16 in STD_CODE_FPS:
            return STD_CODE_FPS[low16]
        for mask in [~0x04 & 0xFFFF, ~0x08 & 0xFFFF, ~0x0C & 0xFFFF]:
            candidate = low16 & mask
            if candidate in STD_CODE_FPS:
                return STD_CODE_FPS[candidate]
        return 25.0


class EIFHeader:
    """Parsed .eif file header (Grass Valley K-Frame format).

    Confirmed word layout: bits[29:20]=key (10-bit, 64=transparent, 940=opaque),
    bits[19:10]=Y luma, bits[9:0]=chroma C (even cols=Cb, odd cols=Cr).
    Three units of 360 rows each stack vertically to form 1920×1080 per frame.
    """

    def __init__(self, path: str):
        with open(path, 'rb') as f:
            raw = f.read(0x100)
        if len(raw) < 0x100:
            raise ValueError("File too small to be a valid EIF file.")
        name_raw         = raw[0x004:0x004 + 32]
        self.clip_name   = name_raw.split(b'\x00')[0].decode('ascii', errors='replace').strip()
        self.flags       = struct.unpack_from('<I', raw, 0x060)[0]
        self.frame_count = struct.unpack_from('<I', raw, 0x06C)[0]
        self.video_start = struct.unpack_from('<I', raw, 0x070)[0]
        self.video_end   = struct.unpack_from('<I', raw, 0x080)[0]
        # 0x0FC: frame duration in microseconds (40000=25fps, 20000=50fps)
        dur_us           = struct.unpack_from('<I', raw, 0x0FC)[0]
        self.fps         = round(1_000_000.0 / dur_us, 6) if dur_us else 25.0
        self.has_key     = True
        # A K-Frame clip's sound is its companion .eaf, paired by name.
        self.has_audio   = os.path.exists(eaf_path_for(path))
        self.loop_play   = False
        self.auto_play   = False


def _v210_plane_to_yuv(raw_be: bytes, width: int, height: int,
                       frame_count: int) -> np.ndarray:
    """Decode big-endian v210 plane to float32 YCbCr (frame_count, H, W, 3).
    Pure numpy -- ffmpeg 7.x has a bug decoding v210 from raw files."""
    words = np.frombuffer(raw_be, dtype='>u4').copy()
    words.byteswap(inplace=True)
    words = words.view('<u4')

    padded_w         = ((width + 47) // 48) * 48
    line_bytes       = padded_w * 8 // 3
    line_pad         = ((line_bytes + 127) // 128) * 128
    total_line_words = line_pad // 4
    active_words     = line_bytes // 4
    frame_words      = total_line_words * height

    results = np.zeros((frame_count, height, width, 3), dtype=np.float32)

    for f in range(frame_count):
        frame = words[f * frame_words: (f + 1) * frame_words]
        frame = frame.reshape(height, total_line_words)[:, :active_words]
        groups_per_line = active_words // 4
        frame = frame[:, :groups_per_line * 4].reshape(height, groups_per_line, 4)

        w0, w1, w2, w3 = frame[:,:,0], frame[:,:,1], frame[:,:,2], frame[:,:,3]

        cb0 = ((w0 >>  0) & 0x3FF).astype(np.float32)
        y0  = ((w0 >> 10) & 0x3FF).astype(np.float32)
        cr0 = ((w0 >> 20) & 0x3FF).astype(np.float32)
        y1  = ((w1 >>  0) & 0x3FF).astype(np.float32)
        cb2 = ((w1 >> 10) & 0x3FF).astype(np.float32)
        y2  = ((w1 >> 20) & 0x3FF).astype(np.float32)
        cr2 = ((w2 >>  0) & 0x3FF).astype(np.float32)
        y3  = ((w2 >> 10) & 0x3FF).astype(np.float32)
        cb4 = ((w2 >> 20) & 0x3FF).astype(np.float32)
        y4  = ((w3 >>  0) & 0x3FF).astype(np.float32)
        cr4 = ((w3 >> 10) & 0x3FF).astype(np.float32)
        y5  = ((w3 >> 20) & 0x3FF).astype(np.float32)

        n   = groups_per_line
        yuv = np.zeros((height, n * 6, 3), dtype=np.float32)
        yuv[:, 0::6, 0] = y0;  yuv[:, 0::6, 1] = cb0; yuv[:, 0::6, 2] = cr0
        yuv[:, 1::6, 0] = y1;  yuv[:, 1::6, 1] = cb0; yuv[:, 1::6, 2] = cr0
        yuv[:, 2::6, 0] = y2;  yuv[:, 2::6, 1] = cb2; yuv[:, 2::6, 2] = cr2
        yuv[:, 3::6, 0] = y3;  yuv[:, 3::6, 1] = cb2; yuv[:, 3::6, 2] = cr2
        yuv[:, 4::6, 0] = y4;  yuv[:, 4::6, 1] = cb4; yuv[:, 4::6, 2] = cr4
        yuv[:, 5::6, 0] = y5;  yuv[:, 5::6, 1] = cb4; yuv[:, 5::6, 2] = cr4

        results[f] = yuv[:, :width, :]

    return results


def _yuv_to_rgb8(yuv: np.ndarray) -> np.ndarray:
    """BT.709 limited-range YCbCr (10-bit float) -> RGB uint8."""
    yn  = (yuv[:,:,0] -  64.0) / (940.0 -  64.0)
    cbn = (yuv[:,:,1] - 512.0) / (960.0 -  64.0)
    crn = (yuv[:,:,2] - 512.0) / (960.0 -  64.0)
    r = yn + 1.5748 * crn
    g = yn - 0.1873 * cbn - 0.4681 * crn
    b = yn + 1.8556 * cbn
    return np.clip(np.stack([r, g, b], axis=-1) * 255.0, 0, 255).astype(np.uint8)


def _yuv_to_gray8(yuv: np.ndarray) -> np.ndarray:
    """Y channel (10-bit float) -> grayscale uint8."""
    return np.clip((yuv[:,:,0] - 64.0) / (940.0 - 64.0) * 255.0, 0, 255).astype(np.uint8)


def _player_decode_rgb(raw_be: bytes, width: int, height: int, frame_count: int) -> list:
    """Decode BE v210 plane to list of RGB PIL Images at PANEL_W x PANEL_H."""
    yuv = _v210_plane_to_yuv(raw_be, width, height, frame_count)
    images = []
    for f in range(frame_count):
        img = Image.fromarray(_yuv_to_rgb8(yuv[f]), 'RGB')
        images.append(img.resize((PANEL_W, PANEL_H), Image.BILINEAR))
    return images


def _player_decode_gray(raw_be: bytes, width: int, height: int, frame_count: int) -> list:
    """Decode BE v210 plane to list of grayscale arrays at PANEL_W x PANEL_H."""
    yuv = _v210_plane_to_yuv(raw_be, width, height, frame_count)
    arrays = []
    for f in range(frame_count):
        img = Image.fromarray(_yuv_to_gray8(yuv[f]), 'L')
        arrays.append(np.array(img.resize((PANEL_W, PANEL_H), Image.BILINEAR)))
    return arrays


def _eif_parse_unit(raw: bytes) -> tuple:
    """Decode one EIF unit (360×1920 pixels) → (yuv float32 360×1920×3, key float32 360×1920).

    EIF word layout (32-bit LE): bits[29:20]=key, bits[19:10]=Y, bits[9:0]=C
    (even columns = Cb, odd columns = Cr, 4:2:2 horizontal subsampling).
    """
    ROWS, WIDTH = 360, 1920
    words = np.frombuffer(raw, dtype='<u4').reshape(ROWS, WIDTH)
    key = ((words >> 20) & 0x3FF).astype(np.float32)
    Y   = ((words >> 10) & 0x3FF).astype(np.float32)
    C   = ((words >>  0) & 0x3FF).astype(np.float32)
    Cb = np.empty_like(Y); Cr = np.empty_like(Y)
    Cb[:, 0::2] = C[:, 0::2]
    Cb[:, 1::2] = C[:, 0:-1:2]   # propagate Cb rightward to odd columns
    Cr[:, 1::2] = C[:, 1::2]
    Cr[:, 0::2] = C[:, 1::2]     # propagate Cr leftward to even columns
    return np.stack([Y, Cb, Cr], axis=2), key


def _decode_eif_frame(u0: bytes, u1: bytes, u2: bytes):
    """Decode three EIF units → (fill_img, key_img, composite_img) at PANEL_W×PANEL_H."""
    yuv0, k0 = _eif_parse_unit(u0)
    yuv1, k1 = _eif_parse_unit(u1)
    yuv2, k2 = _eif_parse_unit(u2)

    yuv_full = np.concatenate([yuv0, yuv1, yuv2], axis=0)   # 1080×1920×3
    key_full = np.concatenate([k0,   k1,   k2  ], axis=0)   # 1080×1920

    fill_rgb = _yuv_to_rgb8(yuv_full)
    key_8    = np.clip((key_full - 64.0) / 876.0 * 255.0, 0, 255).astype(np.uint8)

    fill_img = Image.fromarray(fill_rgb, 'RGB').resize((PANEL_W, PANEL_H), Image.BILINEAR)
    key_img  = Image.fromarray(key_8,   'L'  ).resize((PANEL_W, PANEL_H), Image.BILINEAR)
    key_rs   = np.array(key_img)
    comp_img = Image.fromarray(_make_composite(np.array(fill_img), key_rs), 'RGB')

    return fill_img, key_img, comp_img


def _load_eif_frames(path: str, header, progress_cb=None):
    """Load EIF frames into a list of [fill_img, key_img, composite_img].
    Each frame = three 360-row units stacked vertically to form 1920×1080.
    """
    n = header.frame_count
    frames = []
    with open(path, 'rb') as f:
        for i in range(n):
            if progress_cb:
                progress_cb(int(i / n * 95), f"Decoding frame {i + 1}/{n}...")
            f.seek(header.video_start + i * 3 * _EIF_UNIT_BYTES)
            u0 = f.read(_EIF_UNIT_BYTES)
            u1 = f.read(_EIF_UNIT_BYTES)
            u2 = f.read(_EIF_UNIT_BYTES)
            frames.append(list(_decode_eif_frame(u0, u1, u2)))
    if progress_cb:
        progress_cb(100, "Ready.")
    return frames


def _decode_eif_frame_rgba(u0: bytes, u1: bytes, u2: bytes):
    """Decode three EIF units → full-res 1920×1080 RGBA PIL image."""
    yuv0, k0 = _eif_parse_unit(u0)
    yuv1, k1 = _eif_parse_unit(u1)
    yuv2, k2 = _eif_parse_unit(u2)

    yuv_full = np.concatenate([yuv0, yuv1, yuv2], axis=0)
    key_full = np.concatenate([k0,   k1,   k2  ], axis=0)

    fill_rgb = _yuv_to_rgb8(yuv_full)
    key_8    = np.clip((key_full - 64.0) / 876.0 * 255.0, 0, 255).astype(np.uint8)
    rgba     = np.dstack([fill_rgb, key_8])
    return Image.fromarray(rgba, 'RGBA')


_CHECKER = None

def _get_chequerboard(h: int, w: int, square: int = 16) -> np.ndarray:
    """Return a chequerboard RGB array (H, W, 3)."""
    global _CHECKER
    if _CHECKER is not None and _CHECKER.shape[:2] == (h, w):
        return _CHECKER
    tile = np.zeros((square * 2, square * 2, 3), dtype=np.uint8)
    tile[:square, :square] = 180
    tile[square:, square:] = 180
    tile[:square, square:] = 100
    tile[square:, :square] = 100
    reps_h = (h + tile.shape[0] - 1) // tile.shape[0]
    reps_w = (w + tile.shape[1] - 1) // tile.shape[1]
    checker = np.tile(tile, (reps_h, reps_w, 1))[:h, :w]
    _CHECKER = checker
    return _CHECKER


def _make_composite(fill_rgb: np.ndarray, key_gray: np.ndarray) -> np.ndarray:
    """Composite fill over chequerboard using key as alpha mask."""
    h, w = fill_rgb.shape[:2]
    checker = _get_chequerboard(h, w)
    alpha = key_gray.astype(np.float32) / 255.0
    alpha = alpha[:, :, np.newaxis]
    composite = (fill_rgb.astype(np.float32) * alpha +
                 checker.astype(np.float32) * (1.0 - alpha))
    return composite.astype(np.uint8)


class _PlayerHeader:
    """Minimal header-like object for TGA sequences and video files."""
    def __init__(self, fps: float, frame_count: int,
                 has_key: bool = False, has_audio: bool = False, standard: str = ''):
        self.fps         = fps
        self.frame_count = frame_count
        self.has_key     = has_key
        self.has_audio   = has_audio
        self.loop_play   = False
        self.auto_play   = False
        self.standard    = standard


_LOAD_BATCH_FRAMES = 20     # frames decoded per pass; caps peak memory


class PlayerFrameCache:
    """Loads and decodes all frames from an SWS file into memory."""

    def __init__(self, path: str, header: SWSHeader, progress_cb=None):
        self.path      = path
        self.header    = header
        self.frames    = []       # list of [fill_img, key_img, composite_img] PIL Images
        self.audio_pcm = None     # raw bytes: 16ch 16-bit LE 48kHz
        self.cancelled = False
        self._load(progress_cb)

    def _load(self, progress_cb):
        """Decode the clip a batch of frames at a time.

        This used to read the whole fill plane in one call and decode it in one
        go. That is fine for a 50-frame wipe and impossible for a long one: a
        1000-frame 1080p clip is a 5.5 GB single read before any decoding starts,
        which is why large split files could not be opened at all. The finished
        cache is identical either way - the frames are stored at panel size, so
        the *result* was never the problem, only the peak.
        """
        h = self.header
        fill_plane_bytes = h.plane_size * h.frame_count
        f = SplitReader(h.parts) if h.parts else open(self.path, 'rb')
        try:
            self.frames = []
            done = 0
            while done < h.frame_count and not self.cancelled:
                n = min(_LOAD_BATCH_FRAMES, h.frame_count - done)
                f.seek(h.data_offset + done * h.plane_size)
                fill_imgs = _player_decode_rgb(f.read(h.plane_size * n),
                                               h.width, h.height, n)
                if h.has_key:
                    f.seek(h.data_offset + fill_plane_bytes + done * h.plane_size)
                    key_arrays = _player_decode_gray(f.read(h.plane_size * n),
                                                     h.width, h.height, n)
                    # Composites are built in the same pass rather than a second
                    # one, so the decoded planes are never both held whole.
                    for img, key_gray in zip(fill_imgs, key_arrays):
                        self.frames.append([
                            img,
                            Image.fromarray(key_gray, 'L'),
                            Image.fromarray(_make_composite(np.array(img), key_gray), 'RGB'),
                        ])
                else:
                    self.frames.extend([[img, None, None] for img in fill_imgs])
                done += n
                if progress_cb:
                    progress_cb(int(done / max(1, h.frame_count) * 90),
                                f"Decoding frame {done} of {h.frame_count}...")

            if h.has_audio and not self.cancelled:
                if progress_cb:
                    progress_cb(95, "Loading audio...")
                # total_size, not getsize: a split clip's path is a folder.
                audio_len = h.total_size - h.audio_offset
                if audio_len > 0:
                    f.seek(0)
                    head = f.read(SWS_HEADER_SIZE)
                    f.seek(h.audio_offset)
                    # The player's own in-memory form (16 ch s16, L on 0, R
                    # on 2) is kept; only what is READ from the file changed.
                    lr = _sws_audio_unpack(f.read(audio_len), head)
                    pcm = np.zeros((len(lr), 16), '<i2')
                    pcm[:, 0], pcm[:, 2] = lr[:, 0], lr[:, 1]
                    self.audio_pcm = pcm.tobytes()
        finally:
            f.close()

        if progress_cb:
            progress_cb(100, "Ready.")


class _GenericFrameCache:
    """Frame cache for TGA sequences and video files (non-SWS)."""
    def __init__(self, path: str, header: _PlayerHeader):
        self.path      = path   # folder for TGA sequences, file path for video
        self.header    = header
        self.frames    = []     # list of [fill_img, key_img, comp_img]
        self.audio_pcm = None


# Frame files a numbered sequence can be made of. Numbered PNGs join up
# exactly as numbered TGAs do (David, 2026-10-28, from a PC tester's report);
# a sequence is always ONE kind, so SEQ_001.png and SEQ_001.tga never mix.
_SEQ_EXTS = ('.tga', '.png')


def _tga_sequence_files(first_tga: str) -> list:
    """Return sorted list of frame paths sharing the same sequence base name and
    kind (.tga or .png) as first_tga."""
    folder = os.path.dirname(os.path.abspath(first_tga))
    ext = Path(first_tga).suffix.lower()
    m = _GENERIC_TGA_RE.match(Path(first_tga).stem)
    if m:
        base = m.group(1)
        result = []
        for f in os.listdir(folder):
            if not f.lower().endswith(ext):
                continue
            fm = _GENERIC_TGA_RE.match(Path(f).stem)
            if fm and fm.group(1) == base:
                result.append(os.path.join(folder, f))
        return sorted(result)
    if ext != '.tga':
        # An unnumbered PNG is a still, never "every PNG in the folder".
        return [os.path.abspath(first_tga)]
    return sorted(
        os.path.join(folder, f)
        for f in os.listdir(folder)
        if f.lower().endswith('.tga')
    )


def sequence_sound_file(first_frame: str, base: str):
    """The WAV that belongs to a TGA sequence, or None (David, 2026-11-23):
    one in the frames' own folder named exactly after the clip, the base with
    its trailing separator taken off (`Goal Sting0000.tga` -> `Goal
    Sting.wav`, `Sting_Goal_001.tga` -> `Sting_Goal.wav`), in any case. That
    is how MacHuna writes it for Sony and Ross (decision 87) and how a Ross
    desk links it. Any other WAV in the folder is not the clip's and is left
    alone; a sequence named by numbers alone has no name to match."""
    stem = (base or '').rstrip('_-. #')
    if not stem:
        return None
    folder = os.path.dirname(os.path.abspath(first_frame))
    want = f"{stem}.wav".casefold()
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for name in sorted(names):
        if name.casefold() == want and os.path.isfile(os.path.join(folder, name)):
            return os.path.join(folder, name)
    return None


def _find_tga_sequences(folder: str) -> list:
    """Scan folder and return list of (base_name, sorted_file_paths) for each TGA sequence found."""
    groups = {}
    for fname in os.listdir(folder):
        ext = Path(fname).suffix.lower()
        if ext not in _SEQ_EXTS:
            continue
        if not os.path.isfile(os.path.join(folder, fname)):
            continue
        m = _GENERIC_TGA_RE.match(Path(fname).stem)
        if m:
            base = m.group(1)
            seq_num = int(m.group(2))
            # Keyed by kind too: a PNG and a TGA sequence of one name stay apart.
            groups.setdefault((base, ext), []).append((seq_num, os.path.join(folder, fname)))
    result = []
    for (base, _ext), entries in sorted(groups.items()):
        if len(entries) >= 2:
            result.append((base, [p for _, p in sorted(entries)]))
    return result


def _player_pcm_from_stereo16(raw_stereo: bytes) -> bytes:
    """Interleaved LE s16 stereo into the player's audio format: 16 channels
    of 16-bit LE at 48kHz, left on channel 1 and right on 3 (the SWS layout)."""
    stereo   = np.frombuffer(raw_stereo, dtype='<i2')
    stereo   = stereo[:len(stereo) // 2 * 2].reshape(-1, 2)
    expanded = np.zeros((len(stereo), 16), dtype='<i2')
    expanded[:, 0] = stereo[:, 0]   # L → ch0  (K-Watch mapping)
    expanded[:, 2] = stereo[:, 1]   # R → ch2  (K-Watch mapping)
    return expanded.tobytes()


def _player_audio_for_eif(eif_path: str):
    """An EIF clip's .eaf in the player's audio format, or None. The player
    used to play every EIF silent: its header said "no audio" unconditionally."""
    pcm = read_eaf_stereo(eaf_path_for(eif_path), log=lambda *a: None)
    return _player_pcm_from_stereo16(pcm) if pcm else None


def _load_tga_frames(tga_files: list, progress_cb=None):
    """Load TGA sequence into (frames, has_key).
    frames = list of [fill_img, key_img, comp_img] PIL Images at PANEL_W × PANEL_H.
    """
    n = len(tga_files)
    frames  = []
    has_key = False

    for i, path in enumerate(tga_files):
        if progress_cb:
            progress_cb(int(i / n * 95), f"Loading frame {i + 1}/{n}...")
        img = Image.open(path)
        if img.mode not in ('RGBA', 'RGB', 'L', 'LA'):
            img = img.convert('RGBA')
        has_alpha = 'A' in img.getbands()
        if has_alpha:
            has_key = True

        fill = img.convert('RGB').resize((PANEL_W, PANEL_H), Image.BILINEAR)

        if has_alpha:
            alpha_arr = np.array(img.split()[3].resize((PANEL_W, PANEL_H), Image.BILINEAR))
            key_img   = Image.fromarray(alpha_arr, 'L')
            comp_img  = Image.fromarray(_make_composite(np.array(fill), alpha_arr), 'RGB')
        else:
            key_img  = None
            comp_img = fill

        frames.append([fill, key_img, comp_img])

    if progress_cb:
        progress_cb(100, "Ready.")
    return frames, has_key


def _load_video_frames(path: str, progress_cb=None):
    """Extract frames from a video file via ffmpeg.
    Returns (frames, fps, frame_count).
    frames = list of [fill_img, None, fill_img] at PANEL_W × PANEL_H.
    Uses subprocess directly (not _run_ffmpeg) so Stop/Cancel don't affect it.
    """
    import json
    ffprobe = _get_ffmpeg_path('ffprobe')
    ffmpeg  = _get_ffmpeg_path('ffmpeg')

    if progress_cb:
        progress_cb(2, "Reading file info...")

    info_result = subprocess.run(
        [ffprobe, '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=r_frame_rate,width,height,nb_frames,pix_fmt',
         '-of', 'json', path],
        capture_output=True, stdin=subprocess.DEVNULL
    )
    info    = json.loads(info_result.stdout or b'{}')
    streams = info.get('streams', [{}])
    s       = streams[0] if streams else {}

    rfr = s.get('r_frame_rate', '25/1')
    try:
        num, den = rfr.split('/')
        fps = float(num) / float(den)
    except Exception:
        fps = 25.0

    width    = int(s.get('width',  1920))
    height   = int(s.get('height', 1080))
    pix_fmt  = s.get('pix_fmt', '')
    # yuva*, rgba, argb, bgra, ya8, etc. all contain 'a' indicating alpha channel
    has_alpha_src = 'a' in pix_fmt

    nb = s.get('nb_frames')
    if nb and nb != 'N/A':
        frame_count_hint = int(nb)
    else:
        cnt = subprocess.run(
            [ffprobe, '-v', 'error', '-select_streams', 'v:0',
             '-count_packets', '-show_entries', 'stream=nb_read_packets',
             '-of', 'json', path],
            capture_output=True, stdin=subprocess.DEVNULL
        )
        cnt_s = json.loads(cnt.stdout or b'{}').get('streams', [{}])
        frame_count_hint = int(cnt_s[0].get('nb_read_packets', 0)) if cnt_s else 0

    # Extract video frames — use rgba when source has alpha so key plane is preserved
    out_pix_fmt     = 'rgba' if has_alpha_src else 'rgb24'
    bytes_per_pixel = 4      if has_alpha_src else 3

    if progress_cb:
        progress_cb(5, f"Extracting frames ({width}×{height} @ {fps:.3f}fps)...")

    proc = subprocess.Popen(
        [ffmpeg, '-i', path, '-f', 'rawvideo', '-pix_fmt', out_pix_fmt, 'pipe:1'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )

    frame_bytes = width * height * bytes_per_pixel
    frames = []
    while True:
        raw = proc.stdout.read(frame_bytes)
        if len(raw) < frame_bytes:
            break
        arr      = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, bytes_per_pixel)
        fill_img = Image.fromarray(arr[:, :, :3], 'RGB').resize((PANEL_W, PANEL_H), Image.BILINEAR)
        if has_alpha_src:
            alpha_rs = np.array(
                Image.fromarray(arr[:, :, 3], 'L').resize((PANEL_W, PANEL_H), Image.BILINEAR)
            )
            key_img  = Image.fromarray(alpha_rs, 'L')
            comp_img = Image.fromarray(_make_composite(np.array(fill_img), alpha_rs), 'RGB')
            frames.append([fill_img, key_img, comp_img])
        else:
            frames.append([fill_img, None, fill_img])
        if progress_cb and frame_count_hint:
            pct = 5 + int(len(frames) / frame_count_hint * 78)
            progress_cb(min(pct, 83), f"Extracting frame {len(frames)}...")

    proc.wait()

    # Extract audio — convert to 16-channel 16-bit LE PCM at 48kHz (player format)
    audio_pcm = None
    if progress_cb:
        progress_cb(86, "Extracting audio...")
    audio_result = subprocess.run(
        [ffmpeg, '-i', path, '-vn', '-ac', '2', '-ar', '48000', '-f', 's16le', 'pipe:1'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )
    raw_stereo = audio_result.stdout
    if raw_stereo:
        audio_pcm = _player_pcm_from_stereo16(raw_stereo)

    if progress_cb:
        progress_cb(100, "Ready.")
    return frames, fps, len(frames), audio_pcm, has_alpha_src


class PlayerAudio:
    """Plays 16-bit LE PCM audio (16ch, 48kHz) via sounddevice. L=ch0, R=ch2."""

    def __init__(self, pcm_bytes: bytes, fps: float, frame_count: int):
        self.pcm_bytes   = pcm_bytes
        self.fps         = fps
        self.frame_count = frame_count
        self._stream     = None
        self._thread     = None
        self._stop_event = threading.Event()
        self._pos        = 0

    def start(self, frame_index: int = 0):
        self.stop()
        samples_per_frame = round(48000 / self.fps)
        bytes_per_frame   = samples_per_frame * 2 * 16
        self._pos         = frame_index * bytes_per_frame
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._play, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._stream = None

    def _play(self):
        if not HAS_AUDIO:
            return
        try:
            pcm_slice = self.pcm_bytes[self._pos:]
            if not pcm_slice:
                return
            samples = np.frombuffer(pcm_slice, dtype='<i2')
            total_samples = len(samples) // 16
            if total_samples == 0:
                return
            samples = samples[:total_samples * 16].reshape(-1, 16)
            stereo = np.zeros((total_samples, 2), dtype=np.float32)
            stereo[:, 0] = samples[:, 0].astype(np.float32) / 32768.0
            stereo[:, 1] = samples[:, 2].astype(np.float32) / 32768.0

            self._stream = None
            time.sleep(0.05)
            if self._stop_event.is_set():
                return
            self._stream = sd.OutputStream(samplerate=48000, channels=2, dtype='float32')
            self._stream.start()

            chunk_size = 4800
            pos = 0
            while pos < len(stereo) and not self._stop_event.is_set():
                self._stream.write(stereo[pos:pos + chunk_size])
                pos += chunk_size
        except Exception as e:
            print(f"Audio playback error: {e}")
        finally:
            try:
                if self._stream:
                    self._stream.stop()
                    self._stream.close()
            except Exception:
                pass


def _player_compute_rms(pcm_bytes: bytes, frame_idx: int, fps: float) -> tuple:
    """Return (left_db, right_db) RMS levels for the given frame."""
    samples_per_frame = round(48000 / fps)
    bytes_per_frame   = samples_per_frame * 2 * 16
    start             = frame_idx * bytes_per_frame
    if start >= len(pcm_bytes):
        return (-80.0, -80.0)
    chunk = np.frombuffer(pcm_bytes[start:start + bytes_per_frame], dtype='<i2')
    total = len(chunk) // 16
    if total == 0:
        return (-80.0, -80.0)
    chunk = chunk[:total * 16].reshape(-1, 16)
    left  = chunk[:, 0].astype(np.float32) / 32768.0
    right = chunk[:, 2].astype(np.float32) / 32768.0
    rms_l = np.sqrt(np.mean(left  ** 2)) if len(left)  else 0.0
    rms_r = np.sqrt(np.mean(right ** 2)) if len(right) else 0.0
    db_l  = 20 * np.log10(rms_l) if rms_l > 0 else -80.0
    db_r  = 20 * np.log10(rms_r) if rms_r > 0 else -80.0
    return (max(-80.0, db_l), max(-80.0, db_r))


class SWSPlayer(tk.Toplevel):
    """Video Player window -- launched from MacHuna as a non-modal Toplevel."""

    def __init__(self, parent, initial_dir: str = ''):
        super().__init__(parent)
        self.title("Video Player")
        self.resizable(False, False)
        self._initial_dir = initial_dir

        self._cache: Optional[PlayerFrameCache] = None
        self._current_frame = 0
        self._playing = False
        self._play_thread = None
        self._stop_event = threading.Event()
        self._audio_player: Optional[PlayerAudio] = None
        self._tk_images = {}
        self._photo_fill = []
        self._photo_key  = []
        self._photo_comp = []

        self._build_ui()

        # Centre over parent window
        self.update_idletasks()
        px = parent.winfo_x() + (parent.winfo_width()  - self.winfo_width())  // 2
        py = parent.winfo_y() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{px}+{py}")

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        pad = 4

        # Info strip
        info_frame = tk.Frame(self)
        info_frame.pack(fill='x', padx=pad, pady=(pad, 0))
        self._info_var = tk.StringVar(value="No file loaded")
        tk.Label(info_frame, textvariable=self._info_var,
                 font=('Helvetica', 11)).pack(side='left')

        # Quad panel grid
        quad = tk.Frame(self)
        quad.pack(padx=pad, pady=pad)

        label_cfg  = dict(font=('Helvetica', 10), anchor='w')
        canvas_cfg = dict(width=PANEL_W, height=PANEL_H,
                          bg='#888888', highlightthickness=1,
                          highlightbackground='#cccccc')

        fill_col = tk.Frame(quad)
        fill_col.grid(row=0, column=0, padx=(0, pad//2), pady=(0, pad//2))
        tk.Label(fill_col, text="Fill", **label_cfg).pack(fill='x')
        self._fill_canvas = tk.Canvas(fill_col, **canvas_cfg)
        self._fill_canvas.pack()
        self._fill_item = self._fill_canvas.create_image(0, 0, anchor='nw')

        key_col = tk.Frame(quad)
        key_col.grid(row=0, column=1, padx=(pad//2, 0), pady=(0, pad//2))
        tk.Label(key_col, text="Key", **label_cfg).pack(fill='x')
        self._key_canvas = tk.Canvas(key_col, **canvas_cfg)
        self._key_canvas.pack()
        self._key_item = self._key_canvas.create_image(0, 0, anchor='nw')

        comp_col = tk.Frame(quad)
        comp_col.grid(row=1, column=0, padx=(0, pad//2), pady=(pad//2, 0))
        tk.Label(comp_col, text="Composite", **label_cfg).pack(fill='x')
        self._comp_canvas = tk.Canvas(comp_col, **canvas_cfg)
        self._comp_canvas.pack()
        self._comp_item = self._comp_canvas.create_image(0, 0, anchor='nw')

        meter_col = tk.Frame(quad)
        meter_col.grid(row=1, column=1, padx=(pad//2, 0), pady=(pad//2, 0))
        tk.Label(meter_col, text="Audio", **label_cfg).pack(fill='x')
        self._meter_canvas = tk.Canvas(meter_col, **canvas_cfg)
        self._meter_canvas.pack()
        self._draw_meters(-80.0, -80.0)

        # Transport controls
        transport = tk.Frame(self)
        transport.pack(pady=(0, pad))

        self._cue_btn   = ttk.Button(transport, text="⏮  Cue",   command=self._on_cue)
        self._play_btn  = ttk.Button(transport, text="▶  Play",  command=self._on_play)
        self._pause_btn = ttk.Button(transport, text="⏸  Pause", command=self._on_pause)
        self._stop_btn  = ttk.Button(transport, text="⏹  Stop",  command=self._on_stop)

        self._cue_btn.pack(side='left', padx=4)
        self._play_btn.pack(side='left', padx=4)
        self._pause_btn.pack(side='left', padx=4)
        self._stop_btn.pack(side='left', padx=4)

        self._frame_var = tk.StringVar(value="Frame: --/--")
        tk.Label(transport, textvariable=self._frame_var,
                 font=('Helvetica', 11)).pack(side='left', padx=12)

        ttk.Button(transport, text="Open...",
                   command=self._open_file).pack(side='right', padx=4)

        # Status / progress
        status_frame = tk.Frame(self)
        status_frame.pack(fill='x', padx=pad, pady=(0, pad))
        self._status_var = tk.StringVar(value="Click Open… to select an SWS, EIF, TGA, or video file.")
        tk.Label(status_frame, textvariable=self._status_var,
                 font=('Helvetica', 10), anchor='w').pack(side='left', fill='x', expand=True)
        self._progress = ttk.Progressbar(status_frame, length=200, mode='determinate')
        self._progress.pack(side='right', padx=(8, 0))

    # ── File open ────────────────────────────────────────────

    def _open_file(self):
        path = filedialog.askopenfilename(
            title="Open File",
            parent=self,
            initialdir=self._initial_dir if self._initial_dir else None,
        )
        if not path:
            return
        self._initial_dir = str(Path(path).parent)

        # A split clip is a folder, and the macOS dialog navigates into folders
        # rather than selecting them - so the user arrives at a chunk, not the
        # clip. Accept either.
        if resolve_split(path):
            self._load_sws(path)
            return

        ext = Path(path).suffix.lower()
        if ext == '.sws':
            self._load_sws(path)
        elif ext == '.eif':
            self._load_eif(path)
        elif ext == '.tga':
            self._load_tga(path)
        else:
            self._load_video(path)

    def _reset_display(self):
        self._on_stop()
        # Release the previous clip's images from the permanent generation
        # before dropping them. gc.freeze() after a load stops them being
        # scanned during playback; without this pairing they would never be
        # collected at all and every clip opened would leak.
        gc.unfreeze()
        self._photo_fill = []
        self._photo_key  = []
        self._photo_comp = []
        self._fill_canvas.itemconfigure(self._fill_item, image='')
        self._key_canvas.itemconfigure(self._key_item, image='')
        self._key_canvas.delete('nokey')
        self._comp_canvas.itemconfigure(self._comp_item, image='')
        self._draw_meters(-80.0, -80.0)
        self._frame_var.set("Frame: --/--")

    def _load_sws(self, path: str):
        self._reset_display()

        try:
            header = SWSHeader(path)
        except Exception as e:
            messagebox.showerror("Invalid File", str(e), parent=self)
            return

        self.title(f"Video Player — {Path(path).name}")
        flags = []
        if header.auto_play:  flags.append("Auto Play")
        if header.loop_play:  flags.append("Loop Play")
        flags_str = f"  [{', '.join(flags)}]" if flags else ""
        std = header.standard.replace('/', '')
        tc  = _fmt_timecode(header.frame_count, header.fps)
        # Say when a clip is split, so it is clear the whole thing is loaded
        # rather than one part of it.
        split_str = f"  Split: {len(header.parts)} parts" if header.parts else ""
        self._info_var.set(
            f"SWS  {std}  {header.frame_count}frms  {tc}  "
            f"Key: {'Yes' if header.has_key else 'No'}  "
            f"Audio: {'Yes' if header.has_audio else 'No'}"
            f"{flags_str}{split_str}"
        )
        self._status_var.set("Loading frames...")
        self._progress['value'] = 0

        if not header.has_key:
            self._key_canvas.create_text(
                PANEL_W // 2, PANEL_H // 2,
                text="No key plane", fill='#555555',
                font=('Helvetica', 14), tags='nokey'
            )

        self.update()

        def load():
            def progress(pct, msg):
                self.after(0, lambda: self._on_progress(pct, msg))
            try:
                cache = PlayerFrameCache(path, header, progress_cb=progress)
                self.after(0, lambda: self._on_load_complete(cache, header))
            except Exception as e:
                import traceback; traceback.print_exc()
                msg = str(e)
                self.after(0, lambda m=msg: self._on_load_error(m))

        threading.Thread(target=load, daemon=True).start()

    def _load_tga(self, path: str):
        fps = self._ask_fps()
        if fps is None:
            return
        self._reset_display()
        tga_files = _tga_sequence_files(path)
        n         = len(tga_files)
        folder    = os.path.dirname(os.path.abspath(path))
        self.title(f"Video Player — {Path(folder).name}")
        self._format_label = "TGA"
        self._info_var.set(f"TGA sequence  {n}frms  {fps}fps — loading...")
        self._status_var.set("Loading TGA frames...")
        self._progress['value'] = 0
        self.update()

        def load():
            def progress(pct, msg):
                self.after(0, lambda: self._on_progress(pct, msg))
            try:
                frames, has_key = _load_tga_frames(tga_files, progress)
                hdr   = _PlayerHeader(fps=fps, frame_count=n, has_key=has_key)
                cache = _GenericFrameCache(folder, hdr)
                cache.frames = frames
                self.after(0, lambda: self._on_load_complete(cache, hdr))
            except Exception as e:
                import traceback; traceback.print_exc()
                msg = str(e)
                self.after(0, lambda m=msg: self._on_load_error(m))

        threading.Thread(target=load, daemon=True).start()

    def _load_video(self, path: str):
        self._reset_display()
        self.title(f"Video Player — {Path(path).name}")
        self._format_label = Path(path).suffix.upper().lstrip('.')
        self._info_var.set("Video — loading...")
        self._status_var.set("Extracting frames...")
        self._progress['value'] = 0
        self.update()

        def load():
            def progress(pct, msg):
                self.after(0, lambda: self._on_progress(pct, msg))
            try:
                frames, fps, frame_count, audio_pcm, has_key = _load_video_frames(path, progress)
                hdr   = _PlayerHeader(fps=fps, frame_count=frame_count,
                                      has_key=has_key, has_audio=bool(audio_pcm))
                cache = _GenericFrameCache(path, hdr)
                cache.frames    = frames
                cache.audio_pcm = audio_pcm
                self.after(0, lambda: self._on_load_complete(cache, hdr))
            except Exception as e:
                import traceback; traceback.print_exc()
                msg = str(e)
                self.after(0, lambda m=msg: self._on_load_error(m))

        threading.Thread(target=load, daemon=True).start()

    def _load_eif(self, path: str):
        self._reset_display()
        try:
            header = EIFHeader(path)
        except Exception as e:
            messagebox.showerror("Invalid File", str(e), parent=self)
            return
        fps  = header.fps
        n    = header.frame_count
        name = header.clip_name or Path(path).stem
        self.title(f"Video Player — {name}")
        self._format_label = "EIF"
        self._info_var.set(f"EIF  {name}  {n}frms  {fps:.3f}fps — loading...")
        self._status_var.set("Loading EIF frames...")
        self._progress['value'] = 0
        self.update()

        def load():
            def progress(pct, msg):
                self.after(0, lambda: self._on_progress(pct, msg))
            try:
                frames = _load_eif_frames(path, header, progress)
                pcm    = _player_audio_for_eif(path)
                hdr    = _PlayerHeader(fps=fps, frame_count=n, has_key=True,
                                       has_audio=pcm is not None)
                cache  = _GenericFrameCache(path, hdr)
                cache.frames    = frames
                cache.audio_pcm = pcm
                self.after(0, lambda: self._on_load_complete(cache, hdr))
            except Exception as e:
                import traceback; traceback.print_exc()
                msg = str(e)
                self.after(0, lambda m=msg: self._on_load_error(m))

        threading.Thread(target=load, daemon=True).start()

    def _ask_fps(self, label: str = "Select frame rate for this TGA sequence:") -> Optional[float]:
        """Show a small dialog to pick frame rate."""
        result = [None]
        dlg = tk.Toplevel(self)
        dlg.title("Frame Rate")
        dlg.resizable(False, False)
        dlg.transient(self)

        tk.Label(dlg, text=label,
                 font=('Helvetica', 12)).pack(padx=16, pady=(16, 8))

        fps_var = tk.StringVar(value="25")
        cb = ttk.Combobox(dlg, textvariable=fps_var, width=10,
                          values=["23.976", "25", "29.97", "30", "50", "59.94", "60"],
                          state='readonly')
        cb.pack(padx=16, pady=8)

        def ok():
            try:
                result[0] = float(fps_var.get())
            except ValueError:
                result[0] = 25.0
            dlg.destroy()

        def cancel():
            dlg.destroy()

        btn_row = tk.Frame(dlg)
        btn_row.pack(pady=(0, 16))
        ttk.Button(btn_row, text="OK",     command=ok).pack(side='left', padx=8)
        ttk.Button(btn_row, text="Cancel", command=cancel).pack(side='left', padx=8)

        dlg.update_idletasks()
        px = self.winfo_x() + (self.winfo_width()  - dlg.winfo_width())  // 2
        py = self.winfo_y() + (self.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{px}+{py}")
        dlg.grab_set()
        dlg.focus_force()

        self.wait_window(dlg)
        return result[0]

    def _on_progress(self, pct: int, msg: str):
        self._progress['value'] = pct
        self._status_var.set(msg)
        self.update_idletasks()

    def _on_load_complete(self, cache, header):
        self._cache = cache
        self._current_frame = 0
        self._progress['value'] = 100
        n = len(cache.frames)

        self._status_var.set("Converting frames for display...")
        self.update_idletasks()

        self._photo_fill = []
        self._photo_key  = []
        self._photo_comp = []
        for fill_img, key_img, comp_img in cache.frames:
            self._photo_fill.append(ImageTk.PhotoImage(fill_img))
            self._photo_key.append(ImageTk.PhotoImage(key_img) if key_img else None)
            self._photo_comp.append(ImageTk.PhotoImage(comp_img) if comp_img else None)

        # Two measures against the first-play stutter. Both are cheap and both
        # are UNPROVEN: the stutter is reduced or not, we cannot tell, and it is
        # certainly not eliminated. Kept because the cost was measured at
        # effectively nothing (0.35s on a 1000-frame clip, 0.04s on a short one,
        # against a 24-second load) and there is no evidence they do not help.
        # Do not treat them as load-bearing, and do not remove them assuming
        # they are useless - neither is established.
        #
        #  1. Draw every frame once now, while the status bar already says the
        #     player is busy, so whatever macOS does lazily on an image's first
        #     appearance is paid for here instead of mid-playback.
        #  2. Move the several thousand image objects out of the garbage
        #     collector's reach. Nothing here is ever collected while the clip
        #     is loaded, so scanning them can only cost time.
        #
        # The likely real cause is in _playback_loop: it schedules each frame
        # and then sleeps a fixed interval without ever checking the previous
        # frame was drawn. With no back-pressure, drawing that runs over budget
        # queues callbacks and they arrive in bunches. Fixing that means pacing
        # against display completion rather than a fixed sleep - real work, on a
        # player whose job is a confidence check, so deliberately not attempted.
        self._status_var.set("Preparing playback...")
        self.update_idletasks()
        for photo in self._photo_fill:
            self._fill_canvas.itemconfigure(self._fill_item, image=photo)
        self._fill_canvas.update_idletasks()
        gc.freeze()

        # Update info bar for TGA/video (SWS info already set before load thread)
        if isinstance(header, _PlayerHeader):
            tc      = _fmt_timecode(n, header.fps)
            fps_str = f"{header.fps:.3f}".rstrip('0').rstrip('.')
            fmt     = getattr(self, '_format_label', '')
            prefix  = f"{fmt}  " if fmt else ""
            self._info_var.set(
                f"{prefix}{fps_str}fps  {n}frms  {tc}  "
                f"Key: {'Yes' if header.has_key else 'No'}  Audio: {'Yes' if header.has_audio else 'No'}"
            )

        if not header.has_key:
            self._key_canvas.delete('nokey')
            self._key_canvas.create_text(
                PANEL_W // 2, PANEL_H // 2,
                text="No key plane", fill='#555555',
                font=('Helvetica', 14), tags='nokey'
            )

        has_audio_str = "with audio" if cache.audio_pcm else "no audio"
        try:
            sz_mb    = os.path.getsize(cache.path) / 1024 / 1024
            size_str = f"  ({sz_mb:.1f} MB)"
        except OSError:
            size_str = ""
        self._status_var.set(
            f"Loaded {n} frame{'s' if n != 1 else ''}  {has_audio_str}{size_str}"
        )
        self._show_frame(0)

        if not HAS_AUDIO and header.has_audio:
            self._status_var.set(
                self._status_var.get() +
                "  [sounddevice not installed -- audio meters only]"
            )

    def _on_load_error(self, msg: str):
        self._status_var.set(f"Error: {msg}")
        messagebox.showerror("Load Error", msg, parent=self)

    # ── Frame display ─────────────────────────────────────────

    def _show_frame(self, idx: int):
        if not self._cache or not self._photo_fill or idx >= len(self._photo_fill):
            return

        photo = self._photo_fill[idx]
        self._tk_images['fill'] = photo
        self._fill_canvas.itemconfigure(self._fill_item, image=photo)

        key_photo = self._photo_key[idx] if self._photo_key else None
        if key_photo:
            self._key_canvas.delete('nokey')
            self._tk_images['key'] = key_photo
            self._key_canvas.itemconfigure(self._key_item, image=key_photo)
        else:
            self._key_canvas.itemconfigure(self._key_item, image='')
            self._key_canvas.delete('nokey')
            self._key_canvas.create_text(
                PANEL_W // 2, PANEL_H // 2,
                text="No key plane", fill='#555555',
                font=('Helvetica', 14), tags='nokey'
            )

        comp_photo = self._photo_comp[idx] if self._photo_comp else None
        if comp_photo:
            self._tk_images['comp'] = comp_photo
            self._comp_canvas.itemconfigure(self._comp_item, image=comp_photo)

        if self._cache.audio_pcm:
            l_db, r_db = _player_compute_rms(
                self._cache.audio_pcm, idx, self._cache.header.fps
            )
            self._draw_meters(l_db, r_db)
        else:
            self._draw_meters(None, None)

        self._frame_var.set(f"Frame: {idx + 1}/{len(self._cache.frames)}")
        self._current_frame = idx

    # ── Audio meters ──────────────────────────────────────────

    def _draw_meters(self, l_db, r_db):
        c = self._meter_canvas
        c.delete('all')
        w, h = PANEL_W, PANEL_H
        c.create_rectangle(0, 0, w, h, fill='#111111', outline='')

        if l_db is None:
            c.create_text(w // 2, h // 2,
                          text="No audio", fill='#999999', font=('Helvetica', 14))
            return

        bar_w = 60; gap = 40
        x_l = (w - bar_w * 2 - gap) // 2
        x_r = x_l + bar_w + gap
        top = 30; bottom = h - 40
        bar_h = bottom - top
        db_min = -60.0; db_max = 0.0

        def db_to_y(db):
            clamped = max(db_min, min(db_max, db))
            return bottom - int((clamped - db_min) / (db_max - db_min) * bar_h)

        def bar_colour(db):
            if db > -6:   return '#ff4444'
            if db > -18:  return '#ffcc00'
            return '#44cc44'

        for db, x in [(l_db, x_l), (r_db, x_r)]:
            c.create_rectangle(x, top, x + bar_w, bottom, fill='#222222', outline='')
            y = db_to_y(db)
            if y < bottom:
                c.create_rectangle(x, y, x + bar_w, bottom,
                                   fill=bar_colour(db), outline='')
            for mark_db in [-60, -48, -36, -24, -18, -12, -6, 0]:
                my = db_to_y(float(mark_db))
                c.create_line(x, my, x + bar_w, my, fill='#444444', width=1)
                c.create_text(x - 4, my, text=str(mark_db),
                              fill='#666666', font=('Helvetica', 8), anchor='e')

        c.create_text(x_l + bar_w // 2, bottom + 14, text="L",
                      fill='#888888', font=('Helvetica', 11))
        c.create_text(x_r + bar_w // 2, bottom + 14, text="R",
                      fill='#888888', font=('Helvetica', 11))
        c.create_text(w // 2, 14, text="Audio Levels (dBFS)",
                      fill='#666666', font=('Helvetica', 10))

    # ── Transport ─────────────────────────────────────────────

    def _on_cue(self):
        self._on_stop()

    def _on_play(self):
        if not self._cache or self._playing:
            return
        self._playing = True
        self._stop_event.clear()
        if self._cache.audio_pcm and HAS_AUDIO:
            self._audio_player = PlayerAudio(
                self._cache.audio_pcm,
                self._cache.header.fps,
                len(self._cache.frames)
            )
            self._audio_player.start(self._current_frame)
        self._play_thread = threading.Thread(
            target=self._playback_loop, daemon=True
        )
        self._play_thread.start()

    def _on_pause(self):
        if not self._playing:
            return
        self._playing = False
        self._stop_event.set()
        if self._audio_player:
            self._audio_player.stop()

    def _on_stop(self):
        self._playing = False
        self._stop_event.set()
        if self._audio_player:
            self._audio_player.stop()
            self._audio_player = None
        self._current_frame = 0
        if self._cache:
            self.after(0, lambda: self._show_frame(0))

    def _playback_loop(self):
        if not self._cache:
            return
        fps       = self._cache.header.fps
        frame_dur = 1.0 / fps
        n_frames  = len(self._cache.frames)
        idx       = self._current_frame
        loop      = self._cache.header.loop_play

        # Use absolute origin time so sleep overshoot in one frame is
        # automatically recovered in the next, preventing drift accumulation.
        t_origin  = time.perf_counter()
        frame_num = 0

        while not self._stop_event.is_set():
            captured = idx
            self.after(0, lambda i=captured: self._show_frame(i))
            idx += 1
            frame_num += 1
            if idx >= n_frames:
                if loop:
                    idx = 0
                    t_origin  = time.perf_counter()
                    frame_num = 0
                    if self._audio_player:
                        self._audio_player.stop()
                        self._audio_player = PlayerAudio(
                            self._cache.audio_pcm,
                            self._cache.header.fps,
                            n_frames
                        )
                        self._audio_player.start(0)
                else:
                    self._playing = False
                    self.after(0, self._on_playback_ended)
                    return
            sleep = (t_origin + frame_num * frame_dur) - time.perf_counter()
            if sleep > 0:
                time.sleep(sleep)

    def _on_playback_ended(self):
        self._playing = False
        if self._audio_player:
            self._audio_player.stop()
            self._audio_player = None
        self._on_cue()

    # ── Close ─────────────────────────────────────────────────

    def _on_close(self):
        self._on_stop()
        self.destroy()



# ─────────────────────────────────────────────────────────────
#  Hula — SWS / MOV Extractor (integrated from DNSVision/Hula)
#  Converts .SWS, .EIF or .MOV files to QuickTime MOV, K-Frame TGA,
#  or Sony TGA format.
#  K-Frame TGA confirmed on a live K-Frame on 2026-10-07 from MOV, EIF and
#  SWS sources (Image Store > Library, import as Sequence). Sony TGA warning
#  lifted by David on 2026-10-08; not yet loaded on a Sony desk in testing.
# ─────────────────────────────────────────────────────────────

# Outputs written to spec but never loaded on the desk they are for, stated
# once per batch in the log. EMPTIED 2026-10-08: K-Frame EIF and K-Frame TGA
# were confirmed on a live K-Frame on 2026-10-07, and David lifted the Sony
# TGA warning on his own judgement. The mechanism stays for the next output.
UNVERIFIED_OUTPUT_NOTES = {}


# Not "unverified" but "not written yet": features known to be absent, kept
# apart from the hardware-unverified notes so the two are never conflated. Its
# one entry, EIF audio, was retired on 2026-10-08 when .eaf writing landed.
# The mechanism stays for the next one.
MISSING_FEATURE_NOTES = {}


def missing_feature_note(output_name):
    """Something known not to work for this output, or None."""
    return MISSING_FEATURE_NOTES.get(output_name)


def unverified_output_note(output_name):
    """The note for an output that has never been hardware-tested, or None.

    Kahuna SWS is deliberately absent: it is confirmed on a live Kahuna mainframe
    across all seven standards, so warning about it would be false caution.
    """
    return UNVERIFIED_OUTPUT_NOTES.get(output_name)


HULA_TARGET_QUICKTIME_MOV = "QuickTime MOV"
HULA_TARGET_KFRAME_TGA = "K-Frame TGA"   # confirmed on a live K-Frame, 2026-10-07
HULA_TARGET_SONY_TGA    = "Sony TGA"
# Swift decision 89 (2026-11-23): Sony TGA with long names, for the XVS-9000,
# XVS-G1 and MLS-X1 (shown as "XVS / MLS TGA (32CHAR)"; "Sony TGA" is shown
# as "MVS TGA (4CHAR)").
HULA_TARGET_SONY_LONG_TGA = "Sony Long TGA"
# Swift decision 85: Sony's frames, Ross naming, TWO entries (David, 2026-11-23):
# the Acuity manual (and a Vision, tested) wants frame 0; the Carbonite manual,
# and a Ross contact, say a Carbonite reads from _001 and skips _000.
HULA_TARGET_ACUITY_TGA    = "Acuity / Vision TGA"   # Name_0000.tga
HULA_TARGET_CARBONITE_TGA = "Carbonite TGA"         # Name_001.tga
_ROSS_TGA_TARGETS = (HULA_TARGET_ACUITY_TGA, HULA_TARGET_CARBONITE_TGA)
_SONY_TGA_TARGETS = (HULA_TARGET_SONY_TGA, HULA_TARGET_SONY_LONG_TGA)
_HULA_TGA_TARGETS = {HULA_TARGET_KFRAME_TGA, *_SONY_TGA_TARGETS, *_ROSS_TGA_TARGETS}

# Header field offsets for SWS read side (Hula uses read only)
_HULA_OFF_STD_CODE = 0x188
_HULA_OFF_WIDTH    = 0x190
_HULA_OFF_HEIGHT   = 0x194
_HULA_OFF_PLANE_SZ = 0x1A0
_HULA_OFF_FRAMES   = 0x1A4
_HULA_OFF_PLAY_CNT    = 0x1A8
_HULA_OFF_FMT_VARIANT = 0x18C
_HULA_OFF_AUD_OFF     = 0x1E8
_HULA_OFF_AUD_FMT     = 0x1EC

# FPS lookup (same as SWSHeader in player section -- kept separate for clarity)
_HULA_STD_CODE_FPS = {
    0x4923: 50.0,  0x4921: 59.94, 0x4925: 25.0,
    0x4813: 50.0,  0x4814: 59.94, 0x4817: 50.0,
    0x4816: 59.94,
}


class HulaSWSHeader:
    """Parse the 512-byte SWS header for Hula's read-only use."""

    def __init__(self, path: str):
        # A split SWS is a folder of parts; its header is in the first.
        self.parts = resolve_split(path)
        self.total_size = sws_size(path)
        with open_sws(path) as f:
            raw = f.read(SWS_HEADER_SIZE)
        if len(raw) < SWS_HEADER_SIZE:
            raise ValueError("File too small to be a valid SWS file.")
        if raw[0:16] != SWS_MAGIC:
            raise ValueError(f"Not a valid SWS file (bad magic: {raw[0:16]!r})")
        self.data_offset = sws_data_offset(raw)
        self.width       = struct.unpack_from('>I', raw, _HULA_OFF_WIDTH)[0]
        self.height      = struct.unpack_from('>I', raw, _HULA_OFF_HEIGHT)[0]
        self.plane_size  = struct.unpack_from('>I', raw, _HULA_OFF_PLANE_SZ)[0]
        self.frame_count = struct.unpack_from('>I', raw, _HULA_OFF_FRAMES)[0]
        self.play_count  = struct.unpack_from('>I', raw, _HULA_OFF_PLAY_CNT)[0]
        self.has_key     = (self.play_count > 0)
        aud_off_div32    = struct.unpack_from('>I', raw, _HULA_OFF_AUD_OFF)[0]
        aud_fmt          = struct.unpack_from('>I', raw, _HULA_OFF_AUD_FMT)[0]
        self.has_audio   = (aud_off_div32 > 0 and aud_fmt == 0x03000000)
        self.audio_offset = aud_off_div32 * 32 if self.has_audio else 0
        if self.parts and not self.has_key:
            # MacHuna before v1.13.1 blanked 0x1A8 in every split, keyed or
            # not (963 loaded keyless on a Kahuna). Count the planes instead,
            # as the player's SWSHeader does.
            end = self.audio_offset if self.has_audio else self.total_size
            self.has_key = (end - self.data_offset) // max(1, self.plane_size) > self.frame_count
        std_code         = struct.unpack_from('>I', raw, _HULA_OFF_STD_CODE)[0]
        self.fmt_variant = struct.unpack_from('>I', raw, _HULA_OFF_FMT_VARIANT)[0]
        self.fps         = self._get_fps(std_code, self.fmt_variant)
        self.standard    = FORMAT_VARIANT_DISPLAY.get(self.fmt_variant, f'0x{self.fmt_variant:02x}')

    @staticmethod
    def _get_fps(std_code: int, fmt_variant: int = 0) -> float:
        if fmt_variant in FORMAT_VARIANT_FPS:
            return FORMAT_VARIANT_FPS[fmt_variant]
        # Fallback for third-party files with unrecognised format variant
        low16 = std_code & 0xFFFF
        if low16 in _HULA_STD_CODE_FPS:
            return _HULA_STD_CODE_FPS[low16]
        for mask in [~0x04 & 0xFFFF, ~0x08 & 0xFFFF, ~0x0C & 0xFFFF]:
            if (low16 & mask) in _HULA_STD_CODE_FPS:
                return _HULA_STD_CODE_FPS[low16 & mask]
        return 25.0

    def __repr__(self):
        return (f"HulaSWSHeader({self.width}x{self.height}, "
                f"frames={self.frame_count}, plane_size={self.plane_size}, "
                f"has_key={self.has_key}, has_audio={self.has_audio}, fps={self.fps})")


def _hula_decode_frame(fill_bytes: bytes, key_bytes: bytes,
                       width: int, height: int):
    """Decode one frame from fill and key plane slices.
    Returns (rgb uint8 HxWx3, alpha uint8 HxW).
    Reuses the v210 decoder already present in machuna.py."""
    fill_yuv = _v210_plane_to_yuv(fill_bytes, width, height, 1)
    rgb      = _yuv_to_rgb8(fill_yuv[0])
    if key_bytes:
        key_yuv = _v210_plane_to_yuv(key_bytes, width, height, 1)
        alpha   = _yuv_to_gray8(key_yuv[0])
    else:
        alpha = np.full((height, width), 255, dtype=np.uint8)
    return rgb, alpha


def _hula_extract_audio_stereo(sws_path: str, header: HulaSWSHeader,
                                tmp_dir: str, log=print):
    """The SWS's programme left and right as a stereo s16 temp file, from
    either layout (_sws_audio_unpack)."""
    if not header.has_audio:
        return None
    file_size  = sws_size(sws_path)
    audio_size = file_size - header.audio_offset
    if audio_size <= 0:
        return None
    with open_sws(sws_path) as f:
        head = f.read(SWS_HEADER_SIZE)
        f.seek(header.audio_offset)
        raw = f.read(audio_size)
    stereo = _sws_audio_unpack(raw, head).astype('<i2')
    total  = len(stereo)
    if total == 0:
        return None
    stereo_path = os.path.join(tmp_dir, 'hula_audio_stereo.pcm')
    stereo.tofile(stereo_path)
    log(f"  Audio extracted: {total} samples, stereo")
    return stereo_path


def sony_clip_name(name) -> str:
    """A Sony clip name: exactly four ASCII letters or digits, uppercased.

    Decision M (David, 2026-10-08). It names the folder and starts every frame
    name (WIPE0000.tga). A shorter name used to be padded with spaces in the
    frame names and a longer one cut short without a word, so both are now
    refused before anything is written."""
    v = (name or '').strip()
    if len(v) != 4 or not (v.isascii() and v.isalnum()):
        raise ValueError(f"Sony clip names are exactly 4 letters or digits - "
                         f"{v!r} is not one")
    return v.upper()


ROSS_NAME_MAX = 32       # Ross's own limit (Acuity/Vision docs)
ROSS_NAME_SHOWN = 12     # a Vision's menus show 12 or fewer (a note, not a limit)
_ROSS_NAME_OK = re.compile(r'[A-Za-z0-9 _-]+')


def ross_clip_name(name) -> str:
    """A Ross clip name (Swift decision 85, David 2026-11-22): letters, digits,
    spaces, dashes and underscores, 1-32 characters, not starting with an
    underscore (Carbonite), case kept. It names the folder and every frame
    (`Goal Wipe/Goal Wipe_0000.tga`), and a Ross desk links a WAV only by the
    same name, so a bad name is refused rather than quietly changed."""
    v = (name or '').strip()
    if not v or len(v) > ROSS_NAME_MAX or not _ROSS_NAME_OK.fullmatch(v) or v[0] == '_':
        raise ValueError(f"Ross clip names are 1-{ROSS_NAME_MAX} letters, digits, spaces, "
                         f"dashes or underscores, not starting with an underscore - "
                         f"{v!r} is not one")
    return v


def ross_tidy_name(source_name) -> str:
    """A Ross clip name made from a source's name, for the app's default: accents
    dropped, each run of anything else made one underscore, no underscore or
    space at the start, cut to 32. Always passes ross_clip_name."""
    import unicodedata
    v = unicodedata.normalize('NFKD', str(source_name or '')).encode('ascii', 'ignore').decode()
    v = re.sub(r'[^A-Za-z0-9 _-]+', '_', v).lstrip(' _')
    v = v[:ROSS_NAME_MAX].rstrip(' _')
    return v or 'CLIP'


SONY_LONG_NAME_MAX = 32     # XVS-9000 manual; 8-32 loaded on an MLS-X1 (2026-11-23)
SONY_LONG_NAME_SHOWN = 20   # an XVS-G1 / MLS-X1 panel shows 20 (a note, not a limit)


def sony_long_clip_name(name) -> str:
    """A long Sony clip name (Swift decision 89): letters, digits, spaces,
    dashes and underscores, 1-32 characters, case kept, and not ending in a
    digit: Sony desks take a trailing number as the frame number (the XVS
    manuals: MON101, MON102.. import as "MON"), so "Goal 2" + "0000" would
    be misread. It names the folder and every frame (`Goal Sting/Goal
    Sting0000.tga`)."""
    v = (name or '').strip()
    if (not v or len(v) > SONY_LONG_NAME_MAX or not _ROSS_NAME_OK.fullmatch(v)
            or v[-1].isdigit()):
        raise ValueError(f"Long Sony clip names are 1-{SONY_LONG_NAME_MAX} letters, digits, "
                         f"spaces, dashes or underscores, not ending in a digit - "
                         f"{v!r} is not one")
    return v


def sony_long_tidy_name(source_name) -> str:
    """A long Sony clip name made from a source's name, for the app's default:
    as `ross_tidy_name`, then any trailing digits, spaces, dashes and
    underscores taken off. Always passes sony_long_clip_name."""
    v = ross_tidy_name(source_name)
    v = re.sub(r'[0-9 _-]+$', '', v)
    return v or 'CLIP'


def tga_clip_name(target: str, name):
    """The checked clip name for a named TGA target (Sony, Ross), else None."""
    if target == HULA_TARGET_SONY_TGA:
        return sony_clip_name(name)
    if target == HULA_TARGET_SONY_LONG_TGA:
        return sony_long_clip_name(name)
    if target in _ROSS_TGA_TARGETS:
        return ross_clip_name(name)
    return None


def tga_named(target: str) -> bool:
    """Sony and Ross TGA: a folder named after the clip, frames from 0."""
    return target in _SONY_TGA_TARGETS or target in _ROSS_TGA_TARGETS


def tga_start_number(target: str) -> int:
    """Sony and Acuity / Vision from 0; K-Frame and Carbonite from 1."""
    return 0 if target in (*_SONY_TGA_TARGETS, HULA_TARGET_ACUITY_TGA) else 1


def tga_frame_pattern(target: str, cn) -> str:
    """The ffmpeg pattern for a target's frames: Sony `GOAL%04d.tga`, Ross
    `Goal_%04d.tga`, K-Frame `%04d.tga`. Carbonite is written with four
    digits too while its frames are worked on (sorting by name stays in
    order), and `tga_finish_names` makes them three at the end."""
    if target in _ROSS_TGA_TARGETS:
        return f"{cn}_%04d.tga"
    if target in _SONY_TGA_TARGETS:
        return f"{cn}%04d.tga"
    return '%04d.tga'


def tga_frame_name(target: str, cn, i: int) -> str:
    """The i-th frame's file name (i from 0), as written while worked on."""
    return tga_frame_pattern(target, cn) % (i + tga_start_number(target))


def tga_finish_names(folder: str, target: str, cn) -> None:
    """The last step of every Carbonite TGA route, after clear frames: its
    frames go from `Name_0001` to the Carbonite manual's `Name_001`, three
    digits, unless the clip runs past 999 frames, when all keep four (every
    frame the same width). Nothing else is renamed; running it twice is
    harmless."""
    if target != HULA_TARGET_CARBONITE_TGA or not folder or not os.path.isdir(folder):
        return
    cn = tga_clip_name(target, cn)
    rx = re.compile(re.escape(cn) + r'_(\d{4,})\.tga$')
    frames = [(int(mm.group(1)), n) for n in os.listdir(folder)
              if (mm := rx.match(n)) and not n.startswith('.')]
    if not frames or max(k for k, _ in frames) > 999:
        return
    for k, n in sorted(frames):
        os.replace(os.path.join(folder, n), os.path.join(folder, f"{cn}_{k:03d}.tga"))


def _hula_convert_tga(sws_path: str, dest_parent: str,
                      target: str, clip_name: str = 'WIPE', log=print):
    """Convert one SWS to a TGA sequence subfolder."""
    stem     = Path(sws_path).stem
    cn       = tga_clip_name(target, clip_name)
    folder   = cn or stem
    dest_dir = os.path.join(dest_parent, folder)
    os.makedirs(dest_dir, exist_ok=True)
    header   = HulaSWSHeader(sws_path)
    log(f"  {header}")
    fill_off = header.data_offset
    key_off  = header.data_offset + header.plane_size * header.frame_count
    log(f"  Decoding {header.frame_count} frame(s)...")
    with open_sws(sws_path) as f:
        for i in range(header.frame_count):
            f.seek(fill_off + i * header.plane_size)
            fill_bytes = f.read(header.plane_size)
            key_bytes  = None
            if header.has_key:
                f.seek(key_off + i * header.plane_size)
                key_bytes = f.read(header.plane_size)
            rgb, alpha = _hula_decode_frame(fill_bytes, key_bytes,
                                            header.width, header.height)
            rgba_img = Image.merge('RGBA', [
                Image.fromarray(rgb[:, :, 0], 'L'),
                Image.fromarray(rgb[:, :, 1], 'L'),
                Image.fromarray(rgb[:, :, 2], 'L'),
                Image.fromarray(alpha, 'L'),
            ])
            filename = tga_frame_name(target, cn, i)
            rgba_img.save(os.path.join(dest_dir, filename), format='TGA')
            if (i + 1) % 10 == 0 or i + 1 == header.frame_count:
                log(f"  Frame {i + 1}/{header.frame_count}")
    log(f"  Done → {dest_dir}  ({header.frame_count} TGA files)")
    return dest_dir


def _hula_convert_eif_to_tga(eif_path: str, dest_parent: str,
                              target: str = None, clip_name: str = 'WIPE',
                              log=print):
    """Convert one EIF file to a K-Frame or Sony TGA sequence subfolder."""
    if target is None:
        target = HULA_TARGET_KFRAME_TGA
    h    = EIFHeader(eif_path)
    stem = Path(eif_path).stem
    cn       = tga_clip_name(target, clip_name)
    folder   = cn or stem
    dest_dir = os.path.join(dest_parent, folder)
    os.makedirs(dest_dir, exist_ok=True)
    log(f"  {h.frame_count} frame(s) @ {h.fps:.0f}fps  clip: {h.clip_name or stem}")
    log(f"  Decoding {h.frame_count} frame(s)...")
    with open(eif_path, 'rb') as f:
        for i in range(h.frame_count):
            f.seek(h.video_start + i * 3 * _EIF_UNIT_BYTES)
            u0 = f.read(_EIF_UNIT_BYTES)
            u1 = f.read(_EIF_UNIT_BYTES)
            u2 = f.read(_EIF_UNIT_BYTES)
            rgba_img = _decode_eif_frame_rgba(u0, u1, u2)
            filename = tga_frame_name(target, cn, i)
            rgba_img.save(os.path.join(dest_dir, filename), format='TGA')
            if (i + 1) % 10 == 0 or i + 1 == h.frame_count:
                log(f"  Frame {i + 1}/{h.frame_count}")
    log(f"  Done → {dest_dir}  ({h.frame_count} TGA files)")
    return dest_dir


def _hula_convert_eif_to_tga_interlaced(eif_path: str, dest_parent: str,
                                          target: str = None,
                                          clip_name: str = 'WIPE',
                                          field_order: str = 'TFF', log=print):
    """Convert a 50fps EIF to an interlaced TGA sequence by field-weaving frame pairs."""
    if target is None:
        target = HULA_TARGET_KFRAME_TGA
    h = EIFHeader(eif_path)
    if h.fps < 48.0:
        raise ValueError(
            f"{Path(eif_path).name} is {h.fps:.0f}fps — "
            f"interlaced output requires a 50fps source."
        )
    stem      = Path(eif_path).stem
    cn        = tga_clip_name(target, clip_name)
    folder    = cn or stem
    dest_dir  = os.path.join(dest_parent, folder)
    os.makedirs(dest_dir, exist_ok=True)
    n         = h.frame_count
    out_count = n // 2
    if n % 2:
        log(f"  Warning: odd frame count ({n}) — last source frame skipped")
    log(f"  {h.frame_count} frame(s) @ {h.fps:.0f}fps  clip: {h.clip_name or stem}")
    log(f"  Weaving {n} frames → {out_count} interlaced frames ({field_order})...")

    with open(eif_path, 'rb') as f:
        for i in range(out_count):
            rgba_frames = []
            for j in (2 * i, 2 * i + 1):
                f.seek(h.video_start + j * 3 * _EIF_UNIT_BYTES)
                u0 = f.read(_EIF_UNIT_BYTES)
                u1 = f.read(_EIF_UNIT_BYTES)
                u2 = f.read(_EIF_UNIT_BYTES)
                rgba_frames.append(np.array(_decode_eif_frame_rgba(u0, u1, u2)))
            a, b = rgba_frames
            out = np.empty_like(a)
            if field_order == 'TFF':
                out[0::2] = a[0::2]; out[1::2] = b[1::2]
            else:  # BFF
                out[1::2] = a[1::2]; out[0::2] = b[0::2]
            filename = tga_frame_name(target, cn, i)
            Image.fromarray(out, 'RGBA').save(os.path.join(dest_dir, filename), format='TGA')
            if (i + 1) % 10 == 0 or i + 1 == out_count:
                log(f"  Frame {i + 1}/{out_count}")
    log(f"  Done → {dest_dir}  ({out_count} TGA files)")
    return dest_dir


def _hula_convert_tga_interlaced(sws_path: str, dest_parent: str,
                                  target: str = HULA_TARGET_SONY_TGA,
                                  clip_name: str = 'WIPE',
                                  field_order: str = 'TFF', log=print):
    """Convert a progressive SWS to an interlaced TGA sequence by field-weaving.

    Each pair of consecutive source frames is woven into one interlaced frame.
    field_order: 'BFF' or 'TFF'.  Output frame count = input frame count // 2.
    K-Frame TGA confirmed on a live K-Frame, 2026-10-07.
    """
    stem     = Path(sws_path).stem
    cn       = tga_clip_name(target, clip_name)
    folder   = cn or stem
    dest_dir = os.path.join(dest_parent, folder)
    os.makedirs(dest_dir, exist_ok=True)
    header   = HulaSWSHeader(sws_path)
    std = header.standard.replace('/', '')
    if header.fps < 48.0:
        raise ValueError(
            f"{Path(sws_path).name} is {std} ({header.fps:.4g}fps) — "
            f"interlaced output requires a 50fps or higher progressive source."
        )
    log(f"  {header}")
    n         = header.frame_count
    out_count = n // 2
    if n % 2:
        log(f"  Warning: odd frame count ({n}) — last source frame skipped")
    fill_off = header.data_offset
    key_off  = header.data_offset + header.plane_size * n
    log(f"  Weaving {n} frames → {out_count} interlaced frames ({field_order})...")
    with open_sws(sws_path) as f:
        for i in range(out_count):
            f.seek(fill_off + (2 * i) * header.plane_size)
            fill_a = f.read(header.plane_size)
            f.seek(fill_off + (2 * i + 1) * header.plane_size)
            fill_b = f.read(header.plane_size)
            key_a = key_b = None
            if header.has_key:
                f.seek(key_off + (2 * i) * header.plane_size)
                key_a = f.read(header.plane_size)
                f.seek(key_off + (2 * i + 1) * header.plane_size)
                key_b = f.read(header.plane_size)
            rgb_a, alpha_a = _hula_decode_frame(fill_a, key_a,
                                                header.width, header.height)
            rgb_b, alpha_b = _hula_decode_frame(fill_b, key_b,
                                                header.width, header.height)
            rgb_out   = np.empty_like(rgb_a)
            alpha_out = np.empty_like(alpha_a)
            if field_order == 'TFF':
                rgb_out[0::2]   = rgb_a[0::2]
                rgb_out[1::2]   = rgb_b[1::2]
                alpha_out[0::2] = alpha_a[0::2]
                alpha_out[1::2] = alpha_b[1::2]
            else:  # BFF
                rgb_out[1::2]   = rgb_a[1::2]
                rgb_out[0::2]   = rgb_b[0::2]
                alpha_out[1::2] = alpha_a[1::2]
                alpha_out[0::2] = alpha_b[0::2]
            rgba_img = Image.merge('RGBA', [
                Image.fromarray(rgb_out[:, :, 0], 'L'),
                Image.fromarray(rgb_out[:, :, 1], 'L'),
                Image.fromarray(rgb_out[:, :, 2], 'L'),
                Image.fromarray(alpha_out, 'L'),
            ])
            filename = tga_frame_name(target, cn, i)
            rgba_img.save(os.path.join(dest_dir, filename), format='TGA')
            if (i + 1) % 10 == 0 or i + 1 == out_count:
                log(f"  Frame {i + 1}/{out_count}")
    log(f"  Done → {dest_dir}  ({out_count} TGA files)")
    return dest_dir


def kframe_tga_asks_desk_format(path: str) -> bool:
    """True when making K-Frame (or Sony) TGA from this source is a real choice: a
    PROGRESSIVE source at 50fps or more, which a 50p desk takes frame for frame
    and a 50i desk wants woven in pairs. Anything already interlaced, or at
    25fps, goes through frame for frame whatever the desk, so there is nothing
    to ask (decision 44, 2026-10-08). A 25fps EIF counts as interlaced: the
    K-Frame stores 50i as woven 25fps frames (desk session 2026-10-07)."""
    ext = Path(path).suffix.lower()
    try:
        if ext == '.eif':
            return EIFHeader(path).fps >= 48.0
        if ext == '.sws':
            return HulaSWSHeader(path).fps >= 48.0
        info = get_video_info(path)
        return (not info.get('is_interlaced')) and info.get('fps', 0) >= 48.0
    except Exception:
        return False


def _hula_convert_mov_to_tga(mov_path: str, dest_parent: str,
                              target: str, standard: str,
                              clip_name: str = 'WIPE',
                              field_order: str = 'TFF', log=print,
                              keep_duration: bool = False):
    """Convert a MOV file to a TGA sequence using the selected video standard.

    Progressive standards → direct frame extraction.
    Interlaced standards → frame pairs field-woven into interlaced output.
    K-Frame TGA confirmed on a live K-Frame, 2026-10-07.

    keep_duration (Sony TGA, which has a Video standard): the clip keeps its
    length at the standard's rate, by the rule SWS uses (convert_clip). A
    progressive clip at another rate has frames repeated or picked by time
    (decision H); interlaced on a progressive standard is deinterlaced, then
    picked; a progressive clip on an interlaced standard is woven at the field
    rate, kept whole (PsF) at the frame rate, else refused; interlaced to
    another interlaced rate is refused. Without it the frames go through one
    TGA each, as K-Frame TGA's decision 44 wants: that desk plays them at its
    own format, and MacHuna is not told what that is. A 25p clip made into
    Sony TGA at 1080p50 played at twice the speed (David, 2026-10-29).
    """
    stem      = Path(mov_path).stem
    cn        = tga_clip_name(target, clip_name)
    folder    = cn or stem
    dest_dir  = os.path.join(dest_parent, folder)
    os.makedirs(dest_dir, exist_ok=True)
    interlaced = 'i' in standard
    info = get_video_info(mov_path)
    deinterlace, pick_from = None, None
    target_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[standard]]
    if keep_duration:
        src_fps, src_laced = info.get('fps', 0), info.get('is_interlaced', False)
        name = Path(mov_path).name
        if interlaced and not src_laced:
            # Raises for a rate it cannot weave or keep whole, as SWS does.
            interlaced = _p_to_i_field_map(src_fps, standard, field_order) != ''
            if not interlaced:
                log(f"  {name} is progressive at the frame rate of {standard}: "
                    f"each frame kept whole (PsF)")
        elif src_laced and not interlaced:
            deinterlace, produced, _t = _i_to_p_plan(src_fps, standard)
            if abs(produced - target_fps) > 0.01:
                pick_from = produced
            log(f"  {name} is interlaced: deinterlaced for {standard}")
        elif src_laced:
            note = _interlaced_rate_note(name, src_fps, standard)
            if note:
                log(note)
            interlaced = False   # already woven
        elif abs(src_fps - target_fps) >= 0.01:
            pick_from = src_fps
    elif interlaced and not kframe_tga_asks_desk_format(mov_path):
        # Only a progressive source at 50fps or more is woven. Weaving an
        # already-interlaced source again halved it and mixed fields from
        # different frames (decision 44 for K-Frame TGA; extended to Sony TGA
        # by David, 2026-10-08).
        log(f"  {Path(mov_path).name} is already interlaced or 25fps - "
            f"frames go through unchanged")
        interlaced = False

    ffmpeg = _get_ffmpeg_path('ffmpeg')

    # Decision I (David, 2026-10-08): 1920x1080 32-bit RGBA, as from SWS and
    # EIF. Untagged HD is BT.709, not SD colour. Material that goes through
    # interlaced is scaled a field at a time so the fields never blend; a
    # source that is about to be woven is progressive, so is scaled whole.
    vf = [_UNTAGGED_HD_AS_709] if _assume_709_and_say(info, log) else []
    if deinterlace:
        vf.append(deinterlace)
    if (info.get('width'), info.get('height')) != (1920, 1080):
        fields = info.get('is_interlaced', False) and not interlaced and not deinterlace
        # Decision 68.2: a clip that is not 16:9 on screen is fitted, not stretched.
        fit = _fit_on_frame(info['width'], info['height'], info.get('sar', 1.0))
        if fit:
            vf.append(_fit_filter(fit, fields, clear=info.get('has_alpha', False), bitexact=True))
            log(f"  {info['width']}×{info['height']} is not 16:9 on screen: fitted at "
                f"{fit[0]}×{fit[1]}, centred in 1920×1080")
        else:
            vf.append('scale=1920:1080' + (':interl=1' if fields else '') + ':flags=bitexact')
            log(f"  Scaling {info.get('width')}×{info.get('height')} → 1920×1080")
    else:
        vf.append(_SCALE_BITEXACT)

    if not interlaced:
        # Progressive: extract frames directly to dest with correct naming.
        vf_tga = ['-vf', ','.join(vf + ['format=bgra'])]
        pattern = os.path.join(dest_dir, tga_frame_pattern(target, cn))
        cmd = [ffmpeg, '-y', '-i', mov_path, '-vsync', '0'] + vf_tga + [
               '-start_number', str(tga_start_number(target)), pattern]
        log(f"  Extracting {os.path.basename(mov_path)} → TGA ({standard})...")
        _run_ffmpeg(cmd, check=True)
        if pick_from:
            _retime_tga_folder(dest_dir, pattern, tga_start_number(target),
                               pick_from, target_fps, log)
        count = len(list(Path(dest_dir).glob('*.tga')))
        log(f"  Done → {dest_dir}  ({count} TGA files)")
    else:
        # Interlaced: extract all frames to temp PNGs, then field-weave pairs.
        log(f"  Extracting frames from {os.path.basename(mov_path)} for field-weaving ({standard})...")
        with _work_folder() as tmp:
            frame_pat = os.path.join(tmp, 'frame_%06d.png')
            cmd = [ffmpeg, '-y', '-i', mov_path, '-vsync', '0',
                   '-vf', ','.join(vf + ['format=rgba']),
                   '-start_number', '0', frame_pat]
            _run_ffmpeg(cmd, check=True)
            frames = sorted(Path(tmp).glob('frame_*.png'))
            n = len(frames)
            if n < 2:
                raise ValueError(
                    f"Need at least 2 source frames for interlaced output, got {n}.")
            out_count = n // 2
            if n % 2:
                log(f"  Warning: odd frame count ({n}) — last frame skipped")
            log(f"  Weaving {n} frames → {out_count} interlaced frames ({field_order})...")
            for i in range(out_count):
                arr_a = np.array(Image.open(frames[i * 2]).convert('RGBA'))
                arr_b = np.array(Image.open(frames[i * 2 + 1]).convert('RGBA'))
                out = np.empty_like(arr_a)
                if field_order == 'TFF':
                    out[0::2] = arr_a[0::2]
                    out[1::2] = arr_b[1::2]
                else:  # BFF
                    out[1::2] = arr_a[1::2]
                    out[0::2] = arr_b[0::2]
                woven = Image.fromarray(out, 'RGBA')
                filename = tga_frame_name(target, cn, i)
                woven.save(os.path.join(dest_dir, filename), format='TGA')
                if (i + 1) % 10 == 0 or i + 1 == out_count:
                    log(f"  Frame {i + 1}/{out_count}")
        log(f"  Done → {dest_dir}  ({out_count} TGA files)")
    return dest_dir


# ── .eaf companion audio (Kayenne/K-Frame clip audio) ────────────────────────
#
# A K-Frame clip's picture is the .eif; its sound, when it has any, is a
# separate .eaf of the same name beside it.
#
# Layout PROVEN on a live K-Frame on 2026-10-07 (bit-exact against sources whose
# audio was known, at 25 and 50fps): a 128-byte header, then FOUR channels of
# 32-bit little-endian words. Each word holds a signed 24-bit sample in bits
# 23:0 and a tag in bits 31:24 - the channel number in the high nibble (0x00,
# 0x10, 0x20, 0x30), plus status bits on clips recorded from SDI. Programme
# left and right are channels 1 and 2. The first reading (2026-09-09: "8 channels
# of 16-bit big-endian, audio on 1 and 3") was wrong and gave 8-bit audio; see
# DEVELOPMENT_NOTES.md "KNOCKOUT_WIPE round-trip RESULTS".
EAF_HEADER_BYTES   = 128
EAF_CHANNELS       = 4
EAF_WORD_BYTES     = 4       # one 32-bit word per channel per sample
EAF_SAMPLE_RATE    = 48000
EAF_OFF_SAMPLES    = 0x64    # uint32: total sample count (padded to the clip)
EAF_OFF_FRAMES     = 0x6A    # uint32: frame count, matches the paired .eif
EAF_PROGRAMME_CHANS = (0, 1)  # left, right


def eaf_path_for(eif_path: str) -> str:
    """The companion audio file a .eif would have, whether or not it exists."""
    return str(Path(eif_path).with_suffix('.eaf'))


def _read_eaf_words(eaf_path: str, log=print):
    """The .eaf's left and right as signed 24-bit sample values, shape (n, 2),
    int32. None if the file is absent or does not parse as an .eaf."""
    if not eaf_path or not os.path.exists(eaf_path):
        return None
    if os.path.getsize(eaf_path) <= EAF_HEADER_BYTES:
        return None
    with open(eaf_path, 'rb') as f:
        head = f.read(EAF_HEADER_BYTES)
        body = f.read()
    samples = struct.unpack_from('<I', head, EAF_OFF_SAMPLES)[0]
    frames  = struct.unpack_from('<I', head, EAF_OFF_FRAMES)[0]
    expect  = samples * EAF_CHANNELS * EAF_WORD_BYTES
    if samples == 0 or len(body) < expect:
        log(f"  .eaf does not parse (declares {samples} samples, "
            f"body is {len(body)} bytes) - audio skipped")
        return None
    words = np.frombuffer(body[:expect], dtype='<u4').reshape(-1, EAF_CHANNELS)
    left_i, right_i = EAF_PROGRAMME_CHANS
    # Shift the tag byte out and the sample up, then back down arithmetically:
    # sign-correct 24-bit values, and the tag can never reach the audio.
    pair = np.stack([words[:, left_i], words[:, right_i]], 1) << 8
    log(f"  .eaf: {samples} samples, {frames} frame(s), "
        f"{samples / float(EAF_SAMPLE_RATE):.2f}s")
    return pair.view('<i4') >> 8


def read_eaf_stereo24(eaf_path: str, log=print):
    """Left and right at full 24-bit resolution, as interleaved little-endian
    s32 bytes with each sample in the top 24 bits (sample << 8). For routes
    that can keep all of it, such as a 24-bit MOV. None if unreadable."""
    pair = _read_eaf_words(eaf_path, log)
    return None if pair is None else (pair << 8).astype('<i4').tobytes()


def read_eaf_stereo(eaf_path: str, log=print):
    """Left and right as interleaved little-endian s16 bytes: the top 16 bits
    of each 24-bit sample. This contract is relied on outside this file -
    MacHuna 2.0's player bridge plays and meters these bytes - so it stays
    16-bit; use read_eaf_stereo24 to keep everything. None if unreadable."""
    pair = _read_eaf_words(eaf_path, log)
    return None if pair is None else (pair >> 8).astype('<i2').tobytes()


def _clip_sound_stereo24(source: str):
    """Any source's programme sound as (n, 2) int64 24-bit values, or None.
    Each format by its proven reader: an SWS (a split folder too) by
    `read_sws_stereo16`, as 16-bit << 8, which is all an SWS holds; an EIF by
    its companion .eaf at full 24 bits; anything else - a clip or a sound file -
    by `_source_stereo24` (the first two channels, mono to both, 48 kHz)."""
    ext = Path(source).suffix.lower()
    if ext == '.sws':
        pcm = read_sws_stereo16(source)
        if not pcm:
            return None
        return np.frombuffer(pcm, '<i2').astype(np.int64).reshape(-1, 2) << 8
    if ext in ('.eif', '.eaf'):
        pair = _read_eaf_words(eaf_path_for(source) if ext == '.eif' else source, log=lambda *a: None)
        return None if pair is None else np.asarray(pair, np.int64)
    if not os.path.isfile(source) or ext in _STILL_EXTS:
        return None
    return _source_stereo24(source)


def write_sound_wav(source: str, out_path: str, log=print):
    """Save a clip's sound as a WAV (David, 2026-10-12: the reverse of sound
    for any clip, for MacHuna 2.4's player). The WHOLE sound - an SWS keeps its
    sound's own length, so this can run past the last frame - at 48 kHz stereo,
    and as deep as the file holds it: 16-bit when that is all there is (every
    SWS, and a 16-bit clip), otherwise 24. Written to a temporary name and
    moved into place, so a failure never leaves half a WAV behind.

    Returns {'path', 'samples', 'seconds', 'bits'}, or None, writing nothing,
    when the source has no sound."""
    import wave
    stereo = _clip_sound_stereo24(source)
    name = os.path.basename(source.rstrip('/'))
    if stereo is None or len(stereo) == 0:
        log(f"  {name} has no sound to save.")
        return None
    stereo = np.asarray(stereo, np.int64).reshape(-1, 2)
    bits = 24 if np.any(stereo & 0xFF) else 16
    if bits == 16:
        data = (stereo >> 8).astype('<i2').tobytes()
    else:
        data = (stereo & 0xFFFFFF).astype('<u4').view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    tmp = f"{out_path}.part-{os.getpid()}"
    try:
        with wave.open(tmp, 'wb') as w:
            w.setnchannels(2)
            w.setsampwidth(bits // 8)
            w.setframerate(EAF_SAMPLE_RATE)
            w.writeframes(data)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    seconds = len(stereo) / EAF_SAMPLE_RATE
    log(f"  Saved the sound of {name}: {seconds:.2f}s, {bits}-bit, 48 kHz stereo")
    return {'path': out_path, 'samples': int(len(stereo)), 'seconds': seconds, 'bits': bits}


def _samples_per_frame(fps: float) -> int:
    return int(round(EAF_SAMPLE_RATE / fps))


def write_eaf(eaf_path: str, stereo24, frame_count: int, fps: float) -> str:
    """Write a .eaf in the layout proven on a live K-Frame on 2026-10-07.

    stereo24: signed 24-bit left/right values, shape (n, 2). Written as four
    channels of 32-bit little-endian words - sample in bits 23:0, channel << 4
    in bits 31:24 - with left and right on channels 1 and 2 and 3-4 silent.
    Zero-padded or trimmed to frame_count x samples-per-frame, which the
    header declares, as the desk's own import does. No FILETIME at 0x58: the
    desk accepted a file without one and exported it back unchanged.
    """
    spf = _samples_per_frame(fps)
    n   = frame_count * spf
    src = np.asarray(stereo24, dtype=np.int64)[:n]
    words = np.zeros((n, EAF_CHANNELS), dtype=np.uint32)
    for ch in range(EAF_CHANNELS):
        words[:, ch] = np.uint32(ch << 28)
    for ch in (0, 1):
        words[:len(src), ch] |= (src[:, ch] & 0xFFFFFF).astype(np.uint32)
    head = bytearray(EAF_HEADER_BYTES)
    struct.pack_into('<I', head, 0x00, 285365)
    struct.pack_into('<H', head, 0x60, 0x0484 if abs(fps - 25.0) <= abs(fps - 50.0) else 0x04A4)
    struct.pack_into('<H', head, 0x62, spf)
    struct.pack_into('<I', head, EAF_OFF_SAMPLES, n)
    struct.pack_into('<I', head, EAF_OFF_FRAMES, frame_count)
    with open(eaf_path, 'wb') as f:
        f.write(bytes(head))
        f.write(words.astype('<u4').tobytes())
    return eaf_path


def _source_stereo24(input_path: str):
    """A source file's programme audio as 24-bit left/right, shape (n, 2), at
    48kHz, or None if it has none. The first two channels are left and right;
    a mono source goes to both (David, 2026-10-08). 16-bit audio arrives as
    the sample << 8, 24-bit exactly."""
    info = get_video_info(input_path)
    if not info.get('has_audio'):
        return None
    if _is_dual_mono(info):
        return _dual_mono_stereo24(input_path)
    audio_args, _ = _programme_audio_filter(info, 'stereo', 'c0', 'c1')
    with _work_folder() as tmp:
        raw = os.path.join(tmp, 'audio.s32')
        result = _run_ffmpeg([_get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error',
                              '-i', input_path, '-vn'] + audio_args + [
                              '-ar', str(EAF_SAMPLE_RATE), '-c:a', 'pcm_s32le',
                              '-f', 's32le', raw])
        if result.returncode != 0 or not os.path.exists(raw):
            return None
        data = np.fromfile(raw, dtype='<i4')
    return data[:len(data) // 2 * 2].reshape(-1, 2).astype(np.int64) >> 8


def _sws_stereo24(sws_path: str):
    """An SWS's programme audio (channels 1 and 3) as 24-bit left/right, the
    16-bit sample << 8, or None if it has none or it cannot be found."""
    h = HulaSWSHeader(sws_path)
    if not h.has_audio or not os.path.exists(sws_path):
        return None
    with open_sws(sws_path) as f:
        head = f.read(SWS_HEADER_SIZE)
        f.seek(h.audio_offset)
        raw = f.read()
    a = _sws_audio_unpack(raw, head)
    if a.size == 0:
        return None
    return a.astype(np.int64) << 8


def _sws_padded_samples(n: int) -> int:
    """K-Watch pads an SWS's sound section with silence to a whole 512 bytes
    (16 samples); the header holds the true count (a user's Kahuna Manager SWS, 2026-10-11)."""
    return -(-n // 16) * 16


def _write_sws_sound(pcm_path: str, stereo24) -> int:
    """Kahuna SWS sound at its OWN length, whatever the picture's, as Kahuna
    Manager writes it: a user's SWS carries 1:54 of sound on 0:10 of
    picture, and on the desk the picture holds while the sound plays on
    (David, 2026-10-11). 24-bit keeps its top 16 bits, as K-Watch does.
    Padded with silence to a whole 16 samples. Returns the true count, for
    build_sws_header's audio_samples."""
    src = np.asarray(stereo24, dtype=np.int64)
    n = len(src)
    padded = _sws_padded_samples(n)
    left = np.zeros(padded, np.int64)
    right = np.zeros(padded, np.int64)
    left[:n], right[:n] = src[:, 0] >> 8, src[:, 1] >> 8
    with open(pcm_path, 'wb') as f:
        f.write(_sws_audio_pack(left, right))
    return n


def sound_file_info(path: str):
    """A sound file's length and shape, for the interface: a dict of
    seconds, channels and sample_rate from its first sound track, or None if
    it has no sound. Reads the file's description only; nothing is decoded."""
    if not path or Path(path).suffix.lower() in _STILL_EXTS or not os.path.isfile(path):
        return None
    import json
    result = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                             '-select_streams', 'a:0', '-show_streams', '-show_format', path],
                            capture_output=True, text=True, encoding='utf-8', stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return None
    data = json.loads(result.stdout or '{}')
    streams = data.get('streams') or []
    if not streams:
        return None
    a = streams[0]
    rate = int(a.get('sample_rate') or 0)
    try:
        if a.get('duration_ts') and rate and a.get('time_base') == f"1/{rate}":
            seconds = int(a['duration_ts']) / rate
        else:
            seconds = float(a.get('duration') or data.get('format', {}).get('duration') or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    return {'seconds': seconds, 'channels': int(a.get('channels') or 0), 'sample_rate': rate}


def _sound_file_stereo24(sound_file: str, log=print):
    """A chosen sound file as 24-bit left/right at 48kHz, by the same rules as
    a clip's own sound (the first two channels; mono to both sides). Decoded
    before any picture work, so a file with no sound is refused before
    anything is written."""
    name = os.path.basename(sound_file)
    stereo = None
    if os.path.isfile(sound_file) and Path(sound_file).suffix.lower() not in _STILL_EXTS:
        stereo = _source_stereo24(sound_file)
    if stereo is None or len(stereo) == 0:
        raise ValueError(f"{name} has no sound MacHuna can read, so nothing was written.")
    log(f"  Sound: {name}, {len(stereo) / EAF_SAMPLE_RATE:.2f}s")
    return stereo


def _fitted_sound_note(stereo24, frame_count: int, fps: float):
    """What fitting a sound to an EIF's picture does to it, for the log."""
    have, need = len(stereo24), frame_count * _samples_per_frame(fps)
    if have > need:
        return (f"  Sound cut to the picture's {need / EAF_SAMPLE_RATE:.2f}s (it runs "
                f"{have / EAF_SAMPLE_RATE:.2f}s): a K-Frame fits sound to the picture")
    if have < need:
        return (f"  Sound padded with silence to the picture's {need / EAF_SAMPLE_RATE:.2f}s "
                f"(it runs {have / EAF_SAMPLE_RATE:.2f}s)")
    return None


class _EifCancelled(Exception):
    """Raised inside an EIF writer's frame loop when the user cancels."""


_EIF_PARTIAL_DIR = '.machuna-partial'


def _eif_partial_path(path: str) -> str:
    """Where an EIF output is written before it is finished: inside a hidden
    folder in the destination (so the rename is on the same disk), and without
    the .eif/.eaf ending, so nothing reads it as a clip.

    The FOLDER is dot-named, not the file. A dot-named file in a folder iCloud
    syncs is flagged hidden by iCloud, sometimes seconds later, and the flag
    survives the rename: finished EIFs vanished from Finder (David,
    2026-10-20). Measured in an iCloud folder: 6 of 18 hidden as
    `.<name>.partial`, none of 36 written inside a dot-named folder."""
    d, b = os.path.split(path)
    return os.path.join(d, _EIF_PARTIAL_DIR, f'{b}.partial')


def _drop(path: str):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _tidy_eif_partial_dir(dest_path: str):
    """Remove the partial folder once it is empty; never anything in it."""
    try:
        os.rmdir(os.path.join(os.path.dirname(dest_path), _EIF_PARTIAL_DIR))
    except OSError:
        pass


def _open_eif_output(dest_path: str):
    """Decision L (David, 2026-10-08): EIF writes are atomic. The picture is
    written to a partial file and only renamed into place by _commit_eif, so a
    cancel or failure leaves the previous .eif/.eaf pair exactly as it was.

    A rename replaces a read-only file without complaint, so a locked
    existing pair is refused here, before any work, as writing over it was."""
    for p in (dest_path, eaf_path_for(dest_path)):
        if os.path.exists(p) and not os.access(p, os.W_OK):
            raise PermissionError(errno.EACCES, 'Existing file is read-only', p)
    partial = _eif_partial_path(dest_path)
    os.makedirs(os.path.dirname(partial), exist_ok=True)
    return open(partial, 'wb')


def _commit_eif(dest_path: str, stereo24, frame_count: int, fps: float, log=print):
    """Put a finished EIF and its audio in place together. The .eif and its
    .eaf are one output (David, 2026-10-08): the desk pairs them by name
    alone, so fresh audio is written, or a stale .eaf of the same name goes.
    The audio is written in full before either file is replaced."""
    tmp_eif = _eif_partial_path(dest_path)
    eaf     = eaf_path_for(dest_path)
    tmp_eaf = _eif_partial_path(eaf) if stereo24 is not None else None
    had_eaf = os.path.exists(eaf)
    try:
        if tmp_eaf:
            write_eaf(tmp_eaf, stereo24, frame_count, fps)
        os.replace(tmp_eif, dest_path)
    except BaseException:
        _drop(tmp_eaf)
        _tidy_eif_partial_dir(dest_path)
        raise
    try:
        if tmp_eaf:
            os.replace(tmp_eaf, eaf)
        elif os.path.exists(eaf):
            os.remove(eaf)
    except BaseException:
        # The new picture is already in place but its sound is not: never
        # leave it beside an old clip's .eaf (third review, 2026-10-08).
        _drop(tmp_eaf)
        _drop(dest_path)
        _tidy_eif_partial_dir(dest_path)
        log(f"  The audio could not be put in place, so the new "
            f"{os.path.basename(dest_path)} was removed rather than left with the wrong sound")
        raise
    _tidy_eif_partial_dir(dest_path)
    if tmp_eaf:
        log(f"  Audio → {os.path.basename(eaf)} (24-bit, "
            f"{frame_count * _samples_per_frame(fps)} samples)")
    elif had_eaf:
        log(f"  Removed {os.path.basename(eaf)} left from an earlier conversion "
            f"- this clip has no audio")


def _abandon_eif(dest_path: str, exc, log=print):
    """Throw away an unfinished EIF. Anything already at dest_path is untouched."""
    _drop(_eif_partial_path(dest_path))
    _drop(_eif_partial_path(eaf_path_for(dest_path)))
    _tidy_eif_partial_dir(dest_path)
    if isinstance(exc, _EifCancelled):
        log(f"  Cancelled - {os.path.basename(dest_path)} not written")
    else:
        log(f"  Failed - {os.path.basename(dest_path)} not written")


def _prores_cmd(raw_rgba: str, width: int, height: int, fps_str: str,
                stereo_pcm: str, out_path: str, pcm_24bit: bool = False,
                no_alpha: bool = False, colour: tuple = None) -> list:
    """The one ProRes 4444 encode used by every MOV path.

    Kept in one place so SWS, EIF and TGA sources cannot drift apart in
    colour handling or alpha. no_alpha ("Ignore key", 2026-10-17): ProRes
    4444 with no alpha channel at all, not a solid white one.
    """
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    cmd = [ffmpeg, '-y',
           '-f', 'rawvideo', '-pix_fmt', 'rgba',
           '-s', f"{width}x{height}",
           '-r', fps_str, '-i', raw_rgba]
    # pcm_24bit: the PCM is s32le carrying 24-bit samples (from an .eaf) and is
    # written as 24-bit, so nothing is lost. Otherwise s16le in, 16-bit out.
    if stereo_pcm:
        cmd += ['-f', 's32le' if pcm_24bit else 's16le',
                '-ar', str(EAF_SAMPLE_RATE), '-ac', '2', '-i', stereo_pcm]
    # colour: (primaries, transfer, matrix) for a file made through a LUT
    # (decision 78); ffmpeg encodes the RGB with the matrix the label names
    # (checked: BT.2020 red at Y 322, not BT.709's 286). None: BT.709, as always.
    primaries, trc, matrix = colour or ('bt709', 'bt709', 'bt709')
    if colour:
        # The full label on the frames: set on the encoder alone, a MOV said
        # only its matrix, not BT.2020 primaries or the HLG transfer (checked
        # with ffprobe 2026-11-14), and a player could not know it is HDR.
        cmd += ['-vf', f'setparams=color_primaries={primaries}:color_trc={trc}:colorspace={matrix}']
    cmd += ['-c:v', 'prores_ks', '-profile:v', '4444',
            '-pix_fmt', _prores_pix_fmt(no_alpha),
            '-color_primaries', primaries,
            '-color_trc', trc,
            '-colorspace', matrix]
    if stereo_pcm:
        cmd += ['-c:a', 'pcm_s24le' if pcm_24bit else 'pcm_s16le',
                '-ar', str(EAF_SAMPLE_RATE)]
    cmd.append(out_path)
    return cmd


def _prores_pix_fmt(no_alpha: bool) -> str:
    """ProRes 4444 with the key as alpha, or with no alpha channel at all."""
    return 'yuv444p10le' if no_alpha else 'yuva444p10le'


def _pad_mov_inputs(raw_rgba: str, width: int, height: int, keyed: bool,
                    stereo_pcm, sample_bytes: int, fps: float, clear, log=print):
    """Clear frames for a MOV made from raw RGBA (decision 54): transparent
    black frames, or opaque black for a keyless source, added to the raw
    picture; and one frame of silence in front of the sound when one goes at
    the start, so it stays in sync."""
    start, end = _clear_counts(clear)
    if not (start or end):
        return
    px = np.zeros((height, width, 4), np.uint8)
    if not keyed:
        px[..., 3] = 255
    frame = px.tobytes()
    _pad_file(raw_rgba, frame * start, frame * end)
    if start and stereo_pcm:
        _pad_file(stereo_pcm, b'\0' * (_samples_per_frame(fps) * start * 2 * sample_bytes), b'')
    where = {(1, 0): 'at the start', (0, 1): 'at the end', (1, 1): 'at the start and end'}[(start, end)]
    log(f"  Added a {'clear' if keyed else 'black'} frame {where}")


def add_clear_tga_frames(folder: str, clear, log=print) -> int:
    """Add clear frames to a finished TGA sequence folder (decision 54), for
    every TGA route, including those the interface runs through ffmpeg itself.
    The numbering keeps its start (0000 or 0001) and its width and runs on
    without a gap: a frame at the start moves every frame up one. Transparent
    black when the frames have a key, opaque black when they have none.
    Returns how many frames were added."""
    start, end = _clear_counts(clear)
    if not (start or end):
        return 0
    names = sorted(f for f in os.listdir(folder)
                   if f.lower().endswith('.tga') and not f.startswith('._'))
    parsed = []
    for n in names:
        mm = re.match(r'^(.*?)(\d+)(\.tga)$', n, re.IGNORECASE)
        if not mm:
            raise ValueError(f"{n} in {folder} is not a numbered TGA frame, so clear frames "
                             f"cannot be added.")
        parsed.append((mm.group(1), int(mm.group(2)), len(mm.group(2)), mm.group(3)))
    if not parsed:
        return 0
    prefix, first, width, ext = parsed[0]
    with Image.open(os.path.join(folder, names[0])) as im:
        size, keyed = im.size, 'A' in im.getbands()
    clear_img = Image.new('RGBA', size, (0, 0, 0, 0 if keyed else 255))
    name = lambda i: f"{prefix}{i:0{width}d}{ext}"
    if start:
        for (_, num, _, _), old in sorted(zip(parsed, names), key=lambda t: -t[0][1]):
            os.rename(os.path.join(folder, old), os.path.join(folder, name(num + start)))
        for i in range(start):
            clear_img.save(os.path.join(folder, name(first + i)), format='TGA')
    if end:
        last = parsed[-1][1] + start
        for i in range(end):
            clear_img.save(os.path.join(folder, name(last + 1 + i)), format='TGA')
    where = {(1, 0): 'at the start', (0, 1): 'at the end', (1, 1): 'at the start and end'}[(start, end)]
    log(f"  Added a {'clear' if keyed else 'black'} frame {where}")
    return start + end


def _sound_file_pcm24(sound_file: str, tmp: str, log=print) -> str:
    """A chosen sound file as the 24-bit PCM _prores_cmd takes (pcm_24bit),
    at its own length: a MOV keeps the whole sound (2026-10-11)."""
    stereo = _sound_file_stereo24(sound_file, log)
    path = os.path.join(tmp, 'sound.s32')
    (np.asarray(stereo, np.int64) << 8).astype('<i4').tofile(path)
    return path


def _hula_convert_eif_to_mov(eif_path: str, dest_parent: str,
                             include_audio: bool = True, out_name: str = None,
                             log=print, sound_file: str = None,
                             clear_frames: str = None, no_alpha: bool = False,
                             lut: dict = None) -> str:
    """Convert one EIF to a ProRes 4444 MOV, with .eaf audio if present.

    The output is an ordinary QuickTime file: picture, key as a real alpha
    channel, and sound when the clip has a companion .eaf. Nothing about it is
    K-Frame specific, so there is nothing here for a desk to confirm.
    """
    h    = EIFHeader(eif_path)
    stem = Path(eif_path).stem
    out_path = os.path.join(dest_parent, f"{out_name or stem}.mov")
    log(f"  {h.frame_count} frame(s) @ {h.fps:.0f}fps  clip: {h.clip_name or stem}")
    with _work_folder() as tmp:
        raw_rgba = os.path.join(tmp, 'rgba_raw.rgba')
        log(f"  Decoding {h.frame_count} frame(s) to RGBA...")
        with open(eif_path, 'rb') as f_in, open(raw_rgba, 'wb') as f_out:
            for i in range(h.frame_count):
                f_in.seek(h.video_start + i * 3 * _EIF_UNIT_BYTES)
                u0 = f_in.read(_EIF_UNIT_BYTES)
                u1 = f_in.read(_EIF_UNIT_BYTES)
                u2 = f_in.read(_EIF_UNIT_BYTES)
                f_out.write(np.asarray(_decode_eif_frame_rgba(u0, u1, u2)).tobytes())
                if (i + 1) % 10 == 0 or i + 1 == h.frame_count:
                    log(f"  Frame {i + 1}/{h.frame_count}")
        stereo_pcm = None
        if sound_file:
            stereo_pcm = _sound_file_pcm24(sound_file, tmp, log)
        elif include_audio:
            pcm = read_eaf_stereo24(eaf_path_for(eif_path), log=log)
            if pcm:
                stereo_pcm = os.path.join(tmp, 'audio.pcm')
                with open(stereo_pcm, 'wb') as af:
                    af.write(pcm)
            else:
                log("  No companion .eaf - MOV will be silent")
        lutc = _lut_for(lut, log)     # decision 78: the picture's colour, before clear frames
        if lutc:
            _lut_rgba_file(raw_rgba, 1920, 1080, *lutc)
        _pad_mov_inputs(raw_rgba, 1920, 1080, not no_alpha, stereo_pcm, 4, h.fps, clear_frames, log)
        log("  Encoding ProRes 4444..." + (" (no alpha: Ignore key)" if no_alpha else ""))
        _run_ffmpeg(_prores_cmd(raw_rgba, 1920, 1080, _fps_expr(h.fps),
                                stereo_pcm, out_path, pcm_24bit=True,
                                no_alpha=no_alpha,
                                colour=_lut_colour(lutc[0]) if lutc else None), check=True)
    log(f"  Done → {out_path}")
    return out_path


def convert_clip_to_mov(input_path: str, dest_dir: str, out_name: str, lut: dict,
                        include_audio: bool = True, sound_file: str = None,
                        clear_frames: str = None, no_alpha: bool = False,
                        key_changed: bool = False, from_unpacked: bool = False,
                        log=print) -> str:
    """A clip to a ProRes 4444 MOV through an HDR LUT or MacHuna's own HDR to
    SDR (Mac 2.12.0, Swift decision 79). Only the colour changes: the clip
    keeps its size, rate, frames (an interlaced clip stays as it is), key and
    sound; the MOV is labelled as the LUT's output says. Without a LUT it is
    refused: a clip is already a video file. Written beside its final name
    and moved in only when whole, so Stop or a failure leaves nothing."""
    info = get_video_info(input_path)
    # Decision 80 (2.12.0): a clip to MOV when something changes, only that
    # redone. `key_changed`: the bridge merged in or removed a key, so this
    # file is not the user's own any more.
    starts0, ends0 = _clear_counts(clear_frames)
    sound_same = sound_file is None and (include_audio or not info.get('has_audio'))
    alpha_same = not (no_alpha and info.get('has_alpha'))
    # `from_unpacked` (2.16.0 rc2, David's PC test): the input is MacHuna's
    # own unpacked copy of a K2 .gxf, not a MOV the user has, so its first
    # MOV is a real conversion: copied as it is, never "nothing to change".
    if not lut and not starts0 and not ends0 and sound_same and alpha_same and not key_changed \
            and not from_unpacked:
        raise ValueError(f"{os.path.basename(input_path)}: nothing to change. It is already a "
                         f"QuickTime MOV and no setting changes it, so nothing was written.")
    if not lut and not starts0 and not ends0 and alpha_same and not key_changed:
        return _mov_with_new_sound(input_path, info, dest_dir, out_name, include_audio,
                                   sound_file, log)
    if not lut:
        return _mov_reencoded(input_path, info, dest_dir, out_name, include_audio, sound_file,
                              clear_frames, no_alpha, log)
    lutc = _lut_for(lut, log, info, input_path)       # the refusals, before anything is written
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    W, H, fps = info['width'], info['height'], info.get('fps', 25.0)
    keyed = info.get('has_alpha', False) and not no_alpha
    sound = sound_file or (input_path if include_audio and info.get('has_audio') else None)
    starts, ends = _clear_counts(clear_frames)
    vf = [_UNTAGGED_HD_AS_709] if _assume_709_and_say(info, log) else []
    if starts or ends:
        vf.append(f"format=rgba64le,tpad=start={starts}:stop={ends}:start_mode=add:stop_mode=add:"
                  f"color=black{'@0' if keyed else ''}")
        log(f"  Adding {'clear' if keyed else 'black'} frame(s): {starts} at the start, {ends} at the end")
    log(f"  Clip to MOV: {os.path.basename(input_path)}, {W}x{H} at {fps:g}fps, colour only")
    os.makedirs(dest_dir, exist_ok=True)
    out_path = os.path.join(dest_dir, f"{out_name}.mov")
    part = _mov_part_path(dest_dir, out_name)
    with _work_folder() as tmp:
        sound_in = []
        if sound:
            pcm = _sound_file_pcm24(sound, tmp, log)
            if starts:
                _pad_file(pcm, b'\0' * (_samples_per_frame(fps) * starts * 8), b'')
            sound_in = ['-f', 's32le', '-ar', str(EAF_SAMPLE_RATE), '-ac', '2',
                        '-i', pcm, '-map', '0:v', '-map', '1:a']
        dec = ([ffmpeg, '-y', '-v', 'error', '-i', input_path, '-map', '0:v:0']
               + (['-vf', ','.join(vf)] if vf else [])
               + ['-f', 'rawvideo', '-pix_fmt', 'rgba64le', '-'])
        try:
            # A keyless clip stays keyless (it gained a solid key: the review).
            _rgba_through_lut(dec, _lut_mov_encode(W, H, fps, sound_in, bool(sound), not keyed,
                                                   lutc[0], part, keep=_clip_keep_args(input_path)),
                              W, H, *lutc)
            os.replace(part, out_path)
        finally:
            if os.path.exists(part):
                os.remove(part)
    log(f"  Done → {out_path}")
    return out_path


def _clip_keep_args(path: str):
    """What a MOV made from a clip must keep (the 2.12.0 review): its field
    order, pixel shape and timecode. Returns (filters, encoder arguments)."""
    import json
    s = _first_video_stream(path)
    order = s.get('field_order', 'progressive')
    vf, args = [], []
    if order in ('tt', 'tb'):
        vf.append('setfield=tff'); args += ['-flags', '+ildct', '-field_order', 'tt']
    elif order in ('bb', 'bt'):
        vf.append('setfield=bff'); args += ['-flags', '+ildct', '-field_order', 'bb']
    sar = s.get('sample_aspect_ratio') or ''
    if sar and sar not in ('0:1', '1:1', 'N/A'):
        vf.append('setsar=' + sar.replace(':', '/'))
    tc = (s.get('tags') or {}).get('timecode')
    if not tc:
        out = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                              '-show_format', '-show_streams', path], capture_output=True, text=True,
                             encoding='utf-8', stdin=subprocess.DEVNULL)
        try:
            j = json.loads(out.stdout or '{}')
        except ValueError:
            j = {}
        tc = ((j.get('format') or {}).get('tags') or {}).get('timecode') or next(
            ((st.get('tags') or {}).get('timecode') for st in j.get('streams', [])
             if (st.get('tags') or {}).get('timecode')), None)
    if tc:
        args += ['-timecode', tc]
    return vf, args


def _mov_part_path(dest_dir: str, out_name: str) -> str:
    """Where a MOV is written before it is finished: in the same hidden
    folder as an unfinished EIF (`_eif_partial_path`), the FOLDER dot-named,
    not the file, because iCloud flags a dot-named file hidden and the flag
    survives the rename (2.5.6). Found by the 2.12.0 review: the MOV routes
    wrote '.NAME.machuna-part.mov' beside the output."""
    folder = os.path.join(dest_dir, _EIF_PARTIAL_DIR)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"{out_name}.machuna-part.mov")


def _mov_place(part: str, out_path: str):
    os.replace(part, out_path)


def _mov_with_new_sound(input_path: str, info: dict, dest_dir: str, out_name: str,
                        include_audio: bool, sound_file: str, log=print) -> str:
    """Decision 80: only the sound changes, so the picture is COPIED, not
    re-encoded (no generation loss), with the chosen sound, or none."""
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    os.makedirs(dest_dir, exist_ok=True)
    out_path = os.path.join(dest_dir, f"{out_name}.mov")
    part = _mov_part_path(dest_dir, out_name)
    with _work_folder() as tmp:
        cmd = [ffmpeg, '-y', '-v', 'error', '-i', input_path]
        if sound_file:
            pcm = _sound_file_pcm24(sound_file, tmp, log)
            cmd += ['-f', 's32le', '-ar', str(EAF_SAMPLE_RATE), '-ac', '2', '-i', pcm,
                    '-map', '0:v:0', '-map', '1:a', '-c:a', 'pcm_s24le']
        elif include_audio and info.get('has_audio'):
            # An unpacked .gxf with nothing changed: its own sound, as it is.
            cmd += ['-map', '0:v:0', '-map', '0:a', '-c:a', 'copy']
        else:
            cmd += ['-map', '0:v:0', '-an']
        cmd += ['-c:v', 'copy', part]
        log(f"  Clip to MOV: {os.path.basename(input_path)}, picture copied, "
            + (f"sound: {os.path.basename(sound_file)}" if sound_file
               else "its own sound" if include_audio and info.get('has_audio') else "sound removed"))
        try:
            _check_stop()
            _run_ffmpeg(cmd, check=True)
            _check_stop()
            _mov_place(part, out_path)
        finally:
            if os.path.exists(part):
                os.remove(part)
    log(f"  Done → {out_path}")
    return out_path


def _mov_reencoded(input_path: str, info: dict, dest_dir: str, out_name: str,
                   include_audio: bool, sound_file: str, clear_frames: str,
                   no_alpha: bool, log=print) -> str:
    """Decision 80: clear frames, Ignore key or a key change without HDR: the
    picture re-encoded as ProRes 4444 at its own size and rate, keeping its
    colour label; the sound as chosen."""
    ffmpeg = _get_ffmpeg_path('ffmpeg')
    os.makedirs(dest_dir, exist_ok=True)
    out_path = os.path.join(dest_dir, f"{out_name}.mov")
    part = _mov_part_path(dest_dir, out_name)
    fps = info.get('fps', 25.0)
    keyed = info.get('has_alpha', False) and not no_alpha
    starts, ends = _clear_counts(clear_frames)
    sound = sound_file or (input_path if include_audio and info.get('has_audio') else None)
    vf = []
    if starts or ends:
        vf.append(f"tpad=start={starts}:stop={ends}:start_mode=add:stop_mode=add:"
                  f"color=black{'@0' if keyed else ''}")
        log(f"  Adding {'clear' if keyed else 'black'} frame(s): {starts} at the start, {ends} at the end")
    # The clip's own colour label, all three parts: set on the encoder alone,
    # ffmpeg kept only the matrix (the same as decision 78's MOV, 2026-11-14).
    tags = [(opt, info.get(field)) for opt, field in (('color_primaries', 'color_primaries'),
                                                      ('color_trc', 'color_transfer'),
                                                      ('colorspace', 'color_space'))
            if info.get(field) not in (None, '', 'unknown', 'unspecified', 'reserved')]
    if tags:
        vf.append('setparams=' + ':'.join(f'{o}={v}' for o, v in tags))
    enc_tags = [x for o, v in tags for x in ('-' + o, v)]
    keep_vf, keep_args = _clip_keep_args(input_path)
    vf += keep_vf
    enc_tags += keep_args
    with _work_folder() as tmp:
        cmd = [ffmpeg, '-y', '-v', 'error', '-i', input_path]
        if sound:
            pcm = _sound_file_pcm24(sound, tmp, log)
            if starts:
                _pad_file(pcm, b'\0' * (_samples_per_frame(fps) * starts * 8), b'')
            cmd += ['-f', 's32le', '-ar', str(EAF_SAMPLE_RATE), '-ac', '2', '-i', pcm,
                    '-map', '0:v:0', '-map', '1:a', '-c:a', 'pcm_s24le']
        else:
            cmd += ['-map', '0:v:0', '-an']
        if vf:
            cmd += ['-vf', ','.join(vf)]
        cmd += ['-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', _prores_pix_fmt(not keyed)] + enc_tags + [part]
        log(f"  Clip to MOV: {os.path.basename(input_path)}, picture re-encoded, colour label kept")
        try:
            _check_stop()
            _run_ffmpeg(cmd, check=True)
            _check_stop()
            _mov_place(part, out_path)
        finally:
            if os.path.exists(part):
                os.remove(part)
    log(f"  Done → {out_path}")
    return out_path


def _lut_mov_encode(W: int, H: int, fps: float, sound_in: list, has_sound: bool,
                    no_alpha: bool, cube: dict, out_path: str, keep=None) -> list:
    """The ProRes 4444 encode for frames that came through a LUT as 16-bit
    RGBA on its input, labelled as the LUT's output says. One place for the
    sequence and clip routes, so the two cannot drift apart."""
    primaries, trc, matrix = _lut_colour(cube)
    # `keep`: a clip's (filters, encoder arguments) from `_clip_keep_args`;
    # None for a sequence, whose arguments are exactly as they always were.
    keep_vf, keep_args = keep or ([], [])
    return ([_get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgba64le',
             '-s', f'{W}x{H}', '-framerate', _fps_expr(fps), '-i', '-'] + sound_in
            + ['-vf', ','.join([f'setparams=color_primaries={primaries}:color_trc={trc}:colorspace={matrix}']
                               + keep_vf)]
            + ['-c:v', 'prores_ks', '-profile:v', '4444', '-pix_fmt', _prores_pix_fmt(no_alpha),
               '-color_primaries', primaries, '-color_trc', trc, '-colorspace', matrix,
               '-r', _fps_expr(fps)]
            + (['-c:a', 'pcm_s24le', '-ar', str(EAF_SAMPLE_RATE)] if has_sound else [])
            + keep_args + [out_path])


def convert_tga_seq_to_mov(tga_files: list, dest_dir: str, out_name: str,
                           fps: float, vf: str = None, out_fps: float = None,
                           log=print, sound_file: str = None,
                           clear_frames: str = None, no_alpha: bool = False,
                           lut: dict = None) -> str:
    """Convert a TGA sequence to a ProRes 4444 MOV. TGA carries no audio;
    sound_file adds one at its own length (2026-10-11).

    32-bit RGBA TGAs keep their key as a real alpha channel. The interlace
    filter is supplied by the caller rather than worked out here: the rules for
    a raw TGA pile with no declared source rate are subtle and already written
    down once in _run_to_tga_seq. Deriving them twice is how the two paths
    would drift apart.
    """
    os.makedirs(dest_dir, exist_ok=True)
    out_path = os.path.join(dest_dir, f"{out_name}.mov")
    ffmpeg   = _get_ffmpeg_path('ffmpeg')
    # Deinterlacing bobs one frame into two, so the result runs at double the
    # source rate. Pinning the output back to `fps` would discard half of it.
    out_fps  = out_fps or fps
    log(f"  {len(tga_files)} frame(s) @ {fps:g}fps → ProRes 4444"
        + (f" (out {out_fps:g}fps)" if out_fps != fps else ""))
    lutc = _lut_for(lut, log)
    with _work_folder() as tmp:
        frames_in = _tga_input_args(tga_files, tmp, _fps_expr(fps))
        cmd = [ffmpeg, '-y'] + frames_in
        sound_in = []
        # Decision 54: clear frames added after any deinterlace, so one is one
        # frame of the output; the sound one frame later with one at the start.
        starts, ends = _clear_counts(clear_frames)
        if sound_file:
            pcm = _sound_file_pcm24(sound_file, tmp, log)
            if starts:
                _pad_file(pcm, b'\0' * (_samples_per_frame(out_fps) * starts * 8), b'')
            sound_in = ['-f', 's32le', '-ar', str(EAF_SAMPLE_RATE), '-ac', '2',
                        '-i', pcm, '-map', '0:v', '-map', '1:a']
            cmd += sound_in
        if starts or ends:
            with Image.open(tga_files[0]) as im:
                keyed = 'A' in im.getbands() and not no_alpha
            pad = (f"format=rgba,tpad=start={starts}:stop={ends}:start_mode=add:stop_mode=add:"
                   f"color=black{'@0' if keyed else ''}")
            vf = f"{vf},{pad}" if vf else pad
            log(f"  Adding {'clear' if keyed else 'black'} frame(s): {starts} at the start, {ends} at the end")
        if lutc:
            # Decision 78: the frames (deinterlaced and padded as below) at the
            # output rate, 16-bit RGBA through the LUT, then encoded and
            # labelled as the LUT's output says.
            with Image.open(tga_files[0]) as im:
                W, H = im.size
            dec = ([ffmpeg, '-y', '-v', 'error'] + frames_in + (['-vf', vf] if vf else [])
                   + ['-r', _fps_expr(out_fps), '-f', 'rawvideo', '-pix_fmt', 'rgba64le', '-'])
            enc = _lut_mov_encode(W, H, out_fps, sound_in, bool(sound_file), no_alpha, lutc[0], out_path)
            _rgba_through_lut(dec, enc, W, H, *lutc)
            log(f"  Done → {out_path}")
            return out_path
        if vf:
            cmd += ['-vf', vf]
        cmd += ['-c:v', 'prores_ks', '-profile:v', '4444',
                '-pix_fmt', _prores_pix_fmt(no_alpha),
                '-color_primaries', 'bt709', '-color_trc', 'bt709',
                '-colorspace', 'bt709',
                '-r', _fps_expr(out_fps)]
        if sound_file:
            cmd += ['-c:a', 'pcm_s24le', '-ar', str(EAF_SAMPLE_RATE)]
        cmd.append(out_path)
        _run_ffmpeg(cmd, check=True)
    log(f"  Done → {out_path}")
    return out_path


def _hula_convert_mov(sws_path: str, dest_parent: str,
                      include_audio: bool = True, out_name: str = None,
                      log=print, sound_file: str = None,
                      clear_frames: str = None, no_alpha: bool = False,
                      lut: dict = None) -> str:
    """Convert one SWS to a ProRes 4444 MOV with embedded alpha and audio.

    Named after the source file rather than a slot number: this is an ordinary
    video file for an edit suite, not something addressed by slot on a desk.
    """
    header   = HulaSWSHeader(sws_path)
    log(f"  {header}")
    fill_off = header.data_offset
    key_off  = header.data_offset + header.plane_size * header.frame_count
    out_path = os.path.join(dest_parent, f"{out_name or Path(sws_path).stem}.mov")
    with _work_folder() as tmp:
        raw_rgba = os.path.join(tmp, 'rgba_raw.rgba')
        log(f"  Decoding {header.frame_count} frame(s) to RGBA...")
        with open_sws(sws_path) as f_in, open(raw_rgba, 'wb') as f_out:
            for i in range(header.frame_count):
                f_in.seek(fill_off + i * header.plane_size)
                fill_bytes = f_in.read(header.plane_size)
                key_bytes  = None
                if header.has_key:
                    f_in.seek(key_off + i * header.plane_size)
                    key_bytes = f_in.read(header.plane_size)
                rgb, alpha = _hula_decode_frame(fill_bytes, key_bytes,
                                                header.width, header.height)
                rgba = np.dstack([rgb, alpha[:, :, np.newaxis]])
                f_out.write(rgba.tobytes())
                if (i + 1) % 10 == 0 or i + 1 == header.frame_count:
                    log(f"  Frame {i + 1}/{header.frame_count}")
        pcm_24bit = bool(sound_file)
        if sound_file:
            stereo_pcm = _sound_file_pcm24(sound_file, tmp, log)
        else:
            stereo_pcm = (_hula_extract_audio_stereo(sws_path, header, tmp, log)
                          if include_audio else None)
        lutc = _lut_for(lut, log)     # decision 78: the picture's colour, before clear frames
        if lutc:
            _lut_rgba_file(raw_rgba, header.width, header.height, *lutc)
        _pad_mov_inputs(raw_rgba, header.width, header.height,
                        bool(header.has_key) and not no_alpha,
                        stereo_pcm, 4 if pcm_24bit else 2, header.fps, clear_frames, log)
        log("  Encoding ProRes 4444..." + (" (no alpha: Ignore key)" if no_alpha else ""))
        _run_ffmpeg(_prores_cmd(raw_rgba, header.width, header.height,
                                _fps_expr(header.fps), stereo_pcm, out_path,
                                pcm_24bit=pcm_24bit, no_alpha=no_alpha,
                                colour=_lut_colour(lutc[0]) if lutc else None),
                    check=True)
    log(f"  Done → {out_path}")
    return out_path


def _fit_tga_folder_to_show(folder: str, target: str, clip_name, src_fps: float,
                            src_interlaced: bool, show: str, field_order: str = 'TFF',
                            log=print) -> int:
    """Swift decision 74.1 (David, 2026-11-05): fit a folder of TGAs written one
    per SWS or EIF frame to a PROGRESSIVE show (1080p50 or 1080p25), so they play
    for the clip's own length on the desk, which shows one TGA a frame. A K-Frame
    played a 25p clip's TGAs at double speed on a 50p desk (2026-11-05).

    Interlaced (woven 25) material is deinterlaced: a frame per field for 50p, a
    frame per frame for 25p (`_i_to_p_plan`, as for a clip). Progressive material
    at the other rate has frames repeated or picked by time (`_retime_tga_folder`,
    decision H). Already right: untouched. Only the 25/50 family is fitted;
    other rates keep today's handling. Returns the number of TGAs."""
    show_fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[show]]
    start = tga_start_number(target)
    pattern = os.path.join(folder, tga_frame_pattern(target, tga_clip_name(target, clip_name)))
    names = sorted(n for n in os.listdir(folder)
                   if n.lower().endswith('.tga') and not n.startswith('.'))
    family = any(abs(src_fps - r) < 0.5 for r in (25.0, 50.0))
    if 'i' in show or not family or not names:
        return len(names)
    if src_interlaced:
        parity = 'bff' if field_order == 'BFF' else 'tff'
        vf, _produced, _t = _i_to_p_plan(src_fps, show, parity=parity)
        files = [os.path.join(folder, n) for n in names]
        with _work_folder() as tmp:
            made = os.path.join(tmp, 'out')
            os.makedirs(made)
            cmd = ([_get_ffmpeg_path('ffmpeg'), '-y'] + _tga_input_args(files, tmp, f'{src_fps:g}')
                   + ['-vf', f'{vf},scale=flags=bitexact', '-start_number', str(start),
                      os.path.join(made, os.path.basename(pattern))])
            _run_ffmpeg(cmd, check=True)
            for n in names:
                os.remove(os.path.join(folder, n))
            for n in sorted(os.listdir(made)):
                os.replace(os.path.join(made, n), os.path.join(folder, n))
        count = len([n for n in os.listdir(folder) if n.lower().endswith('.tga')])
        log(f"  Interlaced, for a {show[4:]} show: deinterlaced, {len(names)} → {count} TGAs, "
            f"duration kept")
        return count
    if abs(src_fps - show_fps) >= 0.01:
        return _retime_tga_folder(folder, pattern, start, src_fps, show_fps, log)
    return len(names)


def tga_carries_sound(target: str) -> bool:
    """Whether a named TGA output writes the row's sound beside its frames
    (decision 87): Acuity / Vision, Carbonite and XVS / MLS TGA. Not MVS Sony
    TGA (2.13.0 change list item 1, David 2026-11-24): an MVS records sound
    from embedded SDI and cannot import a WAV, so one among the frames could
    make a Select All at the desk fail."""
    return tga_named(target) and target != HULA_TARGET_SONY_TGA


def write_tga_sound(folder: str, target: str, cn, source: str = None,
                    sound_file: str = None, standard: str = '1080p50',
                    clear_frames: str = None, log=print):
    """The row's sound beside a named TGA clip's frames (Swift decision 87,
    David 2026-11-22): `<folder>/<name>.wav`, the name exactly the clip's, as
    a Ross desk links a WAV by the same name (Sony links by hand). 48 kHz
    stereo 24-bit, exactly the picture's length at the standard's rate
    (padded with silence or cut), one frame of silence per clear frame at the
    start. The sound is `sound_file` when given, else the source's own (clip,
    SWS or EIF). Call it after the frames are final. Returns the WAV's path,
    or None, writing nothing, for another target or when there is no sound."""
    import wave
    if not tga_carries_sound(target):
        return None
    if sound_file:
        stereo = _sound_file_stereo24(sound_file, log)
    else:
        stereo = _clip_sound_stereo24(source) if source else None
    if stereo is None or len(stereo) == 0:
        return None
    fps = FORMAT_VARIANT_FPS[FORMAT_VARIANTS[standard]]
    frames = sum(1 for f in os.listdir(folder) if f.lower().endswith('.tga'))
    stereo = np.asarray(_delay_sound(stereo, fps, clear_frames), np.int64).reshape(-1, 2)
    n = int(round(frames * EAF_SAMPLE_RATE / fps))
    have = len(stereo)
    if have < n:
        stereo = np.concatenate([stereo, np.zeros((n - have, 2), np.int64)])
    stereo = stereo[:n]
    out_path = os.path.join(folder, f"{cn}.wav")
    tmp = f"{out_path}.part-{os.getpid()}"
    try:
        with wave.open(tmp, 'wb') as w:
            w.setnchannels(2)
            w.setsampwidth(3)
            w.setframerate(EAF_SAMPLE_RATE)
            w.writeframes((stereo & 0xFFFFFF).astype('<u4').view(np.uint8)
                          .reshape(-1, 4)[:, :3].tobytes())
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    note = ('' if have == n else
            f" (the sound runs {have / EAF_SAMPLE_RATE:.2f}s, "
            f"{'cut' if have > n else 'padded with silence'} to the picture)")
    log(f"  Sound: {cn}.wav, {n / EAF_SAMPLE_RATE:.2f}s, 24-bit 48 kHz stereo{note}")
    return out_path


# ── Sony SCZ (Swift decision 91, David 2026-11-23) ───────────────────────────
#
# An SCZ is the content archive of a Sony XVS-G1 or MLS-X1 ("Import as
# Archive"): a zip of numbered folders of frames, a folder per sound, and
# LogicalMaterials.json saying, for each clip, its name, desk folder, memo,
# tags and rate, and which folders hold its fill (0), key (1) and sound (2).
# Learned from the desk's own exports and a Sony user's MLS-X1 tests (engine
# DEVELOPMENT_NOTES, "SONY DESK RESULTS"); limits from Sony's MLS-X1 manual.
# MacHuna writes frames as the desk's own multi-clip export does: TGA,
# uncompressed 32-bit, bottom row first, one folder as fill and key. It reads
# that and Sony's own SFU frames.

HULA_TARGET_SONY_SCZ = "Sony SCZ"
SCZ_DEFAULT_FOLDER = '/Default_Folder/'
SCZ_FOLDER_MAX = 32        # MLS-X1 manual: folder names
SCZ_FOLDER_LEVELS = 5      # "Folders cannot be created under a folder at the 5th level"
SCZ_TAG_MAX = 24
SCZ_MEMO_MAX = 255
_SCZ_BAD = set('\\:*?"<>|')
# The 4,096-byte header of every SFU frame the desk wrote (identical in all
# 102 of one export, and in ours, which loaded): 1920x1080, 5,120-byte lines.
SCZ_SFU_HEADER = (b"ULM FM  " + struct.pack("<7I", 1, 0x1000, 1920, 5120, 1080, 1, 1)
                  + bytes.fromhex("56c96d40")).ljust(4096, b"\0")


def scz_folder(text) -> str:
    """A desk folder as the archive holds it ("/Match Day/Goals/"); blank is
    the desk's own Default_Folder. At most five levels of 32 characters, none
    of \\ : * ? " < > |."""
    parts = [p.strip() for p in str(text or '').replace('\\', '/').split('/') if p.strip()]
    if not parts:
        return SCZ_DEFAULT_FOLDER
    if len(parts) > SCZ_FOLDER_LEVELS:
        raise ValueError(f"A desk folder can be at most {SCZ_FOLDER_LEVELS} levels deep.")
    for part in parts:
        if len(part) > SCZ_FOLDER_MAX:
            raise ValueError(f"A desk folder name can be at most {SCZ_FOLDER_MAX} characters: \"{part}\".")
        if any(c in _SCZ_BAD for c in part):
            raise ValueError(f"A desk folder name cannot hold \\ : * ? \" < > |: \"{part}\".")
    return '/' + '/'.join(parts) + '/'


def scz_tags(text) -> list:
    """Tags typed as one line, separated by commas; each at most 24 characters."""
    out = []
    for t in str(text or '').split(','):
        t = t.strip()
        if not t or t in out:
            continue
        if len(t) > SCZ_TAG_MAX:
            raise ValueError(f"A tag can be at most {SCZ_TAG_MAX} characters: \"{t}\".")
        out.append(t)
    return out


def scz_memo(text) -> str:
    v = str(text or '').strip()
    if len(v) > SCZ_MEMO_MAX:
        raise ValueError(f"A memo can be at most {SCZ_MEMO_MAX} characters.")
    return v


def scz_frame_rate(fps) -> int:
    """The archive's rate (frames a second x 100). 25 and 50 are the only ones
    seen in a desk's own archives, so the only ones written."""
    for rate in (25.0, 50.0):
        if abs(float(fps) - rate) < 0.01:
            return int(rate * 100)
    raise ValueError(f"Sony SCZ is written at 25 or 50 frames a second, not {float(fps):g}.")


def _scz_tga(rgba) -> bytes:
    """One frame as the desk writes TGA inside an archive: uncompressed 32-bit,
    bottom row first (descriptor 0x08), BGRA, the 26-byte TGA 2.0 footer."""
    h, w = rgba.shape[:2]
    head = bytes([0, 0, 2]) + bytes(9) + int(w).to_bytes(2, 'little') + int(h).to_bytes(2, 'little') + bytes([32, 0x08])
    return head + np.ascontiguousarray(rgba[::-1][:, :, [2, 1, 0, 3]]).tobytes() + bytes(8) + b"TRUEVISION-XFILE.\0"


# Deflate level for SCZ archives (David, 2026-11-24): the fast setting. The
# Sony user's MLS-X1 imported and played a level-1 archive; about five times
# quicker to write than the standard 6, files about 25% bigger. The level does
# not show in the zip's headers (method 8 either way).
SCZ_ZIP_LEVEL = 1


def write_scz(dest_path: str, clips: list, log=print) -> str:
    """Write an SCZ holding `clips`, each {'name', 'folder', 'memo', 'tags',
    'frames' (TGA or PNG files, in order), 'sound' (a WAV or None),
    'frame_rate' (2500 or 5000)}. Written to a temporary name and moved into
    place only when whole, so a failure or Stop never leaves half an archive.
    Two clips of one name (any case) are refused: the desk would quietly
    rename the second."""
    import zipfile
    seen = {}
    for c in clips:
        key = c['name'].casefold()
        if key in seen:
            both = (f"\"{seen[key]}\"" if seen[key] == c['name']
                    else f"\"{seen[key]}\" and \"{c['name']}\"")
            raise ValueError(f"Two clips are called {both} in one archive: the desk "
                             f"would rename one. Give each a name of its own.")
        seen[key] = c['name']
    now = str(int(time.time() * 1000))
    stamp = time.localtime()[:6]

    def entry(name):
        zi = zipfile.ZipInfo(name, stamp)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.create_system = 0
        return zi
    tmp = f"{dest_path}.part-{os.getpid()}"
    logical, n = [], 0
    try:
        with zipfile.ZipFile(tmp, 'w', allowZip64=True) as z:
            for c in clips:
                n += 1
                pic = f"{n:06d}"
                for i, frame in enumerate(c['frames']):
                    _check_stop()
                    with Image.open(frame) as im:
                        rgba = np.asarray(im.convert('RGBA'))
                    z.writestr(entry(f"{pic}/{c['name']}#{i:06d}.TGA"), _scz_tga(rgba),
                               compresslevel=SCZ_ZIP_LEVEL)
                physical, dates = {"0": pic, "1": pic}, {pic: now}
                if c.get('sound'):
                    n += 1
                    aud = f"{n:06d}"
                    z.write(c['sound'], f"{aud}/{c['name']}.WAV", compress_type=zipfile.ZIP_DEFLATED,
                            compresslevel=SCZ_ZIP_LEVEL)
                    physical["2"], dates[aud] = aud, now
                logical.append({"physical_id": physical, "comment": c.get('memo') or '',
                                "folder": c.get('folder') or SCZ_DEFAULT_FOLDER,
                                "unique_name": c['name'], "tags": list(c.get('tags') or []),
                                "trim_info": {}, "frame_rate": int(c['frame_rate']),
                                "physical_last_modified_date": dates, "sfu_scan_type": ""})
                log(f"  SCZ: {c['name']}: {len(c['frames'])} frame(s)"
                    f"{', with sound' if c.get('sound') else ''}, into {c.get('folder') or SCZ_DEFAULT_FOLDER}")
            z.writestr(entry("LogicalMaterials.json"), json.dumps({"logical": logical}),
                       compresslevel=SCZ_ZIP_LEVEL)
        os.replace(tmp, dest_path)
    except OSError as e:
        size = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        try:
            free = shutil.disk_usage(os.path.dirname(os.path.abspath(tmp))).free
        except OSError:
            free = 0
        if _fat32_limit_hit(e, size, free):
            raise ValueError("This archive is over 4 GB, which a FAT32 memory stick cannot hold. "
                             "Write it to an exFAT stick, or use One file per clip.") from None
        raise
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return dest_path


def _fat32_limit_hit(e: OSError, size: int, free: int) -> bool:
    """Whether a failed write hit FAT32's 4 GB file limit, as each system
    reports it: macOS EFBIG; Windows winerror 223 (ERROR_FILE_TOO_LARGE), or
    ENOSPC (ERROR_DISK_FULL) with the file at the limit and room still left
    on the disk, so a disk that is really full is still said to be full (the
    M1's 2.13.0 review)."""
    import errno
    if e.errno == errno.EFBIG or getattr(e, 'winerror', None) == 223:
        return True
    return e.errno == errno.ENOSPC and size >= 0xFC000000 and free > 64 * 1024 ** 2


def _scz_number(name: str) -> int:
    mt = re.search(r'(\d+)\.[^.]+$', name)
    return int(mt.group(1)) if mt else -1


def read_scz(path: str) -> list:
    """The clips in an SCZ, in the archive's order: each {'index', 'name',
    'folder', 'memo', 'tags', 'frame_rate', 'fps', 'frames', 'kind' ('tga' or
    'sfu'), 'fill', 'key' (entry lists; key None when the fill's alpha is the
    key), 'sound' (an entry or None), 'sound_seconds', 'scan'}. Refused in
    plain words when it is not an archive MacHuna can read."""
    import zipfile, wave, io
    name = os.path.basename(path)
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise ValueError(f"{name} is not a Sony SCZ archive MacHuna can read.") from None
    with z:
        try:
            meta = json.loads(z.read('LogicalMaterials.json')).get('logical') or []
        except (KeyError, ValueError):
            raise ValueError(f"{name} has no list of clips (LogicalMaterials.json), "
                             f"so it is not a Sony SCZ archive.") from None
        names = [i.filename for i in z.infolist() if not i.is_dir()]

        def folder_files(folder, exts):
            got = [n for n in names if n.startswith(folder + '/') and n.lower().endswith(exts)]
            return sorted(got, key=_scz_number)
        clips = []
        for index, c in enumerate(meta):
            ids = c.get('physical_id') or {}
            fill_dir = ids.get('0')
            if not fill_dir:
                continue
            fill = folder_files(fill_dir, ('.tga', '.sfu'))
            if not fill:
                continue
            kind = 'sfu' if fill[0].lower().endswith('.sfu') else 'tga'
            key_dir = ids.get('1')
            key = (folder_files(key_dir, ('.tga', '.sfu'))
                   if key_dir and key_dir != fill_dir else None)
            sound = None
            if ids.get('2'):
                wavs = folder_files(ids['2'], ('.wav',))
                sound = wavs[0] if wavs else None
            seconds = 0.0
            if sound:
                try:
                    with wave.open(io.BytesIO(z.read(sound))) as w:
                        seconds = w.getnframes() / float(w.getframerate())
                except (wave.Error, EOFError):
                    seconds = 0.0
            rate = int(c.get('frame_rate') or 5000)
            clips.append({'index': index, 'name': str(c.get('unique_name') or f'Clip {index + 1}'),
                          'folder': c.get('folder') or SCZ_DEFAULT_FOLDER,
                          'memo': c.get('comment') or '', 'tags': list(c.get('tags') or []),
                          'frame_rate': rate, 'fps': rate / 100.0, 'frames': len(fill),
                          'kind': kind, 'fill': fill, 'key': key, 'sound': sound,
                          'sound_seconds': seconds, 'scan': c.get('sfu_scan_type') or ''})
    return clips


def _scz_safe(name: str) -> str:
    v = re.sub(r'[\\/:*?"<>|]+', '_', name).strip(' .') or 'Clip'
    return v[:64]


def extract_scz_clip(path: str, index: int, out_dir: str, log=print) -> dict:
    """Unpack clip `index` (as `read_scz` numbers them) into `out_dir` as an
    ordinary TGA sequence, `NAME#000000.tga` on, with its sound beside it as
    `NAME.wav` (the rule of `sequence_sound_file`), so every MacHuna route and
    the player take it as they take any sequence. SFU frames are decoded with
    the SWS's own decoder, each word turned round first. Returns {'files',
    'first', 'sound'}."""
    import io, zipfile
    clip = next((c for c in read_scz(path) if c['index'] == index), None)
    if clip is None:
        raise ValueError(f"{os.path.basename(path)} has no clip {index + 1}.")
    os.makedirs(out_dir, exist_ok=True)
    safe = _scz_safe(clip['name'])
    files = []
    with zipfile.ZipFile(path) as z:
        for i, entry in enumerate(clip['fill']):
            _check_stop()
            out = os.path.join(out_dir, f"{safe}#{i:06d}.tga")
            if clip['kind'] == 'tga' and not clip['key']:
                # Already a whole TGA with its key in the alpha: copied as it
                # is, no decoding (a bundle opens in seconds, not minutes).
                with open(out, 'wb') as f:
                    f.write(z.read(entry))
            elif clip['kind'] == 'tga':
                with Image.open(io.BytesIO(z.read(entry))) as im:
                    rgba = im.convert('RGBA')
                    if clip['key']:
                        with Image.open(io.BytesIO(z.read(clip['key'][min(i, len(clip['key']) - 1)]))) as k:
                            rgba.putalpha(k.convert('L'))
                    rgba.save(out)
            else:
                turn = lambda b: np.frombuffer(b[4096:], '>u4').astype('<u4').tobytes()
                fill = turn(z.read(entry))
                key = turn(z.read(clip['key'][min(i, len(clip['key']) - 1)])) if clip['key'] else None
                rgb, alpha = _hula_decode_frame(fill, key, 1920, 1080)
                Image.fromarray(np.dstack([rgb, alpha]), 'RGBA').save(out)
            files.append(out)
        sound = None
        if clip['sound']:
            sound = os.path.join(out_dir, f"{safe}.wav")
            with open(sound, 'wb') as f:
                f.write(z.read(clip['sound']))
    log(f"  SCZ: {clip['name']}: {len(files)} frame(s) unpacked{', with sound' if sound else ''}")
    return {'files': files, 'first': files[0] if files else None, 'sound': sound}


# ── Grass Valley K2 GXF read (David, 2026-12-08) ────────────────────────────
# A K2 Summit / Solo graphic exported as GXF (SMPTE 360M): one video track as
# the fill, a second as its own key, mono sound tracks and a timecode track.
# Read only: GXF into the supported formats, never the other way (no K2 to
# prove one on). Measured on a broadcaster's K2 files: DVCPRO HD 1440x1080
# 8-bit, unlabelled, video range (key 16 clear, 235 solid, fill black 16);
# AVC-Intra 1920x1080 10-bit labelled full range (key 4 clear, 1019 solid,
# fill black 4); both 1080i25 top field first; sound as eight mono tracks,
# the programme on tracks 1 and 2. ffmpeg's GXF reader reports "Error during
# demuxing: Operation not permitted" at the end of every file and still
# exits 0 with every frame read (checked on all fifteen files).

def _gxf_streams(path: str) -> tuple:
    """ffprobe's video and audio streams of `path`, in file order."""
    import json
    out = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                          '-show_streams', path],
                         capture_output=True, text=True, encoding='utf-8',
                         stdin=subprocess.DEVNULL)
    try:
        streams = json.loads(out.stdout or '{}').get('streams', []) if out.returncode == 0 else None
    except ValueError:
        streams = None
    if streams is None:
        raise ValueError(f"{os.path.basename(path)} could not be read: it is damaged or not a GXF.")
    return ([s for s in streams if s.get('codec_type') == 'video'],
            [s for s in streams if s.get('codec_type') == 'audio'])


def _gxf_first_frame(path: str) -> dict:
    """The first decoded frame's own flags: GXF states no field order of its
    own, so the frames say whether the clip is interlaced, and which field
    comes first."""
    import json
    out = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                          '-select_streams', 'v:0', '-read_intervals', '%+#1',
                          '-show_entries', 'frame=interlaced_frame,top_field_first', path],
                         capture_output=True, text=True, encoding='utf-8',
                         stdin=subprocess.DEVNULL)
    frames = json.loads(out.stdout or '{}').get('frames') or [{}]
    return frames[0]


def _gxf_bits(stream: dict) -> int:
    fmt = stream.get('pix_fmt') or ''
    return 10 if '10' in fmt else 12 if '12' in fmt else 8


def _gxf_key_codes(stream: dict) -> tuple:
    """(clear, solid) codes of a key track once taken to 10 bits: video range
    (64, 940) unless the file says full; full range keeps SDI's protected
    codes out (4, 1019), so a key that is clear at 4 gives no faint veil over
    the whole picture."""
    return (4, 1019) if stream.get('color_range') == 'pc' else (64, 940)


def _gxf_sound_skip(in_unit: int, per_unit: int, block: int, second) -> int:
    """How many samples of a GXF's first sound block come before its In mark.
    A K2 stores sound in blocks of `block` samples on a grid from the start
    of its timeline, each block stamped with the field its start falls on,
    rounded up; the first block is stamped with the In mark instead, though
    it starts on the grid before it (measured on a K2's file: In at field
    194, block 2 at 205 = 204.8 rounded up, so block 1 starts at 170.67 and
    22,400 samples, 0.47 s, come before the In mark; ffmpeg plays them, so
    the sound came early). `second`: block 2's field, to check the grid; a
    file that does not fit it is taken from its first sample."""
    start = in_unit * per_unit
    first = start // block * block
    if second is not None and -(-(first + block) // per_unit) != second:
        return 0
    return start - first


def _gxf_sound_trim(path: str, fill: dict, audio: dict):
    """(skip, keep): samples to drop from the front of each sound track and
    how many to keep (the picture's length), or (0, None) where the file
    says too little to tell."""
    import json
    from fractions import Fraction
    try:
        rate = int(audio.get('sample_rate') or 48000)
        tb = Fraction(audio.get('time_base') or '1/50')
        per_unit = rate * tb
        out = subprocess.run([_get_ffmpeg_path('ffprobe'), '-v', 'quiet', '-print_format', 'json',
                              '-select_streams', 'a:0', '-read_intervals', '%+#2',
                              '-show_entries', 'packet=pts,size', path],
                             capture_output=True, text=True, encoding='utf-8',
                             stdin=subprocess.DEVNULL)
        packets = json.loads(out.stdout or '{}').get('packets') or []
        keep = int(fill['duration_ts']) * per_unit if fill.get('duration_ts') else None
        if per_unit.denominator != 1 or not packets:
            return 0, int(keep) if keep is not None and keep.denominator == 1 else None
        width = {'pcm_s16le': 2, 'pcm_s16be': 2, 'pcm_s24le': 3, 'pcm_s24be': 3,
                 'pcm_s32le': 4}.get(audio.get('codec_name'), 0) * int(audio.get('channels') or 1)
        block = int(packets[0]['size']) // width if width else 0
        in_unit = int(fill.get('start_pts') or packets[0].get('pts') or 0)
        second = int(packets[1]['pts']) if len(packets) > 1 else None
        skip = _gxf_sound_skip(in_unit, int(per_unit), block, second) if block else 0
        return skip, int(keep) if keep is not None else None
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return 0, None


def extract_gxf(path: str, out_dir: str, log=print) -> dict:
    """Unpack a Grass Valley K2 GXF into `out_dir` as `<name>.mov`: ProRes
    4444 at 10 bits with the second video track as its alpha (none when the
    file has one video track), every sound track kept as it is, so every
    MacHuna route, the player and the Key window take it as any keyed clip.
    Kept as the source: frames, rate, interlace and field order. Only the
    width changes, when the file is stored squeezed (DVCPRO HD's 1440x1080
    shown 16:9): stretched to square pixels, a horizontal scale that never
    mixes the two fields. Levels as the file says (`_gxf_key_codes`); the copy
    is video range, labelled as the file (BT.709 when it says nothing). Returns {'file', 'key', 'frames', 'detail'}."""
    from fractions import Fraction
    videos, audios = _gxf_streams(path)
    if not videos:
        raise ValueError(f"{os.path.basename(path)} holds no picture.")
    fill = videos[0]
    key = videos[1] if len(videos) > 1 else None
    w, h = int(fill.get('width') or 0), int(fill.get('height') or 0)
    shape = (fill.get('sample_aspect_ratio') or '1:1').split(':')
    sar = Fraction(int(shape[0]), int(shape[1])) if len(shape) == 2 and int(shape[0]) and int(shape[1]) \
        else Fraction(1)
    out_w = int(round(w * sar / 2)) * 2 if sar != 1 else w
    rate = fill.get('r_frame_rate') or '25/1'
    num, den = (int(x) for x in rate.split('/'))
    flags = _gxf_first_frame(path)
    interlaced = bool(flags.get('interlaced_frame'))
    tff = bool(flags.get('top_field_first', 1))
    in_range = 'pc' if fill.get('color_range') == 'pc' else 'tv'
    shown = f"{out_w}x{h}" if out_w == w else f"{w}x{h} shown {out_w}x{h}"
    scale = f'scale={out_w}:{h}:in_range={in_range}:out_range=tv:flags=lanczos'
    times = f'settb={den}/{num},setpts=N'
    if key is not None:
        lo, hi = _gxf_key_codes(key)
        key_range = 'pc' if key.get('color_range') == 'pc' else 'tv'
        # The key is stretched and taken to 10 bits as a picture, in its own
        # range, BEFORE its levels are set, and merged with nothing after it:
        # a scale or depth change after the levels stopped a solid key at
        # 1020 of 1023 (ffmpeg widens 8-bit alpha by shifting), and so did
        # ffmpeg's lut filter, hence geq (both measured on a K2's files).
        graph = (f'[0:v:0]{times},{scale},format=yuva444p10le[f];'
                 f'[0:v:1]{times},scale={out_w}:{h}:in_range={key_range}:out_range={key_range}'
                 f':flags=lanczos,format=yuv444p10le,extractplanes=y,'
                 f"geq=lum='clip((lum(X\\,Y)-{lo})*1023/({hi}-{lo})\\,0\\,1023)'[k];"
                 f'[f][k]alphamerge[v]')
    else:
        graph = f'[0:v:0]{times},{scale},format=yuv444p10le[v]'
    # The copy's labels set on the frames themselves: given only to the
    # encoder, a file that states no matrix (DVCPRO HD) was converted once
    # more to match, and that conversion stopped a solid key at 1020 of 1023
    # (measured). Unstated: BT.709 for HD, BT.601 (PAL) for SD.
    known = lambda v: v if v and v not in ('unknown', 'reserved', 'unspecified') else None
    matrix = known(fill.get('color_space')) or ('bt709' if h >= 720 else 'bt470bg')
    prims = known(fill.get('color_primaries')) or ('bt709' if h >= 720 else 'bt470bg')
    trc = known(fill.get('color_transfer')) or 'bt709'
    labels = f',setparams=range=tv:colorspace={matrix}:color_primaries={prims}:color_trc={trc}'
    graph = graph[:-3] + labels + ((',setfield=tff' if tff else ',setfield=bff') if interlaced else '') + '[v]'
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, Path(path).stem + '.mov')
    cmd = [_get_ffmpeg_path('ffmpeg'), '-y', '-v', 'error', '-i', path,
           '-filter_complex', graph, '-map', '[v]']
    for i in range(len(audios)):
        cmd += ['-map', f'0:a:{i}']
    cmd += ['-c:v', 'prores_ks', '-profile:v', '4444',
            '-pix_fmt', _prores_pix_fmt(key is None),
            '-color_primaries', prims, '-color_trc', trc, '-colorspace', matrix,
            '-color_range', 'tv', '-r', f'{num}/{den}']
    if interlaced:
        cmd += ['-flags', '+ildct', '-field_order', 'tt' if tff else 'bb']
    if audios:
        # Each track from its In mark (`_gxf_sound_skip`) for exactly the
        # picture's length: a K2 file holds whole blocks of sound, so it runs
        # on past the Out mark (0.48 s on the K2's file; ffmpeg's own GXF
        # pads to a block too).
        skip, keep = _gxf_sound_trim(path, fill, audios[0])
        chain = 'asetpts=N/SR/TB'
        if keep:
            chain += f',apad=whole_len={skip + keep},atrim=start_sample={skip}:end_sample={skip + keep}'
        elif skip:
            chain += f',atrim=start_sample={skip}'
        cmd += ['-af', chain + ',asetpts=PTS-STARTPTS', '-c:a', 'pcm_s24le']
    cmd += ['-movflags', '+write_colr', out]
    _run_ffmpeg(cmd, check=True)
    frames = get_video_info(out).get('frame_count') or 0
    codec = {'h264': 'AVC-Intra', 'dvvideo': 'DVCPRO HD' if h >= 720 else 'DV',
             'mpeg2video': 'MPEG-2'}.get(fill.get('codec_name'), (fill.get('codec_name') or '').upper())
    scan = f"{'i' if interlaced else 'p'}{round(num / den, 2):g}"
    detail = f"GXF · {codec} · {shown} {scan}{' · key' if key is not None else ''}"
    log(f"  GXF: {os.path.basename(path)}: {frames} frame(s) unpacked"
        f"{', with its key' if key is not None else ''}"
        f"{f', {len(audios)} sound track(s)' if audios else ''}")
    return {'file': out, 'key': key is not None, 'frames': frames, 'detail': detail}


def solid_key_tga_folder(folder: str) -> int:
    """Ignore key on a TGA output (Swift decision 91, David: for every TGA
    output and SCZ): every frame's key made solid, the picture untouched."""
    n = 0
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith('.tga'):
            continue
        p = os.path.join(folder, name)
        with Image.open(p) as im:
            rgba = im.convert('RGBA')
        rgba.putalpha(255)
        rgba.save(p)
        n += 1
    return n


def _hula_run_batch(input_paths: list, dest_dir: str, target: str,
                    standard: str = '1080p50',
                    clip_name: str = 'WIPE', field_order: str = 'TFF',
                    clip_names: list = None, include_audio: bool = True,
                    log=print, sound_files: list = None,
                    clear_frames: str = None, no_alpha: bool = False,
                    keep_duration: bool = False, lut: dict = None):
    """Convert a list of SWS or MOV files to the specified extraction target.

    lut (decision 78): for QuickTime MOV only. A TGA target's LUT is put on its
    finished folder by the caller (`lut_tga_folder`), once, after this.

    clip_names, when given, is one Sony clip name per input path (bespoke
    names) and overrides the single shared clip_name for that item.
    sound_files, when given, is one sound file (or None) per input path, for
    QuickTime MOV output and the named TGA outputs (Sony, Acuity / Vision,
    Carbonite: a WAV beside the frames, decision 87); other TGA carries none. no_alpha (Ignore key) makes
    a QuickTime MOV with no alpha channel; TGA output is not affected.

    keep_duration (Swift decision 74.1, K-Frame TGA and Sony TGA): `standard` is
    the show's format (1080p50, 1080i50 or 1080p25) and an SWS or EIF at 25 or 50
    is fitted to it, as `_hula_convert_mov_to_tga` does for a clip: see
    `_fit_tga_folder_to_show`. Off, everything is exactly as before.
    """
    os.makedirs(dest_dir, exist_ok=True)
    ok = fail = 0
    interlaced = 'i' in standard
    for idx, path in enumerate(input_paths, start=1):
        log(f"\n[{idx}/{len(input_paths)}] {os.path.basename(path)}")
        cn = clip_names[idx - 1] if clip_names else clip_name
        sound = sound_files[idx - 1] if sound_files else None
        try:
            out = None
            ext = Path(path).suffix.lower()
            if ext == '.eif' and target == HULA_TARGET_QUICKTIME_MOV:
                _hula_convert_eif_to_mov(path, dest_dir,
                                         include_audio=include_audio,
                                         out_name=(cn or None) if clip_names else None,
                                         log=log, sound_file=sound,
                                         clear_frames=clear_frames, no_alpha=no_alpha,
                                         lut=lut)
            elif ext == '.eif':
                weave = interlaced and kframe_tga_asks_desk_format(path)
                if interlaced and not weave:
                    # A 25fps EIF already holds woven 50i: take it frame for
                    # frame instead of refusing (decision 44; Sony too).
                    log(f"  {Path(path).name} is 25fps, already interlaced - "
                        f"frames go through unchanged")
                if weave:
                    out = _hula_convert_eif_to_tga_interlaced(
                        path, dest_dir, target=target,
                        clip_name=cn, field_order=field_order, log=log)
                else:
                    out = _hula_convert_eif_to_tga(
                        path, dest_dir, target=target,
                        clip_name=cn, log=log)
                    if keep_duration and not interlaced:
                        # A 25fps EIF holds woven 50i (desk session 2026-10-07).
                        h = EIFHeader(path)
                        _fit_tga_folder_to_show(out, target, cn, h.fps, h.fps < 48.0,
                                                standard, field_order, log)
            elif ext == '.mov':
                if target == HULA_TARGET_QUICKTIME_MOV:
                    raise ValueError(
                        "MOV input is not supported for QuickTime MOV output. "
                        "Select a TGA target or use an SWS file.")
                out = _hula_convert_mov_to_tga(path, dest_dir, target, standard,
                                         clip_name=cn,
                                         field_order=field_order, log=log)
            elif target == HULA_TARGET_QUICKTIME_MOV:
                _hula_convert_mov(path, dest_dir,
                                  include_audio=include_audio,
                                  out_name=(cn or None) if clip_names else None,
                                  log=log, sound_file=sound,
                                  clear_frames=clear_frames, no_alpha=no_alpha,
                                  lut=lut)
            elif interlaced:
                src_header = HulaSWSHeader(path)
                if src_header.fps >= 48.0:
                    # Progressive source: field-weave pairs of frames into interlaced output.
                    out = _hula_convert_tga_interlaced(path, dest_dir, target=target,
                                                 clip_name=cn,
                                                 field_order=field_order, log=log)
                else:
                    # Source is already interlaced: pass frames through as-is.
                    log(f"  Source is {src_header.standard} ({src_header.fps:.4g}fps) "
                        f"— already interlaced, outputting as interlaced TGA frames. "
                        f"If re-importing into MacHuna, tick 'TGA source already interlaced'.")
                    out = _hula_convert_tga(path, dest_dir, target,
                                      clip_name=cn, log=log)
            else:
                out = _hula_convert_tga(path, dest_dir, target,
                                  clip_name=cn, log=log)
                if keep_duration:
                    h = HulaSWSHeader(path)
                    _fit_tga_folder_to_show(out, target, cn, h.fps, 'i' in h.standard,
                                            standard, field_order, log)
            if out and clear_frames:
                # Decision 54: every TGA route, padded the same way afterwards.
                add_clear_tga_frames(out, clear_frames, log=log)
            if out:
                tga_finish_names(out, target, cn)
                if include_audio:
                    write_tga_sound(out, target, cn, source=path, sound_file=sound,
                                    standard=standard, clear_frames=clear_frames, log=log)
            ok += 1
        except Exception as e:
            log(f"  ERROR: {e}")
            fail += 1
    log(f"\n{'='*40}")
    log(f"Complete: {ok} succeeded, {fail} failed.")


# ─────────────────────────────────────────────────────────────
#  Simple Tkinter GUI
# ─────────────────────────────────────────────────────────────

def _scan_folder_unified(folder: str) -> tuple:
    """Scan a folder for all supported files.

    Returns (items, input_type, has_audio_clips, has_tga_seq).
    input_type: 'from_sws' | 'mov_only' | 'to_sws_only' | 'mixed_error'
    """
    video_exts = {'.mov', '.mp4', '.avi', '.mxf', '.mkv'}
    still_exts = {'.png', '.bmp', '.jpg', '.jpeg'}

    sequences    = _find_tga_sequences(folder)
    seq_frames   = {f for _, files in sequences for f in files}

    sws_items = []
    eif_items = []
    vid_items = []
    still_items = []

    for fname in sorted(os.listdir(folder)):
        fpath = os.path.join(folder, fname)
        if not os.path.isfile(fpath):
            continue
        ext = Path(fname).suffix.lower()
        if ext == '.sws':
            try:
                h = HulaSWSHeader(fpath)
                tc = _fmt_timecode(h.frame_count, h.fps)
                display = f"{fname:<28}  {h.standard}  {h.frame_count}fr  {tc}"
            except Exception:
                display = fname
            sws_items.append({'type': 'sws', 'path': fpath, 'display': display})
        elif ext == '.eif':
            try:
                h = EIFHeader(fpath)
                display = f"{fname:<28}  EIF  {h.frame_count}fr  {h.fps:.0f}fps"
            except Exception:
                display = fname
            eif_items.append({'type': 'eif', 'path': fpath, 'display': display})
        elif ext in video_exts and fpath not in seq_frames:
            vid_items.append({'type': 'clip', 'path': fpath, 'display': fname})
        elif ext in still_exts and fpath not in seq_frames:
            still_items.append({'type': 'still', 'path': fpath, 'display': fname})

    seq_items = []
    for base, files in sequences:
        seq_items.append({
            'type': 'tga_seq', 'base': base, 'files': files,
            'display': f"{_sequence_name(base, files[0])}  ({len(files)} frames)",
        })

    has_sws    = bool(sws_items)
    has_eif    = bool(eif_items)
    has_vid    = bool(vid_items)
    has_stills = bool(still_items)
    has_seqs   = bool(seq_items)

    if has_eif and not has_vid and not has_stills and not has_seqs:
        if has_sws:
            def _sws_has_audio(path):
                # Guarded like the from_sws branch: macOS ._ companions on FAT32
                # sticks end in .SWS and are not SWS files (review, 2026-10-08).
                try:
                    return HulaSWSHeader(path).has_audio
                except Exception:
                    return False
            mixed_aud = any(os.path.exists(eaf_path_for(i['path'])) for i in eif_items) \
                or any(_sws_has_audio(i['path']) for i in sws_items)
            return eif_items + sws_items, 'mixed_eif_sws', mixed_aud, False
        eif_aud = any(os.path.exists(eaf_path_for(i['path'])) for i in eif_items)
        return eif_items, 'from_eif', eif_aud, False

    if has_sws and (has_vid or has_stills or has_seqs):
        return [], 'mixed_error', False, False

    if has_sws:
        sws_has_aud = False
        for item in sws_items:
            try:
                if HulaSWSHeader(item['path']).has_audio:
                    sws_has_aud = True
                    break
            except Exception:
                pass
        return sws_items, 'from_sws', sws_has_aud, False

    has_aud = False
    if has_vid:
        for vi in vid_items[:3]:  # probe first few to avoid scanning everything
            try:
                if get_video_info(vi['path']).get('has_audio'):
                    has_aud = True
                    break
            except Exception:
                pass

    if has_vid and not has_stills and not has_seqs:
        return vid_items, 'mov_only', has_aud, False

    items = seq_items + vid_items + still_items
    return items, 'to_sws_only', has_aud, bool(seq_items)


# ─────────────────────────────────────────────────────────────
#  Bespoke per-item output IDs
# ─────────────────────────────────────────────────────────────
#  Batch convert normally names its outputs from a single control: the Start
#  number (auto-incrementing), "Use source file number", the EIF start slot, or
#  the one shared Sony clip name. Bespoke mode instead gives every selected item
#  its own output identity, typed in by hand. Because the user is now choosing
#  the names, MacHuna has to police them before a single frame is written —
#  nothing here ever overwrites, it only blocks and explains.

# QuickTime MOV is an ordinary video file, so its frame rate is not restricted
# to the seven verified Kahuna standards. A TGA sequence declares no rate of its
# own, and tying it to the SWS list made 30fps material unconvertible: the only
# 30fps entries there are INTERLACED standards, so reaching 30 meant a field
# weave nobody wanted. Reported by David, 2026-09-17.
MOV_FRAME_RATES = ('23.976', '24', '25', '29.97', '30', '50', '59.94', '60')
DEFAULT_MOV_FPS = '25'


def parse_mov_fps(text) -> float:
    """The frame rate for a QuickTime MOV, or the default if unreadable."""
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return float(DEFAULT_MOV_FPS)
    return v if 1.0 <= v <= 240.0 else float(DEFAULT_MOV_FPS)


BESPOKE_MODE_SWS  = 'sws'    # Kahuna SWS   — integer 1-9999, writes <N>.SWS
BESPOKE_MODE_EIF  = 'eif'    # K-Frame EIF  — integer 1-9999, writes <NNNN>.eif
BESPOKE_MODE_SONY = 'sony'   # Sony TGA     — 4-char clip name, writes <NAME>/
BESPOKE_MODE_ROSS = 'ross'   # Ross TGA     — clip name up to 32, writes <Name>/
BESPOKE_MODE_SONY_LONG = 'sonylong'   # XVS / MLS TGA — clip name up to 32, writes <Name>/
BESPOKE_MODE_SCZ = 'scz'              # Sony SCZ, one per clip — writes <Name>.scz
BESPOKE_MODE_SCZ_BUNDLE = 'sczbundle' # Sony SCZ, one for the batch — names inside one archive
_LONG_NAME_MODES = ('sonylong', 'scz', 'sczbundle')
BESPOKE_MODE_MOV  = 'mov'    # QuickTime MOV — free filename, writes <name>.mov;
                             # blank is allowed and means "use the source name"


_WINDOWS_RESERVED = ({'CON', 'PRN', 'AUX', 'NUL'}
                     | {f'COM{i}' for i in range(1, 10)} | {f'LPT{i}' for i in range(1, 10)})


def normalise_bespoke_value(raw, mode: str):
    """Canonical form of one bespoke ID, or None if it is not valid.

    Numbers come back as ints (1-9999), Sony clip names as 4-char uppercase.
    """
    v = (raw or '').strip()
    if mode == BESPOKE_MODE_MOV:
        # A MOV is a file for an edit suite, so it gets a real filename rather
        # than a slot number. Blank is VALID and means "name it after the
        # source", which is what every other extraction output already does -
        # the field is an override, not a chore.
        if not v:
            return ''
        if len(v) > 64:
            return None
        if any(c in v for c in '/\\:*?"<>|'):
            return None
        if v.startswith('.') or v.lower().endswith('.mov') and len(v) == 4:
            return None
        if v.lower().endswith('.mov'):
            v = v[:-4]
        # Names Windows cannot hold: desks are Windows machines, and so is
        # the PC version. A device name is reserved with any extension, and
        # Windows silently drops a trailing space or dot.
        if v.endswith((' ', '.')) or v.split('.')[0].upper() in _WINDOWS_RESERVED:
            return None
        return v or None
    if mode in (BESPOKE_MODE_SONY, BESPOKE_MODE_ROSS) or mode in _LONG_NAME_MODES:
        try:
            return (sony_clip_name if mode == BESPOKE_MODE_SONY else ross_clip_name
                    if mode == BESPOKE_MODE_ROSS else sony_long_clip_name)(v)
        except ValueError:
            return None
    if not v.isdigit():
        return None
    n = int(v)
    if not 1 <= n <= 9999:
        return None
    return n


def bespoke_output_name(value, mode: str) -> str:
    """The file or folder a bespoke value will produce in the destination."""
    if mode == BESPOKE_MODE_SWS:
        return f"{value}.SWS"
    if mode == BESPOKE_MODE_EIF:
        return f"{value:04d}.eif"
    if mode == BESPOKE_MODE_MOV:
        return f"{value}.mov"
    if mode == BESPOKE_MODE_SCZ:
        return f"{value}.scz"
    if mode == BESPOKE_MODE_SCZ_BUNDLE:
        return ''          # inside one archive: the archive's own name is checked apart
    return str(value)


# Per-row problem codes, used to mark the offending fields in the panel.
BESPOKE_ISSUE_INVALID   = 'invalid'      # blank, malformed or out of range
BESPOKE_ISSUE_DUPLICATE = 'duplicate'    # another item in the batch has it
BESPOKE_ISSUE_EXISTS    = 'exists'       # the destination already has it

# Character width reserved for a row's hint/issue text, so a mark can never be
# clipped by the fixed-width panel. Keep >= the longest string in
# _BESPOKE_ISSUE_TEXT ("duplicate number", 16).
_BESPOKE_HINT_WIDTH = 22   # fits the longest mark, "already in destination"


def _analyse_bespoke_ids(entries: list, mode: str, dest_dir: str, replaceable=()) -> tuple:
    """Shared worker: returns (per-row issue codes, grouped problem messages).

    Codes are index-aligned with `entries`, None where the row is fine, so the
    GUI can mark exactly the fields that need attention. Messages group by
    value, which reads better in a dialog than one line per row.
    """
    is_sony  = mode in (BESPOKE_MODE_SONY, BESPOKE_MODE_ROSS, BESPOKE_MODE_SONY_LONG)   # a named clip folder
    named    = is_sony or mode in _LONG_NAME_MODES
    codes    = [None] * len(entries)
    problems = []

    # 1. Blank or out-of-range values.
    invalid  = []
    values   = {}         # index -> normalised value
    for i, (label, raw) in enumerate(entries):
        value = normalise_bespoke_value(raw, mode)
        if value is None:
            codes[i] = BESPOKE_ISSUE_INVALID
            invalid.append(label)
        elif value != '':
            values[i] = value
        # A blank MOV row is deliberate: it takes the source name. It is left
        # out of `values` so it cannot duplicate or collide with anything.
    if invalid:
        what = ("a 4-character clip name (letters and digits only)" if mode == BESPOKE_MODE_SONY
                else f"a clip name of up to {ROSS_NAME_MAX} letters, digits, spaces, dashes or "
                     f"underscores, not starting with an underscore" if mode == BESPOKE_MODE_ROSS
                else f"a clip name of up to {SONY_LONG_NAME_MAX} letters, digits, spaces, dashes or "
                     f"underscores, not ending in a digit" if mode in _LONG_NAME_MODES
                else "a filename without / \\ : * ? \" < > |, up to 64 characters"
                if mode == BESPOKE_MODE_MOV
                else "a number from 1 to 9999")
        problems.append(
            f"These items still need {what}:\n    "
            + '\n    '.join(invalid))

    # 2. Duplicates within the batch. Two items sharing an ID would mean the
    #    second silently overwriting the first, which is the whole thing this
    #    mode exists to prevent.
    by_value = {}
    first = {}   # Ross keeps case, but GOAL and Goal are one folder on a Mac or PC disk
    for i, value in values.items():
        key = value.casefold() if mode == BESPOKE_MODE_ROSS or mode in _LONG_NAME_MODES else value
        by_value.setdefault(first.setdefault(key, value), []).append(i)
    for value, idxs in by_value.items():
        if len(idxs) > 1:
            noun = ("Clip name" if named
                    else "Name" if mode == BESPOKE_MODE_MOV else "Number")
            for i in idxs:
                codes[i] = BESPOKE_ISSUE_DUPLICATE
            problems.append(
                f"{noun} {value} is used by more than one item:\n    "
                + '\n    '.join(entries[i][0] for i in idxs))

    # 3. Collisions with what is already in the destination folder.
    if dest_dir and os.path.isdir(dest_dir):
        for value, idxs in by_value.items():
            name = bespoke_output_name(value, mode)
            path = os.path.join(dest_dir, name)
            if not name or not os.path.exists(path):
                continue
            if name in replaceable:
                # Decision 68: the file this row made, this session, untouched
                # (the app names exactly those); converting again replaces it.
                continue
            if mode == BESPOKE_MODE_SWS and os.path.isdir(path):
                # A split (>4GB) SWS is a folder called <N>.SWS, not a file.
                kind = f"the split-file folder {name}"
            elif is_sony:
                kind = f"a folder called {name}"
            else:
                kind = name
            for i in idxs:
                # A duplicate that also collides is still first a duplicate:
                # fixing the clash is the same edit either way.
                if codes[i] is None:
                    codes[i] = BESPOKE_ISSUE_EXISTS
            problems.append(
                f"The destination folder already contains {kind} — "
                f"used by:\n    " + '\n    '.join(entries[i][0] for i in idxs)
                + "\n    Change the value; MacHuna will not overwrite it.")

    return codes, problems


def bespoke_row_issues(entries: list, mode: str, dest_dir: str, replaceable=()) -> list:
    """Per-row problem code (or None), index-aligned with `entries`."""
    return _analyse_bespoke_ids(entries, mode, dest_dir, replaceable)[0]


def validate_bespoke_ids(entries: list, mode: str, dest_dir: str, replaceable=()) -> list:
    """Check a batch of bespoke IDs before conversion starts.

    entries   list of (label, raw_value) in selection order
    mode      BESPOKE_MODE_SWS | BESPOKE_MODE_EIF | BESPOKE_MODE_SONY
    dest_dir  destination folder, checked for existing outputs

    Returns a list of problem descriptions. Empty means the batch is safe to
    run. Three checks, all blocking: every item needs a valid value, values
    must be unique within the batch, and none may collide with something
    already in the destination. There is deliberately no overwrite path,
    with one narrow exception (decision 68): `replaceable` names the files a
    row made itself this session and that are untouched since, which the app
    alone can know; converting that row again replaces its own file.
    """
    return _analyse_bespoke_ids(entries, mode, dest_dir, replaceable)[1]


# Input types that can be combined when items are added to an existing
# selection. Encoding to SWS and extracting from SWS are different jobs with
# different output options, so a batch has to stay inside one family.
_INPUT_FAMILY = {
    'to_sws_only':   'encode',
    'mov_only':      'encode',
    'from_sws':      'extract',
    'from_eif':      'extract',
    'mixed_eif_sws': 'extract',
}


def merge_input_types(current, incoming):
    """Input type for a selection after `incoming` items are added to it.

    Returns None when the two cannot live in one batch, which is what the
    "Add to List" button checks before appending anything.
    """
    if current is None:
        return incoming
    if current not in _INPUT_FAMILY or incoming not in _INPUT_FAMILY:
        return None
    if _INPUT_FAMILY[current] != _INPUT_FAMILY[incoming]:
        return None
    if _INPUT_FAMILY[current] == 'encode':
        # mov_only is just the narrower case of to_sws_only; mixing in a TGA
        # sequence or a still widens it back out.
        return 'mov_only' if current == incoming == 'mov_only' else 'to_sws_only'
    if current == incoming:
        return current
    return 'mixed_eif_sws'


def _write_batch_log(results: list, dest_dir: str, standard: str, log_fn,
                     notes: Optional[list] = None):
    """Add this batch to MacHuna_Log_DD-MM-YYYY.txt in dest_dir (one file a
    day, a section a batch, oldest first).

    `notes` carries anything the user was told on screen that is not per-item -
    chiefly the hardware-status warnings. They belong in the file too: the
    on-screen log is transient, and a note saying an output has never been
    tested on a desk is exactly what someone needs months later.
    """
    date_str = datetime.now().strftime('%d-%m-%Y')
    log_filename = f"MacHuna_Log_{date_str}.txt"
    log_path = os.path.join(dest_dir, log_filename)
    try:
        max_len = max(len(name) for _, name, _ in results)
        # APPENDED (agreed 2026-11-21, promised to a PC user): each batch of
        # the day is added below the last, so an earlier batch's errors are
        # never lost to a later Convert. Each has its heading and time.
        earlier = os.path.isfile(log_path) and os.path.getsize(log_path) > 0
        with open(log_path, 'a', encoding='utf-8') as f:
            if earlier:
                f.write("\n\n")
            f.write("MacHuna Conversion Log\n")
            f.write(f"{'=' * 40}\n")
            f.write(f"Date: {datetime.now().strftime('%d %b %Y')}\n")
            f.write(f"Time: {datetime.now().strftime('%H:%M:%S')}\n")
            f.write(f"Standard: {standard}\n")
            f.write(f"{'=' * 40}\n\n")
            for note in (notes or []):
                f.write(f"NOTE: {note}\n\n")
            for fnum, name, status in results:
                fnum_str = fnum if isinstance(fnum, str) else f"{fnum:4d}"
                f.write(f"{fnum_str}  {name:<{max_len}}  [{status}]\n")
        log_fn(f"Conversion log saved: {log_filename}")
    except Exception as e:
        log_fn(f"  Could not write log file: {e}")


# ─────────────────────────────────────────────────────────────
#  Update check and contact
#
#  The manifest is a small public JSON file. MacHuna only ever reads it: it
#  sends nothing about the user or their files, and there is no telemetry.
#  Everything here fails silently by design, because MacHuna runs in OB trucks
#  and air-gapped galleries where a hang or a nag would be unacceptable.
# ─────────────────────────────────────────────────────────────

UPDATE_MANIFEST_URL = "https://dnsvision.tv/machuna/version.json"
UPDATE_TIMEOUT_S    = 5
CONTACT_EMAIL       = "machuna@dnsvision.tv"


def parse_version(text) -> Optional[tuple]:
    """Parse "1.6.21" into a comparable tuple, or None if it is not that shape.

    Deliberately strict: anything with a suffix, a letter or an empty part is
    rejected rather than guessed at, and a rejected version is treated as "no
    update" by the caller. Padded to four parts so "1.7" and "1.7.0" compare equal.
    """
    if not isinstance(text, str):
        return None
    parts = text.strip().split('.')
    if not 1 <= len(parts) <= 4:
        return None
    out = []
    for part in parts:
        if not part.isdigit():
            return None
        out.append(int(part))
    return tuple(out + [0] * (4 - len(out)))


def is_update_available(remote_version, local_version=None) -> bool:
    """True only if remote parses, local parses, and remote is strictly newer.

    Strictly greater matters: a rolled-back or mistyped manifest must never
    prompt someone to "update" to what they already have, or downgrade.
    """
    remote = parse_version(remote_version)
    local  = parse_version(VERSION if local_version is None else local_version)
    if remote is None or local is None:
        return False
    return remote > local


def parse_update_manifest(raw) -> Optional[dict]:
    """Validate the manifest. Returns None for anything malformed."""
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if parse_version(data.get('version')) is None:
        return None
    # The download URL is handed to `open`, so it must be a plain https address.
    # Without this check a compromised or mistyped manifest could open anything.
    download = data.get('download')
    if not isinstance(download, str) or not download.startswith('https://'):
        return None
    summary = data.get('summary')
    return {
        'version':  data['version'].strip(),
        'download': download,
        'summary':  summary.strip() if isinstance(summary, str) else '',
        'released': data.get('released') if isinstance(data.get('released'), str) else '',
    }


def _curl_command(platform: str = None) -> str:
    """The system's own curl. On a Mac it is always /usr/bin/curl (see
    fetch_update_manifest for why it must be the system's). Windows 10 and 11
    ship curl.exe, which uses Windows' own certificate store."""
    platform = platform or sys.platform
    if platform == 'darwin':
        return '/usr/bin/curl'
    import shutil as _shutil
    return _shutil.which('curl') or 'curl'


def _update_check_enabled(platform: str = None) -> bool:
    """UPDATE_MANIFEST_URL describes the MAC app, so only a Mac checks it. A PC
    fork gives itself its own manifest and turns this on (2026-10-10)."""
    return (platform or sys.platform) == 'darwin'


def fetch_update_manifest(url: str = UPDATE_MANIFEST_URL,
                          timeout: int = UPDATE_TIMEOUT_S) -> Optional[dict]:
    """Fetch and validate the manifest. Returns None on any failure at all.

    Uses /usr/bin/curl rather than Python's own HTTPS. The bundled app ships
    Homebrew's libssl, whose compiled-in OPENSSLDIR is /opt/homebrew/etc/openssl@3.
    That path exists on the build machine and on no one else's Mac, so Python's
    certificate verification would fail everywhere except here -- silently, which
    would mean nobody ever saw an update notice. curl uses the macOS system trust
    store, so it works on any Mac. Never "fix" this by disabling verification:
    this manifest tells people where to download software from.
    """
    if not _update_check_enabled():
        return None
    try:
        result = subprocess.run(
            [_curl_command(), '--silent', '--fail', '--location',
             '--max-time', str(timeout), url],
            capture_output=True, timeout=timeout + 3, stdin=subprocess.DEVNULL
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return parse_update_manifest(result.stdout.decode('utf-8', 'replace'))


def _open_with_system(target: str):
    """Open a folder, file, web address or mailto: the way the system does.
    The Mac's `open` on a Mac (unchanged); Windows' own handler on a PC; the
    desktop's on Linux. One place, so a PC fork has nothing to hunt for."""
    if sys.platform == 'darwin':
        subprocess.run(['open', target], stdin=subprocess.DEVNULL)
    elif sys.platform.startswith('win'):
        os.startfile(target)
    else:
        subprocess.run(['xdg-open', target], stdin=subprocess.DEVNULL)


def _reveal_in_file_browser(path: str):
    """Show a file selected in its folder: the Finder on a Mac, File Explorer
    on Windows; on Linux, its folder."""
    if sys.platform == 'darwin':
        subprocess.run(['open', '-R', path], stdin=subprocess.DEVNULL)
    elif sys.platform.startswith('win'):
        subprocess.run(['explorer', f'/select,{path}'], stdin=subprocess.DEVNULL)
    else:
        subprocess.run(['xdg-open', os.path.dirname(path) or '.'], stdin=subprocess.DEVNULL)


def _file_browser_name(platform: str = None) -> str:
    """What the system's file browser is called, for button labels."""
    platform = platform or sys.platform
    if platform == 'darwin':
        return 'Finder'
    return 'File Explorer' if platform.startswith('win') else 'Files'


def _mac_model() -> str:
    """The machine's model for a support email: the Mac's own identifier on a
    Mac, the platform description elsewhere."""
    if sys.platform != 'darwin':
        return platform.platform() or 'unknown'
    try:
        out = subprocess.run(['sysctl', '-n', 'hw.model'],
                             capture_output=True, timeout=3, stdin=subprocess.DEVNULL)
        return out.stdout.decode().strip() or 'unknown'
    except Exception:
        return 'unknown'


def build_contact_body(kind: str, context: Optional[dict] = None) -> str:
    """The pre-filled email body.

    The point of this is that a report arrives with the version, the OS and the
    settings already in it, instead of costing three emails to establish them.
    Everything here is about the machine and the conversion settings; nothing
    identifies the user, and they see it and can edit it before sending.
    """
    context = context or {}
    if kind == 'problem':
        lines = ["What I was doing:", "", "What happened:", "", "What I expected:", ""]
    else:
        lines = ["What I would like MacHuna to do:", "",
                 "Why it would help:", ""]
    lines += ["--- please leave the details below ---",
              f"MacHuna      {VERSION}",
              f"macOS        {platform.mac_ver()[0] or 'unknown'}",
              f"Mac          {_mac_model()}"]
    for label, key in (('Standard', 'standard'), ('Output', 'output'),
                       ('Source', 'source'), ('Log', 'log')):
        value = context.get(key)
        if value:
            lines.append(f"{label:<12} {value}")
    return "\n".join(lines)


def build_mailto(kind: str, context: Optional[dict] = None) -> str:
    subject = (f"MacHuna {VERSION} - problem report" if kind == 'problem'
               else f"MacHuna {VERSION} - feature request")
    query = urllib.parse.urlencode(
        {'subject': subject, 'body': build_contact_body(kind, context)},
        quote_via=urllib.parse.quote)
    return f"mailto:{CONTACT_EMAIL}?{query}"


WINDOW_DEFAULT_W, WINDOW_DEFAULT_H = 1120, 740
WINDOW_MIN_W,     WINDOW_MIN_H     = 820, 620


def usable_geometry(saved, min_w: int = 1000, min_h: int = 700) -> str:
    """Honour a saved window size, but not one too small to use.

    Every user before the item list existed has a geometry saved from when the
    window was 460 pixels tall, and the settings file outlives an update - so
    without this they would all open too small to see the log, and would each
    have to resize once and wonder why. A window the user has deliberately made
    *larger* is left alone; only an unusably small one is grown, and its
    position is preserved either way.
    """
    if not isinstance(saved, str) or not saved.strip():
        return f"{WINDOW_DEFAULT_W}x{WINDOW_DEFAULT_H}"
    found = re.match(r'^(\d+)x(\d+)((?:[+-]\d+){2})?$', saved.strip())
    if not found:
        return f"{WINDOW_DEFAULT_W}x{WINDOW_DEFAULT_H}"
    w, h = int(found.group(1)), int(found.group(2))
    return f"{max(w, min_w)}x{max(h, min_h)}{found.group(3) or ''}"


def launch_gui():
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, scrolledtext
    except ImportError:
        print("tkinter not available. Use command-line mode.")
        return

    import json

    SETTINGS_FILE = os.path.join(os.path.expanduser('~'), '.kwatch_settings.json')

    def load_settings():
        try:
            with open(SETTINGS_FILE, encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

    def save_settings():
        try:
            with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
                json.dump({
                    'dest':             dest_var.get(),
                    'standard':         std_var.get(),
                    'split':            split_var.get(),
                    'ignore_alpha':     ignore_alpha_var.get(),
                    'include_audio':    include_audio_var.get(),
                    'auto_play':        auto_play_var.get(),
                    'loop_play':        loop_play_var.get(),
                    'source_interlaced': source_interlaced_var.get(),
                    'sequential':       seq_var.get(),
                    'clip_name':        clip_name_var.get(),
                    'field_order':      field_order_var.get(),
                    'output_format':    output_var.get(),
                    'mov_fps':          mov_fps_var.get(),
                    'window_geometry':  root.geometry(),
                }, f)
        except Exception:
            pass

    try:
        root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    except Exception:
        root = tk.Tk()
    root.title(f"MacHuna v{VERSION}")
    root.resizable(True, True)
    root.minsize(WINDOW_MIN_W, WINDOW_MIN_H)
    # Restore saved window geometry, or use a sensible default
    _saved_geo = usable_geometry(load_settings().get('window_geometry'))
    root.geometry(_saved_geo)

    # ── Style ──
    style = ttk.Style()
    style.theme_use('aqua' if sys.platform == 'darwin' else 'clam')

    pad = dict(padx=8, pady=4)

    # ── Update notice strip ──
    # A strip inside the main window rather than a floating panel: a panel can
    # open behind the window, steal focus while a clip name is being typed, or
    # be missed entirely. This cannot do any of those, and it waits quietly.
    update_bar = ttk.Frame(root)
    update_sep = ttk.Separator(root, orient='horizontal')
    update_head = ttk.Label(update_bar, text='', font=('Helvetica', 13, 'bold'))
    update_head.pack(side='left', padx=(10, 6), pady=(8, 0))
    update_note = ttk.Label(update_bar, text='', font=('Helvetica', 11),
                            foreground='#666666', wraplength=520, justify='left')
    update_note.pack(side='left', padx=(0, 10), pady=(8, 0))
    update_state = {'info': None, 'dismissed': False, 'closing': False, 'auto_done': False}

    # ── Destination folder row ──
    frm2 = ttk.LabelFrame(root, text="Destination Folder")
    frm2.pack(fill='x', **pad)
    dest_var = tk.StringVar()
    ttk.Entry(frm2, textvariable=dest_var, width=60).pack(side='left', fill='x', expand=True, **pad)
    ttk.Button(frm2, text="Browse…",
               command=lambda: dest_var.set(filedialog.askdirectory())).pack(side='left', **pad)
    def _open_dest_folder():
        d = dest_var.get().strip()
        if d and os.path.isdir(d):
            _open_with_system(d)
        elif d:
            messagebox.showwarning("Destination Folder", f"Folder not found:\n{d}")
        else:
            messagebox.showwarning("Destination Folder", "No Destination Folder set.")
    ttk.Button(frm2, text=f"Open in {_file_browser_name()}",
               command=_open_dest_folder).pack(side='left', **pad)

    # ── Output format constants ──
    OUTPUT_KAHUNA_SWS  = "Kahuna SWS"
    OUTPUT_QUICKTIME_MOV = "QuickTime MOV"
    OUTPUT_KFRAME_TGA = "K-Frame TGA"
    OUTPUT_KFRAME_EIF = "K-Frame EIF"
    OUTPUT_SONY_TGA    = "Sony TGA"
    OUTPUT_TGA_SEQ     = "TGA Sequence"

    # ── State ──
    _selected_items  = []
    _input_type      = [None]   # 'to_sws_only' | 'mov_only' | 'from_sws'
    _has_audio_clips = [False]
    _has_tga_seq     = [False]
    # Bespoke per-item output IDs. _bespoke_store keeps typed-in values across
    # rebuilds so changing the selection (or toggling the mode off and on again)
    # does not lose work already done; numbers and Sony names are kept apart
    # because they are not interchangeable.
    _selected_folders = []      # folder names feeding the current selection
    _bespoke_store   = {'num': {}, 'name': {}, 'movname': {}}
    _bespoke_rows    = []       # [(item, StringVar, hint Label)] in selection order
    _bespoke_mode_of_rows = [None]
    _row_status_store     = {}   # item key -> 'done' | ('error', reason)
    _bespoke_sig     = [None]

    # ── All tk variables (defined before load_settings) ──
    std_var               = tk.StringVar(value='1080i50')
    mov_fps_var           = tk.StringVar(value=DEFAULT_MOV_FPS)
    split_var             = tk.BooleanVar(value=True)
    ignore_alpha_var      = tk.BooleanVar(value=False)
    include_audio_var     = tk.BooleanVar(value=True)
    auto_play_var         = tk.BooleanVar(value=False)
    loop_play_var         = tk.BooleanVar(value=False)
    source_interlaced_var = tk.BooleanVar(value=False)
    seq_var               = tk.BooleanVar(value=False)
    clip_name_var         = tk.StringVar(value='WIPE')
    field_order_var       = tk.StringVar(value='TFF')
    output_var            = tk.StringVar()

    # ── Load saved settings ──
    s = load_settings()
    if s.get('dest'):             dest_var.set(s['dest'])
    if s.get('standard'):         std_var.set(s['standard'])
    if 'split'             in s:  split_var.set(s['split'])
    if 'ignore_alpha'      in s:  ignore_alpha_var.set(s['ignore_alpha'])
    if 'include_audio'     in s:  include_audio_var.set(s['include_audio'])
    if 'auto_play'         in s:  auto_play_var.set(s['auto_play'])
    if 'loop_play'         in s:  loop_play_var.set(s['loop_play'])
    if 'source_interlaced' in s:  source_interlaced_var.set(s['source_interlaced'])
    if 'sequential'        in s:  seq_var.set(s['sequential'])
    if 'clip_name'         in s:  clip_name_var.set(s['clip_name'])
    if 'field_order'       in s:  field_order_var.set(s['field_order'])
    # Saved since forever and never read back, so nobody's last output was
    # ever actually remembered. Restoring it is safe because
    # _update_output_options drops anything the new input cannot produce.
    if 'output_format'     in s:  output_var.set(s['output_format'])
    if 'mov_fps'           in s:  mov_fps_var.set(s['mov_fps'])
    # hula_clip / hula_field_order: backwards-compat with pre-v1.5.33 settings
    if 'hula_clip'         in s and 'clip_name' not in s:
        clip_name_var.set(s['hula_clip'])
    if 'hula_field_order'  in s and 'field_order' not in s:
        field_order_var.set(s['hula_field_order'])

    # ── Convert section ──
    frm_convert = ttk.LabelFrame(root, text="Convert")
    # Takes the window's spare height so the item list inside it can grow. The
    # log below keeps its five lines (fill='x'), so resizing the window makes
    # the list taller rather than the log.
    frm_convert.pack(fill='both', expand=True, **pad)

    # Top row: Open Files + summary + Output dropdown
    frm_row_open = tk.Frame(frm_convert)
    frm_row_open.pack(fill='x', anchor='w')
    open_btn = ttk.Button(frm_row_open, text="Open Files…")
    open_btn.pack(side='left', **pad)
    summary_var = tk.StringVar(value="No files selected.")
    ttk.Label(frm_row_open, textvariable=summary_var,
              foreground='#555555').pack(side='left', padx=(0, 12))
    ttk.Label(frm_row_open, text="Output:").pack(side='left')
    output_cb = ttk.Combobox(frm_row_open, textvariable=output_var,
                              width=22, state='disabled')
    output_cb.pack(side='left', padx=(4, 0))

    # Adaptive option rows (pack/forget in _update_adaptive_controls)
    frm_row_std = tk.Frame(frm_convert)
    std_cb = ttk.Combobox(frm_row_std, textvariable=std_var, width=12,
                           values=list(VIDEO_STANDARDS.keys()), state='readonly')
    ttk.Label(frm_row_std, text="Standard:").pack(side='left', padx=(8, 4), pady=4)
    std_cb.pack(side='left', pady=4)

    frm_row_movfps = tk.Frame(frm_convert)
    movfps_cb = ttk.Combobox(frm_row_movfps, textvariable=mov_fps_var, width=12,
                             values=list(MOV_FRAME_RATES), state='readonly')
    ttk.Label(frm_row_movfps, text="Frame rate:").pack(side='left', padx=(8, 4), pady=4)
    movfps_cb.pack(side='left', pady=4)
    ttk.Label(frm_row_movfps, foreground='#888888',
              text="the rate the sequence was made at").pack(side='left', padx=(8, 0))

    frm_row_flags = tk.Frame(frm_convert)
    ttk.Checkbutton(frm_row_flags, text="Split >4GB (FAT32)", variable=split_var).pack(side='left', **pad)
    ttk.Checkbutton(frm_row_flags, text="Ignore alpha/key",   variable=ignore_alpha_var).pack(side='left', **pad)
    ttk.Checkbutton(frm_row_flags, text="Auto play",          variable=auto_play_var).pack(side='left', **pad)
    chk_loop = ttk.Checkbutton(frm_row_flags, text="Loop play", variable=loop_play_var)
    chk_loop.pack(side='left', **pad)

    frm_row_tga_opts = tk.Frame(frm_convert)
    chk_tga_int = ttk.Checkbutton(frm_row_tga_opts, text="TGA source interlaced",
                                   variable=source_interlaced_var)
    chk_audio_tosws = ttk.Checkbutton(frm_row_tga_opts, text="Include audio",
                                       variable=include_audio_var)

    frm_row_hula_tga = tk.Frame(frm_convert)
    frm_clip_inner = tk.Frame(frm_row_hula_tga)
    ttk.Label(frm_clip_inner, text="Clip name (4 chars):").pack(side='left')
    vcmd = root.register(lambda P: len(P) <= 4 and (P == '' or P.isalnum()))
    ttk.Entry(frm_clip_inner, textvariable=clip_name_var, width=5,
              validate='key', validatecommand=(vcmd, '%P')).pack(side='left', padx=(4, 4))
    ttk.Label(frm_clip_inner,
              text="(all clips share this name, so they merge on import; "
                   "for a batch, use bespoke names)",
              foreground='#888888').pack(side='left')
    frm_field_inner = tk.Frame(frm_row_hula_tga)
    ttk.Label(frm_field_inner, text="Field order:").pack(side='left', padx=(0, 4))
    for _fo in ('TFF', 'BFF'):
        tk.Radiobutton(frm_field_inner, text=_fo,
                       variable=field_order_var, value=_fo).pack(side='left')

    frm_row_hula_mov = tk.Frame(frm_convert)
    ttk.Checkbutton(frm_row_hula_mov, text="Include audio",
                    variable=include_audio_var).pack(side='left', **pad)

    # The item list. Always shown once something is selected: it is the only
    # place that says what each file is about to be called, which used to be
    # invisible until after the conversion had happened.
    _LIST_ROWS = 8      # visible rows before it scrolls
    _ROW_PX    = 26     # one row's height, measured from the packed widgets
    frm_row_bespoke = tk.Frame(frm_convert)
    # The checkbox sits directly over the column it controls rather than out on
    # the left margin, so it is obvious what it numbers. Measured from the font
    # rather than guessed: the name column is 46 monospace characters wide plus
    # its own padding, and the list canvas is inset by 8.
    import tkinter.font as _tkfont
    _NAME_COL_PX = _tkfont.Font(family='Menlo', size=10).measure('0' * 46) + 12 + 8

    chk_bespoke = ttk.Checkbutton(frm_row_bespoke, text="Number sequentially",
                                   variable=seq_var)
    chk_bespoke.pack(side='top', anchor='w', padx=(_NAME_COL_PX, 0), pady=(14, 0))
    lbl_bespoke_hint = ttk.Label(frm_row_bespoke, text="", foreground='#888888')
    lbl_bespoke_hint.pack(side='top', anchor='w', padx=(_NAME_COL_PX, 0), pady=(0, 5))

    frm_row_bespoke_list = tk.Frame(frm_convert)
    bespoke_canvas = tk.Canvas(frm_row_bespoke_list, height=_LIST_ROWS * _ROW_PX,
                                highlightthickness=0, borderwidth=0)
    bespoke_sb = ttk.Scrollbar(frm_row_bespoke_list, orient='vertical',
                                command=bespoke_canvas.yview)
    bespoke_inner = tk.Frame(bespoke_canvas)
    bespoke_canvas.create_window((0, 0), window=bespoke_inner, anchor='nw')
    bespoke_canvas.configure(yscrollcommand=bespoke_sb.set)
    bespoke_inner.bind('<Configure>', lambda e: bespoke_canvas.configure(
        scrollregion=bespoke_canvas.bbox('all')))
    # Canvas is sized to its content width in _bespoke_rebuild rather than
    # stretched, so the scrollbar sits immediately beside the list instead of
    # way out at the right-hand edge of the window. It grows *vertically* with
    # the window: the surrounding frame expands, and fill='y' makes the canvas
    # take that height. It must NOT expand itself - pack centres a widget in
    # any extra space it is given unless told to fill it, which is what pushed
    # the scrollbar out to the window edge in v1.8.0.
    bespoke_canvas.pack(side='left', fill='y', padx=(8, 0), pady=(0, 4))
    bespoke_sb.pack(side='left', fill='y', padx=(2, 0), pady=(0, 4))
    bespoke_canvas.bind('<Enter>', lambda e: bespoke_canvas.bind_all(
        '<MouseWheel>', lambda ev: bespoke_canvas.yview_scroll(-ev.delta, 'units')))
    bespoke_canvas.bind('<Leave>', lambda e: bespoke_canvas.unbind_all('<MouseWheel>'))

    # Below the list and outside the scrolling area, so it stays put however
    # long the list gets, sitting under the row-removal column.
    frm_row_bespoke_foot = tk.Frame(frm_convert)
    clear_btn = ttk.Button(frm_row_bespoke_foot, text="Clear All", state='disabled')
    clear_btn.pack(side='left', pady=(8, 2))
    # Blank is a valid keystroke state (fields start empty on purpose); the
    # real check is validate_bespoke_ids() at convert time.
    vcmd_num = root.register(lambda P: P == '' or (P.isdigit() and len(P) <= 4))
    # Block only what cannot be in a filename; everything else is the
    # user's business. Full validation happens in normalise_bespoke_value.
    vcmd_mov = root.register(
        lambda P: len(P) <= 64 and not any(c in P for c in '/\\:*?"<>|'))

    # Action row
    batch_cancel_event = threading.Event()
    cancel_btn  = ttk.Button(frm_row_open, text="✕  Cancel", state='disabled')
    convert_btn = ttk.Button(frm_row_open, text="Convert",   state='disabled')
    convert_btn.pack(side='left', **pad)
    cancel_btn.pack(side='left', **pad)

    frm_row_actions = tk.Frame(frm_convert)
    frm_row_actions.pack(fill='x', anchor='w')
    ttk.Button(frm_row_actions, text="Video Player",
               command=lambda: SWSPlayer(root, initial_dir=dest_var.get())
               ).pack(side='right', **pad)

    def _bespoke_key(item):
        """Stable identity for one selected item, across list rebuilds."""
        return item.get('path') or f"tga_seq:{item.get('base', '')}"

    def _bespoke_mode():
        """Which bespoke flavour the current output wants, or None."""
        return {OUTPUT_KAHUNA_SWS:    BESPOKE_MODE_SWS,
                OUTPUT_KFRAME_EIF:   BESPOKE_MODE_EIF,
                OUTPUT_SONY_TGA:     BESPOKE_MODE_SONY,
                OUTPUT_QUICKTIME_MOV: BESPOKE_MODE_MOV}.get(output_var.get())

    def _bespoke_bucket(mode):
        # MOV names are free text and Sony names are 4 characters, so they
        # cannot share a bucket without one corrupting the other.
        if mode == BESPOKE_MODE_MOV:
            return _bespoke_store['movname']
        return _bespoke_store['name' if mode == BESPOKE_MODE_SONY else 'num']

    def _bespoke_harvest():
        """Copy what is on screen back into the store before rows are rebuilt."""
        mode = _bespoke_mode_of_rows[0]
        if mode is None:
            return
        bucket = _bespoke_bucket(mode)
        for item, var, _hint in _bespoke_rows:
            bucket[_bespoke_key(item)] = var.get()

    def _row_status(hint):
        return getattr(hint, 'status', None)

    def _pending_rows():
        """Rows still to convert. A converted row's file already exists, so it
        never renumbers and never runs again."""
        return [r for r in _bespoke_rows if _row_status(r[2]) is None]

    def _preview_name(mode, value):
        """What this row will be called, or '' if it cannot be worked out yet."""
        value = (value or '').strip()
        if not value:
            return ''
        try:
            return '\u2192 ' + bespoke_output_name(
                normalise_bespoke_value(value, mode), mode)
        except Exception:
            return ''

    def _refresh_rows(*_a):
        """Own every row's right-hand column.

        One column, three jobs: what the file will be called, what is wrong
        with it, or that it is done. A row can only ever be one of those, so
        they share the space rather than each needing their own.
        """
        mode    = _bespoke_mode()
        is_sony = (mode == BESPOKE_MODE_SONY)
        seq     = seq_var.get() and mode in (BESPOKE_MODE_SWS, BESPOKE_MODE_EIF)
        pending = _pending_rows()
        lead    = pending[0][2] if pending else None
        lead_has_value = bool(pending and pending[0][1].get().strip())
        for item, var, hint in _bespoke_rows:
            st = _row_status(hint)
            if st == 'done':
                hint.config(text='\u2713 done', foreground='#2e7d32')
                continue
            if isinstance(st, tuple):                       # ('error', reason)
                hint.config(text='\u2717 ' + st[1][:_BESPOKE_HINT_WIDTH - 2],
                            foreground='#cc2200')
                continue
            if hint.marked is not None:                     # flagged by a blocked batch
                continue
            value = var.get().strip()
            if mode is None:
                # Named from the source; there is nothing to type.
                hint.config(text=hint.neutral, foreground='#999999')
                continue
            # Follow-on rows are locked until the first has a number, so the
            # dependency is visible before anything is typed.
            if seq and hint is not lead:
                hint.entry.config(state='normal' if lead_has_value else 'disabled')
            else:
                hint.entry.config(state='normal')
            if value:
                hint.config(text=_preview_name(mode, value) or hint.neutral,
                            foreground='#666666')
            elif seq and hint is lead:
                hint.config(text='start number \u2190', foreground='#0a58a6')
            elif seq:
                hint.config(text='follows on', foreground='#999999')
            else:
                hint.config(text=hint.neutral, foreground='#999999')

    def _seq_autofill():
        """Keep the sequence running as the list changes.

        Seeds the first pending row from the highest number already in the list
        - so files added to a part-converted batch carry on from where it got
        to rather than starting again - then fills downwards. Called whenever
        the list changes, not just when the box is ticked, because a blank row
        appearing in a numbered list is exactly the mystery this replaced.
        """
        if not seq_var.get() or _bespoke_mode() not in (BESPOKE_MODE_SWS,
                                                        BESPOKE_MODE_EIF):
            return
        pending = _pending_rows()
        if not pending:
            return
        if not pending[0][1].get().strip():
            used = [int(v.get()) for _i, v, _h in _bespoke_rows
                    if v.get().strip().isdigit()]
            pending[0][1].set(str(max(used) + 1 if used else 1))
        _seq_fill()

    def _seq_fill(*_a):
        """With sequential on, the first pending row drives the rest."""
        mode = _bespoke_mode()
        if not seq_var.get() or mode not in (BESPOKE_MODE_SWS, BESPOKE_MODE_EIF):
            return
        pending = _pending_rows()
        if not pending:
            return
        first = pending[0][1].get().strip()
        if not first.isdigit():
            return
        n = int(first)
        for _item, var, _hint in pending[1:]:
            n += 1
            if var.get() != str(n):
                var.set(str(n))

    def _remove_row(item):
        """Drop one item from the list.

        Removing a pending row closes the gap when numbering sequentially, and
        leaves typed numbers alone when it is not. Removing a converted row
        just tidies the view: the file it wrote is already on disk, so nothing
        below it may renumber onto that number.
        """
        was_pending = True
        for it, _v, h in _bespoke_rows:
            if _bespoke_key(it) == _bespoke_key(item):
                was_pending = _row_status(h) is None
                break
        _bespoke_harvest()
        for bucket in _bespoke_store.values():
            bucket.pop(_bespoke_key(item), None)
        _row_status_store.pop(_bespoke_key(item), None)
        _selected_items[:] = [i for i in _selected_items
                              if _bespoke_key(i) != _bespoke_key(item)]
        _bespoke_sig[0] = None
        _bespoke_sync()
        if was_pending:
            _seq_fill()
        _refresh_rows()
        _update_summary()

    def _bespoke_rebuild():
        _bespoke_harvest()
        for w in bespoke_inner.winfo_children():
            w.destroy()
        _bespoke_rows.clear()
        mode = _bespoke_mode()
        _bespoke_mode_of_rows[0] = mode
        is_sony = (mode == BESPOKE_MODE_SONY)
        bucket  = _bespoke_bucket(mode) if mode else {}
        for item in _selected_items:
            row = tk.Frame(bespoke_inner)
            row.pack(fill='x', pady=1)
            ttk.Label(row, text=item['display'][:46], width=46, anchor='w',
                      font=('Menlo', 10)).pack(side='left', padx=(4, 8))
            # Deliberately blank unless the user already typed something for this
            # item: an empty field is the signal that it still needs an ID.
            var = tk.StringVar(value=bucket.get(_bespoke_key(item), ''))
            if mode is None:
                # K-Frame TGA and TGA Sequence name themselves from the source
                # stem. Shown, but not editable — the point is that you can see
                # what you are getting, which you could not before.
                entry = ttk.Entry(row, width=6, state='disabled')
                neutral = 'from source'
            elif mode == BESPOKE_MODE_MOV:
                # Wider than the number fields: this is a filename, not a slot.
                entry = ttk.Entry(row, textvariable=var, width=18, validate='key',
                                  validatecommand=(vcmd_mov, '%P'))
                neutral = 'from source'
            else:
                entry = ttk.Entry(row, textvariable=var, width=6, validate='key',
                                  validatecommand=(vcmd if is_sony else vcmd_num, '%P'))
                neutral = "4 chars" if is_sony else "1-9999"
            entry.pack(side='left')
            # Fixed width, sized for the longest issue text ("duplicate
            # number"). The panel is measured once at rebuild, so without a
            # reserved column a longer mark would be clipped. Reserving it also
            # means marking never shifts the layout sideways.
            hint = ttk.Label(row, text=neutral, width=_BESPOKE_HINT_WIDTH,
                             anchor='w', foreground='#999999')
            hint.pack(side='left', padx=(6, 0))
            hint.entry = entry
            hint.neutral = neutral
            hint.marked = None
            hint.status = _row_status_store.get(_bespoke_key(item))
            xbtn = ttk.Button(row, text='\u2715', width=2,
                              command=lambda i=item: _remove_row(i))
            xbtn.pack(side='left', padx=(4, 0))
            hint.xbtn = xbtn
            if mode is not None:
                # Typing re-checks the whole batch, not just this row:
                # "duplicate" is a relationship between two rows, so fixing one
                # has to clear the other's mark too.
                var.trace_add('write', lambda *_a: (_bespoke_recheck(), _refresh_rows()))
            _bespoke_rows.append((item, var, hint))
        if _bespoke_rows:
            _bespoke_rows[0][1].trace_add('write', lambda *_a: _seq_fill())
        _seq_autofill()
        _refresh_rows()
        bespoke_inner.update_idletasks()
        bespoke_canvas.configure(scrollregion=bespoke_canvas.bbox('all'),
                                 width=max(320, bespoke_inner.winfo_reqwidth()))

    def _bespoke_sync():
        """Rebuild the rows only when the selection or the mode has changed,
        so re-running the adaptive layout does not wipe half-typed fields."""
        sig = (_bespoke_mode(), tuple(_bespoke_key(i) for i in _selected_items))
        if sig != _bespoke_sig[0]:
            _bespoke_rebuild()
            _bespoke_sig[0] = sig

    _BESPOKE_ISSUE_TEXT = {
        BESPOKE_ISSUE_INVALID:   ("needs a name",   "needs a number"),
        BESPOKE_ISSUE_DUPLICATE: ("duplicate name", "duplicate number"),
        BESPOKE_ISSUE_EXISTS:    ("already in destination", "already in destination"),
    }

    def _bespoke_apply_marks(codes, only_marked=False):
        """Set or clear each row's mark. Returns the first marked row's hint.

        With only_marked set, rows that are not already flagged are left alone.
        That is what keeps re-checking as you type from turning the panel red
        before you have even tried to convert — blank fields are the normal
        starting state, not an error to shout about.
        """
        is_sony = (_bespoke_mode() == BESPOKE_MODE_SONY)
        first = None
        for (item, var, hint), code in zip(_bespoke_rows, codes):
            if only_marked and hint.marked is None:
                continue
            if code is None:
                hint.config(text=hint.neutral, foreground='#999999')
                hint.marked = None
                continue
            texts = _BESPOKE_ISSUE_TEXT.get(code)
            hint.config(text=texts[0] if is_sony else texts[1],
                        foreground='#cc2200')
            hint.marked = code
            if first is None:
                first = hint
        return first

    def _bespoke_mark(codes):
        """Flag every offending field, then scroll to the first and focus it.

        The dialog names all the problems, but with only a few rows visible at
        a time, naming them is not the same as being able to find them.
        """
        first = _bespoke_apply_marks(codes)
        if first is None:
            return
        bespoke_inner.update_idletasks()
        total = max(1, bespoke_inner.winfo_height())
        y     = first.master.winfo_y()
        bespoke_canvas.yview_moveto(min(1.0, max(0.0, (y - 4) / total)))
        first.entry.focus_set()

    def _bespoke_recheck(*_a):
        """Re-evaluate the marks after an edit, without moving the cursor.

        Only refreshes rows that are already marked: an edit can clear another
        row's mark (fixing one half of a duplicate frees the other) or change
        what a marked row is complaining about, but typing never marks a field
        that was not already flagged.
        """
        if not any(h.marked is not None for _i, _v, h in _bespoke_rows):
            return
        mode = _bespoke_mode()
        if mode is None:
            return
        entries = [(item['display'], var.get())
                   for item, var, _h in _bespoke_rows]
        codes = bespoke_row_issues(entries, mode, dest_var.get().strip())
        _bespoke_apply_marks(codes, only_marked=True)

    def _bespoke_reset():
        """Throw away every typed value and blank the fields.

        Values are kept across a selection change while bespoke mode stays on,
        but any *return* to it starts from scratch: ticking the checkbox, and
        finishing a bespoke batch. Carrying old numbers forward would either
        invite reuse of a number just written or sit there as a guaranteed
        collision, and neither is worth the typing it saves.
        """
        _bespoke_store['num'].clear()
        _bespoke_store['name'].clear()
        _row_status_store.clear()
        # Destroy the row widgets, not just the list that tracks them. Left
        # behind they are invisible (the panel is unpacked) but still hold the
        # old values and marks until the next rebuild happens to clear them.
        for w in bespoke_inner.winfo_children():
            w.destroy()
        _bespoke_rows.clear()
        _bespoke_mode_of_rows[0] = None
        _bespoke_sig[0] = None
        if _bespoke_mode():
            _bespoke_sync()

    def _update_summary():
        # The button names what it will actually do: with a list loaded you are
        # nearly always adding to it, not starting again.
        open_btn.config(text="Add Files\u2026" if _selected_items else "Open Files\u2026")
        if not _selected_items:
            summary_var.set("No files selected.")
            return
        counts = {}
        for item in _selected_items:
            counts[item['type']] = counts.get(item['type'], 0) + 1
        parts = []
        for key, singular in (('tga_seq', 'TGA sequence'), ('clip', 'video file'),
                              ('still', 'still'), ('sws', 'SWS file'), ('eif', 'EIF file')):
            if key in counts:
                n = counts[key]
                parts.append(f"{n} {singular}{'s' if n > 1 else ''}")
        where = (_selected_folders[0] if len(_selected_folders) == 1
                 else f"{len(_selected_folders)} folders")
        done = sum(1 for _i, _v, h in _bespoke_rows if _row_status(h) == 'done')
        tail = f"  ({done} converted)" if done else ""
        summary_var.set(f"{where}: " + ', '.join(parts) + tail)

    def _clear_selection():
        """Back to a clean slate: no items, no folders, no typed values."""
        _selected_items.clear()
        _selected_folders.clear()
        _input_type[0]      = None
        _has_audio_clips[0] = False
        _has_tga_seq[0]     = False
        _bespoke_reset()
        _update_summary()
        convert_btn.config(state='disabled')
        clear_btn.config(state='disabled')
        _update_output_options()

    def _finish_batch():
        """Report where the list stands once a batch has finished.

        The list deliberately stays on screen: it is the record of what was
        converted to what. Nothing runs twice because converted rows are locked
        and excluded from the next Convert - which is the same guarantee
        v1.6.21 got by emptying the list, kept without throwing the record away.
        """
        _refresh_rows()
        _update_summary()
        done = sum(1 for _i, _v, h in _bespoke_rows if _row_status(h) == 'done')
        left = len(_pending_rows())
        if done or left:
            log(f"{done} converted, {left} still to do. "
                "Add more files, or press Clear All to start again.")

    def _on_seq_toggle():
        """Ticking it puts a number in the first box and fills the rest at once.

        Showing the whole column populate teaches the dependency better than an
        empty panel would, and it means the common case costs one tick rather
        than a number per file.
        """
        _seq_autofill()
        _refresh_rows()

    def _align_list_controls():
        """Line the list's two controls up with the columns they belong to.

        Measured from the live widgets rather than computed: the name column is
        monospace and the entries are not, and the canvas has no meaningful
        width until it has rows in it - which is why a computed indent left
        Clear All out on the left margin until files were added.
        """
        if not _bespoke_rows:
            return
        root.update_idletasks()
        base = frm_row_bespoke_list.winfo_rootx()
        # the sequential tick box lines up under Loop play
        if chk_loop.winfo_ismapped():
            x = max(0, chk_loop.winfo_rootx() - frm_row_flags.winfo_rootx())
            chk_bespoke.pack_configure(padx=(x, 0))
            lbl_bespoke_hint.pack_configure(padx=(x, 0))
        xbtn = getattr(_bespoke_rows[0][2], 'xbtn', None)
        if xbtn is not None and xbtn.winfo_ismapped():
            # line up the right-hand edges: Clear All is wider than the small
            # square remove button, so matching left edges left it overhanging
            right = xbtn.winfo_rootx() + xbtn.winfo_width() - base
            clear_btn.pack_configure(
                padx=(max(0, right - clear_btn.winfo_reqwidth()), 0))

    def _update_adaptive_controls(*_):
        out = output_var.get()
        is_interlaced_std = 'i' in std_var.get()
        for frm in (frm_row_std, frm_row_movfps, frm_row_flags, frm_row_tga_opts,
                    frm_row_hula_tga, frm_row_hula_mov,
                    frm_row_bespoke, frm_row_bespoke_list, frm_row_bespoke_foot):
            frm.pack_forget()
        if not out:
            return
        bf = dict(fill='x', anchor='w', before=frm_row_actions)
        b_mode = _bespoke_mode()

        def _pack_list():
            """The list is always shown once something is selected.

            Sequential numbering is only offered where there is a number to
            sequence: Sony wants a 4-character name per clip, and K-Frame TGA
            and TGA Sequence name themselves from the source.
            """
            if not _selected_items:
                return
            if b_mode in (BESPOKE_MODE_SWS, BESPOKE_MODE_EIF):
                lbl_bespoke_hint.config(
                    text="(the first row sets the start, the rest follow)")
                frm_row_bespoke.pack(**bf)
            _bespoke_sync()
            frm_row_bespoke_list.pack(fill='both', expand=True, anchor='w',
                                      before=frm_row_actions)
            frm_row_bespoke_foot.pack(**bf)
            _align_list_controls()
        if out == OUTPUT_QUICKTIME_MOV:
            # A TGA sequence declares no frame rate, so one must be supplied -
            # but NOT from the Standard list, which offers only the seven
            # verified Kahuna standards. Its only 30fps entries are interlaced,
            # so picking 30 used to weave fields into a QuickTime. A MOV is an
            # ordinary video file; it gets ordinary video rates.
            if _input_type[0] == 'to_sws_only':
                frm_row_movfps.pack(**bf)
                # A MOV is never woven - but a sequence whose frames already
                # contain fields still has to be deinterlaced, or the comb
                # stays in a progressive file. Field order matters for that,
                # so it appears only once the box is ticked.
                chk_tga_int.pack_forget()
                frm_field_inner.pack_forget()
                if _has_tga_seq[0]:
                    chk_tga_int.pack(side='left', **pad)
                    frm_row_tga_opts.pack(**bf)
                    if source_interlaced_var.get():
                        frm_field_inner.pack(side='left', padx=(16, 8), pady=4)
                        frm_row_hula_tga.pack(**bf)
        else:
            frm_row_std.pack(**bf)
        if out == OUTPUT_KAHUNA_SWS:
            frm_row_flags.pack(**bf)
            show_tga = _has_tga_seq[0]
            show_aud = _has_audio_clips[0]
            chk_tga_int.pack_forget()
            chk_audio_tosws.pack_forget()
            if show_tga:
                chk_tga_int.pack(side='left', **pad)
            if show_aud:
                chk_audio_tosws.pack(side='left', **pad)
            if show_tga or show_aud:
                frm_row_tga_opts.pack(**bf)
            _pack_list()
        elif out == OUTPUT_QUICKTIME_MOV:
            # TGA sequences have no audio to include, so the checkbox would be
            # a lie there. SWS carries audio inline, EIF in a .eaf companion.
            if _input_type[0] in ('from_sws', 'from_eif', 'mixed_eif_sws'):
                frm_row_hula_mov.pack(**bf)
            _pack_list()
        elif out in (OUTPUT_KFRAME_TGA, OUTPUT_SONY_TGA):
            is_sony = (out == OUTPUT_SONY_TGA)
            frm_clip_inner.pack_forget()
            frm_field_inner.pack_forget()
            chk_tga_int.pack_forget()

            if is_sony or is_interlaced_std:
                frm_field_inner.pack(side='left', padx=(16, 8), pady=4)
                frm_row_hula_tga.pack(**bf)
            if is_sony and _has_tga_seq[0]:
                chk_tga_int.pack(side='left', **pad)
                frm_row_tga_opts.pack(**bf)
            _pack_list()
        elif out == OUTPUT_KFRAME_EIF:
            chk_tga_int.pack_forget()
            if _has_tga_seq[0]:
                chk_tga_int.pack(side='left', **pad)
                frm_row_tga_opts.pack(**bf)
            _pack_list()
        elif out == OUTPUT_TGA_SEQ:
            chk_tga_int.pack_forget()
            if _has_tga_seq[0]:
                chk_tga_int.pack(side='left', **pad)
                frm_row_tga_opts.pack(**bf)
            _pack_list()

    def _update_output_options():
        itype = _input_type[0]
        if itype == 'from_sws':
            opts = [OUTPUT_KAHUNA_SWS, OUTPUT_KFRAME_TGA, OUTPUT_KFRAME_EIF,
                    OUTPUT_SONY_TGA, OUTPUT_QUICKTIME_MOV]
        elif itype in ('from_eif', 'mixed_eif_sws'):
            opts = [OUTPUT_KAHUNA_SWS, OUTPUT_KFRAME_TGA, OUTPUT_SONY_TGA,
                    OUTPUT_QUICKTIME_MOV]
        elif itype == 'mov_only':
            opts = [OUTPUT_KAHUNA_SWS, OUTPUT_KFRAME_TGA, OUTPUT_KFRAME_EIF, OUTPUT_SONY_TGA, OUTPUT_TGA_SEQ]
        elif itype == 'to_sws_only':
            opts = [OUTPUT_KAHUNA_SWS, OUTPUT_KFRAME_EIF, OUTPUT_SONY_TGA,
                    OUTPUT_TGA_SEQ, OUTPUT_QUICKTIME_MOV]
        else:
            opts = []
        output_cb['values'] = opts
        output_cb.config(state='readonly' if opts else 'disabled')
        if output_var.get() not in opts:
            output_var.set(opts[0] if opts else '')
        _update_adaptive_controls()

    # Ticking "TGA source interlaced" changes which controls are relevant
    # (field order appears for MOV), so the panel has to be rebuilt.
    source_interlaced_var.trace_add('write', lambda *_a: _update_adaptive_controls())
    chk_bespoke.config(command=_on_seq_toggle)

    def _on_clear_all():
        _clear_selection()
        log("List cleared.")

    clear_btn.config(command=_on_clear_all)
    std_cb.bind('<<ComboboxSelected>>', _update_adaptive_controls)
    output_cb.bind('<<ComboboxSelected>>', _update_adaptive_controls)

    # ── Log area ──
    # Fixed at a few lines: the rows carry the outcome now, and the batch log on
    # disk carries the record, so the log is for watching progress and reading a
    # failure - neither of which needs a third of the window.
    log_frame = ttk.LabelFrame(root, text="Log")
    log_frame.pack(fill='x', **pad)

    log_toolbar = ttk.Frame(log_frame)
    log_toolbar.pack(fill='x', padx=4, pady=(4, 0))
    ttk.Button(log_toolbar, text="Clear Log",
               command=lambda: log_text.delete('1.0', 'end')).pack(side='right')

    log_text = scrolledtext.ScrolledText(log_frame, height=5, font=('Menlo', 11))
    log_text.pack(fill='x', padx=4, pady=4)

    def log(msg):
        ts = datetime.now().strftime('%H:%M:%S')
        log_text.insert('end', f"[{ts}] {msg}\n")
        log_text.see('end')
        root.update_idletasks()

    def open_files():
        folder = filedialog.askdirectory(title="Select folder to convert", parent=root)
        if not folder:
            return

        items, itype, has_aud, has_tga = _scan_folder_unified(folder)

        if itype == 'mixed_error':
            messagebox.showwarning("Open Files",
                "This folder contains a mix of SWS files and other formats.\n"
                "Use a folder with either SWS files or media files, not both.",
                parent=root)
            return
        if not items:
            log(f"No supported files found in {os.path.basename(folder)}.")
            return

        # State is not touched until a button is pressed, so cancelling the
        # dialog leaves the existing selection exactly as it was.
        base = os.path.basename(folder)
        can_add = bool(_selected_items)
        merged_type = merge_input_types(_input_type[0], itype) if can_add else itype

        # ── Folder browser dialog ──
        dlg = tk.Toplevel(root)
        dlg.title("Select Items to Convert")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()

        pad2 = {'padx': 8, 'pady': 4}
        ttk.Label(dlg, text=f"Folder: {base}",
                  font=('Helvetica', 11, 'bold')).pack(anchor='w', **pad2)

        list_frame = ttk.Frame(dlg)
        list_frame.pack(fill='both', expand=True, padx=8, pady=2)
        lb = tk.Listbox(list_frame, selectmode='extended', height=min(len(items), 16),
                        width=60, font=('Menlo', 11))
        sb = ttk.Scrollbar(list_frame, command=lb.yview)
        lb.config(yscrollcommand=sb.set)
        lb.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')

        for item in items:
            lb.insert('end', '  ' + item['display'])
        lb.select_set(0, 'end')

        hint = f"{len(items)} item(s). Select all or choose individually."
        if can_add:
            hint += (f"  “Add to List” keeps the {len(_selected_items)} already selected;"
                     f" “Select” replaces them.")
        dlg_status = tk.StringVar(value=hint)
        ttk.Label(dlg, textvariable=dlg_status, foreground='#888888').pack(anchor='w', padx=8)

        btn_frame_dlg = ttk.Frame(dlg)
        btn_frame_dlg.pack(fill='x', padx=8, pady=8)

        def _finish(append):
            sel = lb.curselection()
            if not sel:
                dlg_status.set("Select at least one item.")
                return
            chosen = [items[i] for i in sel]

            if append:
                if merged_type is None:
                    messagebox.showwarning(
                        "Add to List",
                        "These items cannot be added to the current selection.\n\n"
                        "One batch converts either media into SWS, or SWS/EIF files\n"
                        "back out again — not both. Use “Select” to start a new\n"
                        "list from this folder instead.",
                        parent=dlg)
                    return
                # Adding the same item twice would give it two rows in the
                # bespoke panel and convert it twice.
                already = {_bespoke_key(i) for i in _selected_items}
                fresh   = [c for c in chosen if _bespoke_key(c) not in already]
                if not fresh:
                    dlg_status.set("Those items are already in the list.")
                    return
                _input_type[0]      = merged_type
                _has_audio_clips[0] = _has_audio_clips[0] or has_aud
                _has_tga_seq[0]     = _has_tga_seq[0] or has_tga
                _selected_items.extend(fresh)
                if base not in _selected_folders:
                    _selected_folders.append(base)
                skipped = len(chosen) - len(fresh)
                log(f"Added {len(fresh)} item(s) from {base}"
                    + (f" ({skipped} already in the list)" if skipped else "")
                    + f" — {len(_selected_items)} item(s) selected.")
            else:
                _input_type[0]      = itype
                _has_audio_clips[0] = has_aud
                _has_tga_seq[0]     = has_tga
                _selected_items.clear()
                _selected_items.extend(chosen)
                _selected_folders.clear()
                _selected_folders.append(base)
                # "Select" starts a new list, so any bespoke values typed for
                # the old one go with it. "Add to List" keeps them: there you
                # are building the list up, not starting again.
                _bespoke_reset()

            _update_summary()
            convert_btn.config(state='normal')
            clear_btn.config(state='normal')
            dlg.destroy()
            _update_output_options()

        ttk.Button(btn_frame_dlg, text="Cancel",
                   command=dlg.destroy).pack(side='right', padx=2)
        ttk.Button(btn_frame_dlg, text="Select",
                   command=lambda: _finish(False)).pack(side='right', padx=2)
        if can_add:
            ttk.Button(btn_frame_dlg, text="Add to List",
                       command=lambda: _finish(True)).pack(side='right', padx=2)

        dlg.update_idletasks()
        px = root.winfo_x() + (root.winfo_width()  - dlg.winfo_width())  // 2
        py = root.winfo_y() + (root.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{px}+{py}")

    open_btn.config(command=open_files)

    def on_convert():
        d = dest_var.get().strip()
        if not d:
            log("Please set a Destination Folder before converting.")
            return
        if not _selected_items:
            log("No items selected.")
            return
        out   = output_var.get()
        itype = _input_type[0]

        try:
            check_ffmpeg()
        except RuntimeError as e:
            log(f"ERROR: {e}")
            return

        # Stills are valid for Kahuna SWS output only. A single frame is not a clip:
        # MacHuna deliberately does not produce single-frame EIF or TGA-sequence
        # "clips" — a settled scope decision, see "Stills are SWS-only (settled)" in
        # DEVELOPMENT_NOTES.md. Do not reintroduce it.
        # Without this guard a still routes into _run_to_tga_seq / _run_to_eif, which
        # handle only 'tga_seq'/'clip'/'sws' items, and vanishes with no file, no error
        # and no log line — the silent failure logged as Fix 4.
        if out in (OUTPUT_TGA_SEQ, OUTPUT_SONY_TGA, OUTPUT_KFRAME_EIF,
                   OUTPUT_QUICKTIME_MOV):
            _stills = [i for i in _selected_items if i['type'] == 'still']
            if _stills:
                _names = '\n'.join(f"  • {Path(s['path']).name}" for s in _stills[:5])
                if len(_stills) > 5:
                    _names += f"\n  … and {len(_stills) - 5} more"
                messagebox.showerror(
                    "Convert",
                    f"{out} output needs a clip or a TGA sequence, not a still.\n\n"
                    f"Selected still{'s' if len(_stills) > 1 else ''}:\n{_names}\n\n"
                    f"Stills convert to Kahuna SWS only. Deselect them, or choose\n"
                    f"Kahuna SWS as the output.",
                    parent=root)
                return

        # The "not tested on hardware - proceed anyway?" dialogs for MOV to TGA
        # and EIF output were removed on 2026-10-08: K-Frame EIF and TGA were
        # confirmed on a live K-Frame, and David lifted the Sony warning.

        # Every row is validated before anything is written. Nothing here
        # offers an overwrite - a clash has to be corrected.
        id_mode = _bespoke_mode()
        id_map  = {}
        if id_mode:
            _bespoke_sync()
            pending = _pending_rows()
            if not pending:
                messagebox.showinfo("Convert",
                                    "Everything in the list has already been converted.\n\n"
                                    "Add more files, or press Clear All to start again.",
                                    parent=root)
                return
            entries = [(item['display'], var.get()) for item, var, _h in pending]
            codes, problems = _analyse_bespoke_ids(entries, id_mode, d)
            # marks are keyed to pending rows only, so pad the converted ones out
            full = []
            it = iter(codes)
            for _i, _v, h in _bespoke_rows:
                full.append(next(it) if _row_status(h) is None else None)
            _bespoke_mark(full)
            if problems:
                messagebox.showerror(
                    "Convert",
                    ("Clip names cannot be used as they are:\n\n"
                     if id_mode == BESPOKE_MODE_SONY else
                     "Numbering cannot be used as it is:\n\n")
                    + '\n\n'.join(f"\u2022 {prob}" for prob in problems),
                    parent=root)
                return
            id_map = {_bespoke_key(item):
                      normalise_bespoke_value(var.get(), id_mode)
                      for item, var, _h in pending}

        # Only rows that have not been converted are run. A converted row's
        # file already exists; running it again is what v1.6.21 fixed, and the
        # list keeping its history must not reintroduce it.
        todo = [i for i, _v, _h in _pending_rows()] if _bespoke_rows else list(_selected_items)

        # Worked out here rather than in worker(), which is a sibling of the
        # runners and so cannot share a local with them.
        batch_notes = []
        _gap = missing_feature_note(out)
        if _gap and _has_audio_clips[0]:
            batch_notes.append(_gap)
        _unv = unverified_output_note(out)
        if _unv:
            batch_notes.append(_unv)

        def _mark_row(item, status):
            key = _bespoke_key(item)
            _row_status_store[key] = status
            for it, _v, h in _bespoke_rows:
                if _bespoke_key(it) == key:
                    h.status = status
                    h.marked = None
                    break
            _refresh_rows()
            _update_summary()

        def _run_to_sws():
            results    = []
            cancelled  = False
            for item in todo:
                _before = len(results)
                if batch_cancel_event.is_set():
                    log("Batch cancelled.")
                    cancelled = True
                    break
                fnum = id_map[_bespoke_key(item)]
                try:
                    if item['type'] == 'eif':
                        made = convert_eif_to_sws(
                            item['path'], fnum, d,
                            video_standard=std_var.get(),
                            split_fat32=split_var.get(),
                            log=log, cancel_event=batch_cancel_event,
                            include_audio=include_audio_var.get())
                        if not made:
                            # Cancelled: nothing written. Leave the row pending.
                            log(f"  {Path(item['path']).stem}: cancelled - not converted")
                            cancelled = True
                            break
                        results.append((fnum, Path(item['path']).stem, 'OK'))
                    elif item['type'] == 'tga_seq':
                        convert_tga_sequence(
                            item['files'], fnum, d,
                            std_var.get(), split_var.get(), False, log,
                            ignore_alpha=ignore_alpha_var.get(),
                            auto_play=auto_play_var.get(),
                            loop_play=loop_play_var.get(),
                            write_log=False,
                            source_interlaced=source_interlaced_var.get())
                        results.append((fnum, item['base'].rstrip('._- '), 'OK'))
                    elif item['type'] == 'sws':
                        stem = Path(item['path']).stem
                        convert_sws_to_sws(
                            item['path'], fnum, d, std_var.get(),
                            split_fat32=split_var.get(), log=log,
                            ignore_alpha=ignore_alpha_var.get(),
                            auto_play=auto_play_var.get(),
                            loop_play=loop_play_var.get(),
                            include_audio=include_audio_var.get())
                        results.append((fnum, stem, 'OK'))
                    elif item['type'] == 'clip':
                        convert_clip(
                            item['path'], fnum, d,
                            std_var.get(), split_var.get(), False, log,
                            ignore_alpha=ignore_alpha_var.get(),
                            include_audio=include_audio_var.get(),
                            auto_play=auto_play_var.get(),
                            loop_play=loop_play_var.get())
                        results.append((fnum, Path(item['path']).stem, 'OK'))
                    else:
                        convert_still(
                            item['path'], fnum, d,
                            std_var.get(), split_var.get(), False, log,
                            ignore_alpha=ignore_alpha_var.get(),
                            auto_play=auto_play_var.get(),
                            loop_play=loop_play_var.get())
                        results.append((fnum, Path(item['path']).stem, 'OK'))
                except Exception as e:
                    import traceback
                    name = item.get('base') or Path(item.get('path', '')).name
                    log(f"  ERROR: {name}: {e}\n{traceback.format_exc()}")
                    results.append((fnum, name, f'ERROR: {e}'))
                # Reflect the outcome on the row itself. Derived from what
                # this item actually appended, so a branch that writes nothing
                # cannot silently mark a row done.
                if len(results) > _before:
                    _st = results[-1][2]
                    root.after(0, lambda i=item, st=('done' if _st == 'OK'
                               else ('error', str(_st).replace('ERROR: ', '', 1))):
                               _mark_row(i, st))
            if results and not cancelled:
                _write_batch_log(results, d, std_var.get(), log, batch_notes)

        def _run_from_sws():
            target_map = {
                OUTPUT_KFRAME_TGA:    HULA_TARGET_KFRAME_TGA,
                OUTPUT_SONY_TGA:      HULA_TARGET_SONY_TGA,
                OUTPUT_QUICKTIME_MOV: HULA_TARGET_QUICKTIME_MOV,
            }
            hula_target = target_map.get(out, HULA_TARGET_KFRAME_TGA)
            paths = [item['path'] for item in todo]
            names = ([id_map[_bespoke_key(item)] for item in todo]
                     if id_map else None)
            _hula_run_batch(paths, d, hula_target,
                            standard=std_var.get(),
                            clip_name=clip_name_var.get().strip().upper(),
                            field_order=field_order_var.get(),
                            clip_names=names,
                            include_audio=include_audio_var.get(),
                            log=log)
            # This path converts the batch in one call rather than per item, so
            # the rows are marked together once it returns.
            for it in todo:
                root.after(0, lambda i=it: _mark_row(i, 'done'))

        def _run_to_eif():
            fps       = FORMAT_VARIANT_FPS.get(FORMAT_VARIANTS.get(std_var.get(), 0x08), 25.0)
            results   = []
            cancelled = False
            for item in todo:
                _before = len(results)
                if batch_cancel_event.is_set():
                    log("Batch cancelled.")
                    cancelled = True
                    break
                out_name = f"{id_map[_bespoke_key(item)]:04d}"
                name = item.get('base', '').rstrip('._- ') or Path(item.get('path', '')).stem
                try:
                    if item['type'] == 'tga_seq':
                        base = item['base'].rstrip('._- ') or 'CLIP'
                        made = convert_tga_seq_to_eif(
                            item['files'], d, base, fps,
                            log=log, cancel_event=batch_cancel_event,
                            out_name=out_name,
                            source_interlaced=source_interlaced_var.get())
                    elif item['type'] == 'clip':
                        made = convert_clip_to_eif(
                            item['path'], d,
                            log=log, cancel_event=batch_cancel_event,
                            out_name=out_name)
                    elif item['type'] == 'sws':
                        made = convert_sws_to_eif(
                            item['path'], d,
                            log=log, cancel_event=batch_cancel_event,
                            out_name=out_name)
                    if made is None:
                        # Cancelled: the partial file is gone. Leave the row
                        # pending so a re-run converts it, rather than 'done'.
                        log(f"  {name}: cancelled - not converted")
                        cancelled = True
                        break
                    results.append((out_name, name, 'OK'))
                except Exception as e:
                    import traceback
                    log(f"  ERROR: {name}: {e}\n{traceback.format_exc()}")
                    results.append((out_name, name, f'ERROR: {e}'))
                # Reflect the outcome on the row itself. Derived from what
                # this item actually appended, so a branch that writes nothing
                # cannot silently mark a row done.
                if len(results) > _before:
                    _st = results[-1][2]
                    root.after(0, lambda i=item, st=('done' if _st == 'OK'
                               else ('error', str(_st).replace('ERROR: ', '', 1))):
                               _mark_row(i, st))
            if results and not cancelled:
                _write_batch_log(results, d, std_var.get(), log, batch_notes)

        def _run_to_tga_seq():
            ffmpeg = _get_ffmpeg_path('ffmpeg')
            out_std = std_var.get()
            out_interlaced = 'i' in out_std
            tgt_fps = FORMAT_VARIANT_FPS.get(FORMAT_VARIANTS.get(out_std, 0), 25.0)
            is_sony = (out == OUTPUT_SONY_TGA)
            is_mov  = (out == OUTPUT_QUICKTIME_MOV)
            cn = clip_name_var.get().strip().upper() if is_sony else None
            # Fix 10: honour the UI's field-order toggle instead of hardcoding TFF.
            # Only when the toggle is actually visible, which _update_adaptive_controls
            # decides by (is_sony or interlaced target standard). When it is hidden the
            # user has had no chance to choose, so fall back to TFF (SMPTE standard for
            # 1080i HD) rather than silently reusing a stale value from an earlier job.
            fo     = field_order_var.get() if (is_sony or out_interlaced) else 'TFF'
            parity = 'bff' if fo == 'BFF' else 'tff'
            results = []
            cancelled = False
            for item in todo:
                _before = len(results)
                if batch_cancel_event.is_set():
                    log("Batch cancelled.")
                    cancelled = True
                    break
                # Bespoke names give each Sony clip its own output folder;
                # without them every clip shares the single clip-name field.
                cn_i = id_map[_bespoke_key(item)] if (is_sony and id_map) else cn
                try:
                    if item['type'] == 'tga_seq':
                        base = item['base'].rstrip('._- ') or 'CLIP'
                        tga_files = sorted(item['files'])
                        src_interlaced = source_interlaced_var.get()
                        if src_interlaced and not out_interlaced:
                            # Raw TGA pile: no declared source frame rate anywhere in
                            # the app (same gap as the p→i branch below). Assume the
                            # source interlaced standard matches the chosen output
                            # family — half a 50/59.94/60 target, equal to a 25 one.
                            # Under that assumption bobbing lands on the target exactly
                            # and no resample is needed; nor is one possible, as there
                            # is no real source rate to resample from. A genuine
                            # cross-family pile (i50 TGAs aimed at 1080p60) cannot be
                            # detected here — that needs a UI field declaring the
                            # sequence's rate.
                            assumed_src_fps = tgt_fps / 2 if tgt_fps > 30 else tgt_fps
                            vf = _i_to_p_filter(assumed_src_fps, out_std, parity=parity)
                            log(f"  TGA→{'MOV' if is_mov else 'TGA'}: {base} — interlaced→progressive via yadif, {fo} ({out_std})")
                        elif not src_interlaced and out_interlaced:
                            # Raw TGA pile: no source fps to rate-check (see
                            # _p_to_i_field_map / convert_tga_sequence). Assumed to be a
                            # double-rate field stream and weaved. Parked: same-rate 25p
                            # TGA renders would double-speed here, but there is no UI to
                            # declare a TGA sequence's rate yet.
                            vf = ('tinterlace=mode=interleave_bottom' if fo == 'BFF'
                                  else 'tinterlace=mode=interleave_top')
                            log(f"  TGA→{'MOV' if is_mov else 'TGA'}: {base} — progressive→interlaced {fo} ({out_std})")
                        else:
                            vf = None
                            log(f"  TGA→{'MOV' if is_mov else 'TGA'}: {base} — passthrough ({out_std})")
                        if is_mov:
                            mov_name = (id_map.get(_bespoke_key(item)) or base
                                        if id_map else base)
                            # The rate the user stated. A MOV carries no field
                            # order, so it is never WOVEN - but an interlaced
                            # source still has to be DEINTERLACED, or the fields
                            # stay combed in a progressive file. Those are two
                            # different things; v1.10.2 wrongly dropped both.
                            mov_fps = parse_mov_fps(mov_fps_var.get())
                            mov_vf, mov_out = None, mov_fps
                            if src_interlaced:
                                mov_vf  = f'yadif=mode=send_field:parity={parity}'
                                mov_out = mov_fps * 2      # bob: one frame per field
                                log(f"  TGA→MOV: {base} — interlaced→progressive via yadif, "
                                    f"{fo}; {mov_fps:g}fps source → {mov_out:g}fps")
                            else:
                                log(f"  TGA→MOV: {base} — {len(tga_files)} frame(s) "
                                    f"at {mov_fps:g}fps, progressive")
                            convert_tga_seq_to_mov(tga_files, d, mov_name, mov_fps,
                                                   vf=mov_vf, out_fps=mov_out, log=log)
                            results.append((base, mov_name, 'OK'))
                        else:
                            out_dir = os.path.join(d, cn_i if is_sony else base)
                            os.makedirs(out_dir, exist_ok=True)
                            with _work_folder() as tmp:
                                out_pattern = os.path.join(out_dir, f'{cn_i}%04d.tga' if is_sony else '%04d.tga')
                                cmd = [ffmpeg, '-y'] + _tga_input_args(tga_files, tmp)
                                if vf:
                                    cmd += ['-vf', vf]
                                cmd += ['-start_number', '0' if is_sony else '1', out_pattern]
                                _run_ffmpeg(cmd, check=True)
                            count = len(list(Path(out_dir).glob('*.tga')))
                            log(f"  Done → {out_dir}  ({count} frames)")
                            results.append((base, base, 'OK'))
                    elif item['type'] == 'clip':
                        name = Path(item['path']).stem
                        info = get_video_info(item['path'])
                        src_interlaced = info.get('is_interlaced', False)
                        src_fps = info.get('fps', 25.0)
                        if src_interlaced and not out_interlaced:
                            # Real clip: ffprobe gives a true source rate, so a
                            # cross-rate target gets the fps resample it needs.
                            vf = _i_to_p_filter(src_fps, out_std, parity=parity)
                            log(f"  Clip→TGA: {name} — interlaced→progressive via yadif, {fo} ({out_std})")
                        elif not src_interlaced and out_interlaced:
                            # Weave only if the clip runs at the interlaced field rate;
                            # a same-rate/cross-rate clip is blocked (would double speed).
                            vf = _p_to_i_field_map(src_fps, out_std, field_order=fo)
                            log(f"  Clip→TGA: {name} — progressive→interlaced {fo} ({out_std})")
                        else:
                            vf = None
                            log(f"  Clip→TGA: {name} — passthrough ({out_std})")
                        out_dir = os.path.join(d, cn_i if is_sony else name)
                        os.makedirs(out_dir, exist_ok=True)
                        out_pattern = os.path.join(out_dir, f'{cn_i}%04d.tga' if is_sony else '%04d.tga')
                        cmd = [ffmpeg, '-y', '-i', item['path']]
                        if vf:
                            cmd += ['-vf', vf]
                        cmd += ['-start_number', '0' if is_sony else '1', out_pattern]
                        _run_ffmpeg(cmd, check=True)
                        count = len(list(Path(out_dir).glob('*.tga')))
                        log(f"  Done → {out_dir}  ({count} frames)")
                        results.append((name, name, 'OK'))
                except Exception as e:
                    import traceback
                    name = item.get('base') or Path(item.get('path', '')).name
                    log(f"  ERROR: {name}: {e}\n{traceback.format_exc()}")
                    results.append((name, name, f'ERROR: {e}'))
                # Reflect the outcome on the row itself. Derived from what
                # this item actually appended, so a branch that writes nothing
                # cannot silently mark a row done.
                if len(results) > _before:
                    _st = results[-1][2]
                    root.after(0, lambda i=item, st=('done' if _st == 'OK'
                               else ('error', str(_st).replace('ERROR: ', '', 1))):
                               _mark_row(i, st))
            if results and not cancelled:
                _write_batch_log(results, d, std_var.get(), log, batch_notes)

        def worker():
            batch_cancel_event.clear()
            for _n in batch_notes:
                log(f"NOTE: {_n}")
            if unverified_output_note(out):
                log("      If you can test it on a desk, please say so: "
                    f"{CONTACT_EMAIL}")
            root.after(0, lambda: cancel_btn.config(state='normal'))
            root.after(0, lambda: convert_btn.config(state='disabled'))
            try:
                if out == OUTPUT_KAHUNA_SWS:
                    _run_to_sws()
                elif out == OUTPUT_KFRAME_EIF:
                    _run_to_eif()
                elif (out == OUTPUT_TGA_SEQ
                      or (out in (OUTPUT_SONY_TGA, OUTPUT_QUICKTIME_MOV)
                          and itype == 'to_sws_only')):
                    _run_to_tga_seq()
                else:
                    _run_from_sws()
            finally:
                root.after(0, lambda: cancel_btn.config(state='disabled'))
                root.after(0, lambda: convert_btn.config(state='normal'))
                # Every conversion ends on a clean slate, bespoke or not. Items
                # can only ever be added to a selection, so a batch left loaded
                # after a convert is a trap: the next trip through the folder
                # browser offers "Add to List", and the already-converted files
                # silently come along and get written a second time.
                root.after(0, _finish_batch)

        threading.Thread(target=worker, daemon=True).start()

    convert_btn.config(command=on_convert)

    def cancel_batch():
        batch_cancel_event.set()
        log("Cancelling — current file will complete before stopping.")
        cancel_btn.config(state='disabled')

    cancel_btn.config(command=cancel_batch)

    # ─── Update check ────────────────────────────────────────────────
    def _hide_update_bar():
        update_bar.pack_forget()
        update_sep.pack_forget()

    def _open_download():
        info = update_state['info']
        if info:
            _open_with_system(info['download'])

    def _dismiss_update():
        update_state['dismissed'] = True
        _hide_update_bar()

    ttk.Button(update_bar, text="Download…", command=_open_download).pack(
        side='left', padx=(0, 6), pady=(6, 0))
    ttk.Button(update_bar, text="Dismiss", command=_dismiss_update).pack(
        side='left', padx=(0, 10), pady=(6, 0))

    def _show_update_bar(info):
        update_state['info'] = info
        update_head.config(text=f"MacHuna {info['version']} is available")
        update_note.config(text=info['summary'] or "")
        update_bar.pack(side='top', fill='x', before=frm2)
        update_sep.pack(side='top', fill='x', before=frm2)

    def _on_update_result(info, manual):
        if update_state['closing']:
            return
        if info is None:
            if manual:
                messagebox.showinfo(
                    "Check for Updates",
                    f"Couldn't check for updates just now.\n\n"
                    f"You are running MacHuna {VERSION}.",
                    parent=root)
            return
        if is_update_available(info['version']):
            # A manual check always shows it, even if it was dismissed earlier:
            # asking is an explicit request to be told.
            if manual or not update_state['dismissed']:
                _show_update_bar(info)
            if manual:
                log(f"Update available: MacHuna {info['version']}.")
        elif manual:
            messagebox.showinfo(
                "Check for Updates",
                f"You're on the latest version.\n\nMacHuna {VERSION}.",
                parent=root)

    def _check_for_updates(manual=False):
        def work():
            info = fetch_update_manifest()
            try:
                root.after(0, lambda: _on_update_result(info, manual))
            except Exception:
                pass   # window closed while the request was in flight
        threading.Thread(target=work, daemon=True).start()

    def _auto_check():
        # Fires a few seconds after launch so it never competes with starting
        # up, and never delays the window appearing.
        if not update_state['auto_done'] and not update_state['closing']:
            update_state['auto_done'] = True
            _check_for_updates(manual=False)

    root.after(4000, _auto_check)

    def on_closing():
        update_state['closing'] = True
        save_settings()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_closing)

    # On macOS, Cmd+Q fires the tk::mac::Quit event rather than WM_DELETE_WINDOW
    root.createcommand('tk::mac::Quit', on_closing)

    # macOS About box -- wire up via the application menu
    # tk::mac::ShowAbout is silently overridden by the PyInstaller default panel,
    # so we build an explicit menubar and intercept the About item directly.
    # Custom Toplevel used for centred text and correct app icon.
    def show_about():
        win = tk.Toplevel(root)
        win.title("About MacHuna")
        win.resizable(False, False)
        win.grab_set()  # modal

        # Try to show the app icon
        icon_loaded = False
        try:
            icon_path = None
            if getattr(sys, 'frozen', False):
                # PyInstaller extracts --add-data files to sys._MEIPASS
                icon_path = os.path.join(sys._MEIPASS, 'machuna_final_1024.png')
            else:
                # Running as a script: look next to machuna.py
                icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         'machuna_final_1024.png')
            if icon_path and os.path.exists(icon_path):
                from PIL import Image, ImageTk
                img = Image.open(icon_path).resize((96, 96), Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                lbl_icon = tk.Label(win, image=photo)
                lbl_icon.image = photo  # keep reference
                lbl_icon.pack(pady=(20, 8))
                icon_loaded = True
        except Exception:
            pass

        if not icon_loaded:
            tk.Label(win, text="🚀", font=('Helvetica', 48)).pack(pady=(20, 8))

        tk.Label(win, text=f"MacHuna v{VERSION}",
                 font=('Helvetica', 16, 'bold'), justify='center').pack()
        tk.Label(win, text="Broadcast graphics conversion for macOS",
                 font=('Helvetica', 12), justify='center').pack(pady=(8, 0))
        tk.Label(win, text="Authors: David Steer & Claude (Anthropic)",
                 font=('Helvetica', 12), justify='center').pack(pady=(4, 0))

        ttk.Button(win, text="OK", command=win.destroy).pack(pady=20)

        win.update_idletasks()
        # Centre over main window
        x = root.winfo_x() + (root.winfo_width()  - win.winfo_width())  // 2
        y = root.winfo_y() + (root.winfo_height() - win.winfo_height()) // 2
        win.geometry(f"+{x}+{y}")

    # ─── Contact ─────────────────────────────────────────────────────
    def _contact_context():
        """What MacHuna knows about the current job, to save asking for it."""
        ctx = {'standard': std_var.get(), 'output': output_var.get()}
        n = len(_selected_items)
        if n:
            kinds = sorted({item['type'] for item in _selected_items})
            ctx['source'] = f"{n} item(s): {', '.join(kinds)}"
        dest = dest_var.get().strip()
        if dest:
            log_name = f"MacHuna_Log_{datetime.now().strftime('%d-%m-%Y')}.txt"
            if os.path.exists(os.path.join(dest, log_name)):
                ctx['log'] = os.path.join(dest, log_name)
        return ctx

    def _show_contact(kind):
        """Show the details before anything is sent, then hand over to Mail.

        Nothing leaves the machine here. It opens a draft in the user's own mail
        app, which they read, edit and send themselves. On a truck with no signal
        it simply waits in the outbox.
        """
        ctx  = _contact_context()
        body = build_contact_body(kind, ctx)
        title = "Report a Problem" if kind == 'problem' else "Suggest a Feature"

        win = tk.Toplevel(root)
        win.title(title)
        win.transient(root)
        win.resizable(False, False)

        ttk.Label(win, text=title, font=('Helvetica', 15, 'bold')).pack(
            anchor='w', padx=16, pady=(16, 2))
        ttk.Label(win,
                  text=f"This opens an email to {CONTACT_EMAIL} with the details below "
                       f"already filled in.\nNothing is sent until you send it, and you "
                       f"can edit or delete any of it first.",
                  font=('Helvetica', 11), foreground='#666666',
                  justify='left').pack(anchor='w', padx=16, pady=(0, 10))

        box = scrolledtext.ScrolledText(win, width=64, height=14,
                                        font=('Menlo', 11), wrap='none')
        box.pack(fill='both', expand=True, padx=16)
        box.insert('1.0', body)
        box.config(state='disabled')

        btns = ttk.Frame(win)
        btns.pack(fill='x', padx=16, pady=12)

        def _open_email():
            _open_with_system(build_mailto(kind, ctx))
            win.destroy()

        def _copy_details():
            root.clipboard_clear()
            root.clipboard_append(body)
            log("Report details copied to the clipboard.")

        ttk.Button(btns, text="Open Email", command=_open_email).pack(side='left')
        ttk.Button(btns, text="Copy Details", command=_copy_details).pack(side='left', padx=6)
        if ctx.get('log'):
            ttk.Button(btns, text=f"Show Log in {_file_browser_name()}",
                       command=lambda: _reveal_in_file_browser(ctx['log'])
                       ).pack(side='left', padx=(0, 6))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side='right')

        win.update_idletasks()
        win.geometry(f"+{root.winfo_x() + 60}+{root.winfo_y() + 60}")

    def _open_manual():
        """Open the manual bundled inside the .app, so it works with no internet
        and always matches the version actually running."""
        if getattr(sys, 'frozen', False):
            path = os.path.join(sys._MEIPASS, 'MacHuna_User_Manual.pdf')
        else:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'MacHuna_User_Manual.pdf')
        if os.path.exists(path):
            _open_with_system(path)
        else:
            messagebox.showwarning("User Manual",
                                   "The manual could not be found in this build.",
                                   parent=root)

    menubar = tk.Menu(root)
    apple_menu = tk.Menu(menubar, name='apple')
    menubar.add_cascade(menu=apple_menu)
    apple_menu.add_command(label="About MacHuna", command=show_about)
    apple_menu.add_separator()

    help_menu = tk.Menu(menubar, name='help')
    menubar.add_cascade(label="Help", menu=help_menu)
    help_menu.add_command(label="MacHuna User Manual", command=_open_manual)
    help_menu.add_separator()
    help_menu.add_command(label="Check for Updates\u2026",
                          command=lambda: _check_for_updates(manual=True))
    help_menu.add_separator()
    help_menu.add_command(label="Report a Problem\u2026",
                          command=lambda: _show_contact('problem'))
    help_menu.add_command(label="Suggest a Feature\u2026",
                          command=lambda: _show_contact('feature'))

    root.config(menu=menubar)

    root.mainloop()


# ─────────────────────────────────────────────────────────────
#  CLI entry point
# ─────────────────────────────────────────────────────────────

def main():
    # When bundled as a .app, always launch GUI
    if getattr(sys, 'frozen', False):
        launch_gui()
        return

    parser = argparse.ArgumentParser(
        description='MacHuna — Mac replacement for Grass Valley K-Watch',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Convert a single file
  python3 machuna.py --convert myclip.mov --number 42 --dest ~/Desktop/SWS

  # Launch GUI
  python3 machuna.py --gui
        """
    )
    parser.add_argument('--dest',     help='Destination folder for .SWS files')
    parser.add_argument('--convert',  help='Convert a single file immediately')
    parser.add_argument('--number',   type=int, default=1, help='File number for --convert')
    parser.add_argument('--standard', default='1080i50',
                        choices=list(VIDEO_STANDARDS.keys()),
                        help='Output video standard (default: 1080i50)')
    parser.add_argument('--no-split', action='store_true',
                        help='Do not split files >4GB')
    parser.add_argument('--delete-source', action='store_true',
                        help='Delete source files after conversion')
    parser.add_argument('--gui',      action='store_true', help='Launch GUI')

    args = parser.parse_args()

    if args.gui:
        launch_gui()
        return

    try:
        check_ffmpeg()
    except RuntimeError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    split = not args.no_split

    if args.convert:
        if not args.dest:
            print("ERROR: --dest is required with --convert")
            sys.exit(1)
        os.makedirs(args.dest, exist_ok=True)
        ext = Path(args.convert).suffix.lower()
        if ext == '.tga':
            convert_still(args.convert, args.number, args.dest,
                          args.standard, split, args.delete_source)
        else:
            convert_clip(args.convert, args.number, args.dest,
                         args.standard, split, args.delete_source)
        return

    parser.print_help()


if __name__ == '__main__':
    main()

