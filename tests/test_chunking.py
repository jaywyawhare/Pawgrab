from pawgrab.ai.chunking import split_by_chars


def test_split_by_chars_loses_nothing_and_respects_the_limit():
    text = "\n\n".join(f"Paragraph {i} " + "w" * (i % 90) for i in range(200)) + "漢" * 2500
    pieces = split_by_chars(text, 1000)
    assert max(map(len, pieces)) <= 1000
    assert "".join("".join(pieces).split()) == "".join(text.split())
