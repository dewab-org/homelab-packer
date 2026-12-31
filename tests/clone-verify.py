#!/usr/bin/env python3
"""Link-clone a built template and prove it actually works.

For each template this:
  1. linked-clones it to an ephemeral VMID,
  2. attaches a Proxmox cloud-init payload (user, password, SSH key, DHCP),
  3. boots it and waits for the QEMU guest agent,
  4. verifies — per OS — that cloud-init actually configured the guest:
       * a login user was created from the cloud-init data,
       * remote access works (SSH for Linux; validated credential for Windows),
       * the hostname became the clone's name (proves cloud-init re-armed;
         a template that did not re-arm keeps the build hostname),
       * the homelab CA is present in the trust store,
  5. Linux: scans the clone's reachable ports with nuclei (tests/nuclei_scan.py)
     and fails on findings at medium or above that are not accepted,
  6. destroys the clone — always, even on failure.

This exists because a template can build "successfully" and still be unusable:
Linux cloud-init that never re-arms silently skips every per-instance module,
and a Windows template can ship with no Cloudbase-Init or no cloud-init drive.
Only a clone-and-check catches that, so it runs in CI, not by hand.

Connection + auth come from the environment, matching the other scripts:
PROXMOX_URL, PROXMOX_TOKEN_ID / PROXMOX_TOKEN_SECRET (preferred; falls back to
PROXMOX_USERNAME / PROXMOX_PASSWORD), PROXMOX_NODE / PROXMOX_STORAGE.
Exit code is non-zero if any template fails its checks.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    repo_root = next(
        (p for p in Path(__file__).resolve().parents if (p / ".venv").is_dir()),
        Path(__file__).resolve().parents[1],
    )
    venv_python = repo_root / ".venv" / "bin" / "python3"
    if venv_python.is_file() and os.access(venv_python, os.X_OK) and sys.executable != str(venv_python):
        os.execv(str(venv_python), [str(venv_python)] + sys.argv)

import argparse
import base64
import re
import subprocess
import tempfile
import time
import urllib.parse

from proxmoxer import ProxmoxAPI

sys.path.insert(0, str(Path(__file__).resolve().parent))  # also when loaded via importlib
import nuclei_scan  # noqa: E402  (tests/nuclei_scan.py)

CIUSER = "citest"
BUILD_USER = "packer"                  # the Linux build account (Vault BUILD_USERNAME)
CIPASS = "ClOneVerify#2026!"          # ephemeral, lives only for the test clone
CLONE_BASE = 9600                     # test clones land at 9600 + (template % 100)


def log(msg: str) -> None:
    print(msg, flush=True)


def require(value, name):
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def client(url, user, password, token_id, token_secret):
    # Token first, for the reason build.py's proxmox_client() spells out: a
    # password ticket dies two hours after the last call and proxmoxer renews
    # it with itself. This process is short, but the promote it gates is not.
    p = urllib.parse.urlparse(url)
    # timeout: proxmoxer's default is FIVE seconds per HTTP call, and a guest
    # agent exec against a Windows clone that is still settling after its
    # hostname reboot takes longer than that. The first 2025 Core build to get
    # through cleanup (2026-09-29) was thrown away on exactly this - clone made,
    # credential VALID, then "Read timed out. (read timeout=5)" on the next
    # agent call, reported as a harness error and the scratch left unpromoted.
    # Same value build.py uses for its client.
    common = dict(verify_ssl=False, port=p.port or 443, timeout=120)
    if token_id and token_secret:
        token_user, sep, token_name = token_id.partition("!")
        if not sep or not token_user or not token_name:
            raise SystemExit(f"PROXMOX_TOKEN_ID must look like user@realm!tokenname, got {token_id!r}")
        return ProxmoxAPI(p.hostname, user=token_user, token_name=token_name,
                          token_value=token_secret, **common)
    if user and password:
        return ProxmoxAPI(p.hostname, user=user, password=password, **common)
    raise SystemExit("set PROXMOX_TOKEN_ID/PROXMOX_TOKEN_SECRET (preferred) or PROXMOX_USERNAME/PROXMOX_PASSWORD")


def find_node(prox, vm_id, requested):
    if requested:
        return requested
    for r in prox.cluster.resources.get(type="vm"):
        if int(r.get("vmid", -1)) == vm_id:
            return r["node"]
    raise SystemExit(f"cannot find VMID {vm_id}")


def wait_task(prox, node, upid, timeout=1800):
    end = time.time() + timeout
    while time.time() < end:
        st = prox.nodes(node).tasks(upid).status.get()
        if st.get("status") == "stopped":
            if st.get("exitstatus") != "OK":
                raise RuntimeError(f"task {upid} failed: {st.get('exitstatus')}")
            return
        time.sleep(2)
    raise RuntimeError(f"task {upid} timed out")


def wait_agent(prox, node, vm_id, timeout=600):
    """Wait until the guest agent answers ping. Returns True, or False on timeout."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            prox.nodes(node).qemu(vm_id).agent.ping.post()
            return True
        except Exception:
            time.sleep(10)
    return False


