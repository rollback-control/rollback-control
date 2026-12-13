"""
Minimal, dependency-free PEP 517 and PEP 660 build backend for rollback_control.
Uses only the Python standard library (zipfile, tarfile, os, io, hashlib, base64, json, tomllib).
Enables `pip install -e .` and `pip install .` without setuptools, wheel, or flit.
"""

import base64
import hashlib
import io
import json
import os
import re
import tarfile
import tomllib
import zipfile

PACKAGE_NAME = "rollback_control"
DEFAULT_VERSION = "0.1.0a1"
SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "src"))
ROOT_DIR = os.path.abspath(os.path.dirname(__file__))

_PEP440_VERSION_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?$"
)


def _read_pyproject_version(root_dir: str | None = None) -> str:
    """Read ``[project].version`` from ``pyproject.toml`` so it stays the single static source of truth."""
    resolved_root = ROOT_DIR if root_dir is None else os.path.abspath(root_dir)
    pyproject_path = os.path.join(resolved_root, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return DEFAULT_VERSION
    with open(pyproject_path, "rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project", {})
    raw_version = project.get("version") if isinstance(project, dict) else None
    if isinstance(raw_version, str) and raw_version.strip():
        return raw_version.strip()
    return DEFAULT_VERSION


def _resolve_package_version(root_dir: str | None = None) -> str:
    """Resolve package version: ``ROLLBACK_CONTROL_BUILD_VERSION`` (CI tag build) > ``pyproject.toml``."""
    env_version = os.environ.get("ROLLBACK_CONTROL_BUILD_VERSION", "").strip()
    if env_version:
        cleaned = env_version[1:] if env_version.startswith(("v", "V")) else env_version
        if not _PEP440_VERSION_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid ROLLBACK_CONTROL_BUILD_VERSION: {env_version!r}")
        return cleaned
    return _read_pyproject_version(root_dir)


VERSION = _resolve_package_version()
DIST_NAME = f"{PACKAGE_NAME}-{VERSION}"

CLASSIFIERS = (
    "Development Status :: 3 - Alpha",
    "Intended Audience :: Science/Research",
    "Intended Audience :: Financial and Insurance Industry",
    "License :: OSI Approved :: MIT License",
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
    "Programming Language :: Python :: 3.14",
    "Programming Language :: Python :: 3.15",
    "Topic :: Software Development :: Libraries :: Python Modules",
)

PROJECT_URLS = (
    ("Homepage", "https://github.com/rollback-control/rollback-control"),
    ("Repository", "https://github.com/rollback-control/rollback-control"),
    ("Documentation", "https://github.com/rollback-control/rollback-control/blob/main/docs/USER_MANUAL.md"),
    ("Issues", "https://github.com/rollback-control/rollback-control/issues"),
    ("Security", "https://github.com/rollback-control/rollback-control/blob/main/SECURITY.md"),
)

REQUIRED_LICENSE_FILES = ("LICENSE", "NOTICE")

SDIST_ITEMS = (
    "src",
    "pyproject.toml",
    "backend.py",
    "README.md",
    "LICENSE",
    "NOTICE",
    "CITATION.cff",
    "CONTRIBUTING.md",
    "SECURITY.md",
)

FALLBACK_DESCRIPTION = """# rollback_control

Distributed Recovery Controller coordinating multi-participant refund, chargeback, and rollback workflows.
Implements Two-Gate atomic authorization, conserved-capacity credit exposure ledgers, and retained recovery obligations.
"""


def _load_long_description() -> str:
    readme_path = os.path.join(ROOT_DIR, "README.md")
    if os.path.isfile(readme_path):
        with open(readme_path, encoding="utf-8") as fh:
            return fh.read()
    return FALLBACK_DESCRIPTION


def _load_optional_dependencies() -> dict[str, list[str]]:
    """Read `[project.optional-dependencies]` from pyproject.toml so METADATA/PKG-INFO stays in sync."""
    pyproject_path = os.path.join(ROOT_DIR, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return {}
    with open(pyproject_path, "rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project", {})
    raw_extras = project.get("optional-dependencies", {}) if isinstance(project, dict) else {}
    extras: dict[str, list[str]] = {}
    if isinstance(raw_extras, dict):
        for extra_name, reqs in raw_extras.items():
            if isinstance(extra_name, str) and isinstance(reqs, list):
                extras[extra_name] = [str(r) for r in reqs]
    return extras


def _format_extra_requirement(req: str, extra: str) -> str:
    if ";" in req:
        base, marker = req.split(";", 1)
        return f'{base.strip()}; ({marker.strip()}) and extra == "{extra}"'
    return f'{req.strip()}; extra == "{extra}"'


def _make_metadata(version: str | None = None) -> bytes:
    """Emit pure PyPA Core Metadata 2.1 UTF-8 bytes without MIME headers or RFC 5322 line folding."""
    resolved_version = _resolve_package_version() if version is None else version
    headers = [
        ("Metadata-Version", "2.1"),
        ("Name", PACKAGE_NAME),
        ("Version", resolved_version),
        ("Summary", "Distributed Recovery Controller with Retained Obligations & Two-Gate Authorization"),
        ("Author", "Amit Datta, Nilotpal De, Rishu Ghose"),
        (
            "Author-email",
            "Amit Datta <datta.amit.2019@gmail.com>, Nilotpal De <nilotpalde@gmail.com>, Rishu Ghose <rishu287@gmail.com>",
        ),
        ("License", "MIT"),
        *(("Project-URL", f"{label}, {url}") for label, url in PROJECT_URLS),
        *(("Classifier", classifier) for classifier in CLASSIFIERS),
        ("Requires-Python", ">=3.12"),
        ("Description-Content-Type", "text/markdown"),
    ]
    for extra_name, reqs in _load_optional_dependencies().items():
        headers.append(("Provides-Extra", extra_name))
        headers.extend(
            ("Requires-Dist", _format_extra_requirement(req, extra_name)) for req in reqs
        )
    header_block = "\n".join(f"{key}: {value}" for key, value in headers)
    body = _load_long_description().rstrip("\n") + "\n"
    return f"{header_block}\n\n{body}".encode()


def _make_wheel_file() -> bytes:
    lines = [
        "Wheel-Version: 1.0",
        "Generator: rollback_control_backend 1.0",
        "Root-Is-Purelib: true",
        "Tag: py3-none-any",
        "",
    ]
    return "\n".join(lines).encode()

def _make_entry_points():
    return b"[console_scripts]\nrollback-control = rollback_control.cli:main\n"

def _hash_file(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).decode("latin1").rstrip("=")
    return f"sha256={encoded}"

def _write_license_files(zf: zipfile.ZipFile, dist_info: str, records: list) -> None:
    for filename in REQUIRED_LICENSE_FILES:
        full_path = os.path.join(ROOT_DIR, filename)
        if not os.path.isfile(full_path):
            raise FileNotFoundError(f"Required MIT license artifact missing: {full_path}")
        with open(full_path, "rb") as fh:
            data = fh.read()
        arcname = f"{dist_info}/licenses/{filename}"
        zf.writestr(arcname, data)
        records.append((arcname, _hash_file(data), str(len(data))))


def _read_git_head_commit(repo_root: str) -> str | None:
    """Resolve current commit SHA from .git metadata without spawning git."""
    dot_git = os.path.join(repo_root, ".git")
    git_dir = dot_git
    if os.path.isfile(dot_git):
        with open(dot_git, encoding="utf-8") as fh:
            line = fh.read().strip()
        if not line.startswith("gitdir:"):
            return None
        raw_dir = line.split(":", 1)[1].strip()
        git_dir = raw_dir if os.path.isabs(raw_dir) else os.path.normpath(os.path.join(repo_root, raw_dir))
    if not os.path.isdir(git_dir):
        return None
    head_path = os.path.join(git_dir, "HEAD")
    if not os.path.isfile(head_path):
        return None
    with open(head_path, encoding="utf-8") as fh:
        head_text = fh.read().strip()
    if head_text.startswith("ref:"):
        ref_name = head_text.split(":", 1)[1].strip()
        ref_path = os.path.join(git_dir, *ref_name.split("/"))
        if os.path.isfile(ref_path):
            with open(ref_path, encoding="utf-8") as fh:
                return fh.read().strip() or None
        packed_refs = os.path.join(git_dir, "packed-refs")
        if os.path.isfile(packed_refs):
            with open(packed_refs, encoding="utf-8") as fh:
                for pline in fh:
                    pline = pline.strip()
                    if not pline or pline.startswith(("#", "^")):
                        continue
                    parts = pline.split(" ", 1)
                    if len(parts) == 2 and parts[1] == ref_name:
                        return parts[0]
        return None
    return head_text or None


def _resolve_build_provenance(root_dir: str | None = None) -> dict[str, object]:
    resolved_root = ROOT_DIR if root_dir is None else os.path.abspath(root_dir)
    env_commit = os.environ.get("ROLLBACK_CONTROL_BUILD_COMMIT", "").strip()
    if env_commit and env_commit.lower() not in ("unavailable", "unknown", "none"):
        commit: str | None = env_commit
        commit_source = "env"
    else:
        git_commit = _read_git_head_commit(resolved_root)
        if git_commit:
            commit = git_commit
            commit_source = "git"
        else:
            commit = None
            commit_source = "unavailable"
    resolved_version = _resolve_package_version(resolved_root)
    return {
        "package_name": PACKAGE_NAME,
        "package_version": resolved_version,
        "commit": commit,
        "commit_source": commit_source,
    }


def _write_build_provenance(zf: zipfile.ZipFile, dist_info: str, records: list) -> None:
    prov_bytes = (json.dumps(_resolve_build_provenance(), indent=2) + "\n").encode("utf-8")
    arcname = f"{dist_info}/build_provenance.json"
    zf.writestr(arcname, prov_bytes)
    records.append((arcname, _hash_file(prov_bytes), str(len(prov_bytes))))

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    os.makedirs(wheel_directory, exist_ok=True)
    version = _resolve_package_version()
    dist_name = f"{PACKAGE_NAME}-{version}"
    wheel_filename = f"{dist_name}-py3-none-any.whl"
    wheel_path = os.path.join(wheel_directory, wheel_filename)

    dist_info = f"{dist_name}.dist-info"
    records = []

    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. Package files
        pkg_root = os.path.join(SRC_DIR, PACKAGE_NAME)
        for root, _dirs, files in os.walk(pkg_root):
            for f in files:
                if f.endswith(".pyc") or "__pycache__" in root:
                    continue
                full_path = os.path.join(root, f)
                rel_path = os.path.relpath(full_path, SRC_DIR).replace(os.sep, "/")
                with open(full_path, "rb") as fh:
                    data = fh.read()
                zf.writestr(rel_path, data)
                records.append((rel_path, _hash_file(data), str(len(data))))

        # 2. Metadata files
        meta_bytes = _make_metadata(version=version)
        zf.writestr(f"{dist_info}/METADATA", meta_bytes)
        records.append((f"{dist_info}/METADATA", _hash_file(meta_bytes), str(len(meta_bytes))))

        wheel_bytes = _make_wheel_file()
        zf.writestr(f"{dist_info}/WHEEL", wheel_bytes)
        records.append((f"{dist_info}/WHEEL", _hash_file(wheel_bytes), str(len(wheel_bytes))))

        ep_bytes = _make_entry_points()
        zf.writestr(f"{dist_info}/entry_points.txt", ep_bytes)
        records.append((f"{dist_info}/entry_points.txt", _hash_file(ep_bytes), str(len(ep_bytes))))

        _write_license_files(zf, dist_info, records)
        _write_build_provenance(zf, dist_info, records)

        # 3. RECORD
        record_lines = [f"{path},{h},{size}" for path, h, size in records]
        record_lines.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", "\n".join(record_lines).encode("utf-8"))

    return wheel_filename

def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    os.makedirs(wheel_directory, exist_ok=True)
    version = _resolve_package_version()
    dist_name = f"{PACKAGE_NAME}-{version}"
    wheel_filename = f"{dist_name}-py3-none-any.whl"
    wheel_path = os.path.join(wheel_directory, wheel_filename)

    dist_info = f"{dist_name}.dist-info"
    records = []

    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # .pth file pointing to SRC_DIR
        pth_content = f"{SRC_DIR}\n".encode()
        pth_name = f"{PACKAGE_NAME}.pth"
        zf.writestr(pth_name, pth_content)
        records.append((pth_name, _hash_file(pth_content), str(len(pth_content))))

        meta_bytes = _make_metadata(version=version)
        zf.writestr(f"{dist_info}/METADATA", meta_bytes)
        records.append((f"{dist_info}/METADATA", _hash_file(meta_bytes), str(len(meta_bytes))))

        wheel_bytes = _make_wheel_file()
        zf.writestr(f"{dist_info}/WHEEL", wheel_bytes)
        records.append((f"{dist_info}/WHEEL", _hash_file(wheel_bytes), str(len(wheel_bytes))))

        ep_bytes = _make_entry_points()
        zf.writestr(f"{dist_info}/entry_points.txt", ep_bytes)
        records.append((f"{dist_info}/entry_points.txt", _hash_file(ep_bytes), str(len(ep_bytes))))

        _write_license_files(zf, dist_info, records)
        _write_build_provenance(zf, dist_info, records)

        record_lines = [f"{path},{h},{size}" for path, h, size in records]
        record_lines.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", "\n".join(record_lines).encode("utf-8"))

    return wheel_filename

def _sdist_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = tarinfo.name.replace("\\", "/").split("/")
    if "__pycache__" in parts or tarinfo.name.endswith((".pyc", ".pyo")):
        return None
    return tarinfo


def build_sdist(sdist_directory, config_settings=None):
    for filename in REQUIRED_LICENSE_FILES:
        full_path = os.path.join(ROOT_DIR, filename)
        if not os.path.isfile(full_path):
            raise FileNotFoundError(f"Required MIT license artifact missing: {full_path}")

    os.makedirs(sdist_directory, exist_ok=True)
    version = _resolve_package_version()
    dist_name = f"{PACKAGE_NAME}-{version}"
    sdist_filename = f"{dist_name}.tar.gz"
    sdist_path = os.path.join(sdist_directory, sdist_filename)

    with tarfile.open(sdist_path, "w:gz") as tar:
        pkg_info_bytes = _make_metadata(version=version)
        pkg_info = tarfile.TarInfo(name=f"{dist_name}/PKG-INFO")
        pkg_info.size = len(pkg_info_bytes)
        tar.addfile(pkg_info, io.BytesIO(pkg_info_bytes))
        for item in SDIST_ITEMS:
            full_path = os.path.join(ROOT_DIR, item)
            if not os.path.exists(full_path):
                continue
            if item == "pyproject.toml":
                with open(full_path, encoding="utf-8") as fh:
                    raw_pyproject = fh.read()
                synced_pyproject = re.sub(
                    r'(?m)^(\s*version\s*=\s*")[^"]+(")',
                    rf"\g<1>{version}\g<2>",
                    raw_pyproject,
                    count=1,
                ).encode("utf-8")
                py_info = tarfile.TarInfo(name=f"{dist_name}/pyproject.toml")
                py_info.size = len(synced_pyproject)
                tar.addfile(py_info, io.BytesIO(synced_pyproject))
            else:
                tar.add(full_path, arcname=f"{dist_name}/{item}", filter=_sdist_filter)

    return sdist_filename

def get_requires_for_build_wheel(config_settings=None):
    return []

def get_requires_for_build_editable(config_settings=None):
    return []

def get_requires_for_build_sdist(config_settings=None):
    return []
