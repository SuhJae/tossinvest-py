"""Cross-resource invalidation (DESIGN §5.4) — pure scheduling pressure, never data.

A fill stales holdings AND buying-power AND sellable-for-that-symbol. This module
encapsulates that broker-domain knowledge as a ``mark-dirty + coalesce +
demand-gate`` mechanism. It produces *scheduling pressure* (a set of stale
:class:`Resource`s the pump should refetch), never derived numbers — the refetch
is the only truth. The four guards that make this an asset, not a 429-generator:

* **Coalesce** — a 10-fill burst marks ``Holdings`` ten times into a set,
  refetches once.
* **Demand-gate** — ``dirty ∧ leased``: a staled resource nobody watches costs one
  set entry and zero requests until a lease appears.
* **Overridable** — :class:`InvalidationRules` is a Protocol, not buried ``match``
  arms.
* **Freshness, not consistency** — the API has no cross-endpoint transaction; the
  dirty bit is a *prediction* that prioritizes a refetch.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from tossinvest.model.enums import Side
from tossinvest.state.core import event as ev

__all__ = [
    "Resource",
    "Holdings",
    "BuyingPower",
    "Sellable",
    "Orders",
    "Prices",
    "InvalidationRules",
    "DefaultRules",
    "DirtySet",
]


# ── resources (the things that can go stale) ──────────────────────────────────


@dataclass(frozen=True, slots=True)
class Holdings:
    """The holdings overview."""


@dataclass(frozen=True, slots=True)
class BuyingPower:
    """Cash-based buying power."""


@dataclass(frozen=True, slots=True)
class Sellable:
    """Sellable quantity for a symbol."""

    symbol: str


@dataclass(frozen=True, slots=True)
class Orders:
    """The open-orders set."""


@dataclass(frozen=True, slots=True)
class Prices:
    """A symbol's price."""

    symbol: str


Resource = Holdings | BuyingPower | Sellable | Orders | Prices
"""A resource that can be invalidated. Frozen & hashable so it coalesces in a set."""


# ── the rules ─────────────────────────────────────────────────────────────────


@runtime_checkable
class InvalidationRules(Protocol):
    """Maps a causing event to the resources it stales."""

    def stale(self, cause: ev.DomainEvent) -> list[Resource]:
        """The resources made stale by ``cause`` (may be empty)."""
        ...


class DefaultRules:
    """The default broker-domain invalidation table (DESIGN §5.4).

    * Fill / Finalized{Filled} -> ``{Holdings, BuyingPower, Sellable(sym)}``
    * buy submit/confirm -> ``{BuyingPower}``
    * cancel-ack / Canceled -> ``{BuyingPower, Sellable(sym)}``
    * Replaced -> ``{BuyingPower}``
    """

    def stale(self, cause: ev.DomainEvent) -> list[Resource]:  # noqa: C901
        from tossinvest.model.enums import OrderStatus

        if isinstance(cause, ev.FillAdded):
            return [Holdings(), BuyingPower()]
        if isinstance(cause, ev.OrderObserved):
            order = cause.order
            sym = order.symbol
            status = order.status
            if status == OrderStatus.FILLED:
                return [Holdings(), BuyingPower(), Sellable(symbol=sym)]
            if status == OrderStatus.CANCELED:
                return [BuyingPower(), Sellable(symbol=sym)]
            if status == OrderStatus.REPLACED:
                return [BuyingPower()]
            return []
        if isinstance(cause, ev.OrderFinalized):
            if cause.status == OrderStatus.FILLED:
                return [Holdings(), BuyingPower()]
            if cause.status == OrderStatus.CANCELED:
                return [BuyingPower()]
            if cause.status == OrderStatus.REPLACED:
                return [BuyingPower()]
            return []
        if isinstance(cause, ev.OrderSubmitted):
            if cause.intent.side == Side.BUY:
                return [BuyingPower()]
            return []
        if isinstance(cause, ev.OrderConfirmed):
            return []
        return []


# ── the dirty set (coalesce + demand-gate) ────────────────────────────────────


class DirtySet:
    """A coalescing set of stale resources, drained demand-gated.

    Marking the same resource N times costs one set entry (coalesce). Draining
    yields only resources that are BOTH dirty AND currently leased (demand-gate);
    a staled resource nobody watches stays parked at zero cost until a lease
    appears, then redeems once.
    """

    __slots__ = ("_rules", "_dirty")

    def __init__(self, rules: InvalidationRules | None = None) -> None:
        self._rules: InvalidationRules = rules if rules is not None else DefaultRules()
        self._dirty: set[Resource] = set()

    @property
    def rules(self) -> InvalidationRules:
        """The invalidation rule table in use."""
        return self._rules

    def set_rules(self, rules: InvalidationRules) -> None:
        """Swap the invalidation rule table (applied ON the pump — DESIGN §5.4 / F8)."""
        self._rules = rules

    def mark(self, cause: ev.DomainEvent) -> None:
        """Mark everything ``cause`` stales as dirty (coalesced into the set)."""
        for r in self._rules.stale(cause):
            self._dirty.add(r)

    def mark_resource(self, resource: Resource) -> None:
        """Directly mark one resource dirty (e.g. seeding an initial fetch)."""
        self._dirty.add(resource)

    def dirty(self) -> set[Resource]:
        """A snapshot of all currently-dirty resources (coalesced)."""
        return set(self._dirty)

    def drain(self, leased: set[Resource]) -> set[Resource]:
        """Take and clear the dirty resources that are currently leased.

        ``dirty ∧ leased`` — returns the demand-gated set and removes exactly
        those from the dirty set; unleased-but-dirty resources stay marked.
        """
        redeem = self._dirty & leased
        self._dirty -= redeem
        return redeem

    def __len__(self) -> int:
        return len(self._dirty)

    def __contains__(self, resource: object) -> bool:
        return resource in self._dirty
