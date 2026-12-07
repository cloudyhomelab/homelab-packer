# homelab images

Builds the homelab VM images (Debian and Fedora) with Packer and Ansible, and publishes them to S3.

The images are for ephemeral VMs: a VM is replaced from a newer image, never upgraded in place. A
change to an image does not need to stay compatible with earlier builds or clean up after them.

- `images.yml`: global config and the image tree. Each tree starts at an upstream from
  `upstream.yml`; every image builds on its parent's latest published build.
- `upstream.yml`: the upstream cloud images, their pinned versions, and the Packages indexes of
  their security suites (`security`, optional).
- `.check_hash`: the files that feed each image's `CHECK_HASH`; a change to them rebuilds the image.
- `required_roles.yml`: roles a playbook must run when a folder for it exists; `validate` checks it.
- `upstream/<os>/`: the Packer template, build-time cloud-init, guest scripts and test seed per OS.
- `ansible/`: the playbooks (`packer-<os>-<image>.yml`), roles, and container apps (`apps/`).
- `src/imagectl/`: the driver.
- `appliances/<host>/`: config for hand-managed hosts outside the image tree, applied through their own UI.

## Host tools

- [uv](https://docs.astral.sh/uv/) (installs Python, Ansible and the driver's dependencies)
- Packer, in the range the templates' `required_version` allows
- QEMU (`qemu-system-x86_64`, `qemu-img`), with `/dev/kvm` for acceleration
- `ssh-keygen` (OpenSSH), `shellcheck`, `xorriso`, `git`
- [grype](https://github.com/anchore/grype) for `publish`; without it the scan is skipped

## Usage

Run from the project root:

```bash
uv run imagectl list                          # the image tree
uv run imagectl storage [--json] IMAGE        # the NFS datasets a VM of the image mounts
uv run imagectl services [--json] [IMAGE]     # the services a VM of the image serves; all images by default
uv run imagectl validate [IMAGE...]           # templates, scripts, driver, playbooks
uv run imagectl plan                          # images that are due, and why
uv run imagectl build [--keep] IMAGE          # local build, never published; --keep keeps the build dir
uv run imagectl publish [-j N]                # build and publish everything due (CI), needs S3_*
uv run imagectl index [IMAGE...]              # rebuild index.json from S3, needs S3_*
uv run imagectl protected                     # builds consumers protect: version, current, age
uv run imagectl purge [--yes]                 # empty the bucket, old versions and protected builds too, needs S3_*
uv run imagectl test IMAGE --local            # boot the newest kept local build
uv run imagectl test IMAGE                    # boot the latest published build
uv run imagectl test IMAGE --no-network       # boot with DHCP but no route beyond the host
uv run imagectl clean [IMAGE...]              # remove kept and failed builds and test downloads
uv run imagectl upstream [UPSTREAM...]        # newer upstream releases, writes nothing
uv run imagectl upstream --update [UPSTREAM...]  # move the pins in upstream.yml (CI)
uv run pytest
```

`-v` on `build` and `publish` streams Packer output while building.

Downloads that outlive a checkout live under `${XDG_CACHE_HOME:-~/.cache}/imagectl`: Packer's
cache (`PACKER_CACHE_DIR` overrides it), the grype DB, and one Ansible collections install per
content of `ansible/requirements.yml`. `clean` leaves them alone.

`build` of an image needs its parent published; it builds on the parent's `latest.json`. An
upstream node is published like an image: its build downloads the pin from upstream and checks it
against the pinned checksum, so no image build depends on the upstream still hosting that version.
An upstream node is due only when it was never published or its pin moved.

`test` boots on a throwaway overlay with the serial console attached; log in as `test`/`test`.
Logging out powers the VM off and ends the run.

## Adding an image

Add its name under its parent's `children:` in `images.yml` and write
`ansible/packer-<os>-<name>.yml`. Settings not given come from `defaults`, never from the parent.

## Firewall

The base image runs the `nftables` role; its ruleset and the sets and chains drop-ins extend are in
`ansible/roles/nftables/files/`. An image's own drop-ins go in `ansible/nftables/<playbook>/`, and
its playbook installs them with the `nftables_dropins` role; Packer passes the playbook
name as `image_playbook`.

They are part of that image's `CHECK_HASH` (`ansible/nftables/{playbook}/**` in `.check_hash`).

## Metrics and logs

The base image runs the `observability` role, which pushes metrics and the journal to the
endpoints set in its playbook; see `ansible/roles/observability/README.md`. Nothing listens beyond localhost, so no
firewall drop-in is needed.

The journal stays on disk because Alloy resumes from its cursor in it: entries not yet shipped
survive a crash, a reboot or an outage of the endpoints.

## Apps and secrets

A container app lives in `ansible/apps/<app>/` and is installed by the
[`binarycodes.homelab.systemd_app`](https://galaxy.ansible.com/ui/repo/published/binarycodes/homelab/)
role:

- `quadlet/`: Podman Quadlet files, installed to `/etc/containers/systemd/`. Each `<name>.container`
  names its image as `Image=<name>.image`, with the reference in the `<name>.image` next to it.
  Every build pulls the image into the qcow2 (`ansible/quadlet-prepull.yml`, run after the
  image's playbook), so boot downloads no layers
- `unit/`: plain systemd units, installed to `/etc/systemd/system/`
- `config/`: config files, installed to `/var/app/<app>/config/`
- `private/`: encrypted files, see below

An image's playbook deploys it:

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

Leave `systemd_app_enable_units` unset: the role would start those units during the build, where
there is no key to decrypt with. A Quadlet's `[Install]` section starts it at boot instead; a plain
unit is enabled from the playbook with `ansible.builtin.systemd` and `enabled: true`, without a
`state`.

An app's files are part of `CHECK_HASH` for every image whose playbook deploys it
(`ansible/apps/{apps}/**` in `.check_hash`), so a change to them rebuilds those images.

Secrets never go in `config/`, a Quadlet or a playbook, and nothing is decrypted while Ansible runs.
They go in `private/`, encrypted:

- as `<name>.sops.<ext>`, encrypted with `sops -e -i` (`ansible/.sops.yaml` has the rule for
  `apps/*/private/`):
  - `.env`, `.yaml`, `.yml`, `.json` and `.ini` are encrypted value by value
  - any other extension is encrypted whole and decrypts to the raw content, e.g. a bare token in
    `<name>.sops.txt`
- or as `<name>.age`, encrypted with `age` to the same recipient

They are baked into the image still encrypted. On the VM, before any of the app's units start,
`homelab-private-decrypt@<app>.service` decrypts them with `/etc/homelab/age.key` into
`/run/app/<app>/private/<name>` (the `.sops` or `.age` marker dropped), where units and Quadlets
reference them (`EnvironmentFile=`, `Volume=`). The VM has to get the key at boot; nothing in this
repo provisions it, and without it the app does not start.

## Persistent storage

An app that keeps data declares it in `ansible/apps/<app>/storage.yml`, one NFS dataset per set of
ZFS properties:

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

The playbook runs the `app_storage` role with the app in `app_storage_apps`. Dataset `<key>` is
exported from the NFS server in the role's defaults as `<server>:<base>/<app>/<key>` and
mounted at `/srv/<app>/<key>`. The role bakes the mount units and `<app>-storage.service`; that
service creates the `dirs` and sets ownership after mounting, since the mount hides anything the
image put there. The app's units order themselves after it (`Requires=` and `After=`). Mounts are
enabled, not started, during the build.

An app with a slot in `ansible/apps/idmap.yml` runs its containers in its own ID range: container
ID `n` becomes `start + slot * size + n`, so root in a container is an unprivileged ID on the VM.
Storage needs a slot, so the app's files on the NFS server are owned by IDs that no other app and
no account on the server uses; a slot does not need storage. The `app_idmap` role, given the app
in `app_idmap_apps`, writes the range to `/etc/subuid` and `/etc/subgid` under the app's
name; `app_storage` runs it as a dependency, so a playbook names `app_idmap` only for an app
without storage. Every `.container` of the app names the range:

```ini
[Container]
SubUIDMap=<app>
SubGIDMap=<app>
```

A container that writes to its storage runs as the dataset's owner (`User=` in the quadlet), not
as root: the NFS server checks permissions itself, so root inside the container gets no override
there and cannot read a directory it does not own.

A slot is never reused or changed while data owned by it exists.

An app that runs as its own rootless user, rather than in quadlets, is also listed in
`app_idmap_rootless_apps`, a play variable. `app_idmap` then creates the user, named after the app,
with UID and GID `start + slot * size`, and its `/etc/subuid` and `/etc/subgid` line starts one ID
higher, since rootless Podman maps container ID 0 to the user itself. Container ID `n` stays
`start + slot * size + n`, so its `storage.yml` owner is `"0:0"`.

The image does not create datasets or exports. `metadata.json` lists every dataset a VM of the
image mounts, its ancestors' included, under `STORAGE` (`app`, `dataset`, `recordsize`), and
`imagectl storage IMAGE` prints the same from the checkout. Whatever deploys the image creates the
missing datasets (preset Generic, so the VM can `chmod`) and exports each to the VM only, with
root mapped to root, before the VM boots. A dataset belongs to the app, so moving an app to
another image keeps its data. `validate` checks the files, that every app with storage has a
slot, that no dataset is declared twice for one image, and that the playbook runs `app_storage`
for exactly the apps it deploys with storage; for every app with a slot, that the playbook gives
it its range and its containers' ID lines.

## Services

An app that serves a public hostname `<service>.cloudyhome.net` declares it in
`ansible/apps/<app>/services.yml`, with the port the app serves it on:

```yaml
services:
  immich:
    port: 2283
```

`metadata.json` lists every service a VM of the image serves, its ancestors' included, under
`SERVICES` (`app`, `service`), and `imagectl services IMAGE` prints the same from the checkout;
without `IMAGE` it prints every image's.
Whatever deploys the image creates the service's DNS records. `validate` checks the files and that
no service is published by more than one image.

## Publishing

CI is the only publisher. `plan`, `publish` and `validate` do not run `imagectl` on the runner:
they call the control plane on the `controlplane` image, which runs the matching catalog action
(`ansible/apps/controlplane/config/`) on its own host.

- `build-and-publish-images` runs on every push to `main` and hourly. Its `plan` job writes
  `imagectl plan` to the run summary; when something is due, its `publish` job waits for approval
  in the `publish` environment, then runs `imagectl publish`. That builds what is due (inputs
  changed, source changed, aged out, or a security update pending) and the descendants of
  anything it rebuilds, parents first, then publishes each build and prunes old ones.
- `refresh-upstream` runs `imagectl upstream --update` daily and opens a pull request when a pin
  moves. The pull request is opened by the cloudyhome bot GitHub App (secrets
  `CLOUDYHOME_BOT_CLIENT_ID` and `CLOUDYHOME_BOT_PRIVATE_KEY`), so `validate` runs on it.
- `validate` runs on pull requests and shows `imagectl plan` in the job summary.

The bucket and its anonymous read policy are set up outside the driver.

Each build lands at `<bucket>/<os>/<image>/<build_version>/` with the qcow2, its `.sha512`, the
CycloneDX SBOM `sbom.cdx.json` and `metadata.json`; an upstream node's build version is the
upstream version, and it has no SBOM, `CHECK_HASH`, `STORAGE` or `SERVICES`; `<bucket>/<os>/<image>/latest.json` is a copy
of the newest `metadata.json`. `<bucket>/<os>/<image>/index.json` lists every build in S3 for that
image, newest first, as
`{"IMAGE": ..., "BUILDS": [<metadata.json>, ...]}`; consumers that mirror the published builds,
such as Terraform, read it. `publish` rewrites it after pruning, and it is never written empty.

Pruning keeps the newest `retain_images` builds of an image, plus any build that is still used:

- the parent named by any image's `latest.json`
- any build named by the `image_url` of a `.json` file anywhere under `<bucket>/protected/`,
  e.g. `protected/<consumer>/<vm>.json` as `{"image_url": "<IMAGE_URL>", ...}`; other fields
  are ignored. Each consumer owns its files and keeps one per build it actually runs; a file
  without a string `image_url` stops pruning.
Inside the image, `/etc/os-image-metadata` holds the same facts, without `STORAGE` and `SERVICES`.

The SBOM comes from syft, run in the build VM by `ansible/sbom.yml` after the image's playbook.
syft and its output stay on a tmpfs that is removed afterwards, so neither ships in the image.
The SBOM leaves out container storage (containerd and Podman): container images follow their
own update cadence, so neither the scan nor the security check below sees them.

A security update is pending when a package installed by dpkg, as the published SBOM lists it,
has a newer version in one of its upstream's `security` indexes. The build upgrades every
package, so the rebuild clears the reason.

`publish` scans each published SBOM with grype and prints the findings that have a fix, the ones a
rebuild or a version bump clears; the publish job copies them into its summary. Findings never fail
a publish.

## License

AGPL-3.0, see `LICENSE`. `ansible/` was imported from homelab-self-provisioner and keeps its own
`ansible/LICENSE`.
