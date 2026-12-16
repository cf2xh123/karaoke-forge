from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .models import LyricLine, LyricsDocument
from .pronunciation import (
    PronunciationLine,
    PronunciationUnit,
    contains_english_word,
    generate_pronunciation,
)
from .text import split_edge_whitespace
from .timecode import ass_clock


@dataclass(frozen=True)
class AssStyle:
    font: str = "Microsoft YaHei"
    font_size: int = 58
    text_color: str = "#FFFFFF"
    highlight_color: str = "#FFD54A"
    outline_color: str = "#111111"
    outline: float = 3.0
    shadow: float = 1.2
    margin_v: int = 72
    resolution: tuple[int, int] = (1920, 1080)
    show_translation: bool = True
    translation_font_size: int = 38
    translation_color: str = "#EAF4FF"
    translation_margin_v: int = 54
    show_upcoming_lyrics: bool = False
    show_countdown: bool = True
    countdown_gap_threshold: float = 8.0
    countdown_lead_in: float = 3.0
    karaoke_row_gap: int = 72
    karaoke_margin_h: int = 100
    show_pronunciation: bool = True
    auto_pronunciation: bool = True
    auto_english_pronunciation: bool = True
    pronunciation_font_size: int = 26
    pronunciation_color: str = "#FFFFFF"
    pronunciation_gap: int = 4


def document_auto_pronunciation(document: LyricsDocument, enabled: bool = True) -> bool:
    """Honor saved official-only readings when rendering or preparing a project."""
    return enabled and str(document.metadata.get("auto_pronunciation", "true")).strip().lower() not in {
        "false", "0", "no", "off",
    }


# A single eighth note, shared by libass and the browser preview. Using a path
# keeps the cue independent of the selected lyric font's musical glyphs.
COUNTDOWN_NOTE_DRAWING = (
    "m 14 1 l 17 1 b 18 5 24 6 24 13 b 24 16 23 18 21 20 "
    "b 23 12 19 11 17 11 l 17 24 b 17 28 13 31 8 31 "
    "b 3 31 1 28 3 25 b 5 22 10 20 14 22 l 14 1"
)
COUNTDOWN_NOTE_SVG_PATH = COUNTDOWN_NOTE_DRAWING.translate(str.maketrans("mlb", "MLC"))


def _pronunciation_clearance(style: AssStyle) -> float:
    """Keep reading and lyric outlines apart, including at larger font sizes."""

    reading_outline = max(1.0, min(style.outline, 2.0))
    return max(
        float(style.pronunciation_gap),
        style.font_size * 0.10,
        style.outline + reading_outline + 2.0,
    )


def _karaoke_upper_margin(style: AssStyle) -> int:
    row_gap = float(style.karaoke_row_gap)
    if style.show_pronunciation:
        row_gap = max(
            row_gap,
            style.pronunciation_font_size + _pronunciation_clearance(style) + 12.0,
        )
    return round(style.margin_v + style.font_size + row_gap)


def _countdown_note_drawing(height: int) -> str:
    return re.sub(
        r"\d+",
        lambda match: str(round(int(match.group()) * height / 34)),
        COUNTDOWN_NOTE_DRAWING,
    )


def _ass_color(value: str, alpha: int = 0) -> str:
    value = value.strip().lstrip("#")
    if len(value) == 3:
        value = "".join(char * 2 for char in value)
    if len(value) != 6:
        raise ValueError(f"Expected an RGB hex color, got: {value!r}")
    red, green, blue = value[0:2], value[2:4], value[4:6]
    return f"&H{alpha:02X}{blue}{green}{red}".upper()


def _escape_ass_text(value: str) -> str:
    return value.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}").replace("\n", r"\N")


def _line_pronunciation(
    line: LyricLine,
    *,
    auto_pronunciation: bool = True,
    auto_english_pronunciation: bool = True,
) -> PronunciationLine | None:
    if line.pronunciation_units:
        units = tuple(
            PronunciationUnit(
                source=unit.source,
                reading=unit.reading,
                start=unit.start,
                end=unit.end,
            )
            for unit in line.pronunciation_units
            if unit.reading.strip()
            and (auto_english_pronunciation or not contains_english_word(unit.source))
        )
        return PronunciationLine(units, separator="") if units else None
    if line.pronunciation:
        # Older projects can contain a whole-line katakana reading generated
        # before this switch existed. Suppress it when the source line is
        # English-only, while retaining whole-line Japanese readings.
        if (
            not auto_english_pronunciation
            and contains_english_word(line.text)
            and not any(
                "\u3040" <= char <= "\u30ff" or "\u3400" <= char <= "\u9fff" for char in line.text
            )
        ):
            return None
        return PronunciationLine(
            (
                PronunciationUnit(
                    source=line.text,
                    reading=line.pronunciation,
                    start=0,
                    end=len(line.text),
                ),
            ),
            separator="",
        )
    if not auto_pronunciation:
        return None
    return generate_pronunciation(
        line.text,
        include_english=auto_english_pronunciation,
    )