def agent_ipv4(prox, node, vm_id):
    """First non-loopback IPv4 the guest agent reports."""
    data = prox.nodes(node).qemu(vm_id).agent("network-get-interfaces").get()
    for iface in data.get("result", []):
        for addr in iface.get("ip-addresses", []) or []:
            ip = addr.get("ip-address", "")
            if addr.get("ip-address-type") == "ipv4" and not ip.startswith("127."):
                return ip
    return None


def agent_exec(prox, node, vm_id, command, timeout=120):
    """Run a command via the guest agent (Windows path; RHEL blocks this)."""
    pid = prox.nodes(node).qemu(vm_id).agent.exec.post(command=command)["pid"]
    end = time.time() + timeout
    while time.time() < end:
        res = prox.nodes(node).qemu(vm_id).agent("exec-status").get(pid=pid)
        if res.get("exited"):
            return res.get("exitcode"), (res.get("out-data") or "") + (res.get("err-data") or "")
        time.sleep(3)
    raise RuntimeError("guest agent exec timed out")


def ssh(ip, key_path, user, cmd, timeout=25):
    """SSH to a Linux clone as the cloud-init user with the injected key."""
    full = [
        "ssh", "-i", key_path,
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=10", "-o", "PreferredAuthentications=publickey",
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        f"{user}@{ip}", cmd,
    ]
    r = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def wait_ssh(ip, key_path, user, timeout=300, interval=5):
    """Poll SSH until login succeeds, or return the last error at the deadline.

    A freshly-cloned cloud image answers the guest agent (network is up) well
    before cloud-init has created the user and started sshd, so the first
    connect routinely gets 'Connection refused'. Waiting for the agent + a fixed
    sleep is not enough — retry the actual login until sshd accepts it. Returns
    (True, "") on success or (False, last_error) on timeout.
    """
    end = time.time() + timeout
    last = "no attempt made"
    while time.time() < end:
        rc, out = ssh(ip, key_path, user, "echo ok")
        if rc == 0 and "ok" in out:
            return True, ""
        last = f"rc={rc}: {out[:120]}"
        time.sleep(interval)
    return False, last


# --------------------------------------------------------------------------- #
# per-OS verification
# --------------------------------------------------------------------------- #

