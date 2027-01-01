"""Potato: what shrinking a video means. Reads files and builds commands; changes nothing.

worker.py runs the commands and is the only code that replaces files.
"""
import json
import os
import subprocess
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".webm", ".mpg", ".mpeg", ".ts", ".m2ts", ".flv", ".ogv"}
# Subtitle files Plex picks up next to a video when they are named like it: "Movie (2020).en.forced.srt".
# The default list: Options → Subtitles can change it, so use settings.subtitle_exts().
SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".smi", ".sub")
MP4_EXTS = {".mp4", ".m4v"}
WORK = Path(os.environ.get("POTATO_WORK", "/work"))

CODECS = {"x265": "x265 (HEVC)", "av1": "AV1"}
MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus", "alac", "flac"}
TEXT_SUBS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}


# Only real video files are opened, and only from disk. ffmpeg also understands playlists, which can
# point at other files, so a text file named .mkv could otherwise pull those in.
SAFE_INPUT = ["-protocol_whitelist", "file", "-format_whitelist",
              "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,asf,asf_o,mpeg,mpegts,mpegvideo,m4v,h264,hevc,flv,ogg,srt,ass"]


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def work_ready() -> str | None:
    """None if the work folder can be used, or why not."""
    if not os.path.ismount(WORK):
        return f"Map a work folder to {WORK} (on the cache drive) in the container settings first."
    if not os.access(WORK, os.W_OK):
        return f"The work folder {WORK} isn't writable."
    return None


def output_name(name: str) -> str:
    """The new file's name: the same, except formats x265 and AV1 can't go in become .mkv."""
    stem, ext = os.path.splitext(name)
    return name if ext.lower() in MP4_EXTS | {".mkv"} else stem + ".mkv"


def probe(path: Path, timeout: int = 120) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", *SAFE_INPUT, "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise ValueError("ffprobe couldn't read it: " + (out.stderr.strip().splitlines() or ["unknown error"])[-1])
    return json.loads(out.stdout)


def has_subtitles(info: dict) -> bool:
    """Whether a probed video holds subtitles, in any language: a track, or closed captions in the picture.
    Forced tracks don't count: they only translate the odd line."""
    return any((s.get("codec_type") == "subtitle" and not s.get("disposition", {}).get("forced"))
               or (s.get("codec_type") == "video" and s.get("closed_captions"))
               for s in info.get("streams", []))


def main_video(info: dict) -> dict | None:
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"):
            return s
    return None


def duration(info: dict) -> float:
    try:
        return float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        return 0.0


def hdr_kind(video: dict) -> str | None:
    """"HDR" or "Dolby Vision", or None for a normal (SDR) video track."""
    if any("DOVI" in (sd.get("side_data_type") or "") or "Dolby Vision" in (sd.get("side_data_type") or "")
           for sd in video.get("side_data_list", [])):
        return "Dolby Vision"
    return "HDR" if video.get("color_transfer") in ("smpte2084", "arib-std-b67") else None


CODEC_NAMES = {"h264": "H.264", "hevc": "HEVC (x265)", "av1": "AV1", "vp9": "VP9", "vp8": "VP8", "mpeg4": "MPEG-4",
               "msmpeg4v3": "DivX 3", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "vc1": "VC-1", "wmv3": "WMV 9",
               "aac": "AAC", "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "truehd": "Dolby TrueHD",
               "dts": "DTS", "mp3": "MP3", "mp2": "MP2", "flac": "FLAC", "opus": "Opus", "vorbis": "Vorbis",
               "wmav2": "WMA", "alac": "ALAC"}
CONTAINERS = {"matroska": "MKV", "mov": "MP4", "avi": "AVI", "asf": "WMV", "mpegts": "MPEG-TS", "mpeg": "MPEG",
              "flv": "FLV", "ogg": "OGG"}
CHANNELS = {1: "mono", 2: "stereo", 6: "5.1", 7: "6.1", 8: "7.1"}
LANGUAGES = {"eng": "English", "fre": "French", "fra": "French", "spa": "Spanish", "ger": "German", "deu": "German",
             "ita": "Italian", "por": "Portuguese", "jpn": "Japanese", "chi": "Chinese", "zho": "Chinese",
             "kor": "Korean", "rus": "Russian", "dut": "Dutch", "nld": "Dutch", "swe": "Swedish", "nor": "Norwegian",
             "dan": "Danish", "fin": "Finnish", "pol": "Polish", "ara": "Arabic", "hin": "Hindi", "tur": "Turkish"}


