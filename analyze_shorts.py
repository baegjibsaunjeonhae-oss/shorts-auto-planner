import io
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional

from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))
PRIMARY_MODEL = "gemini-3.6-flash"
CALL_TIMEOUT_SEC = 180
LEDGER_FILENAME = "_processed_videos.json"

BgmStyleType = Literal["cute", "upbeat", "calm", "emotional", "groovy"]


class ModelCallTimeout(BaseException):
    pass


def _timeout_handler(signum, frame):
    raise ModelCallTimeout(f"{CALL_TIMEOUT_SEC}초 응답 시간 초과")


class CutTimestamp(BaseModel):
    source_video: str = Field(description="원본 영상 파일명 (예: 20261202_105928.mp4)")
    start: str = Field(description="시작 시간 (MM:SS 형식)")
    end: str = Field(description="종료 시간 (MM:SS 형식)")
    subtitle: str = Field(
        description="소소일기 감성의 담백하고 다정한 한 줄 한글 자막 또는 실제 대화 (10~18자 이내, 느낌표 남발 금지)"
    )
    description: str = Field(description="장면 설명 및 편집 포인트")


class ConceptA(BaseModel):
    top_title: str = Field(description="소소일기 감성의 담백한 상단 일기 타이틀 (12~20자 한글)")
    hook_3sec: str = Field(description="상단 소제목 태그 문구 (12자 이내, 예: 오늘의 작은 기록)")
    recommended_title: str = Field(description="유튜브 업로드용 제목")
    bgm_style: BgmStyleType = Field(description="'cute', 'upbeat', 'groovy', 'calm', 'emotional'")
    estimated_duration_sec: int = Field(description="예상 최종 길이(초)")
    cuts: List[CutTimestamp] = Field(description="1.5~4초 단위 빠른 호흡의 하이라이트 컷")


class ConceptB(BaseModel):
    top_title: str = Field(description="소소일기 감성의 잔잔한 상단 일기 타이틀 (12~20자 한글)")
    bgm_mood: str = Field(description="어울리는 BGM 분위기 설명")
    bgm_style: BgmStyleType = Field(description="'calm', 'emotional', 또는 'cute'")
    subtitle_tone: str = Field(description="상단 소제목 태그 키워드 (12자 이내)")
    cuts: List[CutTimestamp] = Field(description="자연스럽게 이어지는 감성 스토리 컷")


class ShortsThemePlan(BaseModel):
    plan_id: str = Field(description="기획안 번호 ('1', '2', '3'...)")
    theme_title: str = Field(description="주제 묶음 제목")
    grouping_reason: str = Field(description="같은 쇼츠로 묶은 이유 (장소·복장·상황 일치 근거)")
    source_videos: List[str] = Field(description="이 기획안에 포함된 원본 영상 파일명 목록")
    video_summary: str = Field(description="해당 주제 클립 요약")
    concept_a_info: ConceptA = Field(description="컨셉 A: 경쾌한 일상 하이라이트형")
    concept_b_vlog: ConceptB = Field(description="컨셉 B: 잔잔한 감성 일기형")


class DailyShortsBundle(BaseModel):
    plans: List[ShortsThemePlan] = Field(description="맥락이 일치하는 클립끼리 묶은 독립 쇼츠 기획안 목록")
    unassigned_videos: List[str] = Field(default_factory=list, description="제외된 파일명 목록")


def get_drive_service():
    creds_info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)


