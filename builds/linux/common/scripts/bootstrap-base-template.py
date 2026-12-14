#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    repo_root = next(
        (p for p in Path(__file__).resolve().parents if (p / ".venv").is_dir()),
        Path(__file__).resolve().parents[4],
    )
    venv_python = repo_root / ".venv" / "bin" / "python3"
    if venv_python.is_file() and os.access(venv_python, os.X_OK) and sys.executable != str(venv_python):
        os.execv(str(venv_python), [str(venv_python)] + sys.argv)

import argparse
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import urllib.parse

import requests
from proxmoxer import ProxmoxAPI, ResourceException
from proxmoxer.tools.tasks import Tasks


DEFAULT_IMAGE_URL = (
    "https://cloud-images.ubuntu.com/releases/noble/release/"
    "ubuntu-24.04-server-cloudimg-amd64.img"
)
DEFAULT_CHECKSUM_URL = "https://cloud-images.ubuntu.com/releases/noble/release/SHA256SUMS"
DEFAULT_IMPORT_FILENAME = "ubuntu-24.04-server-cloudimg-amd64.qcow2"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bootstrap a cloud-image base template in Proxmox using the API."
    )
    parser.add_argument("--proxmox-url", default=os.environ.get("PROXMOX_URL"))
    parser.add_argument("--proxmox-user", default=os.environ.get("PROXMOX_USERNAME"))
    parser.add_argument("--proxmox-password", default=os.environ.get("PROXMOX_PASSWORD"))
    parser.add_argument("--node", default=os.environ.get("PROXMOX_NODE"))
    parser.add_argument("--target-storage", default=os.environ.get("PROXMOX_STORAGE"))
    parser.add_argument(
        "--import-storage",
        default=os.environ.get("PROXMOX_IMPORT_STORAGE"),
        help="File-based Proxmox storage with import content enabled.",
    )
    parser.add_argument("--base-vm-id", type=int, default=int(os.environ.get("PROXMOX_BASE_VM_ID", "9310")))
    parser.add_argument(
        "--base-template-name",
        default=os.environ.get("PROXMOX_BASE_TEMPLATE_NAME", "ubuntu-24-04-cloud-base"),
    )
    parser.add_argument("--bridge", default=os.environ.get("PROXMOX_BRIDGE", "vmbr0"))
    parser.add_argument("--vlan-tag", type=int, default=int(os.environ.get("PROXMOX_VLAN_TAG", "10")))
    parser.add_argument("--memory-mb", type=int, default=int(os.environ.get("PROXMOX_BASE_MEMORY_MB", "2048")))
    parser.add_argument("--cores", type=int, default=int(os.environ.get("PROXMOX_BASE_CORES", "2")))
    parser.add_argument(
        "--disk-size",
        default=os.environ.get("PROXMOX_BASE_DISK_SIZE", "60G"),
        help="Grow the imported OS disk to this size (default 60G). Cloud images "
        "import at only a few GB; build-time upgrades and clones need real space.",
    )
    parser.add_argument("--image-url", default=os.environ.get("CLOUD_IMAGE_URL", DEFAULT_IMAGE_URL))
    parser.add_argument(
        "--checksum-url",
        default=os.environ.get("CLOUD_IMAGE_CHECKSUM_URL", DEFAULT_CHECKSUM_URL),
    )
    parser.add_argument(
        "--checksum",
        default=os.environ.get("CLOUD_IMAGE_CHECKSUM"),
        help="Literal sha256 of the image; skips --checksum-url when set.",
    )
    parser.add_argument("--import-filename", default=os.environ.get("PROXMOX_IMPORT_FILENAME", DEFAULT_IMPORT_FILENAME))
    parser.add_argument("--overwrite", action="store_true", default=os.environ.get("OVERWRITE_EXISTING") == "true")
    parser.add_argument(
        "--if-changed",
        action="store_true",
        help="Do nothing when the base template was built from this image; otherwise (re)build it. What CI runs.",
    )
    parser.add_argument("--refresh-image", action="store_true", help="Re-download the upstream image into import storage.")
    return parser.parse_args()


