import io
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import List

from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))
PRIMARY_MODEL = "gemini-3.7-flash"
CALL_TIMEOUT_SEC = 90


class ModelCallTimeout(BaseException):
    pass


def _timeout_handler(signum, frame):
    raise ModelCallTimeout(f"{CALL_TIMEOUT_SEC}초 응답 시간 초과")


# --- 1. 출력 JSON 구조 정의 ---
class CutTimestamp(BaseModel):
    start: str = Field(description="시작 시간 (예: 00:02)")
    end: str = Field(description="종료 시간 (예: 00:05)")
    description: str = Field(description="장면 설명 및 편집 포인트")


class ConceptA(BaseModel):
    hook_3sec: str = Field(description="초반 3초 후킹 멘트 또는 화면 지시")
    recommended_title: str = Field(description="유튜브 쇼츠 추천 제목")
    estimated_duration_sec: int = Field(description="예상 최종 길이(초)")
    cuts: List[CutTimestamp] = Field(description="핵심 컷 타임스탬프 목록")


class ConceptB(BaseModel):
    bgm_mood: str = Field(description="어울리는 BGM 분위기 및 스타일")
    subtitle_tone: str = Field(description="자막 톤앤매너 및 예시 문구")
    cuts: List[CutTimestamp] = Field(description="감성 컷 타임스탬프 목록")


class ShortsPlan(BaseModel):
    video_summary: str = Field(description="원본 영상의 전반적인 내용 3줄 요약")
    concept_a_info: ConceptA = Field(description="컨셉 A: 정보/핵심 요약형")
    concept_b_vlog: ConceptB = Field(description="컨셉 B: 감성/브이로그형")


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
    return results.get("files", [])


def list_existing_filenames(service, folder_id: str) -> set:
    query = f"'{folder_id}' in parents and trashed = false"
    results = service.files().list(
        q=query, fields="files(name)", pageSize=1000
    ).execute()
    return {f["name"] for f in results.get("files", [])}


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_text_file(folder_id: str, filename: str, content: str, mime_type: str):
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


# --- 3. 안정적인 모델 우선 정렬 및 90초 타임아웃·네트워크 오류 폴백 ---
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
                    "embedding", "imagen", "veo", "tts", "preview", "exp",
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


def generate_plan_with_fallback(client, uploaded, prompt: str, models: List[str]):
    last_error = None
    use_alarm = hasattr(signal, "SIGALRM")

    for model_name in models:
        print(f"모델 분석 시도: {model_name}")
        if use_alarm:
            signal.signal(signal.SIGALRM, _timeout_handler)
            signal.alarm(CALL_TIMEOUT_SEC)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[uploaded, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ShortsPlan,
                ),
            )
            print(f"분석 성공 모델: {model_name}")
            return response, model_name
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


# --- 4. 마크다운 리포트 변환 ---
def format_markdown(video_name: str, plan: ShortsPlan) -> str:
    lines = [
        f"# 🎬 쇼츠 기획안: {video_name}",
        "",
        "## 📌 영상 요약",
        plan.video_summary,
        "",
        "---",
        "## 💡 컨셉 A: 정보 / 핵심 요약형",
        f"- **3초 후킹:** {plan.concept_a_info.hook_3sec}",
        f"- **추천 제목:** {plan.concept_a_info.recommended_title}",
        f"- **예상 길이:** {plan.concept_a_info.estimated_duration_sec}초",
        "- **주요 컷 타임스탬프:**",
    ]
    for c in plan.concept_a_info.cuts:
        lines.append(f"  - `{c.start} ~ {c.end}`: {c.description}")

    lines += [
        "",
        "---",
        "## 🌿 컨셉 B: 감성 / 브이로그형",
        f"- **추천 BGM:** {plan.concept_b_vlog.bgm_mood}",
        f"- **자막 톤:** {plan.concept_b_vlog.subtitle_tone}",
        "- **주요 컷 타임스탬프:**",
    ]
    for c in plan.concept_b_vlog.cuts:
        lines.append(f"  - `{c.start} ~ {c.end}`: {c.description}")

    return "\n".join(lines)


# --- 5. 메인 실행 ---
def main():
    sys.stdout.reconfigure(line_buffering=True)

    folder_id = os.environ["GDRIVE_FOLDER_ID"].strip()
    drive = get_drive_service()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())

    videos = list_today_videos(drive, folder_id)
    if not videos:
        print("오늘(한국 시간 기준) 새로 올라온 영상이 없습니다.")
        return

    existing_files = list_existing_filenames(drive, folder_id)
    candidate_models = get_candidate_models(client, PRIMARY_MODEL)
    print(f"사용 예정 모델 순서: {candidate_models}")

    prompt = (
        "너는 유튜브 쇼츠 전문 PD다. 업로드된 영상의 화면 변화, 표정, 행동, 오디오와 대사를 "
        "종합적으로 분석해 두 가지 버전(정보/핵심 요약형, 감성/브이로그형)의 쇼츠 편집 기획안을 작성해라. "
        "모든 타임스탬프는 실제 영상 길이에 맞춰 정확하게 표기하고, 한국어로 작성해라."
    )

    today_str = datetime.now(KST).strftime("%Y%m%d")

    for v in videos:
        base_name = os.path.splitext(v["name"])[0]
        plan_filename = f"{today_str}_{base_name}_plan.json"
        if plan_filename in existing_files:
            print(f"이미 분석 완료된 영상이라 건너뜁니다: {v['name']}")
            continue

        print(f"분석 시작: {v['name']}")
        local_path = f"/tmp/{v['name']}"
        uploaded = None

        try:
            download_file(drive, v["id"], local_path)

            # Gemini File API 업로드 및 처리 대기
            uploaded = client.files.upload(file=local_path)
            while uploaded.state.name == "PROCESSING":
                time.sleep(5)
                uploaded = client.files.get(name=uploaded.name)

            if uploaded.state.name == "FAILED":
                print(f"Gemini 파일 처리 실패: {v['name']}")
                continue

            # 분석 및 JSON 생성 (90초 초과·네트워크 끊김·API 오류 시 다음 모델로 즉시 전환)
            response, used_model = generate_plan_with_fallback(
                client, uploaded, prompt, candidate_models
            )
            if used_model in candidate_models:
                candidate_models.remove(used_model)
                candidate_models.insert(0, used_model)

            plan = ShortsPlan.model_validate_json(response.text)

            # Apps Script 웹훅을 통해 본인 드라이브 용량으로 저장
            upload_text_file(
                folder_id, plan_filename,
                plan.model_dump_json(indent=2), "application/json"
            )
            upload_text_file(
                folder_id, f"{today_str}_{base_name}_report.md",
                format_markdown(v["name"], plan), "text/markdown"
            )
            print(f"드라이브 저장 완료: {v['name']}")
        finally:
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    pass
            if os.path.exists(local_path):
                os.remove(local_path)


if __name__ == "__main__":
    main()
