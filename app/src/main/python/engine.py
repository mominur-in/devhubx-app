import glob
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import yt_dlp

import config

logger = logging.getLogger("devhubx.engine")

FFMPEG_PATH = shutil.which("ffmpeg") or ""
FFPROBE_PATH = shutil.which("ffprobe") or ""
NODE_PATH = shutil.which("node") or shutil.which("nodejs") or ""

_YT_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?[^\s]*v=|shorts/|live/|embed/)|youtu\.be/)[A-Za-z0-9_\-?&=%/.]+)",
    re.IGNORECASE,
)

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
]

_PREFERRED_CLIENTS: List[Optional[List[str]]] = [
    None,
    ["android_vr"],
    ["ios"],
    ["tv_embedded"],
    ["web_safari"],
]

_RETRYABLE_MARKERS = (
    "403",
    "forbidden",
    "sign in",
    "not a bot",
    "reload",
    "timed out",
    "timeout",
    "connection reset",
    "requested format is not available",
    "no video formats found",
    "po token",
)

_CLIENT_LOCK = threading.Lock()
_LAST_WORKING_CLIENT: Optional[str] = None
_CACHE_LOCK = threading.Lock()


class DownloadError(Exception):
    pass


class DownloadCancelled(DownloadError):
    pass


def detect_youtube_url(text: str) -> Optional[str]:
    m = _YT_URL_RE.search((text or "").strip())
    return m.group(1) if m else None


