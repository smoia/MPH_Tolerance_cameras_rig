#!/usr/bin/env python3
"""
record.py -- record one video with the Raspberry Pi camera.  Runs ON THE PI.

Normally started from the laptop by rig.py, but it also works by hand:

    python3 ~/pi_rig/record.py --rat R01 --duration 1800                  # the one stick under /media/
    python3 ~/pi_rig/record.py --rat R01 --usb /media/pi/USB1 --duration 1800

The camera library is picked automatically:
  * picamera2 -- current Raspberry Pi OS (Bullseye/Bookworm and later, libcamera stack)
  * picamera  -- legacy camera stack (Buster, or Bullseye with "legacy camera" enabled)

Everything from one recording goes into <usb>/<session>/ :
  <project>_<rat>_<pi time>.mp4      the video (the raw .h264 is kept only if the
                                     conversion fails, or with --keep-h264)
  <project>_<rat>_<pi time>.json     metadata: laptop + Pi timestamps, settings,
                                     frame counts, status, errors
  <project>_<rat>_<pi time>_pts.txt  timestamp of every frame in ms (picamera2 only)
  <project>_<rat>_<pi time>.sha256   SHA-256 checksums of the files above, made right after
                                     recording (standard `sha256sum -c` format). rig.py
                                     collect/verify use them to prove a copy is complete
                                     and unchanged.

<pi time> is the Pi's own clock when the script started, YYYY-MM-DD_HH-MM-SS (24 h).
All names are made Windows-safe (only letters, digits, . _ -).

After saving, ffprobe reads the whole video once and counts its frames; the result
("video_check", "video_packets") goes into the metadata, so a damaged file is flagged
before it is ever copied.

To stop early: Ctrl+C, or send SIGINT/SIGTERM (this is what `rig.py stop` does).
The video is always closed cleanly, and the metadata records the early stop.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime

TS_FMT = "%Y-%m-%d_%H-%M-%S"
RIG_DIR = os.path.expanduser("~/pi_rig")
PID_FILE = os.path.join(RIG_DIR, "record.pid")  # line 1: PID, line 2: session

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_RESERVED = ({"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)}
             | {"LPT%d" % i for i in range(1, 10)})

_stop_requested = False


def safe_name(text, fallback="unnamed"):
    """Make text safe as a file or folder name on Windows, macOS and Linux:
    only letters, digits, . _ - ; no reserved Windows names; at most 80 characters.
    (Same function as in rig.py -- keep the two in sync.)"""
    s = _UNSAFE.sub("-", str(text)).strip(" .-")[:80] or fallback
    if s.split(".")[0].upper() in _RESERVED:
        s = "_" + s
    return s


def find_usb(usb):
    """Return the USB stick's mount point: `usb` itself, or for "auto" the only stick under /media/."""
    if usb != "auto":
        return usb
    with open("/proc/mounts") as f:
        mounts = [line.split()[1].replace("\\040", " ") for line in f if len(line.split()) > 1]
    sticks = sorted(m for m in mounts if m.startswith("/media/"))
    if len(sticks) == 1:
        return sticks[0]
    if not sticks:
        raise RuntimeError("--usb auto: no USB stick mounted under /media/. Plug one in.")
    raise RuntimeError("--usb auto: several sticks mounted ({}); give the path with --usb "
                       "(usb_path in pis.csv).".format(", ".join(sticks)))


def log(msg):
    """Print a message prefixed with the Pi's current time (ends up in the log file)."""
    print("[{}] {}".format(_now(), msg), flush=True)


def _now():
    return datetime.now().isoformat(timespec="milliseconds")


def _on_signal(signum, frame):
    """SIGINT/SIGTERM handler: ask the recording loop to finish."""
    global _stop_requested
    _stop_requested = True
    log("Got signal {}: stopping the recording early".format(signum))


def parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rat", required=True, help="animal ID used in the file name, e.g. R01")
    p.add_argument("--usb", default="auto",
                   help='mount point of the USB stick, e.g. /media/pi/USB1, or "auto" '
                        "(default: the only stick mounted under /media/)")
    p.add_argument("--duration", type=float, required=True,
                   help="recording length in seconds (0 = until stopped)")
    p.add_argument("--project", default="Test", help="first part of the file name (default: Test)")
    p.add_argument("--session", default=None,
                   help="name of the output folder; rig.py passes the laptop timestamp "
                        "(default: the Pi timestamp)")
    p.add_argument("--laptop-time", default="",
                   help="laptop timestamp of the start command (filled in by rig.py)")
    p.add_argument("--res", default="1640x1232", help="resolution WxH (default: 1640x1232)")
    p.add_argument("--fps", type=float, default=10, help="frames per second (default: 10)")
    p.add_argument("--bitrate", type=int, default=10000000,
                   help="H.264 bitrate in bit/s (default: 10000000, about 2.3 GB per 30 min; "
                        "max 25000000)")
    p.add_argument("--rotation", type=int, default=0, choices=[0, 180],
                   help="180 if the camera is mounted upside down")
    p.add_argument("--keep-h264", action="store_true", help="keep the raw .h264 next to the .mp4")
    p.add_argument("--backend", default="auto", choices=["auto", "picamera2", "picamera"],
                   help="camera library (default: auto-detect)")
    if len(sys.argv) == 1:  # no input: show the full help instead of an error
        p.print_help()
        sys.exit(0)
    return p.parse_args()


