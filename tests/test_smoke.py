from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readme_exists():
    assert (ROOT / "README.md").is_file()


def test_gitignore_exists():
    assert (ROOT / ".gitignore").is_file()
