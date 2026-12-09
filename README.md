# VidSave Backend — Render-এ ডিপ্লয় গাইড

Flask + yt-dlp API used by the VidSave site/app (https://vid-save.pages.dev/).
এই সার্ভারটা হোস্ট করা না থাকলে সাইটে **"সার্ভার এখনো যুক্ত হয়নি / Server not
connected"** দেখায় — নিচের ধাপগুলো শেষ করলেই ডাউনলোড চালু হবে।

| Endpoint | Returns |
|---|---|
| `GET /health` | `{"ok": true, ...}` |
| `GET\|POST /api/info?url=` | title, thumbnail, duration, platform, deduplicated format list (each video format carries `has_audio`), `strategy` |
| `GET\|POST /api/download?url=&format_id=` | streams the file as an attachment download |
| `GET\|POST /api/download?url=&format_id=&merge=1` | downloads the video-only stream + best audio and streams back ONE MP4 with sound (ffmpeg stream-copy mux, no re-encode; ~600 MB estimated-size limit) |

**v1.7:** DASH platforms (YouTube, Facebook…) serve most resolutions as
video-ONLY streams, so downloads used to have no sound. `/api/info` now
marks every video format with `has_audio`, and `/api/download` accepts
`merge=1`: the server downloads the chosen video stream plus the best
audio track and muxes them into a single MP4. ffmpeg comes from the
pip package **`imageio-ffmpeg`** (in `requirements.txt`) — no system
ffmpeg is needed on Render. Formats that already contain audio (e.g.
Facebook's legacy SD/HD files) are served directly, merged or not.

**v1.6:** extraction retries through a strategy chain (default →
browser-impersonation → alternative client / Facebook mbasic), formats
with no reported height (Facebook SD/HD) are no longer dropped, and both
endpoints accept an optional per-request `cookies` field (POST JSON/form,
or base64 in the `X-Cookies-B64` header) — the user's own login cookies,
used for that request only and deleted immediately, never stored or
logged. Login-only content that still fails returns
`{"code": "login_required"}`. To update the live service: push these
files to the GitHub repo and let Render redeploy (Manual Deploy if
auto-deploy is off).

---

## ধাপ ১ — GitHub-এ রিপো বানান (Create the GitHub repo)

1. ফোন/কম্পিউটারে **github.com** খুলুন, নিজের অ্যাকাউন্টে লগইন করুন।
2. ডানদিকের উপরে **+** → **New repository**.
3. Repository name: **`vidsave-backend`** লিখুন।
4. **Public** সিলেক্ট করুন (Render free প্ল্যানে Public রিপো লাগে)।
5. **Create repository** চাপুন।
6. এবার এই backend ফোল্ডারের ফাইলগুলো আপলোড করুন:
   **Add file → Upload files** → নিচের ফাইলগুলো বেছে দিন → **Commit changes**:
   - `app.py`
   - `requirements.txt`
   - `render.yaml`
   - `Procfile`
   - `runtime.txt`
   - `.gitignore`
   - `README.md` (এই ফাইলটাই)

   (সহজ পথ: `vidsave-backend-github.zip` ফাইলটা কম্পিউটারে unzip করে
   ভেতরের সব ফাইল একসাথে টেনে আপলোড বাক্সে ছেড়ে দিন।)

## ধাপ ২ — Render অ্যাকাউন্ট (Sign up with GitHub)

1. **render.com** খুলুন → **Get Started** / **Sign Up**.
2. **GitHub** বাটনে ক্লিক করে GitHub দিয়ে সাইন আপ / লগইন করুন
   (আলাদা পাসওয়ার্ড লাগবে না)। জিজ্ঞেস করলে Render-কে GitHub রিপো
   দেখার অনুমতি (Authorize) দিন।

## ধাপ ৩ — Web Service তৈরি (Create the service)

সবচেয়ে সহজ — **Blueprint পদ্ধতি** (সব সেটিং `render.yaml`-এ দেওয়াই আছে):

1. Render ড্যাশবোর্ডে **New +** → **Blueprint**.
2. **`vidsave-backend`** রিপোটা সিলেক্ট করুন → **Apply / Create**।
3. Plan: **Free** — তৈরি হয়ে যাবে।

অথবা হাতে **Web Service পদ্ধতি**:

1. **New +** → **Web Service** → **`vidsave-backend`** রিপো সিলেক্ট।
2. Name: `vidsave-backend`, Runtime: **Python 3**.
3. Build Command: `pip install -r requirements.txt`
4. Start Command:
   `gunicorn --workers 1 --threads 8 --timeout 300 --bind 0.0.0.0:$PORT app:app`
5. Instance Type: **Free** → **Create Web Service**।

## ধাপ ৪ — লাইভ ঠিকানা কপি করুন (Copy your URL)

1. ডিপ্লয় শেষ হতে কয়েক মিনিট লাগতে পারে — Logs-এ **"Your service is
   live"** দেখলেই তৈরি।
2. পেজের উপরে আপনার ঠিকানা দেখাবে, যেমন:
   **`https://vidsave-backend.onrender.com`**
3. যাচাই: ব্রাউজারে `https://…onrender.com/health` খুললে
   `{"ok": true, ...}` আসবে।

## ধাপ ৫ — সাইটের সাথে যুক্ত করুন (Connect the site)

1. ওই `https://…onrender.com` ঠিকানাটা সাইটের **`config.js`** ফাইলে বসান:
   ```js
   window.API_BASE = "https://vidsave-backend.onrender.com";
   ```
   (নিজের আসল onrender ঠিকানাটাই বসাবেন।)
2. বদলানো `config.js`-সহ সাইটটা Cloudflare Pages-এ আবার আপলোড করুন।
3. শেষ — এখন https://vid-save.pages.dev/ -এ লিংক দিলেই ডাউনলোড অপশন আসবে।

---

## সৎ নোট (Honest notes)

- **Render-এর ফ্রি সার্ভার ঘুমিয়ে যায়:** ~১৫ মিনিট কেউ ব্যবহার না করলে
  ফ্রি সার্ভিস ঘুমিয়ে পড়ে (sleep)। ঘুম ভাঙতে **প্রথম রিকোয়েস্টে ~৫০
  সেকেন্ড** পর্যন্ত লাগতে পারে — সাইটে প্রথমবার লিংক দিলে একটু অপেক্ষা
  করুন, এরপর স্বাভাবিক গতিতে চলবে। এটা ফ্রি প্ল্যানের নিয়ম, অ্যাপের ভুল নয়।
- কিছু প্ল্যাটফর্ম (বিশেষ করে YouTube) ডেটাসেন্টার IP থেকে মাঝে মাঝে
  রেট-লিমিট / বট-চেক করতে পারে — সেটা সার্ভারের IP-এর সীমাবদ্ধতা।

## Local run (নিজের কম্পিউটারে চালানো)

```bash
cd backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python app.py                                   # http://127.0.0.1:5000/health
gunicorn --workers 1 --threads 8 --timeout 300 --bind 0.0.0.0:8000 app:app
```
