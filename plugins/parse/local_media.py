"""Upload ordinary chat results to the loopback Telegram Bot API as rich messages."""
from __future__ import annotations

import asyncio
import json
import mimetypes
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from curl_cffi import CurlMime, CurlOpt
from curl_cffi.requests import AsyncSession, RequestsError
from pyrogram import enums, types

from plugins.parse.photo_upload import photo_rejected, photo_replacement, upload_photo_id

if TYPE_CHECKING:
    from plugins.parse.sender import MessageSender

LOCAL_API = "http://127.0.0.1:8082"

# Pyrogram uses TL class names. The Bot API uses these discriminators on the wire.
_BLOCK_TYPES = {
    "SectionHeading": "heading", "BlockQuotation": "blockquote", "ExpandableBlockQuotation": "expandable_blockquote",
    "PullQuotation": "pullquote", "Preformatted": "pre", "MathematicalExpression": "mathematical_expression",
    "VoiceNote": "voice_note",
}
_TEXT_TYPES = {"DateTime": "date_time", "CustomEmoji": "custom_emoji", "TextMention": "text_mention"}


class MediaForm:
    def __init__(self, replacements: dict[Path, str | Path] | None = None) -> None:
        self.files: dict[Path, str] = {}
        self.photos: set[Path] = set()
        self.replacements = replacements or {}

    def attachment(self, value: str | Path) -> str | None:
        if not value:
            return None
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
        if isinstance(value, str) and value.lower().startswith(("file:", "attach:")):
            raise ValueError("Unexpected file reference in media")
        path = Path(value)
        try:
            local = path.is_file()
        except OSError:
            local = False
        if not local:
            if isinstance(value, Path) or "/" in str(value):
                raise FileNotFoundError("The downloaded media file is missing")
            return str(value)  # Existing Telegram file_id.
        name = self.files.setdefault(path, f"file{len(self.files)}")
        return f"attach://{name}"

    def encode(self, obj: Any) -> Any:
        if isinstance(obj, Enum):
            return obj.value
        if obj is None or isinstance(obj, (str, int, float, bool)):
            return obj
        if isinstance(obj, (list, tuple)):
            return [self.encode(item) for item in obj]
        if isinstance(obj, datetime):
            return int(obj.timestamp())
        if isinstance(obj, bytes):
            return obj.decode()
        if isinstance(obj, types.User):
            return {"id": obj.id}
        cls = type(obj).__name__
        if isinstance(obj, types.InputMedia):
            kind = cls.removeprefix("InputMedia").lower()
            value = obj.media
            if kind == "photo" and self.replacements:
                value = self.replacements.get(Path(value), value)
            ref = self.attachment(value)
            if kind == "photo" and ref and ref.startswith("attach://"):
                self.photos.add(Path(value))
            data = {"type": kind, "media": ref}
            for attr in ("width", "height", "duration", "supports_streaming", "has_spoiler"):
                if (value := getattr(obj, attr, None)) is not None:
                    data[attr] = value
            if thumb := getattr(obj, "thumb", None):
                # A thumbnail must accompany the uploaded file as multipart data.
                ref = self.attachment(thumb)
                if ref and ref.startswith("attach://"):
                    data["thumbnail"] = ref
            if cover := getattr(obj, "video_cover", None):
                data["cover"] = self.attachment(cover)
            return data
        if cls in ("SpoilerPhotoBlock", "SpoilerVideoBlock"):
            kind = "photo" if cls == "SpoilerPhotoBlock" else "video"
            data = {"type": kind, kind: self.encode(getattr(obj, kind))}
            data[kind]["has_spoiler"] = obj.spoiler
            if obj.caption is not None:
                data["caption"] = self.encode(obj.caption)
            return data
        data = {}
        if isinstance(obj, types.InputRichBlock) and cls != "InputRichBlockListItem":
            name = cls.removeprefix("InputRichBlock")
            data["type"] = _BLOCK_TYPES.get(name, name.lower())
        elif isinstance(obj, types.RichText):
            name = cls.removeprefix("RichText")
            data["type"] = _TEXT_TYPES.get(name, name.lower())
        elif cls not in {"InputRichMessage", "InputRichBlockListItem", "RichBlockTableCell", "RichBlockCaption",
                        "InlineKeyboardMarkup", "InlineKeyboardButton"}:
            raise TypeError(f"Unsupported rich message element: {cls}")
        for key, val in vars(obj).items():
            if key.startswith("_") or val is None or (key == "style" and val == enums.ButtonStyle.DEFAULT):
                continue
            data["unix_time" if key == "date" else key] = self.encode(val)
        return data


