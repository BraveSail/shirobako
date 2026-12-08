"""Local media must reach the requested chat once, preserving rich blocks and file IDs."""

import asyncio
import json
from contextlib import contextmanager, nullcontext
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from parsehub.types import ImageFile, ImageRef, MultimediaParseResult, RichTextParseResult
from pyrogram import types

from core import bs
from i18n import t_
from plugins.parse import handlers, local_media
from plugins.parse.context import ParseRequest
from plugins.parse.inline_rich import extract_cache_media
from plugins.parse.rich_blocks import SpoilerPhotoBlock
from plugins.parse.sender import MessageSender, _post_rich
from repo.settings import ParseMode, SettingsConfig
from services import PipelineResult
from services.media import ProcessedMedia


class _BotAPIHandler(BaseHTTPRequestHandler):
    def read_form(self):
        payload = self.rfile.read(int(self.headers["Content-Length"]))
        msg = BytesParser(policy=policy.default).parsebytes(
            f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode() + payload
        )
        return {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                for part in msg.iter_parts()}

    def log_message(self, *args):
        pass


@contextmanager
def _bot_api(monkeypatch, handler):
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        monkeypatch.setattr(local_media, "LOCAL_API", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(bs, "bot_token", "test")
        monkeypatch.setattr(bs, "local_media_bot_api", True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def chat_sender():
    msg = types.Message(id=22, chat=SimpleNamespace(id=-123), message_thread_id=4)
    return MessageSender(None, msg, SimpleNamespace(reply_msg=True))


def test_local_edit_multipart_and_returned_file_ids(tmp_path, monkeypatch):
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"test-image")
    rich = types.InputRichMessage(blocks=[types.InputRichBlockDetails("media", [
        SpoilerPhotoBlock(types.InputMediaPhoto(photo)), types.InputRichBlockDocument(types.InputMediaDocument(photo))
    ])])
    calls = []

    class LocalServer(_BotAPIHandler):
        def do_POST(self):
            calls.append((self.path, self.read_form()))
            content = {"ok": True, "result": {"message_id": 7, "rich_message": {"blocks": [
                {"type": "details", "blocks": [
                    {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": "large"}]},
                    {"type": "document", "document": {"file_id": "doc"}}
                ]}
            ]}}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(content).encode())

    with _bot_api(monkeypatch, LocalServer):
        reporter = SimpleNamespace(final_message=SimpleNamespace(id=7))
        receipt = asyncio.run(_post_rich(chat_sender(), rich, reporter=reporter))
    (path, form), = calls
    assert path == "/bottest/editMessageText"
    assert form["message_id"] == b"7"
    assert form["chat_id"] == b"-123"
    assert form["file0"] == photo.read_bytes()
    blocks = json.loads(form["rich_message"])["blocks"][0]["blocks"]
    assert blocks[0]["photo"]["has_spoiler"] is True
    assert blocks[0]["photo"]["media"] == blocks[1]["document"]["media"] == "attach://file0"
    assert [item.file_id for item in extract_cache_media(receipt["rich_message"])] == ["large", "doc"]


def test_deleted_status_preserves_topic_and_reply(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    path.touch()
    rich = types.InputRichMessage(blocks=[types.InputRichBlockVideo(types.InputMediaVideo(path))])
    post = AsyncMock(side_effect=[local_media.LocalAPIError(400, "message to edit not found"), {"message_id": 8}])
    monkeypatch.setattr(local_media, "request", post)
    asyncio.run(local_media.post_media(chat_sender(), rich, SimpleNamespace(id=7), None, "test"))
    assert [call.args[1] for call in post.await_args_list] == ["editMessageText", "sendRichMessage"]
    fields = post.await_args_list[-1].args[2]
    assert fields["message_thread_id"] == 4
    assert fields["reply_parameters"] == {"message_id": 22}


def test_uncertain_delivery_is_never_reposted(tmp_path, monkeypatch):
    path = tmp_path / "doc.txt"
    path.touch()
    rich = types.InputRichMessage(blocks=[types.InputRichBlockDocument(types.InputMediaDocument(path))])
    post = AsyncMock(side_effect=RuntimeError("uncertain response"))
    monkeypatch.setattr(local_media, "request", post)
    with pytest.raises(RuntimeError, match="uncertain"):
        asyncio.run(local_media.post_media(chat_sender(), rich, SimpleNamespace(id=7), None, "test"))
    assert post.await_count == 1


@pytest.mark.parametrize(
    "mode, article, lose_receipt, hide_error",
    [
        pytest.param(ParseMode.PREVIEW, False, True, False, id="preview"),
        pytest.param(ParseMode.PREVIEW, True, True, False, id="article"),
        pytest.param(ParseMode.RAW, False, True, False, id="raw"),
        pytest.param(ParseMode.ZIP, False, True, False, id="zip"),
        pytest.param(ParseMode.PREVIEW, False, True, True, id="hidden-notice"),
        pytest.param(ParseMode.PREVIEW, False, False, False, id="confirmed-rejection"),
    ],
)
def test_local_edit_receipt_through_parse_handler(tmp_path, monkeypatch, mode, article, lose_receipt, hide_error):
    output = tmp_path / "download"
    output.mkdir()
    photo = output / "photo.jpg"
    photo.write_bytes(b"downloaded-media")
    url = "https://x.com/a/status/1"
    media = [ImageRef(url="https://example.org/photo.jpg")]
    parsed = RichTextParseResult(media=media) if article else MultimediaParseResult(media=media)
    parsed.raw_url = url
    result = PipelineResult(parsed, [ProcessedMedia(ImageFile(path=photo, width=1, height=1))], output_dir=output)
    status_id = 7
    messages = {}
    sends = []
    requests = []

    class LocalServer(_BotAPIHandler):
        def do_POST(self):
            fields = self.read_form()
            requests.append((self.path, fields))
            if lose_receipt:
                # Telegram applies the edit, then the HTTP connection closes without a response.
                if self.path == "/bottest/editMessageText":
                    messages[int(fields["message_id"])] = fields["rich_message"]
                self.close_connection = True
                return
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error_code":400,"description":"Bad Request: invalid media"}')

    async def edit_text(*, rich_message, **kwargs):
        messages[status_id] = rich_message

    async def send_rich(*, rich_message, **kwargs):
        message_id = status_id + len(sends)
        sends.append(rich_message)
        messages[message_id] = rich_message
        return SimpleNamespace(id=message_id, edit_text=edit_text)

    def pipeline(_url, _raw_url, reporter, **kwargs):
        async def run():
            await reporter.report("解析中")
            return result

        return nullcontext(SimpleNamespace(run=run))

    monkeypatch.setattr(handlers, "ParseService", lambda: SimpleNamespace(get_raw_url=AsyncMock(return_value=url)))
    monkeypatch.setattr(handlers, "ParsePipeline", pipeline)
    monkeypatch.setattr(handlers, "parse_cache", SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock()))
    cache = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock())
    monkeypatch.setattr(handlers, "persistent_cache", cache)
    monkeypatch.setattr("plugins.parse.sender.persistent_cache", cache)
    config = SettingsConfig(noprogress=False, video_cover=False, reply_msg=False, hide_error=hide_error)
    msg = SimpleNamespace(id=22, chat=SimpleNamespace(id=-123), from_user=None,
                          answer_rich=send_rich, reply_chat_action=AsyncMock())
    req = ParseRequest(None, msg, url, mode, config, t_["zh-hans"])

    with _bot_api(monkeypatch, LocalServer):
        handled = asyncio.run(handlers.handle_parse(req))

    (path, form), = requests
    assert path == "/bottest/editMessageText"
    assert form["message_id"] == b"7"
    assert b"attach://file0" in form["rich_message"] and form["file0"]
    if lose_receipt:
        assert messages[status_id] == form["rich_message"]
        assert len(sends) == (1 if hide_error else 2)
        if not hide_error:
            assert "Local Bot API" in messages[status_id + 1].blocks[-1].text
    else:
        assert len(sends) == 1
        assert "Bad Request: invalid media" in messages[status_id].blocks[-1].text
    assert handled is False
    cache.set.assert_not_awaited()
