"""Publish a finished build to S3: checksum, metadata, upload, latest.json, pruning, index,
and the bucket-wide images.json."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import boto3
from boto3.s3.transfer import TransferConfig
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

from .catalog import Catalog, Image, Source
from .packer import BUILD_DATE_FORMAT, SBOM_FILE, Clock, GitInfo, image_file
from .upstream import natural_key

CREDENTIAL_VARS = ("S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY")
SBOM_CONTENT_TYPE = "application/vnd.cyclonedx+json"
PROTECTED_PREFIX = "protected/"
IMAGES_KEY = "images.json"
CLIENT_CONFIG = Config(
    s3={"addressing_style": "path"},
    retries={"mode": "standard"},
    # S3-compatible stores may not support boto3's default flexible checksums
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)


class PublishError(Exception):
    pass


def s3_client(catalog: Catalog):
    """boto3 client with credentials from S3_* only, so boto3 never looks anywhere else."""
    missing = [name for name in CREDENTIAL_VARS if not os.environ.get(name)]
    if missing:
        raise PublishError(f"missing credentials: {', '.join(missing)}")
    return boto3.session.Session().client(
        "s3",
        endpoint_url=catalog.s3.endpoint,
        region_name=catalog.s3.region,
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
        config=CLIENT_CONFIG,
    )


def anonymous_client(catalog: Catalog):
    """boto3 client that signs nothing, for what the bucket policy lets anyone read."""
    config = CLIENT_CONFIG.merge(Config(signature_version=UNSIGNED))
    return boto3.session.Session().client(
        "s3", endpoint_url=catalog.s3.endpoint, region_name=catalog.s3.region, config=config
    )


class Store:
    def __init__(self, catalog: Catalog, client):
        self.catalog = catalog
        self.client = client
        self.bucket = catalog.s3.bucket

    def get_json(self, key: str) -> dict:
        body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        return json.loads(body)

    def get_json_optional(self, key: str) -> dict | None:
        try:
            return self.get_json(key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise

    def latest(self, image: Image) -> dict | None:
        return self.get_json_optional(f"{self.catalog.image_prefix(image)}/latest.json")

    def put_file(self, key: str, path: Path, content_type: str) -> None:
        self.client.upload_file(
            str(path),
            self.bucket,
            key,
            ExtraArgs={"ContentType": content_type},
            Config=TransferConfig(use_threads=False),
        )

    def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def head(self, key: str) -> None:
        self.client.head_object(Bucket=self.bucket, Key=key)

    def list_keys(self, prefix: str) -> list[str]:
        keys = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            keys.extend(obj["Key"] for obj in page.get("Contents", []))
        return keys

    def delete(self, keys: list[str]) -> None:
        self.delete_objects([{"Key": k} for k in keys])

    def list_versions(self) -> list[dict[str, str]]:
        """Every object version and delete marker in the bucket, as delete_objects takes them."""
        versions = []
        paginator = self.client.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=self.bucket):
            for entry in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                versions.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
        return versions

    def delete_objects(self, objects: list[dict[str, str]]) -> None:
        for start in range(0, len(objects), 1000):
            batch = objects[start : start + 1000]
            response = self.client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True}
            )
            if response.get("Errors"):
                raise PublishError(f"delete failed: {response['Errors']}")


def sha512_file(path: Path) -> str:
    h = hashlib.sha512()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def qemu_img_check(path: Path) -> None:
    subprocess.run(["qemu-img", "check", str(path)], check=True, capture_output=True)


@dataclass(frozen=True)
class Build:
    """What a build started with; the metadata is made from these values."""

    image: Image
    source: Source
    clock: Clock
    check_hash: str
    git: GitInfo
    # the datasets a VM of this image mounts, for whatever deploys it to create and export
    storage: tuple[dict[str, str], ...] = ()
    # the services a VM of this image serves, for whatever deploys it to create DNS records
    services: tuple[str, ...] = ()


def build_prefix(catalog: Catalog, build: Build) -> str:
    return f"{catalog.image_prefix(build.image)}/{build.clock.build_version}"


def metadata(
    catalog: Catalog, build: Build, image_checksum: str, published: datetime
) -> dict[str, object]:
    name = image_file(build.image, build.clock)
    return {
        "IMAGE": build.image.name,
        "IMAGE_FILE": name,
        "OS": build.image.os,
        "BUILD_VERSION": build.clock.build_version,
        "BUILD_DATE": build.clock.build_timestamp,
        "PUBLISH_DATE": published.strftime(BUILD_DATE_FORMAT),
        "PARENT": build.source.name,
        "PARENT_URL": build.source.url,
        "PARENT_CHECKSUM": build.source.checksum,
        "CHECK_HASH": build.check_hash,
        "PACKER_GIT_REMOTE": build.git.remote,
        "PACKER_GIT_COMMIT": build.git.commit,
        "IMAGE_URL": catalog.public_url(f"{build_prefix(catalog, build)}/{name}"),
        "IMAGE_CHECKSUM": image_checksum,
        "STORAGE": list(build.storage),
        "SERVICES": list(build.services),
    }


def publish(
    catalog: Catalog,
    store: Store,
    build: Build,
    image_path: Path,
    sbom_path: Path | None,
    check_image=qemu_img_check,
    published: datetime | None = None,
) -> dict[str, object]:
    """Upload image, checksum, SBOM (if any) and metadata, then latest.json last."""
    check_image(image_path)
    digest = sha512_file(image_path)
    meta = metadata(catalog, build, f"sha512:{digest}", published or datetime.now(UTC))
    prefix = build_prefix(catalog, build)
    name = image_file(build.image, build.clock)
    meta_json = (json.dumps(meta, indent=2) + "\n").encode()

    store.put_file(f"{prefix}/{name}", image_path, "application/octet-stream")
    store.put_bytes(f"{prefix}/{name}.sha512", f"{digest}  {name}\n".encode(), "text/plain")
    if sbom_path is not None:
        store.put_file(f"{prefix}/{SBOM_FILE}", sbom_path, SBOM_CONTENT_TYPE)
    store.put_bytes(f"{prefix}/metadata.json", meta_json, "application/json")
    # latest.json must never point at an object that is not there
    store.head(f"{prefix}/{name}")
    store.put_bytes(
        f"{catalog.image_prefix(build.image)}/latest.json", meta_json, "application/json"
    )
    return meta


def builds_by_version(catalog: Catalog, image: Image, keys: Iterable[str]) -> dict[str, list[str]]:
    """An image's keys grouped by build folder."""
    prefix = catalog.image_prefix(image) + "/"
    by_version: dict[str, list[str]] = {}
    for key in keys:
        rest = key[len(prefix) :] if key.startswith(prefix) else None
        if not rest or "/" not in rest:
            continue  # latest.json, index.json and anything not in a build folder
        version = rest.split("/", 1)[0]
        by_version.setdefault(version, []).append(key)
    return by_version


