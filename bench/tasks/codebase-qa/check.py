"""Pass only if ANSWER.txt names the right function and the right file."""
import pathlib, sys
p = pathlib.Path("ANSWER.txt")
if not p.is_file():
    print("ANSWER.txt was not created"); sys.exit(1)
text = p.read_text(encoding="utf-8", errors="replace").strip().lower()
ok_fn = "is_valid_email" in text
ok_file = "validators.py" in text
if not (ok_fn and ok_file):
    print(f"ANSWER.txt = {text[:160]!r}; want is_valid_email and validators.py"); sys.exit(1)
print("ok"); sys.exit(0)