def require(value: str | None, name: str) -> str:
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def proxmox_client(url: str, user: str, password: str) -> ProxmoxAPI:
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        raise SystemExit(f"Invalid PROXMOX_URL: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return ProxmoxAPI(parsed.hostname, user=user, password=password, verify_ssl=False, port=port)


def read_checksum(checksum_url: str, image_url: str) -> str:
    """The sha256 upstream publishes for the image right now.

    Never cached: a rolling URL (Ubuntu's release image) keeps its name when the
    image changes, and a cached list would hide the change.
    """
    image_name = Path(urllib.parse.urlparse(image_url).path).name
    response = requests.get(checksum_url, timeout=60)
    response.raise_for_status()
    for line in response.text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lstrip("*") == image_name:
            return parts[0]
    raise SystemExit(f"Unable to find checksum for {image_name} in {checksum_url}")


def versioned_filename(filename: str, checksum: str) -> str:
    """Name the cached import volume after its content.

    Proxmox reports no checksum for a stored volume, so the name carries it: a
    cached file can never pass for a newer image, and it was verified against
    this checksum when download-url wrote it.
    """
    path = Path(filename)
    return f"{path.stem}-{checksum[:12]}{path.suffix}"


def wait_task(prox: ProxmoxAPI, upid: str, timeout: int = 1800) -> None:
    status = Tasks.blocking_status(prox, upid, timeout=timeout, polling_interval=2)
    if status is None:
        raise SystemExit(f"Timed out waiting for Proxmox task {upid}")
    if status.get("exitstatus") not in (None, "OK"):
        raise SystemExit(f"Proxmox task failed: {upid}: {status}")


def find_import_volume(prox: ProxmoxAPI, node: str, storage: str, filename: str) -> str | None:
    try:
        volumes = prox.nodes(node).storage(storage).content.get(content="import")
    except ResourceException as exc:
        raise SystemExit(
            f"Unable to list import content on storage {storage!r}. "
            "Ensure the storage supports and enables the 'import' content type."
        ) from exc

    for volume in volumes:
        volid = volume.get("volid", "")
        if volid.rsplit("/", 1)[-1] == filename:
            return volid
    return None


def select_import_storage(prox: ProxmoxAPI, requested_storage: str | None) -> str:
    if requested_storage:
        return requested_storage

    storages = prox.storage.get()
    candidates = [
        storage
        for storage in storages
        if "import" in storage.get("content", "").split(",")
    ]
    if not candidates:
        raise SystemExit(
            "No Proxmox storage has the 'import' content type enabled. "
            "Set PROXMOX_IMPORT_STORAGE after enabling import content on a file-backed storage."
        )

    shared_candidates = [storage for storage in candidates if int(storage.get("shared", 0)) == 1]
    selected = (shared_candidates or candidates)[0]["storage"]
    print(f"Using auto-selected Proxmox import storage {selected}")
    return selected


def delete_volume(prox: ProxmoxAPI, node: str, storage: str, volid: str) -> None:
    upid = prox.nodes(node).storage(storage).content(volid).delete()
    wait_task(prox, upid)


def ensure_import_volume(prox: ProxmoxAPI, args: argparse.Namespace, checksum: str) -> str:
    existing = find_import_volume(prox, args.node, args.import_storage, args.import_filename)
    if existing and not args.refresh_image:
        print(f"Using cached Proxmox import volume {existing}")
        return existing

    if existing:
        print(f"Removing stale cached import volume {existing}")
        delete_volume(prox, args.node, args.import_storage, existing)

    print(f"Downloading {args.image_url} to Proxmox storage {args.import_storage} as {args.import_filename}")
    upid = prox.nodes(args.node).storage(args.import_storage)("download-url").post(
        content="import",
        url=args.image_url,
        filename=args.import_filename,
        checksum=checksum,
        **{"checksum-algorithm": "sha256"},
    )
    wait_task(prox, upid)

    volid = find_import_volume(prox, args.node, args.import_storage, args.import_filename)
    if not volid:
        raise SystemExit(f"Downloaded image was not found in import storage {args.import_storage}")
    return volid


def find_base(prox: ProxmoxAPI, args: argparse.Namespace) -> dict | None:
    """The VM at the base VMID, or None. Refuses one that is not this base."""
    entry = next(
        (r for r in prox.cluster.resources.get(type="vm") if int(r.get("vmid", -1)) == args.base_vm_id),
        None,
    )
    if entry is not None and entry.get("name") != args.base_template_name:
        raise SystemExit(
            f"VMID {args.base_vm_id} holds {entry.get('name')!r}, not {args.base_template_name!r}; refusing to replace it."
        )
    return entry


def rebuild_reason(prox: ProxmoxAPI, args: argparse.Namespace, checksum: str) -> str | None:
    """Why the base template has to be (re)built, or None when it is current."""
    entry = find_base(prox, args)
    if entry is None:
        return "it does not exist"
    config = prox.nodes(entry["node"]).qemu(args.base_vm_id).config.get()
    if not config.get("template"):
        return "it is not a template (an earlier bootstrap did not finish)"
    recorded = re.search(r"image-sha256=([0-9a-f]{64})", config.get("description", ""))
    if not recorded:
        return "it does not record which image it was built from"
    if recorded.group(1) != checksum:
        return f"the image changed ({recorded.group(1)[:12]} -> {checksum[:12]})"
    if args.disk_size and f"size={args.disk_size}" not in config.get("scsi0", ""):
        return f"its OS disk is not {args.disk_size}"
    return None


def destroy_vm(prox: ProxmoxAPI, node: str, vmid: int) -> None:
    try:
        prox.nodes(node).qemu(vmid).status.stop.post()
        time.sleep(2)
    except ResourceException:
        pass

    upid = prox.nodes(node).qemu(vmid).delete(
        purge=1,
        **{"destroy-unreferenced-disks": 1},
    )
    wait_task(prox, upid)


def create_base_template(prox: ProxmoxAPI, args: argparse.Namespace, import_volid: str, checksum: str) -> None:
    if find_base(prox, args) is not None:
        if not args.overwrite:
            raise SystemExit(
                f"VMID {args.base_vm_id} already exists. Re-run with --overwrite or set OVERWRITE_EXISTING=true."
            )
        print(f"Destroying existing VM/template {args.base_vm_id}")
        destroy_vm(prox, args.node, args.base_vm_id)

    print(f"Creating base template {args.base_template_name} ({args.base_vm_id})")
    create_params = {
        "vmid": args.base_vm_id,
        "name": args.base_template_name,
        "memory": args.memory_mb,
        "cores": args.cores,
        "sockets": 1,
        "cpu": "host",
        "machine": "q35",
        "bios": "ovmf",
        "ostype": "l26",
        "scsihw": "virtio-scsi-pci",
        "agent": "enabled=1,fstrim_cloned_disks=1",
        "hotplug": "network,disk,cpu,memory,usb",
        "numa": 1,
        # Both consoles on every template: a VGA display (clean web console) and
        # a serial device (headless / cloud-init logging). vga=serial0 made the
        # serial line the ONLY display, so the Proxmox web console showed the
        # raw serial stream — systemd's decorated output renders as C1/"PAD"
        # glyph boxes there. std VGA + serial socket gives a clean default
        # console and keeps serial available; clones inherit both.
        "serial0": "socket",
        "vga": "std",
        "net0": f"virtio,bridge={args.bridge},tag={args.vlan_tag}",
        "efidisk0": f"{args.target_storage}:1,efitype=4m,pre-enrolled-keys=1",
        "scsi0": f"{args.target_storage}:0,import-from={import_volid},discard=on,ssd=1",
        "ide2": f"{args.target_storage}:cloudinit",
        "boot": "order=scsi0",
        "ipconfig0": "ip=dhcp",
        "description": f"{args.base_template_name} base template for Packer proxmox-clone builds, imported from {args.import_filename} on {datetime.now(ZoneInfo('America/Chicago')).strftime('%Y-%m-%d %H:%M:%S %Z')}. image-sha256={checksum}",
    }
    upid = prox.nodes(args.node).qemu.post(**create_params)
    wait_task(prox, upid)

    # Cloud images import at their native (small) virtual size — a few GB. Grow
    # the OS disk so build-time package upgrades have room and clones get a
    # usable disk; cloud-init growpart expands the filesystem on first boot.
    # Verify the resize took rather than trusting the call (validate, never
    # assume success).
    if args.disk_size:
        print(f"Resizing scsi0 to {args.disk_size}")
        prox.nodes(args.node).qemu(args.base_vm_id).resize.put(disk="scsi0", size=args.disk_size)
        scsi0 = ""
        for _ in range(30):
            scsi0 = prox.nodes(args.node).qemu(args.base_vm_id).config.get().get("scsi0", "")
            if f"size={args.disk_size}" in scsi0:
                print(f"  scsi0 now: {scsi0}")
                break
            time.sleep(2)
        else:
            raise SystemExit(f"disk resize to {args.disk_size} did not take (scsi0={scsi0})")

    upid = prox.nodes(args.node).qemu(args.base_vm_id).template.post()
    wait_task(prox, upid)


def main() -> int:
    args = parse_args()
    args.proxmox_url = require(args.proxmox_url, "PROXMOX_URL")
    args.proxmox_user = require(args.proxmox_user, "PROXMOX_USERNAME")
    args.proxmox_password = require(args.proxmox_password, "PROXMOX_PASSWORD")
    args.node = require(args.node, "PROXMOX_NODE")
    args.target_storage = require(args.target_storage, "PROXMOX_STORAGE")

    checksum = (args.checksum or read_checksum(args.checksum_url, args.image_url)).lower()
    prox = proxmox_client(args.proxmox_url, args.proxmox_user, args.proxmox_password)
    if args.if_changed:
        reason = rebuild_reason(prox, args, checksum)
        if reason is None:
            print(f"Base template {args.base_template_name} ({args.base_vm_id}) is current: image {checksum[:12]}")
            return 0
        print(f"Building base template {args.base_template_name} ({args.base_vm_id}): {reason}")
        args.overwrite = True
    args.import_storage = select_import_storage(prox, args.import_storage)
    args.import_filename = versioned_filename(args.import_filename, checksum)
    # The image is downloaded and verified BEFORE the old base is destroyed, so a
    # failed download leaves the old one in place.
    import_volid = ensure_import_volume(prox, args, checksum)
    create_base_template(prox, args, import_volid, checksum)
    print(f"Base template ready: {args.base_template_name} ({args.base_vm_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
