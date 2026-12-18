# Pi camera rig

Record videos on up to 18 Raspberry Pi cameras (more also works), all controlled from one
laptop over a private Wi-Fi router. The laptop also copies the videos back, checks they are
not corrupted, and keeps a log with both laptop and Pi timestamps.

| File | Runs on | What it does |
|---|---|---|
| `record.py` | each Pi | Records one video to the Pi's USB stick, converts it to `.mp4`, checks the file can be read, writes SHA-256 checksums of the files, and writes a metadata `.json` with all timestamps. Works with both camera libraries (see setup step 1). |
| `rig.py` | laptop | Finds the Pis, copies `record.py` to them, starts and stops recordings, collects and verifies the videos, and builds the timestamp tables. |
| `pis.csv` | laptop | The list of Pis: host, user, rat ID, USB stick, rotation. **The only file you normally edit.** |

Version 0.0.1. Licensed under the Apache License 2.0 (see `LICENSE`).

---

## Quick start (once everything is set up)

```bash
python rig.py status                                  # all Pis reachable, IDLE, USB mounted?
python rig.py start --duration 2100 --project DREADDsAcbSh
#   ... recording runs for 35 min and stops by itself ...
python rig.py status                                  # all IDLE again?
python rig.py collect                                 # copy + verify; asks before deleting from the Pis
python rig.py clean                                   # any time later: free the sticks for the next run
```

* To record until you stop it, use `--duration 0`, then `python rig.py stop`.
  `stop` also ends a fixed-duration recording early. The video is always closed cleanly.
* Put options that choose Pis **before** the command, e.g.
  `python rig.py --only RasPi4,R07,192.168.0.115 status`.
* On Windows, use `python` or `py`. On macOS/Linux, use `python3`.

---

## Which Pis are used

Every command (except `scan`) works on:

1. **every Pi listed in `pis.csv`**, plus
2. **every other Raspberry Pi found on the network** that accepts the laptop's SSH key
   (see setup step 3). Such an unlisted Pi is **named after its IP address**: the Pi at
   `192.168.0.23` gets the rat ID `192.168.0.23`. Its files are then called e.g.
   `DREADDsAcbSh_192.168.0.23_2026-12-18_14-05-00.mp4`. It records to whatever USB stick it
   has mounted, uses the default login `pi` (change with `--default-user`) and no rotation.

At the start of each command, `rig.py` scans the laptop's own network(s) for devices with
SSH, takes about 2–5 s. Listed Pis are recognised by name or IP. A listed Pi that is found
by the scan is contacted by its IP, so its name doesn't need to resolve. Pis that are
not in `pis.csv` are printed at the top: `Not in pis.csv, using their IP as name: ...`.

| Option (before the command) | Effect |
|---|---|
| `--no-scan` | Use only the Pis in `pis.csv` (faster; no surprises from other devices). |
| `--only A,B,...` | Act on a subset: hosts, rat IDs, IPs or Pi names. |
| `--subnet 192.168.0.0/24` | Which network to scan. Default: the laptop's own /24 networks. Set this if the laptop is also on another network (e.g. wired lab network + rig Wi-Fi). |
| `--default-user NAME` | Login for Pis that aren't in `pis.csv` (default `pi`). |

`python rig.py scan` shows everything the scan finds, whether `rig.py` can use it, and which
listed Pis are missing. It also prints ready-made lines for `pis.csv`.

---

## Requirements and installation

| | Laptop (`rig.py`) | Each Pi (`record.py`) |
|---|---|---|
| Python | **3.8 or newer** | **3.7 or newer** (already part of Raspberry Pi OS: Buster 3.7, Bullseye 3.9, Bookworm 3.11) |
| Python packages | none: only the standard library | a camera library: `picamera2` (Bookworm/Bullseye) **or** `picamera` (legacy stack); see setup step 1 |
| Other programs | `ssh` and `scp` (OpenSSH client) | `ffmpeg` (for the `.mp4` conversion and the video check) |
| Optional | `ffmpeg`, for the video check after copying and `--full-check` | |

Nothing is installed with `pip`. The scripts are single files you run with Python.

### Laptop: Windows 10/11

