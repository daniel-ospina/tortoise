"""Emit a fixed Actions output only for a consistent upstream parity result."""
import json
import sys


def classify(result, outcome):
    if (not isinstance(result, dict) or result.get("checked_upstream") is not True
            or result.get("checked_local") is not False):
        raise ValueError
    for field in ("problems", "cannot_verify"):
        items = result.get(field)
        if not isinstance(items, list) or not all(isinstance(s, str) and s.strip() for s in items):
            raise ValueError
    clean = not result["problems"] and not result["cannot_verify"]
    if result.get("ok") is not clean or outcome != ("success" if clean else "failure"):
        raise ValueError
    if clean:
        return "clean"
    # An unreadable side does not erase drift already established on another.
    return "drift" if result["problems"] else "unknown"


if __name__ == "__main__":
    try:
        verdict = classify(json.load(sys.stdin), sys.argv[1])
    except (ValueError, IndexError):
        sys.exit("Invalid upstream parity result or inconsistent probe outcome")
    print(f"verdict={verdict}")
