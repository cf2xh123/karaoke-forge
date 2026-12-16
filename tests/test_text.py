from karaoke_forge.align import RecognizedWord, align_document
from karaoke_forge.formats import parse_plain
from karaoke_forge.text import alignment_key, split_display_units, split_edge_whitespace


def test_split_display_units_preserves_original_text() -> None:
    source = "“你好，世界！” Hello, world."
    units = split_display_units(source)
    assert "".join(unit.text for unit in units) == source
    assert [unit.key for unit in units] == ["你", "好", "世", "界", "hello", "world"]


def test_alignment_key_normalizes_width_and_case() -> None:
    assert alignment_key("Ｈｅｌｌｏ—WORLD!") == "helloworld"


def test_mixed_scripts_do_not_absorb_adjacent_sung_characters() -> None:
    text = "Don't忘记，２０２６年Dreamingは빛"
    units = split_display_units(text)
    assert "".join(unit.text for unit in units) == text
    assert [unit.key for unit in units] == ["dont", "忘", "记", "2026", "年", "dreaming", "は", "빛"]


def test_mixed_lyric_uses_individual_recognized_onsets() -> None:
    words = [RecognizedWord(word, i, i + .4, .98) for i, word in enumerate(["Love", "你", "一", "生"])]
    aligned, report = align_document(parse_plain("Love你一生"), words)
    assert report.coverage == 1
    assert [token.start for token in aligned.lines[0].tokens] == [0, 1, 2, 3]


def test_split_edge_whitespace_keeps_only_the_sung_core() -> None:
    assert split_edge_whitespace("  abc   ") == ("  ", "abc", "   ")
    assert split_edge_whitespace("   ") == ("   ", "", "")
