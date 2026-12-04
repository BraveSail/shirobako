from parsehub.errors import DownloadRefused, VideoUnavailable
from pyrogram.types import InputRichBlockParagraph, InputRichMessage, RichTextBold


def error_detail(error: Exception | str) -> str:
    """Use the public reason, never diagnostic causes, for classified failures."""
    return error.reason if isinstance(error, (VideoUnavailable, DownloadRefused)) else str(error)


def rich_notice(text: str) -> InputRichMessage:
    """Build a single literal paragraph without parsing HTML or Markdown."""
    return InputRichMessage(blocks=[InputRichBlockParagraph(text)])


def notice_label(text: str) -> InputRichBlockParagraph:
    return InputRichBlockParagraph(RichTextBold(f"▎{text}"))
