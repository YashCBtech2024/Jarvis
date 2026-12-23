import re

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)

def is_valid_email(address):
    """True when `address` looks like a deliverable email address."""
    return bool(_EMAIL.match(address or ""))

def is_valid_port(value):
    return isinstance(value, int) and 1 <= value <= 65535