def verify_first_boot(ip, key_path):
    """Linux clones: nothing of the build is left.

    The first-boot unit (tasks/firstboot_hardening.yml) must have removed the
    build account and its sudo rule, on EL also replacing 90-packer.conf before
    sshd came up, and the template must not carry the build machine's journal or
    cloud-init state.
    """
    fails = []
    probe = (
        "[ -e /etc/redhat-release ] && echo FAMILY_EL; "
        "[ -e /var/lib/homelab-firstboot-hardening.done ] && echo FB_DONE; "
        f"id {BUILD_USER} >/dev/null 2>&1 && echo BUILD_USER_PRESENT; "
        f"sudo -n grep -rqs '^{BUILD_USER}[[:space:]]' /etc/sudoers /etc/sudoers.d && echo BUILD_SUDO_PRESENT; "
        "awk -F: '$3>=1000 && $3<60000{print \"ACCOUNT \" $1}' /etc/passwd; "
        "sudo -n grep -qx 'PasswordAuthentication yes' /etc/ssh/sshd_config.d/90-homelab.conf "
        "2>/dev/null && echo DROPIN_PW_YES; "
        "[ -d /etc/ssh/sshd_config.d ] || echo NO_DROPIN_DIR; "
        "sudo -n sshd -T 2>/dev/null | grep -E '^(permitrootlogin|passwordauthentication) '; "
        "echo \"CI_INSTANCES $(sudo -n ls /var/lib/cloud/instances | wc -l)\"; "
        "echo FB_CHECKED"
    )
    rc, out = ssh(ip, key_path, CIUSER, probe)
    if "FB_CHECKED" not in out:
        return [f"could not check the first-boot hardening: {out[:120]}"]
    lines = out.splitlines()
    is_el = "FAMILY_EL" in lines
    if "FB_DONE" not in lines:
        fails.append("first-boot hardening did not run "
                     f"(journalctl -u homelab-firstboot-hardening); got {out!r}")
    if "BUILD_USER_PRESENT" in lines:
        fails.append(f"build account '{BUILD_USER}' still exists")
    if "BUILD_SUDO_PRESENT" in lines:
        fails.append(f"a sudo rule for the build account '{BUILD_USER}' is still present")
    # The clone was given ciuser, so any other account was baked into the
    # template. EL cloud images still ship their distro user, so Ubuntu only.
    if not is_el:
        others = [x.split()[1] for x in lines if x.startswith("ACCOUNT ") and x.split()[1] != CIUSER]
        if others:
            fails.append(f"the template ships accounts of its own: {', '.join(others)}")
    if "CI_INSTANCES 1" not in lines:
        fails.append("the clone carries the build's cloud-init state (/var/lib/cloud/instances)")
    if is_el:
        if "permitrootlogin no" not in lines:
            fails.append("sshd still permits root login")
        # Our drop-in must keep password logins on (decided 2026-12-04). The
        # effective value is cloud-init's call: its 50-cloud-init.conf sorts
        # first and sshd keeps the first value, so a key-only clone like this
        # one reports "no" whatever we write. EL8 has no drop-in directory.
        if "NO_DROPIN_DIR" not in lines and "DROPIN_PW_YES" not in lines:
            fails.append("90-homelab.conf does not keep PasswordAuthentication yes")
    # The journal is persistent, so the first-boot unit must also have dropped
    # the build machine's.
    rc, out = ssh(ip, key_path, CIUSER,
                  "sudo -n find /var/log/journal -mindepth 1 -maxdepth 1 -type d "
                  "! -name \"$(cat /etc/machine-id)\" && echo CHECKED")
    # By content: ssh's own warnings share this output.
    if "CHECKED" not in out or "/var/log/journal/" in out:
        fails.append(f"the clone carries another machine's journal: {out!r}")
    if not fails:
        log("    first-boot hardening OK (no build account or sudo rule, no build state)")
    return fails


def verify_linux(prox, node, vm_id, clone_name, ip, key_path):
    fails = []

    ready, why = wait_ssh(ip, key_path, CIUSER)
    if not ready:
        fails.append(f"SSH login as {CIUSER} never came up within timeout ({why})")
        return fails                       # nothing else works without login

    rc, out = ssh(ip, key_path, CIUSER, "echo ok; hostname; id -un")
    if rc != 0 or "ok" not in out:
        fails.append(f"SSH login as {CIUSER} failed (rc={rc}): {out[:120]}")
        return fails                       # nothing else works without login
    got_host = out.splitlines()[1] if len(out.splitlines()) > 1 else ""
    log(f"    login OK, hostname={got_host}")

    if got_host != clone_name:
        fails.append(f"hostname is '{got_host}', expected '{clone_name}' "
                     "(cloud-init did not re-arm)")

    rc, _ = ssh(ip, key_path, CIUSER, "sudo -n true")
    if rc != 0:
        fails.append("passwordless sudo not configured for cloud-init user")
    else:
        log("    sudo OK")

    # Cross-distro CA check. The trust anchors live in different places
    # (RHEL: /etc/pki/ca-trust/source/anchors; Debian/Ubuntu:
    # /usr/local/share/ca-certificates), and `trust list` (p11-kit) is not on a
    # stock Ubuntu cloud image — so the old RHEL-only check false-failed on
    # Ubuntu even though the CA is baked in at build. Decode each anchor with
    # openssl (present on both) and match the CA subject; fall back to trust.
    ca_check = (
        "for d in /usr/local/share/ca-certificates /etc/pki/ca-trust/source/anchors; do "
        "[ -d \"$d\" ] || continue; "
        "for f in \"$d\"/*.crt \"$d\"/*.pem; do [ -e \"$f\" ] || continue; "
        "openssl x509 -in \"$f\" -noout -subject 2>/dev/null | grep -qi homelab "
        "&& { echo CA_OK; exit 0; }; done; done; "
        "command -v trust >/dev/null 2>&1 && trust list 2>/dev/null | grep -qi homelab "
        "&& { echo CA_OK; exit 0; }; echo CA_MISSING"
    )
    rc, out = ssh(ip, key_path, CIUSER, ca_check)
    if "CA_OK" not in out:
        fails.append("homelab CA not found in the trust store")
    else:
        log("    CA present")

    fails += verify_first_boot(ip, key_path)

    # ISO builds are thin-LVM (volume group "rhel") and must carry the four
    # CIS partitions; cloud-image builds are a single root file system.
    rc, out = ssh(ip, key_path, CIUSER,
                  "sudo -n vgs --noheadings rhel >/dev/null 2>&1 || { echo NO_RHEL_VG; exit 0; }; "
                  "for m in /tmp /var/tmp /var/log /var/log/audit; do "
                  "o=$(findmnt -no OPTIONS $m 2>/dev/null) || { echo MISSING:$m; continue; }; "
                  "case \",$o,\" in *,nodev,*) ;; *) echo NODEV:$m;; esac; "
                  "case \",$o,\" in *,nosuid,*) ;; *) echo NOSUID:$m;; esac; done; echo MOUNTS_CHECKED")
    if "NO_RHEL_VG" not in out:
        bad = [w for w in out.split() if w.split(":")[0] in ("MISSING", "NODEV", "NOSUID")]
        if "MOUNTS_CHECKED" not in out or bad:
            fails.append(f"separate /tmp, /var/tmp, /var/log, /var/log/audit mounts wrong: {bad or out!r}")
        else:
            log("    separate /tmp, /var/tmp, /var/log, /var/log/audit mounts OK")

    fails += verify_package_policy(ip, key_path)
    fails += verify_scap_baseline(ip, key_path)
    fails += verify_crypto_baseline(ip, key_path)
    return fails


