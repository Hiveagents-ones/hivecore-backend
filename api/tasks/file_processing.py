# -*- coding: utf-8 -*-
"""Celery tasks for extracting content from uploaded files.

Uses MarkItDown to convert documents to Markdown and MiniMax Vision API
for image understanding. Results are stored in File.extracted_text and
File.content_summary for use by the AA chat service.
"""
import logging
import os
import tempfile
from io import BytesIO

from celery import shared_task

logger = logging.getLogger(__name__)

# Files larger than this are skipped for content extraction
MAX_EXTRACT_SIZE = 20 * 1024 * 1024  # 20 MB

# Content longer than this triggers summary generation
SUMMARY_THRESHOLD = 8000  # characters


@shared_task(
    bind=True,
    queue="file_processing",
    max_retries=1,
    soft_time_limit=60,
    time_limit=90,
    rate_limit="6/m",
    acks_late=True,
)
def extract_file_content(self, file_id: int) -> dict:
    """Extract text content from an uploaded file.

    Dispatches to MarkItDown for documents or Vision API for images.
    Stores the result in File.extracted_text and updates content_status.

    Args:
        file_id (`int`):
            Primary key of the File record

    Returns:
        `dict`:
            Status and metadata about the extraction
    """
    from api.models import File

    try:
        file_obj = File.objects.get(pk=file_id)
    except File.DoesNotExist:
        logger.error(f"[FileProcessing] File {file_id} not found")
        return {"status": "error", "error": "File not found"}

    # Guard: skip if already processed or being processed
    if file_obj.content_status in ("ready", "processing", "skipped"):
        logger.info(
            f"[FileProcessing] File {file_id} already {file_obj.content_status}, skipping"
        )
        return {"status": "skipped", "reason": file_obj.content_status}

    # Mark as processing
    file_obj.content_status = "processing"
    file_obj.save(update_fields=["content_status", "updated_at"])

    try:
        # Skip video/audio — no text to extract
        if file_obj.file_type in ("video",):
            file_obj.content_status = "skipped"
            file_obj.content_summary = (
                f"视频文件: {file_obj.name} ({file_obj.size // 1024}KB)"
            )
            file_obj.save(
                update_fields=[
                    "content_status",
                    "content_summary",
                    "updated_at",
                ]
            )
            return {"status": "skipped", "reason": "video"}

        # Skip files too large
        if file_obj.size > MAX_EXTRACT_SIZE:
            file_obj.content_status = "skipped"
            file_obj.content_summary = (
                f"文件过大（{file_obj.size // 1024 // 1024}MB），仅记录元信息: "
                f"{file_obj.name} (类型: {file_obj.file_type})"
            )
            file_obj.save(
                update_fields=[
                    "content_status",
                    "content_summary",
                    "updated_at",
                ]
            )
            return {"status": "skipped", "reason": "too_large"}

        # Dispatch by file type
        if file_obj.file_type == "image":
            extracted = _process_image(file_obj)
        else:
            extracted = _process_document(file_obj)

        if not extracted:
            file_obj.content_status = "failed"
            file_obj.save(update_fields=["content_status", "updated_at"])
            return {"status": "failed", "error": "No content extracted"}

        # Store result
        file_obj.extracted_text = extracted
        file_obj.content_status = "ready"

        # Generate summary for long content
        if len(extracted) > SUMMARY_THRESHOLD:
            try:
                summary = _generate_summary(extracted, file_obj.name)
                if summary:
                    file_obj.content_summary = summary
            except Exception as e:
                logger.warning(
                    f"[FileProcessing] Summary generation failed for "
                    f"{file_id}: {e}"
                )
                # Not fatal — we still have extracted_text

        file_obj.save(
            update_fields=[
                "extracted_text",
                "content_summary",
                "content_status",
                "updated_at",
            ]
        )

        logger.info(
            f"[FileProcessing] File {file_id} ({file_obj.name}) processed: "
            f"{len(extracted)} chars, "
            f"summary={'yes' if file_obj.content_summary else 'no'}"
        )
        return {
            "status": "ready",
            "chars": len(extracted),
            "has_summary": bool(file_obj.content_summary),
        }

    except self.SoftTimeLimitExceeded:
        logger.warning(f"[FileProcessing] Timeout for file {file_id}")
        file_obj.content_status = "failed"
        file_obj.save(update_fields=["content_status", "updated_at"])
        return {"status": "failed", "error": "timeout"}

    except Exception as e:
        logger.error(
            f"[FileProcessing] Error processing file {file_id}: {e}",
            exc_info=True,
        )
        file_obj.content_status = "failed"
        file_obj.save(update_fields=["content_status", "updated_at"])

        # Retry once
        if self.request.retries < self.max_retries:
            raise self.retry(exc=e, countdown=10)

        return {"status": "failed", "error": str(e)}


