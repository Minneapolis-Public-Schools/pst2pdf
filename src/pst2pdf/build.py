"""Which build of pst2pdf made an output, for START HERE, the survey and the
manifest.

The version number alone does not say: the code changes between releases, and
the image's packages are not pinned, so two images of one version can lay out
a page differently. The code's own SHA-256 is worked out from the files that
are running. The commit and the image's ID can only be seen from outside the
container, so ``pst2pdf.sh`` passes them in, and without it they are missing.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import Any

from . import __version__

#: Set by pst2pdf.sh. The commit ends in "-modified" when the code differs from it.
COMMIT_ENV = "PST2PDF_COMMIT"
IMAGE_ENV = "PST2PDF_IMAGE_ID"
_COMMIT_RE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})(-modified)?")
_IMAGE_RE = re.compile(r"sha256:[0-9a-f]{64}")

#: The system packages that decide what is extracted and how a page looks.
_PACKAGES = (
    "pst-utils", "libreoffice-core-nogui", "libreoffice-core", "libpango-1.0-0", "libcairo2", "libharfbuzz0b", "libfontconfig1",
    "fonts-dejavu-core", "fonts-liberation", "fonts-noto-cjk", "fonts-noto-color-emoji",
)  # fmt: skip


def code_sha256(root: Path | None = None) -> str:
    """One hash of every file of the package, made as ``sha256sum`` lines
    (``<sha256>  pst2pdf/<path>``) sorted by path and hashed together."""
    root = root or Path(__file__).parent
    files = (
        p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc" and p.name != ".DS_Store"
    )
    lines = sorted((f"pst2pdf/{p.relative_to(root).as_posix()}", hashlib.sha256(p.read_bytes()).hexdigest()) for p in files)
    return hashlib.sha256("".join(f"{digest}  {name}\n" for name, digest in lines).encode()).hexdigest()


def _system_packages() -> dict[str, str]:
    if shutil.which("dpkg-query") is None:
        return {}
    try:
        out = subprocess.run(
            ["dpkg-query", "-W", "-f", "${Package} ${Version}\n", *_PACKAGES], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return dict(sorted(line.split(" ", 1) for line in out.splitlines() if re.fullmatch(r"\S+ \S+", line)))


def _python_packages() -> dict[str, str]:
    found = {d.metadata["Name"]: d.version for d in metadata.distributions() if d.metadata["Name"]}
    return dict(sorted(found.items(), key=lambda kv: kv[0].lower()))


@lru_cache(maxsize=1)
def describe() -> dict[str, Any]:
    """The manifest's ``build`` block. Unknown values are None, never a guess."""
    commit = _COMMIT_RE.fullmatch(os.environ.get(COMMIT_ENV, ""))
    image = _IMAGE_RE.fullmatch(os.environ.get(IMAGE_ENV, ""))
    return {
        "version": __version__,
        "commit": commit[1] if commit else None,
        "modified": bool(commit[2]) if commit else None,
        "code_sha256": code_sha256(),
        "image_id": image[0] if image else None,
        "python": platform.python_version(),
        "system_packages": _system_packages(),
        "python_packages": _python_packages(),
    }


def summary() -> str:
    """Such as: pst2pdf 1.0.0, commit 0123456789ab."""
    build = describe()
    text = f"pst2pdf {build['version']}"
    if build["commit"]:
        text += f", commit {build['commit'][:12]}"
        if build["modified"]:
            text += " with changes that were not committed"
    return text
