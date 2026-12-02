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
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from PIL import Image, ImageDraw, ImageFont

# =====================================================================
# [간편 디자인 미세 조정] 아래 숫자만 수정해도 레이아웃이 바로 바뀝니다.
# =====================================================================
STYLE_CONFIG = {
    "CHANNEL_NAME": "소소일기",
    "PILL_Y": 84,                 # 상단 듀얼 배지 높이 (작을수록 위)
    "PILL_FONT_SIZE": 27,         # 상단 배지 글자 크기
    "TITLE_Y": 162,               # 상단 고정 제목 높이
    "TITLE_FONT_SIZE": 52,        # 상단 제목 글자 크기 (17자 초과 시 자동 축소)
    "STICKER_FONT_SIZE": 31,      # 상황 캡슐 스티커 글자 크기
    "STICKER_Y_RIGHT": 375,       # 오른쪽 스티커 높이
    "STICKER_Y_LEFT": 420,        # 왼쪽 스티커 높이
    "SUBTITLE_Y": 1430,           # 하단 메인 자막 높이 (클수록 아래)
    "SUBTITLE_FONT_SIZE": 52,     # 하단 메인 자막 글자 크기
    "SUB_CAPTION_FONT_SIZE": 34,  # 괄호 보조 리액션 글자 크기
    "SPEAKER_FONT_SIZE": 25,      # 화자 알약 배지 글자 크기
    "BGM_VOLUME_A": "0.22",       # 컨셉 A 배경음악 볼륨 (0.15~0.35 권장)
    "BGM_VOLUME_B": "0.28",       # 컨셉 B 배경음악 볼륨
    "TRANSITION_SEC": 0.20,       # 컷 전환 페이드 길이(초)
}
# =====================================================================

KST = timezone(timedelta(hours=9))
BGM_CACHE_DIR = "/tmp/bgm_cache"
VIDEO_W, VIDEO_H = 1080, 1920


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


# --- 소소일기 채널 1:1 비주얼 오버레이 (Pillow RGBA 렌더링) ---
def find_font_path(bold: bool = True) -> str:
    candidates = (
        [
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundEB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicExtraBold.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundR.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    return "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def clean_text_for_soso(text: str) -> str:
    s = str(text or "")
    s = s.replace("✨", "").replace("✦", "").replace("⭐", "★").replace("💛", "♥").replace("❤️", "♥").replace("🤍", "♥")
    cleaned = re.sub(
        r"[^\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318Fa-zA-Z0-9\s.,!?~·:;()\[\]\"'\-+/%&★♥]",
        "",
        s,
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def wrap_lines(text: str, max_units: int = 24, max_lines: int = 2) -> List[str]:
    clean = clean_text_for_soso(text)
    if not clean:
        return []
    words = clean.split(" ")
    lines, cur_line, cur_units = [], "", 0

    def u_len(ch: str) -> int:
        return 2 if ord(ch) > 127 else 1

    for word in words:
        w_units = sum(u_len(c) for c in word)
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
    return lines[:max_lines]


def draw_sparkle(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill=(255, 224, 102, 255)):
    inner = r * 0.28
    pts = [
        (cx, cy - r),
        (cx + inner, cy - inner),
        (cx + r, cy),
        (cx + inner, cy + inner),
        (cx, cy + r),
        (cx - inner, cy + inner),
        (cx - r, cy),
        (cx - inner, cy - inner),
    ]
    shadow_pts = [(x, y + 2) for x, y in pts]
    draw.polygon(shadow_pts, fill=(15, 15, 15, 200))
    draw.polygon(pts, fill=fill, outline=(30, 25, 20, 220))


def measure_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, sw: int = 0) -> Tuple[int, int, int, int]:
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=sw)
    return bbox[2] - bbox[0], bbox[3] - bbox[1], bbox[0], bbox[1]


def draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont,
    bg_rgba: Tuple[int, int, int, int],
    fg_rgba: Tuple[int, int, int, int],
    px: int = 22,
    py: int = 11,
    border_rgba: Optional[Tuple[int, int, int, int]] = None,
    dot_rgba: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int]:
    tw, th, bx, by = measure_text(draw, text, font, 0)
    dot_space = 22 if dot_rgba else 0
    pw = tw + px * 2 + dot_space
    ph = th + py * 2
    radius = ph // 2

    draw.rounded_rectangle([x, y + 4, x + pw, y + ph + 4], radius=radius, fill=(0, 0, 0, 90))
    draw.rounded_rectangle(
        [x, y, x + pw, y + ph],
        radius=radius,
        fill=bg_rgba,
        outline=border_rgba,
        width=3 if border_rgba else 0,
    )

    tx = x + px + dot_space
    ty = y + (ph - th) // 2 - by
    if dot_rgba:
        dr = 6
        dcx = x + px + dr
        dcy = y + ph // 2
        draw.ellipse([dcx - dr, dcy - dr, dcx + dr, dcy + dr], fill=dot_rgba)

    draw.text((tx, ty), text, font=font, fill=fg_rgba)
    return pw, ph


