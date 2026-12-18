"""imagectl: build, publish and test the homelab VM images."""

from __future__ import annotations

import functools
import json
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from . import (
    build,
    check_hash,
    packer,
    preflight,
    publish,
    required_roles,
    scan,
    security,
    services,
    storage,
    testvm,
    upstream,
    userns,
)
from .catalog import IMAGES_FILE, Catalog, CatalogError, Image, Source, load


def fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def select_images(catalog: Catalog, names: list[str]) -> list[Image]:
    if not names:
        return catalog.ordered()
    unknown = [n for n in names if n not in catalog.images]
    if unknown:
        raise CatalogError([f"unknown image {n!r}" for n in unknown])
    return [i for i in catalog.ordered() if i.name in names]


def table(rows: list[list[str]]) -> str:
    widths = [max(len(row[c]) for row in rows) for c in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)) for row in rows]
    return "\n".join(line.rstrip() for line in lines)


app = typer.Typer(
    help=__doc__,
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="markdown",
    context_settings={"help_option_names": ["-h", "--help"]},
)
Verbose = Annotated[
    bool, typer.Option("-v", "--verbose", help="Stream packer output while building.")
]


def run(fn: Callable[[], int]) -> int:
    """fn's exit code, with the driver's expected errors reported as one line each."""
    try:
        return fn()
    except CatalogError as e:
        for error in e.errors:
            print(f"error: {error}", file=sys.stderr)
        return 1
    except (
        build.BuildError,
        publish.PublishError,
        preflight.PreflightError,
        security.SecurityError,
        upstream.UpstreamError,
        check_hash.CheckHashError,
        testvm.TestVmError,
    ) as e:
        return fail(str(e))
    except FileNotFoundError as e:
        if e.filename and "/" not in str(e.filename):
            return fail(f"{e.filename} not found on PATH (see README for host tools)")
        raise
    except subprocess.CalledProcessError as e:
        return fail(f"{' '.join(map(str, e.cmd[:3]))} failed with exit code {e.returncode}")


def command(name: str) -> Callable[[Callable[..., int]], Callable[..., None]]:
    """Register fn as a subcommand whose returned int is the exit code."""

    def register(fn: Callable[..., int]) -> Callable[..., None]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs) -> None:
            raise typer.Exit(run(lambda: fn(*args, **kwargs)))

        return app.command(name)(wrapper)

    return register


def project_root() -> Path:
    root = Path.cwd()
    if not (root / IMAGES_FILE).is_file():
        raise CatalogError(
            [f"run imagectl from the project root ({IMAGES_FILE} not found in {root})"]
        )
    return root


def project() -> Catalog:
    return load(project_root())


@command("list")
def cmd_list() -> int:
    """Print the image tree, children under their parent."""
    catalog = project()
    rows = [["IMAGE", "PLAYBOOK", "DISK", "MEMORY", "CPUS", "SOURCE"]]
    for image in catalog.ordered():
        name = "  " * image.depth + image.name
        if image.upstream is not None:
            rows.append([name, "", "", "", "", catalog.upstream_source(image).url])
            continue
        settings = [image.playbook, image.disk_size, str(image.memory), str(image.cpus)]
        rows.append([name, *settings, image.parent or ""])
    print(table(rows))
    return 0


@command("storage")
def cmd_storage(
    image: Annotated[
        str, typer.Argument(metavar="IMAGE", help="The image to list.", show_default=False)
    ],
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the STORAGE list of metadata.json instead.")
    ] = False,
) -> int:
    """List the datasets a VM of an image mounts, its ancestors' included.

    Reads the checkout, not S3: the list the next publish of the image would carry.
    """
    catalog = project()
    datasets = storage.image_datasets(catalog, catalog.get(image))
    if as_json:
        print(json.dumps([d.published() for d in datasets], indent=2))
        return 0
    if not datasets:
        print(f"{image} mounts no storage")
        return 0
    rows = [["APP", "DATASET", "RECORDSIZE", "MOUNT"]]
    for d in datasets:
        rows.append([d.app, d.name, d.recordsize or "default", d.path])
    print(table(rows))
    return 0


