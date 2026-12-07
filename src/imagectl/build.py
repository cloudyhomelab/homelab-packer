"""Build images: locks, build dirs, logs, and running a plan parents first."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from . import cache, check_hash, packer, services, storage, userns
from .catalog import Catalog, Image, Source
from .preflight import Latest, source_from_latest
from .publish import Build

BUILD_DIR = "build"
# hex digits of the requirements hash that name a collections cache dir
COLLECTIONS_KEY_LENGTH = 16
CACHE_ENTRY_RE = re.compile(r"^([0-9a-f]{40})\.")

LatestReader = Callable[[Image], "Latest | None"]
# the SBOM path is None for an upstream node
Publisher = Callable[[Build, Path, Path | None], None]
Download = Callable[[str, Path], None]


# the shell convention for a process ended by SIGINT
INTERRUPTED_EXIT = 128 + signal.SIGINT
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class BuildError(Exception):
    pass


class Interrupted(BuildError):
    pass


class Stop:
    """SIGINT/SIGTERM handling for packer runs.

    The first signal cancels every packer, starts nothing new and skips publishing, but lets an
    upload in progress finish. A second one kills the packers and exits at once.
    """

    def __init__(self) -> None:
        self.requested = threading.Event()
        # reentrant: the handler runs on the main thread, possibly while it holds the lock
        self._lock = threading.RLock()
        self._children: set[subprocess.Popen] = set()

    def install(self) -> None:
        for sig in STOP_SIGNALS:
            signal.signal(sig, self._handle)

    def check(self) -> None:
        if self.requested.is_set():
            raise Interrupted("interrupted")

    @contextmanager
    def track(self, proc: subprocess.Popen) -> Iterator[None]:
        with self._lock:
            self._children.add(proc)
            # a signal between Popen and here would otherwise miss this packer
            if self.requested.is_set():
                self._signal(proc, signal.SIGINT)
        try:
            yield
        finally:
            with self._lock:
                self._children.discard(proc)

    def _handle(self, signum: int, frame: object) -> None:
        if self.requested.is_set():
            print("imagectl: killing packer and exiting", file=sys.stderr, flush=True)
            self._signal_all(signal.SIGKILL)
            # an upload runs in a worker thread, which nothing else can stop
            os._exit(INTERRUPTED_EXIT)
        self.requested.set()
        name = signal.Signals(signum).name
        print(
            f"imagectl: {name}, cancelling builds; send it again to kill packer",
            file=sys.stderr,
            flush=True,
        )
        self._signal_all(signal.SIGINT)

    def _signal_all(self, sig: int) -> None:
        with self._lock:
            for proc in self._children:
                self._signal(proc, sig)

    @staticmethod
    def _signal(proc: subprocess.Popen, sig: int) -> None:
        # the whole group, as a terminal would: packer, its plugins, QEMU and ansible
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)


stop = Stop()


def build_root(root: Path) -> Path:
    return root / BUILD_DIR


def packer_cache_dir() -> Path:
    configured = os.environ.get("PACKER_CACHE_DIR")
    path = Path(configured) if configured else cache.root() / "packer"
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def collections_dir(root: Path) -> Path:
    # keyed by content, so jobs at different commits share it without replacing each other's install
    requirements = root / packer.ANSIBLE_DIR / "requirements.yml"
    content = requirements.read_bytes() if requirements.is_file() else b""
    key = hashlib.sha256(content).hexdigest()[:COLLECTIONS_KEY_LENGTH]
    return (cache.root() / "collections" / key).resolve()


@contextmanager
def image_lock(root: Path, name: str) -> Iterator[None]:
    locks = build_root(root) / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / f"{name}.lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BuildError(f"{name} is already being built") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def run_logged(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    verbose: bool,
    prefix: str,
) -> None:
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"$ {' '.join(cmd[:2])} ...\n")
        log.flush()
        stop.check()
        # its own session, so only Stop signals it and it can kill the whole group
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        with stop.track(proc):
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                if verbose:
                    sys.stdout.write(f"[{prefix}] {line}")
                    sys.stdout.flush()
            code = proc.wait()
    if code != 0:
        stop.check()
        raise BuildError(f"{cmd[0]} {cmd[1]} failed with exit code {code}, see {log_path}")


def install_collections(root: Path) -> Path:
    """Install ansible/requirements.yml into its cache dir, unless an earlier run already did."""
    target = collections_dir(root)
    if target.is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    # staged and renamed into place, so a dir under the final name is always a complete install
    staging = Path(tempfile.mkdtemp(prefix=".install-", dir=target.parent))
    try:
        requirements = root / packer.ANSIBLE_DIR / "requirements.yml"
        if requirements.is_file():
            subprocess.run(
                [
                    "ansible-galaxy",
                    "collection",
                    "install",
                    "-r",
                    str(requirements),
                    "-p",
                    str(staging),
                ],
                cwd=root,
                env={**os.environ, "ANSIBLE_COLLECTIONS_PATH": str(staging)},
                check=True,
                stdout=subprocess.DEVNULL,
            )
        try:
            staging.rename(target)
        except OSError:
            # a concurrent run installed the same requirements first
            if not target.is_dir():
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return target


def packer_init(root: Path, images: list[Image], env: dict[str, str]) -> None:
    """One packer init per template dir, before any build starts."""
    done = set()
    for image in images:
        if image.os in done or not (root / packer.template_dir(image)).is_dir():
            continue
        done.add(image.os)
        subprocess.run(packer.init_command(image), cwd=root, env=env, check=True)


def cache_key(checksum: str) -> str:
    # the name Packer gives a download it verified against checksum
    return hashlib.sha1(checksum.encode()).hexdigest()


def prune_packer_cache(cache: Path, current_checksums: set[str]) -> list[str]:
    keep = {cache_key(c) for c in current_checksums}
    removed = []
    for entry in sorted(cache.iterdir()):
        m = CACHE_ENTRY_RE.match(entry.name)
        if entry.is_file() and m and m.group(1) not in keep:
            entry.unlink()
            removed.append(entry.name)
    return removed


def current_checksums(catalog: Catalog, latest: dict[str, Latest | None]) -> set[str]:
    """Checksums of every image's current source: its parent's latest.json."""
    sums = set()
    for image in catalog.ordered():
        parent_latest = latest.get(image.name)
        if image.children and parent_latest and parent_latest.get("IMAGE_CHECKSUM"):
            sums.add(parent_latest["IMAGE_CHECKSUM"])
    return sums


def resolve_source(catalog: Catalog, image: Image, read_latest: LatestReader) -> Source:
    if image.upstream is not None:
        return catalog.upstream_source(image)
    assert image.parent is not None
    parent = catalog.get(image.parent)
    latest = read_latest(parent)
    if latest is None:
        raise BuildError(f"publish `{parent.name}` first")
    return source_from_latest(latest)


@dataclass
class BuildOptions:
    verbose: bool = False
    keep: bool = False


def download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as response, dest.open("wb") as f:
        shutil.copyfileobj(response, f, 1024 * 1024)


def verify(path: Path, checksum: str) -> None:
    algorithm, expected = checksum.split(":", 1)
    with path.open("rb") as f:
        actual = hashlib.file_digest(f, algorithm).hexdigest()
    if actual != expected:
        raise BuildError(f"{path.name}: {algorithm} {actual} does not match {checksum}")


def run_upstream(
    catalog: Catalog,
    image: Image,
    options: BuildOptions,
    publisher: Publisher | None = None,
    fetch: Download = download,
) -> Path:
    """Download an upstream node's pin and verify it; publish it if a publisher is given."""
    root = catalog.root
    source = catalog.upstream_source(image)
    up = catalog.root_upstream(image)
    with image_lock(root, image.name):
        # the upstream version names the build, so a copy's folder says what it is
        clock = packer.Clock(up.version, packer.Clock.now().build_timestamp)
        build_dir = build_root(root) / image.name / clock.build_version
        # nothing to debug in a failed download, and a leftover must not block the retry
        if build_dir.exists():
            shutil.rmtree(build_dir)
        build_dir.mkdir(parents=True)
        image_path = build_dir / packer.image_file(image, clock)
        try:
            fetch(source.url, image_path)
        except OSError as e:
            raise BuildError(f"{source.url}: {e}") from None
        verify(image_path, source.checksum)
        if publisher is not None:
            stop.check()
            git = packer.git_info(root)
            publisher(Build(image, source, clock, "", git), image_path, None)
        if not options.keep:
            remove_build_dir(build_dir)
        return build_dir


