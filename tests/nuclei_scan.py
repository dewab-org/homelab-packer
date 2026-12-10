#!/usr/bin/env python3
"""Nuclei scan of a booted clone: the network surface of the rendered template.

clone-verify.py calls scan_clone() for every Linux clone, after its own checks
and before the clone is destroyed. It answers "what does a fresh VM from this
template expose, and does any of it carry a known vulnerability?", which the
SCAP/CIS checks inside the build do not: those read configuration, this talks
to the listening services the way an attacker on the LAN would.

How a scan runs:
  1. the clone's own listening TCP sockets are read over SSH (ss), and each
     non-loopback port is probed from the scanner: listening-but-firewalled
     ports are logged and not scanned, reachable ones are classified by what
     they answer (SSH banner, TLS handshake, HTTP, other);
  2. each reachable port gets ONLY its own protocol's templates. Sending the
     whole network set at sshd is not just slow, it gets the scanner banned:
     OpenSSH >= 9.8 PerSourcePenalties refuses a source that keeps connecting
     without authenticating, after which the SSH templates silently match
     nothing (found 2026-12-09: identical runs gave 3 matches, 0, or a hang);
  3. every pass includes a homelab canary template (tests/nuclei/) and fails if
     the canary did not match, and after the scan the clone's sshd journal is
     read for penalty / MaxStartups lines. Either means the target stopped
     answering part-way and "no findings" would be a false green.

Findings at FAIL_SEVERITY or above fail the clone unless listed, with a reason
and a review date, in tests/nuclei/accepted-findings.yml. Lower severities are
printed, not failed.

Fails loudly when nuclei is missing, the template download is empty, a run
times out or exits non-zero. CLONE_VERIFY_NUCLEI=skip turns the scan off, and
says so in the output; nothing else does.

Environment:
  NUCLEI_BIN              nuclei binary (default: nuclei on PATH)
  NUCLEI_TEMPLATES_DIR    template checkout, refreshed once per process
                          (default: ~/.cache/homelab-packer/nuclei-templates)
  NUCLEI_OUT_DIR          if set, raw JSONL results are kept here (CI artifact)
  NUCLEI_FAIL_SEVERITY    lowest failing severity (default: medium)
  CLONE_VERIFY_NUCLEI     "skip" to turn the scan off (printed, never silent)

Standalone, against any host you can SSH to with a key:
  tests/nuclei_scan.py <ip> --user citest --key ~/.ssh/id_ed25519
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
CANARY = {
    "ssh": HERE / "nuclei" / "canary-ssh.yaml",
    "tls": HERE / "nuclei" / "canary-tls.yaml",
    "http": HERE / "nuclei" / "canary-http.yaml",
    "tcp": HERE / "nuclei" / "canary-tcp.yaml",
}
ACCEPTED = HERE / "nuclei" / "accepted-findings.yml"

SEVERITIES = ["info", "low", "medium", "high", "critical"]
# Same exclusions as the estate's vuln-scan CronJobs, plus bruteforce: login
# guessing earns authfail penalties from sshd and proves nothing the clone
# checks (no build account, root login off) do not already prove.
EXCLUDE_TAGS = "dos,fuzz,intrusive,bruteforce"
MIN_TEMPLATES = 1000

# Per-pass settings. The SSH pass is special (run_ssh_pass): sshd defends
# itself against exactly what a scanner does, in two ways, measured against a
# CIS-hardened RHEL 9 clone on 2026-12-09:
#   * MaxStartups (CIS: 10:30:60): nuclei's rate limit and -c/-jsc/-pc do not
#     bound the network/JavaScript templates; 31 SSH templates opened ~34
#     connections in under 3s and sshd dropped the overflow. So the SSH
#     templates run one per nuclei process, in sequence.
#   * PerSourcePenalties (OpenSSH >= 9.8): every unauthenticated connection
#     adds to the source's penalty and even one a second crossed the 15s
#     threshold. So the scanner's own address is exempted (exempt_scanner).
PASSES = {
    "ssh": dict(args=["-tags", "ssh,openssh", "-type", "javascript,tcp"],
                rate=5, concurrency=1, timeout=60),        # timeout per template
    "tls": dict(args=["-type", "ssl"], rate=10, concurrency=4, timeout=600),
    "http": dict(args=["-type", "http"], rate=50, concurrency=10, timeout=2400),
    "tcp": dict(args=["-type", "tcp,javascript"], rate=10, concurrency=4, timeout=1200),
}

_templates_ready: Path | None = None


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# nuclei + templates
# --------------------------------------------------------------------------- #

def nuclei_bin() -> str:
    path = os.environ.get("NUCLEI_BIN") or shutil.which("nuclei")
    if not path or not os.access(path, os.X_OK):
        raise ScanError("nuclei not found (set NUCLEI_BIN or put nuclei on PATH; "
                        "CI installs a pinned release in _build-test-template.yml)")
    return path


def templates_dir() -> Path:
    """Download/refresh the public templates once per process and prove it worked.

    Do NOT add -disable-update-check here: with it, -update-templates exits 0
    and downloads nothing (nuclei v3.11.1, 2026-12-09).
    """
    global _templates_ready
    if _templates_ready:
        return _templates_ready
    tdir = Path(os.environ.get("NUCLEI_TEMPLATES_DIR")
                or Path.home() / ".cache" / "homelab-packer" / "nuclei-templates")
    tdir.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([nuclei_bin(), "-update-templates", "-update-template-dir", str(tdir),
                        "-no-color"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise ScanError(f"template update failed (rc={r.returncode}): {r.stderr.strip()[-300:]}")
    count = sum(1 for _ in tdir.rglob("*.yaml"))
    if count < MIN_TEMPLATES:
        raise ScanError(f"only {count} templates in {tdir} after update; refusing to call a scan clean")
    tv = subprocess.run([nuclei_bin(), "-tv"], stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=60)
    version = re.search(r"nuclei-templates version: (v\d+\.\d+\.\d+)", tv.stderr + tv.stdout)
    nv = subprocess.run([nuclei_bin(), "-version"], stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=60).stderr
    nver = re.search(r"v\d+\.\d+\.\d+", nv)
    log(f"  nuclei {nver.group(0) if nver else '?'}, templates "
        f"{version.group(1) if version else '?'} ({count} files)")
    _templates_ready = tdir
    return tdir


class ScanError(Exception):
    """The scan could not run properly; never reported as a clean result."""


# --------------------------------------------------------------------------- #
# port discovery
# --------------------------------------------------------------------------- #

def listening_ports(ssh_fn) -> list[int]:
    """Non-loopback TCP listeners, as the clone itself reports them."""
    rc, out = ssh_fn("ss -Htln")
    if rc != 0:
        raise ScanError(f"could not list listening sockets on the clone (rc={rc}): {out[:200]}")
    ports = set()
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        local = fields[3]                       # 0.0.0.0:22, [::]:22, 127.0.0.1:323, *:22
        addr, _, port = local.rpartition(":")
        addr = addr.strip("[]").split("%")[0]
        if addr.startswith("127.") or addr == "::1" or not port.isdigit():
            continue
        ports.add(int(port))
    if not ports:
        raise ScanError(f"no non-loopback TCP listeners reported (ss said: {out[:200]!r}); "
                        "sshd at least must be listening")
    return sorted(ports)


def classify(ip: str, port: int) -> str | None:
    """None if the port is not reachable from here, else ssh / tls / http / tcp.

    Opens at most three connections, so it stays well clear of sshd penalties.
    """
    try:
        with socket.create_connection((ip, port), timeout=3) as s:
            s.settimeout(3)
            try:
                banner = s.recv(64)
            except socket.timeout:
                banner = b""
    except OSError:
        return None
    if banner.startswith(b"SSH-"):
        return "ssh"
    if banner:
        return "tcp"                            # speaks first, and not SSH
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((ip, port), timeout=3) as raw, \
                ctx.wrap_socket(raw) as t:
            t.settimeout(3)
            t.sendall(b"HEAD / HTTP/1.0\r\n\r\n")
            return "https" if t.recv(5) == b"HTTP/" else "tls"
    except (ssl.SSLError, OSError):
        pass
    try:
        with socket.create_connection((ip, port), timeout=3) as s:
            s.settimeout(3)
            s.sendall(b"HEAD / HTTP/1.0\r\n\r\n")
            return "http" if s.recv(5) == b"HTTP/" else "tcp"
    except OSError:
        return "tcp"


# --------------------------------------------------------------------------- #
# passes
# --------------------------------------------------------------------------- #

# Every nuclei call gets stdin=DEVNULL: with stdin open and not a terminal,
# nuclei waits on it for targets and never returns.
COMMON_FLAGS = [
    "-exclude-tags", EXCLUDE_TAGS, "-timeout", "10", "-retries", "1",
    # -no-mhe: one failed template must not make nuclei skip the host for the
    # rest of the run; the canary proves the host was reached.
    # -no-interactsh: no out-of-band callbacks to a public server.
    "-no-mhe", "-no-interactsh", "-disable-update-check", "-no-color", "-silent",
]


def nuclei_run(args: list[str], out: Path, timeout: int, what: str) -> list[dict]:
    """One nuclei process; results appended to `out`. Raises ScanError on timeout or rc != 0."""
    part = out.with_suffix(".part")
    part.unlink(missing_ok=True)
    try:
        # stdout discarded: nuclei prints every result there as well as to -output.
        r = subprocess.run([nuclei_bin(), *args, *COMMON_FLAGS, "-jsonl", "-output", str(part)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ScanError(f"{what} did not finish in {timeout}s "
                        "(a target that stops answering mid-handshake hangs nuclei)")
    if r.returncode != 0:
        raise ScanError(f"{what}: nuclei exited {r.returncode}: {r.stderr.strip()[-300:]}")
    text = part.read_text() if part.exists() else ""
    part.unlink(missing_ok=True)
    with out.open("a") as f:
        f.write(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def require_canary(results: list[dict], canary_id: str, targets: list[str], when: str) -> None:
    for t in targets:
        hostport = re.sub(r"^https?://", "", t).rstrip("/")
        if not any(x.get("template-id") == canary_id and hostport in str(x.get("matched-at", ""))
                   for x in results):
            raise ScanError(f"canary {canary_id} did not match {t} {when}; the scan did not "
                            "reach it, so its result means nothing")


def run_pass(kind: str, targets: list[str], tdir: Path, out_dir: Path, label: str) -> list[dict]:
    """One protocol's templates plus its canary against `targets`.

    Raises ScanError unless every nuclei run finished in time, exited 0 and
    the canary matched on every target.
    """
    p = PASSES[kind]
    canary = CANARY["http" if kind == "http" else kind]
    canary_id = yaml.safe_load(canary.read_text())["id"]
    out = out_dir / f"{label}-{kind}.jsonl"
    out.unlink(missing_ok=True)
    listf = out_dir / f"{label}-{kind}.targets"
    listf.write_text("\n".join(targets) + "\n")
    pace = ["-rate-limit", str(p["rate"]), "-concurrency", str(p["concurrency"]),
            "-bulk-size", str(p["concurrency"])]
    started = time.time()
    if kind == "ssh":
        results = run_ssh_pass(p, listf, tdir, canary, canary_id, targets, out, pace)
    else:
        results = nuclei_run(["-list", str(listf), "-templates", str(tdir), "-templates", str(canary),
                              *p["args"], *pace], out, p["timeout"], f"{kind} pass")
        require_canary(results, canary_id, targets, f"in the {kind} pass")
    found = [x for x in results if x.get("template-id") != canary_id]
    log(f"    {kind} pass: {len(targets)} target(s), {int(time.time() - started)}s, "
        f"{len(found)} result(s)")
    return found


def run_ssh_pass(p, listf, tdir, canary, canary_id, targets, out, pace) -> list[dict]:
    """SSH templates one per nuclei process, bracketed by the canary.

    One at a time because nothing in nuclei bounds how many connections the
    network/JavaScript templates open at once (see PASSES). The canary runs
    before and after: the "after" proves sshd was still answering at the end,
    and the journal check in scan_clone proves nothing was dropped between.
    """
    r = subprocess.run([nuclei_bin(), "-templates", str(tdir), *p["args"], "-exclude-tags", EXCLUDE_TAGS,
                        "-tl", "-silent", "-no-color", "-disable-update-check"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    files = sorted({line.strip() for line in (r.stdout + r.stderr).splitlines()
                    if line.strip().endswith(".yaml")})
    files = [f if os.path.isabs(f) else str(tdir / f) for f in files]
    if r.returncode != 0 or len(files) < 10:
        raise ScanError(f"ssh pass: only {len(files)} SSH templates selected (rc={r.returncode}); "
                        "expected ~30, refusing to call the pass clean")
    probe = next((f for f in files if Path(f).stem == JS_PROBE_ID), None)
    if not probe:
        raise ScanError(f"upstream template {JS_PROBE_ID} is not in the SSH set; it is the probe "
                        "that proves the JavaScript SSH templates can handshake")
    base = ["-list", str(listf), *pace]
    results = nuclei_run([*base, "-templates", str(canary)], out, p["timeout"], "ssh canary (before)")
    require_canary(results, canary_id, targets, "before the ssh pass")
    for f in files:
        t0 = time.time()
        results += nuclei_run([*base, "-templates", f], out, p["timeout"], f"ssh template {Path(f).name}")
        if time.time() - t0 > 20:
            log(f"      slow: {Path(f).name} took {int(time.time() - t0)}s")
    after = nuclei_run([*base, "-templates", str(canary)], out, p["timeout"], "ssh canary (after)")
    require_canary(after, canary_id, targets, "after the ssh pass")
    js_count = sum(1 for f in files if "/javascript/" in f)
    for t in targets:
        if any(x.get("template-id") == JS_PROBE_ID and t in str(x.get("matched-at", "")) for x in results):
            continue
        # The JavaScript SSH client could not talk to this sshd, so every
        # JavaScript SSH template "found nothing" without ever connecting.
        # Report it as a result that fails unless accepted, with nuclei's cause.
        r = subprocess.run([nuclei_bin(), "-target", t, "-templates", probe, *COMMON_FLAGS[:-1], "-v"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=p["timeout"])
        cause = re.search(r'cause="([^"]+)"(?: chain="([^"]+)")?', r.stderr + r.stdout)
        why = (cause.group(1) + (f" ({cause.group(2)})" if cause.group(2) else "")) if cause \
            else "no handshake error reported"
        results.append({
            "template-id": "homelab-ssh-javascript-blind", "matched-at": t, "port": t.rpartition(":")[2],
            "info": {"severity": "high", "name": f"nuclei's JavaScript SSH client cannot handshake with "
                                                 f"this sshd, so {js_count} JavaScript SSH templates did "
                                                 f"not run"},
            "extracted-results": [why],
        })
    log(f"    ssh pass: {len(files)} templates, one at a time")
    return results + after


# Upstream, signed, no matchers: returns a result for any sshd the nuclei/ssh
# JavaScript client can complete a key exchange with. Its absence means every
# JavaScript SSH template was blind. (A homelab canary would have to be signed:
# nuclei refuses unsigned JavaScript templates.)
JS_PROBE_ID = "ssh-server-enumeration"

EXEMPT_DROPIN = "/etc/ssh/sshd_config.d/00-nuclei-scan-exempt.conf"
RELOAD_SSHD = "{ sudo -n systemctl reload sshd 2>/dev/null || sudo -n systemctl reload ssh; }"


def exempt_scanner(ssh_fn) -> bool:
    """Exempt the scanner's own address from sshd PerSourcePenalties.

    Without this, sshd bans the scanner part-way through the SSH pass and the
    remaining SSH templates silently match nothing. It changes rate-limiting
    for one source only: nothing the templates judge (versions, algorithms,
    auth methods) is touched. The drop-in sorts first because sshd keeps the
    first value it reads. Returns True if an exemption was applied (revert
    with unexempt_scanner), False where sshd has no PerSourcePenalties
    (OpenSSH < 9.8: EL8, Ubuntu 24.04).
    """
    rc, out = ssh_fn("sudo -n sshd -T 2>/dev/null | grep -i '^persourcepenalties '; "
                     "echo \"CLIENT=${SSH_CLIENT%% *}\"; [ -d /etc/ssh/sshd_config.d ] && echo DROPIN_DIR")
    client = re.search(r"^CLIENT=(\S+)$", out, re.M)
    if not client:
        raise ScanError(f"could not read the scanner's address from SSH_CLIENT: {out[:160]!r}")
    if "persourcepenalties" not in out.lower():
        log("    sshd has no PerSourcePenalties (OpenSSH < 9.8): no exemption needed")
        return False
    if "DROPIN_DIR" not in out:
        raise ScanError("sshd has PerSourcePenalties but no sshd_config.d to exempt the scanner in")
    ip = client.group(1)
    cidr = f"{ip}/128" if ":" in ip else f"{ip}/32"
    rc, out = ssh_fn(f"echo 'PerSourcePenaltyExemptList {cidr}' | sudo -n tee {EXEMPT_DROPIN} >/dev/null "
                     f"&& sudo -n sshd -t && {RELOAD_SSHD} "
                     "&& sudo -n sshd -T | grep -i '^persourcepenaltyexemptlist '")
    if rc != 0 or cidr not in out:
        raise ScanError(f"could not exempt the scanner ({cidr}) from sshd penalties (rc={rc}): {out[:200]}")
    log(f"    sshd PerSourcePenalties: scanner {cidr} exempted for the scan")
    return True


def unexempt_scanner(ssh_fn) -> str | None:
    rc, out = ssh_fn(f"sudo -n rm -f {EXEMPT_DROPIN} && sudo -n sshd -t && {RELOAD_SSHD} "
                     f"&& ! test -e {EXEMPT_DROPIN} && echo REVERTED")
    if rc != 0 or "REVERTED" not in out:
        return f"could not remove {EXEMPT_DROPIN} after the scan (rc={rc}): {out[:160]}"
    return None


def journal_cursor(ssh_fn) -> str:
    """The clone's current journal position, to bound the throttle check.

    A cursor, not a timestamp: `--since @<seconds>` also returns lines written
    earlier in the same second, which is where the pre-exemption port probe's
    penalty line landed on a template with only port 22 open.
    """
    rc, out = ssh_fn("sudo -n journalctl -n 1 --show-cursor -o cat --no-pager")
    m = re.search(r"^-- cursor: (\S+)$", out, re.M)
    if rc != 0 or not m:
        raise ScanError(f"could not read the clone's journal cursor (rc={rc}): {out[:160]!r}")
    return m.group(1)


def sshd_throttled_since(ssh_fn, cursor: str) -> str:
    """sshd penalty/throttle log lines after `cursor`, or "" if none.

    Retries: if sshd is still penalising the runner, the SSH read itself is
    refused until the penalty expires.
    """
    cmd = (f"sudo -n journalctl --after-cursor='{cursor}' --no-pager -o short-precise SYSLOG_IDENTIFIER=sshd "
           "| grep -E 'srclimit_penalise|MaxStartups throttling' | head -5; echo JOURNAL_READ")
    last = ""
    for _ in range(4):
        rc, out = ssh_fn(cmd)
        if rc == 0 and "JOURNAL_READ" in out:
            # Only matching lines count: ssh_fn's output also carries ssh's own
            # warnings ("Permanently added ... to the list of known hosts").
            return "\n".join(line for line in out.splitlines()
                             if re.search(r"srclimit_penalise|MaxStartups throttling", line))
        last = f"rc={rc}: {out[:160]}"
        time.sleep(30)
    raise ScanError(f"could not read the clone's sshd journal after the scan ({last}); "
                    "the scanner may still be penalised")


# --------------------------------------------------------------------------- #
# accepted findings
# --------------------------------------------------------------------------- #

def load_accepted() -> list[dict]:
    if not ACCEPTED.exists():
        return []
    entries = yaml.safe_load(ACCEPTED.read_text()) or []
    for i, e in enumerate(entries):
        missing = [k for k in ("templateId", "reason", "reviewBy") if not e.get(k)]
        if missing:
            raise ScanError(f"{ACCEPTED.name} entry {i}: missing {', '.join(missing)}")
        dt.date.fromisoformat(str(e["reviewBy"]))
    return entries


def accepted_by(finding: dict, os_tag: str, entries: list[dict]) -> tuple[dict | None, bool]:
    """(entry, expired) for the first entry matching this finding, else (None, False)."""
    today = dt.date.today()
    for e in entries:
        if e["templateId"] != finding.get("template-id"):
            continue
        if e.get("os") and not re.search(e["os"], os_tag):
            continue
        if e.get("port") and str(e["port"]) != str(finding.get("port", "")):
            continue
        return e, dt.date.fromisoformat(str(e["reviewBy"])) < today
    return None, False


# --------------------------------------------------------------------------- #

def scan_clone(ip: str, ssh_fn, label: str) -> list[str]:
    """Scan one clone. Returns failure strings ([] = clean). ssh_fn(cmd) -> (rc, out)."""
    if os.environ.get("CLONE_VERIFY_NUCLEI", "").lower() == "skip":
        log("  NUCLEI SCAN SKIPPED (CLONE_VERIFY_NUCLEI=skip) - this clone was not scanned")
        return []
    log("  nuclei scan:")
    fail_from = os.environ.get("NUCLEI_FAIL_SEVERITY", "medium").lower()
    if fail_from not in SEVERITIES:
        return [f"nuclei: NUCLEI_FAIL_SEVERITY={fail_from!r} is not one of {SEVERITIES}"]
    keep = os.environ.get("NUCLEI_OUT_DIR")
    out_dir = Path(keep) if keep else Path(tempfile.mkdtemp(prefix="nuclei-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        tdir = templates_dir()
        accepted = load_accepted()
        # Markers, not line positions: ssh_fn output may include ssh's own
        # warnings ("Permanently added ... to the list of known hosts").
        rc, osr = ssh_fn(". /etc/os-release; echo \"OSTAG=$ID ${VERSION_ID%%.*}\"")
        os_m = re.search(r"^OSTAG=(.+)$", osr, re.M)
        if rc != 0 or not os_m:
            raise ScanError(f"could not read os-release from the clone: {osr[:160]!r}")
        os_tag = os_m.group(1).strip()

        by_kind: dict[str, list[str]] = {}
        for port in listening_ports(ssh_fn):
            kind = classify(ip, port)
            if kind is None:
                log(f"    port {port}/tcp: listening, not reachable from the scanner (firewalled)")
                continue
            log(f"    port {port}/tcp: reachable, {kind}")
            if kind == "https":
                by_kind.setdefault("tls", []).append(f"{ip}:{port}")
                by_kind.setdefault("http", []).append(f"https://{ip}:{port}")
            elif kind == "http":
                by_kind.setdefault("http", []).append(f"http://{ip}:{port}")
            else:
                by_kind.setdefault(kind, []).append(f"{ip}:{port}")
        if "ssh" not in by_kind:
            raise ScanError("no reachable SSH port found, yet clone-verify logged in over SSH")

        results = []
        exempted = exempt_scanner(ssh_fn)
        try:
            # The throttle check covers the scan itself, from here. The port
            # probes above open bare connections before the exemption exists;
            # a sshd at LogLevel VERBOSE (the CIS setting) logs a 1 s penalty
            # for each, which says nothing about whether the scan was throttled.
            start = journal_cursor(ssh_fn)
            for kind in ("ssh", "tls", "tcp", "http"):
                if kind in by_kind:
                    results += run_pass(kind, by_kind[kind], tdir, out_dir, label)
            # The proof the exemption and pacing held: whatever the canary says,
            # a penalty or MaxStartups line means some SSH templates were refused.
            throttled = sshd_throttled_since(ssh_fn, start)
            if throttled:
                raise ScanError("sshd throttled the scanner during the scan, so SSH results are "
                                f"incomplete: {throttled.splitlines()[0]}")
        finally:
            revert_error = unexempt_scanner(ssh_fn) if exempted else None
        if revert_error:
            raise ScanError(revert_error)
    except ScanError as e:
        return [f"nuclei: {e}"]

    fails = []
    floor = SEVERITIES.index(fail_from)
    for x in sorted(results, key=lambda x: -SEVERITIES.index(x["info"].get("severity", "info"))):
        sev = x["info"].get("severity", "info")
        where = x.get("matched-at", "")
        extracted = x.get("extracted-results")
        detail = f" {extracted}" if extracted else ""
        line = f"[{sev}] {x['template-id']} @ {where} - {x['info'].get('name', '')}{detail}"
        if SEVERITIES.index(sev) < floor:
            log(f"      {line}")
            continue
        entry, expired = accepted_by(x, os_tag, accepted)
        if entry and not expired:
            log(f"      ACCEPTED {line} (review by {entry['reviewBy']}: {entry['reason'].strip()})")
            continue
        if entry and expired:
            fails.append(f"nuclei: {line} (acceptance expired {entry['reviewBy']})")
        else:
            fails.append(f"nuclei: {line}")
        log(f"      FAIL {line}")
    if not fails:
        log(f"    nuclei OK: nothing at {fail_from} or above that is not accepted ({os_tag})")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ip")
    ap.add_argument("--user", required=True)
    ap.add_argument("--key", required=True)
    args = ap.parse_args()

    def ssh_fn(cmd):
        r = subprocess.run(["ssh", "-i", args.key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                            "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR",
                            f"{args.user}@{args.ip}", cmd],
                           capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()

    fails = scan_clone(args.ip, ssh_fn, args.ip.replace(".", "-"))
    for f in fails:
        print(f"  - {f}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