def draw_outlined_centered_lines(
    draw: ImageDraw.ImageDraw,
    lines: List[str],
    center_x: int,
    start_y: int,
    font: ImageFont.FreeTypeFont,
    fill_rgba: Tuple[int, int, int, int],
    stroke_w: int = 6,
    line_gap: int = 14,
    sparkles: bool = False,
) -> int:
    cur_y = start_y
    for idx, line in enumerate(lines):
        tw, th, bx, by = measure_text(draw, line, font, stroke_w)
        tx = int(center_x - tw / 2)
        draw.text((tx - bx, cur_y - by + 4), line, font=font, fill=(0, 0, 0, 145), stroke_width=stroke_w, stroke_fill=(0, 0, 0, 145))
        draw.text((tx - bx, cur_y - by), line, font=font, fill=fill_rgba, stroke_width=stroke_w, stroke_fill=(18, 18, 18, 245))

        if sparkles and idx == 0:
            sp_y = cur_y + th / 2
            draw_sparkle(draw, tx - 26, sp_y, 16)
            draw_sparkle(draw, tx + tw + 26, sp_y, 16)

        cur_y += th + line_gap
    return cur_y


def create_soso_header_png(top_title: str, category_tag: str, dest_path: str):
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))

    grad = Image.new("RGBA", (1, VIDEO_H), (0, 0, 0, 0))
    px_map = grad.load()
    for y in range(0, 420):
        alpha = int(155 * ((1.0 - y / 420.0) ** 1.4))
        px_map[0, y] = (0, 0, 0, alpha)
    for y in range(1260, VIDEO_H):
        t = (y - 1260) / float(VIDEO_H - 1260)
        alpha = int(165 * (t ** 1.3))
        px_map[0, y] = (0, 0, 0, alpha)
    img.alpha_composite(grad.resize((VIDEO_W, VIDEO_H)))

    draw = ImageDraw.Draw(img)
    font_pill = ImageFont.truetype(find_font_path(bold=True), STYLE_CONFIG["PILL_FONT_SIZE"])
    is_past = "추억" in category_tag or "과거" in category_tag

    left_text = STYLE_CONFIG["CHANNEL_NAME"]
    right_text = clean_text_for_soso(category_tag) or "오늘의 일상"

    lw, _, _, _ = measure_text(draw, left_text, font_pill)
    rw, _, _, _ = measure_text(draw, right_text, font_pill)
    left_pw = lw + 22 * 2 + 22
    right_pw = rw + 22 * 2 + 22
    gap = 16
    start_x = (VIDEO_W - (left_pw + gap + right_pw)) // 2
    pill_y = STYLE_CONFIG["PILL_Y"]

    draw_pill(
        draw, start_x, pill_y, left_text, font_pill,
        bg_rgba=(247, 203, 72, 245), fg_rgba=(35, 28, 22, 255),
        px=22, py=11, border_rgba=(255, 255, 255, 210), dot_rgba=(65, 48, 30, 220),
    )

    if is_past:
        r_bg, r_fg, r_dot = (92, 68, 56, 240), (255, 248, 236, 255), (247, 203, 72, 240)
    else:
        r_bg, r_fg, r_dot = (34, 166, 158, 245), (255, 255, 255, 255), (255, 234, 140, 245)

    draw_pill(
        draw, start_x + left_pw + gap, pill_y, right_text, font_pill,
        bg_rgba=r_bg, fg_rgba=r_fg,
        px=22, py=11, border_rgba=(255, 255, 255, 200), dot_rgba=r_dot,
    )

    clean_title = clean_text_for_soso(top_title)
    if clean_title:
        base_title_sz = STYLE_CONFIG["TITLE_FONT_SIZE"]
        title_size = base_title_sz if len(clean_title) <= 17 else max(38, base_title_sz - 7)
        font_title = ImageFont.truetype(find_font_path(bold=True), title_size)
        title_lines = wrap_lines(clean_title, max_units=30, max_lines=2)
        draw_outlined_centered_lines(
            draw, title_lines, VIDEO_W // 2, STYLE_CONFIG["TITLE_Y"], font_title,
            fill_rgba=(255, 255, 255, 255), stroke_w=6, line_gap=14, sparkles=True,
        )

    img.save(dest_path, "PNG")


