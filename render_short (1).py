import asyncio
import json
import os
import re
import subprocess
import tempfile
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

VOICE = os.environ.get("TTS_VOICE", "en-IN-PrabhatNeural")
TTS_RATE = os.environ.get("TTS_RATE", "+12%")
YT_PRIVACY = os.environ.get("YT_PRIVACY", "unlisted")  # Switch to "public" after your first test upload
BGM_PATH = "bgm.mp3"
FONT_NAME = "Montserrat"

# Fix TTS pronunciation without changing on-screen caption spelling
PRONUNCIATION_MAP = {
    r"\bGrok\b": "Grock",
    r"\bElon\b": "Ee-lon",
    r"\bOpenAI\b": "Open A I",
    r"\bChatGPT\b": "Chat G P T",
    r"\bAI\b": "A I",
}

# Avoid generic/cliché stock clips
BANNED_QUERY_TERMS = ("binary", "matrix", "hologram", "dna", "anatomy", "bokeh", "abstract")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]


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
    data_payload = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption}

    if kind == "video" and idea_id:
        data_payload["reply_markup"] = json.dumps({
            "inline_keyboard": [
                [
                    {"text": "🚀 Post to YouTube", "callback_data": f"POST:{idea_id}"},
                    {"text": "🔄 Regenerate", "callback_data": f"REGEN:{idea_id}"},
                ]
            ]
        })

    with open(file_path, "rb") as f:
        res = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{endpoint}",
            data=data_payload,
            files={field: f},
            timeout=120,
        )
    data = res.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {endpoint} failed: {data}")
    return f"tg_msg:{data['result']['message_id']}"


def run_ffmpeg(cmd: list):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err_tail = "\n".join(res.stderr.strip().splitlines()[-12:])
        raise RuntimeError(f"FFmpeg failed ({res.returncode}):\n{err_tail}")


def apply_pronunciation(text: str) -> str:
    out = text
    for pattern, replacement in PRONUNCIATION_MAP.items():
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return out


def restore_display_spelling(text: str) -> str:
    text = re.sub(r"\bGrock\b", "Grok", text, flags=re.IGNORECASE)
    text = re.sub(r"\bEe-lon\b", "Elon", text, flags=re.IGNORECASE)
    text = re.sub(r"\bOpen A I\b", "OpenAI", text, flags=re.IGNORECASE)
    text = re.sub(r"\bChat G P T\b", "ChatGPT", text, flags=re.IGNORECASE)
    text = re.sub(r"\bA I\b", "AI", text, flags=re.IGNORECASE)
    return text


def is_clip_sharp(video_path: str, min_variance: float = 45.0) -> bool:
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total > 10:
        cap.set(cv2.CAP_PROP_POS_FRAMES, total // 3)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        return True
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    variance = cv2.Laplacian(gray, cv2.CV_64F).var()
    return variance >= min_variance


def clean_query(query: str) -> str:
    words = [w for w in query.lower().split() if w not in BANNED_QUERY_TERMS]
    cleaned = " ".join(words).strip()
    return cleaned if cleaned else "modern tech workspace"


def fetch_pixabay_clip(query: str, out_path: str, used_ids: set) -> bool:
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
        ratio = ht / max(w, 1)
        return (ratio, h.get("views", 0))

    hits.sort(key=hit_score, reverse=True)

    for hit in hits:
        vid_id = hit.get("id")
        if vid_id in used_ids:
            continue
        videos = hit.get("videos", {})
        candidate = videos.get("large") or videos.get("medium") or videos.get("small")
        video_url = candidate.get("url") if isinstance(candidate, dict) else None
        if not video_url:
            continue
        vr = requests.get(video_url, timeout=45)
        if vr.status_code == 200 and len(vr.content) > 60000:
            with open(out_path, "wb") as f:
                f.write(vr.content)
            if is_clip_sharp(out_path):
                used_ids.add(vid_id)
                return True
    return False


async def _synthesize_with_subs(text: str, out_mp3: str):
    spoken = apply_pronunciation(text)
    communicate = edge_tts.Communicate(spoken, VOICE, rate=TTS_RATE)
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


def get_audio_duration(path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]).decode().strip()
    return float(out)