def builds_to_prune(
    catalog: Catalog,
    image: Image,
    keys: Iterable[str],
    protected_urls: set[str],
) -> list[str]:
    """Keys of every build beyond the newest retain_images, except protected parents."""
    by_version = builds_by_version(catalog, image, keys)
    doomed = []
    for version in sorted(by_version, key=natural_key, reverse=True)[image.retain_images :]:
        build_keys = by_version[version]
        if any(catalog.public_url(k) in protected_urls for k in build_keys):
            continue
        doomed.extend(build_keys)
    return sorted(doomed)


def protected_files(store: Store) -> dict[str, str]:
    """image_url of every .json under protected/, at any depth, by its path without .json."""
    files = {}
    for key in store.list_keys(PROTECTED_PREFIX):
        if not key.endswith(".json"):
            continue
        url = store.get_json(key).get("image_url")
        # an unreadable file must stop the prune, not protect nothing
        if not isinstance(url, str) or not url:
            raise PublishError(f"{key}: image_url must be a non-empty string")
        files[key[len(PROTECTED_PREFIX) :].removesuffix(".json")] = url
    return files


def protected_urls(store: Store) -> set[str]:
    return set(protected_files(store).values())


@dataclass(frozen=True)
class ProtectedBuild:
    image: Image
    version: str
    consumers: tuple[str, ...]


def locate_build(catalog: Catalog, url: str) -> tuple[Image, str] | None:
    """The image and build version a published URL belongs to."""
    for image in catalog.ordered():
        prefix = catalog.public_url(catalog.image_prefix(image) + "/")
        rest = url[len(prefix) :] if url.startswith(prefix) else ""
        if "/" in rest:
            return image, rest.split("/", 1)[0]
    return None