def create_soso_cut_overlay_png(cut_item: dict, cut_index: int, dest_path: str):
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 1. 좌/우 상단 플로팅 상황 스티커
    sticker_text = clean_text_for_soso(cut_item.get("sticker", ""))
    if sticker_text:
        sticker_palette = {
            "blue": (74, 158, 230, 240),
            "red": (224, 82, 99, 240),
            "orange": (235, 146, 44, 240),
            "green": (58, 166, 107, 240),
        }
        c_key = str(cut_item.get("sticker_color", "")).lower()
        bg_col = sticker_palette.get(c_key, list(sticker_palette.values())[cut_index % 4])
        font_stk = ImageFont.truetype(find_font_path(bold=True), STYLE_CONFIG["STICKER_FONT_SIZE"])
        sw, _, _, _ = measure_text(draw, sticker_text, font_stk)
        pw = sw + 24 * 2
        if cut_index % 2 == 0:
            sx = VIDEO_W - pw - 68
            sy = STYLE_CONFIG["STICKER_Y_RIGHT"]
        else:
            sx = 68
            sy = STYLE_CONFIG["STICKER_Y_LEFT"]
        draw_pill(
            draw, sx, sy, sticker_text, font_stk,
            bg_rgba=bg_col, fg_rgba=(255, 255, 255, 255),
            px=24, py=12, border_rgba=(255, 255, 255, 230),
        )

    # 2. 하단 3단 자막 (화자 알약 -> 메인 자막 -> 괄호 보조 리액션)
    speaker = clean_text_for_soso(cut_item.get("speaker", ""))
    main_sub = clean_text_for_soso(cut_item.get("subtitle", ""))
    sub_cap = clean_text_for_soso(cut_item.get("sub_caption", ""))
    is_highlight = bool(cut_item.get("highlight", False))

    base_y = STYLE_CONFIG["SUBTITLE_Y"]
    if speaker:
        spk_font = ImageFont.truetype(find_font_path(bold=True), STYLE_CONFIG["SPEAKER_FONT_SIZE"])
        spk_w, _, _, _ = measure_text(draw, speaker, spk_font)
        spk_pw = spk_w + 18 * 2
        if "아빠" in speaker:
            spk_bg = (58, 148, 220, 245)
        elif "엄마" in speaker:
            spk_bg = (226, 109, 138, 245)
        else:
            spk_bg = (238, 148, 38, 245)
        draw_pill(
            draw, (VIDEO_W - spk_pw) // 2, base_y - 54, speaker, spk_font,
            bg_rgba=spk_bg, fg_rgba=(255, 255, 255, 255),
            px=18, py=8, border_rgba=(255, 255, 255, 220),
        )

    next_y = base_y
    if main_sub:
        base_sub_sz = STYLE_CONFIG["SUBTITLE_FONT_SIZE"]
        main_size = base_sub_sz if len(main_sub) <= 15 else max(38, base_sub_sz - 6)
        font_main = ImageFont.truetype(find_font_path(bold=True), main_size)
        main_lines = wrap_lines(main_sub, max_units=28, max_lines=2)
        main_color = (255, 227, 105, 255) if is_highlight else (255, 255, 255, 255)
        next_y = draw_outlined_centered_lines(
            draw, main_lines, VIDEO_W // 2, base_y, font_main,
            fill_rgba=main_color, stroke_w=6, line_gap=12, sparkles=is_highlight,
        )

    if sub_cap:
        if not (sub_cap.startswith("(") and sub_cap.endswith(")")):
            sub_cap = f"({sub_cap})"
        font_cap = ImageFont.truetype(find_font_path(bold=False), STYLE_CONFIG["SUB_CAPTION_FONT_SIZE"])
        cap_lines = wrap_lines(sub_cap, max_units=36, max_lines=2)
        draw_outlined_centered_lines(
            draw, cap_lines, VIDEO_W // 2, next_y + 4, font_cap,
            fill_rgba=(255, 253, 244, 255), stroke_w=4, line_gap=10, sparkles=False,
        )

    img.save(dest_path, "PNG")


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

    zoom_amt = 0.035 if concept == "A" else 0.025
    zoom_expr = (
        f"1+{zoom_amt:.3f}*(t/{clip_dur:.3f})"
        if clip_index % 2 == 0
        else f"1+{zoom_amt:.3f}*(1-t/{clip_dur:.3f})"
    )
    sat = "1.08" if concept == "A" else "1.05"

    if src_w > src_h:
        fc = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,gblur=sigma=24,eq=brightness=-0.16:saturation=0.90[bg];"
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


def infer_category_tag(source_videos: List[str]) -> str:
    now_kst = datetime.now(KST)
    for name in source_videos:
        m = re.search(r"(20\d{2})(\d{2})(\d{2})", str(name))
        if m:
            try:
                vid_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=KST)
                if (now_kst - vid_dt).days > 60:
                    return "추억일기 · 과거"
            except ValueError:
                pass
    return "오늘의 일상"


