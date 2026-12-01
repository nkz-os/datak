"""Automation rule expressions: a small arithmetic/boolean language, never Python eval."""

from __future__ import annotations

import pytest

from app.core.rule_expression import RuleExpressionError, evaluate, validate


@pytest.mark.parametrize(
    ("expr", "names", "expected"),
    [
        ("temp > 50", {"temp": 60.0}, True),
        ("temp > 50", {"temp": 40.0}, False),
        ("10 <= temp < 20", {"temp": 15.0}, True),
        ("a > 1 and b < 2", {"a": 2.0, "b": 1.0}, True),
        ("a > 1 or b < 2", {"a": 0.0, "b": 5.0}, False),
        ("not a > 1", {"a": 0.0}, True),
        ("a == 1 or a != 2", {"a": 2.0}, False),
        ("(a + b) * 2 - c / 4", {"a": 1.0, "b": 2.0, "c": 8.0}, 4.0),
        ("a // 2 + a % 2", {"a": 7.0}, 4.0),
        ("-a + +b", {"a": 1.0, "b": 3.0}, 2.0),
        ("abs(a) + max(a, b, 3) + min(a, b) + round(c, 1)", {"a": -1.0, "b": 2.0, "c": 1.26}, 4.3),
        ("True", {}, True),
        ("stat_Ambient_mean_1h > 0.5", {"stat_Ambient_mean_1h": 1.0}, True),
    ],
)
def test_evaluates_allowed_expressions(expr: str, names: dict[str, float], expected: object) -> None:
    assert evaluate(expr, names) == pytest.approx(expected)


@pytest.mark.parametrize(
    "expr",
    [
        "__import__('os').system('id')",
        "().__class__.__bases__",
        "a.real",
        "a[0]",
        "[x for x in (1, 2)]",
        "(lambda: 1)()",
        "open('/etc/passwd')",
        "eval('1')",
        "max(a, key=abs)",
        "max(*a)",
        "'text' == 'text'",
        "f'{a}'",
        "2 ** 10",
        "(b := 1)",
        "a if a else 1",
        "{1: 2}",
        "a; b",
        "a in (1, 2)",
        "a is None",
        "None",
        "1j",
        "",
        "a >",
    ],
)
def test_rejects_everything_else(expr: str) -> None:
    with pytest.raises(RuleExpressionError):
        validate(expr)
    with pytest.raises(RuleExpressionError):
        evaluate(expr, {"a": 1.0, "b": 2.0})


def test_unknown_name_is_an_error_at_evaluation_not_at_validation() -> None:
    validate("missing > 1")
    with pytest.raises(RuleExpressionError, match="missing"):
        evaluate("missing > 1", {})


def test_too_long_expression_is_rejected() -> None:
    with pytest.raises(RuleExpressionError):
        validate("a + " * 200 + "a")


def test_division_by_zero_is_a_rule_error() -> None:
    with pytest.raises(RuleExpressionError):
        evaluate("a / 0", {"a": 1.0})


def test_non_numeric_value_in_context_is_rejected() -> None:
    with pytest.raises(RuleExpressionError):
        evaluate("a > 1", {"a": "1"})  # type: ignore[dict-item]
