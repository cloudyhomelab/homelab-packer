"""Services the apps declare in ansible/apps/<app>/services.yml.

A service is one public hostname, <service>.cloudyhome.net. Whatever deploys the image creates
its DNS records from the published list, so a service name belongs to exactly one image.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .catalog import KEY_RE, Catalog, CatalogError, Image, read_yaml
from .check_hash import ANSIBLE_DIR, CheckHashError, resolve_apps, resolve_roles

SERVICES_FILE = "services.yml"
SERVICE_FIELDS = {"port"}
MAX_PORT = 65535


@dataclass(frozen=True)
class Service:
    app: str
    name: str
    port: int

    def published(self) -> dict[str, str]:
        return {"app": self.app, "service": self.name}


def services_file(root: Path, app: str) -> Path:
    return root / ANSIBLE_DIR / "apps" / app / SERVICES_FILE


def read_app(root: Path, app: str) -> list[Service]:
    """The app's services, or none when it ships no services.yml."""
    path = services_file(root, app)
    if not path.is_file():
        return []
    where = f"apps/{app}/{SERVICES_FILE}"
    data = read_yaml(path)
    if not isinstance(data, dict) or set(data) != {"services"}:
        raise CatalogError([f"{where}: must be a mapping with only services"])
    entries = data["services"]
    if not isinstance(entries, dict) or not entries:
        raise CatalogError([f"{where}: services must be a non-empty mapping"])

    errors = []
    services = []
    for name, body in entries.items():
        at = f"{where}: {name}"
        if not isinstance(name, str) or not KEY_RE.match(name):
            errors.append(f"{at}: name must be lowercase letters, digits and -")
            continue
        if not isinstance(body, dict):
            errors.append(f"{at}: must be a mapping")
            continue
        unknown = set(body) - SERVICE_FIELDS
        if unknown:
            errors.append(f"{at}: unknown fields {sorted(unknown)}")
        port = body.get("port")
        # bool is an int subclass, and `port: yes` must not pass as 1
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= MAX_PORT:
            errors.append(f"{at}: port must be a number from 1 to {MAX_PORT}, got {port!r}")
            continue
        services.append(Service(app=app, name=name, port=port))
    if errors:
        raise CatalogError(errors)
    return services


def own_services(root: Path, image: Image) -> list[Service]:
    """Services of the apps this image's own playbook deploys."""
    roles = resolve_roles(root, image.playbook)
    apps = resolve_apps(root, image.playbook, roles)
    return [service for app in apps for service in read_app(root, app)]


def image_services(catalog: Catalog, image: Image) -> list[Service]:
    """Every service a VM of this image serves: its ancestors' layers and its own."""
    layers = [*reversed(catalog.ancestors(image.name)), image]
    built = [layer for layer in layers if layer.upstream is None]
    services = [s for layer in built for s in own_services(catalog.root, layer)]
    seen: set[str] = set()
    for service in services:
        if service.name in seen:
            raise CatalogError([f"{image.name}: service {service.name} declared twice"])
        seen.add(service.name)
    return services


def problems(catalog: Catalog) -> dict[str, list[str]]:
    """Per image name, what is wrong with the services it declares, including a service that
    another image publishes too."""
    out: dict[str, list[str]] = {}
    owners: dict[str, list[str]] = {}
    for image in catalog.built():
        try:
            services = image_services(catalog, image)
        except CatalogError as e:
            out[image.name] = e.errors
            continue
        except CheckHashError:
            # validate already reports it as the image's CHECK_HASH error
            continue
        for service in services:
            owners.setdefault(service.name, []).append(image.name)
    for name, images in sorted(owners.items()):
        if len(images) < 2:
            continue
        for image in images:
            others = ", ".join(i for i in images if i != image)
            out.setdefault(image, []).append(f"service {name} is also published by {others}")
    return out