def render_final_shorts(
    cut_items: List[dict],
    top_title: str,
    category_tag: str,
    bgm_path: str,
    concept: str,
    final_path: str,
    temp_files: List[str],
):
    inputs = []
    for item in cut_items:
        inputs.extend(["-i", item["path"]])

    bgm_input_idx = len(cut_items)
    inputs.extend(["-stream_loop", "-1", "-i", bgm_path])

    header_png = "/tmp/soso_header.png"
    create_soso_header_png(top_title, category_tag, header_png)
    temp_files.append(header_png)
    header_idx = bgm_input_idx + 1
    inputs.extend(["-i", header_png])

    cut_png_indices = []
    for idx, item in enumerate(cut_items):
        ov_path = f"/tmp/soso_cut_{idx:03d}.png"
        create_soso_cut_overlay_png(item, idx, ov_path)
        temp_files.append(ov_path)
        cut_png_indices.append(header_idx + 1 + idx)
        inputs.extend(["-i", ov_path])

    filter_parts = []
    n = len(cut_items)
    transition_sec = STYLE_CONFIG["TRANSITION_SEC"]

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
        trans_pool = ["fade", "dissolve"] if concept == "A" else ["dissolve", "fade"]

        for i in range(1, n):
            d_i = cut_items[i]["duration"]
            t_dur = min(transition_sec, cum_dur * 0.22, d_i * 0.22)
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

    filter_parts.append(f"{v_cur}[{header_idx}:v]overlay=0:0:eof_action=repeat[v_hdr]")
    v_cur = "[v_hdr]"

    for idx, item in enumerate(cut_items):
        t0 = max(0.0, item["t_start"] + 0.05)
        t1 = max(t0 + 0.25, item["t_end"] - 0.05)
        ov_idx = cut_png_indices[idx]
        v_next = f"[vov{idx}]"
        filter_parts.append(
            f"{v_cur}[{ov_idx}:v]overlay=0:0:eof_action=repeat:enable='between(t,{t0:.3f},{t1:.3f})'{v_next}"
        )
        v_cur = v_next

    filter_parts.append(f"{v_cur}format=yuv420p[v_out]")

    base_bgm_vol = STYLE_CONFIG["BGM_VOLUME_A"] if concept == "A" else STYLE_CONFIG["BGM_VOLUME_B"]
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
        source_videos = target_plan.get("source_videos", [])
        category_tag = target_plan.get("category_tag") or infer_category_tag(source_videos)
    else:
        target_plan, theme_title, category_tag = root_data, "오늘의 쇼츠", "오늘의 일상"

    concept_data = target_plan.get(key_map[concept], {})
    cuts = concept_data.get("cuts", [])
    if not cuts:
        raise RuntimeError(f"[기획안 {plan_id} - {concept}]에 편집할 컷 목록이 비어 있습니다.")

    top_title = concept_data.get("top_title") or concept_data.get("recommended_title") or theme_title
    fallback_sticker = clean_text_for_soso(
        concept_data.get("hook_3sec") if concept == "A" else (concept_data.get("subtitle_tone") or "")
    )
    if len(fallback_sticker) > 10:
        fallback_sticker = fallback_sticker[:9]

    bgm_style = resolve_bgm_style(concept_data, theme_title, concept)

    downloaded, video_meta, cut_items, temp_files = {}, {}, [], []
    try:
        total_cuts = len(cuts)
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
                has_highlight = c.get("highlight")
                if has_highlight is None:
                    has_highlight = idx in (0, total_cuts - 1)
                sub_cap = c.get("sub_caption", "")
                if not sub_cap and idx == total_cuts - 1:
                    sub_cap = "댓글로 응원 남겨 주세요 ♥"
                sticker = c.get("sticker", "")
                if not sticker and idx == 0 and fallback_sticker:
                    sticker = f"{fallback_sticker} ★"

                cut_items.append({
                    "path": cut_out,
                    "duration": actual_dur,
                    "speaker": c.get("speaker", ""),
                    "subtitle": sub,
                    "sub_caption": sub_cap,
                    "highlight": bool(has_highlight),
                    "sticker": sticker,
                    "sticker_color": c.get("sticker_color", ""),
                })

        if not cut_items:
            raise RuntimeError("유효한 컷이 없어 영상을 생성할 수 없습니다.")

        total_est = sum(x["duration"] for x in cut_items)
        bgm_path = fetch_and_prepare_auto_bgm(bgm_style, total_est, temp_files)

        date_prefix = plan_file["name"].split("_")[0]
        output_filename = f"{date_prefix}_plan{plan_id}_{concept}_FINAL.mp4"
        final_path = f"/tmp/{output_filename}"
        temp_files.append(final_path)

        render_final_shorts(cut_items, top_title, category_tag, bgm_path, concept, final_path, temp_files)
        uploaded_id = upload_video_via_webhook(root_folder_id, final_path, output_filename)
        print(f"소소일기 스타일 쇼츠 저장 완료: {output_filename} (ID: {uploaded_id})")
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
