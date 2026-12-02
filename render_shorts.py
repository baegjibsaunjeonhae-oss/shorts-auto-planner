import base64
import io
import json
import math
import os
import random
import re
import struct
import subprocess
import sys
import traceback
import urllib.parse
import urllib.request
import wave
from typing import List, Optional, Tuple

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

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


def get_output_folder_id(service, root_folder_id: str) -> str:
    query = (
        f"'{root_folder_id}' in parents and name = 'output' "
        f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = service.files().list(q=query, pageSize=1, fields="files(id)").execute()
    files = res.get("files", [])
    return files[0]["id"] if files else root_folder_id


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
        raise RuntimeError("output 폴더에서 작업할 기획안(_daily_shorts_plan.json)을 찾을 수 없습니다.")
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


def upload_video_via_webhook(root_folder_id: str, local_path: str, filename: str) -> str:
    webhook_url = os.environ["APPS_SCRIPT_WEBHOOK_URL"].strip()
    webhook_token = os.environ["APPS_SCRIPT_WEBHOOK_TOKEN"].strip()

    with open(local_path, "rb") as f:
        b64_data = base64.b64encode(f.read()).decode("ascii")

    payload = json.dumps({
        "token": webhook_token,
        "folderId": root_folder_id,
        "type": "upload_base64",
        "filename": filename,
        "mimeType": "video/mp4",
        "base64Data": b64_data,
    }).encode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    if result.get("status") != "ok":
        raise RuntimeError(f"완성 영상 드라이브 저장 실패: {result.get('message')}")
    return result.get("fileId", "")


def report_error_via_webhook(error_text: str):
    webhook_url = os.environ.get("APPS_SCRIPT_WEBHOOK_URL", "").strip()
    webhook_token = os.environ.get("APPS_SCRIPT_WEBHOOK_TOKEN", "").strip()
    root_folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not webhook_url or not webhook_token:
        return
    try:
        payload = json.dumps({
            "token": webhook_token,
            "folderId": root_folder_id,
            "type": "error",
            "message": error_text[:3000],
        }).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as e:
        print(f"오류 알림 전송 실패: {e}")


# --- 100% 무인 BGM 자동 선곡 · 무음 제거 · 캐싱 엔진 ---
STYLE_QUERIES = {
    "cute": "happy ukulele acoustic instrumental",
    "upbeat": "upbeat acoustic pop guitar instrumental",
    "calm": "calm piano ambient lofi instrumental",
    "emotional": "warm emotional piano strings instrumental",
    "groovy": "chill lofi hip hop beat instrumental",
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
                val = int(max(-0.9, min(0.9, sig * env * 0.30)) * 32767)
                buf += struct.pack("<hh", val, val)
            wf.writeframes(buf)


def fetch_and_prepare_auto_bgm(style: str, total_dur: float, temp_files: List[str]) -> str:
    os.makedirs(BGM_CACHE_DIR, exist_ok=True)
    cached = [
        os.path.join(BGM_CACHE_DIR, f)
        for f in os.listdir(BGM_CACHE_DIR)
        if f.startswith(f"{style}_") and f.endswith(".wav")
        and os.path.getsize(os.path.join(BGM_CACHE_DIR, f)) > 1500000
    ]
    if cached:
        chosen = random.choice(cached)
        print(f"자동 선곡 BGM(캐시) 사용: {os.path.basename(chosen)}")
        return chosen

    query = urllib.parse.quote(STYLE_QUERIES.get(style, "acoustic instrumental"))
    api_url = f"https://api.openverse.org/v1/audio/?q={query}&license=cc0&page_size=12"

    prepared_tracks = []
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "ShortsAutoEngine/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        for idx, item in enumerate(data.get("results", [])):
            if len(prepared_tracks) >= 3:
                break
            dur_ms = item.get("duration")
            if isinstance(dur_ms, (int, float)) and dur_ms < 15000:
                continue

            audio_url = item.get("url")
            if not audio_url:
                continue

            raw_dl = f"/tmp/raw_bgm_{style}_{idx}"
            clean_wav = os.path.join(BGM_CACHE_DIR, f"{style}_{len(prepared_tracks)}.wav")
            try:
                dl_req = urllib.request.Request(audio_url, headers={"User-Agent": "ShortsAutoEngine/1.0"})
                with urllib.request.urlopen(dl_req, timeout=20) as a_resp, open(raw_dl, "wb") as out_f:
                    out_f.write(a_resp.read())

                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", raw_dl,
                        "-af", "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-38dB,loudnorm=I=-18:TP=-2.0:LRA=11",
                        "-t", "90", "-ar", "44100", "-ac", "2",
                        clean_wav,
                    ],
                    check=True,
                    capture_output=True,
                )
                if os.path.exists(clean_wav) and os.path.getsize(clean_wav) > 1500000:
                    prepared_tracks.append(clean_wav)
                    print(f"자동 BGM 확보 및 무음 제거 완료: {item.get('title', clean_wav)}")
            except Exception:
                if os.path.exists(clean_wav):
                    os.remove(clean_wav)
            finally:
                if os.path.exists(raw_dl):
                    os.remove(raw_dl)
    except Exception as e:
        print(f"외부 BGM 조회 지연({e}) → 내장 앰비언트 패드로 자동 전환")

    if prepared_tracks:
        return random.choice(prepared_tracks)

    fallback_wav = "/tmp/fallback_pad.wav"
    temp_files.append(fallback_wav)
    generate_soft_pad_wav(fallback_wav, total_dur, style)
    return fallback_wav


