"""Restricted expressions for dynamic hook conditions."""

import ast
import operator
from typing import Any, Callable, Dict

MAX_CONDITION_LENGTH = 1000
COMPARISONS: Dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
FUNCTIONS = {"len": len, "str": str}
STRING_METHODS = {"lower", "upper", "strip", "startswith", "endswith"}


def parse_condition(condition: str) -> ast.expr:
    """
    Parse a hook condition and reject anything outside the allowed syntax.

    Args:
        condition (str): Expression over the request dictionary.

    Returns:
        ast.expr: Validated expression.

    Raises:
        ValueError: If the expression is invalid or uses other syntax.
    """
    if not isinstance(condition, str) or len(condition) > MAX_CONDITION_LENGTH:
        raise ValueError(f"custom_condition must be a string of at most {MAX_CONDITION_LENGTH} characters")
    try:
        expression = ast.parse(condition.strip(), mode="eval").body
        _validate(expression)
    except (SyntaxError, RecursionError, MemoryError) as error:
        raise ValueError(f"custom_condition is not a valid expression: {error}") from error
    return expression


def _validate(node: ast.expr) -> None:
    """
    Validate one expression node and its children.

    Args:
        node (ast.expr): Node to check.
    """
    if isinstance(node, ast.Constant):
        children = []
    elif isinstance(node, ast.Name) and node.id == "request":
        children = []
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        children = node.elts
    elif isinstance(node, ast.BoolOp):
        children = node.values
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        children = [node.operand]
    elif isinstance(node, ast.Compare) and all(type(op) in COMPARISONS for op in node.ops):
        children = [node.left, *node.comparators]
    elif isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
        children = [node.value, node.slice]
    elif isinstance(node, ast.Call) and not node.keywords and isinstance(node.func, ast.Name):
        if node.func.id not in FUNCTIONS or len(node.args) != 1:
            raise ValueError(f"custom_condition cannot call {node.func.id}")
        children = node.args
    elif isinstance(node, ast.Call) and not node.keywords and isinstance(node.func, ast.Attribute):
        if node.func.attr not in STRING_METHODS | {"get"}:
            raise ValueError(f"custom_condition cannot call {node.func.attr}")
        children = [node.func.value, *node.args]
    else:
        raise ValueError(f"custom_condition cannot use {type(node).__name__}")
    for child in children:
        _validate(child)


def evaluate_condition(node: ast.expr, request: Dict[str, Any]) -> Any:
    """
    Evaluate an expression returned by parse_condition.

    Args:
        node (ast.expr): Validated expression.
        request (Dict[str, Any]): Request fields the expression can read.

    Returns:
        Any: Expression result.
    """
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return request
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [evaluate_condition(item, request) for item in node.elts]
    if isinstance(node, ast.BoolOp):
        stop_on = isinstance(node.op, ast.Or)
        result = None
        for value in node.values:
            result = evaluate_condition(value, request)
            if bool(result) is stop_on:
                break
        return result
    if isinstance(node, ast.UnaryOp):
        return not evaluate_condition(node.operand, request)
    if isinstance(node, ast.Compare):
        left = evaluate_condition(node.left, request)
        for op, comparator in zip(node.ops, node.comparators):
            right = evaluate_condition(comparator, request)
            if not COMPARISONS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Subscript):
        return evaluate_condition(node.value, request)[evaluate_condition(node.slice, request)]
    arguments = [evaluate_condition(argument, request) for argument in node.args]
    if isinstance(node.func, ast.Name):
        return FUNCTIONS[node.func.id](*arguments)
    target = evaluate_condition(node.func.value, request)
    if not isinstance(target, dict if node.func.attr == "get" else str):
        raise TypeError(f"{node.func.attr} is not available on {type(target).__name__}")
    return getattr(target, node.func.attr)(*arguments)
