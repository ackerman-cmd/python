"""Create a local demo identity file with fresh opaque tokens (one per role)."""

import json
import secrets
from pathlib import Path


def main() -> None:
    path = Path("artifacts/lab3/auth.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    principals = [
        {"role": "student", "subject": "student-001"},
        {"role": "teacher", "subject": "teacher-001", "assignments": ["assignment-01"]},
    ]
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump({secrets.token_urlsafe(32): user for user in principals}, stream, indent=2)
    except FileExistsError:
        print(f"Using existing configuration at {path}")
    else:
        print(f"Created {path}")


if __name__ == "__main__":
    main()
