import re

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")

def truncate(text, n=80):
    return text if len(text) <= n else text[:n - 1] + "\u2026"
