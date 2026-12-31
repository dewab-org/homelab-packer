"""Fetch the shared Ansible roles from homelab.awx-automations at a pinned commit.

Used by build.py before any build. The roles land in .ansible/roles (the
roles_path in ansible.cfg). Every failure is fatal and says why: a template
built without its SCAP baseline would look fine and be wrong.

Environment:
  AWX_AUTOMATIONS_DEPLOY_KEY_FILE  private key file for a read-only deploy key
                                   (CI). Unset: use the ambient SSH setup.
  AWX_AUTOMATIONS_DIR              a local checkout to copy from instead of the
                                   pin (development only; says so loudly).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

PIN_FILE = "awx-automations-roles.yml"
STAMP = ".awx-automations-pin"
# GitHub's published SSH host key (https://api.github.com/meta, ssh_keys).
GITHUB_HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
# What each role must have once copied; a half-copied role must not pass.
REQUIRED = {
    "scap_remediate": ["tasks/main.yml", "defaults/main.yml"],
    "scap_baseline": ["tasks/main.yml", "vars/main.yml", "files/tailoring"],
    "ssh_user_ca": ["tasks/main.yml", "defaults/main.yml", "templates/sshd-user-ca.conf.j2"],
}


def _fail(msg: str) -> bool:
    print(f"ERROR: scap_roles: {msg}", file=sys.stderr)
    return False


def _git(cmd: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *cmd], cwd=cwd, env=env, capture_output=True, text=True)


def _verify(dest: Path, roles: list[str]) -> str | None:
    for role in roles:
        for rel in REQUIRED.get(role, ["tasks/main.yml"]):
            p = dest / role / rel
            if not p.exists():
                return f"{role} has no {rel} after the copy ({p})"
        if role == "scap_baseline" and not list((dest / role / "files/tailoring").glob("*.xml")):
            return "scap_baseline has no tailoring files"
    return None


def _install(src_roles: Path, dest: Path, roles: list[str]) -> str | None:
    dest.mkdir(parents=True, exist_ok=True)
    for role in roles:
        if not (src_roles / role).is_dir():
            return f"{role} is not in {src_roles}"
        shutil.rmtree(dest / role, ignore_errors=True)
        shutil.copytree(src_roles / role, dest / role, ignore=shutil.ignore_patterns(".git"))
    return _verify(dest, roles)


def ensure_scap_roles(root: Path) -> bool:
    pin_path = root / PIN_FILE
    try:
        pin = yaml.safe_load(pin_path.read_text())
        repo, ref, roles = pin["repo"], str(pin["ref"]), list(pin["roles"])
    except Exception as e:  # noqa: BLE001 - any parse problem is fatal here
        return _fail(f"cannot read {pin_path}: {e}")
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        return _fail(f"{PIN_FILE} ref must be a full 40-character commit, got {ref!r}")

    dest = root / ".ansible" / "roles"
    stamp = dest / STAMP

    local = os.environ.get("AWX_AUTOMATIONS_DIR")
    if local:
        print(f"WARNING: scap_roles: using the local checkout {local}, NOT the pinned commit {ref[:12]}. "
              "Development only; a CI build never sets AWX_AUTOMATIONS_DIR.", flush=True)
        err = _install(Path(local) / "roles", dest, roles)
        if err:
            return _fail(err)
        stamp.write_text(f"local:{local}\n")
        return True

    if stamp.exists() and stamp.read_text().strip() == ref and _verify(dest, roles) is None:
        print(f"scap_roles: roles already at {ref[:12]}", flush=True)
        return True

    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    with tempfile.TemporaryDirectory(prefix="awx-roles-") as tmp:
        tmpd = Path(tmp)
        key = os.environ.get("AWX_AUTOMATIONS_DEPLOY_KEY_FILE")
        if key:
            if not Path(key).is_file():
                return _fail(f"AWX_AUTOMATIONS_DEPLOY_KEY_FILE={key} does not exist")
            kh = tmpd / "known_hosts"
            kh.write_text(GITHUB_HOST_KEY)
            env["GIT_SSH_COMMAND"] = (f"ssh -i {key} -o IdentitiesOnly=yes -o BatchMode=yes "
                                      f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={kh}")
        work = tmpd / "src"
        work.mkdir()
        for step in (["init", "-q"], ["remote", "add", "origin", repo],
                     ["fetch", "-q", "--depth", "1", "origin", ref], ["checkout", "-q", "FETCH_HEAD"]):
            r = _git(step, work, env)
            if r.returncode != 0:
                return _fail(f"git {' '.join(step[:2])} failed ({repo} @ {ref[:12]}): {r.stderr.strip()[-400:]}")
        head = _git(["rev-parse", "HEAD"], work, env).stdout.strip()
        if head != ref:
            return _fail(f"fetched {head}, pinned {ref}")
        err = _install(work / "roles", dest, roles)
        if err:
            return _fail(err)
    stamp.write_text(f"{ref}\n")
    print(f"scap_roles: fetched {', '.join(roles)} at {ref[:12]}", flush=True)
    return True
