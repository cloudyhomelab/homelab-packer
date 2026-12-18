# homelab images

Builds the homelab VM images (Debian and Fedora) with Packer and Ansible and publishes them to S3.
Images are for ephemeral VMs: a VM is replaced from a newer image, never upgraded in place, so a
change need not stay compatible with earlier builds.

- `images.yml`: global config and the image tree. Each tree starts at an upstream; each image builds
  on its parent's latest published build.
- `upstream.yml`: upstream cloud images, pinned versions, optional `security` suite indexes.
- `.check_hash`: files feeding each image's `CHECK_HASH`; a change rebuilds the image.
- `required_roles.yml`: roles a playbook must run when a folder for it exists.
- `upstream/<os>/`: Packer template, build-time cloud-init, guest scripts, test seed.
- `ansible/`: playbooks (`packer-<os>-<image>.yml`), roles, container apps (`apps/`).
- `src/imagectl/`: the driver.
- `appliances/<host>/`: config for hand-managed hosts outside the image tree.

## Host tools

- [uv](https://docs.astral.sh/uv/), Packer (per the templates' `required_version`)
- QEMU (`qemu-system-x86_64`, `qemu-img`) with `/dev/kvm`
- `ssh-keygen`, `shellcheck`, `xorriso`, `git`
- [grype](https://github.com/anchore/grype) for `publish`; the scan is skipped without it

## Usage

```bash
uv run imagectl list                          # image tree
uv run imagectl storage [--json] IMAGE        # NFS datasets a VM of the image mounts
uv run imagectl services [--json] [IMAGE]     # services a VM serves; all images by default
uv run imagectl validate [IMAGE...]           # templates, scripts, driver, playbooks
uv run imagectl plan                          # images that are due, and why
uv run imagectl build [--keep] IMAGE          # local build, never published
uv run imagectl publish [-j N]                # build and publish everything due (CI), needs S3_*
uv run imagectl index [IMAGE...]              # rebuild index.json from S3, needs S3_*
uv run imagectl protected                     # builds consumers protect
uv run imagectl purge [--yes]                 # empty the bucket, protected builds too, needs S3_*
uv run imagectl test IMAGE [--local] [--no-network]  # boot latest published (or local) build
uv run imagectl clean [IMAGE...]              # remove kept/failed builds and test downloads
uv run imagectl upstream [--update] [UPSTREAM...]    # newer upstream releases; --update moves pins (CI)
uv run pytest
```

- `-v` on `build` and `publish` streams Packer output.
- Cache: `${XDG_CACHE_HOME:-~/.cache}/imagectl` (Packer cache, overridable with
  `PACKER_CACHE_DIR`; grype DB; Ansible collections per `ansible/requirements.yml`). `clean` keeps it.
- `build` needs the parent published and builds on its `latest.json`.
- Upstream nodes are published like images: the pin is downloaded and checked against its
  checksum, so no build depends on upstream still hosting it. Due only when unpublished or the pin moved.
- `test` boots a throwaway overlay on the serial console; log in as `test`/`test`; logging out
  powers off.

## Git hooks

- [pre-commit](https://pre-commit.com/), hooks in `.pre-commit-config.yaml`
- Install once per clone: `uv run pre-commit install`
- `pre-commit` stage: file checks, ruff, ansible-lint and pytest, for the staged files
- `pre-push` stage: `imagectl validate`
- `commit-msg` stage: one-line Conventional Commits subject, at most 100 characters, no trailers
- Whole repository: `uv run pre-commit run --all-files`

## Adding an image

Add it under its parent's `children:` in `images.yml` and write `ansible/packer-<os>-<name>.yml`.
Unset settings come from `defaults`, never from the parent.

## Firewall

- The base image runs the `nftables` role (`ansible/roles/nftables/files/`).
- Per-image drop-ins go in `ansible/nftables/<playbook>/`, installed by the `nftables_dropins` role
  (Packer passes `image_playbook`). They are part of that image's `CHECK_HASH`.

## Metrics and logs

- The base image runs the `observability` role (see its README). It only pushes; nothing listens
  beyond localhost.
- The journal is persistent so Alloy resumes from its cursor after a crash, reboot or endpoint outage.

## Apps and secrets

An app lives in `ansible/apps/<app>/` and is installed by
[`binarycodes.homelab.systemd_app`](https://galaxy.ansible.com/ui/repo/published/binarycodes/homelab/):

- `quadlet/` → `/etc/containers/systemd/`. Each `<name>.container` uses `Image=<name>.image`; images
  are pre-pulled into the qcow2 at build (`ansible/quadlet-prepull.yml`)
- `unit/` → `/etc/systemd/system/`
- `config/` → `/var/app/<app>/config/`
- `private/`: encrypted secrets

```yaml
- hosts: all
  become: true
  vars:
    systemd_app_apps_dir: "{{ playbook_dir }}/apps"
  roles:
    - role: binarycodes.homelab.systemd_app
      systemd_app_kind: source
      systemd_app_name: myapp
```

- Leave `systemd_app_enable_units` unset: there is no decryption key at build time. Quadlets start
  via `[Install]`; enable plain units with `ansible.builtin.systemd` `enabled: true`, no `state`.
- An app's files are part of the `CHECK_HASH` of every image that deploys it.

Secrets go only in `private/` and are never decrypted while Ansible runs:

- `<name>.sops.<ext>` via `sops -e -i` (rule in `ansible/.sops.yaml`). `.env`, `.yaml`, `.yml`,
  `.json`, `.ini` are encrypted per value; anything else whole (e.g. a bare token in `.sops.txt`).
- `<name>.age`, encrypted with `age` to the same recipient.
- At boot, `homelab-private-decrypt@<app>.service` decrypts them with `/etc/homelab/age.key` into
  `/run/app/<app>/private/<name>` (marker dropped), before the app's units start. This repo does
  not provision the key; without it the app does not start.

## Persistent storage

Declared in `ansible/apps/<app>/storage.yml`, one NFS dataset per set of ZFS properties:

```yaml
datasets:
  db:
    owner: "999:999"      # uid:gid inside the container
    recordsize: 16K       # optional
  data:
    owner: "1000:1000"
    dirs: [config, jobs]  # optional, made below the mount at boot
  media:
    owner: "1000:1000"
    mode: "0755"          # optional, default 0750; for a dataset other apps mount read-only
```

- The playbook runs `app_storage` with the app in `app_storage_apps`. Dataset `<key>` is
  `<server>:<base>/<app>/<key>`, mounted at `/srv/<app>/<key>`.
- `<app>-storage.service` creates `dirs` and sets ownership after mounting (the mount hides what the
  image put there); the app's units `Requires=`/`After=` it. Mounts are enabled, not started, at build.
- The image creates no datasets or exports. They are listed in `metadata.json` `STORAGE` and by
  `imagectl storage IMAGE`; the deployer creates missing ones (preset Generic, so the VM can
  `chmod`) and exports each to the VM only, root mapped to root, before boot.
- A dataset belongs to the app, so moving the app to another image keeps its data.

### ID mapping

- A slot in `ansible/apps/idmap.yml` maps container ID `n` to `start + slot * size + n`. Storage
  requires a slot, so NFS files are owned by IDs nothing else uses. Never reuse or change a slot
  while its data exists.
- `app_idmap` (apps in `app_idmap_apps`) writes `/etc/subuid` and `/etc/subgid`. `app_storage`
  depends on it, so name it only for apps without storage. Every `.container` of the app sets:

  ```ini
  [Container]
  SubUIDMap=<app>
  SubGIDMap=<app>
  ```

- A container writing to storage runs as the dataset owner (`User=`): the NFS server checks
  permissions itself and gives container root no override.
- An app running as its own rootless user is also listed in `app_idmap_rootless_apps`. The user,
  named after the app, gets UID/GID `start + slot * size`; its subuid range starts one higher, and
  its `storage.yml` owner is `"0:0"`.

`validate` checks the files; that every app with storage has a slot; that no dataset is declared
twice per image; that the playbook runs `app_storage` for exactly its apps with storage; and that
slotted apps get their range and ID lines.

## Services

An app serving `<service>.cloudyhome.net` declares it in `ansible/apps/<app>/services.yml`:

```yaml
services:
  immich:
    port: 2283
```

- Listed in `metadata.json` `SERVICES` and by `imagectl services [IMAGE]`; the deployer creates DNS.
- `validate` checks the files and that no service is published by more than one image.

## Publishing

CI is the only publisher. `plan`, `publish` and `validate` call the control plane on the
`controlplane` image, which runs the matching catalog action (`ansible/apps/controlplane/config/`).

- `build-and-publish-images` (push to `main`, hourly): `plan` writes to the run summary; `publish`
  waits for approval in the `publish` environment, then builds what is due (inputs or source
  changed, aged out, security update pending) plus descendants, parents first, publishes and prunes.
- `refresh-upstream` (daily): `imagectl upstream --update`, opening a PR via the cloudyhome bot
  GitHub App (`CLOUDYHOME_BOT_CLIENT_ID`, `CLOUDYHOME_BOT_PRIVATE_KEY`) so `validate` runs on it.
- `validate` (pull requests): shows `imagectl plan` in the job summary.

The bucket and its anonymous read policy are set up outside the driver. Under `<bucket>/<os>/<image>/`:

- `<build_version>/`: qcow2, `.sha512`, CycloneDX SBOM `sbom.cdx.json`, `metadata.json`. Upstream
  nodes use the upstream version and have no SBOM, `CHECK_HASH`, `STORAGE` or `SERVICES`.
- `latest.json`: copy of the newest `metadata.json`.
- `index.json`: `{"IMAGE": ..., "BUILDS": [<metadata.json>, ...]}`, newest first, for consumers
  that mirror builds. Rewritten after pruning, never empty.

At the bucket root, `images.json` lists every catalog image for monitoring, rewritten after every
publish and by `imagectl index`:

- per image: `IMAGE`, `OS`, `KIND` (`upstream`, `parent` or `leaf`), `PARENT`, `LATEST` (empty if
  never published) and `BUILDS` from its `index.json`
- per build, Unix timestamps: `BUILD_TIMESTAMP`, `PUBLISH_TIMESTAMP` and, except on the latest,
  `SUPERSEDED_TIMESTAMP`: when the next newer build was published

Inside the image, `/etc/os-image-metadata` holds the same facts minus `PUBLISH_DATE`, `STORAGE` and
`SERVICES`. Alloy exports it as `os_image_info`.

Pruning keeps the newest `retain_images` builds plus:

- parents named by any `latest.json`
- builds named by `image_url` in any `.json` under `<bucket>/protected/`, e.g.
  `protected/<consumer>/<vm>.json`. Each consumer keeps one file per build it runs; a file without
  a string `image_url` stops pruning.

Security:

- syft builds the SBOM in the build VM (`ansible/sbom.yml`) on a tmpfs, so nothing ships. Container
  storage is excluded; container images have their own update cadence.
- A security update is pending when a dpkg package in the published SBOM has a newer version in an
  upstream `security` index. Builds upgrade every package.
- `publish` scans each SBOM with grype and prints fixable findings to the job summary; findings
  never fail a publish.

## License

AGPL-3.0, see `LICENSE`. `ansible/` was imported from homelab-self-provisioner and keeps its own
`ansible/LICENSE`.