def _number(value) -> float:
    """A number from ffprobe, which writes them as text, "24000/1001" included. 0 if there is none."""
    try:
        top, _, bottom = str(value).partition("/")
        return float(top) / float(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rate(bits: float) -> str:
    return f"{bits / 1e6:.1f} Mb/s" if bits >= 1e6 else f"{bits / 1e3:.0f} kb/s"


def _length(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min {secs:02d} s" if minutes else f"{secs} s"


def _codec(stream: dict) -> str:
    name = stream.get("codec_name") or "unknown"
    return CODEC_NAMES.get(name, name.upper())


def _language(stream: dict) -> str:
    code = (stream.get("tags", {}).get("language") or "").lower()
    return "" if code in ("", "und") else LANGUAGES.get(code, code)


def _some(items: list[str], most: int) -> str:
    """The first few different items, and how many more there are."""
    items = list(dict.fromkeys(items))
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


def specs(info: dict, path: Path) -> list[dict]:
    """A video's format and technical details, as short labelled lines for people."""
    form, streams = info.get("format", {}), info.get("streams", [])
    kind = (form.get("format_name") or "").split(",")[0]
    container = {".webm": "WebM", ".mov": "MOV"}.get(path.suffix.lower()) or CONTAINERS.get(kind, kind.upper())
    total = _number(form.get("bit_rate"))
    lines = [("File", [container, _length(duration(info)) if duration(info) else "", _rate(total) if total else ""])]
    video = main_video(info)
    if video:
        fps = _number(video.get("avg_frame_rate")) or _number(video.get("r_frame_rate"))
        deep = next((f"{bits}-bit" for bits in (10, 12) if f"p{bits}" in (video.get("pix_fmt") or "")
                     or f"p0{bits}" in (video.get("pix_fmt") or "")), "")
        size = f"{video['width']}×{video['height']}" if video.get("width") and video.get("height") else ""
        lines.append(("Video", [_codec(video), size, f"{fps:.2f}".rstrip("0").rstrip(".") + " fps" if fps else "",
                                deep, hdr_kind(video) or ""]))
    audio = [" ".join(filter(None, [_language(s), _codec(s), CHANNELS.get(s.get("channels"), "")]))
             for s in streams if s.get("codec_type") == "audio"]
    lines.append(("Audio", [_some(audio, 3) or "none"]))
    subs = [_language(s) or "unknown language" for s in streams if s.get("codec_type") == "subtitle"]
    if subs:
        lines.append(("Subtitles", [_some(subs, 4)]))
    return [{"label": label, "text": " · ".join(filter(None, parts))} for label, parts in lines]


def video_bitrate(info: dict) -> float:
    """The main video's bitrate in bits per second, or 0 if it can't be told. When the file doesn't say,
    it's the whole file's rate less the audio rates it gives, which errs on the high side."""
    video = main_video(info)
    if video is None:
        return 0.0
    tags = {k.upper(): v for k, v in (video.get("tags") or {}).items()}
    own = _number(video.get("bit_rate")) or _number(tags.get("BPS")) or _number(tags.get("BPS-ENG"))
    if own:
        return own
    form = info.get("format", {})
    total = _number(form.get("bit_rate"))
    if not total and duration(info):
        total = _number(form.get("size")) * 8 / duration(info)
    audio = 0.0
    for s in info.get("streams", []):
        if s.get("codec_type") == "audio":
            t = {k.upper(): v for k, v in (s.get("tags") or {}).items()}
            audio += _number(s.get("bit_rate")) or _number(t.get("BPS")) or _number(t.get("BPS-ENG"))
    return max(total - audio, 0.0)


def lean_floor(video: dict, mbps_at_1080p: float) -> float:
    """The bitrate (bits per second) under which a video of this size counts as already lean:
    mbps_at_1080p for 1920×1080, scaled by the number of pixels."""
    pixels = int(video.get("width") or 0) * int(video.get("height") or 0)
    return mbps_at_1080p * 1e6 * pixels / (1920 * 1080)


def skip_reason(info: dict, opts: dict, lean_below: float = 0) -> str | None:
    """Why this video should be left alone with this preset, or None. lean_below: the "Skip lean
    videos" option, in Mb/s at 1080p (0: off)."""
    video = main_video(info)
    if video is None:
        return "It has no video track."
    if duration(info) <= 0:
        return "Its length can't be read."
    if hdr_kind(video):
        return f"It's {hdr_kind(video)}, which this would lose."
    target = "hevc" if opts["codec"] == "x265" else "av1"
    smaller = opts["height"] and int(video.get("height") or 0) > opts["height"]
    if opts["skip_same"] and video.get("codec_name") == target and not smaller:
        return f"It's already {CODECS[opts['codec']]}."
    floor, rate = lean_floor(video, lean_below), video_bitrate(info)
    if lean_below > 0 and not smaller and 0 < rate < floor:
        size = f"{video['width']}×{video['height']}"
        return f"It's already lean: {_rate(rate)} for {size}, under the {_rate(floor)} set in Options for that size."
    return None


def command(info: dict, src: Path, out: Path, opts: dict, hw: dict | None = None) -> list[str]:
    """The ffmpeg command that shrinks src into out with a preset (see presets.py), reporting
    progress on stdout. hw: a graphics chip's encoder found by hardware.py, or None for the CPU."""
    mp4 = out.suffix.lower() in MP4_EXTS
    video = main_video(info)
    crf = str(opts["crf"])
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if hw and hw["api"] == "vaapi":
        cmd += ["-vaapi_device", hw["device"]]
    cmd += [*SAFE_INPUT, "-i", str(src), "-map", f"0:{video['index']}", "-map", "0:a?"]
    streams = info.get("streams", [])
    # Subtitles: MP4 only takes text ones (as mov_text); MKV takes everything but mov_text (as SRT).
    subs = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        name = s.get("codec_name")
        if mp4:
            if name in TEXT_SUBS:
                subs.append((s["index"], "copy" if name == "mov_text" else "mov_text"))
        else:
            subs.append((s["index"], "srt" if name == "mov_text" else "copy"))
    for index, _ in subs:
        cmd += ["-map", f"0:{index}"]
    if not mp4:
        cmd += ["-map", "0:t?"]
    filters = []
    if opts["height"] and int(video.get("height") or 0) > opts["height"]:
        filters.append(f"scale=-2:{opts['height']}")
    if hw and hw["api"] == "vaapi":
        filters += [f"format={hw['pix']}", "hwupload"]   # decoded on the CPU, encoded on the chip
    if filters:
        cmd += ["-vf", ",".join(filters)]
    if hw and hw["api"] == "vaapi":
        # Same quality number as the CPU encoders; AV1's scale on the chip is 0-255 instead of 0-63.
        qp = min(opts["crf"] * 4, 255) if opts["codec"] == "av1" else opts["crf"]
        cmd += ["-c:v", hw["encoder"], "-rc_mode", "CQP", "-qp", str(qp)]
    elif hw and hw["api"] == "nvenc":
        cmd += ["-c:v", hw["encoder"], "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", crf, "-b:v", "0",
                "-pix_fmt", hw["pix"]]
    elif opts["codec"] == "x265":
        cmd += ["-c:v", "libx265", "-preset", opts["speed"], "-crf", crf, "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error"]
    else:
        cmd += ["-c:v", "libsvtav1", "-preset", opts["speed"], "-crf", crf, "-pix_fmt", "yuv420p10le"]
    if opts["codec"] == "x265" and mp4:
        cmd += ["-tag:v", "hvc1"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    for i, s in enumerate(audio):
        if opts["audio"] == "aac":
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "160k", f"-ac:a:{i}", "2"]
        elif mp4 and s.get("codec_name") not in MP4_AUDIO:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "256k"]
        else:
            cmd += [f"-c:a:{i}", "copy"]
    for i, (_, codec) in enumerate(subs):
        cmd += [f"-c:s:{i}", codec]
    if not mp4:
        cmd += ["-c:t", "copy"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096"]
    if mp4:
        cmd += ["-f", "mp4", "-movflags", "+faststart"]   # .m4v would get a format that can't hold x265
    cmd += ["-progress", "pipe:1", "-nostats", str(out)]
    return cmd


def check_output(src_info: dict, out_info: dict) -> None:
    """ValueError unless the new file looks complete: a video track and the same length."""
    if main_video(out_info) is None:
        raise ValueError("the new file has no video track")
    a, b = duration(src_info), duration(out_info)
    if abs(a - b) > max(2.0, a * 0.01):
        raise ValueError(f"the new file is {b:.0f} s long instead of {a:.0f} s")
