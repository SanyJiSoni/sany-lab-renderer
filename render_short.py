import asyncio
import json
import math
import os
import re
import subprocess
import tempfile
import urllib.parse
import cv2
import edge_tts
import gspread
import requests
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.oauth2.service_account import Credentials as SACredentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

SPREADSHEET_ID = os.environ["SPREADSHEET_ID"]
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# 100% Free Expressive Indian English Voices
# Options: "en-IN-NeerjaExpressiveNeural" (warm expressive female, default)
#          "en-IN-PrabhatNeural" (clear male Indian English)
DEFAULT_VOICE = os.environ.get("TTS_VOICE", "en-IN-NeerjaExpressiveNeural")
DEFAULT_TTS_RATE = os.environ.get("TTS_RATE", "+5%")
YT_PRIVACY = os.environ.get("YT_PRIVACY", "public")  # Live public publishing!
CHANNEL_WATERMARK = os.environ.get("CHANNEL_WATERMARK", "@SanyLabs")
BGM_PATH = "bgm.mp3"
FONT_NAME = "Montserrat"

VOICE_ALIASES = {
    "neerja": "en-IN-NeerjaExpressiveNeural",
    "female": "en-IN-NeerjaExpressiveNeural",
    "prabhat": "en-IN-PrabhatNeural",
    "male": "en-IN-PrabhatNeural",
}

# Fix TTS pronunciation without altering on-screen captions
PRONUNCIATION_MAP = {
    r"\bGrok\b": "Grock",
    r"\bElon\b": "Ee-lon",
    r"\bOpenAI\b": "Open A I",
    r"\bChatGPT\b": "Chat G P T",
    r"\bNVIDIA\b": "En-vidia",
    r"\bLlama\b": "Laama",
    r"\bxAI\b": "Ex A I",
    r"\bAI\b": "A I",
    r"\bAPI\b": "A P I",
    r"\bGPU\b": "G P U",
    r"\bSaaS\b": "Sass",
}

RESTORE_SPELLING_MAP = [
    (r"\bGrock\b", "Grok"),
    (r"\bEe-lon\b", "Elon"),
    (r"\bOpen A I\b", "OpenAI"),
    (r"\bChat G P T\b", "ChatGPT"),
    (r"\bEn-vidia\b", "NVIDIA"),
    (r"\bLaama\b", "Llama"),
    (r"\bEx A I\b", "xAI"),
    (r"\bA I\b", "AI"),
    (r"\bA P I\b", "API"),
    (r"\bG P U\b", "GPU"),
    (r"\bSass\b", "SaaS"),
]

BANNED_QUERY_TERMS = ("binary", "matrix", "hologram", "dna", "anatomy", "bokeh", "abstract", "ai", "future", "innovation")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]

HTTP_HEADERS = {
    "User-Agent": "SanyLabsShortsRenderer/2.0 (https://youtube.com/@Sanylabs)"
}


# ==============================================================================
# GOOGLE & TELEGRAM CLIENTS
# ==============================================================================
def get_google_clients():
    sa_info = json.loads(os.environ["GOOGLE_SA_JSON"])
    creds = SACredentials.from_service_account_info(sa_info, scopes=SCOPES)
    gc = gspread.authorize(creds)
    drive = build("drive", "v3", credentials=creds)
    return gc, drive


def get_youtube_client():
    creds = OAuthCredentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    return build("youtube", "v3", credentials=creds)


def extract_drive_file_id(url: str) -> str:
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url) or re.search(r"id=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else ""


def send_telegram(text: str):
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": False},
        timeout=20,
    )


def send_telegram_file(file_path: str, caption: str, kind: str = "video", idea_id: str = "") -> str:
    endpoint = "sendVideo" if kind == "video" else "sendAudio"
    field = "video" if kind == "video" else "audio"
    data_payload = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]}

    if kind == "video" and idea_id:
        data_payload["supports_streaming"] = "true"
        data_payload["reply_markup"] = json.dumps({
            "inline_keyboard": [
                [
                    {"text": "🚀 Post Public to YouTube", "callback_data": f"POST:{idea_id}"},
                    {"text": "🔄 Regenerate (with Feedback)", "callback_data": f"REGEN:{idea_id}"},
                ]
            ]
        })

    with open(file_path, "rb") as f:
        res = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{endpoint}",
            data=data_payload,
            files={field: f},
            timeout=150,
        )
    data = res.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {endpoint} failed: {data}")

    # Save exact video file_id so Post to YouTube uploads the EXACT previewed MP4!
    if kind == "video":
        video_obj = data["result"].get("video") or data["result"].get("document") or {}
        file_id = video_obj.get("file_id", "")
        if file_id:
            return f"tg_file:{file_id}"
    return f"tg_msg:{data['result']['message_id']}"


def download_telegram_file(file_id: str, out_path: str) -> bool:
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile",
            params={"file_id": file_id},
            timeout=25,
        )
        data = r.json()
        if not data.get("ok"):
            return False
        file_path = data["result"]["file_path"]
        dl_url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
        vr = requests.get(dl_url, timeout=120)
        if vr.status_code == 200 and len(vr.content) > 100_000:
            with open(out_path, "wb") as f:
                f.write(vr.content)
            return True
    except Exception as e:
        print(f"Telegram file download fallback triggered: {e}")
    return False


