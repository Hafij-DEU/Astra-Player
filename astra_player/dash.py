"""Play very long web videos that GStreamer refuses as a single MP4 file.

An ordinary MP4 keeps one index (the "moov" atom) for the whole video. It grows
with the length, and GStreamer's MP4 demuxer rejects a very large one with "This
file is invalid and cannot be played": a 32-hour Facebook video has 110 MB of it.
Sites that serve such videos also offer separate video and audio streams with a
small segment index ("sidx"). This module writes a local DASH manifest pointing
at that pair, which plays and seeks anywhere without reading a large index. The
single file stays the fallback when there is no such pair or it fails to play.
"""

import hashlib
import struct
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

# Shorter videos never come near the limit and play as a single file.
LONG_VIDEO = 3600
MAX_HEIGHT = 1080


def _fetch(url, start, length):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Range": f"bytes={start}-{start + length - 1}"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        if start and resp.status != 206:
            raise OSError("the server does not support ranges")
        return resp.read(length)


def atoms(url, fetch=_fetch, limit=8):
    """Yield (type, offset, size) of the first top-level MP4 atoms at `url`."""
    offset = 0
    for _ in range(limit):
        head = fetch(url, offset, 16)
        if len(head) < 8:
            return
        size, kind = struct.unpack(">I4s", head[:8])
        if size == 1 and len(head) == 16:
            size = struct.unpack(">Q", head[8:])[0]
        yield kind, offset, size
        if size < 8:  # 0: reaches to the end of the file
            return
        offset += size


def segment_index(url, fetch=_fetch):
    """Return (offset, size) of the sidx atom, or None when there is none."""
    seen_moov = False
    try:
        for kind, offset, size in atoms(url, fetch):
            if kind == b"moov":
                seen_moov = True
            elif kind == b"sidx":
                return (offset, size) if seen_moov else None
            elif kind in (b"moof", b"mdat"):
                return None
    except (OSError, ValueError):
        pass
    return None


def pick_pair(formats):
    """Best separate (video, audio) MP4 formats of a yt-dlp format list, or None."""
    videos, audios = [], []
    for f in formats or []:
        if f.get("protocol") != "https" or not f.get("url") or f.get("ext") not in ("mp4", "m4a"):
            continue
        vcodec, acodec = f.get("vcodec") or "", f.get("acodec") or ""
        if acodec == "none" and vcodec not in ("", "none"):
            # No AV1: few GPUs decode it.
            if not vcodec.startswith("av01") and (f.get("height") or 0) <= MAX_HEIGHT:
                videos.append(f)
        elif vcodec == "none" and acodec not in ("", "none"):
            audios.append(f)
    if not videos or not audios:
        return None
    return (max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0)),
            max(audios, key=lambda f: f.get("tbr") or 0))


def _adaptation_set(kind, fmt, index):
    offset, size = index
    codec = fmt["vcodec" if kind == "video" else "acodec"]
    shape = ""
    if kind == "video" and fmt.get("width") and fmt.get("height"):
        shape = f' width="{int(fmt["width"])}" height="{int(fmt["height"])}"'
    return (f'<AdaptationSet contentType="{kind}" mimeType="{kind}/mp4">'
            f'<Representation id="{kind}" bandwidth="{max(1, int((fmt.get("tbr") or 1000) * 1000))}"'
            f' codecs={quoteattr(codec)}{shape}>'
            f'<BaseURL>{escape(fmt["url"])}</BaseURL>'
            f'<SegmentBase indexRange="{offset}-{offset + size - 1}">'
            f'<Initialization range="0-{offset - 1}"/></SegmentBase>'
            f'</Representation></AdaptationSet>')


def manifest(video, video_index, audio, audio_index, duration):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"'
            f' mediaPresentationDuration="PT{duration:.3f}S" minBufferTime="PT2S"'
            ' profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period>'
            + _adaptation_set("video", video, video_index)
            + _adaptation_set("audio", audio, audio_index)
            + '</Period></MPD>\n')


def for_long_video(url, duration, formats, folder, fetch=_fetch):
    """Return a file: URI of a manifest to play instead of `url`, or None to keep `url`."""
    if not duration or duration < LONG_VIDEO or not url.startswith("https://"):
        return None
    pair = pick_pair(formats)
    if pair is None:
        return None
    indexes = [segment_index(f["url"], fetch) for f in pair]
    if None in indexes:
        return None
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{hashlib.sha1(url.encode()).hexdigest()[:16]}.mpd"
    path.write_text(manifest(pair[0], indexes[0], pair[1], indexes[1], duration), encoding="utf-8")
    return path.as_uri()
