"""Numeric counterexample search for proposed real inequalities (CPU only).

A planner model may attach a numeric form to a lemma:
  {"variables": ["x", "y"], "assume": ["x >= 0"], "claim": "x**2 + y**2 >= 2*x*y - 1"}
Before any proof attempt, `screen` samples the domain and locally minimizes the
claim's margin. A found violation is a concrete counterexample candidate for
the critic; finding none proves nothing. Expressions are parsed with a strict
AST whitelist — model text is data here, never executable code.
"""
import ast
import math

import numpy as np
from scipy.optimize import minimize

MAX_VARS = 6
SAMPLES = 4000
REFINEMENTS = 12
TOLERANCE = 1e-9
_BIN = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
        ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
        ast.Pow: lambda a, b: a ** b}
# Elementwise numpy functions: one tree walk evaluates every sample point.
# Out-of-domain results (sqrt/log of negatives, 1/0) become nan/inf, which the
# objective treats as infeasible.
_CALLS = {"abs": np.abs, "min": np.minimum, "max": np.maximum, "sqrt": np.sqrt,
          "exp": np.exp, "log": np.log, "sin": np.sin, "cos": np.cos}
_RELATIONS = (ast.GtE, ast.Gt, ast.LtE, ast.Lt)


def _compile(tree: ast.AST, variables: list[str]):
    """AST-whitelisted evaluator for one expression node: (N, k) points -> (N,) values."""

    def value(node, env):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id == "pi":
                return math.pi  # the only named constant; pi(...) is not a call
            raise ValueError(f"허용되지 않은 이름: {node.id}")
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            return _BIN[type(node.op)](value(node.left, env), value(node.right, env))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = value(node.operand, env)
            return -v if isinstance(node.op, ast.USub) else v
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _CALLS and not node.keywords and len(node.args) <= 2):
            return _CALLS[node.func.id](*(value(a, env) for a in node.args))
        raise ValueError(f"허용되지 않은 구문: {ast.dump(node)[:80]}")

    def evaluate(points):
        points = np.atleast_2d(points)
        env = {v: points[:, i] for i, v in enumerate(variables)}
        with np.errstate(all="ignore"):
            result = np.asarray(value(tree, env), dtype=float)
        return np.broadcast_to(result, (len(points),))

    evaluate(np.ones(len(variables)))  # validate the whole tree once, fail fast
    return evaluate


def _margin(inequality: str, variables: list[str]):
    """claim 'L >= R' -> function returning L - R (negative = violated); '>' alike."""
    tree = ast.parse(inequality, mode="eval").body
    if not isinstance(tree, ast.Compare) or len(tree.ops) != 1 or not isinstance(tree.ops[0], _RELATIONS):
        raise ValueError("claim은 단일 부등식이어야 합니다 (>=, >, <=, <).")
    left, right = tree.left, tree.comparators[0]
    if isinstance(tree.ops[0], (ast.LtE, ast.Lt)):
        left, right = right, left
    strict = isinstance(tree.ops[0], (ast.Gt, ast.Lt))
    lhs, rhs = _compile(left, variables), _compile(right, variables)
    return (lambda point: lhs(point) - rhs(point)), strict


def screen(spec: dict, *, seed: int = 0) -> dict:
    """Search for a violation of spec's claim. 'no_violation_found' proves nothing."""
    variables = list(spec.get("variables") or [])
    if not 1 <= len(variables) <= MAX_VARS or len(set(variables)) != len(variables) \
            or not all(isinstance(v, str) and v.isidentifier() for v in variables):
        raise ValueError(f"variables는 서로 다른 식별자 1~{MAX_VARS}개여야 합니다.")
    margin, strict = _margin(str(spec["claim"]), variables)
    assumptions = [_margin(str(a), variables)[0] for a in spec.get("assume") or []]
    low, high = (float(b) for b in spec.get("domain") or [-10, 10])
    if not (math.isfinite(low) and math.isfinite(high) and low < high):
        raise ValueError("domain은 [최소, 최대] 범위여야 합니다.")

    def objectives(points):
        """Margin per point; inf where outside the box, infeasible, or undefined."""
        points = np.atleast_2d(points)
        ok = np.all((points >= low) & (points <= high), axis=1)
        for assumption in assumptions:
            ok &= assumption(points) >= -TOLERANCE
        values = margin(points)
        return np.where(ok & np.isfinite(values), values, np.inf)

    def violated(value):
        return value < -TOLERANCE or (strict and value <= 0)

    rng = np.random.default_rng(seed)
    points = rng.uniform(low, high, (SAMPLES, len(variables)))
    scores = objectives(points)
    starts = np.argsort(scores)[:REFINEMENTS]
    best_value, best_point = float(scores[starts[0]]), points[starts[0]]
    for start in starts:
        if violated(best_value) or not np.isfinite(scores[start]):
            break  # a violation can't be un-found; infeasible starts can't refine
        result = minimize(lambda x: float(objectives(x)[0]), points[start], method="Nelder-Mead",
                          options={"maxiter": 400, "xatol": 1e-10, "fatol": 1e-12})
        if result.fun < best_value:
            best_value, best_point = float(result.fun), result.x
    if best_value == float("inf"):
        return {"status": "no_feasible_point", "checked": SAMPLES}
    return {
        "status": "counterexample_candidate" if violated(best_value) else "no_violation_found",
        "point": {v: float(x) for v, x in zip(variables, best_point)},
        "margin": best_value,
        "checked": SAMPLES,
        "note": "부동소수점 탐색 결과입니다. 반례 후보는 정확 산술로, 증명은 Lean으로 확정하세요.",
    }
