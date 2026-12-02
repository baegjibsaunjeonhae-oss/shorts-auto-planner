import io
import json
import os
import re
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
StickerColorType = Literal["blue", "red", "orange", "green"]


class ModelCallTimeout(BaseException):
    pass


def _timeout_handler(signum, frame):
    raise ModelCallTimeout(f"{CALL_TIMEOUT_SEC}초 응답 시간 초과")


class CutTimestamp(BaseModel):
    source_video: str = Field(description="원본 영상 파일명 (예: 20261202_105928.mp4)")
    start: str = Field(description="시작 시간 (MM:SS 형식)")
    end: str = Field(description="종료 시간 (MM:SS 형식)")
    speaker: str = Field(
        default="",
        description="대화 컷일 때 화자 이름 ('재윤', '아빠', '엄마'). 해설/상황 묘사 컷이면 빈 문자열 ''"
    )
    subtitle: str = Field(
        description="하단 메인 자막 1줄 (실제 대사 또는 임팩트 있는 짧은 문구, 8~18자)"
    )
    sub_caption: str = Field(
        default="",
        description="메인 자막 바로 아래 괄호 안에 들어갈 재치 있는 해설·반응·엔딩 댓글 유도 문구 (예: '온몸으로 태풍 바람 설명 중 ★', '댓글로 응원 남겨 주세요 ♥'). 불필요하면 빈 문자열 ''"
    )
    highlight: bool = Field(
        default=False,
        description="오프닝, 클라이맥스, 감탄사, 엔딩 컷이면 true (노란 글씨 + 양옆 별 강조)"
    )
    sticker: str = Field(
        default="",
        description="좌/우 상단에 띄울 짧은 상황 캡슐 스티커 (2~8자, 예: '바람 연기 ★', '운행 통제! ㅋㅋ', '열정 100% ★'). 장면 전환 시 배치하고 불필요하면 빈 문자열 ''"
    )
    sticker_color: StickerColorType = Field(
        default="blue",
        description="스티커 배경색: 'blue', 'red', 'orange', 'green'"
    )
    description: str = Field(description="장면 설명 및 편집 포인트")


class ConceptA(BaseModel):
    top_title: str = Field(description="상단 고정 메인 제목 (10~18자 한글, 예: '6살에 시제 가서 장학금 타 옴!')")
    hook_3sec: str = Field(description="오프닝 3초 후킹 스티커/요약 문구 (10자 이내)")
    recommended_title: str = Field(description="유튜브 업로드용 짧은 제목")
    bgm_style: BgmStyleType = Field(description="'cute', 'upbeat', 'groovy', 'calm', 'emotional'")
    estimated_duration_sec: int = Field(description="예상 최종 길이(초)")
    cuts: List[CutTimestamp] = Field(description="1.5~4초 단위 리듬감 있는 쇼츠 컷 목록")


class ConceptB(BaseModel):
    top_title: str = Field(description="상단 고정 감성 일기 제목 (10~18자 한글)")
    bgm_mood: str = Field(description="어울리는 BGM 분위기 설명")
    bgm_style: BgmStyleType = Field(description="'calm', 'emotional', 또는 'cute'")
    subtitle_tone: str = Field(description="짧은 테마 키워드 (10자 이내)")
    cuts: List[CutTimestamp] = Field(description="자연스럽게 이어지는 일상 스토리 컷 목록")


class ShortsThemePlan(BaseModel):
    plan_id: str = Field(description="기획안 번호 ('1', '2', '3'...)")
    theme_title: str = Field(description="주제 묶음 제목")
    category_tag: str = Field(
        default="오늘의 일상",
        description="최근 촬영 영상이면 '오늘의 일상', 이전 연도 등 과거 추억 영상이면 '추억일기 · 과거'"
    )
    grouping_reason: str = Field(description="같은 쇼츠로 묶은 이유 (장소·복장·상황 일치 근거)")
    source_videos: List[str] = Field(description="이 기획안에 포함된 원본 영상 파일명 목록")
    video_summary: str = Field(description="해당 주제 클립 요약")
    concept_a_info: ConceptA = Field(description="컨셉 A: 발랄한 소소일기 하이라이트형")
    concept_b_vlog: ConceptB = Field(description="컨셉 B: 따뜻한 소소일기 브이로그형")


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


def infer_category_tag(source_videos: List[str], now_kst: datetime) -> str:
    for name in source_videos:
        m = re.search(r"(20\d{2})(\d{2})(\d{2})", name)
        if m:
            try:
                vid_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=KST)
                if (now_kst - vid_dt).days > 60:
                    return "추억일기 · 과거"
            except ValueError:
                pass
    return "오늘의 일상"


