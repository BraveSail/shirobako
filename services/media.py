from dataclasses import dataclass
from pathlib import Path

from easy_ai18n import PreLocaleSelector
from parsehub.types import AnyMediaFile, BrokenMedia, DownloadResult, ImageFile, LivePhotoFile, ProgressUnit
from parsehub.utils.media_info import MediaInfoReader

from log import logger
from utils.helpers import to_list
from utils.media_processing_unit import MediaProcessingUnit


@dataclass
class ProcessedMedia:
    source: AnyMediaFile
    output_paths: list[Path] | None = None
    output_dir: Path | None = None


def resolve_media_info(processed: ProcessedMedia, file_path: str) -> tuple[int, int, int]:
    """获取媒体的宽、高、时长。若经过转码则从文件读取，否则使用源信息。"""
    if processed.output_paths:
        info = MediaInfoReader.read(file_path)
        return info.width, info.height, info.duration
    return processed.source.width, processed.source.height, getattr(processed.source, "duration", 0)


def progress(current: int, total: int, unit: ProgressUnit, _t: PreLocaleSelector) -> str | None:
    if unit == "bytes":
        if total > 0:
            return str(_t(f"下 载 中... | {min(100, current * 100 / total):.0f}%"))
        if current <= 0:
            return str(_t("下 载 中..."))
        if current < 1024:
            transferred = f"{current} B"
        elif current < 1024**2:
            transferred = f"{current / 1024:.0f} KiB"
        else:
            transferred = f"{current / 1024**2:.1f} MiB"
        return f"{_t('下 载 中...')} | {transferred}"
    else:
        text = _t(f"下 载 中... | {current}/{total}")
        if (current + 1) % 3 == 0 or (current + 1) == total:
            return str(text)
    return None


async def process_media_files(download_result: DownloadResult) -> list[ProcessedMedia]:
    """对下载结果中的媒体文件进行处理，返回 ProcessedMedia 列表"""
    processed_dir = download_result.output_dir.joinpath("processed")
    processor = MediaProcessingUnit(processed_dir, segment_height=1920, logger=logger.bind(name="MediaProcessor").debug)
    media_files = to_list(download_result.media)
    logger.debug(f"开始媒体处理: 文件数={len(media_files)}, output_dir={processed_dir}")
    processed_list: list[ProcessedMedia] = []
    for media_file in media_files:
        # **下载失败的占位项直接透传**：`BrokenMedia` 没有文件（`path` 为空），
        # 交给 `processor.process("")` 会抛 `Unsupported media type: `（冒号后空白，
        # 排查时看不出是哪种媒体）。它不需要处理，只需要**占住位置**，
        # 让渲染层把该处降级成原 URL 链接 —— 删掉它会让后面的媒体整体错位。
        if isinstance(media_file, BrokenMedia):
            logger.debug(f"跳过处理（下载失败，将降级为链接）: url={getattr(media_file, 'url', '')}")
            processed_list.append(ProcessedMedia(media_file, None))
            continue
        # 对于实况图片只处理图片, 不处理视频
        logger.debug(f"处理文件: {media_file.path}")
        if isinstance(media_file, LivePhotoFile):
            result = await processor.process_live_cover(Path(media_file.path))
        else:
            result = await processor.process(media_file.path, as_photo=isinstance(media_file, ImageFile))
        logger.debug(f"处理结果: output_paths={result.output_paths}")
        processed_list.append(ProcessedMedia(media_file, result.output_paths, result.temp_dir))
    logger.debug(f"媒体处理完成: 处理数={len(processed_list)}")
    return processed_list
