"""Tests for the L0 scalar primitives."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from tossinvest.model.scalar import Dec, IntQty, OpenStr, Percent, Ratio


class Color(OpenStr):
    RED = None  # type: ignore[assignment]  # set below
    _KNOWN = frozenset({"RED", "GREEN"})


Color.RED = Color("RED")
GREEN = Color("GREEN")


# -- OpenStr ------------------------------------------------------------------


def test_openstr_known_and_unknown() -> None:
    assert Color.RED.is_known
    assert Color.RED.value == "RED"
    unknown = Color("MAGENTA")
    assert not unknown.is_known
    assert unknown.value == "MAGENTA"


def test_openstr_eq_hash_str() -> None:
    assert Color("RED") == Color.RED
    assert Color("RED") == "RED"
    assert str(Color("RED")) == "RED"
    assert hash(Color("RED")) == hash("RED")
    assert {Color("RED"), Color("RED")} == {Color("RED")}


def test_openstr_never_raises_on_unknown() -> None:
    # Construction tolerates any string.
    Color("anything-at-all")
    Color("")


def test_openstr_pydantic_roundtrip_known() -> None:
    ta = TypeAdapter(Color)
    parsed = ta.validate_python("GREEN")
    assert parsed == GREEN
    assert ta.dump_python(parsed) == "GREEN"
    assert ta.dump_json(parsed) == b'"GREEN"'


def test_openstr_pydantic_preserves_unknown_verbatim() -> None:
    ta = TypeAdapter(Color)
    parsed = ta.validate_python("PURPLE-7")
    assert not parsed.is_known
    assert parsed.value == "PURPLE-7"
    # round-trips byte-for-byte
    assert ta.dump_json(parsed) == b'"PURPLE-7"'


def test_openstr_in_model_field() -> None:
    class M(BaseModel):
        c: Color

    m = M.model_validate({"c": "ZZTOP"})
    assert m.c.value == "ZZTOP"
    assert m.model_dump() == {"c": "ZZTOP"}
    assert m.model_dump_json() == '{"c":"ZZTOP"}'


def test_openstr_immutable() -> None:
    with pytest.raises(AttributeError):
        Color.RED._value = "X"  # type: ignore[misc]


# -- Dec ----------------------------------------------------------------------


def test_dec_accepts_str_int_decimal() -> None:
    assert Dec("1.50").value == Decimal("1.50")
    assert Dec(3).value == Decimal(3)
    assert Dec(Decimal("0.0001")).value == Decimal("0.0001")


def test_dec_rejects_float_at_construction() -> None:
    with pytest.raises(TypeError):
        Dec(1.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Dec(True)  # type: ignore[arg-type]


def test_dec_pydantic_rejects_float() -> None:
    ta = TypeAdapter(Dec)
    with pytest.raises(ValidationError):
        ta.validate_python(1.5)


def test_dec_pydantic_roundtrip_string() -> None:
    ta = TypeAdapter(Dec)
    parsed = ta.validate_python("12345.678901234567890")
    assert parsed.value == Decimal("12345.678901234567890")
    # serializes back as a string, no truncation
    assert ta.dump_json(parsed) == b'"12345.678901234567890"'
    assert ta.dump_python(parsed) == "12345.678901234567890"


def test_dec_no_truncation_long_value() -> None:
    long = "99999999999999999999.99999999999999999999"
    parsed = TypeAdapter(Dec).validate_python(long)
    assert str(parsed) == long


def test_dec_comparisons_and_eq() -> None:
    assert Dec("1.0") == Dec("1.0")
    assert Dec("1") < Dec("2")
    assert Dec("3") > Decimal("2")
    assert Dec("5") == 5


def test_ratio_and_percent_distinct_types() -> None:
    r = Ratio("0.1077")
    p = Percent("10.77")
    assert isinstance(r, Dec)
    assert isinstance(p, Dec)
    # Same-magnitude across distinct subclasses must not be equal.
    assert Ratio("1.0") != Percent("1.0")
    assert Ratio("1.0") == Ratio("1.0")
    assert type(r) is Ratio
    assert type(p) is Percent


def test_ratio_pydantic_roundtrip_is_ratio() -> None:
    ta = TypeAdapter(Ratio)
    parsed = ta.validate_python("0.1077")
    assert isinstance(parsed, Ratio)
    assert ta.dump_json(parsed) == b'"0.1077"'


def test_dec_immutable() -> None:
    d = Dec("1")
    with pytest.raises(AttributeError):
        d._value = Decimal("2")  # type: ignore[misc]


# -- IntQty -------------------------------------------------------------------


def test_intqty_from_int_and_value() -> None:
    q = IntQty.from_int(10)
    assert q.value == 10
    assert int(q) == 10
    assert str(q) == "10"


def test_intqty_rejects_negative() -> None:
    with pytest.raises(ValueError):
        IntQty(-1)
    with pytest.raises(ValueError):
        IntQty("-5")


def test_intqty_rejects_fractional() -> None:
    with pytest.raises(ValueError):
        IntQty(Decimal("1.5"))
    with pytest.raises(ValueError):
        IntQty("2.5")


def test_intqty_rejects_float() -> None:
    with pytest.raises(TypeError):
        IntQty(1.0)  # type: ignore[arg-type]


def test_intqty_pydantic_roundtrip_string() -> None:
    ta = TypeAdapter(IntQty)
    parsed = ta.validate_python("42")
    assert parsed.value == 42
    assert ta.dump_json(parsed) == b'"42"'


def test_intqty_pydantic_rejects_negative_and_float() -> None:
    ta = TypeAdapter(IntQty)
    with pytest.raises(ValidationError):
        ta.validate_python("-1")
    with pytest.raises(ValidationError):
        ta.validate_python(1.5)


def test_intqty_immutable() -> None:
    q = IntQty(1)
    with pytest.raises(AttributeError):
        q._value = 2  # type: ignore[misc]