def generate_tts_safe(text: str, out_mp3: str, retries: int = 3):
    last_err = None
    for _ in range(retries):
        try:
            cues = asyncio.run(_synthesize_with_subs(text, out_mp3))
            dur = get_audio_duration(out_mp3)
            if dur > 0.5:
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


def build_ass_subtitles(cues, fallback_text: str, total_dur: float, out_ass: str, group_size: int = 3):
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Kinetic,{FONT_NAME},82,&H0000FFFF,&H00FFFFFF,&H00000000,&H99000000,-1,0,0,0,100,100,2,0,1,8,4,2,70,70,420,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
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
            step = max(0.08, (end_s - start_s) / len(parts))
            for i, p in enumerate(parts):
                words_timed.append((start_s + i * step, start_s + (i + 1) * step, p))

    if not words_timed:
        parts = fallback_text.split()
        step = total_dur / max(len(parts), 1)
        words_timed = [(i * step, (i + 1) * step, p) for i, p in enumerate(parts)]

    for i in range(0, len(words_timed), group_size):
        chunk = words_timed[i:i + group_size]
        start_s = chunk[0][0]
        end_s = chunk[-1][1]
        label = " ".join(w[2] for w in chunk).upper().replace("{", "").replace("}", "")
        pop_tag = r"{\fscx110\fscy110\t(0,90,\fscx100\fscy100)}"
        events.append(
            f"Dialogue: 0,{format_ass_time(start_s)},{format_ass_time(end_s)},Kinetic,,0,0,0,,{pop_tag}{label}"
        )

    with open(out_ass, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")


def render_broll_segment(video_in: str, dur: float, out_mp4: str):
    vf = (
        "scale=1188:2112:force_original_aspect_ratio=increase,"
        "crop=1080:1920:x='(iw-1080)/2':y='(ih-1920)/2',setsar=1,"
        "zoompan=z='min(zoom+0.0008,1.08)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=30,"
        "eq=brightness=-0.05:contrast=1.12:saturation=0.90,"
        "drawbox=x=0:y=1180:w=1080:h=520:color=black@0.32:t=fill"
    )
    run_ffmpeg([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", video_in,
        "-t", f"{dur:.2f}", "-vf", vf,
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
        out_mp4,
    ])


def concat_scenes_and_mix(scene_pairs: list, final_mp4: str, tmpdir: str):
    rendered_scenes = []
    for i, (v_path, a_path, ass_path, dur) in enumerate(scene_pairs):
        out_scene = os.path.join(tmpdir, f"scene_final_{i}.mp4")
        escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
        run_ffmpeg([
            "ffmpeg", "-y", "-i", v_path, "-i", a_path,
            "-vf", f"ass='{escaped_ass}',setsar=1,fps=30",
            "-t", f"{dur:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-af", "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,apad",
            "-shortest",
            out_scene,
        ])
        rendered_scenes.append(out_scene)

    inputs = []
    norm_parts = []
    concat_inputs = []
    for i, p in enumerate(rendered_scenes):
        inputs.extend(["-i", p])
        norm_parts.append(f"[{i}:v]scale=1080:1920,setsar=1,fps=30[v{i}]")
        norm_parts.append(f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a{i}]")
        concat_inputs.append(f"[v{i}][a{i}]")

    n = len(rendered_scenes)
    concat_filter = ";".join(norm_parts) + ";" + "".join(concat_inputs) + f"concat=n={n}:v=1:a=1[vcat][acat]"

    if os.path.exists(BGM_PATH):
        bgm_idx = n
        inputs.extend(["-stream_loop", "-1", "-i", BGM_PATH])
        full_filter = (
            f"{concat_filter};"
            f"[{bgm_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,volume=0.10[bg];"
            f"[acat][bg]amix=inputs=2:duration=first:normalize=0[aout]"
        )
        map_args = ["-map", "[vcat]", "-map", "[aout]"]
    else:
        full_filter = concat_filter
        map_args = ["-map", "[vcat]", "-map", "[acat]"]

    run_ffmpeg([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", full_filter,
        *map_args,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        final_mp4,
    ])


def build_video_from_script(script: dict, idea_id: str, tmpdir: str, final_mp4: str, send_vo_sample: bool = False):
    scenes = script.get("scenes", [])
    if not scenes:
        raise ValueError("Script JSON has no scenes.")

    vo_ref = ""
    if send_vo_sample:
        full_vo = str(script.get("voiceover_full", "")).strip()
        if full_vo:
            full_mp3 = os.path.join(tmpdir, f"{idea_id}_voiceover.mp3")
            generate_tts_safe(full_vo, full_mp3)
            vo_ref = send_telegram_file(full_mp3, f"Voiceover sample for {idea_id}", kind="audio")

    used_clip_ids = set()
    fallback_queries = [
        "modern office laptop",
        "smartphone screen closeup",
        "typing keyboard dark",
        "tech workspace desk",
        "developer coding screen",
    ]
    scene_pairs = []

    for idx, s in enumerate(scenes):
        vo_text = str(s.get("voiceover", "")).strip()
        if not vo_text:
            continue

        s_mp3 = os.path.join(tmpdir, f"s_{idx}.mp3")
        s_ass = os.path.join(tmpdir, f"s_{idx}.ass")
        cues, audio_dur = generate_tts_safe(vo_text, s_mp3)
        scene_dur = audio_dur + 0.12
        build_ass_subtitles(cues, vo_text, audio_dur, s_ass, group_size=3)

        query = str(s.get("visual_cue", "modern office laptop")).strip()

        if scene_dur > 4.0:
            half = scene_dur / 2.0
            part_clips = []
            for p_idx in range(2):
                raw_p = os.path.join(tmpdir, f"s_{idx}_raw_{p_idx}.mp4")
                cut_p = os.path.join(tmpdir, f"s_{idx}_cut_{p_idx}.mp4")
                q = query if p_idx == 0 else fallback_queries[(idx + p_idx) % len(fallback_queries)]
                ok = fetch_pixabay_clip(q, raw_p, used_clip_ids)
                if not ok:
                    for fq in fallback_queries:
                        if fetch_pixabay_clip(fq, raw_p, used_clip_ids):
                            ok = True
                            break
                if not ok:
                    raise RuntimeError(f"Could not find sharp Pixabay clip for scene {idx + 1} part {p_idx + 1}")
                render_broll_segment(raw_p, half, cut_p)
                part_clips.append(cut_p)

            v_combined = os.path.join(tmpdir, f"s_{idx}_v.mp4")
            plist = os.path.join(tmpdir, f"s_{idx}_plist.txt")
            with open(plist, "w") as f:
                for cp in part_clips:
                    f.write(f"file '{cp}'\n")
            run_ffmpeg([
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", plist,
                "-c", "copy", v_combined,
            ])
        else:
            raw_p = os.path.join(tmpdir, f"s_{idx}_raw.mp4")
            v_combined = os.path.join(tmpdir, f"s_{idx}_v.mp4")
            ok = fetch_pixabay_clip(query, raw_p, used_clip_ids)
            if not ok:
                for fq in fallback_queries:
                    if fetch_pixabay_clip(fq, raw_p, used_clip_ids):
                        ok = True
                        break
            if not ok:
                raise RuntimeError(f"Could not find sharp Pixabay clip for scene {idx + 1}")
            render_broll_segment(raw_p, scene_dur, v_combined)

        scene_pairs.append((v_combined, s_mp3, s_ass, scene_dur))

    if not scene_pairs:
        raise ValueError("No valid scenes rendered.")

    concat_scenes_and_mix(scene_pairs, final_mp4, tmpdir)
    return len(scene_pairs), vo_ref


def upload_short_to_youtube(video_path: str, script: dict, privacy: str = YT_PRIVACY) -> str:
    youtube = get_youtube_client()
    raw_title = str(script.get("title", "AI Short")).strip()
    if "#shorts" not in raw_title.lower():
        raw_title = f"{raw_title} #Shorts"
    title = raw_title[:100]

    desc = str(script.get("description", "")).strip()
    cta = str(script.get("cta", "")).strip()
    full_description = f"{desc}\n\n{cta}\n\n#Shorts #AI #TechNews"[:5000]

    tags = script.get("tags", ["AI", "Tech Shorts", "Artificial Intelligence", "Shorts"])
    if not isinstance(tags, list):
        tags = ["AI", "Tech Shorts", "Shorts"]

    body = {
        "snippet": {
            "title": title,
            "description": full_description,
            "tags": [str(t)[:30] for t in tags][:15],
            "categoryId": "28",  # Science & Technology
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
        render_status = row[col["Render_Status"] - 1].strip()
        script_approval = row[col["Script_Approval"] - 1].strip()

        if render_status != "Queued" or script_approval != "Approved":
            continue

        found_queued = True
        idea_id = row[col["Idea_ID"] - 1].strip()
        script_url = row[col["Script_Doc_Drive_URL"] - 1].strip()
        file_id = extract_drive_file_id(script_url)
        if not file_id:
            sheet.update_cell(sheet_row_num, col["Render_Status"], "Failed")
            send_telegram(f"Render failed for {idea_id}: Invalid Script Drive URL.")
            continue

        sheet.update_cell(sheet_row_num, col["Render_Status"], "Rendering")

        try:
            raw_json = drive.files().get_media(fileId=file_id).execute().decode("utf-8")
            script = json.loads(raw_json)

            with tempfile.TemporaryDirectory() as tmpdir:
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_short.mp4")
                num_scenes, vo_ref = build_video_from_script(
                    script, idea_id, tmpdir, final_mp4, send_vo_sample=True
                )
                if vo_ref:
                    sheet.update_cell(sheet_row_num, col["Voiceover_Sample_Drive_URL"], vo_ref)

                short_ref = send_telegram_file(
                    final_mp4,
                    f"Short Rendered for {idea_id}!\nTitle: {script.get('title', idea_id)}\nScenes: {num_scenes}",
                    kind="video",
                    idea_id=idea_id,
                )

                sheet.update_cell(sheet_row_num, col["Final_Short_Drive_URL"], short_ref)
                sheet.update_cell(sheet_row_num, col["Render_Status"], "Done")

        except Exception as e:
            sheet.update_cell(sheet_row_num, col["Render_Status"], "Failed")
            send_telegram(f"Render error for {idea_id}: {e}")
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
        render_status = row[col["Render_Status"] - 1].strip()
        upload_approval = row[col["Upload_Approval"] - 1].strip()
        yt_url = row[col["YouTube_Short_URL"] - 1].strip()

        if render_status != "Done" or upload_approval != "Approved" or yt_url:
            continue

        found_upload = True
        idea_id = row[col["Idea_ID"] - 1].strip()
        script_url = row[col["Script_Doc_Drive_URL"] - 1].strip()
        file_id = extract_drive_file_id(script_url)
        if not file_id:
            send_telegram(f"YouTube upload skipped for {idea_id}: Invalid Script Drive URL.")
            continue

        try:
            raw_json = drive.files().get_media(fileId=file_id).execute().decode("utf-8")
            script = json.loads(raw_json)

            with tempfile.TemporaryDirectory() as tmpdir:
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_upload.mp4")
                build_video_from_script(script, idea_id, tmpdir, final_mp4, send_vo_sample=False)
                url = upload_short_to_youtube(final_mp4, script, privacy=YT_PRIVACY)
                sheet.update_cell(sheet_row_num, col["YouTube_Short_URL"], url)
                send_telegram(
                    f"Published {idea_id} to YouTube ({YT_PRIVACY})!\n\n"
                    f"Title: {script.get('title', idea_id)}\n{url}"
                )
        except Exception as e:
            send_telegram(f"YouTube upload error for {idea_id}: {e}")
            raise

    if not found_upload:
        print("No rows with Render_Status=Done, Upload_Approval=Approved, and empty YouTube_Short_URL.")


if __name__ == "__main__":
    process_queued_rows()
    process_approved_uploads()
