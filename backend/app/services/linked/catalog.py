"""Supported brokerages and provider routing."""
from dataclasses import dataclass
from typing import Literal

Provider = Literal["plaid", "snaptrade"]


@dataclass(frozen=True)
class BrokerEntry:
    slug: str
    name: str
    plaid_supported: bool
    plaid_institution_id: str | None
    snaptrade_slug: str | None
    prefer: Provider


# SnapTrade slugs are best guesses: confirm each against SnapTrade's brokerage
# list before enabling SNAPTRADE_ENABLED. Plaid institution ids are set only
# where documented; others are resolved at link time.
BROKERS: tuple[BrokerEntry, ...] = (
    BrokerEntry("robinhood", "Robinhood", True, "ins_54", "ROBINHOOD", "snaptrade"),
    BrokerEntry("fidelity", "Fidelity", True, "ins_12", "FIDELITY", "plaid"),
    BrokerEntry("schwab", "Charles Schwab", True, "ins_11", "SCHWAB", "plaid"),
    BrokerEntry("vanguard", "Vanguard", True, None, "VANGUARD", "plaid"),
    BrokerEntry("interactive-brokers", "Interactive Brokers", True, None, "INTERACTIVE-BROKERS", "snaptrade"),
    BrokerEntry("etrade", "E*TRADE", True, None, "ETRADE", "plaid"),
    BrokerEntry("webull", "Webull", True, None, "WEBULL", "snaptrade"),
    BrokerEntry("public", "Public", True, "ins_138369", "PUBLIC", "snaptrade"),
    BrokerEntry("tastytrade", "tastytrade", True, None, "TASTYTRADE", "snaptrade"),
    BrokerEntry("merrill", "Merrill", True, None, None, "plaid"),
    BrokerEntry("sofi", "SoFi", True, None, None, "plaid"),
    BrokerEntry("m1", "M1", True, None, None, "plaid"),
    BrokerEntry("coinbase", "Coinbase", True, None, "COINBASE", "snaptrade"),
    BrokerEntry("firstrade", "Firstrade", True, None, None, "plaid"),
    BrokerEntry("tradestation", "TradeStation", True, None, "TRADESTATION", "plaid"),
    BrokerEntry("wealthsimple", "Wealthsimple", True, None, "WEALTHSIMPLE", "snaptrade"),
    BrokerEntry("questrade", "Questrade", True, None, "QUESTRADE", "snaptrade"),
)

_BY_SLUG = {b.slug: b for b in BROKERS}

# Stored as LinkedConnection.broker_slug when the institution the user linked
# is not a catalog broker (Plaid lets the user pick any institution).
OTHER_SLUG = "other"


def get_broker(slug: str | None) -> BrokerEntry | None:
    return _BY_SLUG.get(slug) if slug else None


def catalog_institution_id(broker: BrokerEntry, provider: str) -> str | None:
    """The id a provider uses for this broker, when the catalog knows it."""
    return broker.plaid_institution_id if provider == "plaid" else broker.snaptrade_slug


def broker_for_institution(provider: str, institution_id: str | None) -> BrokerEntry | None:
    """The catalog broker whose provider id is ``institution_id``, or None."""
    if not institution_id:
        return None
    return next((b for b in BROKERS if catalog_institution_id(b, provider) == institution_id), None)


def route_broker(slug: str, *, snaptrade_enabled: bool, slots_left: dict[str, int]) -> Provider | None:
    """Pick a provider for a broker, or None (unknown broker / waitlist)."""
    broker = _BY_SLUG.get(slug)
    if broker is None:
        return None

    def usable(provider: Provider) -> bool:
        if provider == "plaid":
            supported = broker.plaid_supported
        else:
            supported = snaptrade_enabled and broker.snaptrade_slug is not None
        return supported and slots_left.get(provider, 0) > 0

    other: Provider = "snaptrade" if broker.prefer == "plaid" else "plaid"
    for provider in (broker.prefer, other):
        if usable(provider):
            return provider
    return None