@command("services")
def cmd_services(
    image: Annotated[
        str | None,
        typer.Argument(
            metavar="[IMAGE]", help="The image to list. Default: all.", show_default=False
        ),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the SERVICES list of metadata.json instead.")
    ] = False,
) -> int:
    """List the services a VM of an image serves, its ancestors' included; without IMAGE, for
    every image, as a tree like list.

    Reads the checkout, not S3: the list the next publish of the image would carry.
    """
    catalog = project()
    if image is not None:
        served = services.image_services(catalog, catalog.get(image))
        if as_json:
            print(json.dumps([s.name for s in served], indent=2))
            return 0
        if not served:
            print(f"{image} serves no services")
            return 0
        rows = [["APP", "SERVICE", "PORT"]]
        rows.extend([s.app, s.name, str(s.port)] for s in served)
        print(table(rows))
        return 0

    if as_json:
        by_image = {
            i.name: [s.name for s in services.image_services(catalog, i)] for i in catalog.built()
        }
        print(json.dumps(by_image, indent=2))
        return 0
    rows = [["IMAGE", "APP", "SERVICE", "PORT"]]
    for node in catalog.ordered():
        name = "  " * node.depth + node.name
        served = [] if node.upstream is not None else services.image_services(catalog, node)
        if not served:
            rows.append([name, "", "", ""])
            continue
        for index, s in enumerate(served):
            rows.append([name if index == 0 else "", s.app, s.name, str(s.port)])
    print(table(rows))
    return 0


def validate_source(catalog: Catalog, image: Image) -> Source:
    """What packer validate gets as the source: the parent's folder.

    validate never reads latest.json, so an image is validated without a published parent.
    """
    assert image.parent is not None
    parent = catalog.get(image.parent)
    return Source(parent.name, catalog.public_url(catalog.image_prefix(parent) + "/"), "none")


def run_check(label: str, cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> bool:
    print(f"--- {label}", flush=True)
    try:
        ok = subprocess.run(cmd, cwd=cwd, env=env).returncode == 0
    except FileNotFoundError:
        print(f"{cmd[0]} not found")
        ok = False
    print(f"{label}: {'ok' if ok else 'FAILED'}", flush=True)
    return ok


@command("validate")
def cmd_validate(
    images: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[IMAGE]...", help="Images to validate. Default: all.", show_default=False
        ),
    ] = None,
) -> int:
    """Validate templates, scripts, .check_hash rules, required roles, storage, services, ID
    ranges and playbooks.

    Reads no latest.json, so an image validates without a published parent. An upstream node
    has nothing to validate.
    """
    catalog = project()
    root = catalog.root
    targets = [i for i in select_images(catalog, images or []) if i.upstream is None]
    failures: dict[str, list[str]] = {i.name: [] for i in targets}
    global_ok = True

    collections = build.install_collections(root)
    env = packer.environment(root, build.packer_cache_dir(), collections)
    build.packer_init(root, targets, env)

    if (root / "upstream").is_dir():
        global_ok &= run_check(
            "packer fmt", ["packer", "fmt", "-check", "-diff", "-recursive", "upstream"], root
        )

    hashes = check_hash.compute_all(catalog)
    for rule in hashes.unmatched:
        print(f".check_hash:{rule.line_no}: {rule.template!r} matches no file for any image")
        global_ok = False
    missing_roles = required_roles.missing_roles(catalog)
    storage_problems = storage.problems(catalog)
    service_problems = services.problems(catalog)
    userns_problems = userns.problems(catalog)

    git = packer.git_info(root)
    clock = packer.Clock.now()
    with tempfile.TemporaryDirectory(prefix="imagectl-validate-") as tmp:
        ssh = packer.generate_ssh(Path(tmp))
        for image in targets:
            missing = packer.missing_files(root, image)
            if missing:
                failures[image.name].append("missing " + ", ".join(missing))
                continue
            if image.name in hashes.errors:
                failures[image.name].append(f"CHECK_HASH: {hashes.errors[image.name]}")
            failures[image.name].extend(missing_roles.get(image.name, []))
            failures[image.name].extend(storage_problems.get(image.name, []))
            failures[image.name].extend(service_problems.get(image.name, []))
            failures[image.name].extend(userns_problems.get(image.name, []))
            inputs = packer.BuildInputs(
                image=image,
                source=validate_source(catalog, image),
                clock=clock,
                check_hash=hashes.hashes.get(image.name, "unknown"),
                git=git,
                output_directory=(build.build_root(root) / image.name / "validate").resolve(),
                sbom_file=(build.build_root(root) / image.name / packer.SBOM_FILE).resolve(),
                accelerator="none",
                ssh=ssh,
            )
            print(f"--- packer validate {image.name}", flush=True)
            result = subprocess.run(
                packer.validate_command(inputs), cwd=root, env=env, capture_output=True, text=True
            )
            if result.returncode != 0:
                print(result.stdout + result.stderr, end="")
                failures[image.name].append("packer validate failed")

    for os_name in sorted({i.os for i in targets}):
        scripts = sorted((root / "upstream" / os_name / "scripts").glob("*.sh"))
        if scripts:
            global_ok &= run_check(
                f"shellcheck {os_name}",
                ["shellcheck", *[str(s.relative_to(root)) for s in scripts]],
                root,
            )

    global_ok &= run_check("ruff check", ["ruff", "check", "."], root)
    global_ok &= run_check("ruff format", ["ruff", "format", "--check", "--quiet", "."], root)
    ansible = root / packer.ANSIBLE_DIR
    if ansible.is_dir():
        global_ok &= run_check(
            "ansible-lint", ["ansible-lint", "--offline", "-q"], ansible, env=env
        )

    print()
    rows = [["IMAGE", "RESULT"]]
    for image in targets:
        problems = failures[image.name]
        rows.append([image.name, "ok" if not problems else "FAILED: " + "; ".join(problems)])
    print(table(rows))
    if not global_ok:
        print("\nrepository checks failed, see above")
    return 0 if global_ok and not any(failures.values()) else 1


