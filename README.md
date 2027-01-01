# homelab.packer

[![validate-templates](https://github.com/dewab-org/homelab-packer/actions/workflows/validate-templates.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/validate-templates.yml)

Per-template build/test status is in the tables below; `validate-templates` is
the static gate (fmt/lint/validate on every push).

Packer templates for building Proxmox VM templates across Linux families (RHEL,
Rocky, Ubuntu) and Windows Server. Cloud-image builds are the default and
maintained path — each is built, cloud-init-enabled, dual-console (VGA +
serial), and clone-verified in CI. ISO/kickstart builds are opt-in.

## Why I built this

I frequently need to create ephemeral lab environments, and I want to use
templates standardized for my environment to speed up the creation process.
These ephemeral VMs are frequently used to demo or test Red Hat Satellite,
Ansible Automation Platform, Docker, Kubernetes, Windows AD, etc. in sandboxed
environments.

## Requirements

Building templates needs the homelab's build plumbing:

### Lab services

- **Proxmox VE** target node with API access — VMs are cloned/created here
  (`PROXMOX_URL`, `PROXMOX_TOKEN_ID` + `PROXMOX_TOKEN_SECRET` for every API
  caller — Packer, `build.py`, `clone-verify.py` — with `PROXMOX_USERNAME` +
  `PROXMOX_PASSWORD` only as a fallback, since a password ticket dies two hours
  after the last call and a Windows build leaves longer gaps than that;
  `PROXMOX_NODE`, `PROXMOX_STORAGE`, `PROXMOX_ISO_STORAGE`). Storage: a thin pool for templates
  and an `iso_images` store holding install ISOs and the `virtio-win` ISO.
- **HashiCorp Vault** (`vault.viking.org`) — every build secret lives in
  `secret/packer` (Proxmox creds, Red Hat/RHN username + password, the
  persistent build/root SSH keys, the Cloudbase-Init URL). Packer's native
  `vault()` and the Ansible lookup both read it via `VAULT_ADDR` /
  `VAULT_TOKEN` / `VAULT_CACERT`.
- **web.viking.org mirror** — RHEL qcow2/DVD
  images (`/cdimages/`), backed by `nas.viking.org:/mnt/pool0/cdimages`.
- **Red Hat account/subscription** — RHEL builds register to RHN during the
  build (creds from Vault) and unregister before templating.
- **Microsoft evaluation ISOs** — Windows templates are installed from the eval
  ISOs on the mirror (`/cdimages/Microsoft/`). The VHD/VHDX-based "cloud" path
  was retired on 2026-09-13; see *Windows cloud images (retired)* below.

### Toolchain (local by-hand builds)

- **Packer** ≥ 1.15 with the `proxmox` and `ansible` plugins (installed by
  `./build.py --init-only`).
- **Python 3.12** venv with `requirements.txt` (proxmoxer, ansible-core) and the
  collections in `requirements.yml`; **Ansible** runs the Linux playbooks.
- **pre-commit** — owns all formatting/auto-fixes and lint (packer fmt, yamllint,
  markdownlint, ansible-lint, gitleaks). Install with `pre-commit install`.
- `sshpass`, `xorriso`, `openssh` for the build/verify helpers.

### CI

- **Arc-runners** — self-hosted GitHub Actions Runner Controller pool (on the
  k3s cluster) that runs the per-template build/verify pipelines; they need lab
  network + Vault access. The weekly `build-templates` fan-out runs on
  `ubuntu-latest` (GitHub-hosted) and only dispatches, so it never ties one up.
- Repo secret `VAULT_CACERT` (the lab CA bundle) and repo var `VAULT_ADDR`.
  CI authenticates to Vault with **Kubernetes auth** — the arc-runners present
  their projected service-account token to `auth/kubernetes/role/packer-ci`
  (policy `github-actions-packer`, 4h tokens). There is deliberately no stored
  Vault token: the old `VAULT_TOKEN` secret was *not* non-expiring — it died on
  Vault's 768h default on 2026-08-28 and every scheduled build failed for two
  weeks before anyone noticed. If that secret still exists in the repo, delete
  it. The fan-out dispatches the per-template workflows with `GITHUB_TOKEN`
  (`actions: write`).

## Per-template build → test pipelines

Each cloud template has its own pipeline (`template-*.yml`) that builds **and**
clone-tests just that one template — so a single template's failure (or fix) is
isolated and visible on its own badge instead of buried in one big job. Each
delegates to the reusable [`_build-test-template.yml`](.github/workflows/_build-test-template.yml),
which self-heals a missing clone-source base, builds (with retries + a
template-exists check), then clone-verifies. They all serialize on one
concurrency group (a single Proxmox target). The weekly `build-templates`
workflow re-runs these cloud pipelines for drift detection — it dispatches each
serially, so every badge above reflects the weekly run too.

| Template | Build → test |
| --- | --- |
| Rocky 9 cloud | [![template-rocky-9-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-9-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-9-cloud.yml) |
| Rocky 10 cloud | [![template-rocky-10-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-10-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-10-cloud.yml) |
| Ubuntu 24.04 cloud | [![template-ubuntu-24.04-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-24.04-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-24.04-cloud.yml) |
| Ubuntu 26.04 cloud | [![template-ubuntu-26.04-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-26.04-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-26.04-cloud.yml) |
| Windows Server 2022 Core ISO | [![template-windows-2022-core-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2022-core-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2022-core-iso.yml) |
| Windows Server 2022 Desktop ISO | [![template-windows-2022-desktop-experience-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2022-desktop-experience-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2022-desktop-experience-iso.yml) |
| Windows Server 2025 Core ISO | [![template-windows-2025-core-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2025-core-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2025-core-iso.yml) |
| Windows Server 2025 Desktop ISO | [![template-windows-2025-desktop-experience-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2025-desktop-experience-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-windows-2025-desktop-experience-iso.yml) |

Windows is built from ISO (the four rows above). Each is a full Windows Setup
plus Windows Update, about two hours, so they run last in the weekly fan-out.
The former VHD-based `template-windows-*-cloud` pipelines were retired on
2026-09-13 (see *Windows cloud images (retired)*).

### Linux ISO/kickstart templates — by-hand, disabled

The Linux ISO builds mirror the same per-template structure (`template-*-iso.yml`)
but are **`workflow_dispatch`-only and `gh workflow disable`d**: the cloud-image
builds produce the same result in minutes, while the installer-driven builds are
slow and fragile (boot-command timing), so they never run on push or schedule.
Enable + dispatch a pipeline when you specifically need a CI ISO rebuild, or
just run `./build.py builds/linux/<os>/<ver>-iso` locally.

| Template | Build → test (disabled) |
| --- | --- |
| RHEL 9 ISO | [![template-rhel-9-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-9-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-9-iso.yml) |
| RHEL 10 ISO | [![template-rhel-10-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-10-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-10-iso.yml) |
| Rocky 9 ISO | [![template-rocky-9-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-9-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-9-iso.yml) |
| Rocky 10 ISO | [![template-rocky-10-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-10-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-10-iso.yml) |
| Ubuntu 24.04 ISO | [![template-ubuntu-24.04-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-24.04-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-ubuntu-24.04-iso.yml) |

### Red Hat — disabled 2026-12-31

The Red Hat Developer subscription expired, so RHEL cannot register during a build
and nothing builds it: not on push, not in the weekly fan-out, and no `build.py`
keyword (`all`, `cloud`, `linux`) includes it. Both cloud pipelines are
`gh workflow disable`d (the RHEL ISO pipelines already were), and the RHEL cloud
templates and bases have been deleted from Proxmox. The build directories are kept: to
build RHEL again, renew the subscription, update `secret/packer`, enable the
workflow, bootstrap its base
(`builds/linux/common/scripts/bootstrap-cloud-bases.py --only rhel-<ver>-cloud-base`)
and dispatch it, or run `./build.py builds/linux/rhel/<ver>-cloud`.

| Template | Build → test (disabled) |
| --- | --- |
| RHEL 9 cloud | [![template-rhel-9-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-9-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-9-cloud.yml) |
| RHEL 10 cloud | [![template-rhel-10-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-10-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-10-cloud.yml) |

### EL8 — disabled 2026-12-10

RHEL 8 and Rocky 8 are retired: nothing builds them on push or in the weekly
fan-out, all four pipelines are `gh workflow disable`d, and the templates and
cloud bases have been deleted from Proxmox. The build directories are kept, so
one can still be rebuilt by hand: bootstrap its base first
(`builds/linux/common/scripts/bootstrap-cloud-bases.py --only <os>-8-cloud-base`),
then `./build.py builds/linux/<os>/8-cloud`.

| Template | Build → test (disabled) |
| --- | --- |
| RHEL 8 cloud | [![template-rhel-8-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-8-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-8-cloud.yml) |
| Rocky 8 cloud | [![template-rocky-8-cloud](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-8-cloud.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-8-cloud.yml) |
| RHEL 8 ISO | [![template-rhel-8-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-8-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rhel-8-iso.yml) |
| Rocky 8 ISO | [![template-rocky-8-iso](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-8-iso.yml/badge.svg)](https://github.com/dewab-org/homelab-packer/actions/workflows/template-rocky-8-iso.yml) |

## Layout

Every build directory is suffixed `-iso` or `-cloud` so the flavour is
unambiguous.

- `builds/linux/rhel/{8,9,10}-iso`: RHEL ISO/kickstart builds with RHN registration and Cloud-Init.
- `builds/linux/rhel/{8,9,10}-cloud`: RHEL cloud-image (qcow2) builds cloned from bootstrapped base templates.
- `builds/linux/rocky/{8,9,10}-iso`: Rocky Linux ISO/kickstart builds with Cloud-Init.
- `builds/linux/rocky/{8,9,10}-cloud`: Rocky cloud-image (GenericCloud qcow2) builds.
- `builds/linux/ubuntu/24.04-iso`: Ubuntu 24.04 autoinstall (ISO) build.
- `builds/linux/ubuntu/24.04-cloud`: Ubuntu 24.04 cloud-image build.
- `builds/linux/ubuntu/26.04-cloud`: Ubuntu 26.04 LTS cloud-image build (OpenSSH 10.2 and OpenSSL 3.5: ML-KEM hybrids in SSH and TLS). Shares the Ubuntu playbook in `24.04-iso/ansible`.
- `builds/windows/windows-server-{2022,2025}-{core,desktop-experience}-iso`: Windows Server ISO builds (Core = image index 1, Desktop Experience = index 2) — the maintained Windows path since the VHD-based cloud builds were retired on 2026-09-13.
- `builds/windows/windows-10-iso`: Windows 10 ISO stub.
- `ca/`: Custom CA certificates applied by Linux configure playbooks.
- `build.py`: Init, validate, or build one or all templates.

## Usage

1. Set shared values in `variables.auto.pkrvars.hcl` (language, keyboard, timezone).
2. Set per-release values in `builds/linux/*/*/variables.auto.pkrvars.hcl` (ISO path/URL, checksum, vm_id).
3. Ensure `VAULT_ADDR`, `VAULT_TOKEN`, and `VAULT_CACERT` are set before running Packer. On the KV v2 `secret/` mount, Packer's native `vault()` function reads build secrets from `secret/data/packer`, and the Ansible lookup inherits the same Vault environment from the `packer build` process.
4. Initialize or validate a target before building, for example:

```sh
./build.py --init-only builds/linux/rhel/10-iso
./build.py --validate-only builds/linux/rhel/10-iso
```

1. Build a template, for example:

```sh
./build.py builds/linux/rhel/10-iso
```

## Build targets — cloud-image first

`build.py` accepts a build directory or one of four keywords:

| Target | Builds | |
| --- | --- | --- |
| `all` | the 5 `-cloud` builds (EL8 excluded) | **default** |
| `cloud` | same as `all` | explicit spelling |
| `iso` | the 5 ISO/kickstart builds | opt-in |
| `all-linux` | all 10 enabled Linux builds | the pre-2026-08 `all` |

```sh
./build.py all          # cloud images (fast path)
./build.py iso          # ISO/kickstart builds, explicitly
./build.py builds/linux/rocky/9-cloud
```

**`all` means cloud-only on purpose.** Cloud builds clone a vendor qcow2 and
take minutes; ISO builds drive an installer through a boot command and are far
slower and more fragile — GRUB keystroke timing has broken them more than once.
Both flavours run the same `builds/linux/ansible/` playbooks, so they install
the same packages, CA certificates, and customisations; the resulting templates
differ in how the base OS was laid down, not in what is on them.

Reach for `iso` when a vendor cloud image genuinely will not do: a from-scratch
partition layout, an install-time option such as FIPS or a STIG profile, or an
OS with no published cloud image.

CI follows the same rule. Pushes are handled by the per-template pipelines
(`template-*.yml`), each path-filtered to an allowlist of *only its own build
inputs*, so a change rebuilds just the affected cloud template(s) — never the
ISO builds (there are no ISO pipelines) and never on docs (`.md`). The
`build-templates` is the weekly/manual fan-out that re-runs every active
per-template pipeline serially (drift detection) — the three Linux cloud builds
and the four Windows ISO builds — and since 2026-09-12 it also owns pushes to
SHARED inputs, dispatching only the pipelines a change can affect. The Linux
`template-*-iso` pipelines are by-hand only and disabled; the Windows ISO
pipelines are enabled, because ISO is the Windows path.

## Clone verification

A template that builds cleanly can still be unusable — Linux cloud-init that
never re-arms silently skips user/password/hostname on a clone, and a Windows
template can ship with no cloud-init drive. `tests/clone-verify.py` catches
that: for each template it linked-clones it, attaches a cloud-init payload,
boots it, and proves the guest was actually configured, then destroys the
clone (always, even on failure).

Checks per clone:

- a login user was created from the cloud-init data
- remote access works — SSH with the injected key (Linux), or a validated
  credential (Windows)
- the hostname became the clone's name (a template that did not re-arm keeps
  the build hostname)
- the homelab CA is present in the trust store
- Linux: nothing of the build is left: the first-boot unit
  (`builds/linux/ansible/tasks/firstboot_hardening.yml`) removed the build
  account and its sudo rule, and the clone carries no journal or cloud-init
  state from the build machine. On Ubuntu the cloud-init user must be the only
  account
- Linux: the package policy holds. Nothing the templates do not ship is
  installed (Cockpit, Insights/rhc, bluez, setroubleshoot, snapd, apport,
  VMware tools and the rest), the packages the build relies on are still
  there, rpcbind and the md RAID monitors are disabled, nothing listens on
  111, and no firewalld zone allows cockpit (9090). The lists live in
  `builds/linux/ansible/tasks/remove_unneeded.yml` (EL) and
  `remove_unneeded_debian.yml` (Ubuntu), which remove them at build time;
  clone-verify reads the same files
- EL9/10: the **SCAP baseline is in force** on the clone: kernel settings,
  `/dev/shm` mount options, PAM lockout and the loopback firewall rules read
  from the clone itself, plus the build's own scan result
  (`/etc/homelab-scap-template.json`). EL8 and Ubuntu have no SCAP content
  yet; clone-verify logs "NOT COVERED" for them
- Linux: a **nuclei scan of the running clone** finds nothing at medium or
  above (see below)

### SCAP baseline in the build (EL9/10)

`builds/linux/ansible/tasks/scap_baseline.yml`, imported late in
`common_cleanup.yml`, applies the `scap_remediate` role and then audits with
the `scap_baseline` role (profile `homelab_template`, from
`homelab.documentation` `standards/scap-baseline.yml`). The build **fails** if
anything fails outside `scap_template_known_open` (empty: what is not applied is
excluded in the policy with a reason), or if the scan has errors or unchecked
rules. The HTML report is kept as a CI artifact
(`scap-reports-*`). The scanner is removed afterwards; the template ships a
`/etc/homelab-scap-template.json` that clone-verify reads.

The roles are **not in this repo**: `build.py` fetches them from
`homelab.awx-automations` at the commit pinned in `awx-automations-roles.yml`
(`scap_roles.py`), so a template and a running host are hardened by the same
code. In a build the role leaves out `AllowUsers` (a clone's users come from
cloud-init) and the role-dependent sysctls (forwarding, rp_filter, accept_ra);
the deployed host's own run sets those.

The same pin also fetches `ssh_user_ca` (ADR-0013). `builds/linux/ansible/tasks/ssh_user_ca.yml`
runs it from `common_cleanup.yml`, before the SCAP baseline and before host keys
are removed, so every template trusts the step-ca SSH **user** CA: the CA public
key, `/etc/ssh/principals/<user>` files for `dwhicker` and `heimdall`, and
`sshd_config.d/50-step-user-ca.conf`. `ssh_user_ca_require_accounts: false`,
because cloud-init creates those accounts on the clone, and the build fails if
the drop-in is missing. It never touches `authorized_keys`, and the host
certificate is not baked in (host keys regenerate per clone; AWX signs them
afterwards). Ubuntu builds use their own playbook and do not get the role. To
change the CA key or principals, change the role in awx-automations and move
the pin in `awx-automations-roles.yml`.

- **CI** reads a read-only deploy key from Vault (`secret/packer`
  `AWX_AUTOMATIONS_DEPLOY_KEY`) into a file, never an env var.
- **Local builds** use your own GitHub SSH access.
- **Moving the pin:** merge the awx-automations change, then set `ref` to the
  merge commit. `AWX_AUTOMATIONS_DIR=<checkout>` copies from a local checkout
  instead (development only, and it says so).

### Nuclei scan of the clone

The SCAP/CIS hardening is checked from inside the build; the scan checks what
a fresh VM from the template actually exposes, from the network.
`tests/nuclei_scan.py` (called by clone-verify for every Linux clone):

1. reads the clone's own TCP listeners (`ss`) over SSH and probes each from
   the runner: listening-but-firewalled ports are logged, not scanned;
2. classifies each reachable port (SSH banner, TLS, HTTP, other) and runs
   **only that protocol's templates** against it. sshd defends itself against
   exactly what a scanner does, and a defended sshd makes the SSH templates
   silently match nothing (identical runs gave 3 matches, 0, or a hang), so:
   the SSH templates run **one per nuclei process** (nothing in nuclei bounds
   the connections its network templates open, and a burst trips the CIS
   `MaxStartups`), and on OpenSSH ≥ 9.8 the scanner's own address is put in
   `PerSourcePenaltyExemptList` for the scan through a temporary drop-in,
   read back, and removed afterwards;
3. proves the scan reached its target: every pass carries a homelab canary
   template (`tests/nuclei/canary-*.yaml`) that must match, and the clone's
   sshd journal must show no penalty or `MaxStartups` throttling afterwards;
4. proves the JavaScript SSH templates could talk to sshd at all: nuclei's
   SSH client has a short algorithm list, and against an sshd it cannot
   negotiate with, every one of them "finds nothing". When the upstream
   `ssh-server-enumeration` probe gets no handshake, the scan records a
   `homelab-ssh-javascript-blind` result (high, with nuclei's own reason) in
   place of a clean pass. Ubuntu 24.04 and 26.04 are in that state today (ETM-only MACs)
   and is an accepted, dated exception.

Findings at `medium`+ fail the clone unless listed in
`tests/nuclei/accepted-findings.yml` with a reason and a `reviewBy` date
(expired acceptances fail again). Lower severities are printed only. A missing
nuclei, an empty template download, a timeout or a missed canary fails the
run; `CLONE_VERIFY_NUCLEI=skip` is the only way to turn the scan off, and it
says so in the output. CI installs a pinned, checksummed nuclei and keeps the
raw JSONL as the `nuclei-results-*` artifact. Locally, install nuclei
(`brew install nuclei`) or set `NUCLEI_BIN`; it also runs standalone:
`tests/nuclei_scan.py <ip> --user <user> --key <key>`.

```sh
set -a && source .env && set +a
export PROXMOX_URL=... PROXMOX_TOKEN_ID=... PROXMOX_TOKEN_SECRET=... PROXMOX_NODE=...
./tests/clone-verify.py 9239 9413          # rocky-9 + win-2022 desktop, or any VMIDs
```

Each per-template pipeline runs it as its final step (build → clone-verify), and
the weekly `build-templates` fan-out re-runs those pipelines. It clones live
VMs, so runs never overlap (shared concurrency group + the 9600+ clone VMID
range).

## Diagrams

Colours follow the [Catppuccin Mocha](https://catppuccin.com/palette) palette.

### CI workflow

```mermaid
%%{init: {"theme":"base","themeVariables":{"primaryColor":"#313244","primaryTextColor":"#cdd6f4","primaryBorderColor":"#89b4fa","lineColor":"#89b4fa","fontFamily":"ui-monospace, SFMono-Regular, monospace","clusterBkg":"#181825","clusterBorder":"#585b70","titleColor":"#cdd6f4","edgeLabelBackground":"#11111b"}}}%%
flowchart TD
  dev(["Developer"]):::mauve
  cron{{"Weekly cron — Sun 14:00 UTC"}}:::yellow
  dev -->|"git push"| val
  dev -->|"manual dispatch"| tpl
  cron --> fan

  subgraph gate["CI gate — every push"]
    val[["validate-templates<br/>pre-commit: fmt · lint · gitleaks<br/>+ packer validate"]]:::green
  end

  subgraph orch["Orchestration"]
    fan[["build-templates fan-out<br/>ubuntu-latest<br/>dispatch 9 pipelines SERIALLY"]]:::blue
    iso[["template-*-iso ×7<br/>DISABLED — by hand only"]]:::muted
  end
  fan -->|"one at a time, waits each"| tpl

  subgraph pipe["Per-template cloud pipeline ×9"]
    tpl[["template-*-cloud<br/>push (path-filtered) / dispatch"]]:::sapphire
    reuse[["_build-test-template.yml<br/>on arc-runner (self-hosted)"]]:::lavender
    b1["ensure base<br/>self-heal if missing / undersized"]:::step
    b2["build.py → packer<br/>retries · purge stranded VM"]:::step
    b3["clone-verify<br/>login · hostname · sudo · CA · nuclei"]:::step
    tpl --> reuse --> b1 --> b2 --> b3
  end

  vault[("HashiCorp Vault<br/>vault.viking.org")]:::red
  secrets[/"secret/packer<br/>PROXMOX_* · RHN creds · SSH keys"/]:::peach
  reuse -. "VAULT_ADDR / TOKEN / CACERT" .-> vault
  vault -. "reads" .-> secrets
  secrets -. "used by" .-> b2

  pve[("Proxmox target<br/>single node · shared VMIDs")]:::teal
  b2 --> pve
  b3 --> pve

  classDef mauve fill:#cba6f7,color:#11111b,stroke:#b4befe;
  classDef yellow fill:#f9e2af,color:#11111b,stroke:#fab387;
  classDef green fill:#a6e3a1,color:#11111b,stroke:#94e2d5;
  classDef blue fill:#89b4fa,color:#11111b,stroke:#b4befe;
  classDef sapphire fill:#74c7ec,color:#11111b,stroke:#89dceb;
  classDef lavender fill:#b4befe,color:#11111b,stroke:#89b4fa;
  classDef step fill:#313244,color:#cdd6f4,stroke:#89b4fa;
  classDef red fill:#f38ba8,color:#11111b,stroke:#eba0ac;
  classDef peach fill:#fab387,color:#11111b,stroke:#f9e2af;
  classDef teal fill:#94e2d5,color:#11111b,stroke:#89dceb;
  classDef muted fill:#45475a,color:#a6adc8,stroke:#6c7086,stroke-dasharray:4 3;
```

### VM build flow — Linux and Windows

```mermaid
%%{init: {"theme":"base","themeVariables":{"primaryColor":"#313244","primaryTextColor":"#cdd6f4","primaryBorderColor":"#89b4fa","lineColor":"#89b4fa","fontFamily":"ui-monospace, SFMono-Regular, monospace","clusterBkg":"#181825","clusterBorder":"#585b70","titleColor":"#cdd6f4","edgeLabelBackground":"#11111b"}}}%%
flowchart TD
  subgraph linux["Linux — RHEL / Rocky / Ubuntu"]
    lb["bootstrap base<br/>import vendor qcow2 → resize 60G → template"]:::base
    lc["packer proxmox-clone<br/>clone base → boot"]:::clone
    ls["cloud-init seed<br/>build user + qemu-guest-agent<br/>RHEL: rh_subscription register"]:::seed
    la["Ansible<br/>packages + full upgrade (dnf/apt)<br/>CA trust · sshd · timezone · services"]:::prov
    lu["RHEL only: unregister<br/>retry until identity gone"]:::prov
    lx["cleanup<br/>machine-id · host keys · cloud-init re-arm"]:::prov
    lt["template<br/>cloud-init drive (ide0) · VGA + serial · 60G"]:::tmpl
    lb --> lc --> ls --> la --> lu --> lx --> lt
  end

  subgraph win["Windows — Server 2022 / 2025 (ISO)"]
    wb["Microsoft eval ISO<br/>from the mirror · OVMF/q35 · 80G"]:::base
    wc["packer proxmox-iso<br/>boot_command → Windows Setup → WinRM"]:::clone
    wo["autounattend on the cd_content ISO<br/>edition by windows_image_index"]:::seed
    wu["Windows Update (rgl plugin)<br/>full patch · reboots until clean"]:::update
    wp["PowerShell provisioners<br/>qemu-ga · virtio tools · lab CA · RDP/SSH<br/>EMS/SAC (bcdedit) · Cloudbase-Init · cleanup"]:::prov
    wt["template<br/>cloud-init drive (ide2) · VGA + serial + EMS"]:::tmpl
    wb --> wc --> wo --> wu --> wp --> wt
  end

  cv["clone-verify<br/>clone → cloud-init applies → login + CA → nuclei scan → destroy"]:::verify
  lt --> cv
  wt --> cv

  classDef base fill:#cba6f7,color:#11111b,stroke:#b4befe;
  classDef clone fill:#89b4fa,color:#11111b,stroke:#b4befe;
  classDef seed fill:#f9e2af,color:#11111b,stroke:#fab387;
  classDef prov fill:#313244,color:#cdd6f4,stroke:#89b4fa;
  classDef tmpl fill:#a6e3a1,color:#11111b,stroke:#94e2d5;
  classDef verify fill:#94e2d5,color:#11111b,stroke:#89dceb;
  classDef update fill:#f5c2e7,color:#11111b,stroke:#eba0ac;
```

## Notes

- Each RHEL release registers against Red Hat Network (RHN) using credentials from Vault (`secret/data/packer` in Packer, `secret/packer` via Vault CLI).
- Linux templates rely on Packer's built-in `vault()` function; there is no separate Packer Vault plugin to declare in `required_plugins`.
- Each build run now generates an ephemeral SSH keypair for the build user. The persistent root authorized key still comes from Vault.
- Use `./build.py --ask` to keep the VM around on failure; `./build.py --overwrite` to replace existing VMIDs.
- Use `./build.py --skip` to skip builds when a matching template (or VMID) already exists in Proxmox.
- Use `./build.py --init-only` to run `packer init` only.
- Use `./build.py --validate-only` to run `packer init` and `packer validate` without starting a Proxmox build.
- Builds retry automatically: `./build.py` retries a failed build up to 2 times
  by default (`--retries N`, `--retries 0` to disable), with a 30s pause. A
  retry also fires when packer exits 0 but no template is found — because exit 0
  is a claim, not proof. Retries force-overwrite whatever a failed attempt left
  behind. `--ask` disables the loop (it hands control to packer's on-error
  prompt). Fine-grained retries also wrap the flaky RHEL network steps (RHN /
  Satellite registration, cert download, `dnf`) inside Ansible.
- Use `./build.py --no-verify` to skip the post-build Proxmox check (the check
  needs `PROXMOX_*` set; without them it warns and trusts packer's exit code).
- A non-template VM stranded on the output VMID (e.g. by a cancelled build) is
  destroyed automatically before each build attempt, so a wedged/cancelled run
  self-clears instead of failing the next build with "found matching VM but it
  is not a template".
- VMID mapping (cloud-base = ISO VMID +20, cloud template = ISO VMID +30):
  - RHEL 8/9/10 ISO: 9108/9109/9110; cloud-base: 9128/9129/9130; cloud: 9138/9139/9140
  - Rocky 8/9/10 ISO: 9208/9209/9210; cloud-base: 9228/9229/9230; cloud: 9238/9239/9240
  - Ubuntu 24.04 ISO/autoinstall: 9301; cloud-base: 9310; cloud: 9311
  - Ubuntu 26.04 cloud-base: 9320; cloud: 9321 (no ISO build)

### Crypto hardening (NSA PP-26-4956, 2026-12-31)

What every Linux clone must be, and where each part is proven:

- **One SSH host key: ECDSA P-384.** `ssh-keygen` and cloud-init both default ECDSA to
  256 bits, and `sshd-keygen` / `ssh-keygen -A` recreate Ed25519 and RSA, so
  `tasks/ssh_hostkeys.yml` installs a first-boot unit (`homelab-ssh-hostkeys`) that runs
  after cloud-init and before sshd, removes every other host key type, and makes the
  P-384 key (then `restorecon`s it on SELinux). It runs once per clone, so a key and the
  step-ca host certificate over it are never replaced on a running host. The standard
  bans new P-256 and Ed25519 keys from 2027-03-31.
- **Read back what sshd still offers, not only that the hybrid KEX is present.**
  `tasks/ssh_assert_algorithms.yml` fails the build on anything the crypto standard
  marks disallowed (SHA-1 KEX, CBC and 3DES ciphers, MD5 MACs, any host key other than
  ECDSA), and on Ubuntu (our own lists) on SHA-1 MACs too. `crypto_baseline.yml` does
  the same for the OpenSSL policy (below TLS 1.2, or a pure non-hybrid ML-KEM group).
  clone-verify repeats it against the **running clone**: the host key files, what
  `ssh-keyscan` is offered over loopback, and `sshd -T`.
- **Known deviations are printed, not hidden.** The EL `DEFAULT` crypto-policy still
  offers `hmac-sha1` SSH MACs and, for TLS 1.2, RSA key exchange and CBC suites, all
  of which crypto-standard.yml disallows. Removing HMAC-SHA1 policy-wide would also drop
  Kerberos `aes*-cts-hmac-sha1-96` (IdM enrolment), so it needs a scoped, SSH/TLS-only
  policy module and a decision. Until then every build log lists them ("CRYPTO
  STANDARD DEVIATIONS") and clone-verify logs the SSH ones.
- **SCAP crypto report (informational).** SSG 0.1.83 has no `cnsa` profile for EL9 or
  EL10, so after the CIS gate `scap_baseline.yml` runs the DISA `stig` profile once,
  prints only its crypto rules (crypto-policy, FIPS, approved SSH algorithms, OpenSSL,
  GnuTLS, Kerberos) and copies the HTML report to `SCAP_REPORT_DIR`. STIG is
  FIPS-shaped, so it fails rules our standard answers differently; read it for the
  rest. It never fails a build, and a release without the profile says so in the log
  instead of skipping quietly.

### Windows VMID map

The `+20/+30` arithmetic does not extend cleanly to Windows (Ubuntu already
breaks it too), so the Windows allocation is an explicit table:

| Build | ISO template | scratch during a build |
| --- | --- | --- |
| Server 2022 Core | 9411 | 19411 |
| Server 2022 Desktop Experience | 9413 | 19413 |
| Server 2025 Core | 9401 | 19401 |
| Server 2025 Desktop Experience | 9403 | 19403 |

This is the VMID allocation, not what exists: **no Windows templates exist
since 2026-12-04** (9401, 9411, 9413 and the cloud bases 9422/9424 were
deleted rather than rebuilt for HomeLab Root CA 2). The next build of a
workflow recreates its template with the current CA bundle.

The scratch column is `build.py`'s doing, for every build family: a new
template is built at `vm_id + 10000`, clone-booted, and only then swapped onto
the live VMID (a full clone back, so the VMID that `homelab.proxmox` pins never
changes). A failed rebuild leaves the previous template untouched. `9422` and
`9424` still exist as the dormant VHD bases of the retired cloud path; `9432`
and `9434` are gone (see below).

`9402` is intentionally free. An early Server 2025 desktop-experience build
landed there on 2026-03-12 and was superseded by a rebuild at `9403` on
2026-03-14 which took the canonical name; the repo now tracks the live
template rather than renumbering a working one. `9401` was likewise carrying a
misleading `-base` suffix in Proxmox — it is an ISO build, not a cloud base —
and has been renamed to match this table.

### Windows cloud images (retired 2026-09-13)

There used to be a second Windows path: clone a base template imported from a
Microsoft evaluation VHD/VHDX (`9422`/`9424`), skipping Windows Setup, and
produce `9432`/`9434`. It was retired because it could no longer produce a
patched template at all:

- The eval VHDs are the **2021 GA images** (`20348.169`, newest hotfix
  2021-08-07, MBR/BIOS). Since `windows-update` was added to the cloud builds on
  2026-08-11, every run looped on the current cumulative update — offered as a
  26 GB full package, "installed", rebooted in 50 seconds with no servicing
  phase, and offered again. The guest's Setup log said why on every attempt:
  `Package KB5122882 failed to be changed to the Installed state. Status:
  0x8007000D`. Not disk space (23 GB free); the image itself. The ISO builds
  start from the same `20348.169` media and patch cleanly.
- The loop ran until the job's 5-hour cap, and because CI rebuilt with
  `packer -force` — destroy first, then build — both templates were lost
  (`9432` on 2026-09-12, `9434` on 2026-08-23) and never came back. That
  failure mode is what `build.py`'s scratch-and-swap now prevents for every
  build.

The build directories, `cloud-clone-build.pkr.hcl`, the VHD re-import wrapper
and the two `template-windows-*-cloud` workflows were removed. `9422`/`9424`
were left on Proxmox as dormant bases; delete them when you are sure they are
not wanted (`qm destroy 9422 --purge`), since the VHD/VHDX files are no longer
on the mirror and re-importing would mean downloading from Microsoft again.

**Cloud-init works on these templates.** Cloudbase-Init 1.1.8 is installed from
the project's GitHub releases (`cloudbase.it` times out from this lab; GitHub
does not — the asset is the same official MSI, checksum-pinned), so a clone
consumes the Proxmox cloud-init drive (user, password, hostname, SSH key). The
templates also carry **both consoles**: a `std` VGA display and a serial device
with **EMS/SAC enabled on COM1** (`bcdedit /ems … EMSPORT:1 EMSBAUDRATE:115200`,
self-verified in the build), so the guest is reachable on the serial line too.

**Fully patched at build.** Every Windows build runs the `rgl/windows-update`
provisioner (Windows Update Agent, rebooting until no updates remain), so
rebuilds ship current. This needs Windows Update egress and adds real time —
that's the point. The `Build template` step carries a 270-minute timeout so a
patch loop fails the step (and is reported to Matrix) instead of being killed
silently at the job cap.

One known gap, deliberate:

- **`switch_to_virtio` is off.** Templates ship on SATA/e1000. Moving the boot
  disk to virtio-scsi yields clones that boot into the Recovery Environment —
  having viostor/vioscsi in the driver store does not make the controller
  boot-critical. A fix needs a scratch virtio-scsi disk attached during the
  build so Windows enumerates the controller first.

**Edition selection.** An ISO carries several editions in `install.wim` and the
build picks one with `windows_image_index` (`1` = Core, `2` = Desktop
Experience), which is how one eval ISO yields both the Core and the Desktop
Experience template. (The retired VHD path could not do this — a VHD holds a
single installed edition, and Microsoft only published Desktop Experience
VHDs — which is why Core was always ISO-only.)

- RHEL ISO storage pool: `iso_images` with the following filenames:
  - `rhel-8.10-x86_64-dvd.iso`
  - `rhel-9.9-x86_64-dvd.iso`
  - `rhel-10.3-x86_64-dvd.iso`
  (RHEL ISOs and qcow2 images are mirrored at <https://web.viking.org/cdimages/Linux/RedHat/>, backed by nas.viking.org:/mnt/pool0/cdimages)
- All Linux builds enable Cloud-Init and the QEMU guest agent.
- Every Linux build runs a full package upgrade at build time (`dnf '*' latest` / `apt dist-upgrade`, with retries; shared `builds/linux/ansible/tasks/system_upgrade.yml`), so clones boot fully patched instead of updating on first boot.
- All RHEL and Rocky kickstarts install `cloud-init` during the installer phase; Ansible only verifies and enables it.
- `iso_file` (Proxmox storage reference) takes precedence when set; otherwise `iso_url` downloads and `iso_checksum` validates when provided.
- Rocky and Ubuntu ISO builds can download official ISOs into Packer cache (`**/packer_cache`, ignored by git) or use `iso_file`.
- The Ubuntu cloud-image flow bootstraps a base template from Canonical's released Noble cloud image using Proxmox API import storage caching, then uses Packer `proxmox-clone` to template VMID 9311.
- The cloud builds install the same packages and apply the same customizations as the kickstart builds (base package set, root/build users with identical passwords and authorized keys, sshd `90-packer.conf`, authselect sssd, timezone, enabled services, CA trust, identity cleanup). The one inherent difference: cloud images keep their single-partition root filesystem instead of the kickstart thin-LVM layout with separate `/var`, `/home`, and swap.
- The RHEL/Rocky cloud-image flow works the same way: `builds/linux/common/scripts/bootstrap-cloud-bases.py` creates all six base templates from the pinned images in `builds/linux/common/cloud-base-images.json`; each `*-cloud` build directory symlinks the shared `builds/linux/common/cloud-clone-build.pkr.hcl`. RHEL cloud images register to RHN at cloud-init time (rh_subscription) so qemu-guest-agent can be installed, and are unregistered by the shared `builds/linux/ansible/cloud_configure.yml` before templating. The unregister loops `unregister`/`clean` until `subscription-manager identity` reports nothing (or fails the build), so a flaky unregister can neither ship a still-registered template nor leak an orphaned RHN registration.
- A base template records the sha256 of the image it was built from. Before each cloud build CI runs the bootstrap with `--if-changed`, which rebuilds the base when that differs from the pin in `cloud-base-images.json` (for Ubuntu, from what Canonical publishes now), when no sha256 is recorded, or when the disk size is wrong; so changing a pin is all it takes. Cached images in import storage carry the checksum in their filename, and the new image is downloaded and verified before the old base is destroyed. The script refuses to replace a VM at a base VMID that has a different name. Superseded images stay in import storage until removed by hand.
- Linux cloud base templates are created at 60 G — the bootstrap resizes the imported disk and verifies it (`bootstrap-base-template.py --disk-size`, default 60 G / `PROXMOX_BASE_DISK_SIZE`); clones inherit it and cloud-init's growpart grows the filesystem on first boot. (Windows cloud templates stay at their VHDX sizes: 40 G / 64 G.)
- All cloud templates ship both a `std` VGA display and a serial device; Windows additionally enables EMS/SAC on the serial line.
- CI paths:
  - `template-*-cloud.yml` (one per Linux cloud template) and `template-windows-*-iso.yml` (one per Windows template): build **and** clone-verify for that template — the primary path (badge table above). Dispatched by `build-templates`; not push-triggered themselves.
  - `build-templates`: weekly/manual fan-out that re-runs the active per-template pipelines serially for drift detection (each template's own badge reflects it), and routes shared-input pushes to just the pipelines they affect. Runs on a GitHub-hosted runner so it doesn't tie up an arc-runner; `notify-matrix-fanout.yml` announces its failures from an arc-runner.
  - Linux `template-*-iso.yml`: per-template ISO pipelines — **disabled**, by-hand only.
  - `validate-templates`: static validation (packer fmt/validate, Ansible syntax, pre-commit) on every push.
