import dataclasses
import io
import json
from datetime import UTC, datetime

import boto3
import pytest
from botocore import UNSIGNED
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

from imagectl import publish
from imagectl.catalog import Source
from imagectl.packer import Clock, GitInfo
from imagectl.publish import Build, Store, builds_to_prune

CLOCK = Clock("20260927-1200", "2026-09-27 12:00:00 +0000")
GIT = GitInfo("https://github.com/cloudyhomelab/homelab-packer", "abc1234")
PREFIX = "debian/debian-edge"
BUILD_PREFIX = f"{PREFIX}/20260927-1200"
IMAGE_FILE = "debian-edge-20260927-1200.qcow2"
BASE_URL = "https://s3.example.net/os-image-staging"
PUBLISHED = datetime(2026, 9, 27, 12, 40, tzinfo=UTC)


@pytest.fixture
def client():
    return boto3.client(
        "s3",
        endpoint_url="https://s3.example.net",
        region_name="home",
        aws_access_key_id="k",
        aws_secret_access_key="s",
        config=publish.CLIENT_CONFIG,
    )


@pytest.fixture
def build(catalog):
    source = Source(
        "debian-container",
        f"{BASE_URL}/debian/debian-container/20260926-0800/debian-container-20260926-0800.qcow2",
        "sha512:" + "c" * 128,
    )
    return Build(catalog.get("debian-edge"), source, CLOCK, "sha256:h", GIT)


@pytest.fixture
def image_path(tmp_path):
    path = tmp_path / IMAGE_FILE
    path.write_bytes(b"qcow2 bytes")
    return path


@pytest.fixture
def sbom_path(tmp_path):
    path = tmp_path / "sbom.cdx.json"
    path.write_bytes(b"{}")
    return path


def no_check(path):
    pass


def expect_put(stub, key, content_type="application/json"):
    stub.add_response(
        "put_object",
        {},
        {"Bucket": "os-image-staging", "Key": key, "Body": ANY, "ContentType": content_type},
    )


def test_metadata_contents(catalog, build):
    meta = publish.metadata(catalog, build, "sha512:" + "d" * 128, PUBLISHED)
    assert meta == {
        "IMAGE": "debian-edge",
        "IMAGE_FILE": IMAGE_FILE,
        "OS": "debian",
        "BUILD_VERSION": "20260927-1200",
        "BUILD_DATE": "2026-09-27 12:00:00 +0000",
        "PUBLISH_DATE": "2026-09-27 12:40:00 +0000",
        "PARENT": "debian-container",
        "PARENT_URL": build.source.url,
        "PARENT_CHECKSUM": "sha512:" + "c" * 128,
        "CHECK_HASH": "sha256:h",
        "PACKER_GIT_REMOTE": GIT.remote,
        "PACKER_GIT_COMMIT": "abc1234",
        "IMAGE_URL": f"{BASE_URL}/{BUILD_PREFIX}/{IMAGE_FILE}",
        "IMAGE_CHECKSUM": "sha512:" + "d" * 128,
        "STORAGE": [],
        "SERVICES": [],
    }


def test_metadata_lists_the_storage(catalog, build):
    dataset = {"app": "youtarr", "dataset": "db"}
    with_storage = dataclasses.replace(build, storage=(dataset,))
    meta = publish.metadata(catalog, with_storage, "sha512:" + "d" * 128, PUBLISHED)
    assert meta["STORAGE"] == [dataset]


def test_metadata_lists_the_services(catalog, build):
    with_services = dataclasses.replace(build, services=("immich",))
    meta = publish.metadata(catalog, with_services, "sha512:" + "d" * 128, PUBLISHED)
    assert meta["SERVICES"] == ["immich"]


def test_upload_order_puts_latest_json_last(catalog, client, build, image_path, sbom_path):
    with Stubber(client) as stub:
        expect_put(stub, f"{BUILD_PREFIX}/{IMAGE_FILE}", "application/octet-stream")
        expect_put(stub, f"{BUILD_PREFIX}/{IMAGE_FILE}.sha512", "text/plain")
        expect_put(stub, f"{BUILD_PREFIX}/sbom.cdx.json", publish.SBOM_CONTENT_TYPE)
        expect_put(stub, f"{BUILD_PREFIX}/metadata.json")
        stub.add_response(
            "head_object", {}, {"Bucket": "os-image-staging", "Key": f"{BUILD_PREFIX}/{IMAGE_FILE}"}
        )
        expect_put(stub, f"{PREFIX}/latest.json")
        meta = publish.publish(
            catalog, Store(catalog, client), build, image_path, sbom_path, no_check
        )
        stub.assert_no_pending_responses()
    assert meta["IMAGE_CHECKSUM"] == "sha512:" + publish.sha512_file(image_path)


