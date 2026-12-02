import subprocess
from pathlib import Path

import pytest

from imagectl import build, cache, scan


def test_root_is_under_xdg_cache_home(cache_home):
    assert cache.root() == cache_home / "imagectl"


@pytest.mark.parametrize("value", ["", "relative/cache"])
def test_root_falls_back_to_home_without_an_absolute_xdg_cache_home(value, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", value)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cache.root() == tmp_path / ".cache" / "imagectl"


def test_packer_cache_is_under_the_root():
    assert build.packer_cache_dir() == (cache.root() / "packer").resolve()


def test_packer_cache_dir_from_the_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("PACKER_CACHE_DIR", str(tmp_path / "packer"))
    assert build.packer_cache_dir() == tmp_path / "packer"


def write_requirements(root: Path, content: str) -> None:
    path = root / "ansible" / "requirements.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def test_collections_dir_changes_with_the_requirements(tmp_path):
    write_requirements(tmp_path, "collections: [{name: a.b, version: '1.0.0'}]\n")
    first = build.collections_dir(tmp_path)
    write_requirements(tmp_path, "collections: [{name: a.b, version: '2.0.0'}]\n")
    assert build.collections_dir(tmp_path) != first
    assert first.parent == (cache.root() / "collections").resolve()


@pytest.fixture
def galaxy_calls(monkeypatch):
    """Record ansible-galaxy runs and fake an install into the -p dir."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        target = Path(cmd[cmd.index("-p") + 1])
        (target / "ansible_collections").mkdir()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(build.subprocess, "run", run)
    return calls


def test_collections_install_once_per_requirements(tmp_path, galaxy_calls):
    write_requirements(tmp_path, "collections: []\n")
    target = build.install_collections(tmp_path)
    assert build.install_collections(tmp_path) == target
    assert (target / "ansible_collections").is_dir()
    assert len(galaxy_calls) == 1
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_collections_install_keeps_a_concurrent_runs_copy(tmp_path, monkeypatch):
    write_requirements(tmp_path, "collections: []\n")
    target = build.collections_dir(tmp_path)

    def run(cmd, **kwargs):
        # the other run renames its install into place while this one is still installing
        (target / "ansible_collections").mkdir(parents=True)
        (target / "ansible_collections" / "theirs").touch()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(build.subprocess, "run", run)
    assert build.install_collections(tmp_path) == target
    assert (target / "ansible_collections" / "theirs").exists()
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_failed_collections_install_leaves_nothing_behind(tmp_path, monkeypatch):
    write_requirements(tmp_path, "collections: []\n")

    def run(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(build.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        build.install_collections(tmp_path)
    assert list((cache.root() / "collections").iterdir()) == []


def test_grype_db_is_under_the_root(tmp_path, monkeypatch):
    grype = tmp_path / "grype"
    grype.write_text('#!/bin/sh\necho "$GRYPE_DB_CACHE_DIR"\n')
    grype.chmod(0o755)
    monkeypatch.setattr(scan, "GRYPE", str(grype))
    assert scan.scan(tmp_path / "sbom.cdx.json") == str(cache.root() / "grype")
