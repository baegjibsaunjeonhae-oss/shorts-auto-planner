import io
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))
PRIMARY_MODEL = "gemini-3.6-flash"
CALL_TIMEOUT_SEC = 180


class ModelCallTimeout(BaseException):
    pass


def _timeout_handler(signum, frame):
    raise ModelCallTimeout(f"{CALL_TIMEOUT_SEC}초 응답 시간 초과")


# --- 1. 통합 기획안 출력 JSON 구조 정의 ---
class CutTimestamp(BaseModel):
    source_video: str = Field(
        description="해당 장면이 포함된 원본 영상 파일명 (예: 20261201_105928.mp4)"
    )
    start: str = Field(description="시작 시간 (예: 00:02)")
    end: str = Field(description="종료 시간 (예: 00:05)")
    description: str = Field(description="장면 설명 및 편집 포인트")


class ConceptA(BaseModel):
    hook_3sec: str = Field(description="초반 3초 후킹 멘트 또는 화면 지시")
    recommended_title: str = Field(description="유튜브 쇼츠 추천 제목")
    estimated_duration_sec: int = Field(description="예상 최종 길이(초)")
    cuts: List[CutTimestamp] = Field(
        description="여러 클립에서 선별해 편집 순서대로 나열한 핵심 컷 타임스탬프 목록"
    )


class ConceptB(BaseModel):
    bgm_mood: str = Field(description="어울리는 BGM 분위기 및 스타일")
    subtitle_tone: str = Field(description="자막 톤앤매너 및 예시 문구")
    cuts: List[CutTimestamp] = Field(
        description="여러 클립에서 선별해 스토리 흐름대로 나열한 감성 컷 타임스탬프 목록"
    )


class DailyShortsPlan(BaseModel):
    source_videos: List[str] = Field(
        default_factory=list, description="분석에 포함된 원본 영상 파일명 목록"
    )
    video_summary: str = Field(description="오늘 촬영한 전체 영상의 흐름과 핵심 내용 종합 요약")
    concept_a_info: ConceptA = Field(description="컨셉 A: 정보/핵심 요약형 통합 쇼츠")
    concept_b_vlog: ConceptB = Field(description="컨셉 B: 감성/브이로그형 통합 쇼츠")


# --- 2. 구글 드라이브 읽기(서비스 계정) & 쓰기(Apps Script 웹훅) ---
def get_drive_service():
    creds_info = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)


def list_today_videos(service, folder_id: str):
    now_kst = datetime.now(KST)
    start_of_today_utc = (
        now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    query = (
        f"'{folder_id}' in parents and mimeType contains 'video/' "
        f"and createdTime >= '{start_of_today_utc}' and trashed = false"
    )
    results = service.files().list(
        q=query, fields="files(id, name, createdTime)"
    ).execute()
    videos = results.get("files", [])
    videos.sort(key=lambda x: x["name"])
    return videos


def get_today_plan_files(service, folder_id: str, today_str: str):
    query = (
        f"'{folder_id}' in parents and name contains '{today_str}' "
        f"and name contains '_daily_shorts_plan.json' and trashed = false"
    )
    results = service.files().list(
        q=query,
        orderBy="createdTime desc",
        fields="files(id, name, createdTime)",
    ).execute()
    return results.get("files", [])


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


def upload_text_file(
    folder_id: str, filename: str, content: str, mime_type: str
) -> Optional[str]:
    webhook_url = os.environ["APPS_SCRIPT_WEBHOOK_URL"].strip()
    webhook_token = os.environ["APPS_SCRIPT_WEBHOOK_TOKEN"].strip()

    payload = json.dumps({
        "token": webhook_token,
        "folderId": folder_id,
        "filename": filename,
        "content": content,
        "mimeType": mime_type,
    }).encode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw_body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"Apps Script HTTP 오류({e.code}): {err_body[:300]}") from e

    try:
        result = json.loads(raw_body)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "Apps Script가 JSON이 아닌 페이지를 반환했습니다. "
            "웹 앱 배포 시 '액세스 권한'이 '모든 사용자'로 되어 있는지 확인하세요."
        ) from e

    if result.get("status") != "ok":
        raise RuntimeError(f"Apps Script 업로드 실패: {result.get('message')}")

    return result.get("fileId")


# --- 3. 텔레그램 알림 전송 (긴 메시지 자동 분할) ---
def split_message(text: str, max_len: int = 3800) -> List[str]:
    if len(text) <= max_len:
        return [text]
    chunks = []
    current = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > max_len and current:
            chunks.append("".join(current).rstrip())
            current = []
            current_len = 0
        while len(line) > max_len:
            chunks.append(line[:max_len])
            line = line[max_len:]
        current.append(line)
        current_len += len(line)
    if current:
        chunks.append("".join(current).rstrip())
    return chunks


