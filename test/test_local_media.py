"""Local media must reach the requested chat once, preserving rich blocks and file IDs."""

import asyncio
import json
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram import types

from plugins.parse import local_media
from plugins.parse.inline_rich import extract_cache_media
from plugins.parse.rich_blocks import SpoilerPhotoBlock
from plugins.parse.sender import MessageSender, _post_rich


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

    class LocalServer(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            msg = BytesParser(policy=policy.default).parsebytes(
                f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode() + payload
            )
            fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                      for p in msg.iter_parts()}
            calls.append((self.path, fields))
            content = {"ok": True, "result": {"message_id": 7, "rich_message": {"blocks": [
                {"type": "details", "blocks": [
                    {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": "large"}]},
                    {"type": "document", "document": {"file_id": "doc"}}
                ]}
            ]}}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(content).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), LocalServer) as server:
        monkeypatch.setattr(local_media, "LOCAL_API", f"http://127.0.0.1:{server.server_port}")
        from core import bs
        monkeypatch.setattr(bs, "bot_token", "test")
        monkeypatch.setattr(bs, "local_media_bot_api", True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            reporter = SimpleNamespace(final_message=SimpleNamespace(id=7))
            receipt = asyncio.run(_post_rich(chat_sender(), rich, reporter=reporter))
        finally:
            server.shutdown()
            thread.join()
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