def test_upstream_copy_is_published_without_an_sbom(catalog, client, image_path):
    node = catalog.get("debian-cloud")
    up = catalog.upstreams["debian-cloud"]
    clock = Clock(up.version, CLOCK.build_timestamp)
    copy = Build(node, catalog.upstream_source(node), clock, "", GIT)
    prefix = f"debian/debian-cloud/{up.version}"
    name = f"debian-cloud-{up.version}.qcow2"
    with Stubber(client) as stub:
        expect_put(stub, f"{prefix}/{name}", "application/octet-stream")
        expect_put(stub, f"{prefix}/{name}.sha512", "text/plain")
        expect_put(stub, f"{prefix}/metadata.json")
        stub.add_response(
            "head_object", {}, {"Bucket": "os-image-staging", "Key": f"{prefix}/{name}"}
        )
        expect_put(stub, "debian/debian-cloud/latest.json")
        meta = publish.publish(catalog, Store(catalog, client), copy, image_path, None, no_check)
        stub.assert_no_pending_responses()
    assert meta["IMAGE_URL"] == f"{BASE_URL}/{prefix}/{name}"
    assert (meta["PARENT"], meta["PARENT_URL"], meta["PARENT_CHECKSUM"]) == (
        "",
        up.url,
        up.checksum,
    )
    assert (meta["CHECK_HASH"], meta["STORAGE"]) == ("", [])


def test_prune_orders_versions_numerically(catalog):
    image = catalog.get("fedora-cloud")
    image.retain_images = 1
    keys = build_keys("fedora/fedora-cloud", ["1.9", "1.10"])
    doomed = builds_to_prune(catalog, image, keys, set())
    assert {k.split("/")[2] for k in doomed} == {"1.9"}


def test_failure_before_latest_json_leaves_it_untouched(
    catalog, client, build, image_path, sbom_path
):
    with Stubber(client) as stub:
        expect_put(stub, f"{BUILD_PREFIX}/{IMAGE_FILE}", "application/octet-stream")
        stub.add_client_error("put_object", "InternalError", http_status_code=500)
        with pytest.raises(ClientError):
            publish.publish(catalog, Store(catalog, client), build, image_path, sbom_path, no_check)
        # no further calls were made: latest.json was never written
        stub.assert_no_pending_responses()


def test_missing_image_object_stops_before_latest_json(
    catalog, client, build, image_path, sbom_path
):
    with Stubber(client) as stub:
        expect_put(stub, f"{BUILD_PREFIX}/{IMAGE_FILE}", "application/octet-stream")
        expect_put(stub, f"{BUILD_PREFIX}/{IMAGE_FILE}.sha512", "text/plain")
        expect_put(stub, f"{BUILD_PREFIX}/sbom.cdx.json", publish.SBOM_CONTENT_TYPE)
        expect_put(stub, f"{BUILD_PREFIX}/metadata.json")
        stub.add_client_error("head_object", "404", http_status_code=404)
        with pytest.raises(ClientError):
            publish.publish(catalog, Store(catalog, client), build, image_path, sbom_path, no_check)
        stub.assert_no_pending_responses()


def test_failed_image_check_uploads_nothing(catalog, client, build, image_path, sbom_path):
    def bad_check(path):
        raise RuntimeError("qemu-img check failed")

    with Stubber(client) as stub, pytest.raises(RuntimeError):
        publish.publish(catalog, Store(catalog, client), build, image_path, sbom_path, bad_check)
        stub.assert_no_pending_responses()