def _wait(duration, step):
    """Call step(seconds) repeatedly until `duration` s have passed or a stop signal arrives."""
    t_end = None if duration <= 0 else time.monotonic() + duration
    while not _stop_requested:
        if t_end is None:
            step(0.5)
            continue
        remaining = t_end - time.monotonic()
        if remaining <= 0:
            break
        step(min(0.5, remaining))


def _size(res):
    w, h = res.lower().split("x")
    return int(w), int(h)


def record_picamera2(args, h264_path, pts_path, meta):
    """Record with picamera2 (libcamera stack). Also writes per-frame timestamps."""
    from picamera2 import Picamera2
    from picamera2.encoders import H264Encoder
    from picamera2.outputs import FileOutput
    from libcamera import Transform

    flip = args.rotation == 180
    frame_us = int(round(1e6 / args.fps))
    cam = Picamera2()
    try:
        config = cam.create_video_configuration(
            main={"size": _size(args.res)},
            transform=Transform(hflip=flip, vflip=flip),
            controls={"FrameDurationLimits": (frame_us, frame_us)},
        )
        cam.configure(config)
        try:
            w, h = cam.camera_configuration()["main"]["size"]
            meta["resolution_actual"] = "{}x{}".format(w, h)
        except Exception:
            pass
        cam.start_recording(H264Encoder(bitrate=args.bitrate), FileOutput(h264_path, pts=pts_path))
        meta["pi_time_recording_started"] = _now()
        t0 = time.monotonic()
        log("Recording started (picamera2)")
        try:
            _wait(args.duration, time.sleep)
        finally:
            cam.stop_recording()
            meta["duration_actual_s"] = round(time.monotonic() - t0, 3)
            meta["pi_time_recording_stopped"] = _now()
    finally:
        cam.close()
    with open(pts_path) as f:
        meta["frames_recorded"] = sum(1 for line in f if line.strip() and not line.startswith("#"))


def record_picamera(args, h264_path, pts_path, meta):
    """Record with the legacy picamera library."""
    import picamera

    with picamera.PiCamera(resolution=_size(args.res), framerate=args.fps) as cam:
        cam.rotation = args.rotation
        meta["resolution_actual"] = "{}x{}".format(*cam.resolution)
        cam.start_recording(h264_path, format="h264", bitrate=args.bitrate)
        meta["pi_time_recording_started"] = _now()
        t0 = time.monotonic()
        log("Recording started (picamera)")
        try:
            _wait(args.duration, cam.wait_recording)  # wait_recording also raises encoder errors
            try:
                meta["frames_recorded"] = cam.frame.index + 1  # approximate on the legacy stack
            except Exception:
                pass
        finally:
            cam.stop_recording()
            meta["duration_actual_s"] = round(time.monotonic() - t0, 3)
            meta["pi_time_recording_stopped"] = _now()


def pick_backend(choice):
    """Return the record function for the requested / installed camera library."""
    if choice in ("auto", "picamera2"):
        try:
            import picamera2  # noqa: F401
            return "picamera2", record_picamera2
        except ImportError:
            if choice == "picamera2":
                raise
    try:
        import picamera  # noqa: F401
        return "picamera", record_picamera
    except ImportError:
        raise RuntimeError("Neither picamera2 nor picamera is installed (see README).")


def check_video(path):
    """Read the whole video with ffprobe and count its frames (packets).
    Returns (result, packets); result is "ok", "failed: <reason>" or "skipped: <reason>"."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=1800)
    except FileNotFoundError:
        return "skipped: ffprobe not installed", None
    except subprocess.TimeoutExpired:
        return "failed: ffprobe timed out", None
    try:
        packets = int(r.stdout.split()[0].strip(","))
    except (IndexError, ValueError):
        packets = None
    if r.returncode != 0 or r.stderr.strip() or not packets:
        return "failed: " + (r.stderr.strip()[:200] or "no video frames found"), packets
    return "ok", packets


def sha256_file(path):
    """SHA-256 checksum of a file (read in 1 MB blocks)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_checksums(out_dir, base_name, meta):
    """Checksum every output file of this recording (not the .json, which changes) into
    <base>.sha256 and meta["sha256"]."""
    names = sorted(f for f in os.listdir(out_dir)
                   if f.startswith(base_name) and not f.endswith((".json", ".sha256", ".tmp")))
    meta["sha256"] = {f: sha256_file(os.path.join(out_dir, f)) for f in names}
    with open(os.path.join(out_dir, base_name + ".sha256"), "w") as fh:
        for f, digest in meta["sha256"].items():
            fh.write("{}  {}\n".format(digest, f))


