import asyncio
import json
import os
import re
import subprocess
import tempfile
import edge_tts
import gspread
import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

SPREADSHEET_ID = os.environ["SPREADSHEET_ID"]
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# Voice options:
# - en-IN-PrabhatNeural (English / light Hinglish)
# - hi-IN-MadhurNeural  (Heavier Hindi / Hinglish)
VOICE = os.environ.get("TTS_VOICE", "en-IN-PrabhatNeural")
TTS_RATE = os.environ.get("TTS_RATE", "+12%")  # Slightly faster for Shorts retention
BGM_PATH = "bgm.mp3"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]


def get_google_clients():
    sa_info = json.loads(os.environ["GOOGLE_SA_JSON"])
    creds = Credentials.from_service_account_info(sa_info, scopes=SCOPES)
    gc = gspread.authorize(creds)
    drive = build("drive", "v3", credentials=creds)
    return gc, drive


def extract_drive_file_id(url: str) -> str:
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url) or re.search(r"id=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else ""


def send_telegram(text: str):
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": False},
        timeout=20,
    )


def send_telegram_file(file_path: str, caption: str, kind: str = "video") -> str:
    endpoint = "sendVideo" if kind == "video" else "sendAudio"
    field = "video" if kind == "video" else "audio"
    with open(file_path, "rb") as f:
        res = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{endpoint}",
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={field: f},
            timeout=120,
        )
    data = res.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {endpoint} failed: {data}")
    return f"tg_msg:{data['result']['message_id']}"


def fetch_pixabay_clip(query: str, out_path: str, used_ids: set) -> bool:
    r = requests.get(
        "https://pixabay.com/api/videos/",
        params={
            "key": PIXABAY_API_KEY,
            "q": query,
            "video_type": "film",       # Excludes cartoon/vector silhouettes
            "per_page": 10,
            "safesearch": "true",
        },
        timeout=20,
    )
    if r.status_code != 200:
        return False

    hits = r.json().get("hits", [])
    # Prefer unused clips first so no two scenes look identical
    for hit in hits:
        vid_id = hit.get("id")
        if vid_id in used_ids:
            continue
        videos = hit.get("videos", {})
        candidate = videos.get("large") or videos.get("medium") or videos.get("small")
        video_url = candidate.get("url") if isinstance(candidate, dict) else None
        if video_url:
            vr = requests.get(video_url, timeout=45)
            if vr.status_code == 200 and len(vr.content) > 50000:
                with open(out_path, "wb") as f:
                    f.write(vr.content)
                used_ids.add(vid_id)
                return True
    return False


async def generate_tts(text: str, out_mp3: str):
    communicate = edge_tts.Communicate(text, VOICE, rate=TTS_RATE)
    await communicate.save(out_mp3)


def get_audio_duration(path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]).decode().strip()
    return float(out)


def wrap_caption(text: str, max_chars_per_line: int = 18) -> str:
    words = text.upper().split()
    lines, current = [], []
    for w in words:
        if sum(len(x) for x in current) + len(current) + len(w) <= max_chars_per_line:
            current.append(w)
        else:
            if current:
                lines.append(" ".join(current))
            current = [w]
    if current:
        lines.append(" ".join(current))
    # Escape characters that break FFmpeg drawtext
    safe = "\n".join(lines).replace("'", "").replace(":", " -").replace("\\", "").replace("%", "")
    return safe


def render_scene_clip(video_in: str, audio_in: str, caption: str, out_mp4: str):
    # Trim dead tail silence to match voiceover tightly (+0.15s breathing room)
    dur = max(1.8, get_audio_duration(audio_in) + 0.15)
    safe_text = wrap_caption(caption)

    # Subtle contrast/saturation boost + crisp bold yellow outlined caption
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        "eq=contrast=1.08:saturation=1.12,"
        f"drawtext=text='{safe_text}':fontcolor=yellow:fontsize=70:"
        "line_spacing=12:borderw=7:bordercolor=black:"
        "shadowx=4:shadowy=4:shadowcolor=black@0.85:"
        "x=(w-text_w)/2:y=h*0.66"
    )
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", video_in, "-i", audio_in,
        "-t", f"{dur:.2f}", "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-r", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-af", "apad", "-shortest",
        out_mp4,
    ]
    subprocess.run(cmd, check=True)


