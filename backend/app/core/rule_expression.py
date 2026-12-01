"""Automation rule expressions: a small arithmetic and boolean language.

Rules are typed by users, so they are never handed to Python's ``eval``. The text is
parsed with ``ast`` and only this subset is accepted:

- numbers (int/float) and ``True``/``False``
- names, looked up in the values given at evaluation time (sensor values, statistics)
- ``+ - * / // %``, unary ``- + not``, ``and``/``or``, comparisons ``< <= > >= == !=`` (chains too)
- calls to ``abs``, ``max``, ``min``, ``round`` with positional arguments only

Anything else (attributes, subscripts, strings, ``**``, lambdas, comprehensions, keyword
arguments, other calls) raises :class:`RuleExpressionError`, both when the rule is
validated and when it is evaluated.
"""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable, Mapping
from typing import Any

MAX_LENGTH = 500

_FUNCTIONS: dict[str, Callable[..., Any]] = {"abs": abs, "max": max, "min": min, "round": round}

_BINARY: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_UNARY: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
    ast.Not: operator.not_,
}

_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], Any]] = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}


class RuleExpressionError(ValueError):
    """The expression is not in the rule language, or cannot be evaluated."""


def _parse(text: str) -> ast.expr:
    if not isinstance(text, str) or not text.strip():
        raise RuleExpressionError("expression is empty")
    if len(text) > MAX_LENGTH:
        raise RuleExpressionError(f"expression longer than {MAX_LENGTH} characters")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise RuleExpressionError(f"invalid syntax: {e.msg}") from None
    _check(tree.body)
    return tree.body


def _check(node: ast.AST) -> None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool | int | float):
            return
        raise RuleExpressionError("only numbers and True/False are allowed as constants")
    if isinstance(node, ast.Name):
        return
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        _check(node.left)
        _check(node.right)
        return
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        _check(node.operand)
        return
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check(value)
        return
    if isinstance(node, ast.Compare) and all(type(op) in _COMPARE for op in node.ops):
        _check(node.left)
        for comparator in node.comparators:
            _check(comparator)
        return
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCTIONS
        and not node.keywords
        and not any(isinstance(a, ast.Starred) for a in node.args)
    ):
        for arg in node.args:
            _check(arg)
        return
    raise RuleExpressionError(f"'{type(node).__name__}' is not allowed in a rule expression")


def validate(text: str) -> None:
    """Raise :class:`RuleExpressionError` unless ``text`` is in the rule language."""
    _parse(text)


def evaluate(text: str, names: Mapping[str, float]) -> Any:
    """Evaluate ``text`` with ``names`` as the only variables."""
    node = _parse(text)
    try:
        return _eval(node, names)
    except RuleExpressionError:
        raise
    except (ArithmeticError, TypeError, ValueError) as e:
        raise RuleExpressionError(f"cannot evaluate: {e}") from None


def _eval(node: ast.expr, names: Mapping[str, float]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in ("True", "False"):  # pragma: no cover - parsed as Constant
            return node.id == "True"
        if node.id not in names:
            raise RuleExpressionError(f"unknown name '{node.id}'")
        value = names[node.id]
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise RuleExpressionError(f"value of '{node.id}' is not a finite number")
        return value
    if isinstance(node, ast.BinOp):
        return _BINARY[type(node.op)](_eval(node.left, names), _eval(node.right, names))
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval(node.operand, names))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for operand in node.values:
                result = _eval(operand, names)
                if not result:
                    return result
            return result
        result = False
        for operand in node.values:
            result = _eval(operand, names)
            if result:
                return result
        return result
    if isinstance(node, ast.Compare):
        left = _eval(node.left, names)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, names)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return _FUNCTIONS[node.func.id](*(_eval(a, names) for a in node.args))
    raise RuleExpressionError(f"'{type(node).__name__}' is not allowed in a rule expression")
