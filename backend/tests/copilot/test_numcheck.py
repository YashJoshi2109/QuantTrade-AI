"""The harness's number check is independent of the production matcher: cited facts only, sign and unit respected,
no x100, no derived values.  Examples are the ones verified against postcheck.py in the PR review."""
import pytest

from app.services.copilot import numcheck
from app.services.copilot.models import FundamentalsFact, QuoteFact
from app.services.copilot.postcheck import _matches
from app.services.copilot.registry import FactRegistry


def _reg(*facts):
    r = FactRegistry()
    r.add_all(list(facts))
    return r


def Q(t, price, change_percent=None, change=None):
    return QuoteFact(id=f"quote:{t}", source="s", as_of="2026-12-01", ticker=t, price=price,
                     change_percent=change_percent, change=change)


def F(t, **kw):
    return FundamentalsFact(id=f"fund:{t}", source="s", as_of="2026-12-01", ticker=t, **kw)


def check(text, *facts, q=""):
    return numcheck.check_answer(text, _reg(*facts), q)


def test_production_matcher_accepts_what_this_check_rejects():
    # the review's verified examples: the production matcher accepts both
    assert _matches(999.99, 1, "", [9.9999])
    assert _matches(12.3, 1, "%", [12.3])            # abs() of the pool drops the sign (pool holds abs values)
    # ... this check does not
    r = check("The price is $999.99 [fund:AAA].", F("AAA", pe_ratio=9.9999))
    assert r.figures == ["$999.99"]
    r = check("The stock moved 12.3% [quote:AAA].", Q("AAA", 10.0, change_percent=-12.3))
    assert r.figures == ["12.3%"]


def test_a_correct_figure_passes():
    assert check("AAA last traded at **$236.48**, up **0.9%** [quote:AAA].", Q("AAA", 236.48, 0.9)).findings == []


def test_sign_is_respected_and_direction_words_make_a_percent_negative():
    f = Q("AAA", 10.0, change_percent=-12.3)
    assert check("It is down 12.3% today [quote:AAA].", f).findings == []
    assert check("It fell 12.3% today [quote:AAA].", f).findings == []
    assert check("It moved -12.3% today [quote:AAA].", f).findings == []
    assert check("It is up 12.3% today [quote:AAA].", f).figures == ["12.3%"]
    assert check("It gained 12.3% today [quote:AAA].", f).figures == ["12.3%"]


def test_percent_and_currency_do_not_cross():
    f = F("AAA", pe_ratio=35.6, market_cap=3.51e12, target_price=255.0)
    assert check("P/E is 35.6 [fund:AAA].", f).findings == []
    assert check("The target is $255.00 [fund:AAA].", f).findings == []
    assert check("Market cap is $3.51T [fund:AAA].", f).findings == []
    assert check("P/E is 35.6% [fund:AAA].", f).figures == ["35.6%"]          # a ratio is not a percentage


def test_no_x100_unless_the_field_is_a_declared_ratio():
    from typing import Optional
    from app.services.copilot.models import Fact

    class RatioFact(Fact):
        kind: str = "ratio_test"
        operating_margin: Optional[float] = None         # declared ratio field (numcheck.RATIO_FIELDS)
        pe_ratio: Optional[float] = None                 # undeclared: never scaled
    f = RatioFact(id="fund:AAA", source="s", as_of="2026-12-01", ticker="AAA", operating_margin=0.312, pe_ratio=0.312)
    assert check("Operating margin is 31.2% [fund:AAA].", f).findings == []         # declared ratio field
    g = RatioFact(id="fund:AAA", source="s", as_of="2026-12-01", ticker="AAA", pe_ratio=0.312)
    assert check("The P/E is 31.2 [fund:AAA].", g).figures == ["31.2"]              # an undeclared field is never x100


def test_only_cited_facts_count_and_the_two_failure_kinds_are_separate():
    a, b = Q("AAA", 100.0, 1.5), Q("BBB", 200.0, -2.5)
    assert check("AAA is at $100.00 [quote:AAA].", a, b).findings == []
    wrong_entity = check("AAA is at $200.00 [quote:AAA].", a, b)           # BBB's price, cited AAA
    assert [f.kind for f in wrong_entity.findings] == ["different_entity"]
    invented = check("AAA is at $123.45 [quote:AAA].", a, b)
    assert [f.kind for f in invented.findings] == ["not_in_cited_fact"]
    uncited_same_entity = check("AAA moved 1.5% [quote:BBB].", a, b)       # AAA's number, BBB cited
    assert [f.kind for f in uncited_same_entity.findings] == ["different_entity"]


def test_a_figure_is_bound_to_its_own_sentence():
    a, b = Q("AAA", 100.0), Q("BBB", 200.0)
    ok = check("AAA is at $100.00 [quote:AAA]. BBB is at $200.00 [quote:BBB].", a, b)
    assert ok.findings == []
    swapped = check("AAA is at $200.00 [quote:AAA]. BBB is at $100.00 [quote:BBB].", a, b)
    assert len(swapped.findings) == 2 and all(f.kind == "different_entity" for f in swapped.findings)


def test_no_derived_values_unless_a_fact_carries_them():
    a = Q("AAA", 100.0, 1.5, change=1.5)
    assert check("The gap is 98.5 [quote:AAA].", a).figures == ["98.5"]       # 100 - 1.5 is not a fact