@lru_cache(maxsize=32)
def _load_measurement_font(font_name: str, font_size: int) -> Any | None:
    try:
        from PIL import ImageFont
    except ImportError:
        return None

    windows_fonts = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
    candidates = {
        "microsoft yahei": ("msyhbd.ttc", "msyh.ttc"),
        "arial": ("arialbd.ttf", "arial.ttf"),
    }.get(font_name.strip().lower(), ())
    for filename in candidates:
        path = windows_fonts / filename
        if path.is_file():
            try:
                # libass/ASS font sizes behave like points. At a 96-DPI
                # desktop, measuring at 72/96 of the style size matches the
                # rendered glyph advance closely.
                return ImageFont.truetype(str(path), max(1, round(font_size * 0.75)))
            except OSError:
                continue
    return None


def _fallback_text_width(text: str, font_size: int) -> float:
    width = 0.0
    for char in text:
        if char.isspace():
            factor = 0.2
        elif unicodedata.east_asian_width(char) in {"W", "F"}:
            factor = 0.75
        elif char.isupper():
            factor = 0.5
        elif char.islower() or char.isdigit():
            factor = 0.4
        else:
            factor = 0.25
        width += font_size * factor
    return width


def _text_width(text: str, style: AssStyle) -> float:
    font = _load_measurement_font(style.font, style.font_size)
    if font is not None:
        return float(font.getlength(text))
    return _fallback_text_width(text, style.font_size)


def _karaoke_scale(line: LyricLine, render_end: float | None) -> float:
    """Removing trailing silence must never speed up words that already fit."""
    assert line.start is not None
    if render_end is None or not line.tokens:
        return 1.0
    sung_end = max(token.end for token in line.tokens)
    if sung_end <= render_end + 0.01:
        return 1.0
    return max(0.01, render_end - line.start) / max(0.01, sung_end - line.start)


def _karaoke_text(line: LyricLine, scale: float) -> str:
    """Build ASS karaoke tags without collapsing pauses between tokens."""

    assert line.start is not None

    def rendered_time(value: float) -> float:
        return line.start + (value - line.start) * scale

    line_start_cs = round(line.start * 100)
    cursor_cs = 0
    parts: list[str] = []
    for token in line.tokens:
        token_start_cs = max(cursor_cs, round(rendered_time(token.start) * 100) - line_start_cs)
        token_end_cs = max(
            token_start_cs + 1,
            round(rendered_time(token.end) * 100) - line_start_cs,
        )
        gap_cs = token_start_cs - cursor_cs
        if gap_cs:
            # An empty \k syllable advances libass' karaoke clock while leaving
            # the visible text unchanged. Without it, every detected pause is
            # removed and all later words sweep progressively too early.
            parts.append(r"{\k" + str(gap_cs) + "}")
        leading, core, trailing = split_edge_whitespace(token.text)
        if leading:
            parts.append(r"{\k0}")
            parts.append(_escape_ass_text(leading))
        parts.append(r"{\kf" + str(token_end_cs - token_start_cs) + "}")
        parts.append(_escape_ass_text(core))
        if trailing:
            # Keep display spacing, but do not spend the sung word's duration
            # sweeping through invisible whitespace.
            parts.append(r"{\k0}")
            parts.append(_escape_ass_text(trailing))
        cursor_cs = token_end_cs
    return "".join(parts)


def _uses_estimated_words(line: LyricLine, word_timing: str | None) -> bool:
    """Recognize equal subdivisions left by a line-only import or failed refinement."""
    if not line.tokens:
        return True
    if word_timing not in {"synthetic", "audio-refined", "audio-forced"}:
        return False
    assert line.start is not None and line.end is not None
    step = (line.end - line.start) / len(line.tokens)
    return all(
        token.confidence is None
        and abs(token.start - (line.start + index * step)) <= 0.001
        and abs(token.end - (line.start + (index + 1) * step)) <= 0.001
        for index, token in enumerate(line.tokens)
    )


