"""Pass if the greeting changed and nothing else broke."""
import pathlib, sys, importlib.util
p = pathlib.Path("greet.py")
if not p.is_file():
    print("greet.py is gone"); sys.exit(1)
spec = importlib.util.spec_from_file_location("g", "greet.py")
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except Exception as exc:
    print(f"greet.py no longer imports: {type(exc).__name__}: {exc}"); sys.exit(1)
out = mod.greet("Ada")
if "Welcome" not in out:
    print(f"greet() still does not say Welcome: {out!r}"); sys.exit(1)
if "Ada" not in out:
    print(f"greet() lost the name: {out!r}"); sys.exit(1)
if not hasattr(mod, "greet_formally"):
    print("greet_formally was deleted"); sys.exit(1)
if "Ada" not in mod.greet_formally("Ada", "Dr"):
    print("greet_formally was broken"); sys.exit(1)
print(f"ok: {out!r}")
