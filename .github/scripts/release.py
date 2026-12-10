"""Works out and writes the next release, from the commits merged since the last one.

Run by .github/workflows/release.yml on every push to main:

    python .github/scripts/release.py plan     # prints version=..., writes release-notes.md
    python .github/scripts/release.py bump X   # writes X into pyproject.toml and __init__.py

The bump follows the conventional-commit prefixes this repository already writes:

* a breaking change (``feat!:``, ``fix(eam)!:``, or a ``BREAKING CHANGE:`` footer) is a major
  bump - a minor one while the version is still 0.x, where semver says anything may change;
* a ``feat`` is a minor bump;
* anything else - ``fix``, ``docs``, ``chore``, an unprefixed subject - is a patch.

So every merge releases something: nothing that reaches main is left waiting for the next feature.
The commits looked at are those since the tag of the version pyproject.toml declares, which is the
last release; that tag missing is an error rather than a guess at where to start.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
INIT = ROOT / "src" / "euclid" / "__init__.py"
RELEASE_SUBJECT = "chore(release):"

_PYPROJECT_VERSION = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)
_INIT_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)
_HEADER = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]*\))?(?P<breaking>!)?:\s*(?P<summary>.+)$")

MAJOR, MINOR, PATCH = "major", "minor", "patch"


def current_version() -> str:
    found = _PYPROJECT_VERSION.search(PYPROJECT.read_text(encoding="utf-8"))
    if not found:
        raise SystemExit("pyproject.toml declares no version")
    return found.group(1)


def classify(subject: str, body: str = "") -> str:
    """The bump one commit asks for."""
    header = _HEADER.match(subject.strip())
    if (header and header.group("breaking")) or re.search(r"^BREAKING[ -]CHANGE:", body, re.MULTILINE):
        return MAJOR
    if header and header.group("type") == "feat":
        return MINOR
    return PATCH


def next_version(version: str, bump: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    if bump == MAJOR and major == 0:
        bump = MINOR
    if bump == MAJOR:
        return f"{major + 1}.0.0"
    if bump == MINOR:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def commits_since(tag: str) -> list[tuple[str, str]]:
    """(subject, body) of every non-merge commit after the tag, oldest first, release commits left
    out - a merge's own subject says nothing about what it brought."""
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                      cwd=ROOT, capture_output=True).returncode != 0:
        raise SystemExit(f"no tag {tag} for the version pyproject.toml declares; "
                         "tag the last release before releasing another")
    log = subprocess.run(["git", "log", "--no-merges", "--reverse", "--format=%s%x1f%b%x1e", f"{tag}..HEAD"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    commits = []
    for record in log.split("\x1e"):
        if not record.strip():
            continue
        subject, _, body = record.strip("\n").partition("\x1f")
        if not subject.startswith(RELEASE_SUBJECT):
            commits.append((subject, body))
    return commits


def notes(version: str, commits: list[tuple[str, str]]) -> str:
    sections = {MAJOR: "Breaking changes", MINOR: "Features", PATCH: "Fixes and other changes"}
    grouped: dict[str, list[str]] = {bump: [] for bump in sections}
    for subject, body in commits:
        grouped[classify(subject, body)].append(subject)
    lines = [f"euclid-pdk {version}", ""]
    for bump, title in sections.items():
        if grouped[bump]:
            lines += [f"## {title}", ""] + [f"- {subject}" for subject in grouped[bump]] + [""]
    return "\n".join(lines)


def plan() -> None:
    version = current_version()
    commits = commits_since(f"v{version}")
    output = os.environ.get("GITHUB_OUTPUT")
    if not commits:
        print("nothing merged since the last release")
        if output:
            Path(output).open("a", encoding="utf-8").write("release=false\n")
        return
    bump = max((classify(s, b) for s, b in commits), key=[PATCH, MINOR, MAJOR].index)
    following = next_version(version, bump)
    (ROOT / "release-notes.md").write_text(notes(following, commits), encoding="utf-8")
    print(f"{version} -> {following} ({bump}, {len(commits)} commits)")
    if output:
        Path(output).open("a", encoding="utf-8").write(f"release=true\nversion={following}\n")


def bump(version: str) -> None:
    """Writes the version into both places that declare it - publish.yml refuses a tag the two
    disagree with, so they move together or not at all."""
    for path, pattern, replacement in ((PYPROJECT, _PYPROJECT_VERSION, f'version = "{version}"'),
                                       (INIT, _INIT_VERSION, f'__version__ = "{version}"')):
        text = path.read_text(encoding="utf-8")
        updated, count = pattern.subn(replacement, text, count=1)
        if count != 1:
            raise SystemExit(f"no version line in {path.relative_to(ROOT)}")
        path.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["plan"]:
            plan()
        case ["bump", version]:
            bump(version)
        case _:
            raise SystemExit(__doc__)