def _estimated_display_end(
    line: LyricLine,
    following: LyricLine | None,
    gap_threshold: float,
    word_timing: str | None = None,
) -> float:
    """Return the point after which the line should leave an instrumental gap.

    Source word timing normally gives us the real sung end. Plain line-timed LRC
    instead stretches a line to just before the next timestamp, including a long
    instrumental break. In that one recognisable case, cap the display using a
    conservative text-length estimate so the break can still be presented cleanly.
    """

    assert line.start is not None and line.end is not None
    end = line.end
    if following is None or following.start is None:
        return max(line.start + 0.01, end)

    next_start = following.start
    if line.tokens:
        token_end = min(end, max(token.end for token in line.tokens))
        if next_start - token_end >= gap_threshold:
            end = token_end
    fills_whole_interval = end >= next_start - 0.25
    if fills_whole_interval and _uses_estimated_words(line, word_timing):
        visible_characters = sum(not char.isspace() for char in line.text)
        estimated_duration = max(3.0, min(8.0, 1.5 + visible_characters * 0.42))
        inferred_end = min(end, line.start + estimated_duration)
        if next_start - inferred_end >= gap_threshold:
            end = inferred_end
    return max(line.start + 0.01, end)


def _display_timing(
    lines: list[LyricLine], gap_threshold: float, word_timing: str | None = None,
) -> tuple[list[float], dict[int, tuple[float, float]]]:
    """Shared row cutoffs and instrumental gaps for ASS and the native preview."""
    ends = []
    breaks = {}
    previous_end = 0.0
    for index, line in enumerate(lines):
        assert line.start is not None
        following = lines[index + 1] if index + 1 < len(lines) else None
        end = _estimated_display_end(line, following, gap_threshold, word_timing)
        if index + 2 < len(lines):
            successor = lines[index + 2]
            assert successor.start is not None
            end = max(line.start, min(end, successor.start))
        ends.append(end)
        if line.start - previous_end >= gap_threshold:
            breaks[index] = (previous_end, line.start)
        previous_end = max(previous_end, end)
    return ends, breaks


def _inactive_display_windows(
    lines: list[LyricLine],
    render_ends: list[float],
    break_before: dict[int, tuple[float, float]],
    index: int,
    lead_in: float,
) -> list[tuple[float, float]]:
    """Split an upcoming-line preview around a long instrumental break."""

    line = lines[index]
    assert line.start is not None
    previous = lines[index - 1] if index else None
    display_start = previous.start if previous is not None else line.start
    assert display_start is not None
    if index >= 2:
        # The target row may still be occupied by the lyric two places back
        # during an intentional two-line overlap. Do not draw the upcoming
        # preview on top of that active lyric.
        display_start = max(display_start, render_ends[index - 2])
    display_end = line.start

    after_break = break_before.get(index)
    windows: list[tuple[float, float]] = []
    if after_break is not None:
        # Keep the normal next-line preview while the preceding line is being
        # sung, clear it during the instrumental, then bring it back for the cue.
        if previous is not None:
            windows.append((display_start, min(render_ends[index - 1], line.start)))
        cue_start = max(after_break[0], line.start - lead_in)
        windows.append((cue_start, display_end))
    else:
        windows.append((display_start, display_end))
    return [(start, end) for start, end in windows if end >= start + 0.01]


def _pronunciation_source_timing(
    unit: PronunciationUnit,
    line: LyricLine,
) -> tuple[float, float] | None:
    """Map a pronunciation source span onto the matching lyric-token timing."""

    if not line.tokens:
        return None
    source_start = max(0, min(len(line.text), unit.start))
    source_end = max(
        source_start,
        min(len(line.text), unit.end or source_start + len(unit.source)),
    )
    if source_end <= source_start:
        return None

    mapped: list[tuple[float, float]] = []
    search_from = 0
    for token in line.tokens:
        character_start = line.text.find(token.text, search_from)
        if character_start < 0:
            # Generated display units normally concatenate back to line.text.
            # Keep a monotonic fallback for hand-edited projects that do not.
            character_start = search_from
        character_end = min(len(line.text), character_start + len(token.text))
        search_from = max(search_from, character_end)
        leading, core, _trailing = split_edge_whitespace(token.text)
        timed_start = min(character_end, character_start + len(leading))
        timed_end = min(character_end, timed_start + len(core))
        overlap_start = max(source_start, timed_start)
        overlap_end = min(source_end, timed_end)
        if overlap_end <= overlap_start or timed_end <= timed_start:
            continue
        duration = max(0.01, token.end - token.start)
        span = timed_end - timed_start
        mapped.append(
            (
                token.start + duration * (overlap_start - timed_start) / span,
                token.start + duration * (overlap_end - timed_start) / span,
            )
        )
    if not mapped:
        return None
    return mapped[0][0], mapped[-1][1]


