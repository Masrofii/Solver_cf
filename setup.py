"""
Bootstrap: ensures all directories and placeholder files exist, then
opens INSTRUCTIONS.html in the default browser.
Run once on a fresh clone: python setup.py
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys

DIRS = [
    "gologin_farm",
    "storage",
    "tests",
    "systemd",
]

PLACEHOLDERS: dict[str, str] = {
    "storage/accounts.json": "[]",
    "storage/.gitkeep": "",
}


def ensure_dirs() -> None:
    for d in DIRS:
        pathlib.Path(d).mkdir(parents=True, exist_ok=True)
        print(f"  dir:    {d}/")


def write_placeholders() -> None:
    for rel, content in PLACEHOLDERS.items():
        p = pathlib.Path(rel)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            print(f"  created: {rel}")
        else:
            print(f"  exists:  {rel}")


def open_instructions() -> None:
    guide = pathlib.Path("INSTRUCTIONS.html").resolve()
    if not guide.exists():
        print("\nINSTRUCTIONS.html not found — run was not in project root.")
        return
    print(f"\nOpening {guide} …")
    if sys.platform == "win32":
        os.startfile(str(guide))
    elif sys.platform == "darwin":
        subprocess.run(["open", str(guide)], check=False)
    else:
        subprocess.run(["xdg-open", str(guide)], check=False)


def main() -> None:
    print("=== GoLogin Farm Bootstrap ===\n")
    ensure_dirs()
    write_placeholders()
    print("\nAll directories ready.")
    print("Next steps:")
    print("  1. Fill config.yaml (bot_token, api_key, allowed_user_ids)")
    print("  2. Add proxies to storage/proxies.txt")
    print("  3. pip install -r requirements.txt")
    print("  4. patchright install chromium")
    print("  5. pytest")
    print("  6. python run.py health")
    open_instructions()


if __name__ == "__main__":
    main()
