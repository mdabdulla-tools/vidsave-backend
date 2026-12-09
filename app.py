"""VidSave backend — yt-dlp powered info + download proxy.

Endpoints:
  GET|POST /health
  GET|POST /api/info?url=<video page URL>
  GET|POST /api/download?url=<video page URL>&format_id=<id>

POST bodies (JSON or form) may carry the same fields as the query string,
plus an optional `cookies` field: the text of a Netscape cookies.txt export
from the *user's own* logged-in browser. When present it is written to a
temp file, used for that single request only, and deleted immediately
afterwards — it is never stored and never logged. The Android app may
instead send it base64-encoded in the `X-Cookies-B64` header (its
DownloadManager cannot POST a body).

Extraction uses a strategy chain (see `_strategies`): plain yt-dlp, then
browser impersonation (curl-cffi) with realistic headers, then an
alternative-client pass (mobile headers, YouTube android/web player
clients, mbasic host for Facebook). Truly private / login-only content
still fails without valid user cookies; such failures are returned with
`"code": "login_required"` so the UI can say so honestly.

Run locally:  python app.py            (dev server on $PORT or :5000)
Production:   gunicorn --workers 1 --threads 8 --timeout 300 \
                  --bind 0.0.0.0:$PORT app:app      (Render, see render.yaml)
"""
import base64
import contextlib
import os
import re
import tempfile
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, request, stream_with_context

import yt_dlp

try:  # curl-cffi enables browser TLS impersonation in yt-dlp
    from yt_dlp.networking.impersonate import ImpersonateTarget
except Exception:  # pragma: no cover - impersonation strategies just fail
    ImpersonateTarget = None

app = Flask(__name__)

ALLOWED_SCHEMES = ("http", "https")
MAX_URL_LEN = 2048
MAX_COOKIES_LEN = 200_000

YDL_OPTS_BASE = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 20,
    "retries": 2,
}

CHROME_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-CH-UA": '"Chromium";v="131", "Google Chrome";v="131", "Not-A.Brand";v="99"',
    "Sec-CH-UA-Mobile": "?0",
    "Sec-CH-UA-Platform": '"Windows"',
}

MOBILE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                   "Version/17.4 Mobile/15E148 Safari/604.1"),
    "Accept-Language": "en-US,en;q=0.9",
}

# Phrases in yt-dlp errors that mean "this needs a logged-in account".
LOGIN_MARKERS = (
    "login required", "log in required", "please log in", "please login",
    "sign in", "requires login", "account required", "authentication",
    "cookies are needed", "cookies required", "cookies are required",
    "use --cookies", "private video", "this video is private",
    "private account", "age-restricted", "age restricted",
    "members-only", "members only", "join this channel",
    "not available to you", "video is private",
)


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Cookies-B64"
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


def _is_login_error(msg):
    low = (msg or "").lower()
    return any(m in low for m in LOGIN_MARKERS)


def _request_params():
    """url / format_id / cookies from query, POST body, or header."""
    data = {}
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

    def get(key):
        v = data.get(key)
        if v is None or v == "":
            v = request.args.get(key)
        return (v or "").strip() if isinstance(v, str) else v

    cookies = get("cookies")
    if not cookies:
        b64 = request.headers.get("X-Cookies-B64") or ""
        if b64:
            try:
                cookies = base64.b64decode(b64).decode("utf-8", "replace")
            except Exception:
                cookies = ""
    return get("url"), get("format_id"), cookies or ""


