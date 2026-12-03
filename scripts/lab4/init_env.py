import argparse
import json
import secrets
from pathlib import Path


def initialize(directory: Path, api_port: int = 8000, database_port: int = 55432) -> Path:
    if not 1 <= api_port <= 65535 or not 1 <= database_port <= 65535:
        raise ValueError("Ports must be between 1 and 65535")
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    env_file = directory / "release.env"
    auth_file = directory / "auth.json"
    if env_file.exists():
        if not auth_file.is_file():
            raise FileNotFoundError("Existing release.env requires its original auth.json")
        return env_file
    users = [
        {"role": "student", "subject": "student-001"},
        {"role": "student", "subject": "student-002"},
        {"role": "teacher", "subject": "teacher-001", "assignments": ["assignment-01"]},
        {"role": "teacher", "subject": "teacher-002", "assignments": ["assignment-01"]},
        {"role": "teacher", "subject": "teacher-other", "assignments": ["assignment-other"]},
    ]
    if not auth_file.exists():
        with auth_file.open("x", encoding="utf-8") as stream:
            json.dump({secrets.token_urlsafe(32): user for user in users}, stream, indent=2)
        auth_file.chmod(0o644)
    auth_path = auth_file.resolve().as_posix().replace("'", "\\'")
    content = (
        f"LAB3_DB_PASSWORD={secrets.token_hex(24)}\n"
        f"LAB3_DB_PORT={database_port}\n"
        f"LAB4_API_PORT={api_port}\n"
        f"LAB4_AUTH_FILE='{auth_path}'\n"
        "LAB4_MAX_ATTEMPTS=3\n"
    )
    with env_file.open("x", encoding="utf-8") as stream:
        stream.write(content)
    env_file.chmod(0o600)
    return env_file


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=Path("artifacts/lab4"))
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--database-port", type=int, default=55432)
    args = parser.parse_args()
    path = initialize(args.directory, args.api_port, args.database_port)
    print(f"Release environment ready at {path}. Credentials retained locally.")


if __name__ == "__main__":
    main()
