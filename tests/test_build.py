"""The record of which build made an output."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_wrapper import ROOT, _image_revision, _shim_with_revision, _source_fingerprint

from pst2pdf import build

COMMIT, IMAGE = "0123456789abcdef0123456789abcdef01234567", "sha256:" + "ab" * 32


@pytest.fixture
def described(monkeypatch):
    def run(commit="", image=""):
        monkeypatch.setenv(build.COMMIT_ENV, commit)
        monkeypatch.setenv(build.IMAGE_ENV, image)
        build.describe.cache_clear()
        return build.describe(), build.summary()

    yield run
    build.describe.cache_clear()


def test_the_build_names_the_commit_the_image_and_the_programs(described):
    made, summary = described(COMMIT, IMAGE)
    assert (made["commit"], made["modified"], made["image_id"]) == (COMMIT, False, IMAGE)
    assert summary.endswith(f"commit {COMMIT[:12]}")
    assert made["python_packages"]["pypdf"] and re.fullmatch(r"[0-9a-f]{64}", made["code_sha256"])
    if shutil.which("dpkg-query") and shutil.which("soffice"):
        assert "pst-utils" in made["system_packages"] and any(k.startswith("libreoffice-core") for k in made["system_packages"])
    made, summary = described(COMMIT + "-modified", IMAGE)
    assert made["modified"] is True and "not committed" in summary


def test_what_is_not_known_is_left_out(described):
    for commit, image in (("", ""), ("main; <b>", "pst2pdf:latest")):
        made, summary = described(commit, image)
        assert made["commit"] is made["modified"] is made["image_id"] is None and "commit" not in summary


def test_the_code_hash_changes_with_the_code_only(tmp_path):
    root = tmp_path / "pst2pdf"
    shutil.copytree(Path(build.__file__).parent, root, ignore=shutil.ignore_patterns("__pycache__"))
    assert build.code_sha256(root) == build.code_sha256()
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "a.pyc").write_bytes(b"x")
    assert build.code_sha256(root) == build.code_sha256()
    (root / "templates" / "message.html").write_text("changed")
    assert build.code_sha256(root) != build.code_sha256()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_the_wrapper_passes_the_commit_and_the_image(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pst2pdf.sh", "Dockerfile", "pyproject.toml"):
        shutil.copy2(ROOT / name, repo / name)
    shutil.copytree(ROOT / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (tmp_path / "a.pst").write_bytes(b"!BDN")
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args, cwd=repo):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", *who, *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def passed():
        bin_dir, _, record = _shim_with_revision(tmp_path, str(_image_revision()), _source_fingerprint(repo))
        shim = bin_dir / "docker"
        shim.write_text(shim.read_text().replace('case "$*" in ', f"case \"$*\" in *.Id*) printf '%s\\n' '{IMAGE}';; "))
        subprocess.run(["bash", str(repo / "pst2pdf.sh"), "--force", str(tmp_path / "a.pst")], cwd=tmp_path, check=True, timeout=60,
                       env={**env, "PATH": f"{bin_dir}:{env['PATH']}"}, capture_output=True)  # fmt: skip
        args = record.read_text().splitlines()
        assert f"PST2PDF_IMAGE_ID={IMAGE}" in args
        return next(a.split("=", 1)[1] for a in args if a.startswith("PST2PDF_COMMIT="))

    # A copy that is only inside somebody else's repository has no commit.
    git("init", "-q", cwd=tmp_path)
    git("commit", "-q", "--allow-empty", "-m", "other", cwd=tmp_path)
    assert passed() == ""
    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    head = git("rev-parse", "HEAD")
    assert passed() == head
    (repo / "notes.txt").write_text("not code")
    assert passed() == head
    (repo / "src" / "pst2pdf" / "new.py").write_text("x = 1\n")
    assert passed() == head + "-modified"