def parse_timestamp(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if not all(p.isdigit() for p in parts) or len(parts) > 3:
        return None
    nums = [int(p) for p in parts]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def sanitize_filename(name: str, ext: str, max_len: int = 90) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', " ", name or "media").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .-_")
    cleaned = cleaned or "media"
    ext = ext.lstrip(".").lower() or "mp4"
    return f"{cleaned}.{ext}"


def human_size(num: Optional[float]) -> str:
    if not num or num <= 0:
        return "Unknown"
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit in ("GB", "TB") else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_duration(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "0:00"
    sec = int(seconds)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_views(views: Optional[int]) -> str:
    if not views or views <= 0:
        return ""
    if views >= 1_000_000_000:
        return f"{views / 1_000_000_000:.1f}B views"
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M views"
    if views >= 1_000:
        return f"{views / 1_000:.1f}K views"
    return f"{views} views"


def get_ytdlp_version() -> str:
    return getattr(yt_dlp.version, "__version__", "unknown")


def _client_key(client: Optional[List[str]]) -> str:
    return client[0] if client else "default"


def _build_client_order() -> List[Optional[List[str]]]:
    order = list(_PREFERRED_CLIENTS)
    with _CLIENT_LOCK:
        last = _LAST_WORKING_CLIENT
    if last:
        for idx, item in enumerate(order):
            if _client_key(item) == last:
                order.insert(0, order.pop(idx))
                break
    return order


def _mark_working_client(client: Optional[List[str]]) -> None:
    global _LAST_WORKING_CLIENT
    with _CLIENT_LOCK:
        _LAST_WORKING_CLIENT = _client_key(client)


def _is_retryable(msg: str) -> bool:
    lower = msg.lower()
    return any(m in lower for m in _RETRYABLE_MARKERS)


def _classify_ydl_error(err: Exception) -> DownloadError:
    if isinstance(err, DownloadError):
        return err
    msg = str(err).lower()
    if "private" in msg:
        return DownloadError("This video is private and cannot be accessed.")
    if "age" in msg or "explicit" in msg:
        return DownloadError("Age-restricted video — add a YouTube cookies.txt file to download it.")
    if "live" in msg or "premiere" in msg:
        return DownloadError("Live streams and upcoming premieres cannot be downloaded.")
    if "rate-limit" in msg or "429" in msg:
        return DownloadError("YouTube rate limit reached. Wait a minute and retry.")
    if "unavailable" in msg or "removed" in msg or "copyright" in msg:
        return DownloadError("This video is unavailable or has been removed.")
    if "sign in" in msg or "not a bot" in msg or "403" in msg:
        return DownloadError("YouTube blocked this server IP temporarily. Retry or add cookies.txt.")
    return DownloadError(f"Extraction failed: {str(err)[:180]}")


def _base_ydl_opts(
    out_template: Optional[str] = None,
    player_client: Optional[List[str]] = None,
    progress_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    yt_args: Dict[str, Any] = {}
    if player_client:
        yt_args["player_client"] = player_client

    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": config.YT_SKIP_TLS_VERIFY,
        "geo_bypass": True,
        "retries": 4,
        "fragment_retries": 4,
        "socket_timeout": 20,
        "cachedir": False,
        "extractor_retries": 2,
        "concurrent_fragment_downloads": 8 if config.is_termux() else 16,
        "http_chunk_size": 4 * 1024 * 1024,
        "buffersize": 1024 * 1024 * (4 if config.is_termux() else 16),
        "extractor_args": {"youtube": yt_args},
        "http_headers": {
            "User-Agent": random.choice(_USER_AGENTS),
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.youtube.com/",
        },
    }
    if out_template:
        opts["outtmpl"] = out_template
    if progress_hook:
        opts["progress_hooks"] = [progress_hook]
    if NODE_PATH:
        opts["js_runtimes"] = {"node": {}}
    cookies = config.find_youtube_cookies()
    if cookies:
        opts["cookiefile"] = cookies
    return opts


def _friendly_vcodec(vcodec: str) -> str:
    vc = (vcodec or "").lower()
    if vc.startswith("av01"):
        return "AV1"
    if vc.startswith("vp9") or vc.startswith("vp09"):
        return "VP9"
    if vc.startswith("avc1") or vc.startswith("h264"):
        return "H.264"
    if vc.startswith("hev1") or vc.startswith("hvc1"):
        return "HEVC"
    return vc.split(".")[0].upper() if vc and vc != "none" else "STD"


def _friendly_acodec(acodec: str) -> str:
    ac = (acodec or "").lower()
    if "opus" in ac:
        return "Opus"
    if "mp4a" in ac or "aac" in ac:
        return "AAC"
    if "mp3" in ac:
        return "MP3"
    return ac.split(".")[0].upper() if ac and ac != "none" else "AAC"


def _resolution_label(height: int) -> str:
    if height >= 4320:
        return "8K UHD"
    if height >= 2160:
        return "4K UHD"
    if height >= 1440:
        return "2K QHD"
    if height >= 1080:
        return "Full HD"
    if height >= 720:
        return "HD"
    if height >= 480:
        return "SD"
    return "Low"


def _stream_size_bytes(fmt: Dict[str, Any], duration: int, is_audio: bool = False) -> Tuple[int, bool]:
    """Return (bytes, is_exact). Uses real Content-Length when available, else exact bitrate*duration."""
    exact = fmt.get("filesize")
    if exact and exact > 0:
        return int(exact), True
    approx = fmt.get("filesize_approx")
    if approx and approx > 0:
        return int(approx), False
    bitrate_kbps = fmt.get("abr" if is_audio else "vbr") or fmt.get("tbr") or 0
    if bitrate_kbps and duration > 0:
        return int((float(bitrate_kbps) * 1000.0 / 8.0) * duration), False
    return 0, False


def _pick_best_audio(formats: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Return (best_m4a_audio, best_overall_audio)."""
    audio_only = [
        f for f in formats
        if f.get("vcodec") == "none"
        and f.get("acodec") not in (None, "none")
        and f.get("format_id")
    ]
    if not audio_only:
        return None, None

    def score(f: Dict[str, Any]) -> Tuple[float, int]:
        abr = float(f.get("abr") or f.get("tbr") or 0)
        size = int(f.get("filesize") or f.get("filesize_approx") or 0)
        return (abr, size)

    best_overall = max(audio_only, key=score)
    m4a_list = [
        f for f in audio_only
        if (f.get("ext") == "m4a") or ("mp4a" in (f.get("acodec") or "").lower())
    ]
    best_m4a = max(m4a_list, key=score) if m4a_list else best_overall
    return best_m4a, best_overall


def search_youtube_sync(query: str, max_results: int = 8) -> List[Dict[str, Any]]:
    q = (query or "").strip()
    if not q:
        return []
    max_results = max(1, min(15, int(max_results)))
    opts = _base_ydl_opts()
    opts["extract_flat"] = True
    opts["skip_download"] = True

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{max_results}:{q}", download=False)
    entries = (info or {}).get("entries") or []
    results: List[Dict[str, Any]] = []
    for item in entries:
        if not item:
            continue
        vid = item.get("id")
        if not vid:
            continue
        dur = item.get("duration")
        thumb = item.get("thumbnail")
        if not thumb and item.get("thumbnails"):
            thumb = item["thumbnails"][-1].get("url")
        if not thumb:
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        results.append({
            "id": vid,
            "title": item.get("title") or "Untitled",
            "channel": item.get("channel") or item.get("uploader") or "YouTube",
            "duration": int(dur) if dur else 0,
            "duration_str": format_duration(int(dur)) if dur else "LIVE",
            "views": item.get("view_count") or 0,
            "views_str": format_views(item.get("view_count")),
            "thumbnail": thumb,
            "url": f"https://www.youtube.com/watch?v={vid}",
        })
    return results


def inspect_media_sync(url: str) -> Dict[str, Any]:
    """Extract real YouTube metadata + exact available video/audio formats and real file sizes."""
    clean_url = detect_youtube_url(url)
    if not clean_url:
        raise DownloadError("Please enter a valid YouTube video, movie, Shorts, or Music URL.")

    last_err: Optional[Exception] = None
    info: Optional[Dict[str, Any]] = None

    for client in _build_client_order():
        opts = _base_ydl_opts(player_client=client)
        opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
            if info:
                _mark_working_client(client)
                break
        except Exception as exc:
            last_err = exc
            if not _is_retryable(str(exc)):
                raise _classify_ydl_error(exc)

    if not info:
        raise _classify_ydl_error(last_err or DownloadError("Could not inspect video."))

    if info.get("is_live"):
        raise DownloadError("Live streams cannot be downloaded while live.")

    video_id = info.get("id") or ""
    duration = int(info.get("duration") or 0)
    formats = info.get("formats") or []
    best_m4a, best_overall_audio = _pick_best_audio(formats)

    # Group video formats by (height, is_60fps) keeping highest quality stream per tier.
    # Prefer H.264/VP9/AV1 with highest bitrate for zero quality compromise.
    grouped: Dict[Tuple[int, bool], Dict[str, Any]] = {}
    for f in formats:
        height = f.get("height")
        vcodec = f.get("vcodec") or "none"
        if not height or height < 144 or vcodec == "none":
            continue
        if f.get("protocol") in ("m3u8_native", "m3u8") and not f.get("filesize") and not f.get("tbr"):
            continue
        fps = int(round(float(f.get("fps") or 30)))
        is_60 = fps >= 48
        key = (int(height), is_60)

        # Rank streams at same (height, fps): prefer higher bitrate & mp4/vp9/av1 compatibility
        vbr = float(f.get("vbr") or f.get("tbr") or 0)
        is_hdr = "hdr" in str(f.get("dynamic_range") or "").lower()
        # Slightly prefer H.264 for <=1080p if bitrate is close, otherwise highest bitrate
        codec_bonus = 1.05 if (height <= 1080 and vcodec.startswith("avc1")) else 1.0
        rank = (1 if is_hdr else 0, vbr * codec_bonus, int(f.get("filesize") or 0))

        prev = grouped.get(key)
        if not prev or rank > prev["_rank"]:
            grouped[key] = {"fmt": f, "_rank": rank, "fps": fps, "is_hdr": is_hdr}

    video_options: List[Dict[str, Any]] = []
    for (height, is_60), item in sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1]), reverse=True):
        f = item["fmt"]
        fps = item["fps"]
        is_hdr = item["is_hdr"]
        progressive = f.get("acodec") not in (None, "none")

        v_bytes, v_exact = _stream_size_bytes(f, duration, is_audio=False)
        chosen_audio = None if progressive else (best_m4a or best_overall_audio)
        a_bytes, a_exact = (0, True)
        if chosen_audio:
            a_bytes, a_exact = _stream_size_bytes(chosen_audio, duration, is_audio=True)

        total_bytes = v_bytes + a_bytes
        is_exact = v_exact and a_exact and total_bytes > 0
        size_label = human_size(total_bytes) if total_bytes > 0 else "Size varies"
        if total_bytes > 0 and not is_exact:
            size_label = f"~{size_label}"

        vcodec_name = _friendly_vcodec(f.get("vcodec") or "")
        acodec_name = _friendly_acodec((chosen_audio or f).get("acodec") or "")
        ext = "mp4" if (f.get("ext") == "mp4" or vcodec_name in ("H.264", "AV1", "VP9")) else "mkv"

        fps_tag = f"{fps}fps" if fps >= 48 else f"{fps}fps"
        res_name = f"{height}p{60 if is_60 else ''}"
        badge = _resolution_label(height)
        if is_hdr:
            badge = f"{badge} HDR"

        exact_sel = f["format_id"] if progressive else f"{f['format_id']}+{chosen_audio['format_id']}" if chosen_audio else f["format_id"]
        fmt_selector = f"{exact_sel}/bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"

        video_options.append({
            "key": f"video_{height}_{fps}_{f['format_id']}",
            "mode": "video",
            "height": height,
            "fps": fps,
            "hdr": is_hdr,
            "resolution": res_name,
            "badge": badge,
            "vcodec": vcodec_name,
            "acodec": acodec_name,
            "ext": ext,
            "format_selector": fmt_selector,
            "size_bytes": total_bytes,
            "size_str": size_label,
            "is_exact_size": is_exact,
            "bitrate_kbps": int(round(float(f.get("vbr") or f.get("tbr") or 0))),
        })

    # Real Audio / Song options
    audio_options: List[Dict[str, Any]] = []
    if best_overall_audio:
        a_bytes, a_exact = _stream_size_bytes(best_overall_audio, duration, is_audio=True)
        a_ext = best_overall_audio.get("ext") or "m4a"
        a_codec = _friendly_acodec(best_overall_audio.get("acodec") or "")
        a_abr = int(round(float(best_overall_audio.get("abr") or best_overall_audio.get("tbr") or 128)))
        size_lbl = human_size(a_bytes) if a_bytes > 0 else "Size varies"
        if a_bytes > 0 and not a_exact:
            size_lbl = f"~{size_lbl}"
        audio_options.append({
            "key": "audio_original",
            "mode": "audio_original",
            "label": f"Original Lossless ({a_codec})",
            "badge": "Best Source",
            "bitrate_kbps": a_abr,
            "ext": a_ext,
            "format_selector": f"{best_overall_audio['format_id']}/bestaudio/best",
            "size_bytes": a_bytes,
            "size_str": size_lbl,
        })

    for kbps, label, badge in (
        (320, "MP3 320 kbps", "Studio Quality"),
        (192, "MP3 192 kbps", "High Quality"),
        (128, "MP3 128 kbps", "Compact"),
    ):
        est_bytes = int((kbps * 1000 / 8) * duration) if duration > 0 else 0
        audio_options.append({
            "key": f"mp3_{kbps}",
            "mode": "audio_mp3",
            "label": label,
            "badge": badge,
            "bitrate_kbps": kbps,
            "ext": "mp3",
            "format_selector": "bestaudio/best",
            "size_bytes": est_bytes,
            "size_str": f"~{human_size(est_bytes)}" if est_bytes > 0 else "Size varies",
        })

    # Signature 16D Spatial Audio from user's original bot
    est_16d = int((256 * 1000 / 8) * duration) if duration > 0 else 0
    spatial_option = {
        "key": "spatial_16d",
        "mode": "audio_16d",
        "label": "16D Spatial Audio (Headphones)",
        "badge": "360° Orbit · 256 kbps",
        "bitrate_kbps": 256,
        "ext": "mp3",
        "format_selector": "bestaudio/best",
        "size_bytes": est_16d,
        "size_str": f"~{human_size(est_16d)}" if est_16d > 0 else "Size varies",
    }

    thumb = info.get("thumbnail") or (f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg" if video_id else "")

    return {
        "id": video_id,
        "url": clean_url,
        "title": info.get("title") or "YouTube Media",
        "channel": info.get("channel") or info.get("uploader") or "YouTube",
        "duration": duration,
        "duration_str": format_duration(duration),
        "views": info.get("view_count") or 0,
        "views_str": format_views(info.get("view_count")),
        "upload_date": info.get("upload_date") or "",
        "thumbnail": thumb,
        "video_formats": video_options,
        "audio_formats": audio_options,
        "spatial_format": spatial_option,
    }


def _cache_key(video_id: str, fmt_key: str, start_sec: Optional[int], end_sec: Optional[int]) -> str:
    raw = f"{video_id}|{fmt_key}|{start_sec or ''}|{end_sec or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _cache_lookup(key: str) -> Optional[Tuple[str, str]]:
    with _CACHE_LOCK:
        meta_path = os.path.join(config.CACHE_DIR, f"{key}.json")
        if not os.path.isfile(meta_path):
            return None
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if time.time() - meta.get("ts", 0) > config.CACHE_TTL_SECONDS:
                _cache_evict_unlocked(key)
                return None
            fp = meta.get("filepath", "")
            if fp and os.path.isfile(fp) and os.path.getsize(fp) > 0:
                return fp, meta.get("download_name", os.path.basename(fp))
        except Exception:
            pass
    return None


def _cache_evict_unlocked(key: str) -> None:
    meta_path = os.path.join(config.CACHE_DIR, f"{key}.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            fp = meta.get("filepath", "")
            if fp and os.path.isfile(fp):
                os.remove(fp)
        except Exception:
            pass
        try:
            os.remove(meta_path)
        except OSError:
            pass


def _cache_save(key: str, src_path: str, download_name: str) -> str:
    ext = os.path.splitext(src_path)[1] or ".mp4"
    dst_path = os.path.join(config.CACHE_DIR, f"{key}{ext}")
    with _CACHE_LOCK:
        try:
            if os.path.abspath(src_path) != os.path.abspath(dst_path):
                shutil.move(src_path, dst_path)
            meta = {
                "filepath": dst_path,
                "download_name": download_name,
                "size": os.path.getsize(dst_path),
                "ts": time.time(),
            }
            with open(os.path.join(config.CACHE_DIR, f"{key}.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
            _enforce_cache_limit_unlocked()
            return dst_path
        except Exception as exc:
            logger.warning("Cache save failed: %s", exc)
            return src_path


def _enforce_cache_limit_unlocked() -> None:
    max_bytes = config.CACHE_MAX_MB * 1024 * 1024
    entries = []
    total = 0
    for mp in glob.glob(os.path.join(config.CACHE_DIR, "*.json")):
        key = os.path.splitext(os.path.basename(mp))[0]
        try:
            with open(mp, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if time.time() - meta.get("ts", 0) > config.CACHE_TTL_SECONDS:
                _cache_evict_unlocked(key)
                continue
            sz = int(meta.get("size") or 0)
            total += sz
            entries.append((meta.get("ts", 0), key, sz))
        except Exception:
            _cache_evict_unlocked(key)
    entries.sort(key=lambda x: x[0])
    while total > max_bytes and entries:
        _, old_key, sz = entries.pop(0)
        _cache_evict_unlocked(old_key)
        total -= sz


def cache_stats() -> Dict[str, Any]:
    count = 0
    total = 0
    with _CACHE_LOCK:
        for mp in glob.glob(os.path.join(config.CACHE_DIR, "*.json")):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                count += 1
                total += int(meta.get("size") or 0)
            except Exception:
                pass
    return {"files": count, "size_bytes": total, "size_str": human_size(total)}


def _build_16d_filter() -> str:
    """Clean 360-degree 16D spatial orbit with centered sub-bass (headphone optimized)."""
    return (
        "asplit=2[low][high];"
        "[low]lowpass=f=140,pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1[sub];"
        "[high]highpass=f=140,"
        "apulsator=mode=sine:hz=0.14:amount=0.88:width=1:offset_l=0:offset_r=0.5,"
        "aecho=0.82:0.75:38|62:0.22|0.14[orb];"
        "[sub][orb]amix=inputs=2:duration=longest:normalize=0,"
        "alimiter=limit=0.95"
    )


def _trim_with_ffmpeg(src: str, dst: str, start_sec: Optional[int], end_sec: Optional[int], is_audio: bool) -> str:
    if not FFMPEG_PATH:
        raise DownloadError("FFmpeg is required for trimming clips.")
    cmd = [FFMPEG_PATH, "-y", "-hide_banner", "-loglevel", "error"]
    if start_sec is not None:
        cmd += ["-ss", str(start_sec)]
    cmd += ["-i", src]
    if end_sec is not None:
        if start_sec is not None and end_sec > start_sec:
            cmd += ["-t", str(end_sec - start_sec)]
        elif start_sec is None:
            cmd += ["-to", str(end_sec)]
    if is_audio:
        cmd += ["-c:a", "copy", dst]
    else:
        cmd += ["-c", "copy", "-movflags", "+faststart", dst]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.isfile(dst):
        raise DownloadError(f"Trim failed: {(res.stderr or '')[:160]}")
    return dst


def _locate_output_file(work_dir: str) -> str:
    candidates = [
        os.path.join(work_dir, f)
        for f in os.listdir(work_dir)
        if not f.endswith((".part", ".ytdl", ".temp", ".webp", ".jpg", ".png", ".json"))
    ]
    if not candidates:
        raise DownloadError("Download finished but no output media file was found.")
    return max(candidates, key=lambda p: os.path.getsize(p))


@dataclass
class DownloadJob:
    job_id: str
    url: str
    mode: str
    format_selector: str
    format_key: str
    ext: str = "mp4"
    bitrate_kbps: int = 320
    title: str = "Media"
    video_id: str = ""
    start_sec: Optional[int] = None
    end_sec: Optional[int] = None
    status: str = "queued"  # queued | downloading | merging | processing | ready | error | cancelled
    stage: str = "Preparing download..."
    percent: float = 0.0
    speed_str: str = ""
    eta_str: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    filepath: str = ""
    download_name: str = ""
    file_size_bytes: int = 0
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "percent": round(self.percent, 1),
            "speed_str": self.speed_str,
            "eta_str": self.eta_str,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "downloaded_str": human_size(self.downloaded_bytes) if self.downloaded_bytes else "",
            "total_str": human_size(self.total_bytes) if self.total_bytes else "",
            "download_name": self.download_name,
            "file_size_bytes": self.file_size_bytes,
            "file_size_str": human_size(self.file_size_bytes) if self.file_size_bytes else "",
            "error": self.error,
        }


class MediaEngine:
    def __init__(self, max_workers: int = config.MAX_WORKERS):
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="devhubx-dl")
        self.jobs: Dict[str, DownloadJob] = {}
        self._lock = threading.Lock()

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if j.status in ("queued", "downloading", "merging", "processing"))

    def get_job(self, job_id: str) -> Optional[DownloadJob]:
        with self._lock:
            return self.jobs.get(job_id)

    def cancel_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False
        job.cancel_event.set()
        if job.status in ("queued", "downloading", "merging", "processing"):
            job.status = "cancelled"
            job.stage = "Download cancelled"
            job.updated_at = time.time()
        return True

    def start_download(
        self,
        url: str,
        mode: str,
        format_selector: str,
        format_key: str,
        ext: str = "mp4",
        bitrate_kbps: int = 320,
        title: str = "Media",
        video_id: str = "",
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
    ) -> DownloadJob:
        clean_url = detect_youtube_url(url)
        if not clean_url:
            raise DownloadError("Invalid YouTube URL.")
        start_sec = parse_timestamp(start_time)
        end_sec = parse_timestamp(end_time)
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise DownloadError("End time must be greater than start time.")

        job_id = uuid.uuid4().hex[:14]
        job = DownloadJob(
            job_id=job_id,
            url=clean_url,
            mode=mode,
            format_selector=format_selector,
            format_key=format_key,
            ext=ext,
            bitrate_kbps=bitrate_kbps,
            title=title or "Media",
            video_id=video_id,
            start_sec=start_sec,
            end_sec=end_sec,
        )
        with self._lock:
            self.jobs[job_id] = job
        self.executor.submit(self._run_job, job)
        return job

    def cleanup_expired_jobs(self) -> None:
        now = time.time()
        with self._lock:
            stale = [jid for jid, j in self.jobs.items() if now - j.updated_at > config.JOB_TTL_SECONDS]
            for jid in stale:
                self.jobs.pop(jid, None)
        with _CACHE_LOCK:
            _enforce_cache_limit_unlocked()

    def _run_job(self, job: DownloadJob) -> None:
        work_dir = os.path.join(config.TEMP_DIR, job.job_id)
        os.makedirs(work_dir, exist_ok=True)
        try:
            # Check disk cache first (instant hit!)
            if job.video_id:
                ck = _cache_key(job.video_id, job.format_key, job.start_sec, job.end_sec)
                cached = _cache_lookup(ck)
                if cached:
                    fp, dname = cached
                    job.filepath = fp
                    job.download_name = dname
                    job.file_size_bytes = os.path.getsize(fp)
                    job.percent = 100.0
                    job.status = "ready"
                    job.stage = "Instant cache hit — ready!"
                    job.updated_at = time.time()
                    return

            job.status = "downloading"
            job.stage = "Connecting to YouTube..."
            job.updated_at = time.time()

            def progress_hook(d: Dict[str, Any]) -> None:
                if job.cancel_event.is_set():
                    raise DownloadCancelled("Cancelled by user")
                st = d.get("status")
                if st == "downloading":
                    dl = int(d.get("downloaded_bytes") or 0)
                    tot = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                    spd = d.get("speed")
                    eta = d.get("eta")
                    job.status = "downloading"
                    job.downloaded_bytes = dl
                    job.total_bytes = tot
                    if tot > 0:
                        job.percent = min(98.0, (dl / tot) * 95.0)
                    job.speed_str = f"{human_size(spd)}/s" if spd else ""
                    job.eta_str = format_duration(int(eta)) if eta else ""
                    job.stage = f"Downloading ({job.speed_str})" if job.speed_str else "Downloading stream..."
                    job.updated_at = time.time()
                elif st == "finished":
                    job.status = "merging"
                    job.percent = 96.0
                    job.speed_str = ""
                    job.eta_str = ""
                    job.stage = "Merging lossless streams with FFmpeg..."
                    job.updated_at = time.time()

            out_tmpl = os.path.join(work_dir, "media.%(ext)s")
            last_err: Optional[Exception] = None
            info: Optional[Dict[str, Any]] = None

            for client in _build_client_order():
                if job.cancel_event.is_set():
                    raise DownloadCancelled("Cancelled by user")
                for fn in os.listdir(work_dir):
                    try:
                        os.remove(os.path.join(work_dir, fn))
                    except OSError:
                        pass

                opts = _base_ydl_opts(out_template=out_tmpl, player_client=client, progress_hook=progress_hook)

                if job.mode == "video":
                    sel = job.format_selector or "bestvideo+bestaudio/best"
                    if "/" not in sel:
                        sel = f"{sel}/bestvideo+bestaudio/best"
                    opts["format"] = sel
                    opts["merge_output_format"] = "mp4"
                    opts["postprocessor_args"] = {"merger": ["-c", "copy", "-movflags", "+faststart"]}
                elif job.mode == "audio_original":
                    sel = job.format_selector or "bestaudio/best"
                    if "/" not in sel:
                        sel = f"{sel}/bestaudio/best"
                    opts["format"] = sel
                elif job.mode == "audio_mp3":
                    opts["format"] = "bestaudio/best"
                    opts["postprocessors"] = [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": str(job.bitrate_kbps or 320),
                    }]
                elif job.mode == "audio_16d":
                    opts["format"] = "bestaudio/best"
                else:
                    opts["format"] = job.format_selector or "bestvideo+bestaudio/best"

                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(job.url, download=True)
                    _mark_working_client(client)
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    last_err = exc
                    if not _is_retryable(str(exc)):
                        raise _classify_ydl_error(exc)

            if not info:
                raise _classify_ydl_error(last_err or DownloadError("Download failed."))

            if job.cancel_event.is_set():
                raise DownloadCancelled("Cancelled by user")

            raw_file = _locate_output_file(work_dir)
            real_title = info.get("title") or job.title
            real_vid = info.get("id") or job.video_id
            job.video_id = real_vid

            final_file = raw_file
            # Apply 16D Spatial Audio processing if selected
            if job.mode == "audio_16d":
                if not FFMPEG_PATH:
                    raise DownloadError("FFmpeg is required for 16D Spatial Audio.")
                job.status = "processing"
                job.percent = 97.5
                job.stage = "Rendering 16D Spatial Audio..."
                job.updated_at = time.time()
                spatial_out = os.path.join(work_dir, "spatial_16d.mp3")
                cmd = [
                    FFMPEG_PATH, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", raw_file,
                    "-filter_complex", _build_16d_filter(),
                    "-b:a", "256k",
                    spatial_out,
                ]
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode != 0 or not os.path.isfile(spatial_out):
                    raise DownloadError("16D audio processing failed.")
                final_file = spatial_out

            # Apply optional clip trimming
            if job.start_sec is not None or job.end_sec is not None:
                job.status = "processing"
                job.percent = 98.5
                job.stage = "Trimming custom clip..."
                job.updated_at = time.time()
                ext_now = os.path.splitext(final_file)[1] or ".mp4"
                trimmed_out = os.path.join(work_dir, f"trimmed{ext_now}")
                final_file = _trim_with_ffmpeg(
                    final_file,
                    trimmed_out,
                    job.start_sec,
                    job.end_sec,
                    is_audio=(job.mode != "video"),
                )

            final_ext = os.path.splitext(final_file)[1].lstrip(".") or job.ext or "mp4"
            suffix = ""
            if job.mode == "audio_16d":
                suffix = " [16D Spatial]"
            elif job.mode == "video" and job.format_key.startswith("video_"):
                parts = job.format_key.split("_")
                if len(parts) >= 2:
                    suffix = f" [{parts[1]}p]"
            download_name = sanitize_filename(f"{real_title}{suffix}", final_ext)

            if real_vid:
                ck = _cache_key(real_vid, job.format_key, job.start_sec, job.end_sec)
                saved_path = _cache_save(ck, final_file, download_name)
            else:
                saved_path = final_file

            job.filepath = saved_path
            job.download_name = download_name
            job.file_size_bytes = os.path.getsize(saved_path)
            job.percent = 100.0
            job.status = "ready"
            job.stage = "Ready to save!"
            job.updated_at = time.time()

        except DownloadCancelled:
            job.status = "cancelled"
            job.stage = "Download cancelled"
            job.updated_at = time.time()
        except Exception as exc:
            err = _classify_ydl_error(exc) if not isinstance(exc, DownloadError) else exc
            job.status = "error"
            job.error = str(err)
            job.stage = "Failed"
            job.updated_at = time.time()
        finally:
            # Clean work_dir if file was moved to cache or job failed/cancelled
            if not job.filepath or not job.filepath.startswith(os.path.abspath(work_dir)):
                shutil.rmtree(work_dir, ignore_errors=True)
