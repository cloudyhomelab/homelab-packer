import shutil
from pathlib import Path

import pytest

from imagectl.catalog import load

# the test catalog: every shape images.yml and upstream.yml accept, see its comments
CATALOG = Path(__file__).parent / "fixtures" / "catalog"
INVALID = CATALOG / "invalid"


def copy_catalog(root: Path, images: Path | None = None, upstream: Path | None = None) -> None:
    shutil.copyfile(images or CATALOG / "images.yml", root / "images.yml")
    shutil.copyfile(upstream or CATALOG / "upstream.yml", root / "upstream.yml")


@pytest.fixture(autouse=True)
def cache_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keeps every test's caches out of the real ~/.cache."""
    home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(home))
    monkeypatch.delenv("PACKER_CACHE_DIR", raising=False)
    return home


@pytest.fixture
def catalog_root(tmp_path: Path) -> Path:
    copy_catalog(tmp_path)
    return tmp_path


@pytest.fixture
def catalog(catalog_root: Path):
    return load(catalog_root)