def protected_builds(
    catalog: Catalog, store: Store
) -> tuple[list[ProtectedBuild], dict[str, list[str]]]:
    """Builds the protected files name, in catalog order and newest first, and the URLs that
    match no image, with the files naming them."""
    consumers_by_build: dict[tuple[str, str], set[str]] = {}
    unmatched: dict[str, list[str]] = {}
    for consumer, url in protected_files(store).items():
        located = locate_build(catalog, url)
        if located is None:
            unmatched.setdefault(url, []).append(consumer)
            continue
        image, version = located
        consumers_by_build.setdefault((image.name, version), set()).add(consumer)
    builds = []
    for image in catalog.ordered():
        versions = [v for name, v in consumers_by_build if name == image.name]
        for version in sorted(versions, key=natural_key, reverse=True):
            consumers = tuple(sorted(consumers_by_build[(image.name, version)]))
            builds.append(ProtectedBuild(image, version, consumers))
    return builds, {url: sorted(c) for url, c in unmatched.items()}


def prune(catalog: Catalog, store: Store, image: Image) -> list[str]:
    protected = protected_urls(store)
    for other in catalog.ordered():
        latest = store.latest(other)
        if latest and latest.get("PARENT_URL"):
            protected.add(latest["PARENT_URL"])
    # the build latest.json names is always the newest, so retain_images >= 1 keeps it
    keys = store.list_keys(catalog.image_prefix(image) + "/")
    doomed = builds_to_prune(catalog, image, keys, protected)
    if doomed:
        store.delete(doomed)
    return doomed


def index_entries(catalog: Catalog, image: Image, keys: Iterable[str]) -> list[str]:
    """metadata.json keys of complete builds, newest first.

    A folder without metadata.json is an upload that failed part way; metadata.json is
    written after the image, so its presence means the image is there too.
    """
    by_version = builds_by_version(catalog, image, keys)
    entries = []
    for version in sorted(by_version, key=natural_key, reverse=True):
        meta_key = f"{catalog.image_prefix(image)}/{version}/metadata.json"
        if meta_key in by_version[version]:
            entries.append(meta_key)
    return entries


def write_index(catalog: Catalog, store: Store, image: Image) -> dict:
    """Rebuild <prefix>/index.json from the builds in S3. Never writes an empty index."""
    keys = store.list_keys(catalog.image_prefix(image) + "/")
    builds = [store.get_json(key) for key in index_entries(catalog, image, keys)]
    if not builds:
        raise PublishError(f"{image.name}: no published builds, index not written")
    index = {"IMAGE": image.name, "BUILDS": builds}
    index_json = (json.dumps(index, indent=2) + "\n").encode()
    store.put_bytes(f"{catalog.image_prefix(image)}/index.json", index_json, "application/json")
    return index


def image_kind(image: Image) -> str:
    if image.upstream is not None:
        return "upstream"
    return "parent" if image.children else "leaf"


def date_timestamp(value: str) -> int:
    return int(datetime.strptime(value, BUILD_DATE_FORMAT).timestamp())


def summary_builds(builds: list[dict]) -> list[dict]:
    """Index builds, newest first, with their dates as Unix timestamps for metrics.

    SUPERSEDED_TIMESTAMP is when the next newer build was published; the latest has none.
    """
    out: list[dict] = []
    for build in builds:
        # builds published before PUBLISH_DATE existed only have the build date, minutes earlier
        published = date_timestamp(build.get("PUBLISH_DATE") or build["BUILD_DATE"])
        entry = {
            **build,
            "BUILD_TIMESTAMP": date_timestamp(build["BUILD_DATE"]),
            "PUBLISH_TIMESTAMP": published,
        }
        if out:
            entry["SUPERSEDED_TIMESTAMP"] = out[-1]["PUBLISH_TIMESTAMP"]
        out.append(entry)
    return out


def images_summary(catalog: Catalog, indexes: dict[str, dict | None]) -> dict:
    """Every catalog image with its published builds; an image never published has none."""
    images = []
    for image in catalog.ordered():
        index = indexes.get(image.name)
        builds = summary_builds(index["BUILDS"] if index else [])
        images.append(
            {
                "IMAGE": image.name,
                "OS": image.os,
                "KIND": image_kind(image),
                "PARENT": image.parent or "",
                "LATEST": builds[0]["BUILD_VERSION"] if builds else "",
                "BUILDS": builds,
            }
        )
    return {"IMAGES": images}


def write_images(catalog: Catalog, store: Store) -> dict:
    """Rebuild <bucket>/images.json from every image's index.json."""
    indexes = {
        image.name: store.get_json_optional(f"{catalog.image_prefix(image)}/index.json")
        for image in catalog.ordered()
    }
    summary = images_summary(catalog, indexes)
    summary_json = (json.dumps(summary, indent=2) + "\n").encode()
    store.put_bytes(IMAGES_KEY, summary_json, "application/json")
    return summary
