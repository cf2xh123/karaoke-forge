from __future__ import annotations

import copy
import html
import json
from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from itertools import pairwise
from math import isfinite
from typing import Any

from .formats import parse_json
from .models import KaraokeToken, LyricLine, LyricsDocument, PronunciationSpan
from .pronunciation import generate_pronunciation
from .text import alignment_key, split_display_units, split_edge_whitespace

LINE_STATUS_VISIBLE = "显示"
LINE_STATUS_HIDDEN = "隐藏"
LINE_STATUS_DELETED = "删除"
LINE_STATUSES = (LINE_STATUS_VISIBLE, LINE_STATUS_HIDDEN, LINE_STATUS_DELETED)


def document_from_payload(payload: dict[str, Any]) -> LyricsDocument:
    return parse_json(json.dumps(payload, ensure_ascii=False))


def document_to_editor_rows(document: LyricsDocument) -> list[list[object]]:
    return [
        [
            index,
            LINE_STATUS_HIDDEN if line.hidden else LINE_STATUS_VISIBLE,
            line.start,
            line.end,
            line.text,
            line.translation or "",
        ]
        for index, line in enumerate(document.lines, 1)
    ]


def _table_rows(value: object) -> list[list[object]]:
    if value is None:
        return []
    if isinstance(value, dict) and isinstance(value.get("data"), list):
        value = value["data"]
    if hasattr(value, "values") and hasattr(value.values, "tolist"):
        return list(value.values.tolist())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [list(row) for row in value if isinstance(row, Sequence)]
    raise ValueError("编辑表格格式无效，请重新载入歌词项目。")


def _optional_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _synthetic_tokens(text: str, start: float, end: float) -> list[KaraokeToken]:
    units = split_display_units(text)
    if not units:
        return []
    duration = max(0.01, end - start)
    weights = [max(1, len(unit.key)) for unit in units]
    total = sum(weights)
    cursor = start
    tokens: list[KaraokeToken] = []
    remaining_duration = duration
    remaining_weight = total
    for index, (unit, weight) in enumerate(zip(units, weights)):
        if index + 1 == len(units):
            token_end = end
        else:
            token_end = cursor + remaining_duration * weight / remaining_weight
        tokens.append(KaraokeToken(unit.text, cursor, token_end))
        remaining_duration = max(0.01, end - token_end)
        remaining_weight -= weight
        cursor = token_end
    return tokens


def _retime_existing_tokens(
    tokens: Iterable[KaraokeToken],
    old_start: float,
    old_end: float,
    new_start: float,
    new_end: float,
) -> list[KaraokeToken]:
    old_duration = max(0.01, old_end - old_start)
    new_duration = max(0.01, new_end - new_start)
    result: list[KaraokeToken] = []
    for token in tokens:
        relative_start = (token.start - old_start) / old_duration
        relative_end = (token.end - old_start) / old_duration
        result.append(
            KaraokeToken(
                text=token.text,
                start=new_start + max(0.0, relative_start) * new_duration,
                end=new_start + min(1.0, max(relative_start, relative_end)) * new_duration,
                confidence=token.confidence,
            )
        )
    return result


