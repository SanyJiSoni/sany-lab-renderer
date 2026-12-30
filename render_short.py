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
VOICE = os.environ.get("TTS_VOICE", "en-IN-PrabhatNeural")  # Use "hi-IN-MadhurNeural" for heavier Hindi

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


def fetch_pixabay_clip(query: str, out_path: str) -> bool:
    r = requests.get(
        "https://pixabay.com/api/videos/",
        params={
            "key": PIXABAY_API_KEY,
            "q": query,
            "per_page": 5,
            "safesearch": "true",
        },
        timeout=20,
    )
    if r.status_code != 200:
        return False
    hits = r.json().get("hits", [])
    for hit in hits:
        videos = hit.get("videos", {})
        candidate = videos.get("large") or videos.get("medium") or videos.get("small")
        video_url = candidate.get("url") if isinstance(candidate, dict) else None
        if video_url:
            vr = requests.get(video_url, timeout=45)
            if vr.status_code == 200 and len(vr.content) > 10000:
                with open(out_path, "wb") as f:
                    f.write(vr.content)
                return True
    return False


async def generate_tts(text: str, out_mp3: str):
    communicate = edge_tts.Communicate(text, VOICE)
    await communicate.save(out_mp3)


def get_audio_duration(path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]).decode().strip()
    return float(out)


def render_scene_clip(video_in: str, audio_in: str, caption: str, out_mp4: str):
    dur = max(1.5, get_audio_duration(audio_in))
    safe_text = caption.replace("'", "").replace(":", " -").replace("\\", "")
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        f"drawtext=text='{safe_text}':fontcolor=white:fontsize=54:"
        "box=1:boxcolor=black@0.55:boxborderw=18:"
        "x=(w-text_w)/2:y=h*0.72"
    )
    cmd = [
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", video_in, "-i", audio_in,
        "-t", f"{dur:.2f}", "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", out_mp4,
    ]
    subprocess.run(cmd, check=True)


def concat_clips(clip_paths: list, final_mp4: str, tmpdir: str):
    list_file = os.path.join(tmpdir, "concat.txt")
    with open(list_file, "w") as f:
        for p in clip_paths:
            f.write(f"file '{p}'\n")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file,
        "-c", "copy", final_mp4,
    ], check=True)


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
                # 1. Generate and send full voiceover sample to Telegram
                full_mp3 = os.path.join(tmpdir, f"{idea_id}_voiceover.mp3")
                asyncio.run(generate_tts(script.get("voiceover_full", ""), full_mp3))
                vo_ref = send_telegram_file(full_mp3, f"Voiceover sample for {idea_id}", kind="audio")
                sheet.update_cell(sheet_row_num, col["Voiceover_Sample_Drive_URL"], vo_ref)

                # 2. Build each scene clip with Pixabay B-roll + TTS + burned caption
                scene_clips = []
                for idx, s in enumerate(scenes):
                    s_mp3 = os.path.join(tmpdir, f"s_{idx}.mp3")
                    s_raw = os.path.join(tmpdir, f"s_{idx}_raw.mp4")
                    s_out = os.path.join(tmpdir, f"s_{idx}_out.mp4")

                    asyncio.run(generate_tts(s.get("voiceover", ""), s_mp3))
                    query = s.get("visual_cue", "artificial intelligence")
                    ok = fetch_pixabay_clip(query, s_raw)
                    if not ok:
                        ok = fetch_pixabay_clip("technology abstract", s_raw)
                    if not ok:
                        raise RuntimeError(f"Could not download Pixabay video for scene {idx + 1} ({query})")

                    render_scene_clip(s_raw, s_mp3, s.get("on_screen_text", ""), s_out)
                    scene_clips.append(s_out)

                # 3. Concatenate into final 9:16 Short and send to Telegram
                final_mp4 = os.path.join(tmpdir, f"{idea_id}_short.mp4")
                concat_clips(scene_clips, final_mp4, tmpdir)
                short_ref = send_telegram_file(
                    final_mp4,
                    f"Short Rendered for {idea_id}!\nTitle: {script.get('title', idea_id)}\nReview and set Upload_Approval to Approved when ready.",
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
