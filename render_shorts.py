import io
import json
import os
import subprocess
import sys
import urllib.request
from typing import List, Optional, Tuple

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

TELEGRAM_MAX_BYTES = 48 * 1024 * 1024  # 텔레그램 봇 50MB 제한 여유분 확보


# --- 1. 텔레그램 전송 유틸 (외부 라이브러리 없이 동작) ---
def send_telegram_text(text: str):
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def send_telegram_video(video_path: str, caption: str):
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"

    cmd = [
        "curl", "-sS", "-X", "POST", url,
        "-F", f"chat_id={chat_id}",
        "-F", f"caption={caption[:1000]}",
        "-F", "supports_streaming=true",
        "-F", f"video=@{video_path};type=video/mp4",
    ]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    result = json.loads(res.stdout)
    if not result.get("ok"):
        raise RuntimeError(f"텔레그램 영상 전송 실패: {result}")


# --- 2. 구글 드라이브 조회 및 다운로드 ---
def get_drive_service():
    creds_info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)


def escape_query(val: str) -> str:
    return val.replace("\\", "\\\\").replace("'", "\\'")


def find_target_plan_file(
    service, folder_id: str, plan_file_id: str = "", target_date: str = ""
) -> dict:
    if plan_file_id:
        return service.files().get(
            fileId=plan_file_id, fields="id, name, createdTime"
        ).execute()

    if target_date:
        query = (
            f"'{folder_id}' in parents and name contains '{escape_query(target_date)}' "
            f"and name contains '_daily_shorts_plan.json' and trashed = false"
        )
    else:
        query = (
            f"'{folder_id}' in parents and name contains '_daily_shorts_plan.json' "
            f"and trashed = false"
        )

    results = service.files().list(
        q=query,
        orderBy="createdTime desc",
        pageSize=1,
        fields="files(id, name, createdTime)",
    ).execute()
    files = results.get("files", [])
    if not files:
        label = f"{target_date} 날짜의 " if target_date else ""
        raise RuntimeError(f"구글 드라이브에서 {label}통합 기획안을 찾을 수 없습니다.")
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
    query = (
        f"'{folder_id}' in parents and name = '{escape_query(filename)}' "
        f"and trashed = false"
    )
    results = service.files().list(
        q=query, pageSize=1, fields="files(id, name)"
    ).execute()
    files = results.get("files", [])
    return files[0] if files else None


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


# --- 3. FFmpeg 타임스탬프 파싱 및 9:16 쇼츠 편집 ---
def parse_timestamp(ts: str) -> float:
    parts = [p.strip() for p in str(ts).strip().split(":")]
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def probe_video(path: str) -> Tuple[float, bool]:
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
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    return duration, has_audio


def run_ffmpeg(cmd: List[str]):
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        err_tail = (e.stderr or "")[-600:]
        raise RuntimeError(f"FFmpeg 실행 오류:\n{err_tail}") from e


def cut_clip(
    input_path: str,
    output_path: str,
    start_sec: float,
    end_sec: float,
    duration: float,
    has_audio: bool,
) -> bool:
    start = max(0.0, min(start_sec, max(0.0, duration - 0.3)))
    end = min(duration, end_sec) if duration > 0 else end_sec
    clip_dur = end - start
    if clip_dur < 0.3:
        return False

    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,setsar=1,fps=30,format=yuv420p"
    )

    if has_audio:
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start:.3f}",
            "-i", input_path,
            "-t", f"{clip_dur:.3f}",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart",
            output_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start:.3f}",
            "-i", input_path,
            "-f", "lavfi", "-t", f"{clip_dur:.3f}",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{clip_dur:.3f}",
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            "-shortest",
            "-movflags", "+faststart",
            output_path,
        ]

    run_ffmpeg(cmd)
    return True


def concat_and_optimize(cut_paths: List[str], final_path: str):
    list_path = "/tmp/concat_list.txt"
    with open(list_path, "w", encoding="utf-8") as f:
        for p in cut_paths:
            f.write(f"file '{p}'\n")

    run_ffmpeg([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", list_path,
        "-c:v", "libx264", "-preset", "fast", "-crf", "24",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        final_path,
    ])

    if os.path.getsize(final_path) > TELEGRAM_MAX_BYTES:
        print("파일 크기가 48MB를 초과하여 720p로 자동 압축합니다.")
        compressed_path = "/tmp/final_compressed.mp4"
        run_ffmpeg([
            "ffmpeg", "-y",
            "-i", final_path,
            "-vf", "scale=720:1280,setsar=1,format=yuv420p",
            "-c:v", "libx264", "-preset", "fast", "-crf", "28",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "96k",
            "-movflags", "+faststart",
            compressed_path,
        ])
        os.replace(compressed_path, final_path)