def test_latest_missing_is_none_and_other_errors_raise(catalog, client):
    store = Store(catalog, client)
    image = catalog.get("debian-base")
    with Stubber(client) as stub:
        stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
        assert store.latest(image) is None
        stub.add_client_error("get_object", "AccessDenied", http_status_code=403)
        with pytest.raises(ClientError):
            store.latest(image)
        body = json.dumps({"IMAGE": "debian-base"}).encode()
        stub.add_response("get_object", {"Body": io.BytesIO(body)})
        assert store.latest(image) == {"IMAGE": "debian-base"}


def build_keys(prefix, versions):
    keys = [f"{prefix}/latest.json"]
    for v in versions:
        name = prefix.rsplit("/", 1)[1]
        keys += [
            f"{prefix}/{v}/{name}-{v}.qcow2",
            f"{prefix}/{v}/{name}-{v}.qcow2.sha512",
            f"{prefix}/{v}/metadata.json",
        ]
    return keys


def test_prune_keeps_newest_retain_images(catalog):
    image = catalog.get("debian-container")
    image.retain_images = 2
    versions = ["20260901-0000", "20260910-0000", "20260920-0000", "20260927-0000"]
    doomed = builds_to_prune(catalog, image, build_keys("debian/debian-container", versions), set())
    assert {k.split("/")[2] for k in doomed} == {"20260901-0000", "20260910-0000"}
    assert len(doomed) == 6
    assert "debian/debian-container/latest.json" not in doomed


def test_prune_never_deletes_a_current_parent(catalog):
    image = catalog.get("debian-container")
    image.retain_images = 1
    versions = ["20260901-0000", "20260910-0000", "20260927-0000"]
    protected = {
        f"{BASE_URL}/debian/debian-container/20260910-0000/debian-container-20260910-0000.qcow2"
    }
    doomed = builds_to_prune(
        catalog, image, build_keys("debian/debian-container", versions), protected
    )
    assert {k.split("/")[2] for k in doomed} == {"20260901-0000"}


def test_prune_reads_every_latest_json_for_protection(catalog, client):
    image = catalog.get("debian-container")
    image.retain_images = 1
    versions = ["20260910-0000", "20260927-0000"]
    old_url = (
        f"{BASE_URL}/debian/debian-container/20260910-0000/debian-container-20260910-0000.qcow2"
    )

    class FakeStore:
        def latest(self, other):
            return {"PARENT_URL": old_url} if other.name == "debian-edge" else None

        def list_keys(self, prefix):
            if prefix == publish.PROTECTED_PREFIX:
                return []
            return build_keys("debian/debian-container", versions)

        def delete(self, keys):
            raise AssertionError("nothing should be deleted")

    assert publish.prune(catalog, FakeStore(), image) == []


class ProtectedStore:
    """Store double: builds of one image plus consumer protected files."""

    def __init__(self, build_keys, protected):
        self.build_keys = build_keys
        self.protected = protected
        self.deleted = []

    def latest(self, other):
        return None

    def list_keys(self, prefix):
        if prefix == publish.PROTECTED_PREFIX:
            return list(self.protected)
        return self.build_keys

    def get_json(self, key):
        return self.protected[key]

    def delete(self, keys):
        self.deleted.extend(keys)


def test_prune_keeps_builds_a_consumer_lists(catalog):
    image = catalog.get("debian-container")
    image.retain_images = 1
    versions = ["20260901-0000", "20260910-0000", "20260927-0000"]
    protected = {
        "protected/infra/vm1.json": {
            "image": "debian/debian-container",
            "image_url": f"{BASE_URL}/debian/debian-container/20260901-0000/"
            "debian-container-20260901-0000.qcow2",
            "image_version": "20260901-0000",
        },
        "protected/infra/README.md": "not json",
    }
    store = ProtectedStore(build_keys("debian/debian-container", versions), protected)
    doomed = publish.prune(catalog, store, image)
    assert {k.split("/")[2] for k in doomed} == {"20260910-0000"}


@pytest.mark.parametrize("body", [{}, {"image_url": ""}, {"image_url": ["url"]}])
def test_prune_stops_on_a_malformed_protected_file(catalog, body):
    image = catalog.get("debian-container")
    image.retain_images = 1
    versions = ["20260901-0000", "20260927-0000"]
    store = ProtectedStore(
        build_keys("debian/debian-container", versions), {"protected/x.json": body}
    )
    with pytest.raises(publish.PublishError, match="protected/x.json"):
        publish.prune(catalog, store, image)
    assert store.deleted == []


