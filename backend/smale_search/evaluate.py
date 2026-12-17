"""Dual Smale ratio for polynomials with prescribed critical points.

Normalization (as in the two-critical-point dossier): z0 = 0, P(0) = 0,
  P'(z) = prod_j (1 - z/c_j)^{m_j},   n = sum m_j,   d = n + 1,
  S_i = P(c_i)/c_i = int_0^1 prod_j (1 - t c_i/c_j)^{m_j} dt.
The dual mean value conjecture says  Q := d * max_i |S_i| >= 1.
Q is invariant under c -> beta*c, so we fix c_1 = 1.

`q_value` is fast floating point for search. `exact_q2` recomputes Q^2 with
exact rational arithmetic for rational critical points, so a reported Q < 1
from `certify` is a rigorous counterexample, not a rounding artifact.
"""
from fractions import Fraction
from functools import lru_cache

import numpy as np


@lru_cache(maxsize=None)
def _nodes(n: int):
    # Gauss-Legendre with N nodes is exact for polynomials of degree <= 2N-1.
    # Cached: recomputing them was most of the optimizer's time.
    x, w = np.polynomial.legendre.leggauss(n // 2 + 2)
    t, w = (x + 1) / 2, w / 2
    t.flags.writeable = w.flags.writeable = False
    return t, w


def ratios(c: np.ndarray, m: np.ndarray) -> np.ndarray:
    """Complex S_i for critical points c (nonzero, distinct) with multiplicities m."""
    t, w = _nodes(int(m.sum()))
    r = c[:, None] / c[None, :]                                   # r[i, j] = c_i / c_j
    vals = np.prod((1 - t[:, None, None] * r[None]) ** m[None, None, :], axis=2)
    return w @ vals


def q_value(c: np.ndarray, m: np.ndarray) -> float:
    return (int(m.sum()) + 1) * float(np.abs(ratios(c, m)).max())


def separation(c: np.ndarray) -> float:
    """Smallest relative distance between two critical points (0 = merging)."""
    k = len(c)
    return min(abs(c[i] - c[j]) / max(abs(c[i]), abs(c[j])) for i in range(k) for j in range(i + 1, k))


# --- exact Gaussian-rational arithmetic -------------------------------------
class GQ:
    """a + b i with a, b rational."""
    __slots__ = ("a", "b")

    def __init__(self, a, b=0):
        self.a, self.b = Fraction(a), Fraction(b)

    def __add__(self, o):
        return GQ(self.a + o.a, self.b + o.b)

    def __neg__(self):
        return GQ(-self.a, -self.b)

    def __mul__(self, o):
        return GQ(self.a * o.a - self.b * o.b, self.a * o.b + self.b * o.a)

    def __truediv__(self, o):
        den = o.a * o.a + o.b * o.b
        return GQ((self.a * o.a + self.b * o.b) / den, (self.b * o.a - self.a * o.b) / den)

    def norm2(self) -> Fraction:
        return self.a * self.a + self.b * self.b


def _poly_mul(p, q):
    out = [GQ(0) for _ in range(len(p) + len(q) - 1)]
    for i, x in enumerate(p):
        for j, y in enumerate(q):
            out[i + j] = out[i + j] + x * y
    return out


def exact_q2(c: list[GQ], m: list[int]) -> Fraction:
    """Exact Q^2 = d^2 * max_i |S_i|^2 for Gaussian-rational critical points."""
    d = sum(m) + 1
    best = Fraction(0)
    for ci in c:
        poly = [GQ(1)]
        for cj, mj in zip(c, m):
            factor = [GQ(1), -(ci / cj)]                            # 1 - (c_i/c_j) t
            for _ in range(mj):
                poly = _poly_mul(poly, factor)
        s = GQ(0)
        for k, coef in enumerate(poly):                             # int_0^1 t^k = 1/(k+1)
            s = s + coef * GQ(Fraction(1, k + 1))
        best = max(best, s.norm2())
    return d * d * best


def certify(c: np.ndarray, m: np.ndarray, denominator: int = 10**6) -> dict:
    """Round to rational points and decide Q < 1 exactly."""
    cq = [GQ(Fraction(round(z.real * denominator), denominator),
             Fraction(round(z.imag * denominator), denominator)) for z in c]
    if any(z.norm2() == 0 for z in cq) or len({(z.a, z.b) for z in cq}) < len(cq):
        return {"valid": False, "reason": "rounded points coincide or hit 0"}
    mi = [int(x) for x in m]
    q2 = exact_q2(cq, mi)
    return {
        "valid": True,
        "points": [[str(z.a), str(z.b)] for z in cq],
        "multiplicities": mi,
        "q_squared": f"{q2.numerator}/{q2.denominator}",
        "q": float(q2) ** 0.5,
        "counterexample": q2 < 1,
    }


def certify_result(r: dict) -> dict:
    """certify() for a search result dict ({"points": [[re, im], ...], "multiplicities": [...]})."""
    return certify(np.array([complex(*p) for p in r["points"]]), np.array(r["multiplicities"]))


def format_points(r: dict, digits: int = 5) -> str:
    """c_2..c_k of a result (c_1 = 1 is implied)."""
    return ", ".join(f"{a:+.{digits}f}{b:+.{digits}f}i" for a, b in r["points"][1:])