def apply_editor_rows(
    document: LyricsDocument,
    table: object,
) -> LyricsDocument:
    """Apply line edits while keeping all per-line fields together."""

    rows = _table_rows(table)
    source_by_id = {index: line for index, line in enumerate(document.lines, 1)}
    edited_lines: list[LyricLine] = []
    generated_timing = False

    for position, row in enumerate(rows, 1):
        padded = [*row, None, None, None, None, None, None][:6]
        try:
            line_id = int(float(padded[0])) if padded[0] not in (None, "") else position
        except (TypeError, ValueError):
            line_id = position
        status = str(padded[1] or LINE_STATUS_VISIBLE).strip()
        if status not in LINE_STATUSES:
            raise ValueError(f"第 {position} 行状态无效：{status}")
        if status == LINE_STATUS_DELETED:
            continue

        source = source_by_id.get(line_id)
        text = str(padded[4] or "").strip()
        source_is_blank = source is not None and not source.text.strip()
        if not text and not source_is_blank:
            raise ValueError(
                f"第 {position} 行原文已清空；请选中该行并点击“🗑 删除”，或撤销文字修改。"
            )
        translation = str(padded[5] or "").strip() or None
        start = _optional_float(padded[2])
        end = _optional_float(padded[3])
        if (start is None) != (end is None):
            raise ValueError(f"第 {position} 行的开始和结束时间必须同时填写。")
        if start is not None and end is not None and end <= start:
            raise ValueError(f"第 {position} 行结束时间必须晚于开始时间。")

        text_changed = source is None or source.text != text
        if start is not None and end is not None:
            if source_is_blank and not text:
                # Timed blank lines are intentional interludes in several public
                # lyric formats.  Keep the line and its timing without inventing
                # word timing for text that does not exist.
                tokens = []
            elif (
                source is not None
                and not text_changed
                and source.tokens
                and source.start is not None
                and source.end is not None
            ):
                if start == source.start and end == source.end:
                    tokens = copy.deepcopy(source.tokens)
                else:
                    tokens = _retime_existing_tokens(
                        source.tokens,
                        source.start,
                        source.end,
                        start,
                        end,
                    )
            else:
                tokens = _synthetic_tokens(text, start, end)
                generated_timing = True
        else:
            tokens = []

        edited_lines.append(
            LyricLine(
                text=text,
                start=start,
                end=end,
                tokens=tokens,
                translation=translation,
                pronunciation=None if text_changed else (source.pronunciation if source else None),
                pronunciation_units=(
                    []
                    if text_changed
                    else copy.deepcopy(source.pronunciation_units if source else [])
                ),
                hidden=status == LINE_STATUS_HIDDEN,
            )
        )

    if not edited_lines:
        raise ValueError("编辑结果中没有歌词行。")
    metadata = dict(document.metadata)
    if generated_timing:
        metadata["word_timing"] = "synthetic"
    return LyricsDocument(
        lines=edited_lines,
        metadata=metadata,
        source_format="json",
    )


def pronunciation_to_editor_rows(
    line: LyricLine,
    *,
    auto_pronunciation: bool = True,
    auto_english_pronunciation: bool = True,
) -> list[list[object]]:
    units: Iterable[object]
    if line.pronunciation_units:
        units = line.pronunciation_units
    elif line.pronunciation:
        units = ()
    elif auto_pronunciation:
        generated = generate_pronunciation(
            line.text,
            include_english=auto_english_pronunciation,
        )
        units = generated.units if generated else ()
    else:
        units = ()
    return [
        [unit.source, unit.reading, unit.start, unit.end]
        for unit in units
        if str(unit.reading).strip()
    ]


def apply_pronunciation_rows(
    document: LyricsDocument,
    line_number: int,
    table: object,
    whole_line: str | None = None,
) -> LyricsDocument:
    result = copy.deepcopy(document)
    index = int(line_number) - 1
    if index < 0 or index >= len(result.lines):
        raise ValueError("请选择有效的歌词行号。")
    line = result.lines[index]
    spans: list[PronunciationSpan] = []
    for row_number, row in enumerate(_table_rows(table), 1):
        padded = [*row, None, None, None][:4]
        reading = str(padded[1] or "").strip()
        if not reading:
            continue
        try:
            start = int(float(padded[2]))
            end = int(float(padded[3]))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"逐词注音第 {row_number} 行缺少有效字符范围。") from exc
        if start < 0 or end <= start or end > len(line.text):
            raise ValueError(f"逐词注音第 {row_number} 行范围 {start}:{end} 超出原文长度。")
        spans.append(
            PronunciationSpan(
                source=line.text[start:end],
                reading=reading,
                start=start,
                end=end,
            )
        )
    spans.sort(key=lambda unit: (unit.start, unit.end))
    for left, right in pairwise(spans):
        if right.start < left.end:
            raise ValueError("逐词注音的字符范围不能重叠。")
    line.pronunciation = (whole_line or "").strip() or None
    line.pronunciation_units = spans
    return result


def token_timing_to_json(line: LyricLine) -> str:
    tokens = line.tokens
    if not tokens and line.start is not None and line.end is not None:
        tokens = _synthetic_tokens(line.text, line.start, line.end)
    return json.dumps(
        [
            {
                "text": token.text,
                # Keep untouched tokens bit-for-bit stable when another token is
                # edited or removed. Formatting belongs in the visible labels.
                "start": token.start,
                "end": token.end,
            }
            for token in tokens
        ],
        ensure_ascii=False,
    )


