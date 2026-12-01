import io
import json
import math
import os
import random
import re
import struct
import subprocess
import sys
import urllib.parse
import urllib.request
import wave
from typing import List, Optional, Tuple

import cv2
import numpy as np
from faster_whisper import WhisperModel
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

TRANSITION_SEC = 0.25
BGM_CACHE_DIR = "/tmp/bgm_cache"


def get_drive_service():
    creds_info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)


def escape_query(val: str) -> str:
    return val.replace("\\", "\\\\").replace("'", "\\'")


def find_target_plan_file(service, folder_id: str, plan_file_id: str = "", target_date: str = "") -> dict:
    if plan_file_id:
        return service.files().get(fileId=plan_file_id, fields="id, name, createdTime").execute()
    date_filter = f"and name contains '{escape_query(target_date)}' " if target_date else ""
    query = (
        f"'{folder_id}' in parents {date_filter}"
        f"and name contains '_daily_shorts_plan.json' and trashed = false"
    )
    results = service.files().list(
        q=query, orderBy="createdTime desc", pageSize=1, fields="files(id, name, createdTime)"
    ).execute()
    files = results.get("files", [])
    if not files:
        raise RuntimeError("구글 드라이브에서 작업할 기획안을 찾을 수 없습니다.")
    return files[0]


def read_json_file(service, file_id: str) -> dict:
    request = service.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return json.loads(buf.getvalue().decode("utf-8"))


def find_video_by_name(service, folder_id: str, filename: str) -> Optional[dict]:
    query = f"'{folder_id}' in parents and name = '{escape_query(filename)}' and trashed = false"
    results = service.files().list(q=query, pageSize=1, fields="files(id, name)").execute()
    files = results.get("files", [])
    return files[0] if files else None


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_video_to_drive(service, folder_id: str, local_path: str, filename: str) -> str:
    existing = find_video_by_name(service, folder_id, filename)
    media = MediaFileUpload(local_path, mimetype="video/mp4", resumable=True)
    if existing:
        updated = service.files().update(
            fileId=existing["id"], media_body=media, fields="id, webViewLink"
        ).execute()
        return updated.get("id", existing["id"])

    metadata = {"name": filename, "parents": [folder_id]}
    created = service.files().create(
        body=metadata, media_body=media, fields="id, webViewLink"
    ).execute()
    return created["id"]


STYLE_QUERIES = {
    "cute": "playful ukulele acoustic",
    "upbeat": "happy acoustic guitar instrumental",
    "calm": "calm acoustic piano ambient",
    "emotional": "warm emotional piano strings",
    "groovy": "chill lofi beats instrumental",
}


def resolve_bgm_style(concept_data: dict, theme_title: str, concept: str) -> str:
    raw = str(concept_data.get("bgm_style", "")).strip().lower()
    if raw in STYLE_QUERIES:
        return raw
    hint = f"{concept_data.get('bgm_mood', '')} {theme_title}".lower()
    if any(k in hint for k in ("귀여", "아이", "놀이터", "장난감", "cute")):
        return "cute"
    if any(k in hint for k in ("잔잔", "감성", "브이로그", "calm", "vlog")):
        return "calm"
    if any(k in hint for k in ("감동", "따뜻", "피아노", "emotional")):
        return "emotional"
    if any(k in hint for k in ("힙", "세련", "그루브", "groovy")):
        return "groovy"
    return "calm" if concept == "B" else "cute"