# ==============================================================================
# FFMPEG & AUDIO MASTERING HELPERS
# ==============================================================================
def run_ffmpeg(cmd: list):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err_tail = "\n".join(res.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"FFmpeg failed ({res.returncode}):\n{err_tail}")


def get_media_duration(path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]).decode().strip()
    return float(out)


def generate_procedural_sfx(tmpdir: str) -> dict:
    """Synthesize clean cinema whoosh & pop SFX for $0 using FFmpeg lavfi."""
    whoosh_path = os.path.join(tmpdir, "sfx_whoosh.wav")
    pop_path = os.path.join(tmpdir, "sfx_pop.wav")

    # Cinema whoosh: bandpassed pink noise with quick swell & decay
    run_ffmpeg([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", "anoisesrc=d=0.35:c=pink:r=44100:a=0.35",
        "-af", "bandpass=f=750:width_type=h:w=900,afade=t=in:st=0:d=0.14,afade=t=out:st=0.16:d=0.19,volume=0.55",
        "-ar", "44100", "-ac", "2", whoosh_path,
    ])
    # Subtle UI pop: short warm sine blip
    run_ffmpeg([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", "sine=f=520:d=0.09:r=44100",
        "-af", "afade=t=in:st=0:d=0.01,afade=t=out:st=0.02:d=0.07,volume=0.22",
        "-ar", "44100", "-ac", "2", pop_path,
    ])
    return {"whoosh": whoosh_path, "pop": pop_path}


