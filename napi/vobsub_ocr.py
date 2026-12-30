"""Decode and OCR embedded VobSub subtitle tracks."""

from __future__ import annotations

import importlib
import logging
import sys
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Tuple

log = logging.getLogger(__name__)


class _BitmapImage:
    def __init__(self, bitmap: Any):
        self._bitmap = bitmap

    def decode(self) -> Any:
        return self._bitmap


def _format_timestamp(milliseconds: int) -> str:
    hours, remainder = divmod(max(0, milliseconds), 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, seconds, milliseconds)


def _bitmap_item(
    subtitle_data: Any,
    fallback_pts_ms: int,
    packet_duration_ms: int,
    index: int,
    name: str,
    np: Any,
    item_type: Any,
) -> Any:
    if hasattr(subtitle_data, "rects"):
        rectangles = subtitle_data.rects
        pts = subtitle_data.pts
        pts_ms = int(round(pts / 1000)) if pts is not None and pts >= 0 else fallback_pts_ms
        start = max(0, pts_ms + int(subtitle_data.start_display_time))
        end = max(start, pts_ms + int(subtitle_data.end_display_time))
    else:
        rectangles = subtitle_data
        start = max(0, fallback_pts_ms)
        end = max(start + 1, start + packet_duration_ms) if packet_duration_ms > 0 else start + 2000

    rectangles = [
        rect
        for rect in rectangles
        if getattr(rect, "type", b"bitmap") in (b"bitmap", "bitmap")
        or getattr(getattr(rect, "type", None), "name", "").casefold() == "bitmap"
    ]
    rectangles = [rect for rect in rectangles if rect.width > 0 and rect.height > 0 and rect.planes]
    if not rectangles:
        return None

    left = min(rect.x for rect in rectangles)
    top = min(rect.y for rect in rectangles)
    right = max(rect.x + rect.width for rect in rectangles)
    bottom = max(rect.y + rect.height for rect in rectangles)
    bitmap = np.full((bottom - top, right - left), 255, dtype=np.uint8)
    has_ink = False

    for rect in rectangles:
        pixels = np.frombuffer(memoryview(rect.planes[0]), dtype=np.uint8)
        if pixels.size != rect.width * rect.height:
            log.debug("VobSub bitmap has an unexpected decoded size")
            continue
        pixels = pixels.reshape((rect.height, rect.width))
        palette_indices, counts = np.unique(pixels, return_counts=True)
        background_index = palette_indices[counts.argmax()]
        ink = pixels != background_index
        if not ink.any():
            continue
        target = bitmap[rect.y - top : rect.y - top + rect.height, rect.x - left : rect.x - left + rect.width]
        target[ink] = 0
        has_ink = True

    if not has_ink:
        return None

    return item_type(
        index=index,
        start=start,
        end=end,
        image=_BitmapImage(bitmap),
        x_offset=left,
        y_offset=top,
        name=name,
    )


def _render_readings(items: List[Any], readings: Iterable[Any]) -> str:
    cues = []
    for item, reading in zip(items, readings):
        text = (reading.text or "").strip()
        if text:
            cues.append((item.start, item.end, text))
    cues.sort(key=lambda cue: (cue[0], cue[1]))

    for index, (start, end, text) in enumerate(cues):
        if end <= start:
            next_start = cues[index + 1][0] if index + 1 < len(cues) else start + 2000
            cues[index] = (start, max(start + 1, next_start), text)

    return "\n\n".join(
        "{}\n{} --> {}\n{}".format(
            index,
            _format_timestamp(start),
            _format_timestamp(end),
            text,
        )
        for index, (start, end, text) in enumerate(cues, 1)
    ) + ("\n" if cues else "")


def recognize_vobsub_tracks(
    movie_path: str,
    stream_indices: Iterable[int],
    language: str,
    workers: int = 1,
) -> Dict[int, str]:
    import av
    import numpy as np

    from napi.pgsrip_runner import _enable_cuda

    selected_indices = set(stream_indices)
    if not selected_indices:
        return {}
    if language not in ("en", "pl"):
        raise ValueError("Unsupported OCR language: {}".format(language))

    language_type = importlib.import_module("babelfish").Language
    item_type = importlib.import_module("pgsrip.formats.item").Item
    ocr_language = language_type.fromietf(language)
    items_by_stream: Dict[int, List[Any]] = defaultdict(list)
    with av.open(movie_path) as container:
        for stream in container.streams:
            if stream.type != "subtitle" or stream.index not in selected_indices:
                continue
            for packet in container.demux(stream):
                packet_pts_ms = (
                    int(round(float(packet.pts * packet.time_base) * 1000))
                    if packet.pts is not None and packet.time_base is not None
                    else 0
                )
                packet_duration = getattr(packet, "duration", None)
                packet_duration_ms = (
                    int(round(float(packet_duration * packet.time_base) * 1000))
                    if packet_duration is not None and packet.time_base is not None
                    else 0
                )
                decoded_subtitles = packet.decode()
                subtitle_sets = [subtitle for subtitle in decoded_subtitles if hasattr(subtitle, "rects")]
                subtitle_groups: List[Any]
                if subtitle_sets:
                    subtitle_groups = subtitle_sets
                else:
                    subtitle_groups = [decoded_subtitles]
                for subtitle in subtitle_groups:
                    item = _bitmap_item(
                        subtitle,
                        packet_pts_ms,
                        packet_duration_ms,
                        len(items_by_stream[stream.index]) + 1,
                        "VobSub stream {}".format(stream.index),
                        np,
                        item_type,
                    )
                    if item is not None:
                        items_by_stream[stream.index].append(item)

    if not any(items_by_stream.values()):
        return {}

    _enable_cuda()
    rapidocr_engine = importlib.import_module("pgsrip.engines.rapidocr").RapidOcrEngine
    engine = rapidocr_engine(workers=max(1, workers))
    engine.prepare([ocr_language], reporter=lambda message: print(message, file=sys.stderr))
    if not engine.supports(ocr_language):
        raise RuntimeError("RapidOCR does not support {}".format(language))

    result = {}
    for stream_index, items in items_by_stream.items():
        readings = engine.recognize(items, ocr_language, debug_dir=None)
        text = _render_readings(items, readings)
        if text:
            result[stream_index] = text
    return result