# --- 4. 메인 실행 ---
def main():
    sys.stdout.reconfigure(line_buffering=True)

    concept = os.environ.get("SELECTED_CONCEPT", "A").strip().upper()
    plan_file_id = os.environ.get("PLAN_FILE_ID", "").strip()
    target_date = os.environ.get("TARGET_DATE", "").strip()
    folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()

    key_map = {
        "A": "concept_a_info",
        "B": "concept_b_vlog",
        "CUSTOM": "custom_concept",
    }
    if concept not in key_map:
        raise RuntimeError(f"지원하지 않는 컨셉입니다: {concept} (A, B, CUSTOM만 가능)")

    drive = get_drive_service()
    plan_file = find_target_plan_file(drive, folder_id, plan_file_id, target_date)
    print(f"사용할 기획안 파일: {plan_file['name']}")

    plan = read_json_file(drive, plan_file["id"])
    concept_data = plan.get(key_map[concept], {})
    cuts = concept_data.get("cuts", [])
    if not cuts:
        raise RuntimeError(f"[{concept}] 기획안에 편집할 컷 목록이 비어 있습니다.")

    downloaded = {}
    video_meta = {}
    cut_paths = []
    temp_files = []

    try:
        for idx, c in enumerate(cuts):
            src_name = c.get("source_video", "").strip()
            if not src_name:
                continue

            if src_name not in downloaded:
                v_file = find_video_by_name(drive, folder_id, src_name)
                if not v_file:
                    print(f"원본 영상을 드라이브에서 찾지 못해 건너뜁니다: {src_name}")
                    continue
                local_src = f"/tmp/src_{len(downloaded)}_{src_name}"
                print(f"원본 영상 다운로드: {src_name}")
                download_file(drive, v_file["id"], local_src)
                downloaded[src_name] = local_src
                temp_files.append(local_src)
                video_meta[src_name] = probe_video(local_src)

            duration, has_audio = video_meta[src_name]
            start_sec = parse_timestamp(c["start"])
            end_sec = parse_timestamp(c["end"])
            cut_out = f"/tmp/cut_{idx:03d}.mp4"

            print(f"컷 {idx + 1}/{len(cuts)} 추출: {src_name} ({c['start']} ~ {c['end']})")
            if cut_clip(downloaded[src_name], cut_out, start_sec, end_sec, duration, has_audio):
                cut_paths.append(cut_out)
                temp_files.append(cut_out)

        if not cut_paths:
            raise RuntimeError("추출에 성공한 유효한 컷이 없어 영상을 생성할 수 없습니다.")

        date_prefix = plan_file["name"].split("_")[0]
        final_path = f"/tmp/{date_prefix}_concept_{concept}_shorts.mp4"
        temp_files.append(final_path)

        print(f"총 {len(cut_paths)}개 컷 병합 및 렌더링 중...")
        concat_and_optimize(cut_paths, final_path)

        size_mb = os.path.getsize(final_path) / (1024 * 1024)
        print(f"렌더링 완료: {final_path} ({size_mb:.1f} MB)")

        if concept == "A":
            caption = (
                f"🎬 [컨셉 A] 컷편집 완성!\n"
                f"• 제목: {concept_data.get('recommended_title', '')}\n"
                f"• 3초 후킹: {concept_data.get('hook_3sec', '')}\n"
                f"• 반영 컷: {len(cut_paths)}개 ({size_mb:.1f}MB)"
            )
        elif concept == "B":
            caption = (
                f"🌿 [컨셉 B] 컷편집 완성!\n"
                f"• 추천 BGM: {concept_data.get('bgm_mood', '')}\n"
                f"• 자막 톤: {concept_data.get('subtitle_tone', '')}\n"
                f"• 반영 컷: {len(cut_paths)}개 ({size_mb:.1f}MB)"
            )
        else:
            caption = (
                f"✨ [커스텀 기획안] 컷편집 완성!\n"
                f"• 제목: {concept_data.get('recommended_title', '맞춤 편집본')}\n"
                f"• 메모: {concept_data.get('hook_3sec') or concept_data.get('bgm_mood', '')}\n"
                f"• 반영 컷: {len(cut_paths)}개 ({size_mb:.1f}MB)"
            )

        print("텔레그램으로 완성 영상 전송 중...")
        send_telegram_video(final_path, caption)
        print("텔레그램 영상 전송 완료!")
    finally:
        for p in temp_files + ["/tmp/concat_list.txt"]:
            if os.path.exists(p):
                os.remove(p)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"오류 발생: {e}")
        try:
            send_telegram_text(f"❌ 쇼츠 영상 제작 중 오류가 발생했습니다.\n원인: {e}")
        except Exception:
            pass
        raise