def print_plan(due: list[preflight.Due]) -> None:
    if not due:
        print("nothing is due")
        return
    print(table([["IMAGE", "REASON"], *[[d.image, d.reason] for d in due]]))


def hash_errors(result: check_hash.Result) -> None:
    for name, error in result.errors.items():
        print(f"{name}: cannot compute CHECK_HASH: {error}", file=sys.stderr)


@command("plan")
def cmd_plan() -> int:
    """List the images `publish` would build, and why.

    An image is due when its inputs or source changed, it aged out, its parent is due, or
    a security update is out for a package it ships. Reads latest.json and the SBOMs
    anonymously, so it needs no credentials.
    """
    catalog = project()
    hashes = check_hash.compute_all(catalog)
    checker = security.Checker(
        catalog,
        lambda image, latest: preflight.fetch_json(
            catalog.public_url(security.sbom_key(catalog, image, latest))
        ),
    )
    due, _ = preflight.plan(
        catalog,
        dict(hashes.hashes),
        lambda image: preflight.fetch_latest(catalog, image),
        datetime.now(UTC),
        checker,
    )
    print_plan(due)
    hash_errors(hashes)
    return 1 if hashes.errors else 0


@command("build")
def cmd_build(
    image: Annotated[
        str, typer.Argument(metavar="IMAGE", help="The image to build.", show_default=False)
    ],
    keep: Annotated[
        bool, typer.Option("--keep", help="Keep the build dir for `imagectl test --local`.")
    ] = False,
    verbose: Verbose = False,
) -> int:
    """Build one image locally. Never publishes.

    Builds whether or not the image is due. An image builds on its parent's published
    latest.json, so the parent has to be published first; an upstream node downloads its pin.
    """
    catalog = project()
    root = catalog.root
    target = catalog.get(image)
    env = packer.environment(root, build.packer_cache_dir(), build.install_collections(root))
    build.packer_init(root, [target], env)
    build.stop.install()
    try:
        build_dir = build.run_build(
            catalog,
            target,
            lambda img: preflight.fetch_latest(catalog, img),
            build.BuildOptions(verbose=verbose, keep=keep),
        )
    except build.Interrupted as e:
        fail(str(e))
        return build.INTERRUPTED_EXIT
    except build.BuildError as e:
        return fail(str(e))
    if keep:
        print(f"{target.name}: built, kept in {build_dir}")
    else:
        print(f"{target.name}: built")
    return 0


