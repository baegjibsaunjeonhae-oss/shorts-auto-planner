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
# - 박스/알약/스티커/반짝이 제거: 굵은 검은 테두리 + 깔끔한 1줄 자막 스타일
# - 15초 화면 정지 방지(EOF 안전 마진) + 켄번즈 줌/전역 색감 필터 제거
# - 화자 유무 기반 타임라인 BGM 더킹 적용
# =====================================================================
STYLE_CONFIG = {
    "CHANNEL_NAME": "소소일기",
    "CHANNEL_Y": 96,                  # 상단 작은 채널명 높이
    "CHANNEL_FONT_SIZE": 30,          # 상단 채널명 글자 크기
    "TITLE_Y": 152,                   # 상단 고정 제목 높이
    "TITLE_FONT_SIZE": 64,            # 상단 제목 기본 글자 크기 (길면 자동 축소)
    "TITLE_STROKE_WIDTH": 8,          # 상단 제목 검은 테두리 두께
    "SUBTITLE_Y": 1470,               # 하단 1줄 메인 자막 높이 (클수록 아래)
    "SUBTITLE_FONT_SIZE": 58,         # 하단 메인 자막 기본 글자 크기 (1줄 맞춤 자동 축소)
    "SUBTITLE_MIN_FONT_SIZE": 40,     # 하단 자막 최소 글자 크기
    "SUBTITLE_STROKE_WIDTH": 8,       # 하단 자막 검은 테두리 두께
    "BGM_VOL_SPEECH": 0.10,           # 대사(화자) 있는 컷의 BGM 볼륨
    "BGM_VOL_NORMAL_A": 0.24,         # 대사 없는 컷의 BGM 볼륨 (컨셉 A)
    "BGM_VOL_NORMAL_B": 0.28,         # 대사 없는 컷의 BGM 볼륨 (컨셉 B)
    "EOF_SAFETY_MARGIN_SEC": 0.40,    # 원본 영상 끝부분 정지 방지 안전 마진(초)
    "TRANSITION_SEC": 0.18,           # 컷 전환 페이드 길이(초)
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


# --- 심플 무박스(No-Box) 1줄 자막 & 상단 타이틀 오버레이 (Pillow RGBA) ---
def find_font_path(bold: bool = True) -> str:
    candidates = (
        [
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundEB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicExtraBold.ttf",
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundB.ttf",
            "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
            "/usr/share/fonts/truetype/nanum/NanumSquareRoundR.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    return "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def clean_text_for_soso(text: str) -> str:
    s = str(text or "")
    s = (
        s.replace("✨", "")
        .replace("✦", "")
        .replace("⭐", "★")
        .replace("💛", "♥")
        .replace("❤️", "♥")
        .replace("🤍", "♥")
    )
    cleaned = re.sub(
        r"[^\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318Fa-zA-Z0-9\s.,!?~·:;()\[\]\"'\-+/%&★♥♬]",
        "",
        s,
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def measure_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, sw: int = 0
) -> Tuple[int, int, int, int]:
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=sw)
    return bbox[2] - bbox[0], bbox[3] - bbox[1], bbox[0], bbox[1]


def split_balanced_two_lines(text: str, max_chars_single: int = 11) -> List[str]:
    clean = clean_text_for_soso(text)
    if not clean:
        return []
    if len(clean) <= max_chars_single:
        return [clean]

    words = clean.split(" ")
    if len(words) == 1:
        mid = len(clean) // 2
        return [clean[:mid], clean[mid:]]

    best_split = 1
    best_diff = 10**9
    for i in range(1, len(words)):
        left = " ".join(words[:i])
        right = " ".join(words[i:])
        diff = abs(len(left) - len(right))
        if diff < best_diff:
            best_diff = diff
            best_split = i

    return [" ".join(words[:best_split]), " ".join(words[best_split:])]


def fit_font_to_width(
    draw: ImageDraw.ImageDraw,
    lines: List[str],
    font_path: str,
    start_size: int,
    min_size: int,
    max_width: int,
    stroke_w: int,
) -> ImageFont.FreeTypeFont:
    size = start_size
    while size > min_size:
        font = ImageFont.truetype(font_path, size)
        widest = max((measure_text(draw, line, font, stroke_w)[0] for line in lines), default=0)
        if widest <= max_width:
            return font
        size -= 2
    return ImageFont.truetype(font_path, min_size)


def draw_outlined_text_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    center_x: int,
    top_y: int,
    font: ImageFont.FreeTypeFont,
    fill_rgba: Tuple[int, int, int, int],
    stroke_w: int = 8,
    highlight_word: str = "",
    highlight_rgba: Tuple[int, int, int, int] = (255, 232, 92, 255),
) -> int:
    tw, th, bx, by = measure_text(draw, text, font, stroke_w)
    start_x = int(center_x - tw / 2)

    hw = clean_text_for_soso(highlight_word)
    if hw and hw in text:
        idx = text.find(hw)
        segments = [
            (text[:idx], fill_rgba),
            (hw, highlight_rgba),
            (text[idx + len(hw):], fill_rgba),
        ]
    else:
        segments = [(text, fill_rgba)]

    cur_x = start_x
    for seg_text, seg_color in segments:
        if not seg_text:
            continue
        # 부드러운 드롭 섀도우
        draw.text(
            (cur_x - bx, top_y - by + 4),
            seg_text,
            font=font,
            fill=(0, 0, 0, 150),
            stroke_width=stroke_w,
            stroke_fill=(0, 0, 0, 150),
        )
        # 본문 + 굵은 검은 테두리
        draw.text(
            (cur_x - bx, top_y - by),
            seg_text,
            font=font,
            fill=seg_color,
            stroke_width=stroke_w,
            stroke_fill=(12, 12, 12, 255),
        )
        advance = draw.textlength(seg_text, font=font)
        cur_x += advance

    return top_y + th


def create_soso_header_png(top_title: str, category_tag: str, dest_path: str):
    """박스/배지 없이 깔끔한 상단 채널명 + 2줄 강조 타이틀(노랑/흰색) 렌더링."""
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))

    # 자막 가독성용 은은한 상·하단 그라데이션 (과한 어두움/박스 없음)
    grad = Image.new("RGBA", (1, VIDEO_H), (0, 0, 0, 0))
    px_map = grad.load()
    for y in range(0, 380):
        alpha = int(145 * ((1.0 - y / 380.0) ** 1.45))
        px_map[0, y] = (0, 0, 0, alpha)
    for y in range(1320, VIDEO_H):
        t = (y - 1320) / float(VIDEO_H - 1320)
        alpha = int(135 * (t ** 1.4))
        px_map[0, y] = (0, 0, 0, alpha)
    img.alpha_composite(grad.resize((VIDEO_W, VIDEO_H)))

    draw = ImageDraw.Draw(img)
    bold_font_path = find_font_path(bold=True)

    # 1. 상단 미니 채널명 (박스 없음)
    channel_label = clean_text_for_soso(STYLE_CONFIG["CHANNEL_NAME"])
    if channel_label:
        font_ch = ImageFont.truetype(bold_font_path, STYLE_CONFIG["CHANNEL_FONT_SIZE"])
        draw_outlined_text_centered(
            draw,
            channel_label,
            VIDEO_W // 2,
            STYLE_CONFIG["CHANNEL_Y"],
            font_ch,
            fill_rgba=(245, 240, 228, 235),
            stroke_w=3,
        )

    # 2. 상단 메인 타이틀 (1줄: 노랑 / 2줄: 흰색, 굵은 검은 테두리)
    clean_title = clean_text_for_soso(top_title)
    if clean_title:
        title_lines = split_balanced_two_lines(clean_title, max_chars_single=11)
        sw = STYLE_CONFIG["TITLE_STROKE_WIDTH"]
        font_title = fit_font_to_width(
            draw,
            title_lines,
            bold_font_path,
            start_size=STYLE_CONFIG["TITLE_FONT_SIZE"],
            min_size=44,
            max_width=VIDEO_W - 140,
            stroke_w=sw,
        )
        cur_y = STYLE_CONFIG["TITLE_Y"]
        for idx, line in enumerate(title_lines):
            line_color = (255, 232, 92, 255) if idx == 0 else (255, 255, 255, 255)
            cur_y = draw_outlined_text_centered(
                draw,
                line,
                VIDEO_W // 2,
                cur_y,
                font_title,
                fill_rgba=line_color,
                stroke_w=sw,
            )
            cur_y += 14

    img.save(dest_path, "PNG")