def convert_to_mp4(h264_path, mp4_path, fps):
    """Wrap raw H.264 in an .mp4 with the right frame rate (no re-encoding). True if it worked."""
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(fps),
                        "-i", h264_path, "-c", "copy", mp4_path], check=True)
    except FileNotFoundError:
        log("WARNING: ffmpeg is not installed (sudo apt install ffmpeg); keeping .h264 only")
        return False
    except subprocess.CalledProcessError as e:
        log("WARNING: ffmpeg failed ({}); keeping .h264".format(e))
        return False
    return os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0


def _other_recording_running():
    """True if record.py is already running on this Pi (according to the PID file)."""
    try:
        with open(PID_FILE) as f:
            pid = int(f.readline())
        os.kill(pid, 0)
        return pid != os.getpid()
    except (OSError, ValueError):
        return False


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def main():
    args = parse_args()
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    pi_time = datetime.now()
    pi_ts = pi_time.strftime(TS_FMT)
    session = safe_name(args.session or pi_ts)
    log("record.py started on {} (session {}, laptop time {})".format(
        socket.gethostname(), session, args.laptop_time or "n/a"))

    if _other_recording_running():
        raise RuntimeError("Another recording is already running on this Pi.")
    # Check it is really a mounted stick, otherwise we'd silently write to the SD card.
    usb = find_usb(args.usb)
    if not os.path.ismount(usb):
        raise RuntimeError("No USB stick mounted at {}. Plug it in, check its label, "
                           "or fix usb_path in pis.csv.".format(usb))
    backend, record = pick_backend(args.backend)

    out_dir = os.path.join(usb, session)
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, "{}_{}_{}".format(safe_name(args.project), safe_name(args.rat), pi_ts))
    h264_path, mp4_path = base + ".h264", base + ".mp4"
    meta_path, pts_path = base + ".json", base + "_pts.txt"

    meta = {
        "session": session,
        "project": args.project,
        "rat": args.rat,
        "hostname": socket.gethostname(),
        "usb_path": usb,
        "laptop_time": args.laptop_time,
        "pi_timestamp_in_filename": pi_ts,
        "pi_time_script_started": pi_time.isoformat(timespec="milliseconds"),
        "pi_time_recording_started": None,
        "pi_time_recording_stopped": None,
        "duration_requested_s": args.duration,
        "duration_actual_s": None,
        "stopped_early": None,
        "frames_recorded": None,
        "frames_expected": None,
        "fps": args.fps,
        "resolution_requested": args.res,
        "resolution_actual": None,
        "bitrate": args.bitrate,
        "rotation": args.rotation,
        "backend": backend,
        "video_file": None,
        "video_check": None,
        "video_packets": None,
        "sha256": None,
        "status": "recording",
        "error": None,
    }

    free = shutil.disk_usage(usb).free
    if args.duration > 0:
        needed = args.bitrate / 8 * args.duration * 2.2  # .h264 + .mp4 copy, with margin
        if free < needed:
            log("WARNING: only {:.1f} GB free on the stick, need ~{:.1f} GB".format(free / 1e9, needed / 1e9))

    os.makedirs(RIG_DIR, exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write("{}\n{}\n".format(os.getpid(), session))
    _write_json(meta_path, meta)  # written early so a crash still leaves a trace

    try:
        record(args, h264_path, pts_path, meta)
        meta["stopped_early"] = _stop_requested
        if meta["duration_actual_s"]:
            meta["frames_expected"] = int(round(meta["duration_actual_s"] * args.fps))
        log("Recording stopped after {} s".format(meta["duration_actual_s"]))

        if convert_to_mp4(h264_path, mp4_path, args.fps):
            meta["video_file"] = os.path.basename(mp4_path)
            if not args.keep_h264:
                os.remove(h264_path)
        else:
            meta["video_file"] = os.path.basename(h264_path)
        meta["video_check"], meta["video_packets"] = check_video(os.path.join(out_dir, meta["video_file"]))
        log("Video check: {} ({} frames in file, {} recorded)".format(
            meta["video_check"], meta["video_packets"], meta["frames_recorded"]))
        write_checksums(out_dir, os.path.basename(base), meta)
        log("Checksums written to {}.sha256".format(base))
        meta["status"] = "stopped by signal" if meta["stopped_early"] else "ok"
        log("Saved {}".format(os.path.join(out_dir, meta["video_file"])))
    except Exception as e:
        meta["status"] = "error"
        meta["error"] = repr(e)
        log("ERROR: {!r}".format(e))
        raise
    finally:
        _write_json(meta_path, meta)
        try:
            os.remove(PID_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    main()
