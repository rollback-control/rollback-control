"""Single source of truth for the ``rollback_control`` version: the Git release tag.

Pure standard library and import-safe (no ``rollback_control`` imports), so the PEP 517 build
backend (``backend.py``), ``packaging/render_manual_pdf.py``, the platform build scripts and the
runtime fallback in ``rollback_control.__init__`` all derive the version the same way. There is no
hand-maintained version string anywhere in the repository.

Resolution order (``resolve_version``):

1. ``ROLLBACK_CONTROL_BUILD_VERSION`` -- set by CI release builds to the release tag (``v1.2.3``).
2. ``PKG-INFO`` in the source root -- present when building or installing from an sdist.
3. ``git describe`` against the nearest stable release tag ``vMAJOR.MINOR.PATCH``:
   * on the tagged commit with a clean tree          -> ``1.2.3``
   * N commits after the tag, or uncommitted changes -> ``1.2.4.devN+g<sha>[.dirty]`` (PEP 440)
4. ``.git_archival.txt`` -- filled in by ``git archive`` (``export-subst``), so GitHub "Source code"
   archives of a release, which carry no ``.git``, still resolve the release version.
5. ``0.0.0+unknown`` when none of the above is available.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

BUILD_VERSION_ENV = "ROLLBACK_CONTROL_BUILD_VERSION"
UNKNOWN_VERSION = "0.0.0+unknown"

# Public release versions (no local segment): 1.2.3, 1.2.3rc1, 1.2.3.post1, 1.2.3.dev4
RELEASE_VERSION_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?P<pre>(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?$"
)
# Any version this module can emit: a release version plus an optional PEP 440 local segment.
DERIVED_VERSION_RE = re.compile(RELEASE_VERSION_RE.pattern[:-1] + r"(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?$")

_DESCRIBE_RE = re.compile(r"^v(?P<tag>.+)-(?P<distance>\d+)-g(?P<sha>[0-9a-f]+)(?P<dirty>-dirty)?$")
ARCHIVAL_FILE = ".git_archival.txt"
_GIT_TIMEOUT_SECONDS = 15
# Never let an ambient GIT_DIR / GIT_WORK_TREE (e.g. from a git hook) redirect the lookup to another repo.
_GIT_ENV_OVERRIDES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_CEILING_DIRECTORIES")


def normalize_release_version(raw: str) -> str:
    """Strip whitespace and a leading ``v``/``V``; raise ``ValueError`` unless it is a release version."""
    cleaned = raw.strip()
    if cleaned[:1] in ("v", "V"):
        cleaned = cleaned[1:]
    if not RELEASE_VERSION_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid release version: {raw!r}")
    return cleaned


def _run_git(root: Path, *args: str) -> str | None:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_OVERRIDES}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, str):
        return None
    return proc.stdout.strip()


def _same_path(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, TypeError, ValueError):
        return False


def version_from_git(root: str | Path) -> str | None:
    """Derive the version from the nearest stable ``vX.Y.Z`` tag, or ``None`` if unavailable.

    Only answers when ``root`` is itself the top level of a Git work tree, so an unpacked sdist or
    a source tree nested inside some unrelated repository never picks up that repository's tags.
    """
    root_path = Path(root)
    toplevel = _run_git(root_path, "rev-parse", "--show-toplevel")
    if not toplevel or not _same_path(toplevel, root_path):
        return None
    described = _run_git(
        root_path,
        "describe",
        "--tags",
        "--long",
        "--dirty",
        "--abbrev=7",
        "--match",
        "v[0-9]*.[0-9]*.[0-9]*",
        "--exclude",
        "*-*",  # skip non-PEP 440 tags such as v1.0.0-enterprise
    )
    if not described:
        return None
    match = _DESCRIBE_RE.fullmatch(described)
    if match is None:
        return None
    return _version_from_describe(
        match.group("tag"), int(match.group("distance")), match.group("sha"), match.group("dirty") is not None
    )


def _version_from_describe(tag: str, distance: int, sha: str, dirty: bool) -> str | None:
    """Map ``v<tag>-<distance>-g<sha>[-dirty]`` onto a PEP 440 version (``None`` if the tag is invalid)."""
    try:
        tag_version = normalize_release_version(tag)
    except ValueError:
        return None
    if distance == 0 and not dirty:
        return tag_version

    local = f"g{sha}" + (".dirty" if dirty else "")
    release = RELEASE_VERSION_RE.fullmatch(tag_version)
    assert release is not None  # guaranteed by normalize_release_version
    if release.group("pre") or ".post" in tag_version or ".dev" in tag_version:
        # After a pre-release tag (e.g. v1.1.0rc1) sort after that tag without guessing the final release.
        base = tag_version.split(".dev", 1)[0]
        return f"{base}.post{distance}.dev0+{local}"
    # After a stable tag: the next patch release, as a development pre-release (setuptools-scm convention).
    major, minor, patch = (int(release.group(name)) for name in ("major", "minor", "patch"))
    return f"{major}.{minor}.{patch + 1}.dev{distance}+{local}"


def version_from_archival(root: str | Path) -> str | None:
    """Read the release tag that ``git archive`` substituted into ``.git_archival.txt``, if any."""
    archival = Path(root) / ARCHIVAL_FILE
    if not archival.is_file():
        return None
    fields: dict[str, str] = {}
    for line in archival.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    describe_name = fields.get("describe-name", "")
    node = fields.get("node", "")
    if not describe_name or "$Format" in describe_name or "%(" in describe_name:
        return None  # not produced by `git archive` (plain checkout) or no matching tag
    match = _DESCRIBE_RE.fullmatch(describe_name)
    if match is not None:
        return _version_from_describe(match.group("tag"), int(match.group("distance")), match.group("sha"), False)
    if describe_name.startswith("v"):  # exactly on the tag: describe prints the bare tag name
        return _version_from_describe(describe_name[1:], 0, node[:7], False)
    return None


def version_from_pkg_info(root: str | Path) -> str | None:
    """Read ``Version:`` from an sdist's ``PKG-INFO`` in ``root``, if present and valid."""
    pkg_info = Path(root) / "PKG-INFO"
    if not pkg_info.is_file():
        return None
    for line in pkg_info.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            break  # end of the metadata header block
        if line.startswith("Version:"):
            candidate = line.split(":", 1)[1].strip()
            return candidate if DERIVED_VERSION_RE.fullmatch(candidate) else None
    return None


def resolve_version(root: str | Path) -> str:
    """Resolve the package version for the source tree at ``root`` (see module docstring)."""
    env_version = os.environ.get(BUILD_VERSION_ENV, "").strip()
    if env_version:
        try:
            return normalize_release_version(env_version)
        except ValueError:
            raise ValueError(f"Invalid {BUILD_VERSION_ENV}: {env_version!r}") from None
    return version_from_pkg_info(root) or version_from_git(root) or version_from_archival(root) or UNKNOWN_VERSION


if __name__ == "__main__":  # pragma: no cover - convenience for shell build scripts
    import sys

    print(resolve_version(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[2]))
