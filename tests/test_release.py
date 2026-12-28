"""The release script: what number a merge into main becomes, and where it is written.

Not SDK code, but it decides every version this package is published under, and a wrong guess there
is the one mistake PyPI never lets anybody take back.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "release", Path(__file__).resolve().parents[1] / ".github" / "scripts" / "release.py")
release = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(release)


@pytest.mark.parametrize("subject, body, bump", [
    ("feat: add EDS", "", release.MINOR),
    ("feat(esm): copy-bucket", "", release.MINOR),
    ("fix: a typo", "", release.PATCH),
    ("docs: README", "", release.PATCH),
    ("chore: bump actions", "", release.PATCH),
    ("Merge the thing", "", release.PATCH),
    ("feat!: drop Python 3.10", "", release.MAJOR),
    ("fix(eam)!: rename a field", "", release.MAJOR),
    ("refactor: list methods", "BREAKING CHANGE: prefix is now keyword-only", release.MAJOR),
])
def test_a_commit_asks_for_the_bump_its_prefix_says(subject, body, bump):
    assert release.classify(subject, body) == bump


@pytest.mark.parametrize("version, bump, following", [
    ("0.18.0", release.PATCH, "0.18.1"),
    ("0.18.3", release.MINOR, "0.19.0"),
    # Semver 0.x: anything may change, so a breaking change does not make it 1.0 by accident.
    ("0.18.3", release.MAJOR, "0.19.0"),
    ("1.4.2", release.MAJOR, "2.0.0"),
])
def test_the_next_version(version, bump, following):
    assert release.next_version(version, bump) == following


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """A git repository holding the two files that declare the version, released at 0.18.0."""
    (tmp_path / "src" / "euclid").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.18.0"\n')
    (tmp_path / "src" / "euclid" / "__init__.py").write_text('__version__ = "0.18.0"\n')
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "PYPROJECT", tmp_path / "pyproject.toml")
    monkeypatch.setattr(release, "INIT", tmp_path / "src" / "euclid" / "__init__.py")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True,
                       capture_output=True)

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "chore(release): 0.18.0")
    git("tag", "v0.18.0")
    return git, tmp_path


def test_a_merge_with_a_feature_is_a_minor_release(repository):
    git, root = repository
    git("commit", "-q", "--allow-empty", "-m", "fix: a typo")
    git("commit", "-q", "--allow-empty", "-m", "feat: copy-bucket")

    release.plan()

    assert (root / "output").read_text() == "release=true\nversion=0.19.0\n"
    notes = (root / "release-notes.md").read_text()
    assert "## Features\n\n- feat: copy-bucket" in notes and "- fix: a typo" in notes


def test_nothing_merged_is_no_release(repository):
    _, root = repository

    release.plan()

    assert (root / "output").read_text() == "release=false\n"


def test_a_missing_tag_stops_rather_than_guessing(repository):
    git, _ = repository
    git("tag", "-d", "v0.18.0")

    with pytest.raises(SystemExit, match="no tag v0.18.0"):
        release.plan()


def test_bumping_writes_both_places_the_version_lives(repository):
    _, root = repository

    release.bump("0.19.0")

    assert 'version = "0.19.0"' in (root / "pyproject.toml").read_text()
    assert (root / "src" / "euclid" / "__init__.py").read_text() == '__version__ = "0.19.0"\n'
