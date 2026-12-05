from prospectus_qa.text import is_verbatim, normalize_for_match


def test_full_width_letters_and_digits_fold_to_ascii():
    assert normalize_for_match("ＡＢＣ１２３") == "ABC123"


def test_full_width_punctuation_folds_to_ascii():
    # Full-width parentheses and comma have NFKC decompositions; the ideographic
    # full stop does not, so it survives.
    assert normalize_for_match("1,234.56万元（含税），合计。") == "1,234.56万元(含税),合计。"


def test_all_whitespace_is_removed():
    # Half-width space, ideographic space (U+3000), tab, CR and LF.
    assert normalize_for_match("募 \u3000集\n资\t金\r\n总额") == "募集资金总额"


def test_empty_and_whitespace_only_input():
    assert normalize_for_match("") == ""
    assert normalize_for_match(" \n\t\u3000") == ""


def test_quote_copied_across_line_breaks_matches_its_page_text():
    page = "本次发行股数不超过1,000万股，\n占发行后总股本的比例不低于10%。"
    quote = "本次发行股数不超过1,000万股，占发行后总股本"
    assert normalize_for_match(quote) in normalize_for_match(page)


def test_altered_quote_does_not_match():
    page = "本次发行股数不超过1,000万股。"
    assert normalize_for_match("本次发行股数不超过2,000万股") not in normalize_for_match(page)


def test_code_points_that_are_not_text_are_dropped():
    # A bullet from a symbol font, a glyph without a Unicode mapping, and a
    # control character: the page shows "×", "-" and a bullet there.
    assert normalize_for_match("DFN5\uf0b46") == "DFN56"
    assert normalize_for_match("25V\ufffe150V") == "25V150V"
    assert normalize_for_match("要点\x84正文") == "要点正文"
    assert normalize_for_match("\U0010fffe") == ""


def test_letters_and_real_symbols_survive():
    # Curly quotes, the em dash and the ideographic full stop are text and stay
    # as they are; full-width forms such as ～ fold to their ASCII counterparts.
    assert normalize_for_match("“东微”——《招股意向书》。～") == "“东微”——《招股意向书》。~"


def test_is_verbatim_ignores_width_and_whitespace_only():
    page = "营业收入 42,035.57\r\n万元（含税），合计。"
    assert is_verbatim("营业收入42,035.57万元", page)
    assert is_verbatim("营业收入 42,035.57\r\n万元（含税）", page)
    assert is_verbatim("营业收入42,035.57万元(含税)", page)  # full-width parentheses fold
    assert not is_verbatim("营业收入42,035.58万元", page)
    assert not is_verbatim("营业收入42,035.57万元", page.replace("57", "58"))


def test_empty_fragment_is_not_a_quotation():
    assert not is_verbatim("", "任何页面文本")
    assert not is_verbatim(" \r\n\t", "任何页面文本")