@command("clean")
def cmd_clean(
    images: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[IMAGE]...", help="Images to clean. Default: all.", show_default=False
        ),
    ] = None,
) -> int:
    """Remove kept and failed local builds and `test` downloads. Keeps the caches."""
    catalog = project()
    root = catalog.root
    for image in select_images(catalog, images or []):
        for path in build.clean(root, image.name):
            print(f"removed {path.relative_to(root)}")
    return 0


@command("publish")
def cmd_publish(
    jobs: Annotated[int, typer.Option("-j", "--jobs", min=1, help="Parallel builds.")] = 2,
    verbose: Verbose = False,
) -> int:
    """Build and publish every image `plan` lists (CI).

    Builds parents first, then publishes each build and prunes old ones. Needs
    S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY.
    """
    catalog = project()
    root = catalog.root
    store = publish.Store(catalog, publish.s3_client(catalog))

    hashes = check_hash.compute_all(catalog)
    checker = security.Checker(
        catalog,
        lambda image, latest: store.get_json_optional(security.sbom_key(catalog, image, latest)),
    )
    due, latest = preflight.plan(
        catalog, dict(hashes.hashes), store.latest, datetime.now(UTC), checker
    )
    print_plan(due)
    hash_errors(hashes)

    removed = build.prune_packer_cache(
        build.packer_cache_dir(), build.current_checksums(catalog, latest)
    )
    for name in removed:
        print(f"packer cache: removed {name}")
    if not due:
        return 1 if hashes.errors else 0

    due_images = [catalog.get(d.image) for d in due]
    env = packer.environment(root, build.packer_cache_dir(), build.install_collections(root))
    build.packer_init(root, due_images, env)
    # builds publish in parallel; each rewrite must read the index the other one just wrote
    images_lock = threading.Lock()

    def publisher(result: publish.Build, image_path: Path, sbom_path: Path | None) -> None:
        meta = publish.publish(catalog, store, result, image_path, sbom_path)
        print(f"{result.image.name}: published {meta['IMAGE_URL']}", flush=True)
        for key in publish.prune(catalog, store, result.image):
            print(f"{result.image.name}: pruned {key}", flush=True)
        index = publish.write_index(catalog, store, result.image)
        print(f"{result.image.name}: indexed {len(index['BUILDS'])} builds", flush=True)
        with images_lock:
            publish.write_images(catalog, store)
        if sbom_path is not None:
            findings = scan.scan(sbom_path)
            print(scan.report(result.image.name, findings), flush=True)

    def build_one(image: Image) -> None:
        print(f"{image.name}: building", flush=True)
        build.run_build(
            catalog, image, store.latest, build.BuildOptions(verbose=verbose), publisher
        )

    build.stop.install()
    outcomes = build.run_scheduled(catalog, [d.image for d in due], build_one, jobs)
    print()
    rows = [["IMAGE", "RESULT", "DETAIL"]]
    rows += [[name, o.status, o.detail] for name, o in outcomes.items()]
    print(table(rows))
    if build.stop.requested.is_set():
        return build.INTERRUPTED_EXIT
    failed = any(o.status != "ok" for o in outcomes.values())
    return 1 if failed or hashes.errors else 0


@command("index")
def cmd_index(
    images: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[IMAGE]...", help="Images to index. Default: all.", show_default=False
        ),
    ] = None,
) -> int:
    """Rebuild each image's index.json from its builds in S3, then images.json.

    `publish` does this after every build; this is for images without one, and for
    repairs. Needs S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY.
    """
    catalog = project()
    store = publish.Store(catalog, publish.s3_client(catalog))
    failed = False
    for image in select_images(catalog, images or []):
        try:
            index = publish.write_index(catalog, store, image)
        except publish.PublishError as e:
            failed = True
            print(f"error: {e}", file=sys.stderr)
            continue
        print(f"{image.name}: indexed {len(index['BUILDS'])} builds")
    summary = publish.write_images(catalog, store)
    print(f"{publish.IMAGES_KEY}: {len(summary['IMAGES'])} images")
    return 1 if failed else 0