def test_scale_and_rounding_are_display_only():
    f = F("AAA", market_cap=4_400_000_000_000.0)
    assert check("Market cap $4.40T [fund:AAA].", f).findings == []
    assert check("Market cap $4.4 trillion [fund:AAA].", f).findings == []
    assert check("Market cap $4.45T [fund:AAA].", f).figures == ["$4.45T"]


def test_exemptions_are_counted_and_listed():
    r = check("In 2026 there were 3 stories on 2026-11-24 [quote:AAA]; price $10.00 [quote:AAA].", Q("AAA", 10.0))
    assert r.findings == [] and r.exempt.get("year") == 1 and r.exempt.get("small_whole_number") == 1
    assert len(numcheck.EXEMPTIONS) == 4 and any("question" in e for e in numcheck.EXEMPTIONS)
    echoed = check("You said $150, but it is $10.00 [quote:AAA].", Q("AAA", 10.0), q="AAPL closed at $150")
    assert echoed.findings == [] and echoed.exempt.get("in_question") == 1


def test_unverified_markers_are_the_production_checks_business():
    r = check("Price $77.77 (unverified) [quote:AAA].", Q("AAA", 10.0))
    assert r.findings == []


def test_numbers_written_in_a_text_field_are_matchable():
    from app.services.copilot.models import FilingChunkFact
    chunk = FilingChunkFact(id="filing:x", source="s", as_of="2026-01-01", ticker="AAA", filing_type="10-K",
                            fiscal_year=2026, section="MD&A", filed_date="2026-01-01", accession="0000000000-26-000001",
                            text="Total long-term debt was $36.2 billion and Customer A was 12% of revenue.", score=0.5)
    assert check("Debt was $36.2 billion and 12% of revenue [filing:x].", chunk).findings == []
    assert check("Debt was $36.9 billion [filing:x].", chunk).figures == ["$36.9 billion"]


# ── sign from prose and accounting conventions (currency and plain figures too) ──
def _ni(value):
    from typing import Optional
    from app.services.copilot.models import Fact

    class StatementLike(Fact):
        kind: str = "statement_test"
        net_income: Optional[float] = None
        free_cash_flow: Optional[float] = None
        net_flow: Optional[float] = None
    return StatementLike(id="quote:AAPL", source="s", as_of="2026-12-01", ticker="AAPL", net_income=value,
                         net_flow=value)


@pytest.mark.parametrize("text", [
    "AAPL reported a net loss of $1.2B [quote:AAPL].",
    "AAPL reported net income of ($1.2B) [quote:AAPL].",
    "AAPL reported net income of -$1.2B [quote:AAPL].",
    "Net income was negative $1.2B [quote:AAPL].",
    "AAPL had a deficit of about $1.2B [quote:AAPL].",
    "Net outflow of $1.2B [quote:AAPL].",
    "Net income fell by $1.2B [quote:AAPL].",
])
def test_negative_currency_conventions_match_a_negative_fact(text):
    assert check(text, _ni(-1.2e9)).findings == [], text


def test_the_same_phrasing_does_not_match_a_positive_fact_and_unsigned_does_not_match_a_negative_one():
    assert check("AAPL reported a net loss of $1.2B [quote:AAPL].", _ni(1.2e9)).figures == ["$1.2B"]
    assert check("AAPL reported net income of $1.2B [quote:AAPL].", _ni(-1.2e9)).figures == ["$1.2B"]
    assert check("AAPL reported a gain of $1.2B [quote:AAPL].", _ni(-1.2e9)).figures == ["$1.2B"]


def test_a_level_after_a_move_keeps_its_sign_and_far_direction_words_do_not_leak():
    pos = _ni(114.0e9)
    assert check("Revenue is down 5% to $114B [quote:AAPL].", pos).figures == ["5%"]    # $114B keeps its sign
    assert [f for f in check("Revenue fell to $114B [quote:AAPL].", pos).findings] == []
    assert check("Costs fell and revenue was $114B [quote:AAPL].", pos).findings == []
    assert check("Net income was $114B (up from last year) [quote:AAPL].", pos).findings == []
    assert check("Shares (P/E 35.6) [fund:AAPL].", F("AAPL", pe_ratio=35.6)).findings == []     # plain in parentheses stays positive


def test_a_line_without_a_citation_is_its_own_bucket():
    r = check("The price is $123.45 and it moved 2%.", Q("AAA", 10.0))
    assert r.figures == [] and r.uncited == ["$123.45", "2%"]
    assert {f.kind for f in r.findings} == {"uncited"}


@pytest.mark.parametrize("text", [
    "AAPL's loss narrowed to $0.3B [quote:AAPL].",
    "The loss widened to $0.3B [quote:AAPL].",
    "The net loss narrowed to about $0.3B [quote:AAPL].",
    "The deficit narrowed to $0.3B [quote:AAPL].",
    "Net outflows grew to $0.3B [quote:AAPL].",
])
def test_a_level_after_to_for_a_loss_noun_is_negative(text):
    assert check(text, _ni(-0.3e9)).findings == [], text
    assert check(text, _ni(0.3e9)).figures == ["$0.3B"], text          # against a positive fact it is flagged


def test_a_level_for_other_subjects_keeps_its_sign():
    assert check("Revenue fell to $114B [quote:AAPL].", _ni(114e9)).findings == []
    assert check("Revenue fell to $114B [quote:AAPL].", _ni(-114e9)).figures == ["$114B"]
    assert check("Revenue rose to $114B [quote:AAPL].", _ni(114e9)).findings == []
    # the loss noun in an earlier sentence does not leak into this one
    assert check("There was a loss last year. Revenue rose to $114B [quote:AAPL].", _ni(114e9)).findings == []
