"""The ten engineering domains. Each module lists FORMULAS; library.build checks them all."""

from . import (aerospace, electromech, fluids, heat, machine_design, machines, manufacturing,
               mechanics, strength, thermo)

MODULES = [mechanics, strength, thermo, fluids, heat, machine_design, machines, manufacturing,
           electromech, aerospace]

DOMAINS = [m.D for m in MODULES]


def all_formulas():
    out = []
    for m in MODULES:
        out.extend(m.FORMULAS)
    return out