class IndexStore:
    """Store double: list_keys and get_json from a dict of metadata by key."""

    def __init__(self, keys, metadata):
        self.keys = keys
        self.metadata = metadata
        self.written = {}

    def list_keys(self, prefix):
        return [k for k in self.keys if k.startswith(prefix)]

    def get_json(self, key):
        return self.metadata[key]

    def put_bytes(self, key, body, content_type):
        self.written[key] = (json.loads(body), content_type)


def test_index_lists_every_complete_build_newest_first(catalog):
    image = catalog.get("debian-container")
    prefix = "debian/debian-container"
    versions = ["20260901-0000", "20260910-0000", "20260927-0000"]
    keys = build_keys(prefix, versions) + [f"{prefix}/index.json"]
    metadata = {f"{prefix}/{v}/metadata.json": {"BUILD_VERSION": v} for v in versions}
    store = IndexStore(keys, metadata)

    index = publish.write_index(catalog, store, image)

    assert index == {
        "IMAGE": "debian-container",
        "BUILDS": [{"BUILD_VERSION": v} for v in reversed(versions)],
    }
    assert store.written == {f"{prefix}/index.json": (index, "application/json")}


def test_index_skips_a_build_without_metadata(catalog):
    image = catalog.get("debian-container")
    prefix = "debian/debian-container"
    keys = build_keys(prefix, ["20260910-0000"]) + [
        f"{prefix}/20260927-0000/debian-container-20260927-0000.qcow2"
    ]
    assert publish.index_entries(catalog, image, keys) == [f"{prefix}/20260910-0000/metadata.json"]


def test_empty_index_is_never_written(catalog):
    store = IndexStore(["debian/debian-container/latest.json"], {})
    with pytest.raises(publish.PublishError, match="no published builds"):
        publish.write_index(catalog, store, catalog.get("debian-container"))
    assert store.written == {}


def test_credentials_are_required(catalog, monkeypatch):
    monkeypatch.delenv("S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "s")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fallback")
    with pytest.raises(publish.PublishError, match="S3_ACCESS_KEY_ID"):
        publish.s3_client(catalog)


def test_list_versions_returns_versions_and_delete_markers(catalog, client):
    with Stubber(client) as stub:
        stub.add_response(
            "list_object_versions",
            {
                "Versions": [{"Key": "a", "VersionId": "1"}, {"Key": "a", "VersionId": "2"}],
                "DeleteMarkers": [{"Key": "b", "VersionId": "3"}],
            },
            {"Bucket": "os-image-staging"},
        )
        versions = Store(catalog, client).list_versions()
    assert versions == [
        {"Key": "a", "VersionId": "1"},
        {"Key": "a", "VersionId": "2"},
        {"Key": "b", "VersionId": "3"},
    ]


def test_delete_objects_batches_by_1000_and_raises_on_errors(catalog, client):
    objects = [{"Key": f"k{i}", "VersionId": "v"} for i in range(1001)]
    with Stubber(client) as stub:
        for batch in (objects[:1000], objects[1000:]):
            stub.add_response(
                "delete_objects",
                {},
                {"Bucket": "os-image-staging", "Delete": {"Objects": batch, "Quiet": True}},
            )
        Store(catalog, client).delete_objects(objects)
        stub.assert_no_pending_responses()

        stub.add_response(
            "delete_objects",
            {"Errors": [{"Key": "k0", "Code": "AccessDenied"}]},
            {"Bucket": "os-image-staging", "Delete": {"Objects": objects[:1], "Quiet": True}},
        )
        with pytest.raises(publish.PublishError, match="AccessDenied"):
            Store(catalog, client).delete_objects(objects[:1])