def get_output_folder_id(service, root_folder_id: str) -> str:
    query = (
        f"'{root_folder_id}' in parents and name = 'output' "
        f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = service.files().list(q=query, pageSize=1, fields="files(id)").execute()
    files = res.get("files", [])
    return files[0]["id"] if files else root_folder_id


def list_recent_unprocessed_videos(service, root_folder_id: str, processed_ids: set):
    cutoff_utc = (datetime.now(timezone.utc) - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = (
        f"'{root_folder_id}' in parents and mimeType contains 'video/' "
        f"and not name contains '_FINAL.mp4' "
        f"and createdTime >= '{cutoff_utc}' and trashed = false"
    )
    results = service.files().list(
        q=query, pageSize=50, fields="files(id, name, createdTime)"
    ).execute()
    videos = [v for v in results.get("files", []) if v["id"] not in processed_ids]
    videos.sort(key=lambda x: x["name"])
    return videos


def find_file_by_name(service, folder_id: str, filename: str) -> Optional[dict]:
    safe_name = filename.replace("\\", "\\\\").replace("'", "\\'")
    query = f"'{folder_id}' in parents and name = '{safe_name}' and trashed = false"
    res = service.files().list(q=query, pageSize=1, fields="files(id, name)").execute()
    files = res.get("files", [])
    return files[0] if files else None


def read_json_file(service, file_id: str) -> dict:
    try:
        request = service.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return json.loads(buf.getvalue().decode("utf-8"))
    except Exception:
        return {}


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_text_via_webhook(
    folder_id: str, filename: str, content: str, mime_type: str, existing_file_id: str = ""
) -> Optional[str]:
    webhook_url = os.environ["APPS_SCRIPT_WEBHOOK_URL"].strip()
    webhook_token = os.environ["APPS_SCRIPT_WEBHOOK_TOKEN"].strip()

    payload = json.dumps({
        "token": webhook_token,
        "folderId": folder_id,
        "filename": filename,
        "content": content,
        "mimeType": mime_type,
        "existingFileId": existing_file_id,
    }).encode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    if result.get("status") != "ok":
        raise RuntimeError(f"Apps Script 업로드 실패: {result.get('message')}")
    return result.get("fileId")


def make_analysis_proxy(src_path: str, proxy_path: str) -> str:
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", src_path,
                "-vf", "scale='min(480,iw)':-2,fps=15",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-c:a", "aac", "-b:a", "64k",
                proxy_path,
            ],
            check=True,
            capture_output=True,
        )
        return proxy_path
    except Exception:
        return src_path


def get_candidate_models(client, preferred_model: str = PRIMARY_MODEL) -> List[str]:
    candidates = [preferred_model]
    try:
        normal_flash = []
        for m in client.models.list():
            name = (m.name or "").replace("models/", "")
            actions = getattr(m, "supported_actions", None) or []
            if "generateContent" not in actions:
                continue
            lower = name.lower()
            if not lower.startswith("gemini-") or "flash" not in lower:
                continue
            if any(s in lower for s in ("embedding", "image", "veo", "tts", "preview", "exp", "audio", "live", "3.8-flash")):
                continue
            if name not in candidates:
                normal_flash.append(name)
        normal_flash.sort(reverse=True)
        candidates.extend(normal_flash)
    except Exception:
        pass
    return candidates[:5]


def generate_plan_with_fallback(client, contents: list, models: List[str]):
    last_error = None
    use_alarm = hasattr(signal, "SIGALRM")
    for model_name in models:
        print(f"주제별 분류 분석 시도: {model_name}")
        if use_alarm:
            signal.signal(signal.SIGALRM, _timeout_handler)
            signal.alarm(CALL_TIMEOUT_SEC)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DailyShortsBundle,
                ),
            )
            print(f"분석 성공 모델: {model_name}")
            return response
        except ModelCallTimeout as e:
            last_error = TimeoutError(str(e))
        except Exception as e:
            last_error = e
        finally:
            if use_alarm:
                signal.alarm(0)
    raise last_error or RuntimeError("사용 가능한 Gemini 모델이 없습니다.")