def _pronunciation_position(
    line: LyricLine,
    unit: PronunciationUnit,
    row: int,
    style: AssStyle,
) -> tuple[float, float]:
    text = line.text
    start = max(0, min(len(text), unit.start))
    end = max(start, min(len(text), unit.end or start + len(unit.source)))
    total_width = _text_width(text, style)
    prefix_width = _text_width(text[:start], style)
    source_width = _text_width(text[start:end], style)
    width, height = style.resolution
    if row == 0:
        line_left = float(style.karaoke_margin_h)
        row_margin = _karaoke_upper_margin(style)
    else:
        line_left = width - style.karaoke_margin_h - total_width
        row_margin = style.margin_v
    x = line_left + prefix_width + (source_width / 2)
    y = height - row_margin - style.font_size - _pronunciation_clearance(style)
    return max(10.0, min(width - 10.0, x)), max(10.0, y)


def _countdown_position(
    line: LyricLine,
    pronunciation: PronunciationLine | None,
    row: int,
    style: AssStyle,
    badge_width: int,
    badge_height: int,
) -> tuple[float, float]:
    """Place the cue above the actual upcoming KTV row and its reading."""

    width, height = style.resolution
    available_width = max(1.0, width - 2.0 * style.karaoke_margin_h)
    line_width = min(available_width, max(float(style.font_size), _text_width(line.text, style)))
    if row == 0:
        x = style.karaoke_margin_h + line_width / 2.0
        row_margin = _karaoke_upper_margin(style)
    else:
        x = width - style.karaoke_margin_h - line_width / 2.0
        row_margin = style.margin_v

    lyric_top = height - row_margin - style.font_size
    has_reading = pronunciation is not None and any(
        unit.reading.strip() for unit in pronunciation.units
    )
    if has_reading:
        lyric_top -= _pronunciation_clearance(style) + style.pronunciation_font_size
    cue_gap = max(12, round(style.font_size * 0.22))
    y = lyric_top - cue_gap - badge_height / 2.0

    half_width = badge_width / 2.0
    half_height = badge_height / 2.0
    x = max(half_width + 20.0, min(width - half_width - 20.0, x))
    y = max(half_height + 20.0, min(height - half_height - 20.0, y))
    return x, y


def _pronunciation_karaoke(
    unit: PronunciationUnit,
    line: LyricLine,
    style: AssStyle,
    scale: float,
) -> str:
    assert line.start is not None and line.end is not None
    text = line.text
    start = max(0, min(len(text), unit.start))
    end = max(start, min(len(text), unit.end or start + len(unit.source)))
    source_timing = _pronunciation_source_timing(unit, line)
    if source_timing is not None:
        line_start_cs = round(line.start * 100)
        onset, stop = (line.start + (value - line.start) * scale for value in source_timing)
        source_start_cs = max(0, round(onset * 100) - line_start_cs)
        source_end_cs = max(source_start_cs + 1, round(stop * 100) - line_start_cs)
        delay = source_start_cs
        sweep = source_end_cs - source_start_cs
    else:
        total_width = max(1.0, _text_width(text, style))
        start_ratio = _text_width(text[:start], style) / total_width
        end_ratio = _text_width(text[:end], style) / total_width
        total_duration = max(0.01, (line.end - line.start) * scale)
        delay = max(0, round(total_duration * start_ratio * 100))
        sweep = max(1, round(total_duration * max(0.01, end_ratio - start_ratio) * 100))
    delay_tag = r"{\k" + str(delay) + "}" if delay else ""
    return delay_tag + r"{\kf" + str(sweep) + "}" + _escape_ass_text(unit.reading)


