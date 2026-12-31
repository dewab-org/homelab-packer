# AGENTS

- Project: Packer templates for Proxmox VM templates (Linux families and Windows stubs).
- Entry points: `builds/linux/rhel/10-iso/build.pkr.hcl` and sibling release directories (each `-iso` or `-cloud`).
- Conventions: Keep files ASCII; prefer explicit variables over hard-coded values.
- Usage: `./build.py builds/linux/rhel/10-iso` (add `--ask`, `--overwrite`, `--skip`, `--retries N`, or `--no-verify` as needed). Builds retry twice by default and verify the template exists in Proxmox after packer exits 0.
- Use a single top-level `ca` directory for all CA certs.
- All Linux distros should install python3 as part of the base image (not as a separate provisioner step).
- Windows templates should use `autounattend.xml` for unattended installation.
- All Linux distros should configure a serial console during installation and for usage after install.
- ISO handling: `iso_file` (Proxmox storage reference) takes precedence; otherwise use `iso_url` and `iso_checksum` when defined.
- Ansible playbooks are named `ansible/configure.yml` under each build directory.
- Shared build variables live in `variables.auto.pkrvars.hcl` at repo root.
- RHEL builds are DISABLED since 2026-12-31 (the Red Hat Developer subscription expired). When they are re-enabled, they register against Red Hat Network (RHN) using credentials from Vault (`secret/data/packer` for Packer `vault()`, `secret/packer` for Vault CLI access).
- RHEL/Rocky 8 uses Python 3.9 in the guest image for Ansible compatibility; keep ansible-core at 2.15.