# --- 소소일기 감성 한글 폰트 및 여백 줄바꿈 ---
def find_korean_font() -> str:
    for path in (
        "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
        "/usr/share/fonts/truetype/nanum/NanumBarunpenB.ttf",
        "/usr/share/fonts/truetype/nanum/NanumSquareRoundR.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    ):
        if os.path.exists(path):
            return path
    return "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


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


def cut_clip_no_crop(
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

    zoom_amt = 0.04 if concept == "A" else 0.03
    zoom_expr = (
        f"1+{zoom_amt:.3f}*(t/{clip_dur:.3f})"
        if clip_index % 2 == 0
        else f"1+{zoom_amt:.3f}*(1-t/{clip_dur:.3f})"
    )
    sat = "1.08" if concept == "A" else "1.04"

    if src_w > src_h:
        fc = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,gblur=sigma=24,eq=brightness=-0.16:saturation=0.88[bg];"
            f"[0:v]scale=w='trunc(1080*({zoom_expr})/2)*2':h=-2:eval=frame,"
            f"setsar=1,fps=30,eq=contrast=1.03:saturation={sat}:brightness=0.01[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[vout]"
        )
    else:
        fc = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,"
            f"scale=w='trunc(iw*({zoom_expr})/2)*2':h='trunc(ih*({zoom_expr})/2)*2':eval=frame,"
            f"crop=1080:1920,eq=contrast=1.03:saturation={sat}:brightness=0.01,format=yuv420p[vout]"
        )

    if has_audio:
        cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", input_path, "-t", f"{clip_dur:.3f}",
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "0:a",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart", output_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", input_path,
            "-f", "lavfi", "-t", f"{clip_dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{clip_dur:.3f}",
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "1:a:0",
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
        trans_pool = ["fade", "dissolve", "smoothleft"] if concept == "A" else ["dissolve", "fade", "smoothright"]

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

    # --- 소소일기 감성 상단 헤더 (따뜻한 아이보리 소제목 태그 + 여백 있는 순백색 일기 타이틀) ---
    wrapped_badge = wrap_korean_text(badge_text, max_units=24, max_lines=1)
    wrapped_title = wrap_korean_text(top_title, max_units=26, max_lines=2)

    if wrapped_badge:
        badge_file = "/tmp/top_badge.txt"
        with open(badge_file, "w", encoding="utf-8") as f:
            f.write(wrapped_badge)
        temp_files.append(badge_file)
        filter_parts.append(
            f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(badge_file)}':"
            f"fontcolor=#3D352E:fontsize=27:x=(w-text_w)/2:y=135:"
            f"box=1:boxcolor=#FFFDF7@0.88:boxborderw=10[v_badge]"
        )
        v_cur = "[v_badge]"

    if wrapped_title:
        title_file = "/tmp/top_title.txt"
        with open(title_file, "w", encoding="utf-8") as f:
            f.write(wrapped_title)
        temp_files.append(title_file)
        filter_parts.append(
            f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(title_file)}':"
            f"fontcolor=#FFFFFF:fontsize=44:line_spacing=14:x=(w-text_w)/2:y=198:"
            f"borderw=2:bordercolor=#2C2623@0.68:shadowx=1:shadowy=2:shadowcolor=black@0.48[v_title]"
        )
        v_cur = "[v_title]"

    # --- 소소일기 감성 하단 자막 (검은 사각 박스 제거 · 담백한 크림화이트 · 여백 있는 38pt) ---
    for idx, item in enumerate(cut_items):
        wrapped = wrap_korean_text(item.get("subtitle", ""), max_units=26, max_lines=2)
        if not wrapped:
            continue
        sub_file = f"/tmp/sub_{idx:03d}.txt"
        with open(sub_file, "w", encoding="utf-8") as f:
            f.write(wrapped)
        temp_files.append(sub_file)

        t0 = max(0.0, item["t_start"] + 0.08)
        t1 = max(t0 + 0.25, item["t_end"] - 0.08)
        v_next = f"[vsub{idx}]"
        filter_parts.append(
            f"{v_cur}drawtext=fontfile='{font_path}':textfile='{escape_ffmpeg_path(sub_file)}':"
            f"fontcolor=#FFFDF9:fontsize=38:line_spacing=12:x=(w-text_w)/2:y=1480:"
            f"borderw=2:bordercolor=#2A2421@0.72:shadowx=1:shadowy=2:shadowcolor=black@0.50:"
            f"enable='between(t,{t0:.3f},{t1:.3f})'{v_next}"
        )
        v_cur = v_next

    # 은은한 크림 화이트 상단 진행 바
    filter_parts.append(f"{v_cur}drawbox=x=0:y=0:w='iw*(t/{max(0.5, total_dur):.3f})':h=6:color=#FFFDF7@0.80:t=fill[v_out]")

    base_bgm_vol = "0.22" if concept == "A" else "0.28"
    fade_out_st = max(0.0, total_dur - 2.0)
    filter_parts.append(f"{a_cur}asplit=2[a_voice][a_sc]")
    filter_parts.append(
        f"[{bgm_input_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
        f"atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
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
        "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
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
    root_folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()

    key_map = {"A": "concept_a_info", "B": "concept_b_vlog", "CUSTOM": "custom_concept"}
    if concept not in key_map:
        raise RuntimeError(f"지원하지 않는 컨셉입니다: {concept}")

    drive = get_drive_service()
    output_folder_id = get_output_folder_id(drive, root_folder_id)

    plan_file = find_target_plan_file(drive, output_folder_id, plan_file_id, target_date)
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

    downloaded, video_meta, cut_items, temp_files = {}, {}, [], []
    try:
        for idx, c in enumerate(cuts):
            src_name = c.get("source_video", "").strip()
            if not src_name:
                continue
            if src_name not in downloaded:
                v_file = find_video_by_name(drive, root_folder_id, src_name)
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

            actual_dur = cut_clip_no_crop(
                downloaded[src_name], cut_out, start_sec, end_sec, video_meta[src_name], len(cut_items), concept
            )
            if actual_dur:
                temp_files.append(cut_out)
                sub = c.get("subtitle") or c.get("editorial_caption") or ""
                cut_items.append({"path": cut_out, "duration": actual_dur, "subtitle": sub})

        if not cut_items:
            raise RuntimeError("유효한 컷이 없어 영상을 생성할 수 없습니다.")

        total_est = sum(x["duration"] for x in cut_items)
        bgm_path = fetch_and_prepare_auto_bgm(bgm_style, total_est, temp_files)

        date_prefix = plan_file["name"].split("_")[0]
        output_filename = f"{date_prefix}_plan{plan_id}_{concept}_FINAL.mp4"
        final_path = f"/tmp/{output_filename}"
        temp_files.append(final_path)

        render_final_shorts(cut_items, top_title, badge_text, bgm_path, concept, final_path, temp_files)
        uploaded_id = upload_video_via_webhook(root_folder_id, final_path, output_filename)
        print(f"완성 쇼츠 output 폴더 저장 완료: {output_filename} (ID: {uploaded_id})")
    finally:
        for p in temp_files:
            if os.path.exists(p):
                os.remove(p)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        err_detail = traceback.format_exc()
        print(err_detail)
        report_error_via_webhook(err_detail)
        raise
