# Ubuntu 26.04 Cloud Image

Ubuntu 26.04 LTS template built from Canonical's released Resolute cloud image. There is no 26.04 ISO build: this is the Ubuntu template that carries post-quantum key exchange in both SSH and TLS.

Why it exists next to 24.04 (NSA PP-26-4956, "update software to enable PQC"): 24.04 ships OpenSSH 9.6 (sntrup761 hybrid only, no ML-KEM) and OpenSSL 3.0 (no hybrid TLS group at all). 26.04 ships OpenSSH 10.2 (`mlkem768x25519-sha256`) and OpenSSL 3.5 (`X25519MLKEM768`, `SecP384r1MLKEM1024`, ML-DSA). It also defaults to sudo-rs and uutils coreutils; the build and clone-verify exercise both.

Required outcomes:

- Uses a local Proxmox base template imported from the official Ubuntu Resolute cloud image
- Cloud-Init enabled with a Proxmox cloud-init drive
- QEMU guest agent installed and enabled in the guest image
- Serial console enabled for runtime access
- Template cleanup before import

Notes:

- `../../common/scripts/bootstrap-base-template.py` creates or updates the base template from Canonical's cloud image. The script's defaults are Noble's, so every 26.04 run passes the VMID `9320`, name `ubuntu-26-04-cloud-base` and image arguments shown below (the workflow does).
- The bootstrap script downloads the upstream image through the Proxmox `download-url` API into an import-capable storage. The cached import volume is named after the image's sha256, so a newer release is downloaded rather than served from the cache (`--refresh-image` forces a re-download).
- CI runs the bootstrap with `--if-changed`: the base is rebuilt when Canonical publishes a new release image, so the weekly build picks it up.
- Packer then uses `proxmox-clone` against the base template to generate VMID `9321` with template name `ubuntu-26-04-cloud`.
- The cloned template disk is resized to `60G` by a Proxmox API finalizer after template conversion. If the backing storage is `local-lvm`, the resulting virtual disk is LVM-thin-backed on the host.
- Template customization reuses `../24.04-iso/ansible/configure.yml`, the same Ansible playbook used by the Ubuntu ISO/autoinstall build.
- A Packer-generated NoCloud seed is attached only during the build to install/start `qemu-guest-agent` and inject the build SSH key before Packer discovers the DHCP address.
- Packer connects as the Vault `BUILD_USERNAME` account, never the distro's default `ubuntu` user. A first-boot unit (`../../ansible/tasks/firstboot_hardening.yml`) removes that account and its sudo rule on every clone.
- A post-conversion API finalizer keeps the template's Proxmox cloud-init network config set to DHCP (`ipconfig0=ip=dhcp`).
- `./build.py --overwrite builds/linux/ubuntu/26.04-cloud` replaces an existing VM or template with VMID `9321`.
- The import storage must have the `import` content type enabled. Set `PROXMOX_IMPORT_STORAGE` if it is not `PROXMOX_ISO_STORAGE` or `local`.

Bootstrap the base template:

```sh
set -a
source .env
set +a
OVERWRITE_EXISTING=true builds/linux/common/scripts/bootstrap-base-template.py \
  --base-vm-id 9320 --base-template-name ubuntu-26-04-cloud-base \
  --image-url https://cloud-images.ubuntu.com/releases/26.04/release/ubuntu-26.04-server-cloudimg-amd64.img \
  --checksum-url https://cloud-images.ubuntu.com/releases/26.04/release/SHA256SUMS \
  --import-filename ubuntu-26.04-server-cloudimg-amd64.qcow2
```

Build the final Packer template:

```sh
./build.py --overwrite builds/linux/ubuntu/26.04-cloud
```