def format_markdown(today_str: str, bundle: DailyShortsBundle) -> str:
    lines = [f"# 🎬 {today_str} 소소일기 쇼츠 기획안 모음 (총 {len(bundle.plans)}개 주제)", ""]
    for p in bundle.plans:
        lines += [
            f"## 📌 [기획안 {p.plan_id}] {p.theme_title} (`{p.category_tag}`)",
            f"- **묶음 기준:** {p.grouping_reason}",
            f"- **포함 영상:** {', '.join(f'`{v}`' for v in p.source_videos)}",
            f"- **내용 요약:** {p.video_summary}",
            "",
            f"### 💡 컨셉 A: 소소일기 하이라이트형 ({p.concept_a_info.estimated_duration_sec}초)",
            f"- **상단 고정 제목:** ✦ {p.concept_a_info.top_title} ✦",
            f"- **유튜브 추천 제목:** {p.concept_a_info.recommended_title}",
            f"- **BGM 스타일:** `{p.concept_a_info.bgm_style}`",
            "- **컷 구성:**",
        ]
        for idx, c in enumerate(p.concept_a_info.cuts, 1):
            spk = f"[{c.speaker}] " if c.speaker else ""
            sub_cap = f" ({c.sub_caption})" if c.sub_caption else ""
            stk = f" [스티커: {c.sticker}]" if c.sticker else ""
            lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start}~{c.end}`) {spk}**{c.subtitle}**{sub_cap}{stk}")

        lines += [
            "",
            "### 🌿 컨셉 B: 소소일기 일상 브이로그형",
            f"- **상단 고정 제목:** ✦ {p.concept_b_vlog.top_title} ✦",
            f"- **BGM 스타일:** `{p.concept_b_vlog.bgm_style}` ({p.concept_b_vlog.bgm_mood})",
            "- **컷 구성:**",
        ]
        for idx, c in enumerate(p.concept_b_vlog.cuts, 1):
            spk = f"[{c.speaker}] " if c.speaker else ""
            sub_cap = f" ({c.sub_caption})" if c.sub_caption else ""
            lines.append(f"  {idx}. **`{c.source_video}`** (`{c.start}~{c.end}`) {spk}**{c.subtitle}**{sub_cap}")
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
        "너는 6살 아들 '재윤'과 아빠의 일상을 기록하는 유튜브 채널 '소소일기'의 전담 편집 PD다. "
        "첨부된 영상 클립의 화면과 오디오를 모두 듣고 '소소일기' 채널 고유의 스타일로 기획안을 작성해라.\n\n"
        "[규칙 1: 관련 영상끼리 주제별 분리 (서로 다른 날/장소/복장 혼합 절대 금지)]\n"
        "- 촬영 장소(실내 vs 야외), 등장인물 복장, 활동 맥락이 일치하는 영상끼리만 묶어 독립 기획안(plan_id: '1', '2'...)으로 분리해라.\n"
        "- 파일명 날짜가 2개월 이상 전이면 category_tag를 '추억일기 · 과거', 최근이면 '오늘의 일상'으로 설정해라.\n\n"
        "[규칙 2: 소소일기 스타일 자막 3단 구성]\n"
        "- top_title: 한눈에 궁금증을 유발하는 발랄하고 귀여운 상단 고정 제목 (예: '온몸으로 태풍 산산 설명하는 아기', '등번호 100번 폭풍 드리블').\n"
        "- speaker: 실제 대사가 나오는 컷에는 '재윤' 또는 '아빠'(필요시 '엄마')를 기재하고, 상황 해설 컷에는 빈 문자열 ''로 비워라.\n"
        "- subtitle: 실제 대사나 장면을 살리는 경쾌한 메인 자막 1줄 (8~18자, 'ㅋㅋ', '~!', '?!' 자연스럽게 활용).\n"
        "- sub_caption: 메인 자막 아래 괄호에 들어갈 센스 있는 해설·아빠 시점 리액션 (예: '온몸으로 태풍 바람 설명 중 ★', '표정만 보면 프로 선수 ㅋㅋ'). "
        "특히 마지막 컷의 sub_caption은 '댓글로 응원 남겨 주세요 ♥' 같은 자연스러운 소통 멘트로 마무리해라.\n"
        "- highlight: 오프닝 컷, 핵심 하이라이트/감탄 컷, 엔딩 컷은 true로 설정해라 (노란 강조 자막 적용).\n"
        "- sticker: 장면 포인트가 살아나는 컷에 짧은 캡슐 스티커 텍스트(2~7자, 예: '바람 연기 ★', '열정 100% ★', '운행 통제! ㅋㅋ')와 sticker_color('blue'/'red'/'orange'/'green')를 지정해라.\n\n"
        "[규칙 3: 편집 호흡 및 정확성]\n"
        "- 한 컷을 1.5~4초 단위로 리듬감 있게 끊고, 지루한 빈 구간은 제외해라.\n"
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

        contents = ["아래 영상 클립들의 파일명과 장면을 정확히 매칭하여 소소일기 스타일 쇼츠 기획안을 작성해라."]
        for name, uploaded in ready_items:
            contents.extend([f"### 원본 영상 파일명: {name}", uploaded])
        contents.append(prompt)

        response = generate_plan_with_fallback(client, contents, candidate_models)
        bundle = DailyShortsBundle.model_validate_json(response.text)
        for idx, p in enumerate(bundle.plans, 1):
            p.plan_id = str(idx)
            p.category_tag = infer_category_tag(p.source_videos, now_kst)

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
        print(f"output 폴더에 소소일기 기획안 저장 완료 ({len(bundle.plans)}개 주제)")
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