# What the templates must not ship, and what must survive the removal. Read
# from the build's own task files so the build and this check cannot drift.
POLICY_TASKS = {
    "el": Path(__file__).resolve().parents[1] / "builds/linux/ansible/tasks/remove_unneeded.yml",
    "debian": Path(__file__).resolve().parents[1] / "builds/linux/ansible/tasks/remove_unneeded_debian.yml",
}


def package_policy(family):
    import yaml
    tasks = yaml.safe_load(POLICY_TASKS[family].read_text())
    facts = next(t["ansible.builtin.set_fact"] for t in tasks if "ansible.builtin.set_fact" in t)
    return (facts["template_unwanted_packages"], facts["template_required_packages"],
            facts["template_disabled_units"])


def verify_package_policy(ip, key_path):
    """Linux clones: unwanted packages gone, required ones kept, units disabled,
    nothing on rpcbind's port, and no firewalld zone allowing cockpit (9090)."""
    fails = []
    rc, out = ssh(ip, key_path, CIUSER, "[ -e /etc/redhat-release ] && echo FAMILY=el || echo FAMILY=debian")
    family = "el" if "FAMILY=el" in out else "debian"
    unwanted, required, units = package_policy(family)
    q = " ".join(f"'{p}'" for p in unwanted + required)
    if family == "el":
        listing = f"rpm -qa --qf 'PKG %{{NAME}}\\n' {q}"
    else:
        listing = (f"dpkg-query -W -f='${{Package}} ${{db:Status-Status}}\\n' {q} 2>/dev/null "
                   "| awk '$2==\"installed\"{print \"PKG \" $1}'")
    probe = (
        f"{listing}; "
        + "".join(f"echo \"UNIT {u} $(systemctl is-enabled {u} 2>/dev/null || true)\"; " for u in units)
        + "sudo -n ss -Htuln | awk '{print \"LISTEN \" $5}'; "
        "if command -v firewall-cmd >/dev/null 2>&1; then "
        "for z in $(sudo -n firewall-cmd --permanent --get-zones); do "
        "sudo -n firewall-cmd --permanent --zone=$z --query-service=cockpit >/dev/null 2>&1 "
        "&& echo \"ZONE $z\"; done; fi; echo POLICY_CHECKED"
    )
    rc, out = ssh(ip, key_path, CIUSER, probe, timeout=60)
    if "POLICY_CHECKED" not in out:
        return [f"could not check the package policy: {out[:120]}"]
    import fnmatch
    have = {line[4:] for line in out.splitlines() if line.startswith("PKG ")}
    present = sorted(p for p in have if any(fnmatch.fnmatch(p, u) for u in unwanted))
    missing = sorted(r for r in required if r not in have)
    enabled = sorted(line.split()[1] for line in out.splitlines()
                     if line.startswith("UNIT ") and line.split()[-1] == "enabled")
    rpcbind = sorted({line[7:] for line in out.splitlines()
                      if line.startswith("LISTEN ") and line.rsplit(":", 1)[-1] == "111"})
    zones = [line[5:] for line in out.splitlines() if line.startswith("ZONE ")]
    if present:
        fails.append(f"packages the templates must not ship are installed: {', '.join(present)}")
    if missing:
        fails.append(f"required packages are missing: {', '.join(missing)}")
    if enabled:
        fails.append(f"units that must be disabled are enabled: {', '.join(enabled)}")
    if rpcbind:
        fails.append(f"something listens on rpcbind's port: {', '.join(rpcbind)}")
    if zones:
        fails.append(f"firewalld still allows the cockpit service (9090) in: {', '.join(zones)}")
    if not fails:
        log(f"    package policy OK: {len(unwanted)} unwanted absent, {len(required)} required present, "
            "rpcbind and cockpit closed")
    return fails