def create_soso_cut_overlay_png(cut_item: dict, cut_index: int, dest_path: str):
    """캡처 스타일의 심플한 하단 1줄 흰색 자막 + 굵은 검은 테두리 (박스/스티커/화자배지 없음)."""
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    main_sub = clean_text_for_soso(cut_item.get("subtitle", ""))
    if not main_sub:
        img.save(dest_path, "PNG")
        return

    bold_font_path = find_font_path(bold=True)
    sw = STYLE_CONFIG["SUBTITLE_STROKE_WIDTH"]
    max_w = VIDEO_W - 130
    highlight_word = clean_text_for_soso(cut_item.get("highlight_word", ""))

    # 1줄 맞춤 자동 폰트 크기 조정
    font_main = fit_font_to_width(
        draw,
        [main_sub],
        bold_font_path,
        start_size=STYLE_CONFIG["SUBTITLE_FONT_SIZE"],
        min_size=STYLE_CONFIG["SUBTITLE_MIN_FONT_SIZE"],
        max_width=max_w,
        stroke_w=sw,
    )
    tw, _, _, _ = measure_text(draw, main_sub, font_main, sw)

    # 최소 폰트로도 너무 긴 예외 문장만 2줄 균형 분할
    if tw > max_w:
        lines = split_balanced_two_lines(main_sub, max_chars_single=12)
        font_main = fit_font_to_width(
            draw,
            lines,
            bold_font_path,
            start_size=STYLE_CONFIG["SUBTITLE_FONT_SIZE"] - 4,
            min_size=38,
            max_width=max_w,
            stroke_w=sw,
        )
        cur_y = STYLE_CONFIG["SUBTITLE_Y"] - 28
        for line in lines:
            cur_y = draw_outlined_text_centered(
                draw,
                line,
                VIDEO_W // 2,
                cur_y,
                font_main,
                fill_rgba=(255, 255, 255, 255),
                stroke_w=sw,
                highlight_word=highlight_word,
            )
            cur_y += 12
    else:
        draw_outlined_text_centered(
            draw,
            main_sub,
            VIDEO_W // 2,
            STYLE_CONFIG["SUBTITLE_Y"],
            font_main,
            fill_rgba=(255, 255, 255, 255),
            stroke_w=sw,
            highlight_word=highlight_word,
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
    """원본 길이를 안전 마진(0.4초)으로 클램핑하여 EOF 화면 정지 버그를 방지하고,
    켄번즈 줌/전역 색감 보정 없이 원본 화질 그대로 빠르게 컷팅합니다."""
    duration, has_audio, src_w, src_h = meta
    eof_margin = STYLE_CONFIG["EOF_SAFETY_MARGIN_SEC"]

    if duration > 0:
        safe_end = min(end_sec, max(0.0, duration - eof_margin))
    else:
        safe_end = end_sec

    start = max(0.0, min(start_sec, max(0.0, safe_end - 0.5)))
    clip_dur = safe_end - start
    if clip_dur < 0.5:
        print(f"컷 {clip_index} 건너뜀: 유효 구간 부족 (요청 {start_sec:.2f}~{end_sec:.2f}s / 원본 {duration:.2f}s)")
        return None

    if src_w > src_h:
        # 가로 영상: 과도한 블러 대신 깔끔한 다크 레터박스 중앙 배치
        fc = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=#0D0D0D,"
            "setsar=1,fps=30,format=yuv420p[vout]"
        )
    else:
        # 세로 영상: 원본 색감 유지 + 프레임당 줌 제거로 흔들림/용량 급증 방지
        fc = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,format=yuv420p[vout]"
        )

    if has_audio:
        cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", input_path, "-t", f"{clip_dur:.3f}",
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "0:a",
            "-c:v", "libx264", "-profile:v", "main", "-level", "4.0",
            "-preset", "veryfast", "-crf", "20", "-r", "30", "-vsync", "cfr",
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
            "-c:v", "libx264", "-profile:v", "main", "-level", "4.0",
            "-preset", "veryfast", "-crf", "20", "-r", "30", "-vsync", "cfr",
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