def age(build_date: str, now: datetime) -> str:
    built = datetime.strptime(build_date, packer.BUILD_DATE_FORMAT)
    hours = max(int((now - built).total_seconds() // 3600), 0)
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if days else f"{hours}h"


@command("protected")
def cmd_protected() -> int:
    """List the builds consumers protect from pruning, against each image's current build.

    Reads every .json under `protected/` and the builds' metadata from S3 anonymously, so it
    needs no credentials.
    """
    catalog = project()
    store = publish.Store(catalog, publish.anonymous_client(catalog))
    builds, unmatched = publish.protected_builds(catalog, store)
    for url, consumers in unmatched.items():
        print(f"warning: {url} ({', '.join(consumers)}) matches no image", file=sys.stderr)
    if not builds:
        print("no protected builds")
        return 0
    now = datetime.now(UTC)
    latest = {b.image.name: store.latest(b.image) for b in builds}
    rows = [["IMAGE", "PROTECTED", "CURRENT", "AGE", "CONSUMERS"]]
    for b in builds:
        meta_key = f"{catalog.image_prefix(b.image)}/{b.version}/metadata.json"
        meta = store.get_json_optional(meta_key)
        current = latest[b.image.name]
        rows.append(
            [
                b.image.name,
                b.version,
                current["BUILD_VERSION"] if current else "none",
                age(meta["BUILD_DATE"], now) if meta else "missing",
                ", ".join(b.consumers),
            ]
        )
    print(table(rows))
    return 0


@command("purge")
def cmd_purge(
    yes: Annotated[bool, typer.Option("--yes", help="Delete without asking.")] = False,
) -> int:
    """Delete every object in the bucket, old versions and protected builds included.

    Unpublishes every image: consumers have nothing to read until the next `publish`, which
    builds the whole tree again. The bucket and its policy stay. Needs S3_ACCESS_KEY_ID and
    S3_SECRET_ACCESS_KEY.
    """
    catalog = project()
    bucket = catalog.s3.bucket
    store = publish.Store(catalog, publish.s3_client(catalog))
    versions = store.list_versions()
    if not versions:
        print(f"{bucket} is empty")
        return 0
    keys = {v["Key"] for v in versions}
    print(f"{bucket}: {len(keys)} objects, {len(versions)} versions and delete markers")
    print(
        f"warning: this wipes everything in {bucket}, protected images and "
        f"{publish.PROTECTED_PREFIX} files included",
        file=sys.stderr,
    )
    if not yes:
        answer = typer.prompt(f"type {bucket} to delete them all", default="", show_default=False)
        if answer != bucket:
            return fail("not confirmed, nothing deleted")
    store.delete_objects(versions)
    print(f"{bucket}: deleted {len(versions)} versions and delete markers")
    return 0


@command("upstream")
def cmd_upstream(
    upstreams: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[UPSTREAM]...", help="Upstreams to check. Default: all.", show_default=False
        ),
    ] = None,
    update: Annotated[
        bool, typer.Option("--update", help="Write newer versions and checksums to upstream.yml.")
    ] = False,
) -> int:
    """Check the upstreams in upstream.yml for newer releases.

    Prints pinned against newest and writes nothing, unless --update is given.
    """
    # reads and writes upstream.yml only; images.yml is never opened
    return upstream.check(project_root(), upstreams or [], update)


@command("test")
def cmd_test(
    image: Annotated[
        str, typer.Argument(metavar="IMAGE", help="The image to boot.", show_default=False)
    ],
    local: Annotated[
        bool, typer.Option("--local", help="Boot the newest kept local build instead.")
    ] = False,
    no_network: Annotated[
        bool,
        typer.Option("--no-network", help="Boot with DHCP but no route beyond the host."),
    ] = False,
) -> int:
    """Boot the latest published build of an image in QEMU."""
    catalog = project()
    return testvm.run(catalog, catalog.get(image), local, network=not no_network)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
