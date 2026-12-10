"""VidSave backend — yt-dlp powered info + download proxy.

Endpoints:
  GET|POST /health
  GET|POST /api/info?url=<video page URL>
  GET|POST /api/download?url=<video page URL>&format_id=<id>
      Each video format in /api/info carries `has_audio` (true when the
      stream itself contains sound). DASH platforms (YouTube, Facebook…)
      serve most resolutions as video-ONLY streams, so /api/download also
      accepts `merge=1` (with a format_id, or a `height` instead): the
      server downloads that video stream + the best audio track and muxes
      them into ONE MP4 with ffmpeg stream-copy (no re-encode), streams
      the merged file back, then deletes the temp files. ffmpeg comes
      from the pip package `imageio-ffmpeg` (bundled binary), so no
      system ffmpeg is needed on the host. Merges whose estimated size
      exceeds ~600 MB are refused with a JSON error.
      `/api/download` also accepts `mp3=1` (no format_id needed): the
      best audio stream is downloaded and converted to a real MP3
      (libmp3lame, ~192 kbps, via the same bundled ffmpeg) and streamed
      back as audio/mpeg.
  GET|POST /api/mux?video=<direct video URL>&audio=<direct audio URL>
      For clients that extract direct stream URLs on-device (the app's
      Facebook fallback: Facebook serves degraded, audio-less format
      sets to datacenter IPs, but the full DASH set to the user's own
      phone). Both URLs must be https on a *.fbcdn.net or facebook.com
      host (SSRF guard). The server downloads both, muxes them with
      ffmpeg stream-copy like merge=1, and streams one MP4 back; the
      same ~600 MB total guard applies.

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
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, request, stream_with_context

import yt_dlp

try:  # curl-cffi enables browser TLS impersonation in yt-dlp
    from yt_dlp.networking.impersonate import ImpersonateTarget
except Exception:  # pragma: no cover - impersonation strategies just fail
    ImpersonateTarget = None

# ffmpeg for the merge path: the imageio-ffmpeg pip package ships a static
# binary (Render has no system ffmpeg); fall back to a system ffmpeg.
FFMPEG_EXE = None
try:
    import imageio_ffmpeg
    FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover
    FFMPEG_EXE = shutil.which("ffmpeg")

# Refuse merges whose estimated total size exceeds this (server-side
# download + mux must fit comfortably in the 300 s gunicorn timeout).
MAX_MERGE_BYTES = 600 * 1024 * 1024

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
    """url / format_id / cookies / merge / height / mp3 from query, POST
    body, or header. Returns (url, format_id, cookies, merge_bool,
    height_int, mp3_bool)."""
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
    merge_raw = get("merge")
    merge = merge_raw is True or str(merge_raw).lower() in ("1", "true", "yes")
    mp3_raw = get("mp3")
    mp3 = mp3_raw is True or str(mp3_raw).lower() in ("1", "true", "yes")
    height = None
    h_raw = get("height")
    if h_raw not in (None, ""):
        try:
            height = int(str(h_raw).rstrip("pP"))
        except (TypeError, ValueError):
            height = None
        if height is not None and not (16 <= height <= 4320):
            height = None
    return get("url"), get("format_id"), cookies or "", merge, height, mp3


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


def _extraction_incomplete(info):
    """True when an extraction offers NO way to produce a file with
    sound: it contains video-only formats, but neither a separate
    audio track nor any video format that carries audio itself.

    Some hosts serve a degraded format set to some clients/IPs —
    e.g. Facebook from datacenter IPs returns DASH video plus sd/hd
    URLs that are in fact silent, while another client gets the same
    set PLUS the DASH audio track. The degraded set still "succeeds",
    so the chain must not stop there: audio rows would be empty,
    sd/hd would be mislabelled as having sound, and merges would
    fail with "No audio track available"."""
    formats = info.get("formats") or []
    if not formats and info.get("url"):
        formats = [info]
    has_video_only = False
    for f in formats:
        if not f.get("url"):
            continue
        vcodec, acodec = f.get("vcodec"), f.get("acodec")
        ext = f.get("ext") or ""
        if ext == "mhtml" or (vcodec == "none" and acodec in (None, "none")):
            continue  # storyboard / thumbnail pseudo-format, not media
        if _is_audio_only(f, vcodec, acodec, ext):
            if acodec not in (None, "none"):
                return False  # a separate audio track exists
            continue
        if acodec not in (None, "none"):
            return False  # this video format carries its own sound
        if acodec == "none":
            has_video_only = True
    return has_video_only


def _extract(url, cookiefile=None, format_id=None):
    """Run the strategy chain. Returns (info, strategy_name).

    Keeps the first COMPLETE extraction (see _extraction_incomplete);
    if no strategy yields a complete one, falls back to the first
    successful extraction. Raises the last error if every strategy
    fails."""
    last_err = None
    first_ok = None
    for name, opts, attempt_url in _strategies(url, cookiefile):
        if format_id:
            opts = dict(opts, format=format_id)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(attempt_url, download=False)
            if info is not None:
                if first_ok is None:
                    first_ok = (info, name)
                if not _extraction_incomplete(info):
                    return info, name
        except Exception as e:  # try the next strategy
            last_err = e
    if first_ok is not None:
        return first_ok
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


def _fmt_has_audio(f, any_audio_track, has_dash=False):
    """Whether a video format's stream itself contains sound.

    Legacy progressive formats (Facebook's sd/hd page-embed URLs, single
    TikTok formats) leave BOTH codec fields unreported; when the page
    offers no separate audio stream at all, such a file must be
    self-contained — i.e. it does carry sound. Exception: when the same
    response also carries DASH (height-tagged, video-only) formats, the
    sd/hd streams belong to the DASH family and are silent as well
    (probed on a real Reel), so the assumption does not apply."""
    acodec, vcodec = f.get("acodec"), f.get("vcodec")
    if acodec not in (None, "none"):
        return True
    if acodec is None and vcodec is None and not any_audio_track \
            and not has_dash:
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
    any_audio_track = any(
        f.get("url") and f.get("acodec") not in (None, "none")
        and _is_audio_only(f, f.get("vcodec"), f.get("acodec"),
                           f.get("ext") or "")
        for f in formats)
    # DASH family present = height-tagged video-only streams (storyboard
    # pseudo-formats excluded); see _fmt_has_audio for why it matters.
    has_dash = any(
        f.get("url") and f.get("height") and f.get("acodec") == "none"
        and (f.get("ext") or "") != "mhtml"
        and not (f.get("vcodec") == "none"
                 and f.get("acodec") in (None, "none"))
        for f in formats)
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
                    "has_audio": True,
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
                    "has_audio": _fmt_has_audio(f, any_audio_track, has_dash),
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
                    "has_audio": _fmt_has_audio(f, any_audio_track, has_dash),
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


@app.route("/api/app-version", methods=["GET", "POST"])
def api_app_version():
    """Latest Flutter-app build, for the app's in-app update check.

    Returns {"versionCode": int, "versionName": str, "apkUrl": str,
    "notes": str}. Values are editable server-side WITHOUT a code
    change: put a JSON file `app_version.json` next to app.py (same
    keys), or set env vars APP_VERSION_CODE / APP_VERSION_NAME /
    APP_APK_URL / APP_UPDATE_NOTES (env wins over the file). Defaults
    describe the first Flutter build (1 / 1.0.0, no APK offered), so
    the app stays silent until a real update is published here."""
    data = {"versionCode": 1, "versionName": "1.0.0", "apkUrl": "", "notes": ""}
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "app_version.json")
        if os.path.isfile(path):
            import json
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if isinstance(saved, dict):
                for k in data:
                    if saved.get(k) not in (None, ""):
                        data[k] = saved[k]
    except Exception:
        pass
    env_map = {
        "versionCode": "APP_VERSION_CODE",
        "versionName": "APP_VERSION_NAME",
        "apkUrl": "APP_APK_URL",
        "notes": "APP_UPDATE_NOTES",
    }
    for key, env_name in env_map.items():
        v = os.environ.get(env_name)
        if v:
            data[key] = v
    try:
        data["versionCode"] = int(data["versionCode"])
    except (TypeError, ValueError):
        data["versionCode"] = 1
    data["versionName"] = str(data["versionName"])
    data["apkUrl"] = str(data["apkUrl"])
    data["notes"] = str(data["notes"])
    return jsonify(data)


@app.route("/api/info", methods=["GET", "POST"])
def api_info():
    url, _fid, cookies, _merge, _height, _mp3 = _request_params()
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


def _fmt_size(f):
    return f.get("filesize") or f.get("filesize_approx") or 0


def _pick_merge_target(info, format_id, height):
    """(video_format, best_audio_format) raw format dicts for a merge.

    video_format is None when nothing suitable is found. When `height`
    is given instead of a format_id, the best video-only format at or
    below that height wins (falling back to the best at any height)."""
    formats = [f for f in (info.get("formats") or []) if f.get("url")]
    if not formats and info.get("url"):
        formats = [info]
    videos, audios = [], []
    for f in formats:
        if f.get("ext") == "mhtml":
            continue
        if _is_audio_only(f, f.get("vcodec"), f.get("acodec"), f.get("ext") or ""):
            if f.get("acodec") not in (None, "none"):
                audios.append(f)
        elif f.get("vcodec") != "none":
            videos.append(f)
    best_audio = max(audios, key=lambda f: (f.get("abr") or 0, _fmt_size(f)),
                     default=None)
    chosen = None
    if format_id:
        chosen = next((f for f in videos
                       if str(f.get("format_id")) == str(format_id)), None)
    if chosen is None and height:
        under = [f for f in videos if f.get("height") and f["height"] <= height]
        pool = under or videos
        # Prefer a video-only stream at the largest height in the pool.
        chosen = max(pool, key=lambda f: (f.get("height") or 0,
                                          1 if f.get("acodec") in (None, "none") else 0,
                                          _fmt_size(f)), default=None)
    if chosen is None and not format_id and not height:
        chosen = max(videos, key=lambda f: (f.get("height") or 0, _fmt_size(f)),
                     default=None)
    return chosen, best_audio


def _merged_response(url, cookiefile, format_id, height):
    """merge=1 path: download video+audio and mux into one MP4.

    Returns a Flask response, or None when the chosen format already
    contains audio (the caller then serves the plain direct stream)."""
    if not FFMPEG_EXE:
        return jsonify({"error": "Merge is not available on this server"}), 501
    try:
        info, _s = _extract(url, cookiefile)
    except Exception as e:
        body, status = _extract_error(e)
        return jsonify(body), status
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return jsonify({"error": "Empty playlist"}), 422
        info = entries[0]
    chosen, best_audio = _pick_merge_target(info, format_id, height)
    if chosen is None:
        return jsonify({"error": "No video format to merge"}), 422
    if chosen.get("acodec") not in (None, "none"):
        return None  # already has sound — direct stream is correct
    if (chosen.get("acodec") is None and chosen.get("vcodec") is None
            and best_audio is None):
        # Legacy progressive format (Facebook sd/hd): codec fields are
        # unreported and there is no separate audio stream — the file
        # itself already contains sound, so serve it directly.
        return None
    if best_audio is None:
        return jsonify({"error": "No audio track available to merge"}), 422
    v_size, a_size = _fmt_size(chosen), _fmt_size(best_audio)
    if v_size and a_size and v_size + a_size > MAX_MERGE_BYTES:
        mb = (v_size + a_size) // (1024 * 1024)
        return jsonify({
            "error": (f"This quality is too large to merge on the server "
                      f"(~{mb} MB). Use the Video only option instead."),
            "code": "too_large",
        }), 422

    vid_id = str(chosen.get("format_id"))
    selector = f"{vid_id}+bestaudio[ext=m4a]/{vid_id}+bestaudio/best"
    tmpdir = tempfile.mkdtemp(prefix="vidsave-merge-")
    last_err, out_path, strategy = None, None, ""
    for name, opts, attempt_url in _strategies(url, cookiefile):
        o = dict(opts)
        o.update({
            "format": selector,
            "outtmpl": os.path.join(tmpdir, "dl.%(ext)s"),
            "merge_output_format": "mp4",
            "ffmpeg_location": FFMPEG_EXE,
            "retries": 2,
        })
        try:
            with yt_dlp.YoutubeDL(o) as ydl:
                ydl.extract_info(attempt_url, download=True)
            files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)
                     if os.path.isfile(os.path.join(tmpdir, f))]
            if files:
                out_path = max(files, key=os.path.getsize)
                strategy = name
                break
            last_err = RuntimeError("Merge produced no file")
        except Exception as e:  # try the next strategy
            last_err = e
            for f in os.listdir(tmpdir):
                try:
                    os.remove(os.path.join(tmpdir, f))
                except OSError:
                    pass
    if out_path is None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if last_err is not None:
            body, status = _extract_error(last_err)
            return jsonify(body), status
        return jsonify({"error": "Merge failed"}), 502

    total = os.path.getsize(out_path)
    filename = safe_filename(info.get("title") or "video", "mp4")

    def gen():
        try:
            with open(out_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    resp = Response(stream_with_context(gen()), status=200,
                    content_type="video/mp4")
    resp.headers["Content-Length"] = str(total)
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
    resp.headers["X-VidSave-Strategy"] = strategy
    resp.headers["X-VidSave-Merged"] = "1"
    return resp


def _mp3_response(url, cookiefile):
    """mp3=1 path: download the best audio stream and convert it to a
    real MP3 (libmp3lame ~192 kbps) with the bundled ffmpeg, stream it
    back as audio/mpeg, then delete the temp files."""
    if not FFMPEG_EXE:
        return jsonify({"error": "MP3 conversion is not available on this server"}), 501
    try:
        info, _s = _extract(url, cookiefile)
    except Exception as e:
        body, status = _extract_error(e)
        return jsonify(body), status
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return jsonify({"error": "Empty playlist"}), 422
        info = entries[0]

    tmpdir = tempfile.mkdtemp(prefix="vidsave-mp3-")
    last_err, out_path, strategy = None, None, ""
    for name, opts, attempt_url in _strategies(url, cookiefile):
        o = dict(opts)
        o.update({
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmpdir, "dl.%(ext)s"),
            "ffmpeg_location": FFMPEG_EXE,
            "retries": 2,
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
        try:
            with yt_dlp.YoutubeDL(o) as ydl:
                ydl.extract_info(attempt_url, download=True)
            mp3s = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)
                    if f.lower().endswith(".mp3")
                    and os.path.isfile(os.path.join(tmpdir, f))]
            if mp3s:
                out_path = max(mp3s, key=os.path.getsize)
                strategy = name
                break
            last_err = RuntimeError("MP3 conversion produced no file")
        except Exception as e:  # try the next strategy
            last_err = e
            for f in os.listdir(tmpdir):
                try:
                    os.remove(os.path.join(tmpdir, f))
                except OSError:
                    pass
    if out_path is None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if last_err is not None:
            body, status = _extract_error(last_err)
            return jsonify(body), status
        return jsonify({"error": "MP3 conversion failed"}), 502

    total = os.path.getsize(out_path)
    filename = safe_filename(info.get("title") or "audio", "mp3")

    def gen():
        try:
            with open(out_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    resp = Response(stream_with_context(gen()), status=200,
                    content_type="audio/mpeg")
    resp.headers["Content-Length"] = str(total)
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
    resp.headers["X-VidSave-Strategy"] = strategy
    resp.headers["X-VidSave-Mp3"] = "1"
    return resp


def _mux_url_ok(u):
    """SSRF guard for /api/mux: https only, and the host must be a
    Facebook CDN host (*.fbcdn.net) or a facebook.com host — the mux
    endpoint must never become a general fetch proxy."""
    if not u or len(u) > MAX_URL_LEN:
        return False
    try:
        p = urllib.parse.urlparse(u)
    except Exception:
        return False
    if p.scheme != "https" or not p.hostname:
        return False
    host = p.hostname.lower()
    return (host == "fbcdn.net" or host.endswith(".fbcdn.net")
            or host == "facebook.com" or host.endswith(".facebook.com"))


class _TooLarge(Exception):
    pass


def _download_capped(url, path, max_bytes):
    """Stream `url` to `path`, aborting past `max_bytes`. Returns the
    number of bytes written; raises _TooLarge or the urlopen error."""
    headers = {
        "User-Agent": CHROME_HEADERS["User-Agent"],
        "Referer": "https://www.facebook.com/",
    }
    req = urllib.request.Request(url, headers=headers)
    total = 0
    with urllib.request.urlopen(req, timeout=60) as up:
        declared = up.headers.get("Content-Length")
        if declared:
            try:
                if int(declared) > max_bytes:
                    raise _TooLarge()
            except ValueError:
                pass
        with open(path, "wb") as fh:
            while True:
                chunk = up.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise _TooLarge()
                fh.write(chunk)
    return total


@app.route("/api/mux", methods=["GET", "POST"])
def api_mux():
    """/api/mux?video=<url>&audio=<url>: download two direct stream
    URLs (extracted on-device by the app) and mux them into one MP4
    with ffmpeg stream-copy — the same job merge=1 does, except the
    client found the streams because the server's own extraction was
    served a degraded, audio-less format set."""
    data = {}
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

    def get(key):
        v = data.get(key)
        if v is None or v == "":
            v = request.args.get(key)
        return (v or "").strip() if isinstance(v, str) else ""

    video_url, audio_url = get("video"), get("audio")
    if not _mux_url_ok(video_url) or not _mux_url_ok(audio_url):
        return jsonify({"error": "Invalid URL"}), 400
    if not FFMPEG_EXE:
        return jsonify({"error": "Mux is not available on this server"}), 501

    tmpdir = tempfile.mkdtemp(prefix="vidsave-mux-")
    vpath = os.path.join(tmpdir, "video.mp4")
    apath = os.path.join(tmpdir, "audio.m4a")
    out_path = os.path.join(tmpdir, "out.mp4")
    try:
        try:
            v_size = _download_capped(video_url, vpath, MAX_MERGE_BYTES)
        except _TooLarge:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({
                "error": ("This quality is too large to merge on the "
                          "server. Use the Video only option instead."),
                "code": "too_large",
            }), 422
        except Exception:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "Could not download the video track"}), 422
        try:
            _download_capped(audio_url, apath, MAX_MERGE_BYTES - v_size)
        except _TooLarge:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({
                "error": ("This quality is too large to merge on the "
                          "server. Use the Video only option instead."),
                "code": "too_large",
            }), 422
        except Exception:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "Could not download the audio track"}), 422
        try:
            proc = subprocess.run(
                [FFMPEG_EXE, "-y", "-i", vpath, "-i", apath,
                 "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", out_path],
                capture_output=True, timeout=280)
        except Exception:
            proc = None
        if proc is None or proc.returncode != 0 or not os.path.isfile(out_path):
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"error": "Mux failed"}), 502
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"error": "Mux failed"}), 502

    total = os.path.getsize(out_path)
    filename = safe_filename("video", "mp4")

    def gen():
        try:
            with open(out_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    resp = Response(stream_with_context(gen()), status=200,
                    content_type="video/mp4")
    resp.headers["Content-Length"] = str(total)
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''" + urllib.parse.quote(filename))
    resp.headers["X-VidSave-Mux"] = "1"
    return resp


@app.route("/api/download", methods=["GET", "POST"])
def api_download():
    url, format_id, cookies, merge, height, mp3 = _request_params()
    if not valid_url(url):
        return jsonify({"error": "Invalid URL"}), 400
    if not merge and not mp3 and (not format_id or len(format_id) > 64):
        return jsonify({"error": "Missing format_id"}), 400
    if format_id and len(format_id) > 64:
        return jsonify({"error": "Missing format_id"}), 400
    if len(cookies) > MAX_COOKIES_LEN:
        return jsonify({"error": "Cookies too large"}), 400
    with _cookies_file(cookies) as cookiefile:
        if mp3:
            return _mp3_response(url, cookiefile)
        if merge:
            resp = _merged_response(url, cookiefile, format_id, height)
            if resp is not None:
                return resp
            # Chosen format already carries audio — serve it directly.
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