@contextlib.contextmanager
def _cookies_file(cookies_text):
    """Write user cookies to a temp file for ONE request; always delete."""
    if not cookies_text:
        yield None
        return
    fd, path = tempfile.mkstemp(prefix="vidsave-cookies-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(cookies_text)
        yield path
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _strategies(url, cookiefile=None):
    """(name, ydl_opts, url) attempts, cheapest first."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    base = dict(YDL_OPTS_BASE)
    if cookiefile:
        base["cookiefile"] = cookiefile
    out = [("default", dict(base), url)]

    if ImpersonateTarget is not None:
        imp = dict(base)
        try:
            imp["impersonate"] = ImpersonateTarget.from_str("chrome")
        except Exception:
            imp = None
        if imp is not None:
            imp["http_headers"] = dict(CHROME_HEADERS)
            imp["retries"] = 1
            out.append(("impersonate", imp, url))

    alt = dict(base)
    alt["http_headers"] = dict(MOBILE_HEADERS)
    alt["retries"] = 1
    if ImpersonateTarget is not None:
        try:
            alt["impersonate"] = ImpersonateTarget.from_str("safari")
        except Exception:
            pass
    extractor_args = {}
    if "youtube" in host or "youtu.be" in host:
        # The android/web player clients often succeed where the default
        # web client is throttled or bot-checked.
        extractor_args["youtube"] = {"player_client": ["android", "web"]}
    if extractor_args:
        alt["extractor_args"] = extractor_args
    alt_url = url
    if "facebook.com" in host:
        # mbasic serves a simpler page the facebook extractor can parse
        # for some videos that fail on the www host.
        alt_url = re.sub(r"://(www\.|m\.|web\.)?facebook\.com",
                         "://mbasic.facebook.com", url)
    out.append(("alt-client", alt, alt_url))
    return out


def _extract(url, cookiefile=None, format_id=None):
    """Run the strategy chain. Returns (info, strategy_name).

    Raises the last error if every strategy fails."""
    last_err = None
    for name, opts, attempt_url in _strategies(url, cookiefile):
        if format_id:
            opts = dict(opts, format=format_id)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(attempt_url, download=False)
            if info is not None:
                return info, name
        except Exception as e:  # try the next strategy
            last_err = e
    if last_err is not None:
        raise last_err
    raise RuntimeError("Could not read this link")


def _extract_error(e):
    """(json_body, status) for an extraction failure."""
    msg = _clean_err(e)
    body = {"error": msg}
    if _is_login_error(msg):
        body["code"] = "login_required"
        return body, 422
    if isinstance(e, yt_dlp.utils.DownloadError):
        return body, 422
    return body, 502


AUDIO_EXTS = ("mp3", "m4a", "aac", "opus", "ogg", "oga", "wav", "flac", "webm")


def _is_audio_only(f, vcodec, acodec, ext):
    if vcodec == "none" and acodec != "none":
        return True
    # Some extractors (e.g. SoundCloud) leave vcodec unset on audio-only
    # formats; Facebook leaves it unset on real *video* formats, whose ext
    # is a video container — so only treat unset-vcodec as audio when the
    # container is audio-only and there are no dimensions at all.
    if vcodec is None and acodec not in (None, "none"):
        if ext in AUDIO_EXTS and not f.get("width") and not f.get("height"):
            fid = str(f.get("format_id") or "").lower()
            note = str(f.get("format_note") or "").lower()
            if ext != "webm" or "audio" in fid or "audio" in note:
                return True
    return False


def pick_formats(info):
    """Deduplicate: best format per video height, plus audio-only options.

    Some extractors (Facebook sd/hd) report formats with no height and no
    vcodec; those are kept as their own rows keyed by format_id instead of
    being dropped. A single-format result (url on the info dict itself) is
    synthesised into one row."""
    formats = info.get("formats") or []
    if not formats and info.get("url"):
        formats = [info]
    best_video = {}   # height -> format dict
    unknown_video = {}  # format_id -> format dict (no height reported)
    best_audio = {}   # ext -> format dict
    for f in formats:
        if not f.get("url"):
            continue
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        ext = f.get("ext") or ""
        if ext == "mhtml" or (vcodec == "none" and acodec in (None, "none")):
            continue  # storyboard / thumbnail pseudo-format, not media
        size = f.get("filesize") or f.get("filesize_approx")
        if _is_audio_only(f, vcodec, acodec, ext):
            if acodec in (None, "none"):
                continue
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
            continue
        # Prefer progressive (audio+video in one file), then a
        # watermark-free download format (TikTok 'download_addr'
        # formats carry ids starting with "download"), then size.
        score = (1 if acodec not in (None, "none") else 0,
                 1 if str(f.get("format_id") or "").startswith("download") else 0,
                 size or 0, f.get("tbr") or 0)
        if f.get("height"):
            h = int(f["height"])
            cur = best_video.get(h)
            if cur is None or score > cur[0]:
                best_video[h] = (score, {
                    "format_id": f.get("format_id"),
                    "height": h,
                    "ext": ext,
                    "filesize_approx": size,
                    "is_audio": False,
                    "note": f.get("format_note") or f"{h}p",
                })
        else:
            fid = str(f.get("format_id") or "best")
            cur = unknown_video.get(fid)
            if cur is None or score > cur[0]:
                unknown_video[fid] = (score, {
                    "format_id": f.get("format_id"),
                    "height": None,
                    "ext": ext,
                    "filesize_approx": size,
                    "is_audio": False,
                    "note": f.get("format_note") or fid.upper(),
                })
    videos = [best_video[h][1] for h in sorted(best_video, reverse=True)]
    videos += [v for _s, v in sorted(unknown_video.values(),
                                     key=lambda sv: -(sv[0][2] or sv[0][3] or 0))]
    audios = sorted(best_audio.values(), key=lambda a: -(a.get("filesize_approx") or 0))
    return videos + audios


@app.route("/health", methods=["GET", "POST"])
def health():
    return jsonify({"ok": True, "service": "vidsave", "yt_dlp": yt_dlp.version.__version__})


@app.route("/api/info", methods=["GET", "POST"])
def api_info():
    url, _fid, cookies = _request_params()
    if not valid_url(url):
        return jsonify({"error": "Invalid URL"}), 400
    if len(cookies) > MAX_COOKIES_LEN:
        return jsonify({"error": "Cookies too large"}), 400
    with _cookies_file(cookies) as cookiefile:
        try:
            info, strategy = _extract(url, cookiefile)
        except Exception as e:
            body, status = _extract_error(e)
            return jsonify(body), status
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
        "strategy": strategy,
        "formats": pick_formats(info),
    })


@app.route("/api/download", methods=["GET", "POST"])
def api_download():
    url, format_id, cookies = _request_params()
    if not valid_url(url):
        return jsonify({"error": "Invalid URL"}), 400
    if not format_id or len(format_id) > 64:
        return jsonify({"error": "Missing format_id"}), 400
    if len(cookies) > MAX_COOKIES_LEN:
        return jsonify({"error": "Cookies too large"}), 400
    with _cookies_file(cookies) as cookiefile:
        try:
            info, strategy = _extract(url, cookiefile, format_id=format_id)
        except Exception as e:
            body, status = _extract_error(e)
            return jsonify(body), status
    if info.get("requested_formats"):
        # Merged formats can't be proxied as a single stream here.
        chosen = info["requested_formats"][0]
    else:
        chosen = info
    direct = chosen.get("url")
    ext = chosen.get("ext") or info.get("ext") or "mp4"
    title = info.get("title") or "video"
    http_headers = chosen.get("http_headers") or {}
    if not direct:
        return jsonify({"error": "No direct stream for this format"}), 422

    filename = safe_filename(title, ext)
    # Forward ALL headers the extractor attached to this format — several
    # CDNs (TikTok especially) 403 without the Cookie / UA / Referer set
    # yt-dlp computed for the direct URL.
    headers = {"User-Agent": "Mozilla/5.0"}
    for k, v in (http_headers or {}).items():
        if v and k.lower() not in ("host", "content-length"):
            headers[k] = v
    req = urllib.request.Request(direct, headers=headers)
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
    resp.headers["X-VidSave-Strategy"] = strategy
    return resp


def _clean_err(e):
    msg = str(e)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)          # strip ANSI colours
    msg = msg.replace("ERROR: ", "").strip()
    return msg[:300] or "Extraction failed"


if __name__ == "__main__":
    # Render (and most PaaS hosts) inject the port via $PORT.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
