#!/usr/bin/env python3
"""
accuburn - burn a list of FLACs to an audio CD (CD-DA) on Linux.

The program:
  * reads and validates FLACs (44.1 kHz / 16-bit / stereo);
  * builds a single WAV with configurable gaps (default 0);
  * applies recording-offset correction by shifting the PCM;
  * generates CUE + TOC (cdrdao) with CD-TEXT;
  * optionally blanks CD-RW, burns, and verifies by ripping back.

cdrdao/cdrecord have no native write-offset correction, so the shift is
applied before burning. Measure your drive's correction with `accuburn
verify` (it reports the sample offset and suggests the right --shift).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Sequence

SAMPLE_RATE = 44100
FRAME_SAMPLES = 588          # stereo samples per CD frame (1/75 s)
FRAMES_PER_SECOND = 75
DEFAULT_GAP_FRAMES = 150     # 2 s
DEFAULT_DEVICE = "/dev/sr0"
DEFAULT_OUT = "accuburn-build"
WAV_NAME = "album.wav"
CUE_NAME = "album.cue"
TOC_NAME = "album.toc"
MANIFEST_NAME = "manifest.json"
# cue2toc (cdrdao trackdb/Cue2Toc.h CDTEXTLEN) counts UTF-8 bytes of the CUE
# and rejects fields longer than 80 ("String too long"); accented Latin-1
# characters take 2 bytes each in the UTF-8 CUE.
MAX_CD_TEXT = 80


class Flac2CdError(RuntimeError):
    """Expected error, shown without a traceback."""


# ---------------------------------------------------------------------------
# general utilities
# ---------------------------------------------------------------------------

def run(
    cmd: Sequence[str],
    *,
    cwd: str | Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            [str(c) for c in cmd],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise Flac2CdError(f"command not found: {cmd[0]}") from exc

    if check and proc.returncode != 0:
        detail = ((proc.stderr or "").strip() or (proc.stdout or "").strip())
        raise Flac2CdError(
            f"command failed ({proc.returncode}): {' '.join(str(c) for c in cmd)}"
            + (f"\n{detail}" if detail else "")
        )
    return proc


def run_stream(cmd: Sequence[str], *, cwd: str | Path | None = None) -> None:
    """Run with output shown on the terminal (burn, blank, rip)."""
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    try:
        rc = subprocess.run([str(c) for c in cmd], cwd=cwd).returncode
    except FileNotFoundError as exc:
        raise Flac2CdError(f"command not found: {cmd[0]}") from exc
    if rc != 0:
        raise Flac2CdError(
            f"command failed ({rc}): {' '.join(str(c) for c in cmd)}"
        )


def require_tools(*names: str) -> None:
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        raise Flac2CdError(
            "missing tool(s): " + ", ".join(missing)
        )


def cue_time(frames: int) -> str:
    if frames < 0:
        raise ValueError("negative frames")
    return f"{frames // (60 * FRAMES_PER_SECOND):02d}:" \
           f"{(frames // FRAMES_PER_SECOND) % 60:02d}:" \
           f"{frames % FRAMES_PER_SECOND:02d}"


def seconds_to_frames(seconds: float) -> int:
    return int(round(seconds * FRAMES_PER_SECOND))


def fmt_duration(frames: int) -> str:
    total = frames / FRAMES_PER_SECOND
    h = int(total // 3600)
    m = int((total % 3600) // 60)
    s = total % 60
    if h:
        return f"{h:d}:{m:02d}:{s:05.2f}"
    return f"{m:d}:{s:05.2f}"


def natural_key(value: str) -> list[object]:
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", value)]


_TEXT_REPLACEMENTS = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": "'", "\u201d": "'", "\u201e": "'", "\u201f": "'",
    "\u2032": "'", "\u2033": "'",
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u2026": "...", "\u00a0": " ",
})


def cue_text(value: str, *, field_name: str = "text") -> str:
    """Prepare text for CUE/CD-TEXT (Latin-1, no line breaks/quotes).

    CUE and TOC are written in UTF-8; cdrdao 1.2.6 reads UTF-8 and converts
    to the CD-TEXT charset (ISO-8859-1). Characters outside Latin-1 are
    transliterated to ASCII to avoid CD-TEXT errors.
    """
    value = " ".join(str(value).replace("\r", " ").replace("\n", " ").split())
    value = value.translate(_TEXT_REPLACEMENTS)
    value = value.replace('"', "'")
    if len(value.encode("utf-8")) > MAX_CD_TEXT:
        while len(value.encode("utf-8")) > MAX_CD_TEXT:
            value = value[:-1]
        value = value.rstrip()
        print(f"warning: {field_name} truncated to {MAX_CD_TEXT} bytes",
              file=sys.stderr)
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        original = value
        value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
        value = " ".join(value.split())
        print(
            f"warning: {field_name} is not representable in Latin-1; "
            f"transliterated to {value!r} (original: {original!r})",
            file=sys.stderr,
        )
    return value


# ---------------------------------------------------------------------------
# FLAC reading
# ---------------------------------------------------------------------------

@dataclass
class SourceTrack:
    """Source file and the file actually used (44.1 kHz/16-bit/stereo)."""
    index: int
    source_path: Path
    effective_path: Path
    tags: dict[str, str]
    source_rate: int
    source_channels: int
    source_bps: int
    source_samples: int
    samples: int                  # per-channel samples after conversion (44.1 kHz)
    converted: bool


@dataclass
class CueTrack:
    number: int
    file: str = ""
    title: str = ""
    performer: str = ""
    isrc: str = ""
    index01: str = ""
    pregap: str = ""

    def pregap_frames(self) -> int | None:
        """PREGAP mm:ss:ff in CD frames; None when absent/invalid."""
        if not self.pregap:
            return None
        parts = self.pregap.split(":")
        if len(parts) != 3:
            return None
        try:
            minutes, seconds, frames = (int(p) for p in parts)
        except ValueError:
            return None
        if not (0 <= seconds < 60 and 0 <= frames < 75):
            return None
        return minutes * 4500 + seconds * 75 + frames


@dataclass
class CueMeta:
    path: Path
    title: str = ""
    performer: str = ""
    date: str = ""
    genre: str = ""
    catalog: str = ""
    tracks: list[CueTrack] = field(default_factory=list)


def _cue_value(text: str) -> str:
    value = text.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1].replace('""', '"')
    return value.strip()


def read_cue(path: Path) -> CueMeta:
    """Read metadata and track order from a CUE (whipper format).

    The audio layout is still built from the FLACs and --gap/--tail; the
    CUE only provides titles, artists, ISRCs, catalog and order.
    """
    path = path.expanduser().resolve()
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="latin-1", errors="replace")
    meta = CueMeta(path=path)
    current_file = ""
    track: CueTrack | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("REM DATE "):
            meta.date = line[len("REM DATE "):].strip()
            continue
        if upper.startswith("REM GENRE "):
            meta.genre = line[len("REM GENRE "):].strip()
            continue
        if upper.startswith("CATALOG "):
            meta.catalog = _cue_value(line[len("CATALOG "):])
            continue
        if upper.startswith("FILE "):
            rest = line[len("FILE "):]
            if rest.startswith('"'):
                end = rest.find('"', 1)
                current_file = rest[1:end] if end > 0 else rest[1:]
            else:
                current_file = rest.split()[0]
            continue
        if upper.startswith("TRACK "):
            parts = line.split()
            try:
                number = int(parts[1])
            except (IndexError, ValueError):
                raise Flac2CdError(f"{path.name}: invalid TRACK line: {line!r}")
            track = CueTrack(number=number, file=current_file)
            meta.tracks.append(track)
            continue
        if upper.startswith("TITLE "):
            value = _cue_value(line[len("TITLE "):])
            if track is None:
                meta.title = value
            else:
                track.title = value
            continue
        if upper.startswith("PERFORMER "):
            value = _cue_value(line[len("PERFORMER "):])
            if track is None:
                meta.performer = value
            else:
                track.performer = value
            continue
        if upper.startswith("ISRC ") and track is not None:
            track.isrc = _cue_value(line[len("ISRC "):]).upper()
            continue
        if upper.startswith("PREGAP ") and track is not None:
            track.pregap = line[len("PREGAP "):].strip()
            continue
        if upper.startswith("INDEX 01 ") and track is not None:
            track.index01 = line[len("INDEX 01 "):].strip()
    if not meta.tracks:
        raise Flac2CdError(f"{path.name}: no TRACK entries found in CUE")
    for t in meta.tracks:
        if t.index01 and t.index01 != "00:00:00":
            print(
                f"warning: CUE has INDEX 01 {t.index01} on track {t.number}; "
                "the layout is built from FLAC sizes and --gap/--tail",
                file=sys.stderr,
            )
            break
    return meta


def files_from_cue(meta: CueMeta, files: Sequence[Path]) -> list[Path]:
    """Use the CUE order/files when each track points to a valid FLAC."""
    cue_files: list[Path] = []
    for t in meta.tracks:
        if not t.file:
            return list(files)
        candidate = (meta.path.parent / t.file).expanduser().resolve()
        if not candidate.is_file():
            return list(files)
        cue_files.append(candidate)
    if len(cue_files) != len(files):
        return list(files)
    if len(set(cue_files)) != len(cue_files):
        # single image or repeated files: keep the given order
        return list(files)
    if set(cue_files) != set(files):
        print(
            "warning: CUE files are not exactly the given FLACs; "
            "using the CUE order",
            file=sys.stderr,
        )
    return cue_files


@dataclass
class TrackInfo:
    index: int
    path: Path                    # original file
    effective_path: Path          # original or converted FLAC used in the WAV
    title: str
    artist: str
    samples: int                  # per-channel samples at 44.1 kHz
    frames: int
    pad_samples: int
    start_frame: int
    tags: dict[str, str] = field(default_factory=dict)
    isrc: str = ""
    source_rate: int = 0
    source_channels: int = 0
    source_bps: int = 0
    source_samples: int = 0
    converted: bool = False

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "file": str(self.path),
            "effective_file": str(self.effective_path),
            "converted": self.converted,
            "source_format": {
                "sample_rate": self.source_rate,
                "channels": self.source_channels,
                "bits": self.source_bps,
                "samples_per_channel": self.source_samples,
            },
            "title": self.title,
            "artist": self.artist,
            "isrc": self.isrc,
            "samples_per_channel": self.samples,
            "frames": self.frames,
            "padding_samples": self.pad_samples,
            "start_frame": self.start_frame,
            "start_time": cue_time(self.start_frame),
            "tags": self.tags,
        }


@dataclass
class AlbumInfo:
    title: str
    artist: str
    date: str
    genre: str
    upc: str
    tracks: list[TrackInfo]
    lead_frames: int
    gap_frames: int
    tail_frames: int
    shift_samples: int
    total_frames: int

    @property
    def disc_frames(self) -> int:
        # cdrdao starts the disc at track 1's INDEX 01 (after the WAV lead-in).
        return self.total_frames - self.lead_frames

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "artist": self.artist,
            "date": self.date,
            "genre": self.genre,
            "upc": self.upc,
            "lead_frames": self.lead_frames,
            "gap_frames": self.gap_frames,
            "tail_frames": self.tail_frames,
            "shift_samples": self.shift_samples,
            "total_frames_wav_cd": self.total_frames,
            "total_pcm_samples_per_channel": self.total_frames * FRAME_SAMPLES,
            "total_frames_disc": self.disc_frames,
            "duration_wav_seconds": self.total_frames / FRAMES_PER_SECOND,
            "duration_disc_seconds": self.disc_frames / FRAMES_PER_SECOND,
            "tracks": [t.to_dict() for t in self.tracks],
        }


@dataclass
class BuildResult:
    album: AlbumInfo
    out_dir: Path
    wav: Path
    cue: Path
    toc: Path
    manifest: Path
    verify_paths: list[Path]


def read_flac_info(path: Path) -> tuple[int, int, int, int, dict[str, str]]:
    proc = run([
        "metaflac",
        "--show-sample-rate",
        "--show-channels",
        "--show-bps",
        "--show-total-samples",
        str(path),
    ])
    try:
        values = [int(x) for x in proc.stdout.split()]
    except ValueError as exc:
        raise Flac2CdError(f"could not parse metaflac output for {path}") from exc
    if len(values) != 4:
        raise Flac2CdError(f"could not read parameters of {path}")
    rate, channels, bps, samples = values

    tags: dict[str, str] = {}
    tags_proc = run(["metaflac", "--export-tags-to=-", str(path)])
    for line in tags_proc.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            tags.setdefault(key.strip().upper(), value.strip())
    return rate, channels, bps, samples, tags


def expand_inputs(items: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    for item in items:
        path = Path(item).expanduser()
        if path.is_dir():
            found = sorted(
                (p for p in path.iterdir()
                 if p.is_file() and p.suffix.lower() == ".flac"
                 and not p.name.startswith("._")),
                key=lambda p: natural_key(p.name),
            )
            if not found:
                raise Flac2CdError(f"no .flac found in {path}")
            files.extend(found)
        elif path.suffix.lower() in {".m3u", ".m3u8"}:
            base = path.parent
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                entry = Path(line).expanduser()
                if not entry.is_absolute():
                    entry = base / entry
                files.append(entry)
        else:
            files.append(path)

    result: list[Path] = []
    for path in files:
        path = path.resolve()
        if not path.is_file():
            raise Flac2CdError(f"file not found: {path}")
        if path.suffix.lower() != ".flac":
            raise Flac2CdError(f"not FLAC: {path}")
        result.append(path)
    if not result:
        raise Flac2CdError("no tracks given")
    if len(result) > 99:
        raise Flac2CdError("audio CD supports at most 99 tracks")
    return result


# ---------------------------------------------------------------------------
# format validation and CD-DA conversion with sox
# ---------------------------------------------------------------------------

SOX_QUALITY_FLAGS = {
    "high": "-h",
    "very-high": "-v",
    "ultra": "-u",
}


@lru_cache(maxsize=None)
def sox_rate_help() -> str:
    proc = run(["sox", "--help-effect", "rate"], check=False)
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def sox_rate_flag(quality: str) -> str:
    help_text = sox_rate_help()
    has_ultra = re.search(r"(?<!\S)-u(?!\S)", help_text) is not None
    if quality == "auto":
        return "-u" if has_ultra else "-v"
    if quality == "ultra" and not has_ultra:
        raise Flac2CdError(
            "this sox does not support rate -u (ultra); use --sox-quality auto or very-high"
        )
    return SOX_QUALITY_FLAGS[quality]


def convert_to_cd(
    src: Path,
    dst: Path,
    *,
    rate: int,
    channels: int,
    bps: int,
    quality: str,
) -> list[str]:
    """Convert src to 44.1 kHz / 16-bit / stereo FLAC with sox.

    Resampling uses rate -u (ultra) when available (or -v), linear-phase;
    when resampling or bit-depth reduction happens, applies TPDF dither
    with noise shaping (dither -s).
    """
    effects: list[str] = []
    if rate != SAMPLE_RATE:
        effects += ["rate", sox_rate_flag(quality)]
    if channels == 1:
        # duplicate mono into both channels, amplitude unchanged
        effects += ["remix", "1", "1"]
    if (rate != SAMPLE_RATE) or (bps > 16):
        # quantization to 16 bits: TPDF + noise shaping (Shibata)
        effects += ["dither", "-s"]

    cmd = [
        # -D: disable automatic dither (applied explicitly);
        # -R: fixed seed -> deterministic, verifiable dither.
        "sox", "-D", "-R", str(src),
        "-b", "16", "-r", str(SAMPLE_RATE), "-c", "2",
        str(dst),
        *effects,
    ]
    run(cmd)
    return effects


def prepare_source_track(
    path: Path,
    index: int,
    converted_dir: Path,
    *,
    no_convert: bool,
    sox_quality: str,
) -> SourceTrack:
    rate, channels, bps, samples, tags = read_flac_info(path)
    if samples <= 0:
        raise Flac2CdError(f"{path.name}: FLAC without samples")

    needs_conversion = (rate != SAMPLE_RATE) or (channels != 2) or (bps != 16)
    if not needs_conversion:
        return SourceTrack(
            index=index, source_path=path, effective_path=path, tags=tags,
            source_rate=rate, source_channels=channels, source_bps=bps,
            source_samples=samples, samples=samples, converted=False,
        )

    if no_convert:
        raise Flac2CdError(
            f"{path.name}: {rate} Hz, {bps} bits, {channels} channel(s); "
            "not 44100 Hz/16-bit/stereo and --no-convert was used"
        )
    if channels > 2:
        raise Flac2CdError(
            f"{path.name}: {channels} channels; only mono or stereo supported. "
            "Downmix manually before burning."
        )

    require_tools("sox")
    converted_dir.mkdir(parents=True, exist_ok=True)
    dst = converted_dir / f"{index:02d}.flac"
    effects = convert_to_cd(
        path, dst, rate=rate, channels=channels, bps=bps, quality=sox_quality,
    )
    cr, cc, cb, cs, _ = read_flac_info(dst)
    if (cr, cc, cb) != (SAMPLE_RATE, 2, 16) or cs <= 0:
        raise Flac2CdError(
            f"conversion of {path.name} did not produce 44100 Hz/16-bit/stereo "
            f"(result: {cr} Hz, {cb} bits, {cc} channels)"
        )
    print(
        f"converting track {index:02d}: {path.name} "
        f"({rate} Hz, {bps} bits, {channels} channels) -> "
        f"44100 Hz, 16 bits, 2 channels "
        f"[{', '.join(effects) if effects else 'sox'}]"
    )
    return SourceTrack(
        index=index, source_path=path, effective_path=dst, tags=tags,
        source_rate=rate, source_channels=channels, source_bps=bps,
        source_samples=samples, samples=cs, converted=True,
    )


# ---------------------------------------------------------------------------
# WAV / CUE / TOC assembly
# ---------------------------------------------------------------------------

class ShiftedWavWriter:
    """Write PCM shifted by `shift` stereo samples (per channel), shift >= 0.

    new[n] = old[n - shift]. For shift > 0, `shift` silence samples are
    inserted at the start and the last `shift` samples are dropped (they
    should be silence; see the auto-pad logic in build_album).
    """

    def __init__(self, wav: wave.Wave_write, total_frames: int, shift: int):
        self.wav = wav
        self.total = total_frames
        self.shift = shift
        self.src_pos = 0
        self.out_pos = 0
        if shift > 0:
            self._write_zeros(shift)

    def _write_zeros(self, frames: int) -> None:
        chunk = 1 << 16
        while frames > 0:
            n = min(frames, chunk)
            self.wav.writeframesraw(b"\x00" * (n * 4))
            self.out_pos += n
            frames -= n

    def write_source(self, data: bytes) -> None:
        if len(data) % 4:
            raise Flac2CdError("unaligned PCM block")
        n = len(data) // 4
        start, end = self.src_pos, self.src_pos + n
        emit_end = min(end, self.total - self.shift)
        if emit_end > start:
            size = (emit_end - start) * 4
            self.wav.writeframesraw(data[:size])
            self.out_pos += emit_end - start
        self.src_pos = end

    def finish(self) -> None:
        if self.src_pos != self.total:
            raise Flac2CdError(
                f"incomplete stream: {self.src_pos} frames, expected {self.total}"
            )
        if self.out_pos != self.total:
            raise Flac2CdError(
                f"incomplete shifted stream: {self.out_pos} frames, expected {self.total}"
            )


def feed_flac(path: Path, writer: ShiftedWavWriter, expected_samples: int) -> None:
    proc = subprocess.Popen(
        [
            "flac", "-d", "-c", "--silent",
            "--force-raw-format", "--endian=little", "--sign=signed",
            str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    buf = b""
    total_bytes = 0
    try:
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            total_bytes += len(chunk)
            buf += chunk
            aligned = len(buf) - (len(buf) % 4)
            if aligned:
                writer.write_source(buf[:aligned])
                buf = buf[aligned:]
        stderr = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
        rc = proc.wait()
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    if rc != 0:
        raise Flac2CdError(f"decode failed for {path}\n{stderr}")
    if buf:
        raise Flac2CdError(f"truncated PCM while decoding {path}")
    if total_bytes != expected_samples * 4:
        raise Flac2CdError(
            f"{path}: decoded {total_bytes // 4} samples, "
            f"metaflac reported {expected_samples}"
        )


def last_samples_silent(path: Path, count: int) -> bool:
    """True if the last `count` stereo samples of the FLAC are all zeros.

    Decodes the whole file (fast) and inspects only the tail; on any
    failure, assumes non-silent (conservative: auto-pad applies).
    """
    try:
        import numpy as np
        proc = subprocess.run(
            [
                "flac", "-d", "-c", "--silent",
                "--force-raw-format", "--endian=little", "--sign=signed",
                str(path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            return False
        data = np.frombuffer(proc.stdout, dtype="<i2")
        tail = data[-count * 2:] if count * 2 <= data.size else data
        return bool(np.all(tail == 0))
    except Exception:
        return False


def build_album(
    files: Sequence[Path],
    *,
    out_dir: Path,
    shift_samples: int,
    gap_seconds: float,
    title: str | None,
    artist: str | None,
    date: str | None,
    genre: str | None,
    upc: str | None,
    no_convert: bool = False,
    sox_quality: str = "auto",
    tail_seconds: float | None = 0.0,
    auto_pad: bool = True,
    cue_meta: CueMeta | None = None,
) -> BuildResult:
    require_tools("flac", "metaflac", "cue2toc", "cdrdao")

    gap_frames = seconds_to_frames(gap_seconds)
    if gap_frames < 0:
        raise Flac2CdError("--gap cannot be negative")
    lead_frames = DEFAULT_GAP_FRAMES
    inter_gap_frames = gap_frames
    if cue_meta and cue_meta.tracks:
        pregaps = [t.pregap_frames() for t in cue_meta.tracks]
        if any(p is not None for p in pregaps):
            # EAC-style CUE: each file holds the track audio plus the next
            # PREGAP appended at its end, so the files are laid out
            # contiguously and the first PREGAP becomes lead-in silence
            # before track 1. The generated CUE emits it as a PREGAP line:
            # cue2toc then places track 1's INDEX 01 at 150 + pregap on the
            # disc (without the line it normalizes track 1 to 150 and the
            # whole disc shifts by the pregap length).
            if pregaps[0] is not None:
                lead_frames += pregaps[0]
            inter_gap_frames = 0
    lead_samples = lead_frames * FRAME_SAMPLES
    gap_samples = inter_gap_frames * FRAME_SAMPLES
    if shift_samples < 0:
        raise Flac2CdError(
            "this version only accepts shift >= 0 (delay the audio). "
            "Negative offsets would also require shifting the CUE INDEXes."
        )
    if shift_samples > lead_samples:
        raise Flac2CdError(
            f"--shift {shift_samples} samples is larger than the initial silence "
            f"of {lead_samples} samples ({lead_frames} CD frames); reduce the shift"
        )
    # On a gapless CD (or gap smaller than the shift), the samples that "spill
    # over" from one track land at the start of the next; the reader's offset
    # recovers them. Only the end of the disc needs padding/overread.

    out_dir.mkdir(parents=True, exist_ok=True)
    converted_dir = out_dir / "converted"
    if converted_dir.exists():
        shutil.rmtree(converted_dir)

    source_tracks: list[SourceTrack] = []
    for i, path in enumerate(files, 1):
        source_tracks.append(prepare_source_track(
            path, i, converted_dir,
            no_convert=no_convert, sox_quality=sox_quality,
        ))

    first_tags = source_tracks[0].tags
    cue_title = cue_meta.title if cue_meta else ""
    cue_artist = cue_meta.performer if cue_meta else ""
    album_title = title or cue_title or first_tags.get("ALBUM") or files[0].parent.name
    album_artist = (
        artist
        or cue_artist
        or first_tags.get("ALBUMARTIST")
        or first_tags.get("ARTIST")
        or "Unknown Artist"
    )
    if date is not None:
        album_date = date
    elif cue_meta and cue_meta.date:
        album_date = cue_meta.date
    else:
        album_date = first_tags.get("DATE", "")
    if genre is not None:
        album_genre = genre
    elif cue_meta and cue_meta.genre:
        album_genre = cue_meta.genre
    else:
        album_genre = first_tags.get("GENRE", "")
    album_upc = (
        upc
        or (cue_meta.catalog if cue_meta else "")
        or first_tags.get("UPC")
        or first_tags.get("BARCODE")
        or ""
    )

    tracks: list[TrackInfo] = []
    pos = lead_frames
    for i, source in enumerate(source_tracks, 1):
        samples = source.samples
        frames = (samples + FRAME_SAMPLES - 1) // FRAME_SAMPLES
        pad = frames * FRAME_SAMPLES - samples
        cue_track = (
            cue_meta.tracks[i - 1]
            if cue_meta and i <= len(cue_meta.tracks) else None
        )
        track_title = (
            (cue_track.title if cue_track else "")
            or source.tags.get("TITLE")
            or source.source_path.stem
        )
        track_artist = (
            (cue_track.performer if cue_track else "")
            or source.tags.get("ARTIST")
            or album_artist
        )
        track_isrc = (
            (cue_track.isrc if cue_track else "")
            or source.tags.get("ISRC", "")
        ).strip().upper()
        if track_isrc and not re.fullmatch(r"[A-Z0-9]{12}", track_isrc):
            print(f"warning: invalid ISRC on track {i}: {track_isrc!r}; ignored",
                  file=sys.stderr)
            track_isrc = ""
        tracks.append(TrackInfo(
            index=i,
            path=source.source_path,
            effective_path=source.effective_path,
            title=track_title,
            artist=track_artist,
            samples=samples,
            frames=frames,
            pad_samples=pad,
            start_frame=pos,
            tags=source.tags,
            isrc=track_isrc,
            source_rate=source.source_rate,
            source_channels=source.source_channels,
            source_bps=source.source_bps,
            source_samples=source.source_samples,
            converted=source.converted,
        ))
        pos += frames
        if i != len(source_tracks):
            pos += inter_gap_frames

    if tail_seconds is None:
        requested_tail_frames = gap_frames
    else:
        requested_tail_frames = seconds_to_frames(tail_seconds)
        if requested_tail_frames < 0:
            raise Flac2CdError("--tail cannot be negative")
    # A positive shift drops that many samples at the end of the WAV; a
    # tail >= shift (quantized to frames) makes the drop land on silence
    # instead of audio. auto_pad=False keeps the exact requested length
    # (useful for replicas with a TOC identical to the original).
    min_tail_frames = (
        (shift_samples + FRAME_SAMPLES - 1) // FRAME_SAMPLES if shift_samples > 0 else 0
    )
    auto_pad_applied = False
    silent_note = False
    tail_frames = requested_tail_frames
    if auto_pad and shift_samples > 0:
        # Only pad when the samples the shift would drop are not silence:
        # pressed-CD replicas (last track fading out) then keep the exact
        # TOC/length and still match AccurateRip.
        last = tracks[-1]
        uncovered = shift_samples - last.pad_samples
        drops_audio = uncovered > 0 and not last_samples_silent(
            last.effective_path, uncovered
        )
        if drops_audio:
            tail_frames = max(requested_tail_frames, min_tail_frames)
            auto_pad_applied = tail_frames > requested_tail_frames
        elif shift_samples > tail_frames * FRAME_SAMPLES:
            silent_note = True
            print(
                f"auto-pad: the last {shift_samples - tail_frames * FRAME_SAMPLES} "
                f"samples the shift would drop are silence; tail kept "
                f"({tail_frames} frame(s), exact TOC)",
                file=sys.stderr,
            )
    if auto_pad_applied:
        print(
            f"auto-pad: tail raised to {tail_frames} frame(s) "
            f"({tail_frames * FRAME_SAMPLES} samples) to absorb the "
            f"+{shift_samples} shift without dropping audio",
            file=sys.stderr,
        )
    tail_samples = tail_frames * FRAME_SAMPLES
    if shift_samples > tail_samples and not silent_note:
        print(
            f"warning: tail of {tail_samples} samples is smaller than the "
            f"shift of {shift_samples}; the last {shift_samples - tail_samples} "
            "audio samples will be dropped (use a larger --tail if they are not silence)",
            file=sys.stderr,
        )
    total_frames = pos + tail_frames
    total_pcm_frames = total_frames * FRAME_SAMPLES
    album = AlbumInfo(
        title=album_title,
        artist=album_artist,
        date=album_date,
        genre=album_genre,
        upc=album_upc,
        tracks=tracks,
        lead_frames=lead_frames,
        gap_frames=inter_gap_frames,
        tail_frames=tail_frames,
        shift_samples=shift_samples,
        total_frames=total_frames,
    )

    wav_path = out_dir / WAV_NAME
    cue_path = out_dir / CUE_NAME
    toc_path = out_dir / TOC_NAME

    # WAV PCM, shifted
    with wave.open(str(wav_path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        # total_pcm_frames = per-channel samples (44.1 kHz), not CD frames
        writer = ShiftedWavWriter(wav, total_pcm_frames, shift_samples)

        writer.write_source(b"\x00" * (lead_samples * 4))
        for i, track in enumerate(tracks):
            feed_flac(track.effective_path, writer, track.samples)
            if track.pad_samples:
                writer.write_source(b"\x00" * (track.pad_samples * 4))
            if i != len(tracks) - 1:
                writer.write_source(b"\x00" * (gap_samples * 4))
        writer.write_source(b"\x00" * (tail_frames * FRAME_SAMPLES * 4))
        writer.finish()

    # CUE in UTF-8: cue2toc copies the bytes and cdrdao expects UTF-8 input,
    # converting to ISO-8859-1 for CD-TEXT (Latin-1 accents are preserved).
    lines: list[str] = []
    if album.date:
        lines.append(f"REM DATE {cue_text(album.date, field_name='date')}")
    if album.genre:
        lines.append(f"REM GENRE {cue_text(album.genre, field_name='genre')}")
    if album.upc:
        if re.fullmatch(r"\d{13}", album.upc):
            lines.append(f"CATALOG {album.upc}")
        else:
            print(f"warning: UPC/EAN ignored (not 13 digits): {album.upc}", file=sys.stderr)
    lines.append(f'TITLE "{cue_text(album.title, field_name="album title")}"')
    lines.append(f'PERFORMER "{cue_text(album.artist, field_name="album artist")}"')
    lines.append(f'FILE "{WAV_NAME}" WAVE')
    # EAC-style pregap: cue2toc needs the PREGAP line to place track 1's
    # INDEX 01 at 150 + pregap; without it, track 1 is normalized to 150 and
    # the whole disc shifts by the pregap length.
    pregap1 = 0
    if cue_meta and cue_meta.tracks:
        pregap1 = cue_meta.tracks[0].pregap_frames() or 0
    for track in tracks:
        lines.append(f"  TRACK {track.index:02d} AUDIO")
        lines.append(f'    TITLE "{cue_text(track.title, field_name=f"track {track.index} title")}"')
        lines.append(f'    PERFORMER "{cue_text(track.artist, field_name=f"track {track.index} artist")}"')
        if track.isrc:
            lines.append(f"    ISRC {track.isrc}")
        if track.index == 1 and pregap1:
            lines.append(f"    PREGAP {cue_time(pregap1)}")
        lines.append(f"    INDEX 01 {cue_time(track.start_frame)}")
    cue_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    run(["cue2toc", CUE_NAME, "-o", TOC_NAME], cwd=out_dir)
    # Validate the TOC without touching the device.
    run(["cdrdao", "show-toc", TOC_NAME], cwd=out_dir)

    manifest_path = out_dir / MANIFEST_NAME
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "album": album.to_dict(),
        "artifacts": {
            "wav": str(wav_path),
            "cue": str(cue_path),
            "toc": str(toc_path),
            "converted_dir": str(converted_dir) if any(t.converted for t in tracks) else None,
        },
        "notes": [
            "The WAV has 2 s of silence before track 1; cdrdao starts the disc at INDEX 01.",
            "A positive shift (stereo samples at 44.1 kHz) inserts silence at the start and drops the same number of samples at the end.",
            *(
                [
                    f"auto-pad: tail raised to {tail_frames} frame(s) to absorb "
                    "the shift without dropping audio (--no-auto-pad disables it)."
                ]
                if auto_pad_applied else []
            ),
            "CD-TEXT comes from the CUE (cue2toc -> TOC).",
        ],
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return BuildResult(
        album=album,
        out_dir=out_dir,
        wav=wav_path,
        cue=cue_path,
        toc=toc_path,
        manifest=manifest_path,
        verify_paths=[source.effective_path for source in source_tracks],
    )


def print_build_summary(result: BuildResult) -> None:
    album = result.album
    print()
    print(f"Album   : {album.title} — {album.artist}")
    if album.date:
        print(f"Date    : {album.date}")
    print(f"Tracks  : {len(album.tracks)}")
    print(f"Duration: {fmt_duration(album.disc_frames)} on CD "
          f"({album.disc_frames} frames; WAV: {fmt_duration(album.total_frames)})")
    print(f"Shift   : {album.shift_samples:+d} stereo samples (per channel) "
          f"= {album.shift_samples / SAMPLE_RATE * 1000:.3f} ms")
    print(f"Gaps    : {album.gap_frames / FRAMES_PER_SECOND:.3f} s between tracks; "
          f"lead {album.lead_frames / FRAMES_PER_SECOND:.3f} s; "
          f"tail {album.tail_frames / FRAMES_PER_SECOND:.3f} s")
    print()
    print("track  start        duration    frames")
    for track in album.tracks:
        print(f"{track.index:5d}  {cue_time(track.start_frame):>10s}  "
              f"{fmt_duration(track.frames):>10s}  {track.frames:8d}")
    print()
    print(f"WAV : {result.wav}")
    print(f"CUE : {result.cue}")
    print(f"TOC : {result.toc}")
    print(f"JSON: {result.manifest}")
    converted = [t for t in album.tracks if t.converted]
    if converted:
        print(f"Converted to CD-DA via sox: {len(converted)} track(s) "
              f"(details in the manifest)")
    if album.shift_samples == 0:
        print("\nWarning: shift 0. If your drive/ripper have offsets, measure "
              "them with `accuburn verify` and pass the result as --shift.")


# ---------------------------------------------------------------------------
# device / burning
# ---------------------------------------------------------------------------

def disk_info(device: str) -> tuple[dict[str, str], str]:
    proc = run(["cdrdao", "disk-info", "--device", device], check=False)
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    info: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            info[key.strip()] = value.strip()
    return info, text


def media_is_empty(info: dict[str, str]) -> bool:
    # cdrdao disk-info prints English keys ("CD-R empty", "CD-RW empty").
    return info.get("CD-R empty") == "yes" or info.get("CD-RW empty") == "yes"


def ensure_media(device: str) -> tuple[dict[str, str], bool, bool]:
    info, text = disk_info(device)
    if not info:
        raise Flac2CdError(f"could not read the media in {device}:\n{text}")
    is_cdrw = info.get("CD-RW") == "yes"
    empty = media_is_empty(info)
    return info, is_cdrw, empty


def media_present(device: str) -> bool:
    """True when a readable disc is in the drive (cdrdao reports emptiness)."""
    proc = run(["cdrdao", "disk-info", "--device", device], check=False)
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return "CD-R empty" in text or "CD-RW empty" in text


def eject_media(device: str) -> None:
    run(["eject", device], check=False)


# SMBIOS chassis types 08h Portable, 09h Laptop, 0Ah Notebook, 0Eh Sub Notebook.
LAPTOP_CHASSIS_TYPES = {8, 9, 10, 14}


def is_laptop() -> bool:
    """True on a laptop chassis; unreadable DMI is treated as not a laptop."""
    try:
        value = int(Path("/sys/class/dmi/id/chassis_type").read_text().strip())
    except (OSError, ValueError):
        return False
    return value in LAPTOP_CHASSIS_TYPES


def cooldown_wait(device: str, open_tray: bool, speed: int | None,
                  is_cdrw: bool) -> None:
    """Pause after the burn before the verify rip (drive cooldown).

    5 minutes on laptop chassis (no tray eject; laptop drives often cannot
    close the tray themselves) or for CD-RW media written above 4X;
    otherwise 3 minutes. With open_tray the tray is ejected during the
    pause and closed again before the rip, waiting until the disc is
    readable.
    """
    if is_laptop():
        print("\nWaiting 5 minutes after the burn before verifying "
              "(laptop drive cooldown)...")
        time.sleep(300)
        return
    minutes = 5 if (is_cdrw and speed is not None and speed > 4) else 3
    if open_tray:
        print(f"\nWaiting {minutes} minutes after the burn before verifying "
              "(letting the drive cool down; tray open)...")
        eject_media(device)
        time.sleep(minutes * 60)
        print("Closing the tray...")
        run(["eject", "-t", device], check=False)
        for _ in range(30):
            if media_present(device):
                break
            time.sleep(2)
    else:
        print(f"\nWaiting {minutes} minutes after the burn before verifying "
              "(letting the drive cool down)...")
        time.sleep(minutes * 60)


def lowest_media_speed(device: str) -> int | None:
    """Lowest CD write speed available for this media on this drive.

    cdrdao 1.2.6 does not expose per-media speeds, so fall back to the drive's
    speed list from `cdrecord -prcap` (cdrdao's OPC still clamps to the media).
    """
    proc = run(["cdrdao", "disk-info", "--device", device], check=False)
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    for line in text.splitlines():
        if "supported write speeds" in line.lower():
            speeds = [int(s) for s in re.findall(r"(\d+)\s*X", line, re.IGNORECASE)]
            if speeds:
                return min(speeds)
    proc = run(["cdrecord", "-prcap", f"dev={device}"], check=False)
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    speeds = [
        int(m) for m in re.findall(r"Write speed #\s*\d+:.*?CD\s+(\d+)x", text)
    ]
    return min(speeds) if speeds else None


def blank_media(device: str, mode: str, speed: int | None) -> None:
    cmd = ["cdrdao", "blank", "--device", device, "--blank-mode", mode]
    if speed is not None:
        cmd += ["--speed", str(speed)]
    run_stream(cmd)
    time.sleep(2)


def burn_toc(device: str, toc: Path, speed: int | None,
             *, overburn: bool = False) -> None:
    cmd = ["cdrdao", "write", "--device", device, "-v", "2"]
    if speed is not None:
        cmd += ["--speed", str(speed)]
    if overburn:
        cmd.append("--overburn")
    # The TOC references "album.wav" relatively; cdrdao resolves AUDIOFILE
    # against the working directory, not the TOC's directory.
    cmd.append(toc.name)
    run_stream(cmd, cwd=toc.parent)


def confirm_blank(device: str, info: dict[str, str]) -> None:
    if not sys.stdin.isatty():
        raise Flac2CdError(
            "the media is not empty; use --yes to authorize the blank "
            "or --blank no to abort"
        )
    capacity = info.get("Total Capacity", "?")
    answer = input(
        f"The media in {device} is not empty ({capacity}).\n"
        "Erase the whole CD-RW? [y/N] "
    ).strip().lower()
    if answer not in {"y", "yes", "s", "sim"}:
        raise Flac2CdError("canceled by user")


# ---------------------------------------------------------------------------
# verification (rip vs source)
# ---------------------------------------------------------------------------

def decode_flac(path: Path):
    import numpy as np
    raw = subprocess.check_output([
        "flac", "-d", "-c", "--silent",
        "--force-raw-format", "--endian=little", "--sign=signed",
        str(path),
    ])
    return np.frombuffer(raw, dtype="<i2").reshape(-1, 2)


def correlate_valid(a, b):
    """'valid' cross-correlation via FFT: c[p] = sum a[p+j] * b[j]."""
    import numpy as np
    n = len(a) + len(b) - 1
    nfft = 1 << (n - 1).bit_length()
    fa = np.fft.rfft(a, nfft)
    fb = np.fft.rfft(b[::-1], nfft)
    conv = np.fft.irfft(fa * fb, nfft)
    return conv[len(b) - 1:len(b) - 1 + len(a) - len(b) + 1]


def measure_shift(src, rip, *, search=4000, window=44100) -> int:
    """Measure k in per-channel samples, with rip[n] ~= src[n-k].

    Uses cross-correlation normalized by the energy of the rip window.
    Without normalization, a louder passage than the reference can score
    higher than the exact alignment (e.g. chorus/repetition) and report
    a false shift.
    """
    import numpy as np
    amp = np.abs(src.astype(np.int32)).max(axis=1)
    audio = np.flatnonzero(amp > 200)
    if len(audio) == 0:
        return 0
    start = max(0, int(audio[0]) - 1000)
    base = start + search
    if base + window > len(src):
        base = max(0, len(src) - window)
    width = min(window, len(src) - base)
    if width < 100:
        return 0
    ref = src[base:base + width].astype(np.float64).mean(axis=1)
    seg_end = min(len(rip), base + width + search)
    seg = rip[:seg_end].astype(np.float64).mean(axis=1)
    corr = correlate_valid(seg, ref)
    # energy of seg for each offset p (window seg[p:p+width])
    n = len(corr)
    cs = np.concatenate(([0.0], np.cumsum(seg * seg)))
    energy = cs[width:width + n] - cs[:n]
    ref_energy = float(np.dot(ref, ref))
    denom = np.sqrt(np.maximum(energy, 0.0) * ref_energy)
    ncc = np.zeros(n, dtype=np.float64)
    np.divide(corr, denom, out=ncc, where=denom > 0)
    peak = int(np.argmax(ncc))
    return peak - base


def compare_tracks(
    sources: Sequence[Path],
    rip_dir: Path,
    *,
    shift_samples: int,
) -> bool:
    try:
        import numpy as np
    except ImportError as exc:
        raise Flac2CdError("verification requires numpy") from exc

    rips = sorted(
        (p for p in rip_dir.glob("*.flac") if p.is_file()),
        key=lambda p: natural_key(p.name),
    )
    if len(rips) != len(sources):
        print(f"ERROR: {len(sources)} sources, {len(rips)} ripped tracks", file=sys.stderr)
        return False

    all_ok = True
    suggestions: list[int] = []
    for i, (src_path, rip_path) in enumerate(zip(sources, rips), 1):
        src = decode_flac(src_path)
        rip = decode_flac(rip_path)

        def score(kk: int):
            lo = max(0, -kk)
            hi = min(len(src), len(rip) - kk)
            if hi <= lo:
                return (10**18, 10**18)
            a = src[lo:hi]
            b = rip[lo + kk:hi + kk]
            mism = int(np.count_nonzero(a != b))
            if mism:
                diff = int(np.abs(a.astype(np.int32) - b.astype(np.int32)).max())
            else:
                diff = 0
            return (mism, diff)

        # Shortcut: if k=0 already matches bit for bit, no shift to measure.
        k = 0
        best_score = score(0)
        if best_score[0] != 0:
            k = measure_shift(src, rip)
            best_score = score(k)
            if best_score[0] != 0:
                best_k = k
                for cand in range(k - 3, k + 4):
                    if cand == k:
                        continue
                    s = score(cand)
                    if s < best_score:
                        best_k, best_score = cand, s
                k = best_k

        mism, maxdiff = best_score
        lo = max(0, -k)
        hi = min(len(src), len(rip) - k)
        tail = rip[hi + k:] if hi + k < len(rip) else rip[:0]
        tail_nz = int(np.count_nonzero(tail))
        complete = hi >= len(src)   # rip must cover the whole source
        ok = (k == 0 and mism == 0 and tail_nz == 0 and complete)
        if not ok:
            all_ok = False
        status = "OK" if ok else "DIFF"
        print(
            f"track {i:02d}: src={len(src):>10d} samples  "
            f"rip={len(rip):>10d}  k={k:+d}  mismatches={mism}  "
            f"max|diff|={maxdiff}  tail_nonzero={tail_nz}  {status}"
        )
        if k != 0 and mism == 0:
            suggestions.append(shift_samples - k)

    print()
    if all_ok:
        print("RESULT: PERFECT (zero offset, bit-exact copy)")
    else:
        print("RESULT: MISMATCH")
        if suggestions:
            from collections import Counter
            suggestion = Counter(suggestions).most_common(1)[0][0]
            print(
                f"Suggestion: reburn with --shift {suggestion:+d} "
                f"(current shift: {shift_samples:+d})."
            )
    return all_ok


def whipper_rip(device: str, rip_dir: Path) -> bool:
    require_tools("whipper")
    if rip_dir.exists():
        shutil.rmtree(rip_dir)
    rip_dir.mkdir(parents=True, exist_ok=True)
    # -U: do not fail without metadata; --cdr: allow CD-R/CD-RW.
    # The read offset used is whipper.conf's (not set here).
    cmd = [
        "whipper", "cd", "rip",
        "-U", "--cdr",
        "-O", str(rip_dir),
        "--track-template", "%t",
        "--disc-template", "disc",
    ]
    try:
        run_stream(cmd)
        return True
    except Flac2CdError as exc:
        # whipper writes the tracks and CUE before querying
        # AccurateRip/MusicBrainz; without network it can exit with an error
        # after ripping everything. Do not abort: the bit-compare against the
        # sources decides whether the rip is complete and exact.
        print(
            f"\nwarning: whipper exited with an error after ripping ({exc}); "
            "continuing with the bit-compare of the generated tracks...",
            file=sys.stderr,
        )
        return False


# ---------------------------------------------------------------------------
# offset detection
# ---------------------------------------------------------------------------

def whipper_read_offset() -> int | None:
    """read_offset configured in whipper, if any."""
    path = Path("~/.config/whipper/whipper.conf").expanduser()
    if not path.is_file():
        return None
    match = re.search(
        r"^\s*read_offset\s*=\s*(-?\d+)\s*$",
        path.read_text(encoding="utf-8", errors="replace"),
        re.MULTILINE,
    )
    return int(match.group(1)) if match else None


def drive_model(device: str) -> str | None:
    """Drive model from the cdrdao disk-info banner (works without media)."""
    proc = subprocess.run(
        ["cdrdao", "disk-info", "--device", device],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    for line in text.splitlines():
        if ":" in line and "Rev:" in line:
            model = line.split(":", 1)[1].split("Rev:")[0]
            return " ".join(model.split())
    return None


def accuraterip_drive_offset(model: str) -> int | None:
    """Offset for a drive model in the AccurateRip drive database (HTML table).

    Ties are broken by submission count (the table has occasional outliers).
    """
    import urllib.request
    from html.parser import HTMLParser

    class _TableParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows: list[list[str]] = []
            self._cur: list[str] | None = None
            self._cell: str | None = None

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self._cur = []
            elif tag == "td" and self._cur is not None:
                self._cell = ""

        def handle_data(self, data):
            if self._cell is not None:
                self._cell += data

        def handle_endtag(self, tag):
            if tag == "td" and self._cell is not None:
                self._cur.append(self._cell.strip())
                self._cell = None
            elif tag == "tr" and self._cur is not None:
                self.rows.append(self._cur)
                self._cur = None

    req = urllib.request.Request(
        "https://www.accuraterip.com/driveoffsets.htm",
        headers={"User-Agent": "accuburn/0.1"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        page = resp.read().decode("windows-1252", "replace")
    parser = _TableParser()
    parser.feed(page)

    want = re.sub(r"\s+", " ", re.sub(r"\s*-\s*", " ", model)).upper().strip()
    best: tuple[int, int] | None = None  # (submissions, offset)
    for row in parser.rows:
        if len(row) < 3:
            continue
        name = re.sub(r"\s+", " ", re.sub(r"\s*-\s*", " ", row[0])).upper().strip()
        if not name or not (name in want or want in name):
            continue
        try:
            offset = int(row[1].lstrip("+"))
            submissions = int(row[2])
        except ValueError:
            continue  # "[Purged]" or malformed
        if best is None or submissions > best[0]:
            best = (submissions, offset)
    return best[1] if best else None


def resolve_shift(device: str, shift: int | None) -> int:
    """Resolve the burn shift: explicit value, whipper config, then AR database."""
    if shift is not None:
        return shift
    offset = whipper_read_offset()
    if offset is not None:
        print(f"Using offset {offset} from whipper config. "
              f"To set it manually, use --shift {offset}.")
        return offset
    model = drive_model(device)
    if model:
        try:
            offset = accuraterip_drive_offset(model)
        except Exception as exc:
            raise Flac2CdError(f"AccurateRip drive database lookup failed: {exc}") from exc
        if offset is not None:
            print(f"Using offset {offset} from the AccurateRip drive database. "
                  f"To set it manually, use --shift {offset}.")
            return offset
    raise Flac2CdError(
        "could not detect the write offset; configure whipper's read_offset "
        "or pass --shift manually"
    )


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def add_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("files", nargs="+", metavar="FLAC|DIR|M3U",
                        help="FLACs in the desired order, a directory or an .m3u playlist")
    parser.add_argument("--shift", type=int, default=None, metavar="SAMPLES",
                        help="delay in stereo samples per 44.1 kHz channel "
                             "(default: auto-detect from whipper config, then "
                             "the AccurateRip drive database)")
    parser.add_argument("--gap", type=float, default=0.0, metavar="SEG",
                        help="silence between tracks, in seconds (default: 0 = gapless)")
    parser.add_argument("--tail", type=float, default=0.0, metavar="SEG",
                        help="silence after the last track, in seconds "
                             "(default: 0; with shift > 0 auto-pad adds the "
                             "minimum only when the dropped samples are not "
                             "silence, unless --no-auto-pad)")
    parser.add_argument("--no-auto-pad", action="store_true",
                        help="do not raise the tail automatically to absorb "
                             "the shift (useful for exact replicas, identical TOC)")
    parser.add_argument("--cue", metavar="FILE.cue",
                        help="use titles/artists/ISRCs/order from a rip CUE "
                             "(e.g. generated by whipper)")
    parser.add_argument("--title", help="album title (default: ALBUM tag)")
    parser.add_argument("--artist", help="album artist (default: ALBUMARTIST/ARTIST)")
    parser.add_argument("--date", help="album date (default: DATE tag)")
    parser.add_argument("--genre", help="genre (default: GENRE tag)")
    parser.add_argument("--upc", help="13-digit UPC/EAN (default: UPC/BARCODE tag)")
    parser.add_argument("--no-convert", action="store_true",
                        help="do not convert: abort if any track is not 44.1 kHz/16-bit/stereo")
    parser.add_argument("--sox-quality", choices=("auto", "high", "very-high", "ultra"),
                        default="ultra",
                        help="sox rate quality (default: ultra; auto = ultra if available, else very-high)")


def make_out_dir(path: str | None) -> Path:
    if path:
        return Path(path).expanduser().resolve()
    return (Path.cwd() / DEFAULT_OUT).resolve()


def cmd_build(args: argparse.Namespace) -> int:
    files = expand_inputs(args.files)
    cue_meta = read_cue(Path(args.cue)) if args.cue else None
    if cue_meta:
        files = files_from_cue(cue_meta, files)
    result = build_album(
        files,
        out_dir=make_out_dir(args.out),
        shift_samples=resolve_shift(DEFAULT_DEVICE, args.shift),
        gap_seconds=args.gap,
        title=args.title,
        artist=args.artist,
        date=args.date,
        genre=args.genre,
        upc=args.upc,
        no_convert=args.no_convert,
        sox_quality=args.sox_quality,
        tail_seconds=args.tail,
        auto_pad=not args.no_auto_pad,
        cue_meta=cue_meta,
    )
    print_build_summary(result)
    return 0


def artifacts_root(folder: str) -> Path:
    """Definitive artifact locations, independent of install location."""
    return Path.home() / "accuburn" / folder


def move_artifacts(out_dir: Path, result: BuildResult | None,
                   folder: str) -> Path | None:
    """Move the work dir to ~/accuburn/<folder>/<Album - Artist> [toc-hash]."""
    if result is None:
        return None
    import hashlib
    toc_bytes = result.toc.read_bytes() if result.toc.is_file() else b""
    digest = hashlib.sha256(toc_bytes).hexdigest()[:8]
    name = re.sub(r'[\\/:*?"<>\x00-\x1f]', "-",
                  f"{result.album.title} - {result.album.artist}")
    name = name.strip().strip(".")[:120] or "burn"
    root = artifacts_root(folder)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{name} [{digest}]"
    n = 2
    while target.exists():
        target = root / f"{name} [{digest}-{n}]"
        n += 1
    shutil.move(str(out_dir), str(target))
    return target


def musicbrainz_lookup(album: AlbumInfo) -> list[tuple[str, str, str, int]] | None:
    """MusicBrainz disc lookup; returns [(title, date, country, tracks)] or
    None when unavailable (no discid module / network)."""
    try:
        import discid
    except ImportError:
        return None
    offsets = [t.start_frame for t in album.tracks]
    try:
        disc = discid.put(1, len(offsets), album.total_frames, offsets)
    except Exception:
        return None
    req = urllib.request.Request(
        f"https://musicbrainz.org/ws/2/discid/{disc.id}?fmt=json",
        headers={"User-Agent": "accuburn/0.1 ( https://github.com/myghi63/accuburn )"},
    )
    data = None
    for _ in range(4):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return []  # MusicBrainz knows no disc with this layout
            time.sleep(3)
        except Exception:
            time.sleep(3)
    if data is None:
        return None
    out = []
    for r in data.get("releases", []):
        tracks = sum(m.get("track-count", 0) for m in r.get("media", []))
        out.append((r.get("title", "?"), r.get("date") or "",
                    r.get("country") or "", tracks))
    return out


def accuraterip_check(album: AlbumInfo,
                      verify_paths: Sequence[Path]) -> tuple[str, str]:
    """AccurateRip pre-check of the source FLACs.

    Returns (status, message) with status in match/mismatch/no-entry/skipped.
    Computes the same disc IDs whipper uses for the disc this album would
    produce; verified against whipper's table for a burned disc.
    """
    try:
        from whipper.program.arc import accuraterip_checksum
        from whipper.common.accurip import get_db_entry, EntryNotFound
        from whipper.extern.freedb import DiscID
    except ImportError:
        return ("skipped",
                "AccurateRip pre-check: whipper not installed; skipped.")

    # AccurateRip uses INDEX 00 positions (track 1 at 0) and the disc-frame
    # leadout; verified against whipper's table for a burned The Gathering.
    offsets = [t.start_frame - album.lead_frames for t in album.tracks]
    n = len(offsets)
    end = album.disc_frames
    disc_id1 = 0
    disc_id2 = 0
    for num, off in enumerate(offsets, 1):
        disc_id1 += off
        disc_id2 += (off or 1) * num
    disc_id1 += end
    disc_id2 += end * (n + 1)
    disc_id1 &= 0xFFFFFFFF
    disc_id2 &= 0xFFFFFFFF
    id1 = "%08x" % disc_id1
    id2 = "%08x" % disc_id2

    # CDDB disc id: INDEX 01 relative to track 1 plus the 150-frame delta
    # (whipper getCDDBValues); equals the absolute start_frame when the WAV
    # lead is the standard 150 frames.
    cd_offsets = [t.start_frame - album.lead_frames + DEFAULT_GAP_FRAMES
                  for t in album.tracks]
    leadout_seconds = end // FRAMES_PER_SECOND
    cddb = "%08x" % int(DiscID(cd_offsets, leadout_seconds, n, leadout_seconds))

    path = "%s/%s/%s/dBAR-%.3d-%s-%s-%s.bin" % (
        id1[-1], id1[-2], id1[-3], n, id1, id2, cddb,
    )
    import logging
    logger = logging.getLogger("whipper.common.accurip")
    prev_level = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        responses = get_db_entry(path)
    except EntryNotFound:
        logger.setLevel(prev_level)
        return ("no-entry",
                "\nAccurateRip pre-check: no database entry for this layout "
                "(custom TOC); skipping.")

    computed = [
        tuple("%08x" % c if c is not None else None
              for c in accuraterip_checksum(str(p), i + 1, n))
        for i, p in enumerate(verify_paths)
    ]
    best: tuple[int, int] | None = None  # (min confidence, index)
    for r in responses:
        if r.num_tracks != n:
            continue
        for version in (0, 1):
            if all(comp[version] is not None and comp[version] == r.checksums[i]
                   for i, comp in enumerate(computed)):
                conf = min(r.confidences)
                if best is None or conf > best[0]:
                    best = (conf, version)
    if best is None:
        return ("mismatch",
                "\nAccurateRip pre-check: sources do NOT match the database "
                "entry for this layout.")
    conf, version = best
    return ("match",
            f"\nAccurateRip pre-check: match on all {n} tracks "
            f"(v{version + 1}, confidence {conf} of "
            f"{max(r.confidences[i] for r in responses for i in range(n))}).")


def _confirm_continue(assume_yes: bool, reason: str,
                      question: str | None = None) -> bool:
    """Ask to continue; --yes assumes yes; non-tty aborts with guidance."""
    if assume_yes:
        print(f"Continuing (--yes): {reason}.")
        return True
    if not sys.stdin.isatty():
        raise Flac2CdError(
            f"{reason}; re-run interactively or pass --yes to continue anyway"
        )
    answer = input(f"{question or reason + '. Continue anyway?'} [y/N] ").strip().lower()
    return answer in {"y", "yes", "s", "sim"}


def precheck_disc(album: AlbumInfo, verify_paths: Sequence[Path],
                  assume_yes: bool) -> None:
    """Automatic pre-burn identification: MusicBrainz + AccurateRip.

    Shows the MusicBrainz releases for this layout and the AccurateRip
    verdict. If MusicBrainz recognizes the disc but the sources do not match
    AccurateRip, asks to continue (interactive; --yes assumes yes).
    """
    releases = musicbrainz_lookup(album)
    if releases is None:
        print("\nMusicBrainz unavailable.", file=sys.stderr)
        if not _confirm_continue(assume_yes,
                                 "MusicBrainz is unavailable; cannot verify "
                                 "the album against a real release"):
            raise Flac2CdError("canceled by user")
    elif releases:
        shown = "; ".join(
            f"{title} ({date}, {country})" if date or country else title
            for title, date, country, _ in releases[:3]
        )
        print(f"\nMusicBrainz: {shown} — {len(releases)} release(s).")
    else:
        print("\nMusicBrainz: no release matches this layout.")
        if not _confirm_continue(
            assume_yes,
            "MusicBrainz has no release matching this layout",
            question="Continue anyway?",
        ):
            raise Flac2CdError("canceled by user")

    status, message = accuraterip_check(album, verify_paths)
    print(message)

    if status == "mismatch" and releases:
        if not _confirm_continue(
            assume_yes,
            "the sources do not match AccurateRip for this recognized disc",
        ):
            raise Flac2CdError("canceled by user")


def cmd_burn(args: argparse.Namespace) -> int:
    files = expand_inputs(args.files)
    cue_meta = read_cue(Path(args.cue)) if args.cue else None
    if cue_meta:
        files = files_from_cue(cue_meta, files)
    require_tools("cdrdao", "cdrecord")
    verify = not args.no_verify
    if verify:
        require_tools("whipper")
        if whipper_read_offset() is None:
            raise Flac2CdError(
                "verification needs whipper with a configured read_offset; "
                "set it in ~/.config/whipper/whipper.conf or pass --no-verify"
            )

    explicit_out = args.out is not None
    if explicit_out:
        out_dir = Path(args.out).expanduser().resolve()
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        cache = cache / "accuburn"
        cache.mkdir(parents=True, exist_ok=True)
        out_dir = Path(tempfile.mkdtemp(prefix="burn-", dir=cache))

    success = False
    burn_started = False
    result: BuildResult | None = None
    try:
        result = build_album(
            files,
            out_dir=out_dir,
            shift_samples=resolve_shift(args.device, args.shift),
            gap_seconds=args.gap,
            title=args.title,
            artist=args.artist,
            date=args.date,
            genre=args.genre,
            upc=args.upc,
            no_convert=args.no_convert,
            sox_quality=args.sox_quality,
            tail_seconds=args.tail,
            auto_pad=not args.no_auto_pad,
            cue_meta=cue_meta,
        )
        print_build_summary(result)

        if not args.no_precheck:
            precheck_disc(result.album, result.verify_paths, args.yes)

        # From here on a disc is required: blanking, burning, verification.
        while True:
            if not media_present(args.device):
                print(f"No disc in {args.device}: insert a CD-R/CD-RW to "
                      "continue...")
                time.sleep(2)
                continue
            info, is_cdrw, empty = ensure_media(args.device)
            if empty:
                break
            if not is_cdrw:
                print("\nDisc with content that is not CD-RW; ejecting it.")
                print("Insert an empty CD-R or a CD-RW.")
                eject_media(args.device)
                time.sleep(2)
                continue
            break  # CD-RW with content: the blank flow below handles it

        speed = args.speed
        if speed is None:
            speed = lowest_media_speed(args.device)
            if speed is not None:
                print(f"\nUsing the lowest available speed ({speed}x) for this media.")
        info, is_cdrw, empty = ensure_media(args.device)
        if not empty:
            if args.blank == "no":
                raise Flac2CdError("the media is not empty and --blank=no was used")
            if not is_cdrw:
                raise Flac2CdError("the media is not CD-RW; cannot blank it")
            if not args.yes:
                confirm_blank(args.device, info)
            mode = "minimal" if args.blank == "auto" else args.blank
            print(f"\nBlanking CD-RW ({mode})...")
            blank_media(args.device, mode, speed)
            info, is_cdrw, empty = ensure_media(args.device)
            if not empty and mode == "minimal":
                print("Minimal blank was not enough; doing a full blank...")
                blank_media(args.device, "full", speed)
                info, is_cdrw, empty = ensure_media(args.device)
            if not empty:
                raise Flac2CdError("could not make the CD-RW empty")

        if args.overburn:
            print("\nOverburn enabled (cdrdao --overburn).")
        print(f"\nBurning to {args.device}...")
        burn_started = True
        burn_toc(args.device, result.toc, speed, overburn=args.overburn)

        if verify:
            cooldown_wait(args.device, args.open_tray, speed, is_cdrw)
            rip_dir = out_dir / "rip"
            print(f"\nRipping back to {rip_dir} (whipper)...")
            whipper_rip(args.device, rip_dir)
            print("\nComparing rip against the sources...")
            if not compare_tracks(result.verify_paths, rip_dir, shift_samples=args.shift):
                raise Flac2CdError(
                    "verification failed (incomplete rip, read error or "
                    "disc not bit-exact)"
                )

        success = True
        print("\nBurn completed successfully.")
        return 0
    finally:
        if success:
            if explicit_out:
                if result is not None:
                    print(f"Artifacts kept in: {out_dir}")
            elif args.keep:
                moved = move_artifacts(out_dir, result, "Kept")
                if moved is not None:
                    print(f"\nArtifacts kept in: {moved}")
                elif out_dir.exists():
                    shutil.rmtree(out_dir, ignore_errors=True)
            else:
                shutil.rmtree(out_dir, ignore_errors=True)
        elif not burn_started:
            # Failure before the burn: discard the work directory unless the
            # user asked to keep the artifacts.
            if explicit_out:
                print(f"\nArtifacts left in: {out_dir}")
            elif args.keep:
                moved = move_artifacts(out_dir, result, "Kept")
                if moved is not None:
                    print(f"\nArtifacts kept in: {moved}")
                elif out_dir.exists():
                    shutil.rmtree(out_dir, ignore_errors=True)
            else:
                shutil.rmtree(out_dir, ignore_errors=True)
        else:
            moved = move_artifacts(out_dir, result, "Failed")
            if moved is not None:
                print(f"\nFailure artifacts moved to: {moved}")
            elif out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)


def cmd_verify(args: argparse.Namespace) -> int:
    files = expand_inputs(args.files)
    rip_dir = Path(args.rip).expanduser().resolve()
    if not rip_dir.is_dir():
        raise Flac2CdError(f"rip directory not found: {rip_dir}")
    # The comparison is against the PCM that actually goes to the CD
    # (44.1 kHz/16-bit/stereo); if a source differs, convert it first.
    with tempfile.TemporaryDirectory(prefix="accuburn-verify-") as tmp:
        converted_dir = Path(tmp) / "converted"
        source_tracks = [
            prepare_source_track(
                path, i, converted_dir,
                no_convert=args.no_convert, sox_quality=args.sox_quality,
            )
            for i, path in enumerate(files, 1)
        ]
        ok = compare_tracks(
            [st.effective_path for st in source_tracks],
            rip_dir,
            shift_samples=args.shift,
        )
    return 0 if ok else 1


def cmd_info(args: argparse.Namespace) -> int:
    require_tools("cdrdao")
    commands = [
        ("cdrdao disk-info", ["cdrdao", "disk-info", "--device", args.device]),
        ("cdrecord -atip", ["cdrecord", "-atip", f"dev={args.device}"]),
        ("cdrecord -prcap", ["cdrecord", "-prcap", f"dev={args.device}"]),
    ]
    keywords = (
        "cd-r", "cd-rw", "speed", "manufacturer", "media", "capacity",
        "vendor", "model", "firmware", "write", "read", "atip", "empty",
        "toc", "session", "track", "supported", "current",
    )
    for label, cmd in commands:
        if shutil.which(cmd[0]) is None:
            print(f"== {label} ==\n(command not installed)\n")
            continue
        proc = run(cmd, check=False)
        text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        print(f"== {label} ==")
        if proc.returncode != 0:
            print(text)
        else:
            for line in text.splitlines():
                if any(k in line.lower() for k in keywords):
                    print(line)
        print()
    return 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="accuburn",
        description="Burn FLACs to audio CD with offset correction and CD-TEXT.",
    )
    parser.add_argument("--version", action="version", version="accuburn 0.1")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="assemble WAV/CUE/TOC without burning")
    add_build_options(p_build)
    p_build.add_argument("--out", metavar="DIR",
                         help=f"output directory (default: ./{DEFAULT_OUT})")
    p_build.set_defaults(func=cmd_build)

    p_burn = sub.add_parser("burn", help="assemble, blank if needed, burn, optionally verify")
    add_build_options(p_burn)
    p_burn.add_argument("--device", default=DEFAULT_DEVICE, help="default: /dev/sr0")
    p_burn.add_argument("--speed", type=int, help="burn speed (e.g. 4); default: automatic")
    p_burn.add_argument("--overburn", action="store_true",
                        help="allow exceeding the media's nominal capacity (cdrdao --overburn)")
    p_burn.add_argument("--blank", choices=("auto", "minimal", "full", "no"), default="auto",
                        help="CD-RW blanking (default: auto)")
    p_burn.add_argument("--no-precheck", action="store_true",
                        help="skip the MusicBrainz/AccurateRip pre-burn check")
    p_burn.add_argument("--no-verify", action="store_true",
                        help="skip the whipper rip and bit-compare (on by default; "
                             "requires whipper with a configured read_offset)")
    p_burn.add_argument("--open-tray", action="store_true",
                        help="eject the tray during the post-burn cooldown wait "
                             "and close it before the verify rip (ignored on "
                             "laptops)")
    p_burn.add_argument("--yes", action="store_true", help="do not ask before blanking")
    p_burn.add_argument("--keep", action="store_true", help="keep WAV/CUE/TOC/rip after burning")
    p_burn.add_argument("--out", metavar="DIR", help="explicit work directory")
    p_burn.set_defaults(func=cmd_burn)

    p_verify = sub.add_parser("verify", help="compare an existing rip against the FLACs")
    p_verify.add_argument("files", nargs="+", metavar="FLAC|DIR|M3U")
    p_verify.add_argument("--rip", required=True, metavar="DIR",
                          help="directory with the ripped tracks (01.flac, ...)")
    p_verify.add_argument("--shift", type=int, default=0, metavar="SAMPLES",
                          help="shift used in the burn, in per-channel samples "
                               "(to suggest a correction)")
    p_verify.add_argument("--no-convert", action="store_true",
                          help="do not convert sources outside 44.1 kHz/16-bit/stereo")
    p_verify.add_argument("--sox-quality", choices=("auto", "high", "very-high", "ultra"),
                          default="ultra",
                          help="sox rate quality (default: ultra)")
    p_verify.set_defaults(func=cmd_verify)

    p_info = sub.add_parser("info", help="show media and drive speeds")
    p_info.add_argument("--device", default=DEFAULT_DEVICE)
    p_info.set_defaults(func=cmd_info)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except Flac2CdError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())