def send_telegram_message(text: str):
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        print("텔레그램 Secret이 없어 알림 발송을 건너뜁니다.")
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = split_message(text)

    for idx, chunk in enumerate(chunks, 1):
        body = f"[{idx}/{len(chunks)}]\n{chunk}" if len(chunks) > 1 else chunk
        payload = json.dumps({
            "chat_id": chat_id,
            "text": body,
            "disable_web_page_preview": True,
        }).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"텔레그램 전송 HTTP 오류({e.code}): {err_body[:300]}") from e

        if not result.get("ok"):
            raise RuntimeError(f"텔레그램 전송 실패: {result}")

    print(f"텔레그램 알림 전송 완료 ({len(chunks)}건)")


# --- 4. 안정적인 모델 우선 정렬 및 타임아웃·오류 폴백 ---
def get_candidate_models(client, preferred_model: str = PRIMARY_MODEL) -> List[str]:
    candidates = [preferred_model]
    try:
        normal_flash = []
        demoted = []
        for m in client.models.list():
            name = (m.name or "").replace("models/", "")
            actions = getattr(m, "supported_actions", None) or []
            if "generateContent" not in actions:
                continue
            lower = name.lower()
            if not lower.startswith("gemini-"):
                continue
            if any(
                skip in lower
                for skip in (
                    "embedding", "imagen", "image", "veo", "tts", "preview", "exp",
                    "audio", "live", "computer", "robotics", "deep-research"
                )
            ):
                continue
            if name in candidates:
                continue
            if "3.8-flash" in lower:
                demoted.append(name)
            elif "flash" in lower:
                normal_flash.append(name)

        normal_flash.sort(reverse=True)
        candidates.extend(normal_flash + demoted)
    except Exception as e:
        print(f"대체 모델 조회 실패(기본 모델만 사용): {e}")

    return candidates[:5]


def generate_plan_with_fallback(client, contents: list, models: List[str]):
    last_error = None
    use_alarm = hasattr(signal, "SIGALRM")

    for model_name in models:
        print(f"통합 모델 분석 시도: {model_name}")
        if use_alarm:
            signal.signal(signal.SIGALRM, _timeout_handler)
            signal.alarm(CALL_TIMEOUT_SEC)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DailyShortsPlan,
                ),
            )
            print(f"통합 분석 성공 모델: {model_name}")
            return response
        except ModelCallTimeout as e:
            last_error = TimeoutError(str(e))
            print(f"{model_name} 응답 지연({CALL_TIMEOUT_SEC}초 초과) → 다음 모델로 즉시 전환합니다.")
        except Exception as e:
            last_error = e
            print(f"{model_name} 호출 오류({type(e).__name__}: {e}) → 다음 모델로 전환합니다.")
        finally:
            if use_alarm:
                signal.alarm(0)

    raise last_error or RuntimeError("사용 가능한 Gemini 모델이 없습니다.")


# --- 5. 리포트 포맷 변환 (드라이브용 Markdown / 텔레그램용 텍스트) ---
def format_markdown(today_str: str, video_names: List[str], plan: DailyShortsPlan) -> str:
    lines = [
        f"# 🎬 {today_str} 오늘의 통합 쇼츠 기획안",
        "",
        f"## 📂 분석에 포함된 영상 ({len(video_names)}개)",
    ]
    for idx, name in enumerate(video_names, 1):
        lines.append(f"{idx}. `{name}`")

    lines += [
        "",
        "## 📌 오늘의 영상 종합 요약",
        plan.video_summary,
        "",
        "---",
        "## 💡 컨셉 A: 정보 / 핵심 요약형",
        f"- **3초 후킹:** {plan.concept_a_info.hook_3sec}",
        f"- **추천 제목:** {plan.concept_a_info.recommended_title}",
        f"- **예상 길이:** {plan.concept_a_info.estimated_duration_sec}초",
        "- **주요 컷 편집 순서:**",
    ]
    for idx, c in enumerate(plan.concept_a_info.cuts, 1):
        lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start} ~ {c.end}`): {c.description}")

    lines += [
        "",
        "---",
        "## 🌿 컨셉 B: 감성 / 브이로그형",
        f"- **추천 BGM:** {plan.concept_b_vlog.bgm_mood}",
        f"- **자막 톤:** {plan.concept_b_vlog.subtitle_tone}",
        "- **주요 컷 편집 순서:**",
    ]
    for idx, c in enumerate(plan.concept_b_vlog.cuts, 1):
        lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start} ~ {c.end}`): {c.description}")

    return "\n".join(lines)


def format_telegram_text(
    today_str: str,
    video_names: List[str],
    plan: DailyShortsPlan,
    report_file_id: Optional[str] = None,
) -> str:
    lines = [
        f"🎬 [{today_str}] 오늘의 통합 쇼츠 기획안",
        f"📂 포함 영상 ({len(video_names)}개): {', '.join(video_names)}",
        "",
        "📌 영상 종합 요약",
        plan.video_summary,
        "",
        "━━━━━━━━━━━━━━",
        "💡 컨셉 A: 정보 / 핵심 요약형",
        f"• 3초 후킹: {plan.concept_a_info.hook_3sec}",
        f"• 추천 제목: {plan.concept_a_info.recommended_title}",
        f"• 예상 길이: {plan.concept_a_info.estimated_duration_sec}초",
        "• 편집 순서:",
    ]
    for idx, c in enumerate(plan.concept_a_info.cuts, 1):
        lines.append(f"  {idx}. {c.source_video} ({c.start}~{c.end}) - {c.description}")

    lines += [
        "",
        "━━━━━━━━━━━━━━",
        "🌿 컨셉 B: 감성 / 브이로그형",
        f"• 추천 BGM: {plan.concept_b_vlog.bgm_mood}",
        f"• 자막 톤: {plan.concept_b_vlog.subtitle_tone}",
        "• 편집 순서:",
    ]
    for idx, c in enumerate(plan.concept_b_vlog.cuts, 1):
        lines.append(f"  {idx}. {c.source_video} ({c.start}~{c.end}) - {c.description}")

    if report_file_id:
        lines += [
            "",
            f"🔗 드라이브 원본 리포트: https://drive.google.com/file/d/{report_file_id}/view",
        ]

    return "\n".join(lines)


