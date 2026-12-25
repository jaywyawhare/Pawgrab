import pytest

from pawgrab.engine.highlights import QuoteFinder, best_passages, excerpt, split_passages

_PAGE = """Registration Fees

Part 107 registration costs $5 per drone – and is valid for three (3) years.

Growth was 1.5% in 2024, down from 15 % the year before.

The “fine” can reach $27,500.
Appeals take 30 days.

無人航空機の登録手数料は900円です。申請は国土交通省で行います。"""


@pytest.mark.parametrize(
    ("quote", "passage"),
    [
        ("part 107 registration costs $5 per drone - and is valid for three (3) years", "Part 107 registration costs $5 per drone – and is valid for three (3) years."),
        ("**Growth** was 1.5%\nin 2024, down", "Growth was 1.5% in 2024, down from 15 % the year before."),
        ('The "fine" can reach $27,500', "The “fine” can reach $27,500."),
        ("登録手数料は900円です", "無人航空機の登録手数料は900円です。申請は国土交通省で行います。"),
        ("Part 107 registration costs $5 per drone ... three (3) years", "Part 107 registration costs $5 per drone – and is valid for three (3) years."),
    ],
)
def test_quotes_are_found_despite_typography(quote, passage):
    assert QuoteFinder(_PAGE).find(quote) == passage


@pytest.mark.parametrize(
    "quote",
    [
        "Part 107 registration costs $50 per drone",
        "Growth was 15% in 2024, down from",
        "Growth was -1.5% in 2024, down from",
        "Part 107 registration costs $5 per drone ... and is renewed every month",
        "three (3) years ... Part 107 registration costs",
        "registration",
        "107",
        "... … ...",
        "",
    ],
)
def test_changed_reordered_or_trivial_quotes_are_not_found(quote):
    assert QuoteFinder(_PAGE).find(quote) is None


def test_signs_that_stand_for_a_phrase_do_not_break_the_search():
    page = QuoteFinder("The mosque was built for \ufdfa")
    assert page.find("\u0635\u0644\u0649 \u0627\u0644\u0644\u0647 \u0639\u0644\u064a\u0647 \u0648\u0633\u0644\u0645") is None
    assert page.find("mosque was built for \ufdfa") == "The mosque was built for \ufdfa"
    assert page.find("built for" + " " * 100_000 + "x") is None


def test_best_passages_keep_headings_and_the_budget():
    filler = "\n\n".join(f"Section {i} is about parking permits and the canteen menu on weekdays." for i in range(30))
    text = f"{filler}\n\nRegistration Fees\n\nPart 107 registration costs $5 per drone.\n\n{filler}"
    found = best_passages("drone registration cost", text, max_chars=300)
    assert found[0][0] == "Registration Fees\n\nPart 107 registration costs $5 per drone."
    assert all(score > 0 for _, score in found)
    assert best_passages("quantum chromodynamics", text) == []
    long = "The drone flies " + "over the hills and far away " * 60
    assert 0 < len(best_passages("drone", long, max_chars=100)[0][0]) <= 100


def test_long_paragraphs_split_without_losing_text():
    text = "First sentence here. " * 100 + "x" * 2_000
    passages = split_passages(text)
    assert max(map(len, passages)) <= 600
    assert "".join("".join(passages).split()) == "".join(text.split())


def test_excerpt_marks_gaps_and_keeps_reading_order():
    text = "\n\n".join([f"Paragraph {i} talks about the canteen menu and parking rules in detail." for i in range(20)] + ["Drone fees are five dollars each."])
    cut = excerpt("menu of paragraph 3 and drone fees", text, 250)
    assert len(cut) <= 250 and "[...]" in cut
    assert cut.index("Paragraph 3 ") < cut.index("Drone fees")
    assert excerpt("anything", "short", 250) == "short"