class LocalAPIError(RuntimeError):
    def __init__(self, code: int, description: str) -> None:
        self.code = code
        super().__init__(description)


class LocalDeliveryUncertain(RuntimeError):
    """The Local Bot API may have delivered a message without returning a receipt."""


async def request(token: str, method: str, fields: dict[str, Any], files: dict[Path, str]) -> dict:
    url = f"{LOCAL_API}/bot{token}/{method}"
    async with AsyncSession(trust_env=False, curl_options={CurlOpt.NOPROXY: "*"}) as session:
        for attempt in range(5):
            form = CurlMime()
            try:
                for name, value in fields.items():
                    form.addpart(name, data=(value if isinstance(value, str) else json.dumps(value)).encode())
                for path, name in files.items():
                    form.addpart(name, local_path=path, filename=path.name,
                                 content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
                try:
                    resp = await session.post(url, multipart=form, allow_redirects=False, timeout=(10, 1800))
                    result = resp.json()
                except (RequestsError, ValueError):
                    # A transport exception can include the token in the request URL.
                    raise LocalDeliveryUncertain("Local Bot API delivery could not be confirmed") from None
            finally:
                form.close()
            if result.get("ok"):
                return result["result"]
            code = result.get("error_code", resp.status_code)
            delay = (result.get("parameters") or {}).get("retry_after")
            if code == 429 and isinstance(delay, int) and delay >= 0 and attempt < 4:
                await asyncio.sleep(delay)
                continue
            raise LocalAPIError(code, str(result.get("description", "Local Bot API rejected the request")).replace(
                token, "<redacted>"
            ))


async def post_media(
    sender: MessageSender, rich: types.InputRichMessage, edit_target: types.Message | None,
    reply_markup: types.InlineKeyboardMarkup | None, token: str,
) -> dict | None:
    """Return None for a result without uploads, otherwise return the Bot API message."""
    form = MediaForm()
    fields = {"rich_message": form.encode(rich), "chat_id": sender.msg.chat.id}
    if not form.files:
        return None
    try:
        return await _submit(sender, fields, form, edit_target, reply_markup, token)
    except LocalAPIError as exc:
        if not form.photos or not photo_rejected(exc.code, str(exc), photos_only=form.photos == form.files.keys()):
            raise

    async def retry(replacements: dict[Path, str | Path]) -> dict:
        updated = MediaForm(replacements)
        payload = {"rich_message": updated.encode(rich), "chat_id": sender.msg.chat.id}
        return await _submit(sender, payload, updated, edit_target, reply_markup, token)

    if len(form.photos) == 1:
        source, = form.photos
        async with photo_replacement(source) as replacement:
            return await retry({source: replacement})
    # Bot API may reject a whole message without identifying the bad image.
    # Check each unique photo with UploadMedia; never transcode all its siblings.
    uploads = {path: await upload_photo_id(sender.cli, str(path)) for path in form.files if path in form.photos}
    return await retry(uploads)


async def _submit(
    sender: MessageSender, fields: dict, form: MediaForm, edit_target: types.Message | None,
    reply_markup: types.InlineKeyboardMarkup | None, token: str,
) -> dict:
    if reply_markup is not None:
        fields["reply_markup"] = form.encode(reply_markup)
    if business := getattr(sender.msg, "business_connection_id", None):
        fields["business_connection_id"] = business
    if edit_target is not None:
        try:
            return await request(token, "editMessageText", {**fields, "message_id": edit_target.id}, form.files)
        except LocalAPIError as exc:
            if exc.code != 400 or not any(text in str(exc).lower() for text in (
                "message to edit not found", "message can't be edited", "message_id_invalid"
            )):
                raise
    for key in ("message_thread_id", "direct_messages_topic_id"):
        if value := getattr(sender.msg, key, None):
            fields[key] = value
    ephemeral = getattr(sender.msg, "ephemeral_message_id", None)
    if ephemeral:
        fields["ephemeral_message_parameters"] = {"receiver_user_id": sender.msg.from_user.id}
    if sender.config.reply_msg:
        fields["reply_parameters"] = {"ephemeral_message_id": ephemeral} if ephemeral else {"message_id": sender.msg.id}
    return await request(token, "sendRichMessage", fields, form.files)
