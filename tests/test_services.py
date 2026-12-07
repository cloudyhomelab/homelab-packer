import textwrap
from pathlib import Path

import pytest
from conftest import copy_catalog

from imagectl import services
from imagectl.catalog import CatalogError, load

IMMICH = """\
services:
  immich:
    port: 2283
  immich-frame:
    port: 8080
"""


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


def deploys(*apps: str) -> str:
    items = "".join(
        "    - role: binarycodes.homelab.systemd_app\n"
        "      systemd_app_kind: source\n"
        f"      systemd_app_name: {app}\n"
        for app in apps
    )
    return f"- hosts: all\n  roles:\n{items or '    []'}\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    copy_catalog(tmp_path)
    for image in load(tmp_path).ordered():
        write(tmp_path, f"ansible/{image.playbook}.yml", deploys())
    write(tmp_path, "ansible/packer-debian-media.yml", deploys("immich"))
    write(tmp_path, "ansible/apps/immich/services.yml", IMMICH)
    return tmp_path


def test_image_services_are_published_without_ports(root):
    catalog = load(root)
    served = services.image_services(catalog, catalog.get("debian-media"))
    assert [s.published() for s in served] == [
        {"app": "immich", "service": "immich"},
        {"app": "immich", "service": "immich-frame"},
    ]
    assert [s.port for s in served] == [2283, 8080]
    assert services.image_services(catalog, catalog.get("debian-edge")) == []


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("services: {}\n", "non-empty mapping"),
        ("hosts: {}\n", "only services"),
        ("services:\n  immich: 2283\n", "must be a mapping"),
        ("services:\n  Immich:\n    port: 2283\n", "name must be lowercase"),
        ("services:\n  immich:\n    port: 2283\n    tls: true\n", "unknown fields ['tls']"),
        ("services:\n  immich: {}\n", "port must be a number"),
        ("services:\n  immich:\n    port: '2283'\n", "port must be a number"),
        ("services:\n  immich:\n    port: true\n", "port must be a number"),
        ("services:\n  immich:\n    port: 0\n", "port must be a number"),
        ("services:\n  immich:\n    port: 65536\n", "port must be a number"),
    ],
)
def test_invalid_services_yml(root, text, error):
    write(root, "ansible/apps/immich/services.yml", text)
    with pytest.raises(CatalogError) as e:
        services.read_app(root, "immich")
    assert error in "\n".join(e.value.errors)


def test_no_problems(root):
    assert services.problems(load(root)) == {}


def test_a_service_two_apps_of_one_image_declare_is_a_problem(root):
    write(root, "ansible/packer-debian-media.yml", deploys("immich", "frame"))
    write(root, "ansible/apps/frame/services.yml", "services:\n  immich-frame:\n    port: 1\n")
    assert services.problems(load(root)) == {
        "debian-media": ["debian-media: service immich-frame declared twice"]
    }


def test_a_service_two_images_publish_is_a_problem_of_both(root):
    write(root, "ansible/packer-debian-edge.yml", deploys("immich"))
    assert services.problems(load(root)) == {
        "debian-edge": [
            "service immich is also published by debian-media",
            "service immich-frame is also published by debian-media",
        ],
        "debian-media": [
            "service immich is also published by debian-edge",
            "service immich-frame is also published by debian-edge",
        ],
    }


def test_a_service_in_a_parent_layer_is_published_by_every_child(root):
    write(root, "ansible/packer-debian-media.yml", deploys())
    write(root, "ansible/packer-debian-container.yml", deploys("immich"))
    problems = services.problems(load(root))
    assert "service immich is also published by" in problems["debian-container"][0]
    assert "debian-media" in problems["debian-container"][0]