1. **Python.** Install it with
   ```powershell
   winget install Python.Python.3.12
   ```
   or download the installer from <https://www.python.org/downloads/windows/>. In the installer,
   tick **"Add python.exe to PATH"**. Close and reopen PowerShell, then check: `python --version`
   (or `py --version`).
2. **OpenSSH client.** It is built into Windows 10 (1809 and later) and 11. Check with `ssh -V`.
   If the command is not found, add it in *Settings → System → Optional features → Add a feature
   → OpenSSH Client*, or in an administrator PowerShell:
   ```powershell
   Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0
   ```
3. **ffmpeg (optional, recommended).**
   ```powershell
   winget install Gyan.FFmpeg
   ```
   Reopen PowerShell and check: `ffprobe -version`.

### Laptop: Linux

Python 3 and the OpenSSH client are normally already installed. Check with `python3 --version`
and `ssh -V`. Otherwise:

```bash
sudo apt install python3 openssh-client ffmpeg        # Debian, Ubuntu, Mint
sudo dnf install python3 openssh-clients ffmpeg       # Fedora (ffmpeg via RPM Fusion)
```

(macOS: Python from <https://www.python.org/downloads/macos/> or `brew install python ffmpeg`;
`ssh` is built in.)

### Raspberry Pis

Python 3 is part of Raspberry Pi OS. Check with `python3 --version`. Install the camera
library and ffmpeg with `apt`, **not** `pip`. The camera libraries need the system's camera
stack, which pip doesn't provide.

```bash
sudo apt update
# Bookworm or Bullseye (libcamera stack):
sudo apt install -y python3-picamera2 ffmpeg
# Buster, or Bullseye with "Legacy camera" enabled:
sudo apt install -y python3-picamera ffmpeg
```

Setup step 1 shows how to tell which one a Pi needs. `apt` needs internet. If the rig router
has none, connect the router's Internet (WAN) port to a network with internet while
installing, or plug the Pi into one by cable.

---

## One-time setup

### 1. Find out which camera library your Pis use

On a Pi (keyboard and screen, or `ssh pi@RasPi1`):

```bash
cat /etc/os-release | grep PRETTY            # Buster / Bullseye / Bookworm ...
python3 -c "import picamera2; print('picamera2 OK')"
python3 -c "import picamera;  print('picamera OK')"
```

* **Bookworm or newer**: uses `picamera2`, which is usually already installed
  (otherwise `sudo apt install python3-picamera2`).
* **Buster, or Bullseye with "Legacy camera" enabled in `raspi-config`**: uses `picamera`
  (`sudo apt install python3-picamera`).

`record.py` picks whichever is installed (picamera2 first), so you don't change any code.
The library used is written to each recording's metadata (`backend`).

A **Pi 5** only runs Bookworm and has no hardware H.264 encoder, so encoding uses the CPU.
Check `frames_recorded` vs `frames_expected` in a test run.

### 2. Install ffmpeg on every Pi

```bash
sudo apt update && sudo apt install -y ffmpeg
```

(Already done if you followed "Requirements and installation".)

ffmpeg wraps the raw H.264 stream in an `.mp4` with the right frame rate (seconds, no
re-encoding), and its `ffprobe` checks the finished video (see "Collecting and verifying").
Without it, recording still works and the `.h264` is kept, but the video isn't checked on the Pi.

`apt` needs internet. If the rig router has none, connect the router's Internet (WAN) port to
a network with internet for the installation, or plug the Pi into one by cable.

Install ffmpeg on the **laptop** too if you can (Windows: `winget install Gyan.FFmpeg`).
`collect` then also checks every video after copying.

### 3. Network and SSH keys (laptop → Pis without passwords)

`rig.py` uses the normal `ssh`/`scp` commands (built into Windows 10/11, macOS, Linux).
Every Pi must accept the laptop's SSH key. Without the key, the scan skips that Pi and
listed Pis show as `UNREACHABLE`, rather than asking for a password.

1. Enable SSH on each Pi: `sudo raspi-config` → Interface Options → SSH.
2. Give each Pi a fixed IP address (Appendix A). This is optional but makes everything more
   predictable, and the reserved IPs can go straight into `pis.csv`.
3. On the laptop, create a key once (press Enter at every question):
   ```
   ssh-keygen -t ed25519
   ```
