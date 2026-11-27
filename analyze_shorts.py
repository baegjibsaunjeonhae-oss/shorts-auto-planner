import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import List

from google import genai
from google.genai import errors, types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))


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


# --- 2. 구글 드라이브 연결 ---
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


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_text_file(service, folder_id: str, filename: str, content: str, mime_type: str):
    with open(filename, "w", encoding="utf-8") as f:
        f.write(content)
    media = MediaFileUpload(filename, mimetype=mime_type, resumable=True)
    metadata = {"name": filename, "parents": [folder_id]}
    service.files().create(body=metadata, media_body=media, fields="id").execute()
    os.remove(filename)


# --- 3. Gemini 분석 (서버 과부하 시 자동 재시도) ---
def generate_plan_with_retry(client, uploaded, prompt: str, max_retries: int = 4):
    for attempt in range(1, max_retries + 1):
        try:
            return client.models.generate_content(
                model="gemini-3.8-flash",
                contents=[uploaded, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ShortsPlan,
                ),
            )
        except (errors.ServerError, errors.APIError) as e:
            code = getattr(e, "code", None)
            is_retryable = isinstance(e, errors.ServerError) or code in (429, 500, 503, 504)
            if is_retryable and attempt < max_retries:
                wait_sec = 30 * attempt
                print(f"서버 일시 과부하({code}). {wait_sec}초 후 재시도합니다 ({attempt}/{max_retries})...")
                time.sleep(wait_sec)
            else:
                raise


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
    folder_id = os.environ["GDRIVE_FOLDER_ID"]
    drive = get_drive_service()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    videos = list_today_videos(drive, folder_id)
    if not videos:
        print("오늘(한국 시간 기준) 새로 올라온 영상이 없습니다.")
        return

    prompt = (
        "너는 유튜브 쇼츠 전문 PD다. 업로드된 영상의 화면 변화, 표정, 행동, 오디오와 대사를 "
        "종합적으로 분석해 두 가지 버전(정보/핵심 요약형, 감성/브이로그형)의 쇼츠 편집 기획안을 작성해라. "
        "모든 타임스탬프는 실제 영상 길이에 맞춰 정확하게 표기하고, 한국어로 작성해라."
    )

    today_str = datetime.now(KST).strftime("%Y%m%d")

    for v in videos:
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

            # 분석 및 JSON 생성
            response = generate_plan_with_retry(client, uploaded, prompt)

            plan = ShortsPlan.model_validate_json(response.text)
            base_name = os.path.splitext(v["name"])[0]

            # 드라이브에 JSON과 Markdown 리포트 저장
            upload_text_file(
                drive, folder_id, f"{today_str}_{base_name}_plan.json",
                plan.model_dump_json(indent=2), "application/json"
            )
            upload_text_file(
                drive, folder_id, f"{today_str}_{base_name}_report.md",
                format_markdown(v["name"], plan), "text/markdown"
            )
            print(f"완료: {v['name']}")
        finally:
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    pass
            if os.path.exists(local_path):
                os.remove(local_path)


if __name__ == "__main__":
    main()import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import List

from google import genai
from google.genai import errors, types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))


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


# --- 2. 구글 드라이브 연결 ---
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


def download_file(service, file_id: str, dest_path: str):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_text_file(service, folder_id: str, filename: str, content: str, mime_type: str):
    with open(filename, "w", encoding="utf-8") as f:
        f.write(content)
    media = MediaFileUpload(filename, mimetype=mime_type, resumable=True)
    metadata = {"name": filename, "parents": [folder_id]}
    service.files().create(body=metadata, media_body=media, fields="id").execute()
    os.remove(filename)


# --- 3. Gemini 분석 (서버 과부하 시 자동 재시도) ---
def generate_plan_with_retry(client, uploaded, prompt: str, max_retries: int = 4):
    for attempt in range(1, max_retries + 1):
        try:
            return client.models.generate_content(
                model="gemini-3.8-flash",
                contents=[uploaded, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ShortsPlan,
                ),
            )
        except (errors.ServerError, errors.APIError) as e:
            code = getattr(e, "code", None)
            is_retryable = isinstance(e, errors.ServerError) or code in (429, 500, 503, 504)
            if is_retryable and attempt < max_retries:
                wait_sec = 30 * attempt
                print(f"서버 일시 과부하({code}). {wait_sec}초 후 재시도합니다 ({attempt}/{max_retries})...")
                time.sleep(wait_sec)
            else:
                raise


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
    folder_id = os.environ["GDRIVE_FOLDER_ID"]
    drive = get_drive_service()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    videos = list_today_videos(drive, folder_id)
    if not videos:
        print("오늘(한국 시간 기준) 새로 올라온 영상이 없습니다.")
        return

    prompt = (
        "너는 유튜브 쇼츠 전문 PD다. 업로드된 영상의 화면 변화, 표정, 행동, 오디오와 대사를 "
        "종합적으로 분석해 두 가지 버전(정보/핵심 요약형, 감성/브이로그형)의 쇼츠 편집 기획안을 작성해라. "
        "모든 타임스탬프는 실제 영상 길이에 맞춰 정확하게 표기하고, 한국어로 작성해라."
    )

    today_str = datetime.now(KST).strftime("%Y%m%d")

    for v in videos:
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

            # 분석 및 JSON 생성
            response = generate_plan_with_retry(client, uploaded, prompt)

            plan = ShortsPlan.model_validate_json(response.text)
            base_name = os.path.splitext(v["name"])[0]

            # 드라이브에 JSON과 Markdown 리포트 저장
            upload_text_file(
                drive, folder_id, f"{today_str}_{base_name}_plan.json",
                plan.model_dump_json(indent=2), "application/json"
            )
            upload_text_file(
                drive, folder_id, f"{today_str}_{base_name}_report.md",
                format_markdown(v["name"], plan), "text/markdown"
            )
            print(f"완료: {v['name']}")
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
