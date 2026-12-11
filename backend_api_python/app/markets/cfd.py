"""Reference data for the CFD market (Capital.com instruments).

Symbols are Capital.com epics. Any other epic can still be traded and charted
by writing it after the ``CFD:`` prefix (for example ``CFD:OIL_CRUDE``); this
list only seeds the symbol catalog and supplies quote currencies.
"""
from __future__ import annotations

from typing import Dict, List, NamedTuple


class CfdInstrument(NamedTuple):
    symbol: str
    name: str
    currency: str
    asset_class: str = "index"


DEFAULT_CFD_INSTRUMENTS: List[CfdInstrument] = [
    CfdInstrument("US500", "US 500", "USD"),
    CfdInstrument("US100", "US Tech 100", "USD"),
    CfdInstrument("US30", "US Wall Street 30", "USD"),
    CfdInstrument("DE40", "Germany 40", "EUR"),
    CfdInstrument("UK100", "UK 100", "GBP"),
]

_QUOTE_CURRENCIES: Dict[str, str] = {item.symbol: item.currency for item in DEFAULT_CFD_INSTRUMENTS}


def cfd_symbol(value: object) -> str:
    """Strip a market prefix and venue suffix from a CFD instrument id."""
    raw = str(value or "").strip().upper()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.split("@", 1)[0].strip()


def cfd_quote_currency(value: object) -> str:
    """Return the quote currency of a known CFD, or an empty string."""
    return _QUOTE_CURRENCIES.get(cfd_symbol(value), "")