4. Copy it to every Pi. You type each Pi's password one last time.
   * Windows PowerShell, all 18 at once (use IPs instead of names if names don't resolve):
     ```powershell
     1..18 | ForEach-Object { type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh pi@RasPi$_ "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys" }
     ```
   * macOS/Linux: `for i in $(seq 1 18); do ssh-copy-id pi@RasPi$i; done`
5. Test: `python rig.py status`.

`rig.py` accepts a Pi's SSH fingerprint automatically the first time it connects, so there
are no fingerprint prompts. SSH still refuses to connect if a known Pi's fingerprint later
*changes*, e.g. after re-imaging its SD card or swapping two Pis' IPs. The error message
names the line to delete from `~/.ssh/known_hosts`. Or run `ssh-keygen -R <host-or-IP>`.

### 4. USB sticks

* **One stick per Pi is all you need.** With `usb_path` = `auto` (the default), `record.py`
  uses whichever stick is mounted under `/media/`. If a Pi has **more than one stick**, put
  the exact path in `usb_path` (`/media/pi/<label>` on Buster/Bullseye, `/media/<user>/<label>`
  on Bookworm; `ls /media/*/` on the Pi shows it).
* **Format as exFAT, not FAT32**. FAT32 can't hold files over 4 GB (see the bitrate table).
* `record.py` refuses to start if no stick is mounted. This way it never fills the SD card by
  mistake.

### 5. Fill in `pis.csv` and deploy

Edit `pis.csv`. Only `host` is required. Empty columns get the defaults explained at the top
of the file. Set `rotation` to 180 for cameras mounted upside down. Then:

```bash
python rig.py deploy      # copies record.py to ~/pi_rig/ on every Pi
python rig.py status
```

Run `deploy` again whenever `record.py` changes (Appendix B).

### 6. Clocks (read this, it matters for the timestamps)

Raspberry Pis have **no battery-backed clock**. Without internet they can't set the time from
the network. After a reboot their clock starts from roughly the last shutdown time and can be
minutes to days wrong. That's why the laptop's time is logged too (see "Timestamps").
`rig.py status` shows each Pi's offset from the laptop clock.

To bring the Pi clocks in line with the laptop (to within ~0.1–0.5 s, the SSH delay):

```bash
python rig.py sync-clock
```

This needs `sudo` without a password on the Pi, which is the default for the `pi` user.
Do it after the Pis boot, before a session. Every start also measures and logs the offset,
so timestamps can be corrected afterwards even if you forget.

### 7. Video quality (bitrate) for motion tracking

The bitrate is how many bits per second the H.264 encoder may use: higher means fewer
compression artefacts and bigger files. Set it per session with
`python rig.py start ... --bitrate 15000000` (bit/s). The default is 10 Mbit/s and the maximum
is 25 Mbit/s.

| Bitrate | Bits per pixel per frame at 1640×1232, 10 fps | 35 min file |
|---|---|---|
| 5 Mbit/s | 0.25 | ~1.3 GB |
| 10 Mbit/s (default) | 0.5 | ~2.6 GB |
| 17 Mbit/s (old picamera default) | 0.84 | ~4.5 GB (too big for FAT32) |

For comparison, streaming-quality 1080p at 30 fps is usually ~0.1–0.15 bits per pixel per
frame, so even 5 Mbit/s is generous at 10 fps in good light. Pose-estimation tools such as
DeepLabCut have been shown to tolerate strong compression (Mathis & Warren 2018,
doi:10.1101/457242).

**Dim, red or infrared light** changes this. The camera raises gain and exposure time, so the
image gets noisy and blurred. Noise can't be compressed, so at a fixed bitrate fine detail
(paws, tail tip) gets smeared. In that case light the arena more (diffused infrared works well
with a NoIR camera) and consider 15–20 Mbit/s. Record a short test at two settings and run your
tracker on both before deciding.

---

## Commands

| Command | What it does |
|---|---|
| `python rig.py`, `python rig.py -h` or `--help` | Full help: global options plus the options of **every** command. `python rig.py <command> -h` shows one command only. (`python3 record.py` with no arguments, `-h` or `--help` likewise shows all of `record.py`'s options.) |
| `python rig.py scan` | List all SSH devices on the network: IP, name, model, and whether `rig.py` uses them. Prints `pis.csv` lines for unlisted Pis. |
| `python rig.py status` | One line per Pi: `IDLE`/`RECORDING` (+ session) or `UNREACHABLE`, USB stick and free space (or `NOT_MOUNTED`), clock offset Pi − laptop. Unlisted Pis are marked `*`. |
| `python rig.py deploy [FILE ...] [--dest DIR]` | Copy `record.py` (default), or any files, to `~/pi_rig/` (or `~/DIR/`) on every Pi. |
| `python rig.py sync-clock` | Set every Pi's clock to the laptop clock. |
| `python rig.py start --duration S [--project NAME] [--bitrate 10000000] [--fps 10] [--res 1640x1232] [--keep-h264]` | Start recording on all Pis at the same time. `--duration 0` = until `stop`. After 3 s it checks each Pi really is recording, and prints the Pi's error log if not. Pis that are already recording are skipped. |
| `python rig.py stop [--session S] [--wait 180]` | Stop running recordings and wait until the files are saved and checked. |
| `python rig.py collect [--session S] [--delete \| --keep] [--full-check] [--parallel 4]` | Copy each Pi's recording plus its log to the laptop, verify it (next section), then delete verified recordings from the Pis: after asking, without asking (`--delete`) or never (`--keep`). Writes the summary tables. Safe to re-run: files already copied aren't copied again. |
| `python rig.py verify [FOLDER ...] [--session S] [--full-check]` | Re-check recordings on the laptop against the checksums made on the Pi right after recording, plus a video check. Default: the last session in `data/`. Also works on folders you copied **by hand from a USB stick**. Exits with an error if anything fails. |
| `python rig.py clean [--session S] [--force] [--videos-only] [--yes]` | Free space on the Pis' sticks, independently of `collect`. Lists every recording on every stick with its size and whether the laptop has a verified copy. Then, after asking, deletes those with a verified copy. `--force` also deletes recordings **without** a verified copy (e.g. sticks you copied by hand). `--videos-only` deletes just the `.mp4`/`.h264`, keeping the small metadata files. `--session` limits it to one session. A running recording is never touched. |

`stop`, `collect` and `verify` use the last session started from this laptop unless you give
`--session`. `clean` looks at all sessions on the sticks unless you give `--session`.
`collect` copies 4 Pis at a time by default, because 18 videos at once would only share the
same Wi-Fi bandwidth.

Pis start within a fraction of a second of each other (all commands are sent in
parallel). If you need frame-exact alignment between cameras, put a visual cue in view of all
of them (e.g. an LED flash) and align on that.

### Running `record.py` by hand on a Pi

```bash
python3 ~/pi_rig/record.py --rat R01 --duration 600 --project Pilot     # stick found automatically
python3 ~/pi_rig/record.py -h                                           # all options
```

Ctrl+C stops it cleanly.

---

## Collecting and verifying

### Checksums made at recording time

Right after a recording is saved and checked, `record.py` computes a **SHA-256 checksum** of the
video and the frame-time file and stores it in `<name>.sha256` (and in the `.json`). A checksum is
a 64-character fingerprint of the file's exact contents. If even one bit changes or the file is
incomplete, the checksum no longer matches. Because it is made at the earliest possible moment,
it proves the laptop copy is identical to what the camera wrote. That covers problems during
copying, and also anything that went wrong on the USB stick between recording and collection.
A checksum of the stick's file at collection time would not catch the latter.

On the Pi this takes roughly half a minute per 2.6 GB video after the recording ends. `status`
shows the Pi as `RECORDING` until it is done, and `stop` waits for it.

The `.sha256` file uses the standard format, so it can also be checked without `rig.py`
(Linux/macOS: `sha256sum -c <name>.sha256`; Windows PowerShell: compare with `Get-FileHash <file>`).

### The checks

For each Pi, `collect` copies the session folder file by file and then runs three checks:

| Check | Where | Catches |
|---|---|---|
| **Video check after recording** (`video_check_pi`) | on the Pi, right after the recording was saved: `ffprobe` reads the whole file and counts its frames | broken or truncated files, e.g. power loss, full stick, encoder crash |
| **Checksum check** (`transfer_check`) | SHA-256 of every laptop file vs. the checksum made **at recording time** (`checksums_from` = `recording time`). Files without one (the `.json`, recordings made before this feature) are compared with a checksum the Pi computes at collection (`Pi, at collect time`). | any byte that differs from what was recorded: incomplete or damaged copy, or damage on the stick after recording |
| **Video check on the laptop** (`video_check_laptop`) | `ffprobe` on the laptop copy; frame count must match the Pi's. Skipped if ffprobe isn't installed on the laptop. | same as the Pi check, on the copy you'll analyse |

A recording is **verified** only if every file is identical, at least one video check ran
and none failed, and the recording finished normally (status `ok` or `stopped by signal`).
Only verified recordings are offered for deletion from the Pis. Anything not verified stays
on the stick, and the reason is printed and stored in `collect.json`.

Counting frames finds broken or truncated files but doesn't decode the images. `--full-check`
also decodes every frame on the laptop. This catches damaged picture data inside an otherwise
intact file, but takes roughly as long as playing the video at high speed. Use it before
deleting recordings you can't repeat, or when a stick or SD card has been acting up.

If something wasn't verified: delete that Pi's folder under `data/<session>/` and run
`collect` again (it copies afresh). If it still fails, or the Pi's own video check failed, the
file on the stick itself is damaged. Keep it and check the log in `pi_record.log`.

**Later, or for sticks copied by hand:** `python rig.py verify` re-runs the checksum and video
checks on the laptop copies at any time, e.g. after moving them to a server
(`python rig.py verify D:\backup\2026-12-18_14-05-00`). If you collect by moving the USB sticks
to the laptop instead of over Wi-Fi, copy the session folders off the sticks, run `verify` on
them, and then use `clean --force` (or format the sticks) to free them.

### Freeing space for the next run

`collect` offers to delete verified recordings right away. If you kept them, or collected
another way, run `python rig.py clean` whenever you need the space. It lists what is on every
stick and deletes only recordings with a verified laptop copy, unless you add `--force`.

---

## Where the data and logs end up

On the laptop (`data/` next to `rig.py`):

```
data/
├── events.log                    every rig.py action: time <TAB> command <TAB> host <TAB> message
├── recordings.csv                ALL recordings, one row per Pi per session  ← start here
├── last_session.txt
└── 2026-12-18_14-05-00/          one folder per session, named by the LAPTOP start time
    ├── session.json              laptop-side record (start/stop times sent, clock offsets, errors)
    ├── summary.csv               this session's rows of recordings.csv
    ├── R01_RasPi1/               one folder per Pi: <rat>_<host>
    │   ├── DREADDsAcbSh_R01_2026-12-18_14-05-00.mp4     ← named by the PI clock
    │   ├── DREADDsAcbSh_R01_2026-12-18_14-05-00.json    Pi metadata
    │   ├── DREADDsAcbSh_R01_2026-12-18_14-05-00_pts.txt per-frame timestamps (picamera2 only)
    │   ├── DREADDsAcbSh_R01_2026-12-18_14-05-00.sha256  checksums made on the Pi after recording
    │   ├── pi_record.log                                 record.py output on the Pi
    │   └── collect.json                                  copy + integrity checks
    └── 192.168.0.23/             an unlisted Pi: named after its IP
```

On each Pi the same files are in `<USB stick>/<session>/` until they're deleted after a
verified collect, and the log stays in `~/pi_rig/logs/<session>.log`.

**File names are Windows-safe.** Project names and rat IDs are cleaned before use: only
letters, digits, `.`, `_` and `-` are kept, other characters become `-`, and reserved Windows
names (`CON`, `NUL`, ...) are avoided. Timestamps use `-` instead of `:`. For example
`--project "Mirte: test/1?"` becomes `Mirte-test-1`. Files on the Pi are cleaned the same way
when copied, so names never fail on Windows. Keep project names short, because Windows has a
260-character limit on the full path.

### Timestamps

There are two clocks, and both are kept:

* **Laptop time.** The session name (`2026-12-18_14-05-00`) is the laptop clock when you ran
  `start`. It is passed to every Pi and stored in each metadata file (`laptop_time`).
* **Pi time.** The video file name uses the Pi's own clock when `record.py` started.

`recordings.csv` / `summary.csv` columns:

| Column | Meaning |
|---|---|
| `session`, `host`, `pi_hostname`, `in_pis_csv`, `rat`, `project` | what and where (`in_pis_csv` = False for Pis named after their IP) |
| `status` | `ok`, `stopped by signal` (stopped early or by `stop`), or `error` (see `error`) |
| `laptop_time_session` | laptop clock at `start` (= session name, with ms) |
| `laptop_time_start_sent` / `_ack` | laptop clock just before/after the start command reached that Pi |
| `pi_clock_offset_s`, `pi_clock_offset_uncertainty_s` | Pi clock − laptop clock, measured right before starting, ± uncertainty |
| `pi_timestamp_in_filename` | Pi clock in the file name |
| `pi_time_recording_started` / `_stopped` | Pi clock when the camera actually started/stopped recording |
| `recording_started_in_laptop_clock` | `pi_time_recording_started` converted to laptop time using the offset. **Use this to compare Pis.** |
| `laptop_time_stop_sent` | laptop clock when `stop` was sent (empty if it ran to the end) |
| `duration_requested_s`, `duration_actual_s`, `stopped_early` | |
| `frames_recorded`, `frames_expected`, `video_packets` | frames the camera delivered, duration × fps, and frames actually in the file. Large gaps mean dropped frames. `frames_recorded` is approximate on the legacy stack. |
| `fps`, `resolution_actual`, `bitrate`, `backend`, `video_file` | settings; `video_file` is relative to the session folder |
| `transfer_check`, `checksums_from`, `video_check_pi`, `video_check_laptop`, `verified`, `deleted_from_pi` | results of `collect` (see "Collecting and verifying") |

All times are ISO format with milliseconds (`2026-12-18T14:05:00.415`), so they sort correctly
and open directly in Excel, pandas (`pd.read_csv(..., parse_dates=[...])`) or MATLAB.

The `_pts.txt` file (picamera2 only) has the timestamp of every frame in ms from the first
frame. Use it for exact frame timing or to find dropped frames. The `.mp4` assumes a constant
frame rate.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| A Pi is missing everywhere | Run `python rig.py scan`. If it's not listed at all, it's off or not on the router. If it shows "no SSH key access", copy the key (setup step 3) or check the user. |
| A listed Pi is `UNREACHABLE` | Same as above. If the scan finds it under another IP, its address changed; reserve one (Appendix A). |
| `Host key verification failed` / `REMOTE HOST IDENTIFICATION HAS CHANGED` | The Pi at that address is a different or re-imaged Pi. Run `ssh-keygen -R <host-or-IP>` on the laptop. |
| Scan finds nothing, or is slow | The laptop may be on several networks. Give `--subnet 192.168.0.0/24` (your router's network), or use `--no-scan`. |
| `start` says `NOT RECORDING` and shows a log | Read the error. Common ones: no USB stick or several sticks with `usb_path` = `auto`; camera not detected (check the ribbon cable, run `rpicam-hello --list-cameras`; older OS: `libcamera-hello --list-cameras`; legacy stack: `vcgencmd get_camera`); camera library missing (setup step 1). |
| `NOT_MOUNTED` in `status` | Stick not plugged in, or wrong `usb_path`. Run `ls /media/*/` on the Pi. |
| A Pi stays `RECORDING` after `stop` | It's still converting, checking and checksumming the video (up to ~1 min for long recordings); run `status` again. If it's stuck: `ssh pi@<host> "pkill -f record.py"`. |
| `NOT VERIFIED` after `collect` | See "Collecting and verifying". Nothing was deleted from the Pi. |
| Sticks are full | `python rig.py clean` (only deletes recordings with a verified laptop copy; see "Freeing space"). |
| Video plays at the wrong speed | You are playing a raw `.h264`. Use the `.mp4`, or convert: `ffmpeg -framerate 10 -i video.h264 -c copy video.mp4`. |
| Collecting is slow | 18 × 2.6 GB over Wi-Fi takes a while. `--parallel 2` can be faster on a busy network. Alternatively, move the sticks to the laptop by hand, copy the folders, and check them with `rig.py verify` (the summary table is then not built). |
| Dates look wrong | Pi clock drift, see setup step 6. `recording_started_in_laptop_clock` is corrected for it. |

## Appendix A: fixed IP addresses on a TP-Link Archer C50 (AC1200)

The router normally gives each device whichever address is free (DHCP), so a Pi's IP can
change after a reboot. An **address reservation** tells the router to always give the same
IP to the same Pi. Nothing changes on the Pi itself.

The steps differ slightly between hardware versions. The version is on the label under the
router ("Ver: 4.0" etc.). Version 2 has a blue menu; most other versions have the green
"classic" one.

**1. Log in to the router.** Connect the laptop to the rig Wi-Fi and open
`http://tplinkwifi.net` or `http://192.168.0.1` in a browser. If neither works, the router's
address is the laptop's "Default Gateway" (Windows: run `ipconfig`). Older units use the
login `admin` / `admin`. Newer ones ask you to create a password the first time.

**2. Find each Pi's MAC address** (a hardware ID like `dc:a6:32:12:34:56`):
* in the router: **DHCP → DHCP Clients List** shows each device's name, MAC and current IP, or
* on the Pi: `cat /sys/class/net/wlan0/address` (Wi-Fi; use `eth0` for a cable).

**3. Pick the addresses.** The router itself is `192.168.0.1` and by default hands out
`192.168.0.100`–`192.168.0.199`. A simple scheme is RasPi1 → `192.168.0.101` …
RasPi18 → `192.168.0.118`.

**4. Add a reservation per Pi.**
* *Classic (green) menu:* **DHCP → Address Reservation → Add New**. Enter the MAC address,
  in `XX-XX-XX-XX-XX-XX` format, and the reserved IP address. Leave Status as **Enabled** and
  click **Save**.
* *Blue menu (Archer C50 V2):* **Advanced → Network → DHCP Server → Address Reservation →
  Add**. Enter the MAC with colons (`AA:BB:CC:DD:EE:FF`; dashes are rejected) and the IP, then
  save.

If the router asks to reboot for the changes to take effect, do so (classic menu: **System
Tools → Reboot**).

**5. Make the Pis pick up their new address.** Reboot them (`sudo reboot`), then check with
`hostname -I` on the Pi or with `python rig.py scan` on the laptop.

**6. Use the IPs in `pis.csv`** (`host` column), e.g. `192.168.0.101,pi,R01,auto,0`. Then run
`python rig.py status`. If SSH complains that a host key changed for an address, a different
Pi used that IP before; run `ssh-keygen -R 192.168.0.101` once.

If a Pi still gets a different address each time, its MAC may be changing. That can happen
with MAC "randomisation" on newer OS images. Compare the MAC in the DHCP Clients List over
two boots.

---

## Appendix B: copying new files to the Pis (e.g. an updated `record.py`)

**All Pis at once (recommended):**

```bash
python rig.py deploy                         # record.py → ~/pi_rig/record.py on every Pi
python rig.py deploy record.py notes.txt     # several files
python rig.py deploy settings.json --dest config     # → ~/config/settings.json
python rig.py --only RasPi3,RasPi7 deploy    # only some Pis
```

`deploy` overwrites existing files of the same name and logs each Pi's result in
`data/events.log`. Check that every line says `ok`. Updating `record.py` during a recording is
safe: the running recording keeps using the version it started with. New recordings use the
new one.

**To check which version a Pi has,** compare checksums of the laptop copy and the Pi copy:

```bash
ssh pi@192.168.0.101 "sha256sum pi_rig/record.py"
# Windows PowerShell:  Get-FileHash record.py      macOS/Linux:  sha256sum record.py
```

**One Pi by hand:**

```bash
scp record.py pi@192.168.0.101:pi_rig/
```

**Without the network,** e.g. a new Pi that isn't set up yet: copy the file to a USB stick,
plug it into the Pi, then on the Pi:

```bash
mkdir -p ~/pi_rig/logs && cp /media/*/*/record.py ~/pi_rig/
```

**Software packages** (`ffmpeg`, `python3-picamera2`, ...) can't be copied this way. Install
them with `apt` while the Pi has internet (setup step 2).

---

## License

Copyright the authors. Licensed under the [Apache License, Version 2.0](LICENSE).
