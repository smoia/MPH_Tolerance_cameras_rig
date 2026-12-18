#!/usr/bin/env python3
"""
rig.py -- control the Raspberry Pi camera rig (up to 18 Pis, or more) from the laptop.

    python rig.py scan                         find Pis on the network: name, IP, listed or not
    python rig.py status                       reachable / recording, USB stick, clock offset
    python rig.py deploy [FILE ...]            copy record.py (or any files) to ~/pi_rig/ on every Pi
    python rig.py sync-clock                   set every Pi's clock to the laptop clock
    python rig.py start --duration 1800 --project DREADDsAcbSh [--bitrate 10000000]
    python rig.py stop                         stop running recordings early
    python rig.py verify [FOLDER ...]          re-check laptop copies against the Pi's checksums
    python rig.py clean [--session S] [--force]  delete recordings from the Pis to free space
                                               (by default only ones verified on the laptop)
    python rig.py collect [--delete | --keep] [--full-check]
                                               copy videos + logs, check they are not corrupted,
                                               then (asked or with --delete) remove the verified
                                               recordings from the Pis

WHICH PIS: every Pi listed in pis.csv, PLUS every other Raspberry Pi found on the network
that accepts the laptop's SSH key. A Pi that is not in pis.csv is named after its IP
(e.g. 192-168-0-23, used as its "rat" ID in file names) and records to the USB stick it
has mounted. Options before the command:
    --no-scan            use only the Pis in pis.csv (no network scan)
    --only A,B,...       act on a subset: hosts, rat IDs, IPs or Pi names
    --subnet 192.168.0.0/24   network(s) to scan (default: the laptop's own /24 networks)
    --default-user pi    login for Pis not in pis.csv (default: pi)
    --config, --data     other Pi list / output folder (default: pis.csv, data/)

LOGS (all under data/):
  events.log                    every laptop action, one tab-separated line each
  <session>/session.json        laptop-side record of a session (timestamps, clock offsets)
  <session>/<folder>/collect.json   copy + integrity checks for one Pi
  <session>/summary.csv         one row per Pi: laptop + Pi timestamps, checks (after collect)
  recordings.csv                all sessions' rows in one table (after collect)

Needs Python 3.8+ and the ssh/scp commands (built into Windows 10/11, macOS and Linux),
with SSH keys set up so the Pis don't ask for a password (see README).
"""
import argparse
import csv
import hashlib
import ipaddress
import json
import posixpath
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
TS_FMT = "%Y-%m-%d_%H-%M-%S"
# accept-new: trust a Pi's key the first time (no prompt), refuse if it later changes
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new"]
PID_FILE = "pi_rig/record.pid"  # relative to the Pi user's home folder
MAX_PARALLEL = 32
SUMMARY_FIELDS = [
    "session", "host", "pi_hostname", "in_pis_csv", "rat", "project", "status",
    "laptop_time_session", "laptop_time_start_sent", "laptop_time_start_ack",
    "pi_clock_offset_s", "pi_clock_offset_uncertainty_s",
    "pi_timestamp_in_filename", "pi_time_recording_started", "pi_time_recording_stopped",
    "recording_started_in_laptop_clock",
    "laptop_time_stop_sent", "duration_requested_s", "duration_actual_s", "stopped_early",
    "frames_recorded", "frames_expected", "video_packets", "fps", "resolution_actual",
    "bitrate", "backend", "video_file",
    "transfer_check", "checksums_from", "video_check_pi", "video_check_laptop", "verified", "deleted_from_pi",
    "error",
]

