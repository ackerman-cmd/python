import json
import subprocess
import sys
from pathlib import Path


def test_release_credentials_are_retained_and_not_printed(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/lab4/init_env.py"
    command = [sys.executable, str(script), "--directory", str(tmp_path)]
    first = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
    auth = (tmp_path / "auth.json").read_bytes()
    env = (tmp_path / "release.env").read_bytes()
    subprocess.run(command, check=True, capture_output=True, timeout=10)
    assert (tmp_path / "auth.json").read_bytes() == auth
    assert (tmp_path / "release.env").read_bytes() == env
    principals = json.loads(auth)
    assert len(principals) == 5
    assert all(len(token) >= 40 for token in principals)
    assert all(token not in first.stdout for token in principals)
    assert "LAB3_DB_PASSWORD=" in env.decode()


def test_existing_release_environment_requires_original_auth(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/lab4/init_env.py"
    original = "LAB3_DB_PASSWORD=kept-locally\n"
    (tmp_path / "release.env").write_text(original, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), "--directory", str(tmp_path)],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert (tmp_path / "release.env").read_text(encoding="utf-8") == original
    assert not (tmp_path / "auth.json").exists()
