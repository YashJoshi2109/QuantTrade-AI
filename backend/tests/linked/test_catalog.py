from app.services.linked.catalog import BROKERS, broker_for_institution, get_broker, route_broker

OPEN = {"plaid": 5, "snaptrade": 10**9}


def test_route_prefers_plaid_when_snaptrade_disabled():
    assert route_broker("robinhood", snaptrade_enabled=False, slots_left=OPEN) == "plaid"


def test_route_snaptrade_when_enabled():
    assert route_broker("webull", snaptrade_enabled=True, slots_left=OPEN) == "snaptrade"


def test_route_plaid_preferred_broker_uses_plaid():
    assert route_broker("fidelity", snaptrade_enabled=True, slots_left=OPEN) == "plaid"


def test_route_falls_back_when_preferred_full():
    left = {"plaid": 5, "snaptrade": 0}
    assert route_broker("webull", snaptrade_enabled=True, slots_left=left) == "plaid"
    left = {"plaid": 0, "snaptrade": 5}
    assert route_broker("fidelity", snaptrade_enabled=True, slots_left=left) == "snaptrade"


def test_route_none_when_all_full():
    left = {"plaid": 0, "snaptrade": 0}
    assert route_broker("webull", snaptrade_enabled=True, slots_left=left) is None
    assert route_broker("fidelity", snaptrade_enabled=False, slots_left={"plaid": 0}) is None


def test_disabled_snaptrade_never_chosen_as_fallback():
    left = {"plaid": 0, "snaptrade": 5}
    assert route_broker("webull", snaptrade_enabled=False, slots_left=left) is None


def test_unsupported_provider_not_chosen():
    left = {"plaid": 0, "snaptrade": 5}
    assert route_broker("merrill", snaptrade_enabled=True, slots_left=left) is None


def test_unknown_slug_is_none():
    assert route_broker("nope", snaptrade_enabled=True, slots_left=OPEN) is None
    assert get_broker("nope") is None


def test_get_broker():
    b = get_broker("schwab")
    assert b is not None and b.plaid_institution_id == "ins_11"


def test_documented_plaid_ids():
    ids = {b.slug: b.plaid_institution_id for b in BROKERS if b.plaid_institution_id}
    assert ids == {"robinhood": "ins_54", "fidelity": "ins_12", "schwab": "ins_11", "public": "ins_138369"}


def test_every_broker_has_a_provider():
    assert len(BROKERS) == 17
    assert len({b.slug for b in BROKERS}) == 17
    for b in BROKERS:
        assert b.plaid_supported or b.snaptrade_slug
        assert route_broker(b.slug, snaptrade_enabled=False, slots_left=OPEN) == "plaid"
        assert route_broker(b.slug, snaptrade_enabled=True, slots_left=OPEN) in {"plaid", "snaptrade"}


def test_prefer_snaptrade_set():
    pref = {b.slug for b in BROKERS if b.prefer == "snaptrade"}
    assert pref == {"robinhood", "interactive-brokers", "webull", "public", "tastytrade",
                    "coinbase", "wealthsimple", "questrade"}


def test_broker_for_institution():
    assert broker_for_institution("plaid", "ins_12").slug == "fidelity"
    assert broker_for_institution("plaid", "ins_tartan") is None
    assert broker_for_institution("plaid", None) is None
    assert broker_for_institution("snaptrade", "ROBINHOOD").slug == "robinhood"
    assert broker_for_institution("snaptrade", "ins_12") is None