def format_markdown(today_str: str, bundle: DailyShortsBundle) -> str:
    lines = [f"# 🎬 {today_str} 주제별 쇼츠 기획안 모음 (총 {len(bundle.plans)}개 주제)", ""]
    for p in bundle.plans:
        lines += [
            f"## 📌 [기획안 {p.plan_id}] {p.theme_title}",
            f"- **묶음 기준:** {p.grouping_reason}",
            f"- **포함 영상:** {', '.join(f'`{v}`' for v in p.source_videos)}",
            f"- **내용 요약:** {p.video_summary}",
            "",
            f"### 💡 컨셉 A: 경쾌한 일상 하이라이트 ({p.concept_a_info.estimated_duration_sec}초)",
            f"- **상단 일기 제목:** {p.concept_a_info.top_title}",
            f"- **유튜브 추천 제목:** {p.concept_a_info.recommended_title}",
            f"- **BGM 스타일:** `{p.concept_a_info.bgm_style}`",
            "- **컷 구성:**",
        ]
        for idx, c in enumerate(p.concept_a_info.cuts, 1):
            lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start}~{c.end}`) [{c.subtitle}] — {c.description}")

        lines += [
            "",
            "### 🌿 컨셉 B: 잔잔한 감성 일기형",
            f"- **상단 일기 제목:** {p.concept_b_vlog.top_title}",
            f"- **BGM 스타일:** `{p.concept_b_vlog.bgm_style}` ({p.concept_b_vlog.bgm_mood})",
            "- **컷 구성:**",
        ]
        for idx, c in enumerate(p.concept_b_vlog.cuts, 1):
            lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start}~{c.end}`) [{c.subtitle}] — {c.description}")
        lines += ["", "---", ""]
    return "\n".join(lines)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    root_folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()
    drive = get_drive_service()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())

    output_folder_id = get_output_folder_id(drive, root_folder_id)
    ledger_file = find_file_by_name(drive, output_folder_id, LEDGER_FILENAME)
    ledger_data = read_json_file(drive, ledger_file["id"]) if ledger_file else {}
    processed_ids = set(ledger_data.get("processed_video_ids", []))

    videos = list_recent_unprocessed_videos(drive, root_folder_id, processed_ids)
    if not videos:
        print("새로 분석할 미처리 영상이 없습니다.")
        return

    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y%m%d")
    candidate_models = get_candidate_models(client, PRIMARY_MODEL)

    prompt = (
        "너는 감성 일상·육아 유튜브 채널 '소소일기' 스타일의 전문 편집 PD다. 첨부된 영상 클립의 화면과 오디오를 모두 듣고 아래 규칙에 따라 기획안을 작성해라.\n\n"
        "[규칙 1: 관련 영상끼리 주제별 분리 (서로 다른 날/장소/복장 혼합 절대 금지)]\n"
        "- 촬영 장소(실내 vs 야외), 등장인물 복장(반팔 vs 긴팔 등), 활동 맥락이 일치하는 영상끼리만 묶어 독립 기획안(plan_id: '1', '2'...)으로 분리해라.\n\n"
        "[규칙 2: 쇼츠다운 빠른 편집 호흡]\n"
        "- 한 컷을 1.5~4초 단위로 촘촘하게 끊고, 피사체가 기둥·사람에 가려지거나 목적 없이 걷기만 하는 지루한 구간은 제외해라.\n"
        "- 첫 컷(0~3초)은 가장 역동적이거나 시선을 끄는 장면으로 배치해라.\n\n"
        "[규칙 3: 소소일기 스타일 자막 & 제목]\n"
        "- 자극적인 예능 자막(느낌표 남발, '대박', '1인자 등장' 등)을 피하고, 담백하고 다정한 일기체·구어체로 작성해라.\n"
        "- subtitle: 실제 한국어 대사가 들리면 자연스럽게 옮겨 적고, 대사가 없으면 장면을 따뜻하게 기록하는 한 줄 자막(10~18자)을 적어라.\n"
        "- source_video는 실제 파일명만 사용하고, 시간은 'MM:SS' 형식으로 작성해라."
    )

    local_paths, all_uploaded, ready_items = [], [], []
    try:
        for v in videos:
            raw_path = f"/tmp/raw_{v['id']}_{v['name']}"
            proxy_path = f"/tmp/proxy_{v['id']}.mp4"
            download_file(drive, v["id"], raw_path)
            local_paths.extend([raw_path, proxy_path])

            upload_target = make_analysis_proxy(raw_path, proxy_path)
            print(f"경량 프록시 업로드 중: {v['name']}")
            uploaded = client.files.upload(file=upload_target)
            all_uploaded.append(uploaded)

            while uploaded.state.name == "PROCESSING":
                time.sleep(3)
                uploaded = client.files.get(name=uploaded.name)
            if uploaded.state.name != "FAILED":
                ready_items.append((v["name"], uploaded))

        if not ready_items:
            return

        contents = ["아래 영상 클립들의 파일명과 장면을 정확히 매칭하여 주제별 쇼츠 기획안을 작성해라."]
        for name, uploaded in ready_items:
            contents.extend([f"### 원본 영상 파일명: {name}", uploaded])
        contents.append(prompt)

        response = generate_plan_with_fallback(client, contents, candidate_models)
        bundle = DailyShortsBundle.model_validate_json(response.text)
        for idx, p in enumerate(bundle.plans, 1):
            p.plan_id = str(idx)

        file_prefix = f"{today_str}_{now_kst.strftime('%H%M')}_daily_shorts"
        upload_text_via_webhook(
            root_folder_id, f"{file_prefix}_plan.json", bundle.model_dump_json(indent=2), "application/json"
        )
        upload_text_via_webhook(
            root_folder_id, f"{file_prefix}_report.md", format_markdown(today_str, bundle), "text/markdown"
        )

        processed_ids.update(v["id"] for v in videos)
        updated_ledger = json.dumps({"processed_video_ids": list(processed_ids)[-500:]}, indent=2)
        upload_text_via_webhook(
            root_folder_id, LEDGER_FILENAME, updated_ledger, "application/json",
            existing_file_id=ledger_file["id"] if ledger_file else ""
        )
        print(f"output 폴더에 기획안 저장 완료 ({len(bundle.plans)}개 주제)")
    finally:
        for u in all_uploaded:
            try:
                client.files.delete(name=u.name)
            except Exception:
                pass
        for p in local_paths:
            if os.path.exists(p):
                os.remove(p)


if __name__ == "__main__":
    main()
