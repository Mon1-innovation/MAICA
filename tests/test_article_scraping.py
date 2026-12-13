from types import SimpleNamespace

from maica.maica_utils.article_scraping import scrape_article


def section(title, text="", *children):
    return SimpleNamespace(title=title, text=text, sections=children)


def test_short_lead_includes_nested_prose_and_list_examples():
    sections = [
        section("生涯", "", section("早期", "他曾任工程師。[1]他在下班後寫作。")),
        section("參考文獻", "", section("来源", "不应出现。")),
        section("作品", "* 《放學後》\n* 《秘密》\n* 《白夜行》\n* 第四项"),
        section("風格", "早期以校園推理起家。"),
    ]
    result = scrape_article("日本推理小說作家。", sections, "zh")
    assert result.splitlines() == [
        "日本推理小说作家。",
        "他曾任工程师。他在下班后写作。",
        "作品：《放学后》、《秘密》、《白夜行》。",
        "早期以校园推理起家。",
    ]


def test_no_lead_or_bullets_and_missing_table():
    sections = [
        section("Map", "Legend:"),
        section("Fruit", "Apple\nPear\nApple\nPeach\nBanana"),
        section("External links", "Site"),
    ]
    assert scrape_article("== Map ==\nLegend:", sections, "en") == "Fruit: Apple, Pear, Peach."
    assert scrape_article("", sections, "en") == "Fruit: Apple, Pear, Peach."


def test_long_lead_shares_budget_with_body_without_splitting_sentences():
    lead = "Dr. Smith moved to the U.S. in 1990. " + " ".join(
        f"Example number {i}." for i in range(200)
    )
    sections = [section("History", "The project began in 1991. It grew rapidly.")]
    result = scrape_article(lead, sections, "auto")
    assert result.startswith("Dr. Smith moved to the U.S. in 1990.")
    assert result.endswith(".\nThe project began in 1991. It grew rapidly.")
    assert 600 < len(result.encode()) <= 2000


def test_utf8_budget_counts_newlines_and_skips_duplicate_sentences():
    sections = [section("生平", "作家。得奖。")]
    assert scrape_article("作家。后文。", sections, "zh", 19) == "作家。\n得奖。"
    assert scrape_article("作家。后文。", sections, "zh", 18) == "作家。后文。"
    assert scrape_article("长句子" * 1000, [], "zh", 11) == "长句…"
    assert scrape_article("", [], "zh") == ""