def verify_scap_baseline(ip, key_path):
    """EL9/10 clones: the SCAP baseline is in force, not just recorded.

    The template build writes /etc/homelab-scap-template.json after a clean scan
    (builds/linux/ansible/tasks/scap_baseline.yml). A file proves nothing about
    the system, so the effects are read from the clone itself: kernel settings,
    the /dev/shm mount, PAM lockout, the loopback firewall rules. EL8 and Ubuntu
    have no SCAP content yet; that is logged, not skipped quietly.
    """
    fails = []
    probe = (
        ". /etc/os-release; echo \"OS=$ID ${VERSION_ID%%.*}\"; "
        "echo \"STAMP=$(cat /etc/homelab-scap-template.json 2>/dev/null | tr -d '\\n ')\"; "
        "echo \"SYSCTL=$(sysctl -n net.ipv4.conf.all.accept_redirects net.ipv4.tcp_syncookies kernel.randomize_va_space "
        "kernel.yama.ptrace_scope | tr '\\n' ' ')\"; "
        "echo \"SHM=$(findmnt -no OPTIONS /dev/shm)\"; "
        "echo \"FAILLOCK=$(grep -c pam_faillock.so /etc/pam.d/system-auth /etc/pam.d/password-auth | tr '\\n' ' ')\"; "
        "echo \"SCANNER=$(rpm -q openscap-scanner scap-security-guide 2>&1 | grep -vc 'is not installed')\"; "
        "if systemctl is-active firewalld >/dev/null 2>&1; then "
        "echo \"LO=$(sudo -n firewall-cmd --zone=trusted --query-interface=lo)\"; fi; echo SCAP_CHECKED"
    )
    rc, out = ssh(ip, key_path, CIUSER, probe, timeout=60)
    if "SCAP_CHECKED" not in out:
        return [f"could not check the SCAP baseline: {out[:120]}"]
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line and line.split("=", 1)[0].isupper())
    os_id, _, major = kv.get("OS", "").partition(" ")
    if os_id not in ("rocky", "rhel") or major not in ("9", "10"):
        log(f"    SCAP baseline: NOT COVERED on {kv.get('OS', '?')} (no SSG tailoring yet); nothing checked")
        return fails
    import json
    try:
        stamp = json.loads(kv.get("STAMP", ""))
    except ValueError:
        return ["no SCAP result in the template (/etc/homelab-scap-template.json): the build did not scan it"]
    try:  # the build writes them through Jinja, which makes them strings
        stamp["pass"], stamp["fail"] = int(stamp.get("pass", 0)), int(stamp.get("fail", -1))
    except (TypeError, ValueError):
        return [f"the template's SCAP result has no pass/fail counts: {stamp}"]
    if stamp.get("profile") != "homelab_template":
        fails.append(f"the template was scanned with {stamp.get('profile')}, not homelab_template")
    if stamp.get("pass", 0) <= 0:
        fails.append("the template's SCAP scan evaluated no passing rules")
    if stamp.get("fail", -1) != len(stamp.get("open_decisions", [])):
        fails.append(f"the template's scan failed {stamp.get('fail')} rules, {len(stamp.get('open_decisions', []))} of them recorded")
    sysctl = kv.get("SYSCTL", "").split()
    if sysctl != ["0", "1", "2", "1"]:
        fails.append(f"kernel settings are not the baseline (accept_redirects, syncookies, ASLR, ptrace_scope): {sysctl}")
    shm = kv.get("SHM", "").split(",")
    if not {"nodev", "nosuid", "noexec"} <= set(shm):
        fails.append(f"/dev/shm is not nodev,nosuid,noexec: {kv.get('SHM')}")
    if "0" in [x.rsplit(":", 1)[-1] for x in kv.get("FAILLOCK", "").split()]:
        fails.append(f"pam_faillock is missing from the PAM stack: {kv.get('FAILLOCK')}")
    if "LO" in kv and kv["LO"] != "yes":
        fails.append("firewalld does not have lo in the trusted zone")
    if kv.get("SCANNER", "0") != "0":
        fails.append("the SCAP scanner is still installed in the template")
    pin = str(stamp.get("roles_pin", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", pin):
        log(f"    WARNING: the template was hardened by roles that were not the pinned commit ({pin or 'unrecorded'}): "
            "a local development build, not one to promote")
    if not fails:
        log(f"    SCAP baseline OK: {stamp.get('pass')} pass, {stamp.get('fail')} fail "
            f"(open decisions: {', '.join(stamp.get('open_decisions', [])) or 'none'}); roles {str(stamp.get('roles_pin'))[:12]}")
    return fails


# Hybrid KEX the clone must negotiate: ML-KEM where its OpenSSH has it (EL9/10
# via crypto_baseline.yml, Ubuntu >= 25.04), else sntrup761 (Ubuntu 24.04's
# OpenSSH 9.6). EL8 has neither and is a registered exception.
PQ_KEX = "mlkem768x25519-sha256"
FALLBACK_HYBRID_KEX = "sntrup761x25519-sha512"


def verify_crypto_baseline(ip, key_path):
    """Linux clones: hybrid PQ key exchange, one ECDSA P-384 host key, and no
    algorithm the crypto standard disallows (ADR-0004, NSA PP-26-4956).

    The KEX is read from the clone's own running sshd over loopback, not from
    this runner: the runner's OpenSSH (Ubuntu 24.04: 9.6) has no ML-KEM and
    would negotiate a classical or sntrup hybrid whatever the clone offers.
    Authentication is expected to fail; the key exchange is logged first.
    """
    fails = []
    probe = (
        ". /etc/os-release; echo \"OS=$ID ${VERSION_ID%%.*}\"; "
        "echo \"POLICY=$(update-crypto-policies --show 2>/dev/null)\"; "
        "ls /etc/ssh/ssh_host_rsa_key >/dev/null 2>&1 && echo RSA_HOSTKEY_PRESENT; "
        # Every host key on disk (type and size), and what the running sshd
        # actually offers a client: the scan is the proof, the files are the cause.
        "for f in /etc/ssh/ssh_host_*_key.pub; do echo \"HOSTKEY_FILE $(ssh-keygen -l -f $f)\"; done; "
        "ssh-keyscan -T 5 -t ecdsa,ed25519,rsa 127.0.0.1 2>/dev/null "
        "| awk '$1 !~ /^#/ {print \"HOSTKEY_OFFER\", $2}'; "
        "echo \"HOSTKEY_UNIT=$(systemctl is-active homelab-ssh-hostkeys.service)\"; "
        "test -f /var/lib/homelab-ssh-hostkeys.done && echo HOSTKEY_DONE; "
        "sudo -n sshd -T 2>/dev/null | grep -E '^(kexalgorithms|ciphers|macs) '; "
        "ssh -Q kex | grep -qx mlkem768x25519-sha256 && echo HAS_MLKEM; "
        "ssh -Q kex | grep -qx sntrup761x25519-sha512 && echo HAS_SNTRUP; "
        "ssh -v -o BatchMode=yes -o StrictHostKeyChecking=no "
        "-o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 nobody@127.0.0.1 true 2>&1 "
        "| grep -m1 'kex: algorithm:'"
    )
    rc, out = ssh(ip, key_path, CIUSER, probe)
    os_line = next((line for line in out.splitlines() if line.startswith("OS=")), "OS=")
    os_id, _, major = os_line[3:].partition(" ")
    if os_id not in ("rhel", "rocky", "ubuntu"):
        return fails
    kex = next((line.split("kex: algorithm:")[1].strip()
                for line in out.splitlines() if "kex: algorithm:" in line), "")
    policy = next((line[7:] for line in out.splitlines() if line.startswith("POLICY=")), "")
    if "RSA_HOSTKEY_PRESENT" in out:
        fails.append("clone generated an RSA host key (template must not: ADR-0004)")
    lines = out.splitlines()
    files = [line.split(None, 1)[1] for line in lines if line.startswith("HOSTKEY_FILE ")]
    offers = sorted({line.split()[1] for line in lines if line.startswith("HOSTKEY_OFFER ")})
    # "384 SHA256:... root@host (ECDSA)": one file, 384 bits, ECDSA.
    if len(files) != 1 or not (files[0].startswith("384 ") and files[0].rstrip().endswith("(ECDSA)")):
        fails.append(f"host keys on disk are {files or 'none'}, expected only one ECDSA 384-bit key "
                     "(NSA PP-26-4956: no RSA, P-256 or Ed25519 host keys)")
    if offers != ["ecdsa-sha2-nistp384"]:
        fails.append(f"sshd offers host key types {offers or 'none'}, expected only ecdsa-sha2-nistp384")
    if "HOSTKEY_UNIT=active" not in out or "HOSTKEY_DONE" not in out:
        fails.append("homelab-ssh-hostkeys.service did not run on first boot "
                     f"({next((x for x in lines if x.startswith('HOSTKEY_UNIT=')), 'HOSTKEY_UNIT=?')})")
    # What the live daemon negotiates for algorithm lists: nothing disallowed.
    # Ubuntu builds the MAC list from our own set, so SHA-1 MACs fail there; on EL
    # the system policy still offers hmac-sha1, which is logged, not failed.
    def listed(name):
        return next((line.split(None, 1)[1].split(",") for line in lines
                     if line.startswith(name + " ")), [])
    kexes, ciphers, macs = listed("kexalgorithms"), listed("ciphers"), listed("macs")
    if not (kexes and ciphers and macs):
        fails.append("could not read the clone's sshd algorithm lists (sudo -n sshd -T)")
    bad = ([f"kex {k}" for k in kexes if k.endswith("sha1") or k.startswith("diffie-hellman-group1-")]
           + [f"cipher {c}" for c in ciphers
              if any(w in c for w in ("cbc", "3des", "arcfour", "blowfish", "cast128"))]
           + [f"mac {m}" for m in macs if any(w in m for w in ("md5", "umac-64", "ripemd"))])
    sha1_macs = [m for m in macs if "sha1" in m]
    if sha1_macs and os_id == "ubuntu":
        bad += [f"mac {m}" for m in sha1_macs]
    if bad:
        fails.append("sshd on the clone offers algorithms the crypto standard disallows: " + ", ".join(bad))
    if sha1_macs and os_id != "ubuntu":
        log(f"    crypto standard deviation (not failed): sshd still offers {', '.join(sha1_macs)}")
    expected = (PQ_KEX if "HAS_MLKEM" in out
                else FALLBACK_HYBRID_KEX if "HAS_SNTRUP" in out else "")
    if expected and kex != expected:
        fails.append(f"sshd negotiates '{kex or 'nothing'}', expected {expected} "
                     f"({os_id} {major}, crypto-policy {policy or 'n/a'})")
    if not fails:
        log(f"    crypto OK: policy {policy}, kex {kex}, host key {files[0] if files else '?'}")
    return fails


def verify_windows(prox, node, vm_id, clone_name):
    fails = []

    # Hostname is applied on the second boot, so reboot once first.
    log("    rebooting to apply hostname...")
    prox.nodes(node).qemu(vm_id).status.reboot.post()
    time.sleep(20)
    if not wait_agent(prox, node, vm_id):
        return ["guest agent did not return after reboot"]

    # Credential check: ValidateCredentials confirms the cloud-init password
    # actually authenticates (not just that the account exists).
    ps = (
        "Add-Type -AssemblyName System.DirectoryServices.AccountManagement;"
        "$c=New-Object System.DirectoryServices.AccountManagement.PrincipalContext("
        "[System.DirectoryServices.AccountManagement.ContextType]::Machine);"
        f"if($c.ValidateCredentials('Admin','{CIPASS}')){{'CRED_VALID'}}else{{'CRED_REJECTED'}}"
    )
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    rc, out = agent_exec(prox, node, vm_id,
                         ["powershell.exe", "-NoProfile", "-EncodedCommand", enc])
    if "CRED_VALID" not in out:
        fails.append(f"cloud-init credential did not validate: {out[:120]}")
    else:
        log("    credential VALID")

    rc, out = agent_exec(prox, node, vm_id, ["cmd.exe", "/c", "hostname"])
    got_host = out.strip().splitlines()[-1].strip() if out.strip() else ""
    # Windows caps NetBIOS names at 15 chars; compare on that prefix.
    if got_host.lower() != clone_name[:15].lower():
        fails.append(f"hostname is '{got_host}', expected '{clone_name[:15]}' "
                     "(cloud-init did not set it)")
    else:
        log(f"    hostname OK ({got_host})")

    rc, out = agent_exec(prox, node, vm_id,
                         ["cmd.exe", "/c", "certutil -store Root | findstr /i HomeLab"])
    if "HomeLab" not in out:
        fails.append("homelab CA not found in the Root store")
    else:
        log("    CA present")

    return fails


# --------------------------------------------------------------------------- #

def verify_template(prox, node_default, tmpl, storage):
    node = find_node(prox, tmpl, node_default)
    cfg = prox.nodes(node).qemu(tmpl).config.get()
    name = cfg.get("name", f"vmid-{tmpl}")
    is_windows = str(cfg.get("ostype", "")).startswith("win")
    clone_id = CLONE_BASE + (tmpl % 100)
    clone_name = (f"citest-{tmpl}")[:15] if is_windows else f"citest-{tmpl}"

    log(f"\n=== {tmpl} {name} ({'windows' if is_windows else 'linux'}) -> clone {clone_id} ===")

    keydir = tempfile.mkdtemp()
    key_path = os.path.join(keydir, "k")
    subprocess.run(["ssh-keygen", "-t", "ecdsa", "-b", "384", "-f", key_path, "-N", "", "-q"], check=True)
    pub = Path(key_path + ".pub").read_text().strip()

    created = False
    try:
        # Remove a stale clone from a previous aborted run.
        try:
            prox.nodes(node).qemu(clone_id).config.get()
            log(f"  removing stale clone {clone_id}")
            try:
                prox.nodes(node).qemu(clone_id).status.stop.post()
                time.sleep(5)
            except Exception:
                pass
            wait_task(prox, node, prox.nodes(node).qemu(clone_id).delete(purge=1))
        except Exception:
            pass

        log(f"  cloning {tmpl} -> {clone_id}")
        wait_task(prox, node, prox.nodes(node).qemu(tmpl).clone.post(newid=clone_id, name=clone_name))
        created = True

        # cloud-init payload. sshkeys must be URL-encoded for the API.
        prox.nodes(node).qemu(clone_id).config.post(
            ciuser=CIUSER, cipassword=CIPASS,
            sshkeys=urllib.parse.quote(pub, safe=""),
            ipconfig0="ip=dhcp",
        )
        log("  starting clone")
        prox.nodes(node).qemu(clone_id).status.start.post()

        if not wait_agent(prox, node, clone_id, timeout=900):
            return [f"{tmpl} {name}: guest agent never came up"]

        # Give cloud-init/Cloudbase-Init a moment past agent-up to finish its run.
        time.sleep(60)

        if is_windows:
            fails = verify_windows(prox, node, clone_id, clone_name)
            log("  nuclei scan not run: no Windows scan pass is defined (Linux clones only)")
        else:
            ip = agent_ipv4(prox, node, clone_id)
            if not ip:
                return [f"{tmpl} {name}: no IPv4 from guest agent"]
            log(f"  clone IP {ip}")
            fails = verify_linux(prox, node, clone_id, clone_name, ip, key_path)
            # Nuclei needs the SSH login to list the clone's listeners and read
            # its sshd log; without it there is nothing to scan from.
            if not any(f.startswith("SSH login") for f in fails):
                fails += nuclei_scan.scan_clone(
                    ip, lambda cmd: ssh(ip, key_path, CIUSER, cmd, timeout=60), clone_name)
            else:
                log("  nuclei scan not run: no SSH login to the clone")

        return [f"{tmpl} {name}: {f}" for f in fails]

    finally:
        if created:
            log(f"  destroying clone {clone_id}")
            try:
                prox.nodes(node).qemu(clone_id).status.stop.post()
                time.sleep(5)
            except Exception:
                pass
            try:
                prox.nodes(node).qemu(clone_id).delete(purge=1)
            except Exception as e:
                log(f"  WARNING: could not destroy {clone_id}: {e}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("templates", nargs="+", type=int, help="template VMIDs to verify")
    ap.add_argument("--node", default=os.environ.get("PROXMOX_NODE"))
    args = ap.parse_args()

    prox = client(
        require(os.environ.get("PROXMOX_URL"), "PROXMOX_URL"),
        os.environ.get("PROXMOX_USERNAME"),
        os.environ.get("PROXMOX_PASSWORD"),
        os.environ.get("PROXMOX_TOKEN_ID"),
        os.environ.get("PROXMOX_TOKEN_SECRET"),
    )
    storage = os.environ.get("PROXMOX_STORAGE", "local-lvm")

    all_fails = []
    for tmpl in args.templates:
        try:
            all_fails += verify_template(prox, args.node, tmpl, storage)
        except Exception as e:
            all_fails.append(f"{tmpl}: harness error: {e}")

    print("\n" + "=" * 60)
    if all_fails:
        print(f"FAILED ({len(all_fails)} issue(s)):")
        for f in all_fails:
            print(f"  - {f}")
        return 1
    print(f"OK: all {len(args.templates)} template(s) passed clone verification")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
