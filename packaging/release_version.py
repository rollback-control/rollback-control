"""Automated SemVer/PEP 440 tag computation and validation for release builds.

Pure Python standard library (build/CI-time only; never imported at runtime by
``rollback_control``). Used by ``.github/workflows/build-binaries.yml`` to
compute the next immutable ``vMAJOR.MINOR.PATCH`` tag automatically whenever a
PR is approved and merged into ``main``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

# Strict PEP 440 / SemVer version matcher (e.g. 1.0.0, 0.1.0a1, 1.2.0rc1, 1.0.1.post1)
PEP440_VERSION_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:(?P<pre>(?:a|b|rc)\d+))?"
    r"(?:\.post(?P<post>\d+))?"
    r"(?:\.dev(?P<dev>\d+))?$"
)

# Stable release Git tag matcher (e.g. v1.0.0)
STABLE_SEMVER_TAG_RE = re.compile(r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$")

# Conventional Commit headers indicating breaking/major or feature/minor bumps
CONVENTIONAL_BREAKING_RE = re.compile(r"^[a-zA-Z]+(?:\([^)]+\))?!:")
CONVENTIONAL_FEAT_RE = re.compile(r"^feat(?:\([^)]+\))?:")
SKIP_RELEASE_RE = re.compile(r"\[(?:skip\s+release|no\s+release)\]", re.IGNORECASE)


def normalize_version(raw_version: str) -> str:
    """Strip whitespace and any leading ``v`` prefix, then validate PEP 440 format."""
    cleaned = raw_version.strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:]
    if not PEP440_VERSION_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid PEP 440 / SemVer version string: {raw_version!r}")
    return cleaned


def is_prerelease_version(version: str) -> bool:
    """Return True when *version* includes a PEP 440 pre-release or dev suffix."""
    normalized = normalize_version(version)
    match = PEP440_VERSION_RE.fullmatch(normalized)
    assert match is not None
    return bool(match.group("pre") or match.group("dev"))


def parse_stable_semver_tag(tag: str) -> tuple[int, int, int] | None:
    """Parse ``vMAJOR.MINOR.PATCH`` into an integer tuple, or None for non-SemVer tags."""
    match = STABLE_SEMVER_TAG_RE.fullmatch(tag.strip())
    if not match:
        return None
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))


def find_latest_stable_tag(existing_tags: Iterable[str]) -> tuple[str, tuple[int, int, int]] | None:
    """Return ``(tag_name, (major, minor, patch))`` for the highest SemVer tag, or None."""
    best: tuple[tuple[int, int, int], str] | None = None
    for raw_tag in existing_tags:
        tag = raw_tag.strip()
        parsed = parse_stable_semver_tag(tag)
        if parsed is None:
            continue
        if best is None or parsed > best[0]:
            best = (parsed, tag)
    if best is None:
        return None
    return (best[1], best[0])


def determine_bump_level(commit_messages: Sequence[str]) -> str:
    """Classify commit messages since the previous tag as skip, major, minor, or patch."""
    non_empty = [msg.strip() for msg in commit_messages if msg and msg.strip()]
    if not non_empty:
        return "patch"

    # Explicit opt-out on the merged commit / PR title skips creating a new release tag.
    if SKIP_RELEASE_RE.search(non_empty[0]):
        return "skip"

    has_minor = False
    for msg in non_empty:
        lines = [line.strip() for line in msg.splitlines() if line.strip()]
        if not lines:
            continue
        subject = lines[0]
        if CONVENTIONAL_BREAKING_RE.match(subject) or any(
            line.startswith(("BREAKING CHANGE:", "BREAKING-CHANGE:")) for line in lines[1:]
        ):
            return "major"
        if CONVENTIONAL_FEAT_RE.match(subject):
            has_minor = True

    return "minor" if has_minor else "patch"


def compute_next_release(
    existing_tags: Iterable[str],
    commit_messages: Sequence[str],
    *,
    initial_version: str = "1.0.0",
) -> dict[str, object]:
    """Compute the next immutable SemVer release tag and metadata.

    Rules:
    - If the HEAD merge commit requests ``[skip release]``, returns ``should_release=False``.
    - If no stable ``vMAJOR.MINOR.PATCH`` tag exists yet, returns ``initial_version``
      (default ``1.0.0`` -> ``v1.0.0``).
    - Otherwise increments the highest stable ``v*`` tag according to commit messages
      (``major`` for breaking changes, ``minor`` for ``feat:``, ``patch`` otherwise).
    """
    existing_set = {t.strip() for t in existing_tags if t and t.strip()}
    init_ver = normalize_version(initial_version)
    bump_level = determine_bump_level(commit_messages)

    if bump_level == "skip":
        return _skip_release_result(existing_set)

    latest = find_latest_stable_tag(existing_set)
    if latest is None:
        next_version = init_ver
        next_tag = f"v{next_version}"
        if next_tag in existing_set:
            raise ValueError(f"Initial release tag {next_tag!r} already exists in repository tags.")
        return {
            "should_release": True,
            "bump_level": "initial",
            "previous_tag": None,
            "version": next_version,
            "tag": next_tag,
            "is_prerelease": is_prerelease_version(next_version),
        }

    prev_tag, (major, minor, patch) = latest
    if bump_level == "major":
        major, minor, patch = major + 1, 0, 0
    elif bump_level == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1

    next_version = f"{major}.{minor}.{patch}"
    next_tag = f"v{next_version}"
    if next_tag in existing_set:
        raise ValueError(f"Computed next tag {next_tag!r} already exists in repository tags.")

    return {
        "should_release": True,
        "bump_level": bump_level,
        "previous_tag": prev_tag,
        "version": next_version,
        "tag": next_tag,
        "is_prerelease": False,
    }


def _skip_release_result(existing_tags: Iterable[str]) -> dict[str, object]:
    latest = find_latest_stable_tag(existing_tags)
    return {
        "should_release": False,
        "bump_level": "skip",
        "previous_tag": latest[0] if latest else None,
        "version": "",
        "tag": "",
        "is_prerelease": False,
    }


def _run_git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    return proc.stdout


def _collect_repo_tags(repo_root: Path) -> list[str]:
    out = _run_git(repo_root, "tag", "--list")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _find_exact_semver_tag_on_head(repo_root: Path) -> str | None:
    out = _run_git(repo_root, "tag", "--points-at", "HEAD")
    candidates = [line.strip() for line in out.splitlines() if line.strip()]
    latest = find_latest_stable_tag(candidates)
    return latest[0] if latest else None


def _collect_commit_messages_since(repo_root: Path, previous_tag: str | None) -> list[str]:
    rev_range = f"{previous_tag}..HEAD" if previous_tag else "HEAD"
    # Use ASCII record separator (0x1e) so multi-line commit bodies stay intact.
    out = _run_git(repo_root, "log", rev_range, "--format=%B%x1e", "--max-count=50")
    return [chunk.strip() for chunk in out.split("\x1e") if chunk.strip()]


def _merged_commits_all_skip_release(repo_root: Path) -> bool:
    """True when HEAD is a merge commit and every non-merge commit it brings in opts out of release.

    GitHub's "Merge pull request #N" commit never carries the branch's ``[skip release]`` markers,
    so the merged commits (reachable from the other parents but not the first) are checked instead.
    One unmarked commit is enough to release, so a mixed PR is never silently skipped.
    """
    parents = _run_git(repo_root, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if len(parents) < 2:
        return False
    out = _run_git(repo_root, "log", "--no-merges", "--format=%B%x1e", *parents[1:], f"^{parents[0]}")
    messages = [chunk.strip() for chunk in out.split("\x1e") if chunk.strip()]
    return bool(messages) and all(SKIP_RELEASE_RE.search(msg) for msg in messages)


def compute_next_release_for_repo(
    repo_root: Path,
    *,
    initial_version: str = "1.0.0",
) -> dict[str, object]:
    """Compute (or reuse on re-run) the release tag for ``HEAD`` in *repo_root*."""
    existing_tags = _collect_repo_tags(repo_root)

    # Idempotency for GitHub Actions workflow re-runs on the exact same already-tagged HEAD commit.
    head_tag = _find_exact_semver_tag_on_head(repo_root)
    if head_tag is not None:
        version = normalize_version(head_tag)
        return {
            "should_release": True,
            "bump_level": "existing_head_tag",
            "previous_tag": head_tag,
            "version": version,
            "tag": head_tag,
            "is_prerelease": is_prerelease_version(version),
            "tag_already_exists_on_head": True,
        }

    if _merged_commits_all_skip_release(repo_root):
        result = _skip_release_result(existing_tags)
        result["tag_already_exists_on_head"] = False
        return result

    latest = find_latest_stable_tag(existing_tags)
    messages = _collect_commit_messages_since(repo_root, latest[0] if latest else None)
    result = compute_next_release(existing_tags, messages, initial_version=initial_version)
    result["tag_already_exists_on_head"] = False
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute next automated SemVer release tag for rollback_control.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    compute_cmd = subparsers.add_parser("compute-next", help="Compute next release tag for the current Git HEAD.")
    compute_cmd.add_argument("--repo-root", default=".", help="Path to Git repository root (default: .)")
    compute_cmd.add_argument(
        "--initial-version",
        default="1.0.0",
        help="Initial SemVer version when no vMAJOR.MINOR.PATCH tag exists yet (default: 1.0.0)",
    )
    compute_cmd.add_argument(
        "--github-output",
        default="",
        help="Optional path to $GITHUB_OUTPUT file for writing key=value job outputs.",
    )

    validate_cmd = subparsers.add_parser("validate-tag", help="Validate an explicit v* release tag and print metadata.")
    validate_cmd.add_argument("tag", help="Release tag to validate (e.g. v1.0.0 or v1.1.0rc1)")
    validate_cmd.add_argument(
        "--github-output",
        default="",
        help="Optional path to $GITHUB_OUTPUT file for writing key=value job outputs.",
    )

    args = parser.parse_args(argv)

    if args.command == "compute-next":
        result = compute_next_release_for_repo(
            Path(args.repo_root).resolve(),
            initial_version=args.initial_version,
        )
    else:
        raw_tag = str(args.tag).strip()
        if not raw_tag.startswith("v"):
            raise SystemExit(f"Release tag must start with 'v': {raw_tag!r}")
        version = normalize_version(raw_tag)
        result = {
            "should_release": True,
            "bump_level": "manual_tag",
            "previous_tag": None,
            "version": version,
            "tag": f"v{version}",
            "is_prerelease": is_prerelease_version(version),
            "tag_already_exists_on_head": True,
        }

    if args.github_output:
        out_path = Path(args.github_output)
        with out_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"should_release={'true' if result['should_release'] else 'false'}\n")
            fh.write(f"release_version={result['version']}\n")
            fh.write(f"release_tag={result['tag']}\n")
            fh.write(f"bump_level={result['bump_level']}\n")
            fh.write(f"is_prerelease={'true' if result['is_prerelease'] else 'false'}\n")
            fh.write(
                f"tag_already_exists_on_head={'true' if result.get('tag_already_exists_on_head') else 'false'}\n"
            )

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