def concat_and_mix_bgm(clip_paths: list, final_mp4: str, tmpdir: str):
    list_file = os.path.join(tmpdir, "concat.txt")
    with open(list_file, "w") as f:
        for p in clip_paths:
            f.write(f"file '{p}'\n")

    raw_concat = os.path.join(tmpdir, "raw_concat.mp4")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file,
        "-c", "copy", raw_concat,
    ], check=True)

    # Mix subtle 10% BGM if bgm.mp3 exists in the repo root
    if os.path.exists(BGM_PATH):
        subprocess.run([
            "ffmpeg", "-y", "-i", raw_concat, "-stream_loop", "-1", "-i", BGM_PATH,
            "-filter_complex", "[1:a]volume=0.10[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-shortest",
            final_mp4,
        ], check=True)
    else:
        os.replace(raw_concat, final_mp4)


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
            scenes = script.get("scenes", [])
            if not scenes:
                raise ValueError("Script JSON has no scenes.")

            with tempfile.TemporaryDirectory() as tmpdir:
                # 1. Generate full voiceover sample
                full_vo = str(script.get("voiceover_full", "")).strip()
                if full_vo:
                    full_mp3 = os.path.join(tmpdir, f"{idea_id}_voiceover.mp3")
                    asyncio.run(generate_tts(full_vo, full_mp3))
                    vo_ref = send_telegram_file(full_mp3, f"Voiceover sample for {idea_id}", kind="audio")
                    sheet.update_cell(sheet_row_num, col["Voiceover_Sample_Drive_URL"], vo_ref)

                # 2. Build each scene clip with unique film B-roll + tight TTS + bold captions
                scene_clips = []
                used_clip_ids = set()
                fallback_queries = ["modern office laptop", "smartphone screen closeup", "typing keyboard dark", "tech workspace desk"]

                for idx, s in enumerate(scenes):
                    vo_text = str(s.get("voiceover", "")).strip()
                    if not vo_text:
                        continue  # Skip empty scenes so there is no dead silence

                    s_mp3 = os.path.join(tmpdir, f"s_{idx}.mp3")
                    s_raw = os.path.join(tmpdir, f"s_{idx}_raw.mp4")
                    s_out = os.path.join(tmpdir, f"s_{idx}_out.mp4")

                    asyncio.run(generate_tts(vo_text, s_mp3))
                    query = str(s.get("visual_cue", "modern office laptop")).strip()
                    ok = fetch_pixabay_clip(query, s_raw, used_clip_ids)
                    if not ok:
                        for fq in fallback_queries:
                            if fetch_pixabay_clip(fq, s_raw, used_clip_ids):
                                ok = True
                                break
                    if not ok:
                        raise RuntimeError(f"Could not find unique Pixabay film clip for scene {idx + 1} ({query})")

                    render_scene_clip(s_raw, s_mp3, str(s.get("on_screen_text", "")), s_out)
                    scene_clips.append(s_out)

                if not scene_clips:
                    raise ValueError("No valid scenes with voiceover were rendered.")

                # 3. Concatenate + mix BGM + send to Telegram
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_short.mp4")
                concat_and_mix_bgm(scene_clips, final_mp4, tmpdir)
                short_ref = send_telegram_file(
                    final_mp4,
                    f"Short Rendered for {idea_id}!\nTitle: {script.get('title', idea_id)}\nScenes: {len(scene_clips)}",
                    kind="video",
                )

                sheet.update_cell(sheet_row_num, col["Final_Short_Drive_URL"], short_ref)
                sheet.update_cell(sheet_row_num, col["Render_Status"], "Done")

        except Exception as e:
            sheet.update_cell(sheet_row_num, col["Render_Status"], "Failed")
            send_telegram(f"Render error for {idea_id}: {e}")
            raise

    if not found_queued:
        print("No rows with Script_Approval=Approved and Render_Status=Queued.")


if __name__ == "__main__":
    process_queued_rows()