def write_ass(document: LyricsDocument, style: AssStyle | None = None) -> str:
    document.require_timed()
    # Timed blank rows are useful editor/interchange markers, but they must not
    # consume a KTV row, flip upper/lower parity, or create empty ASS events.
    lines = [line for line in document.visible_lines if line.text.strip()]
    style = style or AssStyle()
    width, height = style.resolution
    primary = _ass_color(style.highlight_color)
    secondary = _ass_color(style.text_color)
    outline = _ass_color(style.outline_color)
    translation = _ass_color(style.translation_color)
    pronunciation_color = _ass_color(style.pronunciation_color)
    countdown_muted = _ass_color(style.text_color, alpha=0xAA)
    upper_margin = _karaoke_upper_margin(style)
    pronunciation_outline = max(1.0, min(style.outline, 2.0))
    countdown_height = max(34, round(style.font_size * 0.72))
    countdown_note_width = round(countdown_height * 26 / 34)
    countdown_spacing = max(12, round(countdown_height * 0.38))
    countdown_width = countdown_note_width * 3 + countdown_spacing * 2
    countdown_drawing = _countdown_note_drawing(countdown_height)
    gap_threshold = max(1.0, float(style.countdown_gap_threshold))
    lead_in = max(0.5, float(style.countdown_lead_in))
    render_ends, break_before = _display_timing(
        lines, gap_threshold, document.metadata.get("word_timing")
    )

    waiting_windows = [
        _inactive_display_windows(lines, render_ends, break_before, index, lead_in)
        if style.show_upcoming_lyrics else []
        for index in range(len(lines))
    ]

    pronunciations = [
        (
            _line_pronunciation(
                line,
                auto_pronunciation=document_auto_pronunciation(document, style.auto_pronunciation),
                auto_english_pronunciation=style.auto_english_pronunciation,
            )
            if style.show_pronunciation
            else None
        )
        for line in lines
    ]

    header = f"""[Script Info]
; Generated by Karaoke Forge
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Karaoke,{style.font},{style.font_size},{primary},{secondary},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{style.outline},{style.shadow},1,{style.karaoke_margin_h},{style.karaoke_margin_h},{upper_margin},1
Style: KaraokeLower,{style.font},{style.font_size},{primary},{secondary},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{style.outline},{style.shadow},3,{style.karaoke_margin_h},{style.karaoke_margin_h},{style.margin_v},1
Style: KaraokeInactive,{style.font},{style.font_size},{secondary},{secondary},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{style.outline},{style.shadow},1,{style.karaoke_margin_h},{style.karaoke_margin_h},{upper_margin},1
Style: KaraokeLowerInactive,{style.font},{style.font_size},{secondary},{secondary},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{style.outline},{style.shadow},3,{style.karaoke_margin_h},{style.karaoke_margin_h},{style.margin_v},1
Style: Pronunciation,{style.font},{style.pronunciation_font_size},{primary},{pronunciation_color},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{pronunciation_outline},{style.shadow},2,0,0,0,1
Style: PronunciationInactive,{style.font},{style.pronunciation_font_size},{pronunciation_color},{pronunciation_color},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{pronunciation_outline},{style.shadow},2,0,0,0,1
Style: Translation,{style.font},{style.translation_font_size},{translation},{translation},{outline},&H80000000,-1,0,0,0,100,100,0,0,1,{style.outline},{style.shadow},8,60,60,{style.translation_margin_v},1
Style: Countdown,{style.font},1,{primary},{primary},{outline},&H80000000,0,0,0,0,100,100,0,0,1,1.2,0,7,0,0,0,1
Style: CountdownInactive,{style.font},1,{countdown_muted},{countdown_muted},{outline},&H80000000,0,0,0,0,100,100,0,0,1,1,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []

    # Upcoming lyrics are opt-in. By default only actual sung intervals contain
    # lyric text, regardless of the threshold used for countdown notes.
    # Optional previews end exactly at the singing boundary without fading out
    # and back in, so switching karaoke layers cannot flash the same line blank.
    for index, line in enumerate(lines):
        assert line.start is not None and line.end is not None
        row = index % 2
        inactive_style = "KaraokeInactive" if row == 0 else "KaraokeLowerInactive"
        pronunciation = pronunciations[index]
        for display_start, display_end in waiting_windows[index]:
            # The upcoming lyric stays visible while the notes disappear at
            # the singing boundary; fading both events would flash it blank.
            fade_out = 0 if display_end == line.start else 180
            events.append(
                "Dialogue: 0,"
                f"{ass_clock(display_start)},{ass_clock(display_end)},"
                f"{inactive_style},,0,0,0,,"
                f"{{\\fad(120,{fade_out})}}{_escape_ass_text(line.text)}"
            )
            if pronunciation is not None:
                for unit in pronunciation.units:
                    if not unit.reading.strip():
                        continue
                    x, y = _pronunciation_position(line, unit, row, style)
                    events.append(
                        "Dialogue: 0,"
                        f"{ass_clock(display_start)},{ass_clock(display_end)},"
                        "PronunciationInactive,,0,0,0,,"
                        f"{{\\an2\\pos({x:.1f},{y:.1f})\\fad(120,{fade_out})}}"
                        f"{_escape_ass_text(unit.reading)}"
                    )

    if style.show_countdown:
        for index, (gap_start, line_start) in break_before.items():
            cue_start = max(gap_start, line_start - lead_in)
            cue_duration = line_start - cue_start
            if cue_duration < 0.03:
                continue
            target_line = lines[index]
            target_row = index % 2
            countdown_x, countdown_y = _countdown_position(
                target_line,
                pronunciations[index],
                target_row,
                style,
                countdown_width,
                countdown_height,
            )
            stage_duration = cue_duration / 3
            for note in range(3):
                start = cue_start + note * stage_duration
                note_left = (
                    countdown_x
                    - countdown_width / 2.0
                    + note * (countdown_note_width + countdown_spacing)
                )
                note_top = countdown_y - countdown_height / 2.0
                position = f"\\an7\\pos({note_left:.1f},{note_top:.1f})"
                if note:
                    events.append(
                        "Dialogue: 4,"
                        f"{ass_clock(cue_start)},{ass_clock(start)},CountdownInactive,,0,0,0,,"
                        f"{{{position}\\p1}}{countdown_drawing}"
                    )
                # Each activated note stays filled until the exact singing
                # boundary. No per-second fade/restart of the earlier notes.
                events.append(
                    "Dialogue: 5,"
                    f"{ass_clock(start)},{ass_clock(line_start)},Countdown,,0,0,0,,"
                    f"{{{position}\\3c{primary}\\bord1.2\\blur0.3"
                    "\\t(0,100,\\bord2)\\t(100,260,\\bord1.2)\\p1}"
                    f"{countdown_drawing}"
                )

    for index, line in enumerate(lines):
        assert line.start is not None and line.end is not None
        render_end = render_ends[index]
        if render_end < line.start + 0.01:
            continue
        if style.show_translation and line.translation:
            translation_end = render_end
            if index + 1 < len(lines):
                assert lines[index + 1].start is not None
                translation_end = min(translation_end, lines[index + 1].start)
            if translation_end >= line.start + 0.01:
                events.append(
                    "Dialogue: 3,"
                    f"{ass_clock(line.start)},{ass_clock(translation_end)},"
                    f"Translation,,0,0,0,,{{\\fad(120,180)}}"
                    f"{_escape_ass_text(line.translation)}"
                )
        scale = _karaoke_scale(line, render_end)
        if line.tokens:
            lyric_text = _karaoke_text(line, scale)
        else:
            lyric_text = _escape_ass_text(line.text)
        karaoke_style = "Karaoke" if index % 2 == 0 else "KaraokeLower"
        continues_preview = any(end == line.start for _, end in waiting_windows[index])
        fade_in = 0 if index in break_before or continues_preview else 120
        events.append(
            "Dialogue: 1,"
            f"{ass_clock(line.start)},{ass_clock(render_end)},"
            f"{karaoke_style},,0,0,0,,{{\\fad({fade_in},180)}}{lyric_text}"
        )
        pronunciation = pronunciations[index]
        if pronunciation is not None:
            row = index % 2
            for unit in pronunciation.units:
                if not unit.reading.strip():
                    continue
                x, y = _pronunciation_position(line, unit, row, style)
                events.append(
                    "Dialogue: 2,"
                    f"{ass_clock(line.start)},{ass_clock(render_end)},"
                    "Pronunciation,,0,0,0,,"
                    f"{{\\an2\\pos({x:.1f},{y:.1f})\\fad({fade_in},180)}}"
                    f"{_pronunciation_karaoke(unit, line, style, scale)}"
                )
    return header + "\n".join(events) + "\n"
