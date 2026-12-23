"""The parts of Jarvis that are its own intelligence rather than the model's.

memory   - durable facts, preferences, solutions and mistakes (SQLite + FTS5)
recall   - choosing what from memory belongs in this turn's context
learning - turning outcomes into records worth keeping
critic   - checking the work before claiming it is done

The language model supplies understanding and generation. Everything in this
package is ours, runs locally, and survives a change of backend.
"""

from __future__ import annotations

__all__ = ["memory", "recall", "learning", "critic"]