# --- 6. 메인 실행 ---
def main():
    sys.stdout.reconfigure(line_buffering=True)

    folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()
    drive = get_drive_service()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())

    videos = list_today_videos(drive, folder_id)
    if not videos:
        print("오늘(한국 시간 기준) 새로 올라온 영상이 없습니다.")
        return

    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y%m%d")
    current_video_names = [v["name"] for v in videos]

    existing_plans = get_today_plan_files(drive, folder_id, today_str)
    if existing_plans:
        latest_plan = read_json_file(drive, existing_plans[0]["id"])
        prev_videos = set(latest_plan.get("source_videos", []))
        if set(current_video_names).issubset(prev_videos):
            print(
                f"오늘 영상 {len(current_video_names)}개는 이미 통합 기획안"
                f"({existing_plans[0]['name']})에 반영되어 있어 건너뜁니다."
            )
            return

    candidate_models = get_candidate_models(client, PRIMARY_MODEL)
    print(f"사용 예정 모델 순서: {candidate_models}")
    print(f"통합 분석 대상 영상 ({len(videos)}개): {current_video_names}")

    prompt = (
        "너는 유튜브 쇼츠 전문 PD다. 위에 첨부된 여러 개의 영상 클립은 오늘 하루 동안 촬영된 원본들이다. "
        "모든 영상의 화면 변화, 표정, 행동, 오디오와 대사를 종합적으로 이해한 뒤, "
        "클립들 중 하이라이트 장면만 유기적으로 이어 붙여 완성하는 '1개의 통합 쇼츠' 편집 기획안을 "
        "두 가지 컨셉(정보/핵심 요약형, 감성/브이로그형)으로 작성해라. "
        "각 컷 타임스탬프에는 반드시 정확한 원본 영상 파일명(source_video)과 해당 영상 내의 시간(start, end)을 표기하고, "
        "모든 내용은 한국어로 작성해라."
    )

    local_paths = []
    all_uploaded_files = []
    ready_items = []

    try:
        for v in videos:
            print(f"다운로드 및 업로드 중: {v['name']}")
            local_path = f"/tmp/{v['id']}_{v['name']}"
            download_file(drive, v["id"], local_path)
            local_paths.append(local_path)

            uploaded = client.files.upload(file=local_path)
            all_uploaded_files.append(uploaded)

            while uploaded.state.name == "PROCESSING":
                time.sleep(5)
                uploaded = client.files.get(name=uploaded.name)

            if uploaded.state.name == "FAILED":
                print(f"Gemini 파일 처리 실패(제외됨): {v['name']}")
                continue

            ready_items.append((v["name"], uploaded))

        if not ready_items:
            print("분석 가능한 영상이 없어 종료합니다.")
            return

        contents = [
            "아래는 오늘 업로드된 원본 영상 클립 목록이다. 각 파일명과 영상을 정확히 매칭하여 통합 기획안을 작성해라."
        ]
        for name, uploaded in ready_items:
            contents.append(f"### 원본 영상 파일명: {name}")
            contents.append(uploaded)
        contents.append(prompt)

        response = generate_plan_with_fallback(client, contents, candidate_models)
        plan = DailyShortsPlan.model_validate_json(response.text)

        analyzed_names = [name for name, _ in ready_items]
        plan.source_videos = analyzed_names

        file_prefix = (
            f"{today_str}_{now_kst.strftime('%H%M')}_daily_shorts"
            if existing_plans
            else f"{today_str}_daily_shorts"
        )

        upload_text_file(
            folder_id,
            f"{file_prefix}_plan.json",
            plan.model_dump_json(indent=2),
            "application/json",
        )
        report_file_id = upload_text_file(
            folder_id,
            f"{file_prefix}_report.md",
            format_markdown(today_str, analyzed_names, plan),
            "text/markdown",
        )
        print(f"통합 기획안 드라이브 저장 완료: {file_prefix}_report.md ({len(analyzed_names)}개 영상 통합)")

        telegram_text = format_telegram_text(
            today_str, analyzed_names, plan, report_file_id
        )
        send_telegram_message(telegram_text)
    finally:
        for uploaded in all_uploaded_files:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass
        for path in local_paths:
            if os.path.exists(path):
                os.remove(path)


if __name__ == "__main__":
    main()