def build_bgm_volume_expr(cut_items: List[dict], concept: str) -> str:
    """화자(speaker)가 있는 컷 구간에서만 BGM 볼륨을 낮추는 타임라인 수식을 생성합니다.
    (sidechaincompress의 배경 소음 펌핑 현상 제거)"""
    vol_normal = (
        STYLE_CONFIG["BGM_VOL_NORMAL_A"] if concept == "A" else STYLE_CONFIG["BGM_VOL_NORMAL_B"]
    )
    vol_speech = STYLE_CONFIG["BGM_VOL_SPEECH"]

    speech_windows = []
    for item in cut_items:
        has_speaker = bool(clean_text_for_soso(item.get("speaker", "")))
        if has_speaker:
            t0 = max(0.0, float(item["t_start"]))
            t1 = max(t0 + 0.1, float(item["t_end"]))
            speech_windows.append((t0, t1))

    if not speech_windows:
        return f"{vol_normal:.3f}"

    cond = "+".join(f"between(t,{t0:.3f},{t1:.3f})" for t0, t1 in speech_windows)
    return f"if(gt({cond},0),{vol_speech:.3f},{vol_normal:.3f})"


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
            filter_parts.append(
                f"{v_cur}[{i}:v]xfade=transition={trans_name}:duration={t_dur:.3f}:offset={offset:.3f}{v_next}"
            )
            filter_parts.append(
                f"{a_cur}[{i}:a]acrossfade=d={t_dur:.3f}:c1=tri:c2=tri{a_next}"
            )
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

    # 타임라인 기반 BGM 더킹 (화자 있는 컷에서만 자연스럽게 볼륨 다운)
    bgm_vol_expr = build_bgm_volume_expr(cut_items, concept)
    fade_out_st = max(0.0, total_dur - 2.0)
    filter_parts.append(
        f"[{bgm_input_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
        f"atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
        f"volume='{bgm_vol_expr}':eval=frame,"
        f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_st:.3f}:d=2.0[a_bgm_ducked]"
    )
    filter_parts.append(
        f"{a_cur}[a_bgm_ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[a_out]"
    )

    cmd = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        "-map", "[v_out]", "-map", "[a_out]", "-t", f"{total_dur:.3f}",
        "-c:v", "libx264", "-profile:v", "main", "-level", "4.0",
        "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-r", "30", "-vsync", "cfr",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart", "-brand", "mp42", final_path,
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
                cut_items.append({
                    "path": cut_out,
                    "duration": actual_dur,
                    "speaker": c.get("speaker", ""),
                    "subtitle": sub,
                    "highlight_word": c.get("highlight_word", ""),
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
        print(f"소소일기 심플 스타일 쇼츠 저장 완료: {output_filename} (ID: {uploaded_id})")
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