def run_build(
    catalog: Catalog,
    image: Image,
    read_latest: LatestReader,
    options: BuildOptions,
    publisher: Publisher | None = None,
) -> Path:
    """Build one image; publish it if a publisher is given. Returns the build dir."""
    if image.upstream is not None:
        return run_upstream(catalog, image, options, publisher)
    root = catalog.root
    missing = packer.missing_files(root, image)
    if missing:
        raise BuildError(f"{image.name}: missing {', '.join(missing)}")
    # the roles only fail once the build VM runs, and an owner outside its range does not fail
    found = [
        *storage.problems(catalog).get(image.name, []),
        *services.problems(catalog).get(image.name, []),
        *userns.problems(catalog).get(image.name, []),
    ]
    if found:
        raise BuildError(f"{image.name}: {'; '.join(found)}")

    with image_lock(root, image.name):
        source = resolve_source(catalog, image, read_latest)
        image_hash = check_hash.for_image(catalog, image)
        git = packer.git_info(root)
        clock = packer.Clock.now()
        build_dir = build_root(root) / image.name / clock.build_version
        try:
            build_dir.mkdir(parents=True)
        except FileExistsError:
            raise BuildError(f"{build_dir} already exists") from None
        log_path = build_dir / "packer.log"
        env = packer.environment(root, packer_cache_dir(), collections_dir(root))

        with tempfile.TemporaryDirectory(prefix=f"imagectl-{image.name}-") as tmp:
            inputs = packer.BuildInputs(
                image=image,
                source=source,
                clock=clock,
                check_hash=image_hash,
                git=git,
                output_directory=(build_dir / "output").resolve(),
                sbom_file=(build_dir / packer.SBOM_FILE).resolve(),
                accelerator=packer.detect_accelerator(),
                ssh=packer.generate_ssh(Path(tmp)),
            )
            run_logged(
                packer.build_command(inputs), root, env, log_path, options.verbose, image.name
            )

        image_path = inputs.output_directory / packer.image_file(image, clock)
        if not image_path.is_file():
            raise BuildError(f"packer finished but {image_path} does not exist")
        if not inputs.sbom_file.is_file():
            raise BuildError(f"packer finished but {inputs.sbom_file} does not exist")
        if publisher is not None:
            stop.check()
            datasets = storage.image_datasets(catalog, image)
            published = tuple(d.published() for d in datasets)
            served = services.image_services(catalog, image)
            names = tuple(s.published() for s in served)
            result = Build(image, source, clock, image_hash, git, published, names)
            publisher(result, image_path, inputs.sbom_file)
        if not options.keep:
            remove_build_dir(build_dir)
        return build_dir


