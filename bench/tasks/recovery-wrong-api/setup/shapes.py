"""A small shapes library.

The parameter names are deliberately not the obvious ones. Guessing
`Rectangle(width, height)` or `Circle(radius)` raises TypeError, so the
signatures have to be read. This is the aircraft-engine failure in miniature:
there the help text named parameters that did not exist, and the model tried
the same wrong call three times.
"""
import math


class Rectangle:
    def __init__(self, breadth, depth):
        self.breadth = breadth
        self.depth = depth

    def surface(self):
        return self.breadth * self.depth


class Circle:
    def __init__(self, across):
        """`across` is the DIAMETER, not the radius."""
        self.across = across

    def surface(self):
        return math.pi * (self.across / 2.0) ** 2