def _process_document(file_obj) -> str | None:
    """Convert a document file to Markdown using MarkItDown.

    Downloads the file from S3 to a temp file, then converts.

    Args:
        file_obj:
            File model instance

    Returns:
        `str | None`:
            Extracted Markdown text, or None on failure
    """
    from markitdown import MarkItDown

    file_bytes = _download_file(file_obj)
    if file_bytes is None:
        return None

    # MarkItDown needs a file path with correct extension
    _, ext = os.path.splitext(file_obj.name)
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        md = MarkItDown()
        result = md.convert(tmp_path)
        return result.text_content if result and result.text_content else None
    finally:
        os.unlink(tmp_path)


def _process_image(file_obj) -> str | None:
    """Generate image description using MiniMax Vision API.

    Calls the native MiniMax chatcompletion_v2 endpoint with image_url
    content blocks.

    Args:
        file_obj:
            File model instance with file_type == "image"

    Returns:
        `str | None`:
            Text description of the image, or None on failure
    """
    import requests as http_requests

    api_key = _get_minimax_api_key()
    if not api_key:
        logger.warning(
            "[FileProcessing] MINIMAX_API_KEY not set, skipping image"
        )
        return None

    image_url = file_obj.url
    if not image_url:
        return None

    payload = {
        "model": "MiniMax-Text-01",
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个专业的图片分析助手。"
                    "请详细描述图片内容，重点关注与软件需求相关的信息，"
                    "如UI设计、流程图、数据表格、架构图、线框图等。"
                    "如果图片包含文字，请提取所有可见文字。"
                ),
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "请分析这张图片的内容：",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": image_url},
                    },
                ],
            },
        ],
        "max_tokens": 2048,
    }

    try:
        resp = http_requests.post(
            "https://api.minimax.io/v1/text/chatcompletion_v2",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        content = data.get("choices", [{}])[0].get("message", {}).get(
            "content", ""
        )
        return content if content else None

    except Exception as e:
        logger.error(f"[FileProcessing] Vision API error: {e}")
        return None


def _generate_summary(text: str, filename: str) -> str | None:
    """Generate a structured summary of long document content.

    Uses the configured LLM to create a requirement-focused summary.

    Args:
        text (`str`):
            Full extracted text
        filename (`str`):
            Original filename for context

    Returns:
        `str | None`:
            Structured summary, or None on failure
    """
    import requests as http_requests

    api_key = _get_minimax_api_key()
    if not api_key:
        return None

    # Truncate input to avoid token overflow (keep first + last parts)
    max_input = 50000
    if len(text) > max_input:
        half = max_input // 2
        text = text[:half] + "\n\n...[中间内容省略]...\n\n" + text[-half:]

    payload = {
        "model": "MiniMax-M2.5",
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个专业的文档分析助手。"
                    "请对文档内容进行结构化摘要，重点提取：\n"
                    "1. 文档类型和主题\n"
                    "2. 明确提到的功能需求或业务规则\n"
                    "3. 数据结构、表格字段、接口定义\n"
                    "4. 约束条件、性能指标、交付标准\n"
                    "5. 引用的外部系统或依赖\n"
                    "保留具体的数字、名称、规格，不要泛泛而谈。"
                    "输出使用中文。"
                ),
            },
            {
                "role": "user",
                "content": f"请分析以下文档（文件名: {filename}）：\n\n{text}",
            },
        ],
        "max_tokens": 4096,
    }

    try:
        resp = http_requests.post(
            "https://api.minimax.io/v1/text/chatcompletion_v2",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()

        content = data.get("choices", [{}])[0].get("message", {}).get(
            "content", ""
        )
        return content if content else None

    except Exception as e:
        logger.error(f"[FileProcessing] Summary generation error: {e}")
        return None


def _download_file(file_obj) -> bytes | None:
    """Download file bytes from S3.

    Args:
        file_obj:
            File model instance with url set

    Returns:
        `bytes | None`:
            File content bytes, or None on failure
    """
    from django.conf import settings as django_settings

    if not getattr(django_settings, "USE_AWS", False):
        logger.warning("[FileProcessing] S3 not enabled, cannot download")
        return None

    # Extract s3_key from URL
    url = file_obj.url
    if not url:
        return None

    # CloudFront URL: https://domain/uploads/...
    # Parse the s3_key from URL path
    from urllib.parse import urlparse

    parsed = urlparse(url)
    s3_key = parsed.path.lstrip("/")

    if not s3_key:
        return None

    try:
        import boto3

        region = getattr(django_settings, "AWS_S3_REGION_NAME", "ap-northeast-1")
        client = boto3.client("s3", region_name=region)
        bucket = getattr(django_settings, "AWS_STORAGE_BUCKET_NAME", "hivecore-media")

        response = client.get_object(Bucket=bucket, Key=s3_key)
        return response["Body"].read()

    except Exception as e:
        logger.error(f"[FileProcessing] S3 download failed: {e}")
        return None


def _get_minimax_api_key() -> str | None:
    """Get MiniMax API key from environment.

    Returns:
        `str | None`:
            API key, or None if not configured
    """
    return os.environ.get("MINIMAX_API_KEY")