_log_lock = threading.Lock()
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_RESERVED = ({"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)}
             | {"LPT%d" % i for i in range(1, 10)})


# ---------------------------------------------------------------- small helpers

def now_iso():
    return datetime.now().isoformat(timespec="milliseconds")


def safe_name(text, fallback="unnamed"):
    """Make text safe as a file or folder name on Windows, macOS and Linux:
    only letters, digits, . _ - ; no reserved Windows names; at most 80 characters.
    (Same function as in record.py -- keep the two in sync.)"""
    s = _UNSAFE.sub("-", str(text)).strip(" .-")[:80] or fallback
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return s


def folder_name(pi):
    """Laptop folder for one Pi's files: <rat>_<host>, or just the IP-name for unlisted Pis."""
    host = safe_name(pi["host"])
    return pi["rat"] if pi["rat"] == host else safe_name("{}_{}".format(pi["rat"], pi["host"]))


def event(data_dir, command, host, message):
    """Print a line and append it to data/events.log (time, command, host, message)."""
    line = "\t".join([now_iso(), command, host, message])
    with _log_lock:
        print(line, flush=True)
        with open(data_dir / "events.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")


def parallel(items, fn, workers=MAX_PARALLEL):
    """Run fn(item) on all items at the same time (up to `workers`); results keep the order."""
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as ex:
        return list(ex.map(fn, items))


# ---------------------------------------------------------------- ssh / scp

def target(pi):
    """user@address for ssh: the IP found by the scan if there is one, else the host column."""
    return "{}@{}".format(pi["user"], pi.get("ip") or pi["host"])


def ssh(pi, command, timeout=30):
    """Run a shell command on a Pi. Returns (ok, stdout, stderr)."""
    try:
        r = subprocess.run(["ssh"] + SSH_OPTS + [target(pi), command],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "", "timeout after {} s".format(timeout)
    return r.returncode == 0, r.stdout.strip(), r.stderr.strip()


def scp(args, cwd):
    """Run scp with `args`. Local paths are given relative to `cwd`, which avoids
    Windows drive letters (C:...) being mistaken for host names."""
    r = subprocess.run(["scp", "-B", "-q"] + SSH_OPTS + args, cwd=str(cwd),
                       capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def clock_offset(pi):
    """Pi clock minus laptop clock in seconds, and its uncertainty (half the ssh round trip)."""
    t0 = time.time()
    ok, out, _ = ssh(pi, "date +%s.%N")
    t1 = time.time()
    if not ok:
        return None, None
    try:
        return round(float(out) - (t0 + t1) / 2, 3), round((t1 - t0) / 2, 3)
    except ValueError:
        return None, None


def _usb_shell(pi):
    """Shell snippet that puts the Pi's USB mount point in $U (auto = first stick under /media/)."""
    if pi["usb_path"] == "auto":
        return "U=$(awk '$2 ~ /^\\/media\\// {print $2; exit}' /proc/mounts)"
    return "U=" + shlex.quote(pi["usb_path"])


def remote_status(pi):
    """Return dict(state=RECORDING/IDLE/UNREACHABLE, session=..., usb=..., error=...)."""
    cmd = _usb_shell(pi) + ('; P={pid}; '
           'if [ -f $P ] && kill -0 "$(head -n1 $P)" 2>/dev/null; '
           'then echo "RECORDING $(sed -n 2p $P)"; else echo IDLE; fi; '
           'if [ -n "$U" ] && mountpoint -q "$U"; then '
           'echo "$(basename "$U"): $(df -h --output=avail "$U" | tail -n1 | tr -d " ") free"; '
           'else echo NOT_MOUNTED; fi').format(pid=PID_FILE)
    ok, out, err = ssh(pi, cmd)
    if not ok:
        return {"state": "UNREACHABLE", "session": "", "usb": "", "error": err}
    lines = out.splitlines() + ["", ""]
    first = lines[0].split(" ", 1) + [""]
    return {"state": first[0], "session": first[1], "usb": lines[1], "error": ""}


# ---------------------------------------------------------------- which Pis

def load_pis(config, default_user):
    """Read pis.csv. Only `host` is required; defaults: user=--default-user, rat=host,
    usb_path=auto, rotation=0. Lines starting with # are skipped."""
    if not config.exists():
        return []
    with open(config, newline="", encoding="utf-8") as f:
        lines = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
    pis = []
    for row in csv.DictReader(lines):
        host = (row.get("host") or "").strip()
        if not host:
            continue
        pis.append({
            "host": host,
            "user": (row.get("user") or "").strip() or default_user,
            "rat": safe_name((row.get("rat") or "").strip() or host),
            "usb_path": (row.get("usb_path") or "").strip() or "auto",
            "rotation": (row.get("rotation") or "").strip() or "0",
            "listed": True,
        })
    return pis


def local_ipv4s():
    """The laptop's own IPv4 addresses (all network adapters, best effort)."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # sends nothing; just picks the main adapter
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return {ip for ip in ips if not ip.startswith("127.")}


def scan_network(args):
    """Find SSH devices on the local network(s) and ask each for its name and model.
    Returns a list of dict(ip, hostname, model, access, is_pi)."""
    if args.subnet:
        nets = [ipaddress.ip_network(n.strip(), strict=False) for n in args.subnet.split(",")]
    else:
        nets = sorted({ipaddress.ip_network(ip + "/24", strict=False) for ip in local_ipv4s()
                       if ipaddress.ip_address(ip).is_private})
    own = local_ipv4s()
    ips = [str(h) for net in nets for h in net.hosts() if str(h) not in own]

    def port22_open(ip):
        try:
            with socket.create_connection((ip, 22), timeout=0.7):
                return True
        except OSError:
            return False
    open_ips = [ip for ip, ok in zip(ips, parallel(ips, port22_open, workers=128)) if ok]

    def probe(ip):
        ok, out, err = ssh({"host": ip, "user": args.default_user},
                           "hostname; tr -d '\\000' < /proc/device-tree/model 2>/dev/null; echo",
                           timeout=15)
        lines = out.splitlines() + ["", ""]
        return {"ip": ip, "hostname": lines[0] if ok else "", "model": lines[1] if ok else "",
                "access": ok, "is_pi": ok and "Raspberry Pi" in lines[1]}
    return parallel(open_ips, probe)


def _matches(pi, found):
    """True if the pis.csv entry `pi` is the scanned device `found` (by IP or by name)."""
    host = pi["host"].lower()
    name = host[:-6] if host.endswith(".local") else host
    return host == found["ip"] or (found["hostname"] and name == found["hostname"].lower())


def get_pis(args, quiet=False):
    """Pis to act on: pis.csv + (unless --no-scan) unlisted Pis found on the network,
    then filtered by --only."""
    pis = load_pis(args.config, args.default_user)
    if not args.no_scan:
        found = scan_network(args)
        for f in found:
            if not f["is_pi"]:
                continue
            match = next((p for p in pis if p["listed"] and _matches(p, f)), None)
            if match:
                match["ip"], match["hostname"] = f["ip"], f["hostname"]  # use the IP; works without name lookup
            else:
                pis.append({"host": f["ip"], "ip": f["ip"], "hostname": f["hostname"],
                            "user": args.default_user, "rat": safe_name(f["ip"]),
                            "usb_path": "auto", "rotation": "0", "listed": False})
        unlisted = [p["host"] for p in pis if not p["listed"]]
        if unlisted and not quiet:
            print("Not in pis.csv, using their IP as name: " + ", ".join(unlisted))
    if args.only:
        wanted = {w.strip().lower() for w in args.only.split(",")}
        pis = [p for p in pis if wanted & {p["host"].lower(), p["rat"].lower(),
                                           (p.get("ip") or "").lower(),
                                           (p.get("hostname") or "").lower()}]
    if not pis:
        sys.exit("No Pis found (check pis.csv, the network, --only, or run `rig.py scan`).")
    return pis


# ---------------------------------------------------------------- integrity checks

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_video_laptop(path, full=False):
    """Like record.py's check: read the whole video with ffprobe and count its frames.
    With full=True also decode every frame with ffmpeg (slow, but finds damaged picture data).
    Returns (result, packets); "skipped" if ffprobe/ffmpeg is not installed on the laptop."""
    if not shutil.which("ffprobe"):
        return "skipped: ffprobe not installed on laptop", None
    if full:
        if not shutil.which("ffmpeg"):
            return "skipped: ffmpeg not installed on laptop", None
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                           capture_output=True, text=True)
        # "[null @ ...]" lines are about ffmpeg's dummy output (timestamps), not the video
        errors = [l for l in r.stderr.splitlines() if l.strip() and "[null @" not in l]
        if r.returncode != 0 or errors:
            return "failed (decoding): " + (" | ".join(errors)[:200] or "ffmpeg error"), None
    r = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
                        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        packets = int(r.stdout.split()[0].strip(","))
    except (IndexError, ValueError):
        packets = None
    if r.returncode != 0 or r.stderr.strip() or not packets:
        return "failed: " + (r.stderr.strip()[:200] or "no video frames found"), packets
    return "ok", packets


# ---------------------------------------------------------------- commands

def cmd_scan(args):
    """List every SSH device on the network and whether rig.py can use it."""
    listed = load_pis(args.config, args.default_user)
    found = scan_network(args)
    print("{:<16} {:<16} {:<30} {}".format("IP", "name", "model", "rig.py"))
    for f in found:
        match = next((p for p in listed if _matches(p, f)), None)
        if not f["access"]:
            use = "no SSH key access (not a Pi, wrong user, or key not copied)"
        elif not f["is_pi"]:
            use = "not a Raspberry Pi - ignored"
        elif match:
            use = "in pis.csv as {} ({})".format(match["host"], match["rat"])
        else:
            use = "NOT in pis.csv -> name {}".format(safe_name(f["ip"]))
        print("{:<16} {:<16} {:<30} {}".format(f["ip"], f["hostname"], f["model"][:30], use))
    for p in listed:
        if not any(_matches(p, f) for f in found):
            print("{:<16} {:<16} {:<30} in pis.csv but NOT found on the network".format("-", p["host"], ""))
    new = [f for f in found if f["is_pi"] and not any(_matches(p, f) for p in listed)]
    if new:
        print("\nLines to paste into pis.csv (then set rat and, if needed, usb_path/rotation):")
        for f in new:
            print("{},{},,auto,0".format(f["ip"], args.default_user))


def cmd_status(args, pis):
    """Show reachability, recording state, USB stick and clock offset of each Pi."""
    def one(pi):
        st = remote_status(pi)
        off, unc = clock_offset(pi) if st["state"] != "UNREACHABLE" else (None, None)
        return pi, st, off, unc

    fmt = "{:<16} {:<14} {:<11} {:<20} {:<24} {}"
    print(fmt.format("host", "rat", "state", "session", "USB", "clock offset (Pi - laptop)"))
    for pi, st, off, unc in parallel(pis, one):
        offs = "{:+.3f} s (+/- {:.3f})".format(off, unc) if off is not None else "-"
        host = pi["host"] + ("" if pi["listed"] else " *")
        print(fmt.format(host, pi["rat"], st["state"], st["session"], st["usb"], offs))
        if st["error"]:
            print("    ssh error: " + st["error"])
    if any(not p["listed"] for p in pis):
        print("* not in pis.csv (named after its IP)")


def cmd_deploy(args, pis):
    """Copy files (default: record.py) into ~/<dest>/ on every Pi."""
    files = []
    for f in args.files or ["record.py"]:
        p = Path(f)
        if not p.exists() and (HERE / f).exists():
            p = HERE / f
        if not p.is_file():
            sys.exit("File not found: " + f)
        files.append(p.resolve())

    def one(pi):
        ok, _, err = ssh(pi, "mkdir -p {}/logs".format(shlex.quote(args.dest)))
        for p in files:
            if ok:
                ok, err = scp([p.name, "{}:{}/{}".format(target(pi), args.dest, p.name)], cwd=p.parent)
        event(args.data, "deploy", pi["host"], ("ok: " + ", ".join(p.name for p in files))
              if ok else "FAILED: " + err)
    parallel(pis, one)


def cmd_sync_clock(args, pis):
    """Set each Pi's clock to the laptop's (accurate to the ssh delay, ~0.1-0.5 s)."""
    def one(pi):
        ok, out, err = ssh(pi, "sudo date -s @{:.3f}".format(time.time()))
        off, unc = clock_offset(pi)
        event(args.data, "sync-clock", pi["host"],
              ("ok, offset now {} s (+/- {})".format(off, unc)) if ok else "FAILED: " + err)
    parallel(pis, one)


def cmd_start(args, pis):
    """Start a recording on every selected Pi; the laptop timestamp becomes the session name."""
    session = datetime.now().strftime(TS_FMT)
    laptop_time = now_iso()
    project = safe_name(args.project)
    sdir = args.data / session
    sdir.mkdir(parents=True, exist_ok=True)
    event(args.data, "start", "-", "session {} duration {} s project {} bitrate {} on {} Pi(s)".format(
        session, args.duration, project, args.bitrate, len(pis)))

    def launch(pi):
        info = {k: pi.get(k) for k in ("host", "ip", "hostname", "user", "rat", "usb_path",
                                        "rotation", "listed")}
        st = remote_status(pi)
        if st["state"] != "IDLE":
            info["launch"] = "skipped: " + st["state"] + (" " + st["session"] if st["session"] else "")
            event(args.data, "start", pi["host"], info["launch"])
            return info
        info["pi_clock_offset_s"], info["pi_clock_offset_uncertainty_s"] = clock_offset(pi)
        rec_args = ["--rat", pi["rat"], "--usb", pi["usb_path"], "--duration", str(args.duration),
                    "--project", project, "--session", session, "--laptop-time", laptop_time,
                    "--res", args.res, "--fps", str(args.fps), "--bitrate", str(args.bitrate),
                    "--rotation", pi["rotation"]]
        if args.keep_h264:
            rec_args.append("--keep-h264")
        # ';' not '&&': with '&&' the whole list would run in a background subshell that
        # keeps ssh open until the recording ends.
        remote = ("mkdir -p pi_rig/logs; nohup setsid python3 pi_rig/record.py {} "
                  "> pi_rig/logs/{}.log 2>&1 < /dev/null &").format(
                      " ".join(shlex.quote(a) for a in rec_args), session)
        info["laptop_time_start_sent"] = now_iso()
        ok, _, err = ssh(pi, remote)
        info["laptop_time_start_ack"] = now_iso()
        info["launch"] = "ok" if ok else "FAILED: " + err
        return info

    results = parallel(pis, launch)
    time.sleep(3)  # give record.py time to open the camera (or fail)

    def check(info_pi):
        info, pi = info_pi
        if info["launch"] != "ok":
            return
        st = remote_status(pi)
        info["running_after_3s"] = st["state"] == "RECORDING" and st["session"] == session
        if info["running_after_3s"]:
            event(args.data, "start", pi["host"], "recording {} (clock offset {} s)".format(
                pi["rat"], info["pi_clock_offset_s"]))
        else:
            _, tail, _ = ssh(pi, "tail -n 5 pi_rig/logs/{}.log".format(session))
            if "] Saved " in tail:  # a very short recording that has already finished
                info["running_after_3s"] = True
                event(args.data, "start", pi["host"], "recorded and already finished")
            else:
                event(args.data, "start", pi["host"], "NOT RECORDING. Pi log: " + tail.replace("\n", " | "))
    parallel(list(zip(results, pis)), check)

    write_json(sdir / "session.json", {
        "session": session, "laptop_time_session": laptop_time, "project": project,
        "duration_s": args.duration, "res": args.res, "fps": args.fps, "bitrate": args.bitrate,
        "pis": {r["host"]: r for r in results},
    })
    (args.data / "last_session.txt").write_text(session)
    n_ok = sum(1 for r in results if r.get("running_after_3s"))
    print("\nSession {}: {} of {} Pi(s) recording. Info saved to {}".format(
        session, n_ok, len(results), sdir / "session.json"))


def resolve_session(args):
    """--session if given, otherwise the last session started from this laptop."""
    if args.session:
        return args.session
    last = args.data / "last_session.txt"
    if not last.exists():
        sys.exit("No --session given and no previous session found.")
    return last.read_text().strip()


def cmd_stop(args, pis):
    """Send SIGINT to running recordings and wait until they have finished saving."""
    session = resolve_session(args)
    sfile = args.data / session / "session.json"

    def one(pi):
        st = remote_status(pi)
        if st["state"] != "RECORDING":
            event(args.data, "stop", pi["host"], "not recording ({})".format(st["state"]))
            return pi["host"], None
        sent = now_iso()
        ok, _, err = ssh(pi, 'kill -INT "$(head -n1 {})"'.format(PID_FILE))
        if not ok:
            event(args.data, "stop", pi["host"], "FAILED: " + err)
            return pi["host"], None
        deadline = time.time() + args.wait
        while time.time() < deadline and remote_status(pi)["state"] == "RECORDING":
            time.sleep(2)
        done = remote_status(pi)["state"] != "RECORDING"
        event(args.data, "stop", pi["host"], "stopped session {}".format(st["session"]) if done
              else "still running after {} s (saving/checking?) - check with status".format(args.wait))
        return pi["host"], sent

    results = parallel(pis, one)
    if sfile.exists():
        data = read_json(sfile, {"session": session, "pis": {}})
        for host, sent in results:
            if sent:
                data["pis"].setdefault(host, {})["laptop_time_stop_sent"] = sent
        write_json(sfile, data)


def remote_session_dir(pi, session):
    """Path of <stick>/<session> on the Pi, or None if it isn't there."""
    if pi["usb_path"] == "auto":
        cmd = 'for d in /media/*/*/{}; do [ -d "$d" ] && echo "$d"; done'.format(shlex.quote(session))
    else:
        d = shlex.quote(posixpath.join(pi["usb_path"], session))
        cmd = "[ -d {0} ] && echo {0}".format(d)
    ok, out, _ = ssh(pi, cmd)
    return out.splitlines()[0] if ok and out else None


def collect_one(args, session, sdir, pi):
    """Copy one Pi's recording to the laptop and check it. Returns a result dict
    (also saved as collect.json in the Pi's folder)."""
    host, folder = pi["host"], folder_name(pi)
    res = {"host": host, "folder": folder, "remote_dir": None, "files": [],
           "transfer_check": None, "checksums_from": None, "video_check_pi": None, "video_check_laptop": None,
           "verified": False, "deleted_from_pi": False, "problems": []}

    def fail(msg):
        res["problems"].append(msg)
        event(args.data, "collect", host, msg)
        return res

    st = remote_status(pi)
    if st["state"] == "UNREACHABLE":
        return fail("unreachable: " + st["error"])
    if st["state"] == "RECORDING" and st["session"] == session:
        return fail("still recording this session - skipped")
    rdir = remote_session_dir(pi, session)
    if not rdir:
        return fail("no folder for session {} on the USB stick".format(session))
    res["remote_dir"] = rdir

    ok, out, err = ssh(pi, "find {} -maxdepth 1 -type f -printf '%s\\t%f\\n'".format(shlex.quote(rdir)))
    files = {}
    for line in out.splitlines() if ok else []:
        size, name = line.split("\t", 1)
        files[name] = int(size)
    if not files:
        return fail("no files in " + rdir + (" " + err if err else ""))

    local = sdir / folder
    local.mkdir(parents=True, exist_ok=True)
    for name, size in sorted(files.items()):
        lname = safe_name(name)  # Windows-safe local name
        res["files"].append({"name": lname, "size": size})
        lp = local / lname
        if lp.exists() and lp.stat().st_size == size:
            continue  # already copied by an earlier collect
        ok, err = scp(["{}:{}".format(target(pi), posixpath.join(rdir, name)), "{}/{}".format(folder, lname)],
                      cwd=sdir)
        if not ok:
            return fail("copy of {} FAILED: {}".format(name, err))
    scp(["{}:pi_rig/logs/{}.log".format(target(pi), session), folder + "/pi_record.log"], cwd=sdir)

    metas = [m for m in (read_json(p, None) for p in local.glob("*.json"))
             if isinstance(m, dict) and "pi_timestamp_in_filename" in m]

    # 1) checksum check: every laptop file must match its SHA-256 checksum. For the video and
    #    frame-time files that is the checksum record.py made right after recording (so damage
    #    on the stick since then is caught too); for the rest (.json, .sha256, older recordings
    #    without checksums) the Pi computes one now.
    expected = {}
    for meta in metas:
        expected.update(meta.get("sha256") or {})
    uncovered = [n for n in files if n not in expected]
    if uncovered:
        ok, out, err = ssh(pi, "cd {} && sha256sum -- {}".format(
            shlex.quote(rdir), " ".join(shlex.quote(n) for n in uncovered)), timeout=3600)
        for line in out.splitlines() if ok else []:
            digest, name = line.split(None, 1)
            expected[name.lstrip("*")] = digest
    bad = [n for n in files if expected.get(n) != sha256_file(local / safe_name(n))]
    res["transfer_check"] = "ok" if not bad else "MISMATCH: " + ", ".join(bad)
    res["checksums_from"] = ("recording time" if any(m.get("sha256") for m in metas)
                             else "Pi, at collect time")

    # 2) video checks: on the Pi right after recording (in the metadata) and here, if ffprobe exists
    pi_checks, laptop_checks, statuses = [], [], []
    for meta in metas:
        statuses.append(meta.get("status"))
        pi_checks.append(meta.get("video_check") or "skipped: not checked")
        video = local / safe_name(meta.get("video_file") or "")
        if video.is_file():
            check, packets = check_video_laptop(video, args.full_check)
            if check == "ok" and meta.get("video_packets") and packets != meta["video_packets"]:
                check = "failed: {} frames on laptop, {} on Pi".format(packets, meta["video_packets"])
            laptop_checks.append(check)
        else:
            laptop_checks.append("failed: video file missing")
    res["video_check_pi"] = "; ".join(pi_checks) or "failed: no metadata file"
    res["video_check_laptop"] = "; ".join(laptop_checks) or "failed: no metadata file"
    all_checks = pi_checks + laptop_checks

    if res["transfer_check"] != "ok":
        res["problems"].append("files don't match their checksums ({})".format(res["transfer_check"]))
    if not metas:
        res["problems"].append("no metadata .json found")
    if any(c.startswith("failed") for c in all_checks):
        res["problems"].append("video check failed")
    elif not any(c == "ok" for c in all_checks):
        res["problems"].append("video not checked (install ffmpeg on the Pi or the laptop)")
    if any(s not in ("ok", "stopped by signal") for s in statuses):
        res["problems"].append("recording status: " + ", ".join(str(s) for s in statuses))
    res["verified"] = not res["problems"]
    write_json(local / "collect.json", res)
    event(args.data, "collect", host, "{} file(s) -> {}: {}".format(
        len(files), folder, "VERIFIED" if res["verified"] else "NOT VERIFIED: " + "; ".join(res["problems"])))
    return res


def cmd_collect(args, pis):
    """Copy, verify, optionally delete from the Pis, then write summary.csv/recordings.csv."""
    session = resolve_session(args)
    sdir = args.data / session
    sdir.mkdir(parents=True, exist_ok=True)
    # Pis that recorded this session but weren't found now (e.g. an unlisted Pi got a new IP)
    if not args.only:
        known = {p["host"] for p in pis}
        for host, info in read_json(sdir / "session.json", {}).get("pis", {}).items():
            if host not in known and info.get("user"):
                pis.append({k: info.get(k) for k in ("host", "ip", "user", "rat", "usb_path", "rotation", "listed")})

    results = parallel(pis, lambda pi: (pi, collect_one(args, session, sdir, pi)), workers=args.parallel)

    verified = [(pi, r) for pi, r in results if r["verified"]]
    delete = args.delete
    if verified and not delete and not args.keep and sys.stdin.isatty():
        answer = input("\n{} of {} recording(s) verified (identical copy, readable video). "
                       "Delete them from the Pis' USB sticks? [y/N] ".format(len(verified), len(results)))
        delete = answer.strip().lower() in ("y", "yes")
    if delete:
        for pi, r in verified:
            ok, _, err = ssh(pi, "rm -r {}".format(shlex.quote(r["remote_dir"])))
            r["deleted_from_pi"] = ok
            write_json(sdir / r["folder"] / "collect.json", r)
            event(args.data, "collect", pi["host"], "deleted {} from Pi".format(r["remote_dir"]) if ok
                  else "delete FAILED: " + err)
    kept = [pi["host"] for pi, r in results if r["remote_dir"] and not r["deleted_from_pi"]]
    if kept:
        print("\nStill on the Pis (not verified, or you chose to keep them): " + ", ".join(kept))
    write_summary(args, session, sdir)


def write_summary(args, session, sdir):
    """Merge laptop info (session.json, collect.json) with each Pi's metadata into CSV tables."""
    sjson = read_json(sdir / "session.json", {"pis": {}})
    by_folder = {folder_name(v): v for v in sjson.get("pis", {}).values() if v.get("rat") and v.get("host")}
    rows = []
    for meta_file in sorted(sdir.glob("*/*.json")):
        meta = read_json(meta_file, None)
        if not isinstance(meta, dict) or "pi_timestamp_in_filename" not in meta:
            continue
        folder = meta_file.parent.name
        lap = by_folder.get(folder, {})
        col = read_json(meta_file.parent / "collect.json", {})
        row = {k: meta.get(k) for k in SUMMARY_FIELDS}
        row.update({
            "session": session, "host": lap.get("host", folder), "pi_hostname": meta.get("hostname"),
            "in_pis_csv": lap.get("listed"),
            "laptop_time_session": sjson.get("laptop_time_session", meta.get("laptop_time")),
            "video_file": "{}/{}".format(folder, safe_name(meta.get("video_file") or "")),
        })
        for k in ("laptop_time_start_sent", "laptop_time_start_ack", "laptop_time_stop_sent",
                  "pi_clock_offset_s", "pi_clock_offset_uncertainty_s"):
            row[k] = lap.get(k)
        for k in ("transfer_check", "checksums_from", "video_check_pi", "video_check_laptop", "verified", "deleted_from_pi"):
            row[k] = col.get(k)
        if row["pi_clock_offset_s"] is not None and meta.get("pi_time_recording_started"):
            t = datetime.fromisoformat(meta["pi_time_recording_started"])
            row["recording_started_in_laptop_clock"] = (
                t - timedelta(seconds=row["pi_clock_offset_s"])).isoformat(timespec="milliseconds")
        rows.append(row)
    if not rows:
        print("No recordings found in {} yet.".format(sdir))
        return

    with open(sdir / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, SUMMARY_FIELDS)
        w.writeheader()
        w.writerows(rows)

    # recordings.csv: replace this session's rows (checks may have changed), keep all others
    master = args.data / "recordings.csv"
    old = []
    if master.exists():
        with open(master, newline="", encoding="utf-8") as f:
            old = [r for r in csv.DictReader(f) if r.get("session") != session]
    with open(master, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, SUMMARY_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(old + rows)
    print("\nWrote {} ({} row(s)) and updated {}".format(sdir / "summary.csv", len(rows), master))


def read_sha256_file(path):
    """Parse a `sha256sum` style file into {file name: checksum}."""
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            out[name.lstrip("*").strip()] = digest.lower()
    return out


def cmd_verify(args):
    """Check recordings on the laptop against the checksums made on the Pi right after recording,
    plus a video check. Works on collected sessions and on folders copied by hand from a stick."""
    roots = [Path(p) for p in args.paths] or [args.data / resolve_session(args)]
    sha_files = []
    for r in roots:
        if r.is_file() and r.suffix == ".sha256":
            sha_files.append(r)
        elif r.is_dir():
            sha_files.extend(sorted(r.rglob("*.sha256")))
        else:
            print("Not found: {}".format(r))
    if not sha_files:
        sys.exit("No .sha256 files found (recordings made before checksums were added have none; "
                 "for those, `collect` compares directly with the Pi).")
    n_bad = 0
    for sf in sha_files:
        problems = []
        for name, digest in read_sha256_file(sf).items():
            f = sf.parent / name
            if not f.is_file():
                problems.append("{} missing".format(name))
            elif sha256_file(f) != digest:
                problems.append("{} differs from its checksum".format(name))
        meta = read_json(sf.with_suffix(".json"), {})
        video = sf.parent / (meta.get("video_file") or "")
        if meta.get("video_file") and video.is_file():
            check, packets = check_video_laptop(video, args.full_check)
            if check == "ok" and meta.get("video_packets") and packets != meta["video_packets"]:
                check = "failed: {} frames here, {} on Pi".format(packets, meta["video_packets"])
            if check.startswith("failed"):
                problems.append("video " + check)
        result = "OK" if not problems else "FAILED: " + "; ".join(problems)
        n_bad += bool(problems)
        event(args.data, "verify", str(sf.parent), "{}: {}".format(sf.stem, result))
    print("\n{} of {} recording(s) OK".format(len(sha_files) - n_bad, len(sha_files)))
    if n_bad:
        sys.exit(1)


def laptop_copy_verified(args, pi, session):
    """True if `collect` verified this Pi's recording of `session` and the video is still on the laptop."""
    folder = args.data / session / folder_name(pi)
    col = read_json(folder / "collect.json", {})
    return bool(col.get("verified")) and (any(folder.glob("*.mp4")) or any(folder.glob("*.h264")))


def cmd_clean(args, pis):
    """Delete recordings from the Pis' USB sticks to make space, independently of `collect`.
    By default only recordings whose laptop copy `collect` has verified; --force for all."""
    pattern = "20??-??-??_??-??-??" if not args.session else shlex.quote(args.session)

    def survey(pi):
        st = remote_status(pi)
        if st["state"] == "UNREACHABLE":
            event(args.data, "clean", pi["host"], "unreachable: " + st["error"])
            return []
        cmd = _usb_shell(pi) + ('; [ -n "$U" ] && for d in "$U"/{}; do [ -d "$d" ] && '
                                'echo "$(du -sb "$d" | cut -f1) $d"; done').format(pattern)
        ok, out, _ = ssh(pi, cmd, timeout=120)
        found = []
        for line in out.splitlines():
            size, path = line.split(" ", 1)
            session = posixpath.basename(path)
            if st["state"] == "RECORDING" and st["session"] == session:
                continue  # never touch a running recording
            found.append({"pi": pi, "path": path, "session": session, "bytes": int(size),
                          "verified": laptop_copy_verified(args, pi, session)})
        return found

    entries = [e for found in parallel(pis, survey) for e in found]
    if not entries:
        print("No recordings found on the Pis{}.".format(" for session " + args.session if args.session else ""))
        return
    print("\n{:<16} {:<20} {:>9}  {}".format("host", "session", "size", "laptop copy"))
    for e in entries:
        print("{:<16} {:<20} {:>7.2f} GB  {}".format(e["pi"]["host"], e["session"], e["bytes"] / 1e9,
                                                    "verified" if e["verified"] else "NOT verified"))
    todo = [e for e in entries if e["verified"] or args.force]
    skipped = len(entries) - len(todo)
    if skipped:
        print("\n{} recording(s) without a verified laptop copy are kept (add --force to delete them too)."
              .format(skipped))
    if not todo:
        return
    what = "video files (.mp4/.h264)" if args.videos_only else "recording folders"
    question = "\nDelete {} {} ({:.2f} GB) from {} Pi(s){}? [y/N] ".format(
        len(todo), what, sum(e["bytes"] for e in todo) / 1e9, len({e["pi"]["host"] for e in todo}),
        ", INCLUDING NOT VERIFIED ONES" if any(not e["verified"] for e in todo) else "")
    if not args.yes:
        if not sys.stdin.isatty():
            sys.exit("Not deleting: no terminal to ask in. Use --yes to confirm.")
        if input(question).strip().lower() not in ("y", "yes"):
            print("Nothing deleted.")
            return

    def delete(e):
        q = shlex.quote(e["path"])
        cmd = "rm -f -- {0}/*.mp4 {0}/*.h264".format(q) if args.videos_only else "rm -r -- " + q
        ok, _, err = ssh(e["pi"], cmd, timeout=300)
        event(args.data, "clean", e["pi"]["host"], "deleted {} {}".format(
            "videos in" if args.videos_only else "", e["path"]).replace("  ", " ") if ok
            else "delete of {} FAILED: {}".format(e["path"], err))
    parallel(todo, delete)


# ---------------------------------------------------------------- main

class FullHelp(argparse.Action):
    """-h / --help: print the main help AND every command's options, then exit."""
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        print_full_help(parser)
        parser.exit()


def print_full_help(parser):
    """Main help followed by the help of each command (same as -h on each command)."""
    print(parser.format_help())
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sp in action.choices.items():
                print("=" * 78)
                print("python rig.py {}\n".format(name))
                print(sp.format_help())


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                add_help=False,
                                epilog="`python rig.py <command> -h` shows the options of one command only.")
    p.add_argument("-h", "--help", action=FullHelp,
                   help="show this help with the options of ALL commands (also shown with no arguments)")
    p.add_argument("--config", type=Path, default=HERE / "pis.csv", help="Pi list (default: pis.csv)")
    p.add_argument("--data", type=Path, default=HERE / "data", help="output folder (default: data/)")
    p.add_argument("--only", help="comma-separated hosts, rat IDs, IPs or Pi names to act on")
    p.add_argument("--no-scan", action="store_true", help="use only the Pis in pis.csv")
    p.add_argument("--subnet", help="network(s) to scan, e.g. 192.168.0.0/24 (default: auto)")
    p.add_argument("--default-user", default="pi", help="login for Pis not in pis.csv (default: pi)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("scan", help="list Pis on the network and whether they are in pis.csv")
    sub.add_parser("status", help="show the state of every Pi")
    s = sub.add_parser("deploy", help="copy record.py (or other files) to every Pi")
    s.add_argument("files", nargs="*", help="files to copy (default: record.py)")
    s.add_argument("--dest", default="pi_rig", help="folder in the Pi user's home (default: pi_rig)")
    sub.add_parser("sync-clock", help="set the Pi clocks to the laptop clock")

    s = sub.add_parser("start", help="start recording on every Pi")
    s.add_argument("--duration", type=float, required=True, help="seconds (0 = until `rig.py stop`)")
    s.add_argument("--project", default="Test", help="first part of the file names")
    s.add_argument("--res", default="1640x1232", help="resolution WxH (default 1640x1232)")
    s.add_argument("--fps", type=float, default=10, help="frame rate (default 10)")
    s.add_argument("--bitrate", type=int, default=10000000,
                   help="H.264 bitrate in bit/s (default 10000000 = 10 Mbit/s, max 25000000)")
    s.add_argument("--keep-h264", action="store_true", help="also keep the raw .h264 files")

    s = sub.add_parser("stop", help="stop running recordings")
    s.add_argument("--session", help="session to note the stop in (default: last started)")
    s.add_argument("--wait", type=float, default=180, help="max seconds to wait for saving (default 180)")

    s = sub.add_parser("collect", help="copy + verify videos and logs, optionally delete from the Pis")
    s.add_argument("--session", help="session to collect (default: last started)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--delete", action="store_true", help="delete verified recordings from the Pis without asking")
    g.add_argument("--keep", action="store_true", help="never delete, don't ask")
    s.add_argument("--full-check", action="store_true",
                   help="also decode every frame on the laptop (slow; finds damaged picture data)")
    s.add_argument("--parallel", type=int, default=4,
                   help="Pis copied at the same time (default 4; Wi-Fi is shared)")

    s = sub.add_parser("verify", help="check laptop copies against the checksums made on the Pis")
    s.add_argument("paths", nargs="*",
                   help="session folders, Pi folders or .sha256 files (default: last session in data/); "
                        "also works on folders copied by hand from a USB stick")
    s.add_argument("--session", help="session in data/ to check (default: last started)")
    s.add_argument("--full-check", action="store_true", help="also decode every frame (slow)")

    s = sub.add_parser("clean", help="delete recordings from the Pis to make space")
    s.add_argument("--session", help="only this session (default: all sessions on the sticks)")
    s.add_argument("--force", action="store_true",
                   help="also delete recordings WITHOUT a verified copy on the laptop")
    s.add_argument("--videos-only", action="store_true",
                   help="delete only .mp4/.h264 files, keep the small metadata/log files")
    s.add_argument("--yes", action="store_true", help="don't ask for confirmation")

    if len(sys.argv) == 1:
        print_full_help(p)
        return
    args = p.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    if args.command == "scan":
        return cmd_scan(args)
    if args.command == "verify":
        return cmd_verify(args)
    pis = get_pis(args)
    {"status": cmd_status, "deploy": cmd_deploy, "sync-clock": cmd_sync_clock,
     "start": cmd_start, "stop": cmd_stop, "collect": cmd_collect, "clean": cmd_clean}[args.command](args, pis)


if __name__ == "__main__":
    main()
