#!/usr/bin/env python3
"""Level repulsion for job starts (operator 2026-11-27, Khan《黎曼猜想的前世今生》EP11 yQmAYyvB7Xk).

Riemann zeros, and GUE eigenvalues, repel: their normalised spacings follow the Wigner surmise
p(s) = (32/pi^2) s^2 exp(-4 s^2 / pi), so near-coincident pairs almost never occur. Independent
(Poisson) events clump: p(s) = exp(-s). On this box clumping is the failure mode - power loss comes
from combined simultaneous load - so heavy starts should look like GUE, not Poisson.

clump_share(times) = share of normalised gaps below A (0.25 of the mean gap).
References at A = 0.25: Poisson 1 - e^-A = 22.1 %, GOE 1 - e^(-pi A^2 / 4) = 4.8 %, GUE ~ 1.6 %.
Pure, no I/O. python spacing.py <epoch> <epoch> ...   prints the share and the three references.
"""
from __future__ import annotations

import math
import sys

A = 0.25


def gaps(times) -> list[float]:
    t = sorted(float(x) for x in times)
    return [b - a for a, b in zip(t, t[1:])]


def normalized(times) -> list[float]:
    g = gaps(times)
    mean = sum(g) / len(g) if g else 0.0
    return [x / mean for x in g] if mean > 0 else [0.0 for _ in g]


def clump_share(times, a: float = A) -> float | None:
    """Share of normalised gaps below a; None with fewer than 3 events (no mean to normalise by)."""
    s = normalized(times)
    if len(s) < 2:
        return None
    return sum(1 for x in s if x < a) / len(s)


def poisson_cdf(a: float = A) -> float:
    return 1.0 - math.exp(-a)


def goe_cdf(a: float = A) -> float:
    return 1.0 - math.exp(-math.pi * a * a / 4.0)


def gue_cdf(a: float = A, steps: int = 400) -> float:
    """Integral of the GUE Wigner surmise from 0 to a (Simpson; steps even)."""
    f = lambda s: 32.0 / math.pi ** 2 * s * s * math.exp(-4.0 * s * s / math.pi)  # noqa: E731
    h = a / steps
    tot = f(0.0) + f(a) + sum((4 if i % 2 else 2) * f(i * h) for i in range(1, steps))
    return tot * h / 3.0


def min_gap(times) -> float | None:
    g = gaps(times)
    return min(g) if g else None


def line(times) -> str:
    c = clump_share(times)
    if c is None:
        return "spacing: <3 events"
    return (f"clump {c:.1%} of {len(times) - 1} gaps (<{A}x mean); Poisson {poisson_cdf():.1%} "
            f"GOE {goe_cdf():.1%} GUE {gue_cdf():.1%}; min gap {min_gap(times):.0f}s")


if __name__ == "__main__":
    print(line([float(x) for x in sys.argv[1:]]))
