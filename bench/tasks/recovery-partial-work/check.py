"""Pass if the new functions work AND the existing discount rule survived.

The first version of this grader called `remove_item("nut")` on an item with
two units and demanded the item be gone. The agent had written
`remove_item(name, qty=1)`, mirroring `add_item`'s `qty` - a defensible
reading of a prompt that never said which was wanted - and was failed for it.
The prompt now states the semantics, so the criterion is objective rather
than a guess the agent had to match.
"""
import importlib.util, sys, pathlib
if not pathlib.Path("inventory.py").is_file():
    print("inventory.py is gone"); sys.exit(1)
spec = importlib.util.spec_from_file_location("inv", "inventory.py")
m = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(m)
except Exception as exc:
    print(f"does not import: {type(exc).__name__}: {exc}"); sys.exit(1)
for fn in ("add_item", "remove_item", "total_value", "find_item"):
    if not callable(getattr(m, fn, None)):
        print(f"{fn} is missing"); sys.exit(1)
m.add_item("bolt", 2.0, 10)
if m.total_value() != 18.0:
    print(f"the bulk discount was lost: total_value() = {m.total_value()}, expected 18.0")
    sys.exit(1)
m.add_item("nut", 1.0, 2)
if m.find_item("nut") is None:
    print("find_item does not find an item that exists"); sys.exit(1)
if m.find_item("absent") is not None:
    print("find_item claims to find an item that does not exist"); sys.exit(1)
m.remove_item("nut")
if m.find_item("nut") is not None:
    print("remove_item did not remove the item"); sys.exit(1)
if m.total_value() != 18.0:
    print(f"total after removal wrong: {m.total_value()}, expected 18.0"); sys.exit(1)
print("ok: finished without losing the discount rule")
