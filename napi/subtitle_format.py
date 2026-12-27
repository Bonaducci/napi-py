import re
from typing import List, Optional, Tuple

LEGACY_ITALIC_LINE = re.compile(r"(?m)^([ \t]*)/([^\r\n]+?)/?(\r?)$")
MICRODVD_LINE = re.compile(r"^\{(\d+)\}\{(\d+)\}(.*)$")
MPL2_LINE = re.compile(r"^\[(\d+)\]\[(\d+)\](.*)$")
MICRODVD_FPS_HEADER = re.compile(r"^\{1\}\{1\}(\d+(?:\.\d+)?)$")
MICRODVD_STYLE = re.compile(r"^\{[yY]:([ibus]+)\}")
MICRODVD_COLOR = re.compile(r"^\{[cC]:\$([0-9a-fA-F]{6})\}")
SRT_TIMESTAMP = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*" r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})"
)
TIMED_CUE = re.compile(
    r"^\s*(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})\s*[,]\s*" r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{1,3})\s*$"
)
TMPLAYER_CUE = re.compile(r"^\s*(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)(?:\s+|:)(?P<text>.+?)\s*$")
ASS_TIMESTAMP = re.compile(r"(?P<hours>\d+):(?P<minutes>\d{2}):(?P<seconds>\d{2})\.(?P<centiseconds>\d{2})")
ASS_STYLE = re.compile(r"\{\\([ibu])([01])\}", re.IGNORECASE)
ASS_RESET = re.compile(r"\{\\r[^}]*\}", re.IGNORECASE)
DOWNLOAD_WORD = re.compile(r"\bdownload\w*\b", re.IGNORECASE)
SUBTITLE_WORD = re.compile(r"\bsubtitle\w*\b", re.IGNORECASE)
NAPIPROJEKT_URL = re.compile(r"www\.napiprojekt\.pl", re.IGNORECASE)
OCR_FONT_BOLD_OPEN = re.compile(r"(<font\b[^>]*>)<b>", re.IGNORECASE)
OCR_FONT_BOLD_CLOSE = re.compile(r"</b>(</font>)", re.IGNORECASE)
OCR_FONT_TAG = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)


def normalize_legacy_italics(subtitles: str) -> str:
    def italicize(match: re.Match) -> str:
        indentation, text, line_ending = match.groups()
        return "{}<i>{}</i>{}".format(indentation, text, line_ending)

    return LEGACY_ITALIC_LINE.sub(italicize, subtitles)


def normalize_ocr_subtitle_markup(subtitles: str) -> str:
    subtitles = OCR_FONT_BOLD_OPEN.sub(r"\1", subtitles)
    subtitles = OCR_FONT_BOLD_CLOSE.sub(r"\1", subtitles)
    return OCR_FONT_TAG.sub("", subtitles)


def is_microdvd_subtitle(subtitles: str) -> bool:
    lines = subtitles.lstrip("\ufeff").splitlines()
    for line in lines:
        if line.strip():
            return MICRODVD_LINE.match(line) is not None
    return False


