"""``upload_text_file`` tool: upload generated text through XEP-0363."""

from __future__ import annotations

from typing import Any

from agent.i18n import get_translator
from agent.net.upload import (
    ALLOWED_CONTENT_TYPES,
    MAX_FILENAME_CHARS,
    UploadError,
    format_size,
)
from agent.security.injection import wrap_untrusted
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class HttpUploadSkill(BaseSkill):
    skill_name = "upload_text_file"
    skill_description = (
        "Upload UTF-8 text generated in this conversation as a file through the "
        "account's XMPP HTTP File Upload service (XEP-0363) and send it to the "
        "current chat as an OOB attachment. Use for requests like 'send this list "
        "as a text file'. Never pass local file paths or arbitrary URLs. If the "
        "tool fails, relay the localized reason returned in the error to the user "
        "instead of inventing another one."
    )
    required_capabilities = ["network", "xmpp"]

    def __init__(self, service: Any, *, allow_public_rooms: bool = False) -> None:
        self.service = service
        self.allow_public_rooms = allow_public_rooms
        self.schema = {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "maxLength": MAX_FILENAME_CHARS,
                    "description": "File name without any path, e.g. contacts.txt.",
                },
                "content": {
                    "type": "string",
                    "maxLength": max(1, int(getattr(service, "max_bytes", 1048576))),
                    "description": "Complete UTF-8 text content of the file.",
                },
                "content_type": {
                    "type": "string",
                    "enum": list(ALLOWED_CONTENT_TYPES),
                    "default": "text/plain",
                    "description": "MIME type of the generated text file.",
                },
            },
            "required": ["filename", "content"],
            "additionalProperties": False,
        }

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        if context.room_jid and not context.pm_identity and not self.allow_public_rooms:
            return SkillResult.failure(tr.t("upload.error.public_room"))
        if context.uploader is None:
            return SkillResult.failure(tr.t("upload.error.failed"))
        if context.deliver_file is None:
            return SkillResult.failure(tr.t("upload.error.delivery_failed"))
        filename = str(arguments.get("filename", "") or "").strip()
        content = str(arguments.get("content", "") or "")
        content_type = str(arguments.get("content_type", "text/plain") or "text/plain")
        try:
            uploaded = await context.uploader.upload_text(
                filename=filename,
                content=content,
                content_type=content_type,
                ensure_network=context.ensure_network,
            )
        except UploadError as exc:
            return SkillResult.failure(_upload_error_text(exc))
        except Exception:  # noqa: BLE001 - tool must not crash the turn
            return SkillResult.failure(tr.t("upload.error.failed"))
        try:
            delivered = await context.deliver_file(uploaded.url, uploaded.filename)
        except Exception:  # noqa: BLE001 - delivery is best effort here
            delivered = False
        if not delivered:
            return SkillResult.failure(tr.t("upload.error.delivery_failed"))
        return SkillResult.success(
            wrap_untrusted(
                tr.t(
                    "upload.success",
                    filename=uploaded.filename,
                    url=uploaded.url,
                ),
                source="http_upload",
            ),
            url=uploaded.url,
            filename=uploaded.filename,
            size=uploaded.size,
            content_type=uploaded.content_type,
        )


def _upload_error_text(exc: UploadError) -> str:
    tr = get_translator()
    params = dict(exc.params)
    if exc.code == "too_large":
        params["size"] = format_size(int(str(params.get("size", 0) or 0)))
        params["limit"] = format_size(int(str(params.get("limit", 0) or 0)))
    key = f"upload.error.{exc.code}"
    return str(tr.t(key, **params))
