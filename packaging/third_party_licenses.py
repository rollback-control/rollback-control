"""
Generate THIRD_PARTY_LICENSES.txt for enterprise (PostgreSQL + MySQL) standalone builds.

Run with the *build* interpreter after the `[db]` extra is installed, so every license text and version comes
from the exact driver distributions PyInstaller bundles:

    python packaging/third_party_licenses.py --output build/stage/THIRD_PARTY_LICENSES.txt [--crlf]

Fail-closed: exits non-zero if any bundled distribution is not installed or ships no license file.
Stdlib only. Also appends license texts that the wheels do not carry themselves:
- the PostgreSQL License for the native libpq library inside psycopg-binary;
- the GNU GPL v3 text, which the LGPL v3 (psycopg) incorporates and requires to accompany it;
- the Python runtime and the software built into it;
- the native libraries that psycopg-binary's macOS and Linux wheels add (Kerberos, OpenLDAP, Cyrus SASL,
  libcom_err, libkeyutils, libcrypt). Check `psycopg_binary.libs/` / `.dylibs/` when upgrading psycopg.
OpenSSL inside psycopg-binary is Apache-2.0; that full text is included via cryptography's LICENSE.APACHE.
"""

from __future__ import annotations

import argparse
import importlib.metadata as metadata
import sys
from dataclasses import dataclass
from pathlib import Path

LICENSES_DIR = Path(__file__).resolve().parent / "licenses"

# (distribution name, what it provides in the application)
BUNDLED_DISTRIBUTIONS: tuple[tuple[str, str], ...] = (
    ("psycopg", "PostgreSQL driver"),
    ("psycopg-binary", "PostgreSQL driver: compiled extension with bundled libpq and OpenSSL"),
    ("psycopg-pool", "PostgreSQL connection pool"),
    ("PyMySQL", "MySQL driver"),
    ("cryptography", "MySQL 8 caching_sha2_password authentication and TLS"),
    ("DBUtils", "MySQL connection pool"),
    ("cffi", "used by cryptography"),
    ("typing_extensions", "used by psycopg"),
    # psycopg requires tzdata on Windows only; it is not installed in the macOS and Linux builds.
    *((("tzdata", "time zone data used by psycopg"),) if sys.platform == "win32" else ()),
)

# Texts not shipped inside any wheel: (title, file under packaging/licenses/, explanation)
EXTRA_TEXTS: tuple[tuple[str, str, str], ...] = (
    (
        "libpq (PostgreSQL client library, bundled inside psycopg-binary) - PostgreSQL License",
        "PostgreSQL-libpq-COPYRIGHT.txt",
        "Source: https://www.postgresql.org/ftp/source/ (COPYRIGHT file of the PostgreSQL source tree).",
    ),
    (
        "GNU General Public License v3 - incorporated by reference into the GNU LGPL v3 used by psycopg",
        "GPL-3.0.txt",
        "Source: https://www.gnu.org/licenses/gpl-3.0.txt",
    ),
    (
        "Python runtime and the software built into it - PSF License Version 2 and others",
        "Python-3.13-LICENSES.txt",
        "Source: https://github.com/python/cpython (Doc/license.rst).",
    ),
    (
        "MIT Kerberos (macOS and Linux packages, inside psycopg-binary) - MIT and BSD-style licenses",
        "MIT-Kerberos-NOTICE.txt",
        "Source: https://github.com/krb5/krb5 (NOTICE).",
    ),
    (
        "OpenLDAP libldap and liblber (macOS and Linux packages, inside psycopg-binary) - OpenLDAP Public License",
        "OpenLDAP-COPYRIGHT-LICENSE.txt",
        "Source: https://github.com/openldap/openldap (COPYRIGHT and LICENSE).",
    ),
    (
        "libcom_err (macOS and Linux packages, inside psycopg-binary) - MIT-style license",
        "libcom_err-COPYRIGHT.txt",
        "Source: https://github.com/tytso/e2fsprogs (lib/et).",
    ),
    (
        "Cyrus SASL (Linux package, inside psycopg-binary) - BSD-style license",
        "Cyrus-SASL-COPYING.txt",
        "Source: https://github.com/cyrusimap/cyrus-sasl (COPYING).",
    ),
    (
        "libkeyutils and GNU libcrypt (Linux package, inside psycopg-binary) - GNU LGPL v2.1",
        "LGPL-2.1.txt",
        "Source: https://git.kernel.org/pub/scm/linux/kernel/git/dhowells/keyutils.git and "
        "https://sourceware.org/glibc/ (CentOS 7 packages: https://vault.centos.org/).",
    ),
)

_LICENSE_NAME_PREFIXES = ("licen", "copying", "notice", "authors")
_RULE = "=" * 78


@dataclass(frozen=True)
class DistributionLicense:
    name: str
    purpose: str
    version: str
    license_id: str
    source_url: str
    texts: tuple[tuple[str, str], ...]  # (file name inside .dist-info, text)


