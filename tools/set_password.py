"""Add a user or change a password in config/users.json (only the salted PBKDF2 hash is saved).

    python tools/set_password.py rafi sre            # asks for the password twice
    python tools/set_password.py --demo              # (re)create the demo users from the team guide
"""
import getpass
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from chabagan.app.auth import hash_password  # noqa: E402

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "users.json")
DEMO = {"rafi": ("sre", "Rafi (SRE on call)", "Rafi@2026"),
        "rahim": ("platform", "Rahim (platform)", "Rahim@2026"),
        "mitu": ("manager", "Mitu (eng manager)", "Mitu@2026"),
        "guest": ("viewer", "Guest (read only)", "Guest@2026"),
        "auto-agent": ("agent", "Auto-agent (service account)", "Agent@2026")}


def load():
    try:
        with open(PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"_help": "salted PBKDF2-SHA256 hashes only; change with tools/set_password.py", "users": {}}


def save(d):
    with open(PATH, "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=2)
    print("saved", PATH)


if __name__ == "__main__":
    d = load()
    if sys.argv[1:] == ["--demo"]:
        for u, (role, name, pw) in DEMO.items():
            d["users"][u] = dict(role=role, name=name, **hash_password(pw))
    elif len(sys.argv) == 3:
        user, role = sys.argv[1].lower(), sys.argv[2]
        pw = getpass.getpass("password: ")
        if len(pw) < 8 or pw != getpass.getpass("again: "):
            sys.exit("passwords differ or shorter than 8 characters")
        d["users"][user] = dict(role=role, name=d["users"].get(user, {}).get("name", user), **hash_password(pw))
    else:
        sys.exit(__doc__)
    save(d)