def generate_soft_pad_wav(dest_path: str, duration_sec: float, style: str):
    sr = 44100
    total = max(4.0, duration_sec + 1.0)
    n_samples = int(sr * total)
    chords = [
        [261.63, 329.63, 392.00],
        [220.00, 261.63, 329.63],
        [174.61, 220.00, 261.63],
        [196.00, 246.94, 293.66],
    ]
    bar_sec = 3.0 if style in ("calm", "emotional") else 2.2
    with wave.open(dest_path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        for s in range(0, n_samples, 4410):
            e = min(n_samples, s + 4410)
            buf = bytearray()
            for i in range(s, e):
                t = i / sr
                chord = chords[int(t / bar_sec) % 4]
                sig = sum(math.sin(2 * math.pi * f * t) for f in chord) / 3.0
                env = min(1.0, t / 1.0) * min(1.0, max(0.0, (total - t) / 2.0))
                val = int(max(-0.9, min(0.9, sig * env * 0.35)) * 32767)
                buf += struct.pack("<hh", val, val)
            wf.writeframes(buf)


def fetch_cc0_bgm_track(style: str, total_dur: float, temp_files: List[str]) -> str:
    os.makedirs(BGM_CACHE_DIR, exist_ok=True)
    cached_files = [
        os.path.join(BGM_CACHE_DIR, f)
        for f in os.listdir(BGM_CACHE_DIR)
        if f.startswith(f"{style}_") and os.path.getsize(os.path.join(BGM_CACHE_DIR, f)) > 20000
    ]
    if cached_files:
        return random.choice(cached_files)

    query = urllib.parse.quote(STYLE_QUERIES.get(style, "acoustic instrumental"))
    api_url = f"https://api.openverse.org/v1/audio/?q={query}&license=cc0&page_size=8"

    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "ShortsAutoEngine/1.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        for idx, item in enumerate(data.get("results", [])[:5]):
            audio_url = item.get("url")
            if not audio_url:
                continue
            ext = ".ogg" if ".ogg" in audio_url.lower() else ".mp3"
            dest = os.path.join(BGM_CACHE_DIR, f"{style}_{idx}{ext}")
            dl_req = urllib.request.Request(audio_url, headers={"User-Agent": "ShortsAutoEngine/1.0"})
            with urllib.request.urlopen(dl_req, timeout=15) as a_resp, open(dest, "wb") as out_f:
                out_f.write(a_resp.read())

            if os.path.getsize(dest) > 30000:
                return dest
    except Exception:
        pass

    fallback_wav = "/tmp/fallback_pad.wav"
    temp_files.append(fallback_wav)
    generate_soft_pad_wav(fallback_wav, total_dur, style)
    return fallback_wav


def compute_smart_crop_box(
    video_path: str, start_sec: float, end_sec: float, src_w: int, src_h: int
) -> Tuple[int, int, int, int]:
    target_ratio = 9.0 / 16.0
    src_ratio = src_w / float(src_h)

    if abs(src_ratio - target_ratio) < 0.04:
        return src_w, src_h, 0, 0

    if src_ratio > target_ratio:
        crop_h = src_h
        crop_w = int(round(src_h * target_ratio)) // 2 * 2
    else:
        crop_w = src_w
        crop_h = int(round(src_w / target_ratio)) // 2 * 2

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return crop_w, crop_h, (src_w - crop_w) // 2, (src_h - crop_h) // 2

    face_cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )
    sample_times = np.linspace(start_sec + 0.1, max(start_sec + 0.2, end_sec - 0.1), num=6)
    face_cx, face_cy, mot_cx, mot_cy = [], [], [], []
    prev_gray = None

    for t in sample_times:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            continue

        small = cv2.resize(frame, (320, int(320 * src_h / src_w)))
        sx, sy = src_w / float(small.shape[1]), src_h / float(small.shape[0])
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        faces = face_cascade.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=4, minSize=(24, 24))
        if len(faces) > 0:
            fx, fy, fw, fh = max(faces, key=lambda b: b[2] * b[3])
            face_cx.append((fx + fw * 0.5) * sx)
            face_cy.append((fy + fh * 0.5) * sy)

        if prev_gray is not None:
            diff = cv2.absdiff(prev_gray, gray)
            _, thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
            m = cv2.moments(thresh)
            if m["m00"] > 500:
                mot_cx.append((m["m10"] / m["m00"]) * sx)
                mot_cy.append((m["m01"] / m["m00"]) * sy)
        prev_gray = gray

    cap.release()

    if face_cx:
        tx, ty = float(np.median(face_cx)), float(np.median(face_cy))
    elif mot_cx:
        tx, ty = float(np.median(mot_cx)), float(np.median(mot_cy))
    else:
        tx, ty = src_w * 0.5, src_h * 0.5

    x_off = int(max(0, min(src_w - crop_w, round(tx - crop_w * 0.5))))
    y_off = int(max(0, min(src_h - crop_h, round(ty - crop_h * 0.5))))
    return crop_w, crop_h, x_off, y_off