def _source_url(meta: metadata.PackageMetadata, name: str) -> str:
    urls: dict[str, str] = {}
    for entry in meta.get_all("Project-URL") or []:
        label, _, url = entry.partition(",")
        urls[label.strip().lower()] = url.strip()
    for key in ("source", "code", "source code", "repository", "homepage", "home"):
        if urls.get(key):
            return urls[key]
    return str(meta.get("Home-page") or f"https://pypi.org/project/{name}/")


def collect(name: str, purpose: str) -> DistributionLicense:
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError as exc:
        raise SystemExit(f"error: bundled distribution '{name}' is not installed in this interpreter") from exc
    meta = dist.metadata
    texts: list[tuple[str, str]] = []
    for file in dist.files or []:
        parts = [p.lower() for p in file.parts]
        in_dist_info = bool(parts) and parts[0].endswith(".dist-info")
        named_like_license = file.name.lower().startswith(_LICENSE_NAME_PREFIXES)
        if in_dist_info and (named_like_license or "licenses" in parts[1:-1]):
            path = Path(str(dist.locate_file(file)))
            if path.is_file():
                texts.append((file.name, path.read_text(encoding="utf-8", errors="replace").strip()))
    if not texts:
        raise SystemExit(f"error: distribution '{name}' ships no license file; refusing to build without it")
    license_id = str(meta.get("License-Expression") or meta.get("License") or "").strip()
    if not license_id or len(license_id) > 80:  # some packages put the whole license text in `License`
        classifiers = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
        license_id = " / ".join(classifiers) or "see license text below"
    return DistributionLicense(
        name=str(meta.get("Name") or name),
        purpose=purpose,
        version=dist.version,
        license_id=license_id,
        source_url=_source_url(meta, name),
        texts=tuple(sorted(texts)),
    )


def render(dists: list[DistributionLicense]) -> str:
    lines = [
        "THIRD-PARTY SOFTWARE LICENSES - rollback_control enterprise build (PostgreSQL + MySQL)",
        _RULE,
        "",
        "This package bundles the unmodified open-source database drivers and libraries listed below so",
        "that everything works without installing anything else. They are free software: no fee,",
        "subscription or license key applies. rollback_control itself is MIT-licensed (see LICENSE.txt);",
        "NOTICE.txt summarises the attributions.",
        "",
        "GNU LGPL v3 (psycopg, psycopg-binary, psycopg-pool):",
        "- The complete corresponding source of each LGPL component is available from the source URL",
        "  listed for it below (and on https://pypi.org/ for the exact version listed).",
        "- You may replace these libraries with your own modified versions: rollback_control is open",
        "  source (https://github.com/rollback-control/rollback-control) and runs from Python with any",
        "  compatible psycopg installed (pip install \"psycopg[binary,pool]\"), or can be rebuilt with",
        "  packaging/build_windows_exe.ps1, packaging/build_macos_dmg.sh or packaging/build_linux.sh",
        "  using your own versions.",
        "",
        "GNU LGPL v2.1 (libkeyutils and libcrypt, Linux package only): separate shared libraries in",
        "_internal/psycopg_binary.libs/ that you may replace with compatible versions.",
        "",
        "Bundled components:",
    ]
    for d in dists:
        lines.append(f"  - {d.name} {d.version} - {d.license_id} - {d.purpose}")
        lines.append(f"      source: {d.source_url}")
    lines.append("  - libpq and OpenSSL native libraries inside psycopg-binary - PostgreSQL License / Apache-2.0")
    lines.append("  - Python runtime - PSF License Version 2")
    lines.append("  - macOS and Linux packages only, inside psycopg-binary: MIT Kerberos, OpenLDAP, libcom_err")
    lines.append("  - Linux package only, inside psycopg-binary: Cyrus SASL, libkeyutils, GNU libcrypt")
    for d in dists:
        for file_name, text in d.texts:
            lines += ["", _RULE, f"{d.name} {d.version} - {file_name}", _RULE, "", text]
    for title, file_name, note in EXTRA_TEXTS:
        path = LICENSES_DIR / file_name
        if not path.is_file():
            raise SystemExit(f"error: required license text missing from the repository: {path}")
        lines += ["", _RULE, title, note, _RULE, "", path.read_text(encoding="utf-8").strip()]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1] if __doc__ else None)
    parser.add_argument("--output", required=True, type=Path, help="THIRD_PARTY_LICENSES.txt path to write")
    parser.add_argument("--crlf", action="store_true", help="Write Windows (CRLF) line endings")
    args = parser.parse_args(argv)
    dists = [collect(name, purpose) for name, purpose in BUNDLED_DISTRIBUTIONS]
    text = render(dists)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\r\n" if args.crlf else "\n") as handle:
        handle.write(text)
    print(f"Wrote {args.output} ({len(dists)} distributions, {len(text):,} characters)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