def master_voice_audio(in_mp3: str, out_audio: str):
    """Broadcast-grade voice polish: de-rumble, warm presence, gentle compression, -14 LUFS."""
    af = (
        "highpass=f=85,"
        "equalizer=f=240:t=q:w=1.2:g=1.8,"
        "equalizer=f=3200:t=q:w=1.4:g=2.4,"
        "acompressor=threshold=-18dB:ratio=2.8:attack=12:release=140:makeup=2,"
        "loudnorm=I=-14:TP=-1.5:LRA=7,"
        "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    )
    run_ffmpeg(["ffmpeg", "-y", "-i", in_mp3, "-af", af, out_audio])


# ==============================================================================
# TTS & HORMOZI WORD-BY-WORD ACTIVE CAPTIONS
# ==============================================================================
def apply_pronunciation(text: str) -> str:
    out = text
    for pattern, replacement in PRONUNCIATION_MAP.items():
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return out


def restore_display_spelling(text: str) -> str:
    out = text
    for pattern, replacement in RESTORE_SPELLING_MAP:
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return out


def resolve_voice(script: dict) -> tuple:
    pref = str(script.get("voice_pref", "")).strip().lower()
    voice = VOICE_ALIASES.get(pref, pref if pref.startswith("en-") else DEFAULT_VOICE)
    rate = str(script.get("tts_rate", DEFAULT_TTS_RATE)).strip() or DEFAULT_TTS_RATE
    if not (rate.startswith("+") or rate.startswith("-")) or not rate.endswith("%"):
        rate = DEFAULT_TTS_RATE
    return voice, rate


async def _synthesize_with_subs(text: str, out_mp3: str, voice: str, rate: str):
    spoken = apply_pronunciation(text)
    communicate = edge_tts.Communicate(spoken, voice, rate=rate)
    submaker = edge_tts.SubMaker()
    audio_bytes = bytearray()

    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_bytes.extend(chunk["data"])
        elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
            submaker.feed(chunk)

    with open(out_mp3, "wb") as f:
        f.write(audio_bytes)
    return submaker.cues


def generate_tts_safe(text: str, out_mp3: str, voice: str, rate: str, retries: int = 3):
    last_err = None
    voices_to_try = [voice, "en-IN-NeerjaNeural", "en-IN-PrabhatNeural"]
    for attempt in range(retries):
        v = voices_to_try[min(attempt, len(voices_to_try) - 1)]
        try:
            cues = asyncio.run(_synthesize_with_subs(text, out_mp3, v, rate))
            dur = get_media_duration(out_mp3)
            if dur > 0.45:
                return cues, dur
            last_err = RuntimeError(f"Generated TTS audio too short ({dur:.2f}s)")
        except Exception as e:
            last_err = e
    raise RuntimeError(f"TTS failed after {retries} attempts: {last_err}")


def format_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs == 100:
        s += 1
        cs = 0
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def build_hormozi_ass_subtitles(
    cues,
    fallback_text: str,
    total_dur: float,
    out_ass: str,
    group_size: int = 3,
    hook_banner: str = "",
):
    """Active word-by-word yellow highlight captions + optional 0-3s top hook pill."""
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Kinetic,{FONT_NAME},86,&H00FFFFFF,&H0000FFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,2,0,1,9,5,2,80,140,470,1
Style: HookPill,{FONT_NAME},54,&H0000FFFF,&H00FFFFFF,&H00121212,&HD0000000,-1,0,0,0,100,100,3,0,3,18,0,8,70,70,190,1
Style: Watermark,{FONT_NAME},30,&H77FFFFFF,&H77FFFFFF,&HAA000000,&H00000000,-1,0,0,0,100,100,1,0,1,2,0,7,48,48,75,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []

    if CHANNEL_WATERMARK:
        events.append(
            f"Dialogue: 1,0:00:00.00,{format_ass_time(total_dur + 0.5)},Watermark,,0,0,0,,{CHANNEL_WATERMARK}"
        )

    if hook_banner:
        clean_hook = hook_banner.upper().replace("{", "").replace("}", "")[:42]
        banner_end = min(total_dur, 3.2)
        events.append(
            f"Dialogue: 2,0:00:00.05,{format_ass_time(banner_end)},HookPill,,0,0,0,,"
            r"{\fad(120,200)}" + clean_hook
        )

    words_timed = []
    for cue in cues:
        start_s = cue.start.total_seconds()
        end_s = cue.end.total_seconds()
        txt = restore_display_spelling(str(cue.content).strip())
        if not txt:
            continue
        parts = txt.split()
        if len(parts) == 1:
            words_timed.append((start_s, end_s, parts[0]))
        else:
            step = max(0.07, (end_s - start_s) / len(parts))
            for i, p in enumerate(parts):
                words_timed.append((start_s + i * step, start_s + (i + 1) * step, p))

    if not words_timed:
        parts = fallback_text.split()
        step = total_dur / max(len(parts), 1)
        words_timed = [(i * step, (i + 1) * step, p) for i, p in enumerate(parts)]

    # Emit Hormozi active-word highlight events
    for i in range(0, len(words_timed), group_size):
        chunk = words_timed[i:i + group_size]
        for active_idx, (w_start, w_end, _) in enumerate(chunk):
            styled_words = []
            for j, (_, _, word_txt) in enumerate(chunk):
                clean_w = word_txt.upper().replace("{", "").replace("}", "")
                if j == active_idx:
                    styled_words.append(
                        r"{\c&H0000FFFF&\fscx112\fscy112\t(0,80,\fscx103\fscy103)}"
                        + clean_w
                        + r"{\c&H00FFFFFF&\fscx100\fscy100}"
                    )
                else:
                    styled_words.append(clean_w)
            line_text = " ".join(styled_words)
            end_t = chunk[active_idx + 1][0] if active_idx + 1 < len(chunk) else max(w_end, w_start + 0.12)
            events.append(
                f"Dialogue: 0,{format_ass_time(w_start)},{format_ass_time(end_t)},Kinetic,,0,0,0,,{line_text}"
            )

    with open(out_ass, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")


# ==============================================================================
# 3-LAYER 100% FREE PRECISION VISUAL ENGINE
# Layer 1: Wikimedia Commons / Wikipedia (real people, brands, hardware)
# Layer 2: Pollinations Free Hero Art (0-3s hook shot, 1 per Short, $0)
# Layer 3: Pixabay High-Res Vertical Photos + Motion Film B-Roll
# ==============================================================================
def is_image_sharp(img_path: str, min_variance: float = 40.0) -> bool:
    img = cv2.imread(img_path)
    if img is None:
        return False
    h, w = img.shape[:2]
    if w < 420 or h < 420:
        return False
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return cv2.Laplacian(gray, cv2.CV_64F).var() >= min_variance


def is_clip_sharp(video_path: str, min_variance: float = 42.0) -> bool:
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total > 10:
        cap.set(cv2.CAP_PROP_POS_FRAMES, total // 3)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        return True
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.Laplacian(gray, cv2.CV_64F).var() >= min_variance


def clean_query(query: str) -> str:
    words = [w for w in re.sub(r"[^a-zA-Z0-9\s]", " ", query.lower()).split() if w not in BANNED_QUERY_TERMS]
    cleaned = " ".join(words[:4]).strip()
    return cleaned if cleaned else "modern tech workspace"


def fetch_wikimedia_entity_photo(entity: str, out_path: str, used_urls: set) -> bool:
    """Fetch real editorial photo of a named person, company, or product (100% free, no key)."""
    if not entity or len(entity.strip()) < 2:
        return False
    try:
        search_r = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": entity.strip(),
                "srlimit": 2,
                "format": "json",
            },
            headers=HTTP_HEADERS,
            timeout=15,
        )
        if search_r.status_code == 200:
            results = search_r.json().get("query", {}).get("search", [])
            for res in results:
                title = res.get("title", "")
                if not title:
                    continue
                img_r = requests.get(
                    "https://en.wikipedia.org/w/api.php",
                    params={
                        "action": "query",
                        "titles": title,
                        "prop": "pageimages",
                        "pithumbsize": 1200,
                        "format": "json",
                    },
                    headers=HTTP_HEADERS,
                    timeout=15,
                )
                pages = img_r.json().get("query", {}).get("pages", {})
                for page in pages.values():
                    thumb = page.get("thumbnail", {}).get("source", "")
                    if not thumb or thumb in used_urls or thumb.lower().endswith(".svg.png"):
                        continue
                    ir = requests.get(thumb, headers=HTTP_HEADERS, timeout=25)
                    if ir.status_code == 200 and len(ir.content) > 25_000:
                        with open(out_path, "wb") as f:
                            f.write(ir.content)
                        if is_image_sharp(out_path, min_variance=28.0):
                            used_urls.add(thumb)
                            return True
    except Exception as e:
        print(f"Wikimedia lookup skipped for '{entity}': {e}")
    return False


def fetch_pollinations_hero_image(prompt: str, out_path: str) -> bool:
    """Generate 1 bespoke 9:16 editorial hook image via Pollinations Free API Classic ($0, no key)."""
    if not prompt or len(prompt.strip()) < 8:
        return False
    try:
        full_prompt = f"{prompt.strip()}, ultra detailed editorial tech photography, cinematic dark lighting, vertical 9:16 composition, no text, no watermark"
        encoded = urllib.parse.quote(full_prompt)
        url = f"https://image.pollinations.ai/prompt/{encoded}?width=576&height=1024&nologo=true&seed={abs(hash(prompt)) % 99999}"
        r = requests.get(url, headers=HTTP_HEADERS, timeout=35)
        if r.status_code == 200 and len(r.content) > 30_000 and "image" in r.headers.get("Content-Type", ""):
            with open(out_path, "wb") as f:
                f.write(r.content)
            if is_image_sharp(out_path, min_variance=25.0):
                return True
    except Exception as e:
        print(f"Pollinations hook image skipped (falling back cleanly): {e}")
    return False


def fetch_pixabay_photo(query: str, out_path: str, used_ids: set) -> bool:
    """Fetch high-res vertical photo from Pixabay Images API (uses existing PIXABAY_API_KEY)."""
    try:
        r = requests.get(
            "https://pixabay.com/api/",
            params={
                "key": PIXABAY_API_KEY,
                "q": clean_query(query),
                "image_type": "photo",
                "orientation": "vertical",
                "per_page": 15,
                "safesearch": "true",
            },
            timeout=20,
        )
        if r.status_code != 200:
            return False
        hits = r.json().get("hits", [])
        if len(hits) < 3:
            r2 = requests.get(
                "https://pixabay.com/api/",
                params={
                    "key": PIXABAY_API_KEY,
                    "q": clean_query(query),
                    "image_type": "photo",
                    "per_page": 15,
                    "safesearch": "true",
                },
                timeout=20,
            )
            if r2.status_code == 200:
                hits.extend(r2.json().get("hits", []))

        for hit in hits:
            pid = f"img_{hit.get('id')}"
            if pid in used_ids:
                continue
            img_url = hit.get("largeImageURL") or hit.get("webformatURL")
            if not img_url:
                continue
            ir = requests.get(img_url, timeout=30)
            if ir.status_code == 200 and len(ir.content) > 30_000:
                with open(out_path, "wb") as f:
                    f.write(ir.content)
                if is_image_sharp(out_path):
                    used_ids.add(pid)
                    return True
    except Exception as e:
        print(f"Pixabay photo error for '{query}': {e}")
    return False


def fetch_pixabay_clip(query: str, out_path: str, used_ids: set) -> bool:
    """Fetch crisp film B-roll from Pixabay Videos API."""
    try:
        r = requests.get(
            "https://pixabay.com/api/videos/",
            params={
                "key": PIXABAY_API_KEY,
                "q": clean_query(query),
                "video_type": "film",
                "per_page": 15,
                "safesearch": "true",
            },
            timeout=20,
        )
        if r.status_code != 200:
            return False

        hits = r.json().get("hits", [])

        def hit_score(h):
            v = h.get("videos", {}).get("large") or h.get("videos", {}).get("medium") or {}
            w, ht = v.get("width", 1920), v.get("height", 1080)
            return (ht / max(w, 1), h.get("views", 0))

        hits.sort(key=hit_score, reverse=True)

        for hit in hits:
            vid_id = f"vid_{hit.get('id')}"
            if vid_id in used_ids:
                continue
            videos = hit.get("videos", {})
            candidate = videos.get("large") or videos.get("medium") or videos.get("small")
            video_url = candidate.get("url") if isinstance(candidate, dict) else None
            if not video_url:
                continue
            vr = requests.get(video_url, timeout=45)
            if vr.status_code == 200 and len(vr.content) > 60_000:
                with open(out_path, "wb") as f:
                    f.write(vr.content)
                if is_clip_sharp(out_path):
                    used_ids.add(vid_id)
                    return True
    except Exception as e:
        print(f"Pixabay video error for '{query}': {e}")
    return False


# ==============================================================================
# MOTION RENDERING (4 DYNAMIC CAMERA PRESETS + CINEMATIC GRADE)
# ==============================================================================
def render_photo_beat(img_in: str, dur: float, out_mp4: str, motion_idx: int):
    """Turn a high-res photo into a smooth 30fps animated vertical beat with varied Ken Burns motion."""
    frames = max(15, int(math.ceil(dur * 30)))
    mode = motion_idx % 4

    if mode == 0:
        zp = f"zoompan=z='min(1.0+0.12*on/{frames},1.14)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30"
    elif mode == 1:
        zp = f"zoompan=z='max(1.14-0.12*on/{frames},1.0)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30"
    elif mode == 2:
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30"
    else:
        zp = f"zoompan=z='1.12':x='(iw-iw/zoom)*(1-on/{frames})':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30"

    vf = (
        "scale=2160:3840:force_original_aspect_ratio=increase,"
        "crop=2160:3840,"
        f"{zp},setsar=1,"
        "eq=brightness=-0.04:contrast=1.12:saturation=1.06,"
        "vignette=PI/5,"
        "drawbox=x=0:y=1180:w=1080:h=540:color=black@0.38:t=fill"
    )
    run_ffmpeg([
        "ffmpeg", "-y", "-i", img_in,
        "-t", f"{dur:.2f}", "-vf", vf,
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
        out_mp4,
    ])


def render_video_beat(video_in: str, dur: float, out_mp4: str, motion_idx: int):
    """Turn a video B-roll clip into a crisp, gently drifting 9:16 vertical beat."""
    drift = "x='(iw-1080)/2 + 36*sin(t*0.8)'" if motion_idx % 2 == 0 else "x='(iw-1080)/2 - 36*sin(t*0.8)'"
    vf = (
        "scale=1200:2134:force_original_aspect_ratio=increase,"
        f"crop=1080:1920:{drift}:y='(ih-1920)/2',setsar=1,fps=30,"
        "eq=brightness=-0.04:contrast=1.12:saturation=1.04,"
        "vignette=PI/5,"
        "drawbox=x=0:y=1180:w=1080:h=540:color=black@0.38:t=fill"
    )
    run_ffmpeg([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", video_in,
        "-t", f"{dur:.2f}", "-vf", vf,
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
        out_mp4,
    ])


# ==============================================================================
# SCENE ASSEMBLY: XFADE TRANSITIONS + PROCEDURAL SFX + PROGRESS BAR + DUCKING
# ==============================================================================
def assemble_final_short(scene_items: list, final_mp4: str, tmpdir: str):
    sfx_files = generate_procedural_sfx(tmpdir)
    rendered_scenes = []
    probed_durs = []

    for i, item in enumerate(scene_items):
        out_scene = os.path.join(tmpdir, f"scene_final_{i}.mp4")
        escaped_ass = item["ass"].replace("\\", "/").replace(":", "\\:")

        sfx_kind = str(item.get("sfx", "whoosh")).lower()
        sfx_path = sfx_files.get(sfx_kind) if i > 0 and sfx_kind in sfx_files else None

        if sfx_path:
            run_ffmpeg([
                "ffmpeg", "-y", "-i", item["video"], "-i", item["audio"], "-i", sfx_path,
                "-vf", f"ass='{escaped_ass}',setsar=1,fps=30",
                "-filter_complex",
                "[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,apad[v_a];"
                "[2:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[s_a];"
                "[v_a][s_a]amix=inputs=2:duration=first:normalize=0[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-t", f"{item['dur']:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", out_scene,
            ])
        else:
            run_ffmpeg([
                "ffmpeg", "-y", "-i", item["video"], "-i", item["audio"],
                "-vf", f"ass='{escaped_ass}',setsar=1,fps=30",
                "-t", f"{item['dur']:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-af", "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,apad",
                "-shortest", out_scene,
            ])
        rendered_scenes.append(out_scene)
        probed_durs.append(get_media_duration(out_scene))

    n = len(rendered_scenes)
    xfade_d = 0.22
    can_xfade = n > 1 and all(d > 0.7 for d in probed_durs)

    inputs = []
    for p in rendered_scenes:
        inputs.extend(["-i", p])

    transitions = ["smoothleft", "fadeblack", "wipeleft", "smoothup", "dissolve"]
    filter_parts = []

    if can_xfade:
        for i in range(n):
            filter_parts.append(f"[{i}:v]scale=1080:1920,setsar=1,fps=30,format=yuv420p[v{i}]")
            filter_parts.append(f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a{i}]")

        cur_v = "[v0]"
        cur_a = "[a0]"
        cumulative = probed_durs[0]

        for i in range(1, n):
            offset = max(0.1, cumulative - xfade_d)
            tr = transitions[(i - 1) % len(transitions)]
            nxt_v = f"[vx{i}]" if i < n - 1 else "[vraw]"
            nxt_a = f"[ax{i}]" if i < n - 1 else "[acat]"
            filter_parts.append(f"{cur_v}[v{i}]xfade=transition={tr}:duration={xfade_d:.2f}:offset={offset:.2f}{nxt_v}")
            filter_parts.append(f"{cur_a}[a{i}]acrossfade=d={xfade_d:.2f}:c1=tri:c2=tri{nxt_a}")
            cur_v = nxt_v
            cur_a = nxt_a
            cumulative = offset + probed_durs[i]

        total_est = max(1.0, cumulative)
    else:
        concat_inputs = []
        for i in range(n):
            filter_parts.append(f"[{i}:v]scale=1080:1920,setsar=1,fps=30,format=yuv420p[v{i}]")
            filter_parts.append(f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a{i}]")
            concat_inputs.append(f"[v{i}][a{i}]")
        filter_parts.append("".join(concat_inputs) + f"concat=n={n}:v=1:a=1[vraw][acat]")
        total_est = max(1.0, sum(probed_durs))

    # Sleek gold animated progress bar along top edge
    filter_parts.append(
        f"[vraw]drawbox=x=0:y=0:w=1080:h=10:color=black@0.45:t=fill,"
        f"drawbox=x=0:y=0:w='min(1080,1080*t/{total_est:.2f})':h=10:color=0xFFD700@0.95:t=fill[vout]"
    )

    # Mix background music with automatic sidechain ducking whenever voice speaks
    if os.path.exists(BGM_PATH):
        bgm_idx = n
        inputs.extend(["-stream_loop", "-1", "-i", BGM_PATH])
        filter_parts.append(
            f"[acat]asplit=2[voice_main][voice_sc];"
            f"[{bgm_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume=0.14[bg_raw];"
            f"[bg_raw][voice_sc]sidechaincompress=threshold=0.02:ratio=6:attack=15:release=260[bg_ducked];"
            f"[voice_main][bg_ducked]amix=inputs=2:duration=first:normalize=0[aout]"
        )
        map_args = ["-map", "[vout]", "-map", "[aout]"]
    else:
        map_args = ["-map", "[vout]", "-map", "[acat]"]

    # Hard 58-second YouTube Shorts cap + clean <18MB bitrate so Telegram getFile always works
    run_ffmpeg([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        *map_args,
        "-t", "58.0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-maxrate", "2400k", "-bufsize", "4800k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        final_mp4,
    ])


# ==============================================================================
# MAIN VIDEO BUILDER (Multi-Beat 2.2s Visual Engine + Mastered Indian Voice)
# ==============================================================================
def build_video_from_script(script: dict, idea_id: str, tmpdir: str, final_mp4: str, send_vo_sample: bool = False):
    scenes = script.get("scenes", [])
    if not scenes:
        raise ValueError("Script JSON has no scenes.")

    voice, tts_rate = resolve_voice(script)
    print(f"Rendering {idea_id} with voice={voice}, rate={tts_rate}")

    vo_ref = ""
    if send_vo_sample:
        full_vo = str(script.get("voiceover_full", "")).strip()
        if full_vo:
            raw_full = os.path.join(tmpdir, f"{idea_id}_vo_raw.mp3")
            mastered_full = os.path.join(tmpdir, f"{idea_id}_voiceover.mp3")
            generate_tts_safe(full_vo, raw_full, voice, tts_rate)
            master_voice_audio(raw_full, mastered_full)
            vo_ref = send_telegram_file(mastered_full, f"🎙️ Voiceover sample ({voice}) for {idea_id}", kind="audio")

    used_ids = set()
    used_wiki_urls = set()
    fallback_queries = [
        "modern office laptop",
        "smartphone hand closeup",
        "developer coding monitor",
        "server room technology",
        "typing keyboard dark",
        "tech startup desk",
        "microchip circuit board",
    ]

    scene_items = []
    global_beat_idx = 0
    hook_banner = str(script.get("hook_banner", "")).strip()
    hook_img_prompt = str(script.get("hook_image_prompt", "")).strip()

    for idx, s in enumerate(scenes):
        vo_text = str(s.get("voiceover", "")).strip()
        if not vo_text:
            continue

        raw_mp3 = os.path.join(tmpdir, f"s_{idx}_raw.mp3")
        master_wav = os.path.join(tmpdir, f"s_{idx}_master.wav")
        s_ass = os.path.join(tmpdir, f"s_{idx}.ass")

        cues, audio_dur = generate_tts_safe(vo_text, raw_mp3, voice, tts_rate)
        master_voice_audio(raw_mp3, master_wav)
        scene_dur = audio_dur + 0.14

        build_hormozi_ass_subtitles(
            cues,
            vo_text,
            audio_dur,
            s_ass,
            group_size=3,
            hook_banner=hook_banner if idx == 0 else "",
        )

        # Snappy 2.0-2.5s visual pacing (more images/cuts, zero dragging)
        raw_beats = s.get("visual_beats")
        target_beats = max(2, min(4, int(math.ceil(scene_dur / 2.3))))

        beats = []
        if isinstance(raw_beats, list) and len(raw_beats) > 0:
            for b in raw_beats:
                if isinstance(b, dict):
                    beats.append({
                        "entity_query": str(b.get("entity_query", "")).strip(),
                        "stock_query": str(b.get("stock_query", s.get("visual_cue", "tech workspace"))).strip(),
                        "media_pref": str(b.get("media_pref", "photo")).strip().lower(),
                    })
        while len(beats) < target_beats:
            fq = fallback_queries[(idx + len(beats)) % len(fallback_queries)]
            beats.append({
                "entity_query": "",
                "stock_query": str(s.get("visual_cue", fq)).strip() if len(beats) == 0 else fq,
                "media_pref": "photo" if len(beats) % 2 == 0 else "video",
            })
        beats = beats[:target_beats]

        beat_dur = scene_dur / len(beats)
        beat_mp4s = []

        for b_idx, beat in enumerate(beats):
            beat_out = os.path.join(tmpdir, f"s_{idx}_beat_{b_idx}.mp4")
            got_visual = False

            # Layer 2: Bespoke 9:16 AI Hook Art on Scene 1 Beat 1 (1 per video, $0)
            if idx == 0 and b_idx == 0 and hook_img_prompt:
                hero_img = os.path.join(tmpdir, "hook_hero.jpg")
                if fetch_pollinations_hero_image(hook_img_prompt, hero_img):
                    render_photo_beat(hero_img, beat_dur, beat_out, global_beat_idx)
                    got_visual = True

            # Layer 1: Real Wikimedia Commons photo for named people/brands/products
            if not got_visual and beat["entity_query"]:
                wiki_img = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_wiki.jpg")
                if fetch_wikimedia_entity_photo(beat["entity_query"], wiki_img, used_wiki_urls):
                    render_photo_beat(wiki_img, beat_dur, beat_out, global_beat_idx)
                    got_visual = True

            # Layer 3: Pixabay Photos (animated Ken Burns) or Pixabay Motion B-Roll
            if not got_visual:
                prefer_photo = beat["media_pref"] != "video"
                q = beat["stock_query"]

                if prefer_photo:
                    px_img = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_px.jpg")
                    if fetch_pixabay_photo(q, px_img, used_ids):
                        render_photo_beat(px_img, beat_dur, beat_out, global_beat_idx)
                        got_visual = True
                    else:
                        px_vid = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_px.mp4")
                        if fetch_pixabay_clip(q, px_vid, used_ids):
                            render_video_beat(px_vid, beat_dur, beat_out, global_beat_idx)
                            got_visual = True
                else:
                    px_vid = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_px.mp4")
                    if fetch_pixabay_clip(q, px_vid, used_ids):
                        render_video_beat(px_vid, beat_dur, beat_out, global_beat_idx)
                        got_visual = True
                    else:
                        px_img = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_px.jpg")
                        if fetch_pixabay_photo(q, px_img, used_ids):
                            render_photo_beat(px_img, beat_dur, beat_out, global_beat_idx)
                            got_visual = True

            # Rock-solid fallback so a render never crashes on a niche keyword
            if not got_visual:
                for fq in fallback_queries:
                    px_img = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_fb.jpg")
                    if fetch_pixabay_photo(fq, px_img, used_ids):
                        render_photo_beat(px_img, beat_dur, beat_out, global_beat_idx)
                        got_visual = True
                        break
                    px_vid = os.path.join(tmpdir, f"s_{idx}_b_{b_idx}_fb.mp4")
                    if fetch_pixabay_clip(fq, px_vid, used_ids):
                        render_video_beat(px_vid, beat_dur, beat_out, global_beat_idx)
                        got_visual = True
                        break

            if not got_visual:
                raise RuntimeError(f"No visual found for scene {idx + 1} beat {b_idx + 1}")

            beat_mp4s.append(beat_out)
            global_beat_idx += 1

        v_scene = os.path.join(tmpdir, f"s_{idx}_v.mp4")
        if len(beat_mp4s) == 1:
            v_scene = beat_mp4s[0]
        else:
            plist = os.path.join(tmpdir, f"s_{idx}_plist.txt")
            with open(plist, "w") as f:
                for bp in beat_mp4s:
                    f.write(f"file '{bp}'\n")
            run_ffmpeg([
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", plist,
                "-c", "copy", v_scene,
            ])

        scene_items.append({
            "video": v_scene,
            "audio": master_wav,
            "ass": s_ass,
            "dur": scene_dur,
            "sfx": s.get("sfx", "whoosh"),
        })

    if not scene_items:
        raise ValueError("No valid scenes rendered.")

    assemble_final_short(scene_items, final_mp4, tmpdir)
    return len(scene_items), global_beat_idx, vo_ref


# ==============================================================================
# PUBLIC YOUTUBE UPLOADER WITH RICH SEO METADATA
# ==============================================================================
def upload_short_to_youtube(video_path: str, script: dict, privacy: str = YT_PRIVACY) -> str:
    youtube = get_youtube_client()

    raw_title = str(script.get("title", "AI Breakthrough Explained")).strip()
    if "#shorts" not in raw_title.lower():
        raw_title = f"{raw_title} #Shorts"
    title = raw_title[:100]

    desc = str(script.get("description", "")).strip()
    cta = str(script.get("cta", "")).strip()
    summary = str(script.get("script_summary", "")).strip()

    hashtags = script.get("hashtags", ["#Shorts", "#AI", "#TechNews", "#SanyLabs"])
    if not isinstance(hashtags, list) or not hashtags:
        hashtags = ["#Shorts", "#AI", "#TechNews", "#SanyLabs"]
    hashtag_line = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags[:6])
    if "#shorts" not in hashtag_line.lower():
        hashtag_line = f"#Shorts {hashtag_line}"

    desc_parts = [
        p for p in [
            desc or summary,
            f"💬 {cta}" if cta else "",
            "🔔 Subscribe to Sany Labs for daily 60-second AI breakdowns!",
            hashtag_line,
        ] if p
    ]
    full_description = "\n\n".join(desc_parts)[:5000]

    tags = script.get("tags", ["AI", "Artificial Intelligence", "Tech News", "AI Shorts", "Sany Labs", "Shorts"])
    if not isinstance(tags, list):
        tags = ["AI", "Tech Shorts", "Sany Labs", "Shorts"]
    clean_tags = []
    for t in tags:
        t_clean = str(t).replace("#", "").strip()[:30]
        if t_clean and t_clean not in clean_tags:
            clean_tags.append(t_clean)
    clean_tags = clean_tags[:15]

    body = {
        "snippet": {
            "title": title,
            "description": full_description,
            "tags": clean_tags,
            "categoryId": "28",  # Science & Technology
            "defaultLanguage": "en-IN",
            "defaultAudioLanguage": "en-IN",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=-1, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()

    video_id = resp["id"]
    return f"https://youtube.com/shorts/{video_id}"


# ==============================================================================
# PIPELINE ORCHESTRATORS (Case-Insensitive & Exact-File Upload)
# ==============================================================================
def process_queued_rows():
    gc, drive = get_google_clients()
    sheet = gc.open_by_key(SPREADSHEET_ID).worksheet("04_Scripts_Production")
    rows = sheet.get_all_values()
    if len(rows) < 2:
        print("No rows in 04_Scripts_Production.")
        return

    headers = rows[0]
    col = {h.strip(): i + 1 for i, h in enumerate(headers)}
    found_queued = False

    for r_idx in range(1, len(rows)):
        row = rows[r_idx]
        sheet_row_num = r_idx + 1
        render_status = row[col["Render_Status"] - 1].strip().lower()
        script_approval = row[col["Script_Approval"] - 1].strip().lower()

        if render_status != "queued" or script_approval != "approved":
            continue

        found_queued = True
        idea_id = row[col["Idea_ID"] - 1].strip()
        script_url = row[col["Script_Doc_Drive_URL"] - 1].strip()
        file_id = extract_drive_file_id(script_url)
        if not file_id:
            sheet.update_cell(sheet_row_num, col["Render_Status"], "Failed")
            send_telegram(f"❌ Render failed for {idea_id}: Invalid Script Drive URL.")
            continue

        sheet.update_cell(sheet_row_num, col["Render_Status"], "Rendering")

        try:
            raw_json = drive.files().get_media(fileId=file_id).execute().decode("utf-8")
            script = json.loads(raw_json)

            with tempfile.TemporaryDirectory() as tmpdir:
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_short.mp4")
                num_scenes, num_beats, vo_ref = build_video_from_script(
                    script, idea_id, tmpdir, final_mp4, send_vo_sample=True
                )
                if vo_ref and "Voiceover_Sample_Drive_URL" in col:
                    sheet.update_cell(sheet_row_num, col["Voiceover_Sample_Drive_URL"], vo_ref)

                dur_sec = get_media_duration(final_mp4)
                short_ref = send_telegram_file(
                    final_mp4,
                    f"🎬 Short Ready — {idea_id}\n"
                    f"Title: {script.get('title', idea_id)}\n"
                    f"Stats: {dur_sec:.1f}s | {num_scenes} scenes | {num_beats} visual cuts\n"
                    f"Privacy on Post: {YT_PRIVACY.upper()}",
                    kind="video",
                    idea_id=idea_id,
                )

                sheet.update_cell(sheet_row_num, col["Final_Short_Drive_URL"], short_ref)
                sheet.update_cell(sheet_row_num, col["Render_Status"], "Done")

        except Exception as e:
            sheet.update_cell(sheet_row_num, col["Render_Status"], "Failed")
            send_telegram(f"❌ Render error for {idea_id}: {e}")
            raise

    if not found_queued:
        print("No rows with Script_Approval=Approved and Render_Status=Queued.")


def process_approved_uploads():
    gc, drive = get_google_clients()
    sheet = gc.open_by_key(SPREADSHEET_ID).worksheet("04_Scripts_Production")
    rows = sheet.get_all_values()
    if len(rows) < 2:
        return

    headers = rows[0]
    col = {h.strip(): i + 1 for i, h in enumerate(headers)}
    found_upload = False

    for r_idx in range(1, len(rows)):
        row = rows[r_idx]
        sheet_row_num = r_idx + 1
        render_status = row[col["Render_Status"] - 1].strip().lower()
        upload_approval = row[col["Upload_Approval"] - 1].strip().lower()
        yt_url = row[col["YouTube_Short_URL"] - 1].strip()

        if render_status != "done" or upload_approval != "approved" or yt_url:
            continue

        found_upload = True
        idea_id = row[col["Idea_ID"] - 1].strip()
        script_url = row[col["Script_Doc_Drive_URL"] - 1].strip()
        saved_short_ref = row[col["Final_Short_Drive_URL"] - 1].strip()
        file_id = extract_drive_file_id(script_url)
        if not file_id:
            send_telegram(f"⚠️ YouTube upload skipped for {idea_id}: Invalid Script Drive URL.")
            continue

        try:
            raw_json = drive.files().get_media(fileId=file_id).execute().decode("utf-8")
            script = json.loads(raw_json)

            with tempfile.TemporaryDirectory() as tmpdir:
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_upload.mp4")

                # Upload the EXACT approved preview video from Telegram in ~15 seconds
                got_exact = False
                if saved_short_ref.startswith("tg_file:"):
                    tg_fid = saved_short_ref.replace("tg_file:", "", 1).strip()
                    got_exact = download_telegram_file(tg_fid, final_mp4)
                    if got_exact:
                        print(f"Downloaded exact approved Short for {idea_id} from Telegram!")

                if not got_exact:
                    print(f"No cached Telegram file_id for {idea_id}; rendering clean upload copy...")
                    build_video_from_script(script, idea_id, tmpdir, final_mp4, send_vo_sample=False)

                url = upload_short_to_youtube(final_mp4, script, privacy=YT_PRIVACY)
                sheet.update_cell(sheet_row_num, col["YouTube_Short_URL"], url)
                send_telegram(
                    f"🚀 LIVE on YouTube ({YT_PRIVACY.upper()}) — {idea_id}!\n\n"
                    f"Title: {script.get('title', idea_id)}\n"
                    f"Link: {url}"
                )
        except Exception as e:
            send_telegram(f"❌ YouTube upload error for {idea_id}: {e}")
            raise

    if not found_upload:
        print("No rows with Render_Status=Done, Upload_Approval=Approved, and empty YouTube_Short_URL.")


if __name__ == "__main__":
    process_queued_rows()
    process_approved_uploads()