def transcribe_cut_speech(
    whisper_model: WhisperModel, clip_path: str, fallback_caption: str
) -> List[dict]:
    try:
        segments, _ = whisper_model.transcribe(
            clip_path,
            language="ko",
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        spoken = []
        for seg in segments:
            txt = seg.text.strip()
            if len(re.sub(r"[^가-힣a-zA-Z0-9]", "", txt)) < 2:
                continue
            spoken.append({
                "rel_start": max(0.0, float(seg.start)),
                "rel_end": max(float(seg.start) + 0.4, float(seg.end)),
                "text": txt,
                "is_speech": True,
            })
        if spoken:
            return spoken
    except Exception:
        pass

    if fallback_caption:
        return [{"rel_start": 0.1, "rel_end": 2.2, "text": fallback_caption, "is_speech": False}]
    return []


def find_korean_font() -> str:
    for path in (
        "/usr/share/fonts/truetype/nanum/NanumSquareRoundEB.ttf",
        "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
    ):
        if os.path.exists(path):
            return path
    return "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def sanitize_for_font(text: str) -> str:
    cleaned = re.sub(
        r"[^\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318Fa-zA-Z0-9\s.,!?~·:;()\[\]\"'\-+/%&]",
        "",
        str(text),
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def wrap_korean_text(text: str, max_units: int = 24, max_lines: int = 2) -> str:
    clean = sanitize_for_font(text)
    if not clean:
        return ""
    words = clean.split(" ")
    lines, cur_line, cur_units = [], "", 0

    def char_units(ch: str) -> int:
        return 2 if ord(ch) > 127 else 1

    for word in words:
        w_units = sum(char_units(c) for c in word)
        sp = 1 if cur_line else 0
        if cur_units + sp + w_units <= max_units:
            cur_line = f"{cur_line} {word}".strip()
            cur_units += sp + w_units
        else:
            if cur_line:
                lines.append(cur_line)
                if len(lines) >= max_lines:
                    break
            cur_line, cur_units = word, w_units

    if cur_line and len(lines) < max_lines:
        lines.append(cur_line)
    return "\n".join(lines[:max_lines])


def escape_ffmpeg_path(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:")


def parse_timestamp(ts: str) -> float:
    parts = [p.strip() for p in str(ts).strip().split(":")]
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def probe_video_full(path: str) -> Tuple[float, bool, int, int]:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-show_streams",
        "-of", "json",
        path,
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    info = json.loads(res.stdout)
    duration = float(info.get("format", {}).get("duration", 0.0))
    has_audio = False
    width, height = 1080, 1920
    for s in info.get("streams", []):
        if s.get("codec_type") == "audio":
            has_audio = True
        elif s.get("codec_type") == "video":
            w, h = int(s.get("width", 1080)), int(s.get("height", 1920))
            rot = 0
            for sd in s.get("side_data_list", []):
                if "rotation" in sd:
                    rot = abs(int(sd["rotation"]))
            if rot in (90, 270):
                w, h = h, w
            width, height = w, h
    return duration, has_audio, width, height


def run_ffmpeg(cmd: List[str]):
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"FFmpeg 실행 오류:\n{(e.stderr or '')[-800:]}") from e


def cut_clip_smart(
    input_path: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    meta: Tuple[float, bool, int, int],
    clip_index: int,
    concept: str,
) -> Optional[float]:
    duration, has_audio, src_w, src_h = meta
    start = max(0.0, min(start_sec, max(0.0, duration - 0.5)))
    end = min(duration, end_sec) if duration > 0 else end_sec
    clip_dur = end - start
    if clip_dur < 0.5:
        return None

    cw, ch, cx, cy = compute_smart_crop_box(input_path, start, end, src_w, src_h)

    zoom_amt = 0.06 if concept == "A" else 0.04
    zoom_expr = (
        f"1+{zoom_amt:.3f}*(t/{clip_dur:.3f})"
        if clip_index % 2 == 0
        else f"1+{zoom_amt:.3f}*(1-t/{clip_dur:.3f})"
    )
    sat = "1.12" if concept == "A" else "1.05"

    vf = (
        f"crop={cw}:{ch}:{cx}:{cy},scale=1080:1920,setsar=1,fps=30,"
        f"scale=w='trunc(iw*({zoom_expr})/2)*2':h='trunc(ih*({zoom_expr})/2)*2':eval=frame,"
        f"crop=1080:1920,eq=contrast=1.04:saturation={sat}:brightness=0.01,format=yuv420p"
    )

    if has_audio:
        cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", input_path, "-t", f"{clip_dur:.3f}",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart", output_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", input_path,
            "-f", "lavfi", "-t", f"{clip_dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{clip_dur:.3f}", "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-shortest", "-movflags", "+faststart", output_path,
        ]

    run_ffmpeg(cmd)
    actual_dur, _, _, _ = probe_video_full(output_path)
    return actual_dur


def render_final_shorts(
    cut_items: List[dict],
    top_title: str,
    badge_text: str,
    bgm_path: str,
    concept: str,
    final_path: str,
    temp_files: List[str],
):
    font_path = escape_ffmpeg_path(find_korean_font())
    inputs = []
    for item in cut_items:
        inputs.extend(["-i", item["path"]])

    bgm_input_idx = len(cut_items)
    inputs.extend(["-stream_loop", "-1", "-i", bgm_path])

    filter_parts = []
    n = len(cut_items)

    if n == 1:
        v_cur, a_cur = "[0:v]", "[0:a]"
        cut_items[0]["t_start"] = 0.0
        cut_items[0]["t_end"] = cut_items[0]["duration"]
        total_dur = cut_items[0]["duration"]
    else:
        v_cur, a_cur = "[0:v]", "[0:a]"
        cut_items[0]["t_start"] = 0.0
        cum_dur = cut_items[0]["duration"]
        cut_items[0]["t_end"] = cum_dur
        trans_pool = ["zoomin", "smoothleft", "fade", "smoothup"] if concept == "A" else ["dissolve", "fade", "smoothright"]

        for i in range(1, n):
            d_i = cut_items[i]["duration"]
            t_dur = min(TRANSITION_SEC, cum_dur * 0.25, d_i * 0.25)
            offset = max(0.0, cum_dur - t_dur)
            cut_items[i - 1]["t_end"] = offset + (t_dur * 0.5)
            cut_items[i]["t_start"] = offset + (t_dur * 0.5)

            v_next, a_next = f"[vxf{i}]", f"[axf{i}]"
            trans_name = trans_pool[(i - 1) % len(trans_pool)]
            filter_parts.append(f"{v_cur}[{i}:v]xfade=transition={trans_name}:duration={t_dur:.3f}:offset={offset:.3f}{v_next}")
            filter_parts.append(f"{a_cur}[{i}:a]acrossfade=d={t_dur:.3f}:c1=tri:c2=tri{a_next}")
            v_cur, a_cur = v_next, a_next
            cum_dur = offset + d_i
            cut_items[i]["t_end"] = cum_dur
        total_dur = cum_dur

    wrapped_badge = wrap_korean_text(badge_text, max_units=22, max_lines=1)
    wrapped_title = wrap_korean_text(top_title, max_units=22, max_lines=2)

    if wrapped_badge:
        badge_file = "/tmp/top_badge.txt"
        with open(badge_file, "w", encoding="utf-8") as f:
            f.write(wrapped_badge)
        temp_files.append(badge_file)
        box_col = "#FFD400@0.95" if concept == "A" else "#FFFFFF@0.90"
        filter_parts.append(
            f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(badge_file)}':"
            f"fontcolor=#111111:fontsize=34:x=(w-text_w)/2:y=115:box=1:boxcolor={box_col}:boxborderw=12[v_badge]"
        )
        v_cur = "[v_badge]"

    if wrapped_title:
        title_file = "/tmp/top_title.txt"
        with open(title_file, "w", encoding="utf-8") as f:
            f.write(wrapped_title)
        temp_files.append(title_file)
        filter_parts.append(
            f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(title_file)}':"
            f"fontcolor=white:fontsize=56:line_spacing=12:x=(w-text_w)/2:y=185:"
            f"borderw=4:bordercolor=black@0.85:shadowx=3:shadowy=3:shadowcolor=black@0.7:"
            f"box=1:boxcolor=black@0.42:boxborderw=18[v_title]"
        )
        v_cur = "[v_title]"

    sub_idx = 0
    for item in cut_items:
        base_t = item["t_start"]
        max_t = item["t_end"]
        for cap in item.get("captions", []):
            wrapped = wrap_korean_text(cap["text"], max_units=24, max_lines=2)
            if not wrapped:
                continue
            sub_file = f"/tmp/sub_{sub_idx:03d}.txt"
            with open(sub_file, "w", encoding="utf-8") as f:
                f.write(wrapped)
            temp_files.append(sub_file)

            t0 = max(0.0, min(max_t - 0.2, base_t + cap["rel_start"]))
            t1 = max(t0 + 0.25, min(max_t, base_t + cap["rel_end"]))
            font_col = "#FFF59D" if cap.get("is_speech") else "#FFFFFF"
            v_next = f"[vsub{sub_idx}]"
            filter_parts.append(
                f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(sub_file)}':"
                f"fontcolor={font_col}:fontsize=48:line_spacing=10:x=(w-text_w)/2:y=1430:"
                f"borderw=3:bordercolor=black@0.9:box=1:boxcolor=black@0.65:boxborderw=18:"
                f"enable='between(t,{t0:.3f},{t1:.3f})'{v_next}"
            )
            v_cur = v_next
            sub_idx += 1

    bar_col = "#FFD400@0.95" if concept == "A" else "#A8E6CF@0.95"
    filter_parts.append(f"{v_cur}drawbox=x=0:y=0:w='iw*(t/{max(0.5, total_dur):.3f})':h=12:color={bar_col}:t=fill[v_out]")

    base_bgm_vol = "0.24" if concept == "A" else "0.30"
    fade_out_st = max(0.0, total_dur - 2.0)
    filter_parts.append(f"{a_cur}asplit=2[a_voice][a_sc]")
    filter_parts.append(
        f"[{bgm_input_idx}:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_st:.3f}:d=2.0,volume={base_bgm_vol}[a_bgm_raw]"
    )
    filter_parts.append(
        "[a_bgm_raw][a_sc]sidechaincompress=threshold=0.02:ratio=6:attack=80:release=400[a_bgm_ducked]"
    )
    filter_parts.append(
        "[a_voice][a_bgm_ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[a_out]"
    )

    cmd = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        "-map", "[v_out]", "-map", "[a_out]", "-t", f"{total_dur:.3f}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart", final_path,
    ]
    run_ffmpeg(cmd)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    plan_id = os.environ.get("PLAN_ID", "1").strip() or "1"
    concept = os.environ.get("SELECTED_CONCEPT", "A").strip().upper()
    plan_file_id = os.environ.get("PLAN_FILE_ID", "").strip()
    target_date = os.environ.get("TARGET_DATE", "").strip()
    folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()

    key_map = {"A": "concept_a_info", "B": "concept_b_vlog", "CUSTOM": "custom_concept"}
    if concept not in key_map:
        raise RuntimeError(f"지원하지 않는 컨셉입니다: {concept}")

    drive = get_drive_service()
    plan_file = find_target_plan_file(drive, folder_id, plan_file_id, target_date)
    root_data = read_json_file(drive, plan_file["id"])

    if "plans" in root_data and isinstance(root_data["plans"], list):
        plans_list = root_data["plans"]
        target_plan = next((p for p in plans_list if str(p.get("plan_id")) == plan_id), plans_list[0])
        plan_id = str(target_plan.get("plan_id", plan_id))
        theme_title = target_plan.get("theme_title", f"기획안 {plan_id}")
    else:
        target_plan, theme_title = root_data, "오늘의 쇼츠"

    concept_data = target_plan.get(key_map[concept], {})
    cuts = concept_data.get("cuts", [])
    if not cuts:
        raise RuntimeError(f"[기획안 {plan_id} - {concept}]에 편집할 컷 목록이 비어 있습니다.")

    top_title = concept_data.get("top_title") or concept_data.get("recommended_title") or theme_title
    badge_text = concept_data.get("hook_3sec") if concept == "A" else (concept_data.get("subtitle_tone") or theme_title)
    if len(sanitize_for_font(badge_text)) > 20:
        badge_text = theme_title

    bgm_style = resolve_bgm_style(concept_data, theme_title, concept)
    whisper_model = WhisperModel("base", device="cpu", compute_type="int8")

    downloaded, video_meta, cut_items, temp_files = {}, {}, [], []
    try:
        for idx, c in enumerate(cuts):
            src_name = c.get("source_video", "").strip()
            if not src_name:
                continue
            if src_name not in downloaded:
                v_file = find_video_by_name(drive, folder_id, src_name)
                if not v_file:
                    continue
                local_src = f"/tmp/src_{len(downloaded)}_{src_name}"
                download_file(drive, v_file["id"], local_src)
                downloaded[src_name] = local_src
                temp_files.append(local_src)
                video_meta[src_name] = probe_video_full(local_src)

            start_sec = parse_timestamp(c["start"])
            end_sec = parse_timestamp(c["end"])
            cut_out = f"/tmp/cut_{idx:03d}.mp4"

            actual_dur = cut_clip_smart(
                downloaded[src_name], cut_out, start_sec, end_sec, video_meta[src_name], len(cut_items), concept
            )
            if actual_dur:
                temp_files.append(cut_out)
                fallback_cap = c.get("editorial_caption") or c.get("subtitle") or ""
                captions = transcribe_cut_speech(whisper_model, cut_out, fallback_cap)
                cut_items.append({"path": cut_out, "duration": actual_dur, "captions": captions})

        if not cut_items:
            raise RuntimeError("유효한 컷이 없어 영상을 생성할 수 없습니다.")

        total_est = sum(x["duration"] for x in cut_items)
        bgm_path = fetch_cc0_bgm_track(bgm_style, total_est, temp_files)

        date_prefix = plan_file["name"].split("_")[0]
        output_filename = f"{date_prefix}_plan{plan_id}_{concept}_FINAL.mp4"
        final_path = f"/tmp/{output_filename}"
        temp_files.append(final_path)

        render_final_shorts(cut_items, top_title, badge_text, bgm_path, concept, final_path, temp_files)
        uploaded_id = upload_video_to_drive(drive, folder_id, final_path, output_filename)
        print(f"완성 쇼츠 구글 드라이브 저장 완료: {output_filename} (ID: {uploaded_id})")
    finally:
        for p in temp_files:
            if os.path.exists(p):
                os.remove(p)


if __name__ == "__main__":
    main()