def test_protected_builds_group_consumers_per_build(catalog):
    def protect(image, version):
        return {"image_url": f"{BASE_URL}/debian/{image}/{version}/{image}-{version}.qcow2"}

    protected = {
        "protected/infra.json": protect("debian-base", "20260910-0000"),
        "protected/edge/vm1.json": protect("debian-container", "20260901-0000"),
        "protected/edge/vm2.json": protect("debian-container", "20260927-0000"),
        "protected/lab/a/b/c/vm3.json": protect("debian-container", "20260901-0000"),
        "protected/lab/gone.json": {"image_url": f"{BASE_URL}/debian/debian-cont/1/x.qcow2"},
    }
    builds, unmatched = publish.protected_builds(catalog, ProtectedStore([], protected))
    assert [(b.image.name, b.version, b.consumers) for b in builds] == [
        ("debian-base", "20260910-0000", ("infra",)),
        ("debian-container", "20260927-0000", ("edge/vm2",)),
        ("debian-container", "20260901-0000", ("edge/vm1", "lab/a/b/c/vm3")),
    ]
    assert unmatched == {f"{BASE_URL}/debian/debian-cont/1/x.qcow2": ["lab/gone"]}


def test_anonymous_client_signs_nothing(catalog):
    client = publish.anonymous_client(catalog)
    assert client.meta.config.signature_version is UNSIGNED
    assert client.meta.config.s3 == {"addressing_style": "path"}


def summary_build(version, built, published=None):
    build = {"BUILD_VERSION": version, "BUILD_DATE": built}
    if published:
        build["PUBLISH_DATE"] = published
    return build


def test_summary_builds_carry_timestamps_and_when_each_was_superseded():
    builds = publish.summary_builds(
        [
            summary_build(
                "20260927-1200", "2026-09-27 12:00:00 +0000", "2026-09-27 12:40:00 +0000"
            ),
            summary_build(
                "20260920-1200", "2026-09-20 12:00:00 +0000", "2026-09-20 12:30:00 +0000"
            ),
        ]
    )

    newest, older = builds
    assert newest["PUBLISH_TIMESTAMP"] == int(PUBLISHED.timestamp())
    assert newest["BUILD_TIMESTAMP"] == int(datetime(2026, 9, 27, 12, tzinfo=UTC).timestamp())
    assert "SUPERSEDED_TIMESTAMP" not in newest
    assert older["SUPERSEDED_TIMESTAMP"] == newest["PUBLISH_TIMESTAMP"]
    assert older["BUILD_VERSION"] == "20260920-1200"


def test_summary_builds_without_a_publish_date_use_the_build_date():
    [build] = publish.summary_builds([summary_build("20260927-1200", "2026-09-27 12:00:00 +0000")])
    assert build["PUBLISH_TIMESTAMP"] == build["BUILD_TIMESTAMP"]


def test_images_summary_lists_every_catalog_image_with_its_kind(catalog):
    index = {
        "IMAGE": "debian-edge",
        "BUILDS": [summary_build("20260927-1200", "2026-09-27 12:00:00 +0000")],
    }

    summary = publish.images_summary(catalog, {"debian-edge": index})

    by_name = {i["IMAGE"]: i for i in summary["IMAGES"]}
    assert [i["IMAGE"] for i in summary["IMAGES"]] == [i.name for i in catalog.ordered()]
    edge = by_name["debian-edge"]
    assert (edge["OS"], edge["KIND"], edge["PARENT"], edge["LATEST"]) == (
        "debian",
        "leaf",
        "debian-container",
        "20260927-1200",
    )
    assert len(edge["BUILDS"]) == 1
    assert (by_name["debian-cloud"]["KIND"], by_name["debian-cloud"]["PARENT"]) == ("upstream", "")
    assert by_name["debian-container"]["KIND"] == "parent"
    assert (by_name["debian-media"]["LATEST"], by_name["debian-media"]["BUILDS"]) == ("", [])


class SummaryStore:
    """Store double: get_json_optional from a dict of index.json by key."""

    def __init__(self, indexes):
        self.indexes = indexes
        self.written = {}

    def get_json_optional(self, key):
        return self.indexes.get(key)

    def put_bytes(self, key, body, content_type):
        self.written[key] = (json.loads(body), content_type)


def test_write_images_reads_every_index_and_writes_the_bucket_root(catalog):
    index = {
        "IMAGE": "debian-edge",
        "BUILDS": [summary_build("20260927-1200", "2026-09-27 12:00:00 +0000")],
    }
    store = SummaryStore({f"{PREFIX}/index.json": index})

    summary = publish.write_images(catalog, store)

    assert store.written == {"images.json": (summary, "application/json")}
    edge = next(i for i in summary["IMAGES"] if i["IMAGE"] == "debian-edge")
    assert edge["LATEST"] == "20260927-1200"
