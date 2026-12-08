"""VidSave backend — yt-dlp powered info + download proxy.

Endpoints:
  GET /health
  GET /api/info?url=<video page URL>
  GET /api/download?url=<video page URL>&format_id=<id>

Run locally:  python app.py            (dev server on $PORT or :5000)
Production:   gunicorn --workers 1 --threads 8 --timeout 300 \
                  --bind 0.0.0.0:$PORT app:app      (Render, see render.yaml)
"""
import io
import os
import re
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, request, stream_with_context

import yt_dlp

app = Flask(__name__)

ALLOWED_SCHEMES = ("http", "https")
MAX_URL_LEN = 2048

YDL_OPTS_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 20,
    "retries": 2,
}


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def valid_url(url):
    if not url or len(url) > MAX_URL_LEN:
        return False
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False
    return p.scheme in ALLOWED_SCHEMES and bool(p.netloc)


def safe_filename(name, ext):
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", (name or "video").strip())
    name = re.sub(r"\s+", " ", name)[:120].strip() or "video"
    ext = re.sub(r"[^A-Za-z0-9]", "", ext or "") or "mp4"
    return f"{name}.{ext}"


def pick_formats(info):
    """Deduplicate: best format per video height, plus audio-only options."""
    formats = info.get("formats") or []
    best_video = {}   # height -> format dict
    best_audio = {}   # ext -> format dict
    for f in formats:
        if not f.get("url"):
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        ext = f.get("ext") or ""
        size = f.get("filesize") or f.get("filesize_approx")
        if vcodec != "none" and f.get("height"):
            h = int(f["height"])
            # Prefer progressive (audio+video in one file), then larger size.
            cur = best_video.get(h)
            score = (1 if acodec != "none" else 0, size or 0)
            if cur is None or score > cur[0]:
                best_video[h] = (score, {
                    "format_id": f.get("format_id"),
                    "height": h,
                    "ext": ext,
                    "filesize_approx": size,
                    "is_audio": False,
                    "note": f.get("format_note") or f"{h}p",
                })
        elif vcodec == "none" and acodec != "none":
            key = ext or "audio"
            cur = best_audio.get(key)
            if cur is None or (size or 0) > (cur.get("filesize_approx") or 0):
                best_audio[key] = {
                    "format_id": f.get("format_id"),
                    "height": None,
                    "ext": ext,
                    "filesize_approx": size,
                    "is_audio": True,
                    "note": (f.get("format_note") or "audio") + (
                        f" · {int(f['abr'])}kbps" if f.get("abr") else ""),
                }
    videos = [best_video[h][1] for h in sorted(best_video, reverse=True)]
    audios = sorted(best_audio.values(), key=lambda a: -(a.get("filesize_approx") or 0))
    return videos + audios


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "vidsave", "yt_dlp": yt_dlp.version.__version__})


@app.get("/api/info")
def api_info():
    url = (request.args.get("url") or "").strip()
    if not valid_url(url):
        return jsonify({"error": "Invalid URL"}), 400
    try:
        with yt_dlp.YoutubeDL(dict(YDL_OPTS_BASE)) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        return jsonify({"error": _clean_err(e)}), 422
    except Exception as e:  # network / extractor errors
        return jsonify({"error": _clean_err(e)}), 502
    if info is None:
        return jsonify({"error": "Could not read this link"}), 422
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return jsonify({"error": "Empty playlist"}), 422
        info = entries[0]
    return jsonify({
        "title": info.get("title") or "",
        "thumbnail": info.get("thumbnail") or "",
        "duration": info.get("duration"),
        "platform": info.get("extractor_key") or info.get("extractor") or "",
        "webpage_url": info.get("webpage_url") or url,
        "formats": pick_formats(info),
    })


@app.get("/api/download")
def api_download():
    url = (request.args.get("url") or "").strip()
    format_id = (request.args.get("format_id") or "").strip()
    if not valid_url(url):
        return jsonify({"error": "Invalid URL"}), 400
    if not format_id or len(format_id) > 64:
        return jsonify({"error": "Missing format_id"}), 400
    try:
        with yt_dlp.YoutubeDL(dict(YDL_OPTS_BASE, format=format_id)) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("requested_formats"):
                # Merged formats can't be proxied as a single stream here.
                chosen = info["requested_formats"][0]
            else:
                chosen = info
            direct = chosen.get("url")
            ext = chosen.get("ext") or info.get("ext") or "mp4"
            title = info.get("title") or "video"
            http_headers = chosen.get("http_headers") or {}
    except yt_dlp.utils.DownloadError as e:
        return jsonify({"error": _clean_err(e)}), 422
    except Exception as e:
        return jsonify({"error": _clean_err(e)}), 502
    if not direct:
        return jsonify({"error": "No direct stream for this format"}), 422

    filename = safe_filename(title, ext)
    headers = {"User-Agent": http_headers.get("User-Agent", "Mozilla/5.0"),
               "Referer": http_headers.get("Referer", "")}
    req = urllib.request.Request(direct, headers={k: v for k, v in headers.items() if v})
    try:
        upstream = urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        return jsonify({"error": _clean_err(e)}), 502

    def gen():
        try:
            while True:
                chunk = upstream.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    resp = Response(stream_with_context(gen()),
                    status=upstream.status,
                    content_type=upstream.headers.get("Content-Type", "application/octet-stream"))
    length = upstream.headers.get("Content-Length")
    if length:
        resp.headers["Content-Length"] = length
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
    return resp


def _clean_err(e):
    msg = str(e)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)          # strip ANSI colours
    msg = msg.replace("ERROR: ", "").strip()
    return msg[:300] or "Extraction failed"


if __name__ == "__main__":
    # Render (and most PaaS hosts) inject the port via $PORT.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