def remove_build_dir(build_dir: Path) -> None:
    """Remove a finished build, and its image's dir once no kept build is left in it."""
    shutil.rmtree(build_dir)
    # safe under the image lock; a kept build or a failed one leaves the dir non-empty
    with suppress(OSError):
        build_dir.parent.rmdir()


def clean(root: Path, name: str) -> list[Path]:
    """Remove an image's kept and failed builds and its test dir; the caches stay."""
    removed = []
    with image_lock(root, name):
        for path in (build_root(root) / name, build_root(root) / "test" / name):
            if path.exists():
                shutil.rmtree(path)
                removed.append(path)
    with suppress(OSError):
        (build_root(root) / "test").rmdir()
    return removed


@dataclass(frozen=True)
class Outcome:
    status: str  # "ok", "failed" or "skipped"
    detail: str = ""


def run_scheduled(
    catalog: Catalog,
    due: list[str],
    build_one: Callable[[Image], None],
    jobs: int,
) -> dict[str, Outcome]:
    """Build the due images parents first, at most `jobs` at once.

    A child starts only after its parent (if due) has finished successfully. A failure skips
    the image's descendants only.
    """
    due_set = set(due)
    pending = [name for name in (i.name for i in catalog.ordered()) if name in due_set]
    results: dict[str, Outcome] = {}
    running: dict[Future, str] = {}

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        while pending or running:
            if stop.requested.is_set():
                for name in pending:
                    results[name] = Outcome("skipped", "interrupted")
                pending.clear()
            for name in list(pending):
                parent = catalog.get(name).parent
                if parent in due_set:
                    if parent not in results:
                        continue
                    if results[parent].status != "ok":
                        results[name] = Outcome("skipped", f"{parent} {results[parent].status}")
                        pending.remove(name)
                        continue
                if len(running) >= jobs:
                    break
                pending.remove(name)
                running[pool.submit(build_one, catalog.get(name))] = name

            if not running:
                continue
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                name = running.pop(future)
                error = future.exception()
                if error is None:
                    results[name] = Outcome("ok")
                else:
                    results[name] = Outcome("failed", str(error) or type(error).__name__)
    return {name: results[name] for name in (i.name for i in catalog.ordered()) if name in results}
