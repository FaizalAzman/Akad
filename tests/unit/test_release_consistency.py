"""Issue #32: every place that names the version must agree, so that a merged
version bump releases one consistent version (tag, PyPI, GitHub release)."""
from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

import akad

ROOT = Path(__file__).resolve().parents[2]
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _pyproject_version() -> str:
    return str(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def _changelog_versions() -> list[str]:
    return re.findall(r"^## \[([^\]]+)\]", _changelog(), re.MULTILINE)


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def test_pyproject_is_semver():
    assert SEMVER.match(_pyproject_version())


def test_package_version_matches_pyproject():
    assert akad.__version__ == _pyproject_version()


def test_lockfile_matches_pyproject():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    own = next(p for p in lock["package"] if p["name"] == "akad-framework")
    assert own["version"] == _pyproject_version(), "run `uv lock` after bumping the version"


def test_newest_changelog_entry_is_the_current_version():
    versions = _changelog_versions()
    assert versions, "CHANGELOG.md has no version headings"
    assert versions[0] == _pyproject_version(), "add a CHANGELOG.md section for the new version"
    assert re.search(
        rf"^## \[{re.escape(versions[0])}\] - \d{{4}}-\d{{2}}-\d{{2}}$", _changelog(), re.MULTILINE,
    ), "the newest CHANGELOG heading needs a date: ## [x.y.z] - YYYY-MM-DD"


def test_changelog_versions_are_released_unique_and_descending():
    versions = _changelog_versions()
    assert all(SEMVER.match(v) for v in versions), f"non-version heading in {versions}"
    assert len(versions) == len(set(versions))
    assert versions == sorted(versions, key=_key, reverse=True)


def test_readme_footer_matches_pyproject():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"*akad-framework v{_pyproject_version()}*" in readme


def test_release_notes_script_finds_the_current_section():
    spec = importlib.util.spec_from_file_location("changelog_section", ROOT / ".github/scripts/changelog_section.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    notes = module.section(_changelog(), _pyproject_version())
    assert notes and not notes.startswith("## ")
    assert module.section(_changelog(), "0.0.0") is None
