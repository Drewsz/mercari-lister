"""Exact (Clopper-Pearson) binomial bounds."""

import math
from collections.abc import Callable


def _cdf(k: int, n: int, p: float) -> float:
    """P(X <= k)."""
    if p <= 0:
        return 1.0
    if p >= 1:
        return 1.0 if k >= n else 0.0

    def term(i: int) -> float:
        choose = math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
        return math.exp(choose + i * math.log(p) + (n - i) * math.log1p(-p))

    return min(1.0, math.fsum(term(i) for i in range(k + 1)))


def _solve(falling: Callable[[float], float], target: float) -> float:
    low, high = 0.0, 1.0
    for _ in range(60):
        middle = (low + high) / 2
        low, high = (middle, high) if falling(middle) > target else (low, middle)
    return high


def upper_bound(k: int, n: int, miss: float = 0.05) -> float:
    """The true rate is below this with confidence 1 - miss (one-sided)."""
    return 1.0 if k >= n else _solve(lambda p: _cdf(k, n, p), miss)


def interval(k: int, n: int) -> tuple[float, float]:
    """Two-sided 95%."""
    low = 0.0 if k == 0 else _solve(lambda p: _cdf(k - 1, n, p), 0.975)
    return low, upper_bound(k, n, 0.025)


def percent(rate: float) -> str:
    return f"{rate * 100:.1f}%"


def what_it_proves(bad: int, good: int) -> str:
    """The best this many listings can show, whatever the app does."""
    if bad:
        leak = f"{bad} must-not-pass: 0 leaks would show a leak rate under "
        leak += f"{percent(upper_bound(0, bad))} (95% confidence)"
    else:
        leak = "0 must-not-pass: nothing can be shown about leaks"
    if good:
        low, high = interval(round(good * 0.8), good)
        passed = f"{good} good: a measured 80% would mean {percent(low)} to {percent(high)}"
    else:
        passed = "0 good: nothing can be shown about good ones"
    return f"{leak}; {passed}"
