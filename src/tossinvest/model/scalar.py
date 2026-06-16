"""Foundational scalar wrappers.

Every monetary / quantity / rate value on the Toss Open API wire is a JSON
**string** with ``format: decimal`` — never a float. The wrappers here
(de)serialize as strings and carry exact :class:`decimal.Decimal` values.

Open enums (:class:`OpenStr`) preserve unknown wire values verbatim instead of
raising, per the API's "clients must tolerate unknown enum values" clause.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from pydantic import GetCoreSchemaHandler
from pydantic_core import core_schema

__all__ = ["OpenStr", "Dec", "Ratio", "Percent", "IntQty"]


class OpenStr:
    """Base class for open string enums that round-trip unknown values verbatim.

    Subclasses declare known wire strings in ``_KNOWN`` and expose them as class
    attributes (e.g. ``Currency.KRW``). Construction never raises: an unknown
    value is preserved as-is and reported by ``is_known``. Instances are
    immutable and compared/hashed by their raw string value.

    On the pydantic wire, an ``OpenStr`` is a bare JSON string.
    """

    _KNOWN: ClassVar[frozenset[str]] = frozenset()

    __slots__ = ("_value",)
    _value: str

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"OpenStr value must be str, got {type(value).__name__}")
        object.__setattr__(self, "_value", value)

    # -- immutability -----------------------------------------------------
    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    # -- accessors --------------------------------------------------------
    @property
    def value(self) -> str:
        """The raw wire string."""
        return self._value

    @property
    def is_known(self) -> bool:
        """``True`` unless this value is unknown to the current code."""
        return self._value in type(self)._KNOWN

    # -- dunders ----------------------------------------------------------
    def __str__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._value!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, OpenStr):
            return self._value == other._value
        if isinstance(other, str):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)

    # -- pydantic integration --------------------------------------------
    @classmethod
    def _validate(cls, value: Any) -> OpenStr:
        if isinstance(value, cls):
            return value
        if isinstance(value, OpenStr):
            return cls(value.value)
        if isinstance(value, str):
            return cls(value)
        raise TypeError(f"{cls.__name__} expects a string, got {type(value).__name__}")

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls._validate,
            core_schema.str_schema(),
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: v.value, return_schema=core_schema.str_schema()
            ),
        )


class Dec:
    """An exact decimal value. Wire representation is a decimal **string**.

    Accepts ``str``, ``int``, or :class:`~decimal.Decimal`. **Floats are
    rejected** to avoid binary-rounding contamination. Immutable.
    """

    __slots__ = ("_value",)
    _value: Decimal

    def __init__(self, value: str | int | Decimal | Dec) -> None:
        object.__setattr__(self, "_value", self._coerce(value))

    @staticmethod
    def _coerce(value: Any) -> Decimal:
        if isinstance(value, Dec):
            return value._value
        if isinstance(value, bool):
            # bool is an int subclass; refuse it explicitly.
            raise TypeError("Dec does not accept bool")
        if isinstance(value, float):
            raise TypeError(
                "Dec does not accept float; pass a string, int, or Decimal "
                "to preserve exactness"
            )
        if isinstance(value, Decimal):
            return value
        if isinstance(value, (str, int)):
            try:
                return Decimal(value)
            except InvalidOperation as exc:
                raise ValueError(f"invalid decimal string: {value!r}") from exc
        raise TypeError(f"Dec expects str/int/Decimal, got {type(value).__name__}")

    @classmethod
    def parse(cls, value: str) -> Dec:
        """Parse a decimal string into a :class:`Dec`."""
        return cls(value)

    # -- immutability -----------------------------------------------------
    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    # -- accessors --------------------------------------------------------
    @property
    def value(self) -> Decimal:
        """The underlying :class:`~decimal.Decimal`."""
        return self._value

    # -- dunders ----------------------------------------------------------
    def __str__(self) -> str:
        return str(self._value)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({str(self._value)!r})"

    def __eq__(self, other: object) -> bool:
        # Distinct subclasses (Ratio/Percent) must NOT compare equal even with
        # the same magnitude: compare type first.
        if isinstance(other, Dec):
            if type(self) is not type(other):
                return NotImplemented
            return self._value == other._value
        if isinstance(other, (int, Decimal)) and not isinstance(other, bool):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash((type(self).__name__, self._value))

    def __lt__(self, other: Dec | int | Decimal) -> bool:
        return self._value < self._other_value(other)

    def __le__(self, other: Dec | int | Decimal) -> bool:
        return self._value <= self._other_value(other)

    def __gt__(self, other: Dec | int | Decimal) -> bool:
        return self._value > self._other_value(other)

    def __ge__(self, other: Dec | int | Decimal) -> bool:
        return self._value >= self._other_value(other)

    @staticmethod
    def _other_value(other: Any) -> Decimal:
        if isinstance(other, Dec):
            return other._value
        if isinstance(other, (int, Decimal)) and not isinstance(other, bool):
            return Decimal(other)
        raise TypeError(f"cannot compare Dec with {type(other).__name__}")

    # -- arithmetic (returns plain Decimal for type-mixing safety) --------
    def __add__(self, other: Dec | int | Decimal) -> Decimal:
        return self._value + self._other_value(other)

    def __sub__(self, other: Dec | int | Decimal) -> Decimal:
        return self._value - self._other_value(other)

    def __mul__(self, other: Dec | int | Decimal) -> Decimal:
        return self._value * self._other_value(other)

    def __truediv__(self, other: Dec | int | Decimal) -> Decimal:
        return self._value / self._other_value(other)

    def __neg__(self) -> Decimal:
        return -self._value

    # -- pydantic integration --------------------------------------------
    @classmethod
    def _validate(cls, value: Any) -> Dec:
        if isinstance(value, cls):
            return value
        if isinstance(value, Dec):
            return cls(value.value)
        return cls(value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        # Accept only str/int/Decimal on the validation side (no float), and
        # serialize as a string to keep the wire exact.
        input_schema = core_schema.union_schema(
            [
                core_schema.is_instance_schema(cls),
                core_schema.is_instance_schema(Dec),
                core_schema.str_schema(strict=True),
                core_schema.int_schema(strict=True),
                core_schema.is_instance_schema(Decimal),
            ]
        )
        return core_schema.no_info_after_validator_function(
            cls._validate,
            input_schema,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: str(v.value), return_schema=core_schema.str_schema()
            ),
        )


class Ratio(Dec):
    """A ratio expressed as a fraction (``0.1077`` = 10.77%), not a percentage.

    A distinct type from :class:`Percent` so the two cannot be conflated.
    """

    __slots__ = ()


class Percent(Dec):
    """A percentage-style rate as published by the API (e.g. commission rates).

    A distinct type from :class:`Ratio`.
    """

    __slots__ = ()


class IntQty:
    """A non-negative **integer** quantity (wire pattern ``^\\d+$``).

    Validated on construction: negatives and fractional values are rejected.
    Wire representation is a string. Immutable.
    """

    __slots__ = ("_value",)
    _value: int

    def __init__(self, value: str | int | Decimal | IntQty) -> None:
        object.__setattr__(self, "_value", self._coerce(value))

    @staticmethod
    def _coerce(value: Any) -> int:
        if isinstance(value, IntQty):
            return value._value
        if isinstance(value, bool):
            raise TypeError("IntQty does not accept bool")
        if isinstance(value, float):
            raise TypeError("IntQty does not accept float")
        if isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, Decimal):
            dec = value
        elif isinstance(value, str):
            try:
                dec = Decimal(value)
            except InvalidOperation as exc:
                raise ValueError(f"invalid integer quantity: {value!r}") from exc
        else:
            raise TypeError(f"IntQty expects str/int/Decimal, got {type(value).__name__}")
        if dec < 0 or dec != dec.to_integral_value():
            raise ValueError(f"expected a non-negative integer, got {dec}")
        return int(dec)

    @classmethod
    def from_int(cls, n: int) -> IntQty:
        """Construct from a Python integer (rejects negatives)."""
        return cls(n)

    # -- immutability -----------------------------------------------------
    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:  # pragma: no cover - guard
        raise AttributeError(f"{type(self).__name__} is immutable")

    # -- accessors --------------------------------------------------------
    @property
    def value(self) -> int:
        """The integer value."""
        return self._value

    def __int__(self) -> int:
        return self._value

    # -- dunders ----------------------------------------------------------
    def __str__(self) -> str:
        return str(self._value)

    def __repr__(self) -> str:
        return f"IntQty({self._value})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, IntQty):
            return self._value == other._value
        if isinstance(other, int) and not isinstance(other, bool):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)

    def __lt__(self, other: IntQty | int) -> bool:
        return self._value < self._other(other)

    def __le__(self, other: IntQty | int) -> bool:
        return self._value <= self._other(other)

    def __gt__(self, other: IntQty | int) -> bool:
        return self._value > self._other(other)

    def __ge__(self, other: IntQty | int) -> bool:
        return self._value >= self._other(other)

    @staticmethod
    def _other(other: Any) -> int:
        if isinstance(other, IntQty):
            return other._value
        if isinstance(other, int) and not isinstance(other, bool):
            return other
        raise TypeError(f"cannot compare IntQty with {type(other).__name__}")

    # -- pydantic integration --------------------------------------------
    @classmethod
    def _validate(cls, value: Any) -> IntQty:
        if isinstance(value, cls):
            return value
        return cls(value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        input_schema = core_schema.union_schema(
            [
                core_schema.is_instance_schema(cls),
                core_schema.str_schema(strict=True),
                core_schema.int_schema(strict=True),
                core_schema.is_instance_schema(Decimal),
            ]
        )
        return core_schema.no_info_after_validator_function(
            cls._validate,
            input_schema,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: str(v.value), return_schema=core_schema.str_schema()
            ),
        )