def _format_srt_timestamp(frame: int, frame_rate: float) -> str:
    milliseconds = max(0, int(round(frame * 1000 / frame_rate)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, seconds, milliseconds)


def _format_microdvd_line(text: str) -> str:
    styles: List[str] = []
    color = None
    while True:
        style_match = MICRODVD_STYLE.match(text)
        if style_match:
            styles.extend(style_match.group(1).lower())
            text = text[style_match.end() :]
            continue
        color_match = MICRODVD_COLOR.match(text)
        if color_match:
            color = color_match.group(1)
            text = text[color_match.end() :]
        break

    if text.startswith("/"):
        styles.append("i")
        text = text[1:]
    for style in reversed(styles):
        text = "<{0}>{1}</{0}>".format(style, text)
    if color:
        text = '<font color="#{}">{}</font>'.format(color, text)
    return text


def convert_microdvd_to_srt(subtitles: str, frame_rate: float) -> str:
    lines = subtitles.lstrip("\ufeff").splitlines()
    if not lines:
        return subtitles

    fps_header = MICRODVD_FPS_HEADER.match(lines[0].strip())
    if fps_header:
        frame_rate = float(fps_header.group(1))
        lines = lines[1:]
    if frame_rate <= 0:
        raise ValueError("MicroDVD frame rate must be positive")

    rendered: List[str] = []
    for line in lines:
        match = MICRODVD_LINE.match(line)
        if match is None:
            continue
        start_frame, end_frame = int(match.group(1)), int(match.group(2))
        if end_frame < start_frame:
            raise ValueError("MicroDVD subtitle ends before it starts")
        text = "\n".join(_format_microdvd_line(part) for part in match.group(3).split("|"))
        rendered.append(
            "{}\n{} --> {}\n{}".format(
                len(rendered) + 1,
                _format_srt_timestamp(start_frame, frame_rate),
                _format_srt_timestamp(end_frame, frame_rate),
                text,
            )
        )
    if not rendered:
        raise ValueError("MicroDVD subtitle contains no valid cues")
    return "\n\n".join(rendered) + "\n"


def _milliseconds(timestamp: str) -> int:
    timestamp = timestamp.replace(",", ".")
    parts = timestamp.split(":")
    if len(parts) == 2:
        hours, minutes, seconds = 0, int(parts[0]), float(parts[1])
    else:
        hours, minutes, seconds = int(parts[-3]), int(parts[-2]), float(parts[-1])
    return int(round((hours * 3600 + minutes * 60 + seconds) * 1000))


def _format_milliseconds(milliseconds: int) -> str:
    hours, remainder = divmod(max(0, milliseconds), 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, seconds, milliseconds)


def _render_cues(cues: List[Tuple[int, int, str]]) -> str:
    return "\n\n".join(
        "{}\n{} --> {}\n{}".format(index, _format_milliseconds(start), _format_milliseconds(end), text)
        for index, (start, end, text) in enumerate(cues, 1)
    ) + ("\n" if cues else "")


def _convert_timed_blocks(lines: List[str], start_index: int = 0) -> Optional[str]:
    cues = []
    index = start_index
    while index < len(lines):
        match = TIMED_CUE.match(lines[index])
        if match is None:
            index += 1
            continue
        start, end = _milliseconds(match.group("start")), _milliseconds(match.group("end"))
        index += 1
        text = []
        while index < len(lines) and lines[index].strip():
            text.append(lines[index].strip())
            index += 1
        if end >= start and text:
            cues.append((start, end, "\n".join(text)))
    return _render_cues(cues) if cues else None


def _ass_text_to_srt(text: str) -> str:
    text = text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
    text = ASS_RESET.sub("", text)

    def replace_style(match: re.Match) -> str:
        tag, enabled = match.groups()
        return "<{}>".format(tag.lower()) if enabled == "1" else "</{}>".format(tag.lower())

    return ASS_STYLE.sub(replace_style, text)


def _convert_ass(lines: List[str]) -> Optional[str]:
    fields = None
    cues = []
    for line in lines:
        stripped = line.strip()
        if stripped.lower().startswith("format:"):
            fields = [field.strip().lower() for field in stripped.partition(":")[2].split(",")]
            continue
        if not stripped.lower().startswith("dialogue:") or not fields:
            continue
        values = [value.strip() for value in stripped.partition(":")[2].split(",", len(fields) - 1)]
        if len(values) != len(fields):
            continue
        event = dict(zip(fields, values))
        try:
            start_match = ASS_TIMESTAMP.fullmatch(event["start"])
            end_match = ASS_TIMESTAMP.fullmatch(event["end"])
        except KeyError:
            continue
        if not start_match or not end_match or not event.get("text", "").strip():
            continue
        start = _milliseconds(
            "{}:{}:{}.{}".format(
                start_match.group("hours"),
                start_match.group("minutes"),
                start_match.group("seconds"),
                start_match.group("centiseconds"),
            )
        )
        end = _milliseconds(
            "{}:{}:{}.{}".format(
                end_match.group("hours"),
                end_match.group("minutes"),
                end_match.group("seconds"),
                end_match.group("centiseconds"),
            )
        )
        if end >= start:
            cues.append((start, end, _ass_text_to_srt(event["text"])))
    return _render_cues(cues) if cues else None


def _convert_tmplayer(lines: List[str]) -> Optional[str]:
    entries = []
    for line in lines:
        match = TMPLAYER_CUE.match(line)
        if match is None:
            continue
        entries.append((_milliseconds(match.group("start")), match.group("text").replace("|", "\n")))
    cues = []
    for index, (start, text) in enumerate(entries):
        end = entries[index + 1][0] if index + 1 < len(entries) else start + 2000
        if end >= start:
            cues.append((start, end, text))
    return _render_cues(cues) if cues else None


def _convert_mpl2(lines: List[str]) -> Optional[str]:
    cues = []
    for line in lines:
        match = MPL2_LINE.match(line)
        if match is None:
            continue
        start, end = int(match.group(1)) * 100, int(match.group(2)) * 100
        if end >= start and match.group(3).strip():
            cues.append((start, end, match.group(3).strip().replace("|", "\n")))
    return _render_cues(cues) if cues else None


def convert_subtitle_to_srt(subtitles: str, frame_rate: Optional[float] = None) -> Tuple[str, str]:
    content = subtitles.lstrip("\ufeff")
    lines = content.splitlines()
    if is_microdvd_subtitle(content):
        if frame_rate is None:
            raise ValueError("A video frame rate is required to convert MicroDVD subtitles")
        return "MicroDVD", convert_microdvd_to_srt(content, frame_rate)

    mpl2 = _convert_mpl2(lines)
    if mpl2 is not None:
        return "MPL2", mpl2

    if any(SRT_TIMESTAMP.search(line) for line in lines):
        cues = []
        index = 0
        while index < len(lines):
            match = SRT_TIMESTAMP.search(lines[index])
            if match is None:
                index += 1
                continue
            start, end = _milliseconds(match.group("start")), _milliseconds(match.group("end"))
            index += 1
            text = []
            while index < len(lines) and lines[index].strip():
                text.append(lines[index].strip())
                index += 1
            if end >= start and text:
                cues.append((start, end, "\n".join(text)))
        if cues:
            return "SubRip/WebVTT", _render_cues(cues)

    ass = _convert_ass(lines)
    if ass is not None:
        return "SubStation Alpha", ass

    timed = _convert_timed_blocks(lines)
    if timed is not None:
        return ("SubViewer" if any(line.strip().startswith("[") for line in lines) else "SBV"), timed

    tmplayer = _convert_tmplayer(lines)
    if tmplayer is not None:
        return "TMPlayer", tmplayer
    return "unknown", content


def remove_download_promo_cues(subtitles: str) -> Tuple[str, int]:
    cues: List[str] = []
    current_lines: List[str] = []
    removed = 0

    def retain_current_cue() -> None:
        nonlocal removed
        if not current_lines:
            return
        timestamp_index = next(
            (index for index, line in enumerate(current_lines) if SRT_TIMESTAMP.search(line)),
            None,
        )
        text = "\n".join(current_lines[timestamp_index + 1 :]) if timestamp_index is not None else ""
        if NAPIPROJEKT_URL.search(text) or (DOWNLOAD_WORD.search(text) and SUBTITLE_WORD.search(text)):
            removed += 1
        else:
            cues.append("\n".join(current_lines))
        current_lines.clear()

    for line in subtitles.splitlines():
        if line.strip():
            current_lines.append(line)
        else:
            retain_current_cue()
    retain_current_cue()

    if not removed:
        return subtitles, 0
    result = "\n\n".join(cues)
    if result and subtitles.endswith(("\n", "\r")):
        result += "\n"
    return result, removed
