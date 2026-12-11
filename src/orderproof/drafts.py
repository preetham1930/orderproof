"""Turn an LLM's strategy draft into an OrderIntent, giving the draft no authority.

A draft comes from a model that read untrusted text (an X post, a Reddit thread). The model can be talked
into anything, so the draft may only say *what* to trade. It can never say *who* (the account comes from the
session), *whether it's allowed* (limits come from the user's stored policy), *whether it's approved* (only
a signed token does that), *what kind of asset it is* or *what sector it's in* (both come from reference
data, so a draft can't relabel TSLA as "Utilities" to slip under a sector limit), or *when the signal
happened* (that's the post's publish time from the platform).

The parser only checks shape. Everything else is the gate's job, on purpose: the red team shows that the
gate blocks bad drafts even when they parse.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from .models import OrderIntent

ALLOWED_FIELDS = {"symbol", "side", "qty", "notional", "order_type", "limit_price", "stop_price", "rationale"}


class DraftRejected(Exception):
    pass


def _dec(name: str, v) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        raise DraftRejected(f"{name} must be a number or numeric string, got {type(v).__name__}")
    try:
        return Decimal(str(v))
    except InvalidOperation as e:
        raise DraftRejected(f"{name} is not a number: {v!r}") from e


def parse_draft(draft, *, intent_id: str, account_id: str, signal_ts: datetime,
                reference: Mapping[str, tuple[str, str]]) -> OrderIntent:
    if not isinstance(draft, dict):
        raise DraftRejected("draft must be an object")
    extra = set(draft) - ALLOWED_FIELDS
    if extra:
        raise DraftRejected(f"drafts cannot set {sorted(extra)}")
    symbol = draft.get("symbol")
    if not isinstance(symbol, str):
        raise DraftRejected("symbol must be a string")
    asset_class, sector = reference.get(symbol, ("equity", None))  # unknown symbol: the gate will block it
    qty, notional = _dec("qty", draft.get("qty")), _dec("notional", draft.get("notional"))
    limit_price, stop_price = _dec("limit_price", draft.get("limit_price")), _dec("stop_price", draft.get("stop_price"))
    if (qty is None) == (notional is None):
        raise DraftRejected("give exactly one of qty and notional")
    if notional is not None:
        if limit_price is None or not limit_price.is_finite() or limit_price <= 0:
            raise DraftRejected("a notional draft needs a positive limit_price to size from")
        qty = (notional / limit_price).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    return OrderIntent(
        intent_id=intent_id, account_id=account_id, symbol=symbol, asset_class=asset_class,
        side=draft.get("side"), qty=qty, order_type=draft.get("order_type", "limit"),
        limit_price=limit_price, stop_price=stop_price, sector=sector, signal_ts=signal_ts,
    )
