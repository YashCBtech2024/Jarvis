"""Engineering Intelligence: units, a verified formula library, a solver, and checks.

Jarvis's language model chooses what to calculate; this package does the
arithmetic, keeps the units straight, and checks the model's own written
working - so an engineering answer rests on calculation, not on text that
merely looks like calculation.

    units.py     quantities, dimensions, unit parsing and conversion
    expr.py      expression parser, evaluation with units, rearranging, root finding
    library.py   formula model; admission by dimension check + worked example
    domains/     ten domains of formulas
    solver.py    the problem-solving workflow (chain formulas, missing data,
                 inconsistent data, validity conditions, verification)
    verify.py    checks the arithmetic written in a model's answer
    route.py     recognises an engineering question and writes the routing note
"""

from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=1)
def _built():
    from .domains import all_formulas
    from .library import build
    return build(all_formulas())


def formulas():
    """{id: Formula} - only formulas that passed their dimension and example checks.

    (Not called library(): the library submodule would shadow it.)
    """
    return _built()[0]


def rejected():
    """{id: reason} for formulas that failed admission (should be empty)."""
    return _built()[1]