def _remap_pronunciation_after_text_edit(
    line: LyricLine,
    old_text: str,
    new_text: str,
) -> None:
    if old_text == new_text:
        return
    equal_ranges = [
        (old_start, old_end, new_start)
        for tag, old_start, old_end, new_start, _new_end in SequenceMatcher(
            None,
            old_text,
            new_text,
            autojunk=False,
        ).get_opcodes()
        if tag == "equal"
    ]
    remapped: list[PronunciationSpan] = []
    for span in line.pronunciation_units:
        for old_start, old_end, new_start in equal_ranges:
            if span.start < old_start or span.end > old_end:
                continue
            shift = new_start - old_start
            start = span.start + shift
            end = span.end + shift
            remapped.append(
                PronunciationSpan(
                    source=new_text[start:end],
                    reading=span.reading,
                    start=start,
                    end=end,
                )
            )
            break
    line.pronunciation_units = remapped
    if "".join(old_text.split()) != "".join(new_text.split()):
        line.pronunciation = None


def apply_token_timing(
    document: LyricsDocument,
    table: object,
    line_number: int,
    token_timing_json: str,
) -> LyricsDocument:
    """Apply a visually edited per-token timeline to one lyric line."""

    result = apply_editor_rows(document, table)
    index = int(line_number) - 1
    if index < 0 or index >= len(result.lines):
        raise ValueError(f"行号应在 1 到 {len(result.lines)} 之间。")
    line = result.lines[index]
    try:
        entries = json.loads(token_timing_json or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError("逐词时间数据无效，请重新载入当前行。") from exc
    if not isinstance(entries, list) or not entries:
        raise ValueError("当前行没有可保存的逐词时间。")

    source_tokens = line.tokens
    if not source_tokens and line.start is not None and line.end is not None:
        source_tokens = _synthetic_tokens(line.text, line.start, line.end)

    def same_timing(submitted: KaraokeToken, source: KaraokeToken) -> bool:
        return (
            abs(submitted.start - source.start) <= 1e-9 and abs(submitted.end - source.end) <= 1e-9
        )

    source_pairs = [
        (left, right) for left, right in pairwise(source_tokens) if right.start < left.end - 0.001
    ]

    def was_existing_overlap(left: KaraokeToken, right: KaraokeToken) -> bool:
        """Allow an untouched source overlap while still rejecting a new one."""

        return any(
            same_timing(left, source_left) and same_timing(right, source_right)
            for source_left, source_right in source_pairs
        )

    tokens: list[KaraokeToken] = []
    for position, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise TypeError(f"第 {position} 个词的时间数据无效。")
        text = str(entry.get("text") or "")
        if not text:
            raise ValueError(f"第 {position} 个词的文本为空。")
        try:
            start = float(entry["start"])
            end = float(entry["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"第 {position} 个词缺少有效开始/结束时间。") from exc
        if end <= start:
            raise ValueError(f"第 {position} 个词结束时间必须晚于开始时间。")
        token = KaraokeToken(text=text, start=start, end=end)
        if (
            tokens
            and start < tokens[-1].end - 0.001
            and not was_existing_overlap(tokens[-1], token)
        ):
            raise ValueError(f"第 {position} 个词与前一个词的时间发生重叠。")
        tokens.append(token)

    old_text = line.text
    new_text = "".join(token.text for token in tokens)
    timing_unchanged = len(tokens) == len(source_tokens) and all(
        same_timing(token, source) for token, source in zip(tokens, source_tokens)
    )
    _remap_pronunciation_after_text_edit(line, old_text, new_text)
    line.tokens = tokens
    line.text = new_text
    # Text edits must keep intentional leading/trailing space in the line's
    # interval. Only a changed token timeline should redefine its boundaries.
    if not timing_unchanged:
        line.start = tokens[0].start
        line.end = tokens[-1].end
    result.metadata["word_timing"] = "manual"
    return result


def _metadata_boolean(
    document: LyricsDocument,
    key: str,
    *,
    default: bool,
) -> bool:
    value = str(document.metadata.get(key, "")).strip().lower()
    if not value:
        return default
    return value not in {"0", "false", "no", "off"}


def document_pronunciation_to_editor_rows(
    document: LyricsDocument,
    line: LyricLine,
) -> list[list[object]]:
    """Respect the pronunciation policy persisted with an editor project."""

    return pronunciation_to_editor_rows(
        line,
        auto_pronunciation=_metadata_boolean(
            document,
            "auto_pronunciation",
            default=True,
        ),
        auto_english_pronunciation=_metadata_boolean(
            document,
            "auto_english_pronunciation",
            default=True,
        ),
    )


def nudge_editor_line_timing(
    document: LyricsDocument,
    table: object,
    line_number: int,
    *,
    start_delta: float = 0.0,
    end_delta: float = 0.0,
    ripple_following: bool = True,
    minimum_gap: float = 0.02,
) -> LyricsDocument:
    """Nudge one line edge without shifting already-correct interior tokens."""

    current = apply_editor_rows(document, table)
    index = int(line_number) - 1
    if index < 0 or index >= len(current.lines):
        raise ValueError(f"行号应在 1 到 {len(current.lines)} 之间。")
    line = current.lines[index]
    if line.start is None or line.end is None:
        raise ValueError("当前歌词行没有完整时间，无法微调。")
    previous_end = line.end
    new_start = max(0.0, line.start + float(start_delta))
    new_end = line.end + float(end_delta)
    if new_end <= new_start:
        raise ValueError("微调后结束时间必须晚于开始时间。")
    if line.tokens:
        if new_start >= line.tokens[0].end:
            raise ValueError("微调后句首会越过第一个词的结束时间。")
        if new_end <= line.tokens[-1].start:
            raise ValueError("微调后句尾会越过最后一个词的开始时间。")
        line.tokens[0].start = new_start
        line.tokens[-1].end = new_end
    line.start = new_start
    line.end = new_end
    if ripple_following and new_end > previous_end:
        ripple_following_line_timing(
            current,
            line_number,
            previous_end=previous_end,
            minimum_gap=minimum_gap,
        )
    current.metadata["word_timing"] = "manual"
    return current


def _shift_line_timing(line: LyricLine, offset: float) -> None:
    """Move one complete line without changing any duration or relative token timing."""

    if line.start is None or line.end is None:
        return
    line.start += offset
    line.end += offset
    for token in line.tokens:
        token.start += offset
        token.end += offset


def _ripple_candidate(line: LyricLine) -> bool:
    return line.start is not None and line.end is not None


def _global_timeline_candidate(line: LyricLine) -> bool:
    return bool(not line.hidden and line.text.strip() and _ripple_candidate(line))


def align_editor_to_playhead(
    document: LyricsDocument,
    line_number: int,
    seconds: float,
    *,
    scope: str = "line",
) -> float:
    """Move a timed range in place, anchoring the selected line's first sung word.

    Check the entire move before changing anything. Unlike a numeric nudge, a
    clipped move would silently leave the word away from the chosen playhead.
    """
    index = line_number - 1
    if not 0 <= index < len(document.lines):
        raise ValueError("请先选择要对齐的歌词行。")
    if scope not in {"line", "following", "song"}:
        raise ValueError("请选择要平移的歌词范围。")
    line = document.lines[index]
    if not line.is_timed or not alignment_key(line.text):
        raise ValueError("请选择有完整时间的非空歌词行。")
    # Line-only sources display synthetic words starting at the line boundary.
    anchor = next(
        (token.start for token in line.tokens if alignment_key(token.text)),
        None if line.tokens else line.start,
    )
    if anchor is None or not isfinite(anchor) or not isfinite(seconds) or seconds < 0:
        raise ValueError("首词起点或播放头时间无效。")
    offset = seconds - anchor
    if abs(offset) <= 1e-9:
        return 0.0

    first = 0 if scope == "song" else index
    stop = index + 1 if scope == "line" else len(document.lines)
    moving = document.lines[first:stop]
    if not all(row.is_timed for row in moving):
        raise ValueError("所选范围中有歌词缺少时间，请先补全时间或缩小范围。")

    # Include intentional padding, hidden cues and word times outside the line.
    def start(row: LyricLine) -> float:
        assert row.start is not None
        return min([row.start, *(token.start for token in row.tokens)])

    def end(row: LyricLine) -> float:
        assert row.end is not None
        return max([row.end, *(token.end for token in row.tokens)])

    if offset < 0:
        earliest = min(map(start, moving))
        if earliest + offset < -1e-9:
            raise ValueError("平移后会早于 0 秒，请将播放头后移或缩小范围。")
        offset = max(offset, -earliest)  # Suppress negative floating-point residue at zero.
        if any(
            end(row) > earliest + offset + 1e-9 for row in document.lines[:first] if row.is_timed
        ):
            raise ValueError("平移后会与前面的歌词重叠，请将播放头后移或选择整首。")
    elif stop < len(document.lines):
        latest = end(line) + offset
        if any(start(row) < latest - 1e-9 for row in document.lines[stop:] if row.is_timed):
            raise ValueError("平移后会与后面的歌词重叠，请选择“当前句及之后”。")
    for row in moving:
        _shift_line_timing(row, offset)
    document.metadata["word_timing"] = "manual"
    return offset


def ripple_following_line_timing(
    document: LyricsDocument,
    line_number: int,
    *,
    previous_end: float | None = None,
    minimum_gap: float = 0.02,
) -> tuple[int, ...]:
    """Push only the following lines newly reached by an extended lyric boundary."""

    index = int(line_number) - 1
    if index < 0 or index >= len(document.lines):
        raise ValueError(f"行号应在 1 到 {len(document.lines)} 之间。")
    current = document.lines[index]
    if current.end is None:
        return ()
    original_previous_end = current.end if previous_end is None else float(previous_end)
    shifted_previous_end = current.end
    gap = max(0.0, float(minimum_gap))
    shifted_lines: list[int] = []
    for candidate_index in range(index + 1, len(document.lines)):
        candidate = document.lines[candidate_index]
        if not _ripple_candidate(candidate):
            continue
        assert candidate.start is not None and candidate.end is not None
        original_start = candidate.start
        original_end = candidate.end
        # Preserve any overlap that already existed before this edit. Only the
        # newly introduced part of the intrusion travels down the timeline.
        preserved_boundary = max(original_start, original_previous_end + gap)
        shift = shifted_previous_end + gap - preserved_boundary
        if shift <= 1e-9:
            break
        _shift_line_timing(candidate, shift)
        shifted_lines.append(candidate_index + 1)
        assert candidate.end is not None
        shifted_previous_end = candidate.end
        original_previous_end = original_end
    if shifted_lines:
        document.metadata["word_timing"] = "manual"
    return tuple(shifted_lines)


def shift_editor_timeline(
    document: LyricsDocument,
    table: object,
    offset: float,
    *,
    start_line: int = 1,
) -> tuple[LyricsDocument, float]:
    """Shift the whole song, or the current suffix, while preserving token spacing."""

    current = apply_editor_rows(document, table)
    first_index = int(start_line) - 1
    if first_index < 0 or first_index >= len(current.lines):
        raise ValueError(f"行号应在 1 到 {len(current.lines)} 之间。")
    timed = [
        line
        for line in current.lines[first_index:]
        if line.start is not None and line.end is not None
    ]
    if not timed:
        raise ValueError("所选范围没有可平移的完整时间轴。")
    requested = float(offset)
    earliest = min(line.start for line in timed if line.start is not None)
    applied = max(requested, -earliest)
    if abs(applied) <= 1e-12:
        return current, 0.0
    for line in timed:
        _shift_line_timing(line, applied)
    current.metadata["word_timing"] = "manual"
    return current, applied


def _line_ruby_html(
    line: LyricLine,
    *,
    auto_pronunciation: bool,
    auto_english_pronunciation: bool,
) -> str:
    units = pronunciation_to_editor_rows(
        line,
        auto_pronunciation=auto_pronunciation,
        auto_english_pronunciation=auto_english_pronunciation,
    )
    if not units and line.pronunciation:
        units = [[line.text, line.pronunciation, 0, len(line.text)]]
    parts: list[str] = []
    cursor = 0
    for _source, reading, start_value, end_value in units:
        start, end = int(start_value), int(end_value)
        parts.append(html.escape(line.text[cursor:start]))
        parts.append(
            '<ruby class="kf-lyric-ruby" '
            'style="color:inherit !important;text-decoration-color:inherit !important;">'
            '<span class="kf-lyric-source" style="color:inherit !important;">'
            f"{html.escape(line.text[start:end])}</span>"
            '<rt style="color:inherit !important;opacity:.88;">'
            f"{html.escape(str(reading))}</rt></ruby>"
        )
        cursor = end
    parts.append(html.escape(line.text[cursor:]))
    return "".join(parts)


def editor_token_timeline_html(document: LyricsDocument, line_number: int) -> str:
    index = int(line_number) - 1
    if index < 0 or index >= len(document.lines):
        return '<div class="kf-tip">请选择有效的歌词行。</div>'
    line = document.lines[index]
    if line.start is None or line.end is None:
        return '<div class="kf-tip">当前行没有完整时间，无法显示逐词时间条。</div>'
    tokens = line.tokens or _synthetic_tokens(line.text, line.start, line.end)
    if not tokens:
        return '<div class="kf-tip">当前行没有可调整的词语。</div>'

    clip_start = max(0.0, line.start - 1.0)
    clip_end = line.end + 1.0
    duration = max(0.01, clip_end - clip_start)
    minimum_width = max(760, len(tokens) * 76)

    blocks: list[str] = []
    for token_index, token in enumerate(tokens):
        start = token.start
        end = token.end
        left = (start - clip_start) / duration * 100
        width = max(0.35, (end - start) / duration * 100)
        blocks.append(
            '<div class="kf-token-block" role="button" tabindex="0" '
            f'data-token-index="{token_index}" '
            f'data-token="{html.escape(token.text, quote=True)}" '
            f'data-start="{start!r}" data-end="{end!r}" '
            f'style="left:{left:.5f}%;width:{width:.5f}%;" '
            'title="点击空白处试听；可直接修改文字；清空后保存即可删除">'
            '<input class="kf-token-text" type="text" '
            f'value="{html.escape(token.text, quote=True)}" '
            f'aria-label="第 {token_index + 1} 个词的文字" placeholder="删除" '
            'title="直接修改；清空后保存即可删除这个词，其他词时间不变">'
            f'<span class="kf-token-time">{start:.2f}–{end:.2f}s</span>'
            "</div>"
        )

    handles: list[str] = []
    for token_index, token in enumerate(tokens):
        for edge_index, (edge, value) in enumerate((("start", token.start), ("end", token.end))):
            boundary_index = token_index * 2 + edge_index
            edge_label = "开始" if edge == "start" else "结束"
            handles.append(
                '<input class="kf-token-boundary" type="range" '
                f'data-boundary-index="{boundary_index}" '
                f'data-token-index="{token_index}" data-edge="{edge}" '
                f'min="{clip_start:.3f}" max="{clip_end:.3f}" step="0.01" '
                f'value="{value!r}" '
                f'aria-label="第 {token_index + 1} 个词{edge_label}时间">'
            )

    return (
        '<div class="kf-token-editor" '
        f'data-line-number="{int(line_number)}" '
        f'data-line-start="{line.start:.3f}" data-line-end="{line.end:.3f}" '
        f'data-clip-start="{clip_start:.3f}" data-clip-end="{clip_end:.3f}">'
        '<div class="kf-token-toolbar"><div class="kf-token-help"><b>逐词时间：</b>'
        "直接修改词块文字；右键词块可立即移除，其他词时间不变。"
        "点击词块空白处可试听，拖动黄色竖线调整词块；拖动红线可跳到对应时间；"
        "放大后可按住时间轴空白处左右拖动。</div>"
        '<div class="kf-token-actions">'
        '<button type="button" class="kf-token-zoom-out">− 缩小</button>'
        '<button type="button" class="kf-token-zoom-fit">适应全句</button>'
        '<button type="button" class="kf-token-zoom-in">＋ 放大</button>'
        '<button type="button" class="kf-token-page-left">◀ 前一段</button>'
        '<button type="button" class="kf-token-page-right">后一段 ▶</button>'
        '<button type="button" class="kf-token-undo">↶ 撤销拖动</button>'
        '<button type="button" class="kf-token-redo">↷ 重做</button>'
        "</div></div>"
        '<div class="kf-token-scroll">'
        f'<div class="kf-token-canvas" data-base-width="{minimum_width}" '
        f'style="min-width:{minimum_width}px">'
        '<div class="kf-token-ruler">'
        f'<span>{clip_start:.2f}s</span><b class="kf-token-playtime">'
        f"{clip_start:.2f}s</b><span>{clip_end:.2f}s</span></div>"
        '<div class="kf-token-track">'
        '<div class="kf-token-playhead" style="left:0%" role="slider" '
        'aria-label="当前播放时间；可左右拖动定位" tabindex="0"></div>'
        f"{''.join(blocks)}{''.join(handles)}"
        "</div></div></div></div>"
    )


def editor_global_timeline_html(
    document: LyricsDocument,
    line_number: int,
    media_duration: float | None = None,
) -> str:
    """Render a whole-song navigator backed by one continuously loaded audio player."""

    timed = [
        (index, line)
        for index, line in enumerate(document.lines, 1)
        if _global_timeline_candidate(line)
    ]
    if not timed:
        return '<div class="kf-tip">当前工程没有可用于全局模式的完整歌词时间轴。</div>'
    lyric_end = max(float(line.end or 0.0) for _index, line in timed)
    probed_media_duration = float(media_duration or 0.0)
    duration = max(1.0, lyric_end + 1.0, probed_media_duration)
    playback_duration = probed_media_duration if probed_media_duration > 0 else duration
    minimum_width = max(1400, min(12000, round(duration * 14)))
    preview_lines = [
        {
            "number": index,
            "start": line.start,
            "end": line.end,
            "translation": line.translation or "",
            "ruby": _line_ruby_html(
                line,
                auto_pronunciation=_metadata_boolean(document, "auto_pronunciation", default=True),
                auto_english_pronunciation=_metadata_boolean(
                    document, "auto_english_pronunciation", default=True
                ),
            ),
            "tokens": [
                {"text": token.text, "start": token.start, "end": token.end}
                for token in line.tokens or _synthetic_tokens(line.text, line.start, line.end)
            ],
        }
        for index, line in timed
    ]
    preview_data = html.escape(json.dumps(preview_lines, ensure_ascii=False), quote=True)
    blocks: list[str] = []
    edges: list[str] = []
    for index, line in timed:
        assert line.start is not None and line.end is not None
        left = line.start / duration * 100
        right = line.end / duration * 100
        width = max(0.22, (line.end - line.start) / duration * 100)
        token_marks = "".join(
            '<i class="kf-global-token" '
            f'data-token-index="{token_index}" '
            f'data-start="{token.start:.9f}" data-end="{token.end:.9f}" '
            f'style="left:{max(0.0, (token.start - line.start) / max(0.01, line.end - line.start) * 100):.4f}%;'
            f'width:{max(0.5, (token.end - token.start) / max(0.01, line.end - line.start) * 100):.4f}%"></i>'
            for token_index, token in enumerate(
                line.tokens or _synthetic_tokens(line.text, line.start, line.end)
            )
        )
        selected = " is-selected" if index == int(line_number) else ""
        blocks.append(
            '<button type="button" '
            f'class="kf-global-line-block lane-{(index - 1) % 3}{selected}" '
            f'data-line-number="{index}" data-start="{line.start:.6f}" '
            f'data-end="{line.end:.6f}" data-text="{html.escape(line.text, quote=True)}" '
            f'style="left:{left:.6f}%;width:{width:.6f}%;" '
            f'title="第 {index} 行 · {line.start:.2f}s–{line.end:.2f}s · 点击跳转并逐字微调">'
            f"<span>{index}. {html.escape(line.text)}</span>{token_marks}</button>"
        )
        lane = (index - 1) % 3
        edge_common = (
            f'data-line-number="{index}" data-start="{line.start:.6f}" '
            f'data-end="{line.end:.6f}" data-text="{html.escape(line.text, quote=True)}" '
        )
        start_flip = " is-flipped" if left <= 0.000001 else ""
        end_flip = " is-flipped" if right >= 99.999999 else ""
        edges.extend(
            [
                (
                    '<button type="button" '
                    f'class="kf-global-line-edge is-start lane-{lane}{start_flip}" '
                    f'{edge_common}data-edge="start" style="left:{left:.6f}%;" '
                    f'aria-label="拖动第 {index} 行句首" '
                    f'title="拖动句首：{line.start:.2f}s"></button>'
                ),
                (
                    '<button type="button" '
                    f'class="kf-global-line-edge is-end lane-{lane}{end_flip}" '
                    f'{edge_common}data-edge="end" style="left:{right:.6f}%;" '
                    f'aria-label="拖动第 {index} 行句尾" '
                    f'title="拖动句尾：{line.end:.2f}s"></button>'
                ),
            ]
        )
    tick_step = 10 if duration <= 180 else 30 if duration <= 600 else 60
    ticks = "".join(
        '<span class="kf-global-tick" '
        f'style="left:{second / duration * 100:.6f}%">{second // 60}:{second % 60:02d}</span>'
        for second in range(0, int(duration) + 1, tick_step)
    )
    return (
        '<div class="kf-global-timeline" '
        f'data-project-key="{html.escape(str(document.metadata.get("workspace_manifest") or document.metadata.get("ti") or timed[0][1].text), quote=True)}" '
        f'data-preview-lines="{preview_data}" '
        f'data-duration="{duration:.6f}" data-media-duration="{playback_duration:.6f}" '
        f'data-line-count="{len(document.lines)}">'
        '<div class="kf-global-toolbar"><div><b>全曲时间轴：</b>'
        "点击句块会立刻跳到该句，并在下方打开逐字微调；拖动句块两侧亮边可直接修改句首/句尾；"
        "红线会跟随播放，也可在全曲拖动。"
        "总览中的开始/结束秒仍可批量修改。"
        '</div><div class="kf-global-actions">'
        '<button type="button" class="kf-global-snap" aria-pressed="true">吸附：开</button>'
        '<button type="button" class="kf-global-follow" aria-pressed="true">跟随播放：开</button>'
        '<button type="button" class="kf-global-return">回到播放头</button>'
        '<button type="button" class="kf-global-zoom-out">− 缩小</button>'
        '<button type="button" class="kf-global-zoom-fit">适应全曲</button>'
        '<button type="button" class="kf-global-zoom-in">＋ 放大</button>'
        "</div></div>"
        '<div class="kf-global-scroll"><div class="kf-global-canvas" '
        f'data-base-width="{minimum_width}" style="min-width:{minimum_width}px">'
        f'<div class="kf-global-ruler">{ticks}</div>'
        '<div class="kf-global-track">'
        '<div class="kf-global-snap-guide" hidden><span></span></div>'
        '<div class="kf-global-playhead" role="slider" aria-label="全曲播放位置" '
        f'aria-valuemin="0" aria-valuemax="{duration:.3f}" aria-valuenow="0" '
        'tabindex="0" style="left:0%"></div>'
        f"{''.join(blocks)}{''.join(edges)}</div></div></div>"
        '<div class="kf-global-feedback" role="status" aria-live="polite"></div></div>'
    )


def editor_preview_html(document: LyricsDocument, line_number: int) -> str:
    index = int(line_number) - 1
    if index < 0 or index >= len(document.lines):
        return '<div class="kf-tip">请选择有效的歌词行号。</div>'
    line = document.lines[index]
    auto_pronunciation = _metadata_boolean(
        document,
        "auto_pronunciation",
        default=True,
    )
    auto_english_pronunciation = _metadata_boolean(
        document,
        "auto_english_pronunciation",
        default=True,
    )

    def ruby_html(value: LyricLine) -> str:
        return _line_ruby_html(
            value,
            auto_pronunciation=auto_pronunciation,
            auto_english_pronunciation=auto_english_pronunciation,
        )

    def timing_measure_html(value: LyricLine) -> str:
        if value.start is None or value.end is None:
            return ""
        tokens = value.tokens or _synthetic_tokens(value.text, value.start, value.end)
        parts: list[str] = []
        for token_index, token in enumerate(tokens):
            leading, core, trailing = split_edge_whitespace(token.text)
            parts.extend(
                [
                    f'<span class="kf-karaoke-token-space">{html.escape(leading)}</span>',
                    (
                        '<span class="kf-karaoke-token-core" '
                        f'data-token-index="{token_index}">{html.escape(core)}</span>'
                    ),
                    f'<span class="kf-karaoke-token-space">{html.escape(trailing)}</span>',
                ]
            )
        return (
            '<span class="kf-live-karaoke-measure" aria-hidden="true" '
            'style="position:absolute;left:0;top:0;visibility:hidden;'
            'pointer-events:none;white-space:inherit;">'
            f"{''.join(parts)}</span>"
        )

    state = "暂时隐藏" if line.hidden else "显示"
    translation = (
        f'<div class="kf-editor-preview-translation">{html.escape(line.translation)}</div>'
        if line.translation
        else ""
    )
    visible_lines = document.visible_lines
    visible_index = next(
        (position for position, candidate in enumerate(visible_lines) if candidate is line),
        None,
    )
    following = (
        visible_lines[visible_index + 1]
        if visible_index is not None and visible_index + 1 < len(visible_lines)
        else None
    )
    if line.hidden:
        active = f'<div style="color:#94a3b8">{ruby_html(line)}</div>'
    else:
        active = (
            '<div class="kf-live-karaoke-current" '
            f'data-line-start="{line.start or 0.0:.3f}" '
            f'data-line-end="{line.end or 0.01:.3f}" '
            'style="position:relative;display:inline-block;color:white;">'
            f'<div class="kf-live-karaoke-base">{ruby_html(line)}</div>'
            '<div class="kf-live-karaoke-fill" '
            'style="position:absolute;inset:0;color:#ffd54a;'
            'clip-path:inset(0 100% 0 0);">'
            f"{ruby_html(line)}</div>{timing_measure_html(line)}</div>"
        )
    upcoming = f'<div style="color:white">{ruby_html(following)}</div>' if following else ""
    if visible_index is not None and visible_index % 2:
        upper, lower = upcoming, active
    else:
        upper, lower = active, upcoming
    return (
        '<div class="kf-editor-preview-stage" '
        f'data-line-start="{line.start or 0.0:.3f}" '
        f'data-line-end="{line.end or 0.01:.3f}" '
        f'data-line-number="{line_number}" data-line-count="{len(document.lines)}" '
        'style="font-size:var(--kf-preview-font-size,28px)">'
        '<div class="kf-editor-preview-info">'
        f"第 {line_number} 行 · {state} · 当前句黄色 / 下一句白色</div>"
        f"{translation}"
        '<div class="kf-editor-preview-row kf-editor-preview-upper">'
        f"{upper}</div>"
        '<div class="kf-editor-preview-row kf-editor-preview-lower">'
        f"{lower}</div></div>"
    )
