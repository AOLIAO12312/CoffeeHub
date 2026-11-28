"""Validation and compilation of the scheduling solver's integer expressions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from ortools.sat.python import cp_model


INTEGER_LIMIT = (1 << 60) - 1
OPERATORS = ("<=", ">=", "==")


class InvalidSolveRequest(ValueError):
    def __init__(self, field: str, reason: str):
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


def require_integer(value: object, field: str, *, minimum: int = -INTEGER_LIMIT) -> int:
    if type(value) is not int or not minimum <= value <= INTEGER_LIMIT:
        raise InvalidSolveRequest(field, f"expected an integer in [{minimum}, {INTEGER_LIMIT}]")
    return value


def require_code(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise InvalidSolveRequest(field, "expected a nonempty string without surrounding whitespace")
    return value


def require_array(value: object, field: str) -> tuple:
    if not isinstance(value, (list, tuple)):
        raise InvalidSolveRequest(field, "expected an array")
    return tuple(value)


def require_object(value: object, field: str, keys: set[str] | None = None) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise InvalidSolveRequest(field, "expected an object with string keys")
    if keys is not None and (extra := value.keys() - keys):
        raise InvalidSolveRequest(f"{field}.{min(extra)}", "unsupported field")
    return value


@dataclass(frozen=True)
class LinearBound:
    expression: dict
    operator: str
    value: int
    rule_id: str | None = None


@dataclass(frozen=True)
class ObjectiveSpec:
    expression: dict
    priority: int = 1
    weight: int = 1
    objective_id: str | None = None
    description: str | None = None
    operator: str | None = None
    target: int | None = None


@dataclass(frozen=True)
class IntExpression:
    term: cp_model.LinearExpr | int
    low: int
    high: int

    @property
    def magnitude(self) -> int:
        return max(abs(self.low), abs(self.high))


def add_terms(terms: list[IntExpression], field: str) -> IntExpression:
    require_integer(sum(term.magnitude for term in terms), field, minimum=0)
    return IntExpression(sum(term.term for term in terms), sum(term.low for term in terms),
                         sum(term.high for term in terms))


def scale_term(term: IntExpression, factor: int, field: str) -> IntExpression:
    require_integer(term.magnitude * abs(factor), field, minimum=0)
    ends = (factor * term.low, factor * term.high)
    return IntExpression(factor * term.term, min(ends), max(ends))


def _nonlinear(model: cp_model.CpModel, term: IntExpression, metric: str) -> IntExpression:
    if metric == "positive_part":
        low, high = max(0, term.low), max(0, term.high)
    else:
        low = 0 if term.low <= 0 <= term.high else min(abs(term.low), abs(term.high))
        high = term.magnitude
    if low == high:
        return IntExpression(low, low, low)
    variable = model.new_int_var(low, high, metric)
    if metric == "positive_part":
        model.add_max_equality(variable, [0, term.term])
    else:
        model.add_abs_equality(variable, term.term)
    return IntExpression(variable, low, high)


def penalty(model: cp_model.CpModel, term: IntExpression, operator: str, target: int,
            field: str) -> IntExpression:
    target_term = IntExpression(target, target, target)
    if operator == ">=":
        difference = add_terms([target_term, scale_term(term, -1, field)], field)
    else:
        difference = add_terms([term, scale_term(target_term, -1, field)], field)
    return _nonlinear(model, difference, "abs" if operator == "==" else "positive_part")


def compile_expression(
    model: cp_model.CpModel, raw: object, field: str,
    resolve: Callable[[str, dict, str], IntExpression],
) -> IntExpression:
    remaining = 256

    def visit(node: object, path: str, depth: int) -> IntExpression:
        nonlocal remaining
        remaining -= 1
        if depth > 16 or remaining < 0:
            raise InvalidSolveRequest(path, "expression exceeds the depth or node limit")
        args = require_object(node, path)
        metric = require_code(args.get("metric"), f"{path}.metric")
        if metric == "constant":
            require_object(args, path, {"metric", "value"})
            value = require_integer(args.get("value"), f"{path}.value")
            return IntExpression(value, value, value)
        if metric == "add":
            require_object(args, path, {"metric", "terms"})
            children = require_array(args.get("terms"), f"{path}.terms")
            if not children or len(children) > remaining:
                raise InvalidSolveRequest(f"{path}.terms", "expected a nonempty array within the node limit")
            return add_terms([visit(child, f"{path}.terms[{index}]", depth + 1)
                              for index, child in enumerate(children)], path)
        if metric in ("scale", "abs", "positive_part"):
            keys = {"metric", "expression", "factor"} if metric == "scale" else {"metric", "expression"}
            require_object(args, path, keys)
            child = visit(args.get("expression"), f"{path}.expression", depth + 1)
            if metric == "scale":
                factor = require_integer(args.get("factor"), f"{path}.factor")
                return scale_term(child, factor, path)
            return _nonlinear(model, child, metric)
        result = resolve(metric, args, path)
        require_integer(result.magnitude, path, minimum=0)
        return result

    return visit(raw, field, 1)
