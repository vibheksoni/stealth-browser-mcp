"""Syntax rules that keep hook code inside the request and HookAction objects."""

import ast
from datetime import date, datetime, timedelta

MAX_CODE_LENGTH = 20000
ALLOWED_NODES = (
    ast.Module, ast.Expression, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign, ast.AugAssign,
    ast.AnnAssign, ast.For, ast.While, ast.If, ast.Break, ast.Continue, ast.Pass, ast.Expr, ast.Try,
    ast.ExceptHandler, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Lambda, ast.IfExp, ast.Dict, ast.Set, ast.List,
    ast.Tuple, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.Compare, ast.Call,
    ast.keyword, ast.FormattedValue, ast.JoinedStr, ast.Constant, ast.Attribute, ast.Subscript, ast.Slice,
    ast.Starred, ast.Name, ast.NamedExpr, ast.expr_context, ast.boolop, ast.unaryop, ast.cmpop, ast.operator,
)
BLOCKED_OPERATORS = (ast.Pow, ast.LShift)
VALUE_TYPES = (str, bytes, int, float, dict, list, tuple, set, date, datetime, timedelta)
HOOK_ATTRIBUTES = {
    "action", "url", "method", "headers", "body", "status_code", "post_data", "fnmatch", "fnmatchcase",
}
ALLOWED_ATTRIBUTES = (
    {name for value_type in VALUE_TYPES for name in dir(value_type) if not name.startswith("_")} | HOOK_ATTRIBUTES
) - {"format", "format_map"}
PROVIDED_NAMES = {"HookAction", "datetime", "fnmatch"}


def check_hook_code(code: str, mode: str = "exec") -> ast.AST:
    """
    Parse hook code and reject syntax that could reach Python internals.

    Args:
        code (str): Hook function source, or a condition expression.
        mode (str): "exec" for functions and "eval" for expressions.

    Returns:
        ast.AST: Parsed code that is safe to compile.

    Raises:
        ValueError: If the code is invalid or uses anything outside the allowed syntax.
    """
    if not isinstance(code, str) or len(code) > MAX_CODE_LENGTH:
        raise ValueError(f"hook code must be a string of at most {MAX_CODE_LENGTH} characters")
    try:
        tree = ast.parse(code.strip() if mode == "eval" else code, mode=mode)
        nodes = list(ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        raise ValueError(f"invalid hook code: {error}") from error
    for node in nodes:
        problem = _find_problem(node)
        if problem:
            raise ValueError(
                f"hook code cannot use {problem}. Set STEALTH_ALLOW_CODE_HOOKS=1 to run unrestricted Python hooks"
            )
    return tree


def _find_problem(node: ast.AST) -> str:
    """
    Describe what is not allowed about one syntax node.

    Args:
        node (ast.AST): Node to check.

    Returns:
        str: Description, or an empty string when the node is allowed.
    """
    if not isinstance(node, ALLOWED_NODES) or isinstance(node, BLOCKED_OPERATORS):
        return type(node).__name__
    if isinstance(node, ast.Attribute):
        if node.attr not in ALLOWED_ATTRIBUTES:
            return f"the attribute {node.attr}"
        if not isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name) and node.value.id in PROVIDED_NAMES:
            return f"assignment to {node.value.id}"
    names = {
        ast.Name: "id", ast.FunctionDef: "name", ast.arg: "arg", ast.keyword: "arg", ast.ExceptHandler: "name",
    }
    name = getattr(node, names.get(type(node), ""), None) if type(node) in names else None
    if name and name.startswith("__"):
        return f"the name {name}"
    if isinstance(node, ast.FunctionDef) and node.decorator_list:
        return "decorators"
    return ""
