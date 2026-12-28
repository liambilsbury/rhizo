#!/usr/bin/env python3
import argparse
import base64
import binascii
import contextlib
import errno
import fcntl
import functools
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import select
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
_CHECKOUT = os.path.isdir(os.path.join(_HERE, "..", "..", "androidd"))
BASE_DIR = os.path.normpath(os.path.join(_HERE, *(("..", "..") if _CHECKOUT else ("..",))))
LAUNCHER_DIR = os.path.join(BASE_DIR, "androidd") if _CHECKOUT else BASE_DIR
VAR_DIR = os.path.normpath(os.path.join(BASE_DIR, "..", "var")) if _CHECKOUT else BASE_DIR
SSH_KEY = os.path.join(VAR_DIR, "vm_key")

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)), LAUNCHER_DIR]
from sandbox import capabilities
_INSTANCE = os.environ.get("RHIZO_INSTANCE") or "0"
SSH_PORT = str(2222 + int(_INSTANCE) + int(os.environ.get("RHIZO_PORT_OFFSET") or "0"))
SSH_TARGET = "root@127.0.0.1"
def _pick_ssh_control_dir():
    """return a writable rhizo-ssh-<uid> directory"""
    for base in (os.environ.get("XDG_RUNTIME_DIR"), "/tmp"):
        if not base:
            continue
        cand = os.path.join(base, f"rhizo-ssh-{os.getuid()}")
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, f".writable.{os.getpid()}")
            with open(probe, "w"):
                pass
            os.unlink(probe)
        except OSError:
            continue
        return cand
    raise SystemExit(
        "[rhizo-appsync] no writable rhizo-ssh-<uid> directory under XDG_RUNTIME_DIR or "
        "/tmp")


_SSH_CONTROL_DIR = _pick_ssh_control_dir()
_SSH_CONTROL_SOCK = os.path.join(_SSH_CONTROL_DIR, f"cm{SSH_PORT}.sock")


@functools.lru_cache(maxsize=1)
def ssh_opts():
    """return the ssh and scp options"""
    if len(_SSH_CONTROL_SOCK) > 91:
        raise SystemExit(
            f"[rhizo-appsync] ControlPath {_SSH_CONTROL_SOCK!r} is "
            f"{len(_SSH_CONTROL_SOCK)} bytes, over 91 "
            f"bytes")
    os.makedirs(_SSH_CONTROL_DIR, exist_ok=True)
    return ["-i", SSH_KEY, "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3",
            "-o", "ControlMaster=auto", "-o", "ControlPersist=600",
            "-o", f"ControlPath={_SSH_CONTROL_SOCK}"]


GSI_GUEST = os.environ.get("RHIZO_GSI", "/srv/rhizo/gsi_system")
DATA_GUEST = "/run/rhizo/data"

_CACHE_DIR = "/var/cache/rhizo-appsync"
CACHE_PATH = (os.path.join(_CACHE_DIR, "cache.json") if os.path.isdir(_CACHE_DIR)
              else "/tmp/rhizo-appsync-cache.json")
CLAIMS_PATH = (os.path.join(_CACHE_DIR, "default-claims.json") if os.path.isdir(_CACHE_DIR)
               else "/tmp/rhizo-appsync-default-claims.json")

AAPT2_CANDIDATES = [
    "/usr/lib/rhizo/tools/aapt2",
    os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  *(("..", "..", "..", "var") if _CHECKOUT else ("..",)), "share", "aapt2")),
]
DENSITY_RANK = {"xxxhdpi": 6, "xxhdpi": 5, "xhdpi": 4, "hdpi": 3, "mdpi": 2, "ldpi": 1}
SCHEME_PROBES = ("http", "https", "mailto", "tel", "geo", "rhizo-test")
MIME_PROBES = ("application/pdf", "text/plain", "text/html", "image/png",
               "image/jpeg", "audio/mpeg", "video/mp4", "application/zip")
MIME_PROBE_URI = "file:///storage/emulated/0/probe"
COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+$")
CHOOSER_RE = re.compile(r"(ResolverActivity|ChooserActivity)$")
PKG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.]*$")

PUSH_BATCH_OK = "RHIZO_PUSH_BATCH_OK"

DEFAULT_PREFIX = "/usr/share"
STANDARD_ICON_SIZES = (16, 22, 24, 32, 36, 48, 64, 72, 96, 128, 192, 256, 512)
GENERIC_ICON = "rhizo"
GENERIC_ICON_SIZE = 256
ICON_GEN = (os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "tools", "build", "packaging", "deb", "gen-rhizo-icon.py"))
            if _CHECKOUT else
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "gen-rhizo-icon.py"))
APK_MIME = "application/vnd.android.package-archive"
APK_HANDLER = "rhizo-apk-installer.desktop"
APPSTREAM_KEY = "x-scheme-handler/appstream"
APPSTREAM_HANDLER = "rhizo-appstream.desktop"

PROBE_SOCK = "/run/rhizo/data/local/tmp/rhizo-probe.sock"
PROBE_CLIENT_GUEST_CANDIDATES = (
    "/root/share/rhizo-probe-client",
    "/root/share/probe-client.py",
    "/usr/lib/rhizo/rhizo-probe-client",
    "/usr/lib/rhizo/probe-client.py",
)

QUERY_ACTIVITIES_CMD = (
    "cmd package query-activities --brief -a android.intent.action.MAIN "
    "-c android.intent.category.LAUNCHER"
)
HIDDEN_PACKAGES = {"com.android.inputmethod.latin", "org.chromium.webview_shell", "com.rhizo.desktop"}


def log(msg):
    """print msg to stderr with the [rhizo-appsync] tag"""
    print(f"[rhizo-appsync] {msg}", file=sys.stderr, flush=True)


SELINUX_MODE_FILE = "/run/rhizo-selinux-mode"
SELINUX_MODE_HELPER = "/usr/lib/rhizo/rhizo-selinux-mode"
ANDROIDD_ENV = "/etc/rhizo/androidd.env"
SELINUX_MODES = ("host", "namespace")


def configured_selinux_mode():
    """return the mode helper's configured SELinux mode"""
    helper = os.environ.get("RHIZO_SELINUX_MODE_HELPER", SELINUX_MODE_HELPER)
    env_file = os.environ.get("RHIZO_ANDROIDD_ENV", ANDROIDD_ENV)
    try:
        r = subprocess.run([helper, "--env-file", env_file, "--configured"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"the SELinux mode helper {helper} failed ({e})") from e
    mode = r.stdout.strip()
    if r.returncode != 0 or mode not in SELINUX_MODES:
        raise RuntimeError(f"the SELinux mode helper {helper} exited {r.returncode} with {mode!r} ({r.stderr.strip()[:200]})")
    return mode


def read_selinux_mode():
    """return the recorded or configured SELinux mode"""
    path = os.environ.get("RHIZO_SELINUX_MODE_FILE", SELINUX_MODE_FILE)
    try:
        with open(path) as f:
            mode = f.read().rstrip("\n")
    except FileNotFoundError:
        mode = ""
    except OSError as e:
        raise RuntimeError(f"failed to read the SELinux mode file {path} ({e})") from e
    if not mode:
        return configured_selinux_mode()
    if mode not in SELINUX_MODES:
        raise RuntimeError(f"the SELinux mode file {path} is {mode!r}, expected host or namespace")
    return mode


def find_aapt2():
    """return the path of the aapt2 binary"""
    override = os.environ.get("RHIZO_AAPT2")
    if override:
        if not os.access(override, os.X_OK):
            log(f"RHIZO_AAPT2={override} is not an executable file")
            sys.exit(1)
        return override
    for c in AAPT2_CANDIDATES:
        if os.access(c, os.X_OK):
            return c
    log("no aapt2 at " + ", ".join(AAPT2_CANDIDATES)
        + " or RHIZO_AAPT2")
    sys.exit(1)


@functools.lru_cache(maxsize=1)
def icon_generator():
    """return the gen-rhizo-icon.py module, or None"""
    if not os.path.isfile(ICON_GEN):
        return None
    spec = importlib.util.spec_from_file_location("rhizo_gen_icon", ICON_GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _extract_rc_marker(out, marker):
    """return the text after marker on the first line that starts with marker, or None"""
    for line in out.splitlines():
        if line.startswith(marker):
            return line[len(marker):].strip()
    return None


def kde_mimeapps_path(prefix):
    """return the system kde-mimeapps.list path of a /usr/share prefix"""
    root = os.path.join(prefix, "..", "..") if prefix.rstrip("/").endswith("usr/share") else os.path.join(prefix, "..")
    return os.path.normpath(os.path.join(root, "etc", "xdg", "kde-mimeapps.list"))


# paths for system-wide desktop entries
class Dest:
    def __init__(self, prefix):
        """store prefix and the paths under prefix"""
        self.prefix = prefix
        self.applications = os.path.join(prefix, "applications")
        self.icons = os.path.join(prefix, "icons", "hicolor")
        self.mimeapps = os.path.join(self.applications, "mimeapps.list")
        self.metainfo = os.path.join(prefix, "metainfo")
        self.kde_mimeapps = kde_mimeapps_path(prefix)

    def entry(self, pkg):
        """return the path of a package's rhizo-<pkg>.desktop entry"""
        return os.path.join(self.applications, f"rhizo-{pkg}.desktop")

    def metainfo_file(self, pkg):
        """return the path of a package's AppStream metainfo"""
        return os.path.join(self.metainfo, f"rhizo-{pkg}.metainfo.xml")

    def icon(self, name, size):
        """return the hicolor path of icon name at size"""
        return os.path.join(self.icons, f"{size}x{size}", "apps", f"{name}.png")


PULL_CHUNK_BYTES = 8 << 20


class HostBackend:
    """command backend for the sandbox"""

    poll_s = 1.5

    def __init__(self, local, init_pid):
        """store whether to run locally and the sandbox's init pid"""
        self.local = local
        self.init_pid = init_pid
        self._aapt2 = None
        self._mode = None

    def aapt2(self):
        """return the aapt2 path, calling find_aapt2 while self._aapt2 is None"""
        if self._aapt2 is None:
            self._aapt2 = find_aapt2()
        return self._aapt2

    def host_run(self, cmd, timeout=30):
        """run cmd on the host and return the exit status and combined output"""
        if self.local:
            full = ["/bin/sh", "-c", cmd]
        else:
            full = ["ssh"] + ssh_opts() + ["-p", SSH_PORT, SSH_TARGET, cmd]
        r = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def host_sh(self, cmd, timeout=30):
        """run cmd on the host and return the combined output"""
        return self.host_run(cmd, timeout)[1]

    def selinux_mode(self):
        """return the SELinux mode of the command host"""
        if self._mode is None:
            self._mode = self._read_mode()
        return self._mode

    def _read_mode(self):
        """return read_selinux_mode() locally, or the guest SELinux mode over ssh"""
        if self.local:
            return read_selinux_mode()
        path = shlex.quote(SELINUX_MODE_FILE)
        helper = f"{shlex.quote(SELINUX_MODE_HELPER)} --env-file {shlex.quote(ANDROIDD_ENV)} --configured"
        cmd = (f"m=; if [ -e {path} ]; then m=$(cat {path}) || exit 1; fi; "
               f"if [ -z \"$m\" ]; then {helper}; else echo \"$m\"; fi")
        rc, out = self.host_run(cmd)
        if rc != 0 or out.strip() not in SELINUX_MODES:
            raise RuntimeError(f"failed to read the guest SELinux mode ({cmd!r} exited {rc}, output {out[:200]!r})")
        return out.strip()

    def android_sh(self, cmd, timeout=30):
        """run a command inside the sandbox"""
        if self.selinux_mode() == "namespace":
            return self.probe_sh(cmd, timeout)
        body = f"export PATH=/system/bin:/system/xbin:/vendor/bin; {cmd}"
        DONE = "RHIZO_SH_DONE="
        wrapped = (
            f"nsenter -a -t {self.init_pid} -- /system/bin/toybox runcon u:r:shell:s0 "
            f"/system/bin/sh -c '{body}; echo {DONE}$?'"
        )
        out = self.host_sh(wrapped, timeout=timeout)
        if out and DONE in out:
            return out[: out.rindex(DONE)].rstrip("\n")
        return self.probe_sh(cmd, timeout)

    def probe_sh(self, cmd, timeout=30):
        """run a command inside the sandbox through rhizo-probed"""
        body = f"export PATH=/system/bin:/system/xbin:/vendor/bin; {cmd}"
        escaped = body.replace("'", "'\\''")
        client = self.probe_client()
        probe_wrapped = f"{client} {PROBE_SOCK} {timeout} '{escaped}'"
        return self.host_sh(probe_wrapped, timeout=timeout + 5)

    def probe_client(self):
        """return the rhizo-probe-client path"""
        if getattr(self, "_probe_client", None):
            return self._probe_client
        tests = " || ".join(f'[ -r {p} ] && echo {p}' for p in PROBE_CLIENT_GUEST_CANDIDATES)
        found = (self.host_sh(f"{tests} || true", timeout=15) or "").strip().split("\n")[0].strip()
        if not found:
            raise RuntimeError(
                "no rhizo-probe-client on the guest at "
                + ", ".join(PROBE_CLIENT_GUEST_CANDIDATES))
        self._probe_client = found
        return found

    def pull_via_shell(self, sandbox_path, local_path, timeout=60):
        """copy a sandbox file through the shell"""
        size_out = self.android_sh(f"stat -c %s {sandbox_path}", timeout=timeout).strip()
        if not size_out.isdigit():
            return False, f"failed to read the size of {sandbox_path!r} ({size_out[:200]!r})"
        size = int(size_out)
        parts = []
        for index in range(-(-size // PULL_CHUNK_BYTES)):
            want = min(PULL_CHUNK_BYTES, size - index * PULL_CHUNK_BYTES)
            out = self.android_sh(
                f"dd if={sandbox_path} bs={PULL_CHUNK_BYTES} skip={index} count=1 2>/dev/null | base64",
                timeout=timeout)
            if not out or out.startswith("nsenter: failed to execute"):
                return False, (f"android_sh returned no base64 for {sandbox_path!r} "
                               f"chunk {index} ({out[:200]!r})")
            try:
                chunk = base64.b64decode("".join(out.split()), validate=True)
            except (binascii.Error, ValueError):
                return False, (
                    f"failed to decode base64 for {sandbox_path!r} chunk {index} "
                    f"(chars={len(out)} approx_bytes={len(out) * 3 // 4} "
                    f"start={out[:120]!r})")
            if len(chunk) != want:
                return False, (f"chunk {index} of {sandbox_path!r} decoded to {len(chunk)} bytes, "
                               f"expected {want}")
            parts.append(chunk)
        data = b"".join(parts)
        if len(data) < 1024 or data[:2] != b"PK":
            return False, f"decoded {len(data)} bytes for {sandbox_path!r}, under 1024 bytes or without a PK header ({data[:16]!r})"
        with open(local_path, "wb") as f:
            f.write(data)
        return True, None

    def pull(self, guest_path, local_path, timeout=60, sandbox_path=None):
        """copy a guest file to a local path"""
        if self.local:
            try:
                shutil.copyfile(guest_path, local_path)
                return True, None
            except OSError as e:
                copy_err = str(e)
            if self.init_pid is not None:
                return self.pull_via_shell(sandbox_path or guest_path, local_path, timeout=timeout)
            return False, f"shutil.copyfile({guest_path!r}) failed ({copy_err}) with init_pid None"
        _gsi_root = GSI_GUEST.rstrip("/") + "/"
        if sandbox_path and self.init_pid is not None and not guest_path.startswith(_gsi_root):
            return self.pull_via_shell(sandbox_path, local_path, timeout=timeout)
        full = ["scp", "-q"] + ssh_opts() + ["-P", SSH_PORT,
                                             f"{SSH_TARGET}:{guest_path}", local_path]
        r = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return True, None
        return False, f"scp {guest_path!r} failed with exit status {r.returncode} ({r.stderr.strip()[:200]})"

    def push(self, local_path, guest_path, timeout=60):
        """copy a local file to the guest"""
        if self.local:
            try:
                shutil.copyfile(local_path, guest_path)
                shutil.copymode(local_path, guest_path)
                return True
            except OSError as e:
                log(f"  failed to copy to {guest_path} ({e})")
                return False
        full = ["scp", "-q"] + ssh_opts() + ["-P", SSH_PORT, local_path,
                                             f"{SSH_TARGET}:{guest_path}"]
        r = subprocess.run(full, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0

    def push_batch(self, items, work, timeout=180):
        """write items to the guest"""
        if not items:
            return []
        dirs = sorted({os.path.dirname(p) for p, _ in items})
        if self.local:
            for d in dirs:
                os.makedirs(d, exist_ok=True)
            return [p for i, (p, data) in enumerate(items)
                    if put_file(self, work, f"{i}-{os.path.basename(p)}", data, p)]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for path, data in items:
                info = tarfile.TarInfo(os.path.relpath(path, "/"))
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
        cmd = (f"mkdir -p {' '.join(shlex.quote(d) for d in dirs)} && "
               f"base64 -d | tar -x --no-same-owner --no-same-permissions -C / -f - "
               f"&& echo {PUSH_BATCH_OK}")
        full = ["ssh"] + ssh_opts() + ["-p", SSH_PORT, SSH_TARGET, cmd]
        r = subprocess.run(full, input=base64.b64encode(buf.getvalue()),
                           capture_output=True, timeout=timeout)
        out = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "replace")
        if PUSH_BATCH_OK not in out:
            log(f"  failed to write {len(items)} files under {dirs} with exit status "
                f"{r.returncode} ({' '.join(out.split())[:200] or '<no output>'})")
            return []
        return [p for p, _ in items]

    def badging(self, local_apk):
        """run aapt2 dump badging on the APK"""
        try:
            proc = subprocess.run([self.aapt2(), "dump", "badging", local_apk],
                                  capture_output=True, text=True, timeout=30)
        except subprocess.SubprocessError as e:
            return 127, "", f"aapt2 dump badging failed ({e})"
        return proc.returncode, proc.stdout, proc.stderr

    def plasma_desktop(self):
        """return whether command -v plasmashell succeeds on the host"""
        return "RHIZO_PLASMA" in self.host_sh("command -v plasmashell >/dev/null 2>&1 && echo RHIZO_PLASMA")

    def refresh_desktop_db(self, app_dir):
        """rebuild mimeinfo.cache with update-desktop-database"""
        q = shlex.quote(app_dir)
        out = self.host_sh(
            f"if command -v update-desktop-database >/dev/null; then "
            f"update-desktop-database {q}; echo RHIZO_UDD_RC=$?; "
            f"else echo RHIZO_UDD_MISSING; fi")
        if "RHIZO_UDD_MISSING" in out:
            return False, ("command -v update-desktop-database "
                           "failed")
        rc = _extract_rc_marker(out, "RHIZO_UDD_RC=")
        if rc != "0":
            return False, f"update-desktop-database failed with exit status {rc} ({' '.join(out.split())[:200]})"
        return True, f"update-desktop-database rebuilt mimeinfo.cache in {app_dir}"

    def bump_icon_theme(self, theme_root):
        """touch theme_root and run gtk-update-icon-cache"""
        q = shlex.quote(theme_root)
        if self.local:
            os.utime(theme_root, None)
        else:
            self.host_sh(f"touch {q}")
        out = self.host_sh(
            f"if command -v gtk-update-icon-cache >/dev/null; then "
            f"gtk-update-icon-cache -f -t {q}; echo RHIZO_GUIC_RC=$?; "
            f"else echo RHIZO_GUIC_ABSENT; fi")
        if "RHIZO_GUIC_ABSENT" in out:
            return f"touched {theme_root}, no gtk-update-icon-cache in PATH"
        rc = _extract_rc_marker(out, "RHIZO_GUIC_RC=")
        if rc != "0":
            return f"touched {theme_root}, gtk-update-icon-cache failed with exit status {rc} ({' '.join(out.split())[:200]})"
        return f"touched {theme_root} and ran gtk-update-icon-cache"


def verdict_code(aapt2=None):
    """hash __file__, aapt2 and ICON_GEN"""
    h = hashlib.sha256()
    for part in (os.path.abspath(__file__), aapt2, ICON_GEN):
        h.update(b"\0" + (part or "").encode() + b"\0")
        try:
            with open(part, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
        except (OSError, TypeError):
            h.update(b"absent")
    return h.hexdigest()[:16]


def load_cache(path, fingerprint, prefix, code=None):
    """return the cache entries when fingerprint, code and prefix match, or {}"""
    code = verdict_code() if code is None else code
    try:
        with open(path) as fh:
            c = json.load(fh)
        if not isinstance(c.get("entries"), dict):
            log(f"cache {path} has no entries object")
        elif c.get("fingerprint") != fingerprint:
            log(f"cache {path} fingerprint {c.get('fingerprint')!r} "
                f"is not {fingerprint!r}")
        elif c.get("code") != code:
            log(f"cache {path} code {c.get('code')!r} "
                f"is not {code!r}")
        elif c.get("prefix") != prefix:
            log(f"cache {path} prefix {c.get('prefix')!r} "
                f"is not {prefix!r}")
        else:
            return c["entries"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"failed to read cache {path} ({e})")
    return {}


def save_cache(path, fingerprint, prefix, entries, code=None):
    """write the cache json"""
    code = verdict_code() if code is None else code
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"fingerprint": fingerprint, "code": code, "prefix": prefix, "entries": entries}, fh)
    os.replace(tmp, path)


def brief_components(raw):
    """return the pkg/activity pairs from query-activities output"""
    pairs = []
    for line in raw.splitlines():
        line = line.strip()
        if "/" not in line or line.startswith(("Activity #", "package:", "priority=")):
            continue
        pkg, sep, act = line.partition("/")
        if sep and pkg and act and " " not in line:
            pairs.append((pkg, act))
    return pairs


def disabled_activities(be, pkg):
    """return the disabled activities of a package"""
    out = be.android_sh(f"dumpsys package {pkg}")
    disabled = set()
    in_block = False
    for line in out.splitlines():
        if line.strip() == "disabledComponents:":
            in_block = True
            continue
        if in_block:
            s = line.strip()
            if not s.startswith(pkg):
                break
            disabled.add(s)
    return disabled


def stable_query_activities_raw(be, deadline_s=180, stable_rounds_needed=2):
    """return the stable query-activities output"""
    start = time.monotonic()
    prev_pkgs = None
    prev_missing = None
    raw = be.android_sh(QUERY_ACTIVITIES_CMD)
    stable_rounds = 0
    while time.monotonic() - start < deadline_s:
        third_party = be.android_sh("pm list packages -3")
        pkgs = {
            line.strip()[len("package:"):]
            for line in third_party.splitlines()
            if line.strip().startswith("package:")
        }
        raw = be.android_sh(QUERY_ACTIVITIES_CMD)
        if "Failure calling service" in raw or "Can't find service" in raw:
            log(f"  query-activities returned a service error ({raw.strip()!r})")
            stable_rounds = 0
            prev_pkgs = pkgs
            prev_missing = None
            time.sleep(be.poll_s)
            continue
        missing = sorted(p for p in pkgs if f"{p}/" not in raw)
        if pkgs == prev_pkgs and missing == prev_missing:
            stable_rounds += 1
            if stable_rounds >= stable_rounds_needed:
                if missing:
                    log(f"  {len(missing)} third-party packages ({missing}) "
                        f"have no launchable activity")
                return raw, True
        else:
            if stable_rounds:
                log("  pm list packages -3 or query-activities changed, stable_rounds=0")
            stable_rounds = 0
            if missing != prev_missing:
                log(f"  {len(missing)} third-party packages absent from query-activities ({missing})")
            elif pkgs != prev_pkgs:
                log(f"  pm list packages -3 changed ({sorted(prev_pkgs or [])} -> {sorted(pkgs)})")
        prev_pkgs = pkgs
        prev_missing = missing
        time.sleep(be.poll_s)
    log(f"  {deadline_s}s deadline passed without {stable_rounds_needed} consecutive equal query-activities outputs")
    return raw, False


def enumerate_launchable(be):
    """return the launchable activities of installed packages"""
    raw, stable = stable_query_activities_raw(be)
    pairs = brief_components(raw)
    by_pkg = {}
    for pkg, act in pairs:
        by_pkg.setdefault(pkg, disabled_activities(be, pkg))
    filtered = []
    for pkg, act in pairs:
        fq = pkg + act if act.startswith(".") else act
        if fq in by_pkg[pkg]:
            log(f"  drop {pkg}/{act} in the {pkg} disabledComponents ({fq})")
            continue
        filtered.append((pkg, act))
    return filtered, raw, stable


def pm_list(be, flag):
    """return the packages for a pm list flag"""
    raw = be.android_sh(("pm list packages " + flag).strip())
    if "Failure calling service" in raw or "Can't find service" in raw:
        log(f"  'pm list packages {flag}' returned a service error ({raw.strip()!r})")
        return None
    return {line.strip()[len("package:"):] for line in raw.splitlines()
            if line.strip().startswith("package:")}


def installed_packages(be):
    """return all packages and the third-party packages"""
    every = pm_list(be, "")
    if not every:
        log("  'pm list packages' printed no packages")
        return None, None
    third = pm_list(be, "-3")
    if third is None:
        return None, None
    return every, third


def query_handlers(be, probe_args):
    """return the packages for an intent"""
    raw = be.android_sh("cmd package query-activities --brief " + probe_args)
    return {pkg for pkg, _ in brief_components(raw)}


def resolve_winner(be, probe_args, label):
    """return the default package for an intent"""
    raw = be.android_sh("cmd package resolve-activity --brief " + probe_args)
    for line in raw.splitlines():
        line = line.strip()
        if not COMPONENT_RE.match(line):
            continue
        if CHOOSER_RE.search(line):
            log(f"  resolve-activity {label} returned a chooser ({line})")
            return None
        return line.split("/", 1)[0]
    return None


def scheme_probe_args(scheme):
    """return the am arguments that resolve a VIEW of a browsable scheme"""
    return (f"-a android.intent.action.VIEW "
            f"-c android.intent.category.BROWSABLE -d '{scheme}:'")


def mime_probe_args(mime):
    """return the am arguments that resolve a VIEW of a mime type"""
    return f"-a android.intent.action.VIEW -t {mime} -d '{MIME_PROBE_URI}'"


def desktop_value(text):
    """escape a value for a desktop entry"""
    return text.replace("\\", "\\\\").replace("\r", " ").replace("\n", " ")


def desktop_entry_text(label, icon_name, pkg, act, mime_types, third_party, plasma=False):
    """return the .desktop text for an app"""
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={desktop_value(label)}",
        f"Icon={icon_name}",
        f"Exec=rhizo launch {pkg} %u",
        f"StartupWMClass=rhizo-{pkg}",
        "StartupNotify=true",
    ]
    if mime_types:
        lines.append("MimeType=" + "".join(f"{m};" for m in mime_types))
    lines += [
        f"X-Rhizo-Package={pkg}",
        f"X-Rhizo-Activity={act}",
        "Categories=X-Rhizo;",
        "NoDisplay=" + ("false" if act else "true"),
    ]
    if third_party and not plasma:
        lines += ["Actions=Uninstall;", "",
                  "[Desktop Action Uninstall]",
                  "Name=Uninstall",
                  "Icon=edit-delete",
                  f"Exec=rhizo app remove {pkg}"]
    return "\n".join(lines) + "\n"


def metainfo_text(label, pkg):
    """return the AppStream metainfo of an app's entry"""
    name = label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<component type="desktop-application">\n'
            f"  <id>rhizo-{pkg}</id>\n"
            f"  <name>{name}</name>\n"
            "  <summary>Android app</summary>\n"
            "  <metadata_license>FSFAP</metadata_license>\n"
            f'  <launchable type="desktop-id">rhizo-{pkg}.desktop</launchable>\n'
            "</component>\n")


def host_defaults(winners, synthesized, policy, log):
    """return the .apk default and each resolver winner's entry"""
    defaults = {APK_MIME: APK_HANDLER}
    if not policy.allows("desktop.default_handler"):
        if winners:
            log(f"  desktop.default_handler is off, {len(winners)} resolver "
                f"winners without a host default")
        return defaults
    for key in sorted(winners):
        winner = winners[key]
        if winner in synthesized:
            defaults[key] = f"rhizo-{winner}.desktop"
        else:
            log(f"  {key} resolver winner {winner} has no synthesized entry")
    return {k: defaults[k] for k in sorted(defaults)}


def merge_mimeapps(existing_text, defaults, ours=()):
    """merge defaults into a mimeapps.list text"""
    lines = existing_text.splitlines() if existing_text else []
    out = []
    section = None
    handled = set()
    have_default_section = False

    def flush_missing():
        """append each default missing from handled to out"""
        for mt, desktop in defaults.items():
            if mt not in handled:
                out.append(f"{mt}={desktop}")
                handled.add(mt)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section == "Default Applications":
                flush_missing()
            section = stripped[1:-1]
            if section == "Default Applications":
                have_default_section = True
            out.append(line)
            continue
        if section == "Default Applications" and "=" in stripped and not stripped.startswith("#"):
            key, _, value = stripped.partition("=")
            key = key.strip()
            if key in defaults:
                out.append(f"{key}={defaults[key]}")
                handled.add(key)
                continue
            parts = [p.strip() for p in value.split(";") if p.strip()]
            rest = [p for p in parts if p not in ours]
            if len(rest) != len(parts):
                if rest:
                    out.append(f"{key}=" + ";".join(rest) + (";" if value.rstrip().endswith(";") else ""))
                continue
        out.append(line)

    if section == "Default Applications":
        flush_missing()
    if not have_default_section:
        if out and out[-1].strip():
            out.append("")
        out.append("[Default Applications]")
        flush_missing()

    return "\n".join(out) + "\n"


def strip_mimeapps_entries(text, desktop_names):
    """return text without the desktop_names values, and the dropped lines"""
    kept, dropped = [], []
    for line in text.splitlines():
        s = line.strip()
        if "=" in s and not s.startswith(("#", "[")):
            key, _, value = s.partition("=")
            parts = [p for p in value.split(";") if p.strip()]
            rest = [p for p in parts if p.strip() not in desktop_names]
            if len(rest) != len(parts):
                dropped.append(s)
                if rest:
                    kept.append(f"{key}=" + ";".join(rest) + ";")
                continue
        kept.append(line)
    return ("\n".join(kept) + "\n" if kept else ""), dropped


def png_square_size(data):
    """return the pixel size from a PNG header"""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None, "not a PNG (no IHDR at byte 12)"
    width, height = struct.unpack(">II", data[16:24])
    if width != height:
        return None, f"{width}x{height} is not square"
    if width == 0:
        return None, "IHDR width is 0"
    return width, None


def hicolor_size(pixels):
    """return the largest STANDARD_ICON_SIZES value at or below pixels"""
    fit = [s for s in STANDARD_ICON_SIZES if s <= pixels]
    return max(fit) if fit else None


def density_of(name):
    """return the DENSITY_RANK of the first density in name, or 0"""
    for d, rank in DENSITY_RANK.items():
        if d in name:
            return rank
    return 0


def decode_png_rgba(data):
    """decode an 8-bit RGB or RGBA PNG"""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, w, h, bpp = 8, b"", None, 0, 4
    while pos + 8 <= len(data):
        length, tag = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 6) or interlace:
                return None
            bpp = 4 if ctype == 6 else 3
        elif tag == b"IDAT":
            idat += body
        pos += 12 + length
    if w is None:
        return None
    raw, stride, rows, prev = zlib.decompress(idat), w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 0xFF
            elif f == 2:
                line[i] = (line[i] + b) & 0xFF
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else (b if pb <= pc else c))) & 0xFF
        prev = line
        rows.append(bytes(line) if bpp == 4
                    else b"".join(bytes(line[i:i + 3]) + b"\xff" for i in range(0, stride, 3)))
    return w, h, rows


def fill_icon(data, fill=0.92):
    """scale an icon's visible content up to fill the square"""
    try:
        decoded = decode_png_rgba(data)
    except (zlib.error, struct.error, IndexError, ValueError):
        return data
    gen = icon_generator()
    if decoded is None or gen is None:
        return data
    w, h, rows = decoded
    if w != h:
        return data
    ys = [y for y, row in enumerate(rows) if any(row[4 * x + 3] > 8 for x in range(w))]
    xs = [x for x in range(w) if any(row[4 * x + 3] > 8 for row in rows)]
    if not xs or not ys:
        return data
    left, right, top, bottom = min(xs), max(xs) + 1, min(ys), max(ys) + 1
    side = max(right - left, bottom - top)
    if side >= fill * w:
        return data
    scale = side / (fill * w)
    cx, cy = (left + right) / 2.0, (top + bottom) / 2.0
    out = []
    for y in range(h):
        sy = int(cy + (y - h / 2.0 + 0.5) * scale)
        line = bytearray()
        for x in range(w):
            sx = int(cx + (x - w / 2.0 + 0.5) * scale)
            line += rows[sy][4 * sx:4 * sx + 4] if 0 <= sx < w and 0 <= sy < h else b"\x00\x00\x00\x00"
        out.append(bytes(line))
    return gen.encode_png(w, h, out)


ADAPTIVE_FALLBACK_BG = (26, 115, 232, 255)

ANDROID_ICON_URI = "content://com.rhizo.home.icons/{pkg}?size={px}"
ANDROID_ICON_PX = 256


def android_icon(be, pkg, px=ANDROID_ICON_PX):
    """return RhizoHome's PNG of a package's icon, or the reason"""
    uri = ANDROID_ICON_URI.format(pkg=pkg, px=px)
    out = be.android_sh(f"content read --uri '{uri}' | base64", timeout=30) or ""
    try:
        data = base64.b64decode("".join(out.split()), validate=True)
    except (binascii.Error, ValueError):
        return None, f"content read {uri} returned no base64 ({' '.join(out.split())[:160]!r})"
    pixels, reason = png_square_size(data)
    if pixels != px:
        return None, f"content read {uri} returned no {px}px PNG ({reason or f'{pixels}px'})"
    return data, None


def adaptive_layers(be, apk_path, badging_text):
    """return the layers of an adaptive launcher icon"""
    path = ""
    for line in badging_text.splitlines():
        if line.startswith("application:") and "icon='" in line:
            path = line.split("icon='", 1)[1].split("'", 1)[0]
    if not path.endswith(".xml"):
        return None
    try:
        tree = subprocess.run([be.aapt2(), "dump", "xmltree", "--file", path, apk_path],
                              capture_output=True, text=True, timeout=30).stdout
        res = subprocess.run([be.aapt2(), "dump", "resources", apk_path],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, TypeError, subprocess.SubprocessError):
        return None
    if "E: adaptive-icon" not in tree:
        return None
    refs = {}
    for layer in ("background", "foreground"):
        m = re.search(r"E: %s.*?drawable\(0x01010199\)=@0x([0-9a-f]{8})" % layer, tree, re.S)
        if not m:
            return None
        refs[layer] = m.group(1)
    bg = re.search(r"resource 0x%s color/\S+\n\s+\(\) (#[0-9a-f]{8}|@0x[0-9a-f]{8})" % refs["background"], res)
    if not bg:
        return None
    v = bg.group(1)
    color = ADAPTIVE_FALLBACK_BG if v.startswith("@") else tuple(int(v[i:i + 2], 16) for i in (3, 5, 7, 1))
    block = re.search(r"resource 0x%s \S+\n((?:\s+\(.*\n)+)" % refs["foreground"], res)
    if not block:
        return None
    pngs = re.findall(r"\(file\) (\S+\.png) type=PNG", block.group(1))
    if not pngs:
        return None
    with zipfile.ZipFile(apk_path) as z:
        return color, [(n, z.read(n)) for n in pngs]


def compose_adaptive(fg_data, bg):
    """draw the adaptive icon fg_data over bg in the launcher circle mask"""
    try:
        decoded = decode_png_rgba(fg_data)
    except (zlib.error, struct.error, IndexError, ValueError):
        return None
    gen = icon_generator()
    if decoded is None or gen is None or decoded[0] != decoded[1]:
        return None
    n, _, rows = decoded
    r, inset, span = n / 2.0, 18.0 / 108.0, 72.0 / 108.0
    out = []
    for y in range(n):
        line = bytearray()
        for x in range(n):
            cov = max(0.0, min(1.0, r - math.hypot(x + 0.5 - r, y + 0.5 - r) + 0.5))
            if cov <= 0.0:
                line += b"\x00\x00\x00\x00"
                continue
            sx = min(n - 1, int((inset + (x + 0.5) / n * span) * n))
            sy = min(n - 1, int((inset + (y + 0.5) / n * span) * n))
            fr, fg, fb, fa = rows[sy][4 * sx:4 * sx + 4]
            a = fa / 255.0
            line += bytes((round(fr * a + bg[0] * (1 - a)), round(fg * a + bg[1] * (1 - a)),
                           round(fb * a + bg[2] * (1 - a)), round(255 * cov)))
        out.append(bytes(line))
    return gen.encode_png(n, n, out)


def collect_icon_rasters(apk_path, badging_text):
    """return the APK icon PNGs per size"""
    icon_lines = []
    for line in badging_text.splitlines():
        if line.startswith("application-icon-"):
            try:
                dpi = int(line.split("application-icon-", 1)[1].split(":", 1)[0])
            except ValueError:
                continue
            path = line.split(":", 1)[1].strip().strip("'")
            icon_lines.append((dpi, path))
    icon_lines.sort(reverse=True)

    if not icon_lines:
        for line in badging_text.splitlines():
            if line.startswith("application:") and "icon='" in line:
                path = line.split("icon='", 1)[1].split("'", 1)[0]
                if path:
                    icon_lines = [(0, path)]
        if not icon_lines:
            return {}, ["no application-icon line in badging output"]

    notes = []
    chosen = {}
    with zipfile.ZipFile(apk_path) as z:
        names = set(z.namelist())
        candidates = []
        for dpi, path in icon_lines:
            if path.endswith(".png") and path in names:
                candidates.append(path)
                continue
            base = os.path.splitext(os.path.basename(path))[0]
            same_base = sorted(n for n in names
                               if n.endswith(f"/{base}.png") and ("mipmap" in n or "drawable" in n))
            if not same_base:
                notes.append(f"'{path}' has no PNG in the APK")
            candidates.extend(same_base)

        seen = set()
        for name in candidates:
            if name in seen:
                continue
            seen.add(name)
            data = fill_icon(z.read(name))
            pixels, reason = png_square_size(data)
            if pixels is None:
                notes.append(f"refused {name} ({reason})")
                continue
            size = hicolor_size(pixels)
            if size is None:
                notes.append(f"refused {name} at {pixels}px below the smallest STANDARD_ICON_SIZES")
                continue
            rank = (density_of(name), pixels)
            if size in chosen and chosen[size][0] >= rank:
                continue
            chosen[size] = (rank, data, name)

    if chosen:
        notes.insert(0, "; ".join(f"{s}x{s} from {chosen[s][2]}" for s in sorted(chosen)))
    return {s: (data, name) for s, (_, data, name) in chosen.items()}, notes


@contextlib.contextmanager
def mimeapps_lock(be, dest):
    """lock the applications directory with flock"""
    if not be.local or not os.path.isdir(dest.applications):
        yield
        return
    fd = os.open(dest.applications, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load_claims(path, prefix):
    """return the recorded mimeapps claims for a prefix"""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict) or data.get("prefix") != prefix:
        return {}
    claims = data.get("claims")
    return claims if isinstance(claims, dict) else {}


def save_claims(path, prefix, claims):
    """write the claims json"""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"prefix": prefix, "claims": claims}, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def write_defaults(be, dest, work, defaults, ours, claims_path, probed_at):
    """merge defaults into mimeapps.list"""
    with mimeapps_lock(be, dest):
        claims = load_claims(claims_path, dest.prefix)
        newer = {k: c["desktop"] for k, c in claims.items()
                 if isinstance(c, dict) and c.get("t", 0) > probed_at
                 and k in defaults and c.get("desktop") != defaults[k]}
        for k, v in sorted(newer.items()):
            log(f"  {k}={v} has a claim newer than probed_at")
        mine = {k: v for k, v in defaults.items() if k not in newer}
        existing, read_ok = read_mimeapps(be, dest)
        if not read_ok:
            return False
        keep_ours = set(ours) - set(newer.values())
        if not write_mimeapps(be, dest, work, merge_mimeapps(existing, mine, keep_ours)):
            log(f"  failed to write {dest.mimeapps}")
            return False
        for k, v in mine.items():
            claims[k] = {"desktop": v, "t": probed_at}
        try:
            save_claims(claims_path, dest.prefix, claims)
        except OSError as e:
            log(f"  failed to write {claims_path} ({e})")
            return False
    log(f"  {dest.mimeapps} defaults={mine}")
    return True


def read_mimeapps(be, dest):
    """read mimeapps.list and create the mimeapps.list directory"""
    return read_list(be, dest.mimeapps)


def read_list(be, path):
    """read the mimeapps-style list at path and create the parent directory"""
    q = shlex.quote(path)
    out = be.host_sh(f"mkdir -p {shlex.quote(os.path.dirname(path))}; "
                     f"if [ -f {q} ]; then printf RHIZO_MIMEAPPS_BEGIN; cat {q}; "
                     f"else printf RHIZO_MIMEAPPS_ABSENT; fi")
    if "RHIZO_MIMEAPPS_BEGIN" in out:
        return out.split("RHIZO_MIMEAPPS_BEGIN", 1)[1], True
    if "RHIZO_MIMEAPPS_ABSENT" in out:
        return "", True
    log(f"  no RHIZO_MIMEAPPS marker in the output for {path} ({out[:200]!r})")
    return "", False


def default_handlers(text, key):
    """return a key's handlers in a mimeapps-style list's Default Applications"""
    section = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
        elif section == "Default Applications" and s.partition("=")[0].strip() == key:
            return [v.strip() for v in s.partition("=")[2].split(";") if v.strip()]
    return []


def claim_appstream_handler(be, dest, work):
    """put rhizo's appstream:// handler first in kde-mimeapps.list"""
    with mimeapps_lock(be, dest):
        existing, ok = read_list(be, dest.kde_mimeapps)
        if not ok:
            return False
        current = default_handlers(existing, APPSTREAM_KEY)
        want = [APPSTREAM_HANDLER] + [h for h in current if h != APPSTREAM_HANDLER]
        if want == current:
            return True
        text = merge_mimeapps(existing, {APPSTREAM_KEY: ";".join(want) + ";"})
        if not put_file(be, work, "kde-mimeapps.list", text.encode(), dest.kde_mimeapps):
            log(f"  failed to write {dest.kde_mimeapps}")
            return False
    log(f"  {dest.kde_mimeapps} {APPSTREAM_KEY}={';'.join(want)}")
    return True


def put_file(be, work, name, data, guest_path):
    """write data to work/name and push work/name to guest_path"""
    local = os.path.join(work, name)
    with open(local, "wb") as fh:
        fh.write(data)
    os.chmod(local, 0o644)
    return be.push(local, guest_path)


def write_mimeapps(be, dest, work, text):
    """write text to dest.mimeapps with put_file"""
    return put_file(be, work, "mimeapps.list", text.encode(), dest.mimeapps)


def ensure_generic_icon(be, dest, work):
    """write the generic icon file"""
    target = dest.icon(GENERIC_ICON, GENERIC_ICON_SIZE)
    probe = be.host_sh(f"mkdir -p {shlex.quote(os.path.dirname(target))}; "
                       f"if [ -f {shlex.quote(target)} ]; then echo RHIZO_ICON_PRESENT; fi")
    if "RHIZO_ICON_PRESENT" in probe:
        return True
    gen = icon_generator()
    if gen is None:
        log(f"  {target} does not exist and {ICON_GEN} "
            f"does not exist")
        return False
    if put_file(be, work, "rhizo.png", gen.mark_png(), target):
        log(f"  wrote the generic icon {target}")
        return True
    log(f"  failed to write the generic icon {target}")
    return False


def seed_apk_default(be, dest, work):
    """write the .apk default into mimeapps.list"""
    existing, ok = read_mimeapps(be, dest)
    if not ok:
        return False
    text = merge_mimeapps(existing, {APK_MIME: APK_HANDLER})
    if write_mimeapps(be, dest, work, text):
        log(f"  {dest.mimeapps} {APK_MIME}={APK_HANDLER}")
        return True
    log(f"  failed to write {dest.mimeapps}")
    return False


def reconcile_only(be, dest):
    """remove the desktop entries of packages absent from pm list packages"""
    every, _ = installed_packages(be)
    if every is None:
        log("failed to read pm list packages")
        return 0
    with tempfile.TemporaryDirectory() as work:
        removed = reconcile_entries(be, dest, every, True, work)
    if removed:
        ok, detail = be.refresh_desktop_db(dest.applications)
        log("  " + detail if detail else "  desktop database refreshed")
        log("  " + be.bump_icon_theme(dest.icons))
        if not ok:
            return 1
    log("removed %d packages" % len(removed))
    return 0


def reconcile_entries(be, dest, live_pkgs, stable, work):
    """remove the desktop entries of packages absent from live_pkgs or in HIDDEN_PACKAGES"""
    if not stable:
        log("  stable is false, nothing removed")
        return []
    if not live_pkgs:
        log("  live_pkgs is empty, nothing removed")
        return []
    listing = be.host_sh(
        f"for f in {shlex.quote(dest.applications)}/rhizo-*.desktop; do "
        "[ -f \"$f\" ] || continue; "
        "printf '%s\\t%s\\n' \"$f\" \"$(sed -n 's/^X-Rhizo-Package=//p' \"$f\" | head -1)\"; "
        "done")
    removed_pkgs, unmarked = {}, 0
    for line in listing.splitlines():
        path, tab, pkg = line.partition("\t")
        if not tab or not path.endswith(".desktop"):
            continue
        pkg = pkg.strip()
        if not pkg:
            unmarked += 1
            continue
        if not PKG_RE.match(pkg):
            log(f"  {path} X-Rhizo-Package={pkg!r} does not match PKG_RE")
            continue
        if pkg not in live_pkgs or pkg in HIDDEN_PACKAGES:
            removed_pkgs[pkg] = path
    if unmarked:
        log(f"  {unmarked} rhizo-*.desktop files without X-Rhizo-Package=")
    if not removed_pkgs:
        return []

    globs = " ".join(f"{shlex.quote(path)} {shlex.quote(dest.metainfo_file(pkg))} "
                     f"{shlex.quote(dest.icons)}/*/apps/rhizo-{pkg}.png"
                     for pkg, path in sorted(removed_pkgs.items()))
    removed_files = be.host_sh(f"for f in {globs}; do [ -f \"$f\" ] || continue; "
                               "rm -f \"$f\" && printf '%s\\n' \"$f\"; done")
    for path in removed_files.splitlines():
        if path.strip():
            log(f"  removed {path.strip()}")

    names = {f"rhizo-{pkg}.desktop" for pkg in removed_pkgs}
    with mimeapps_lock(be, dest):
        existing, ok = read_mimeapps(be, dest)
        if not ok:
            log(f"  read_mimeapps failed with {sorted(names)} in {dest.mimeapps}")
            return sorted(removed_pkgs)
        text, dropped = strip_mimeapps_entries(existing, names)
        if dropped:
            if write_mimeapps(be, dest, work, text):
                for line in dropped:
                    log(f"  removed {dest.mimeapps} line {line!r}")
            else:
                log(f"  failed to write {dest.mimeapps} without {sorted(names)}")
    return sorted(removed_pkgs)


def resolve_apk_all(be):
    """return the APK path of each installed package"""
    out = {}
    raw = be.android_sh("pm list packages -f")
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("package:") or "=" not in line:
            continue
        body = line[len("package:"):]
        path, _, pkg = body.rpartition("=")
        if path and pkg:
            out[pkg] = path
    return out


def resolve_apk(be, pkg):
    """return the device path of a package's APK"""
    raw = be.android_sh(f"pm path {pkg}")
    for _ in range(5):
        if "Can't find service: package" not in raw:
            break
        time.sleep(1)
        raw = be.android_sh(f"pm path {pkg}")
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            return line[len("package:"):], None
    return None, f"pm path returned no APK path ({raw.strip()!r})"


def apk_candidates(devpath):
    """return the candidate paths of an APK"""
    candidates = []
    if devpath.startswith("/data/"):
        candidates.append(DATA_GUEST + devpath[len("/data"):])
    candidates.append(GSI_GUEST + devpath)
    if devpath.startswith("/system/"):
        candidates.append(GSI_GUEST + devpath[len("/system"):])
    return candidates


APPLICATION_LABEL_RE = re.compile(r"^application: label='(.*)' icon='[^']*'")


def badging_label(badging):
    """return the app label from badging output"""
    for line in badging.splitlines():
        if line.startswith("application-label:"):
            return line.split("application-label:", 1)[1].strip().strip("'")
    for line in badging.splitlines():
        m = APPLICATION_LABEL_RE.match(line)
        if m and m.group(1):
            return m.group(1)
    return None


def probe_mime_associations(be):
    """query the resolver for each SCHEME_PROBES and MIME_PROBES type"""
    handlers, winners = {}, {}
    for scheme in SCHEME_PROBES:
        key = f"x-scheme-handler/{scheme}"
        handlers[key] = query_handlers(be, scheme_probe_args(scheme))
        winner = resolve_winner(be, scheme_probe_args(scheme), scheme)
        if winner:
            winners[key] = winner
        elif not handlers[key]:
            log(f"  no Android app resolves scheme {scheme}")
    for mime in MIME_PROBES:
        handlers[mime] = query_handlers(be, mime_probe_args(mime))
        winner = resolve_winner(be, mime_probe_args(mime), mime)
        if winner:
            winners[mime] = winner
        elif not handlers[mime]:
            log(f"  no Android app resolves type {mime}")
    log(f"  resolver returned handlers for {sorted(k for k, v in handlers.items() if v)}")
    return handlers, winners


def mime_types_for(pkg, handlers):
    """return the MimeType list for a package"""
    schemes = sorted(k for k, v in handlers.items()
                     if k.startswith("x-scheme-handler/") and pkg in v)
    content = sorted(k for k, v in handlers.items()
                     if not k.startswith("x-scheme-handler/") and pkg in v)
    return schemes + content


def synthesize_entry(be, dest, work, pkg, act, mime_types, is_third_party, devpath, cache, plasma=False):
    """write the desktop entry, icons and, on plasma, metainfo"""
    cached = cache.get(pkg)
    if cached and cached.get("devpath") == devpath and cached.get("activity") == act:
        if cached.get("result") == "skip":
            log(f"  skip {pkg} ({cached.get('reason')}, cached verdict)")
            return None, True
        entry = cached.get("app") or {}
        wanted = [entry.get("desktop_guest_path", "")]
        wanted += [dest.icon(f"rhizo-{pkg}", s) for s in entry.get("icon_sizes", [])]
        wanted += [dest.metainfo_file(pkg)] if plasma and act else []
        probe = "".join(f"[ -e {shlex.quote(p)} ] && " for p in wanted if p)
        present = bool(wanted[0]) and "RHIZO_PRESENT" in be.host_sh(probe + "echo RHIZO_PRESENT")
        unchanged = (entry.get("mime_types") == mime_types
                     and entry.get("third_party") == is_third_party
                     and entry.get("plasma", False) == plasma)
        if cached.get("result") == "ok" and present and unchanged:
            log(f"  reused rhizo-{pkg}.desktop from the cached verdict")
            return entry, True

    local_apk = os.path.join(work, f"{pkg}.apk")
    guest_apk_path = None
    pull_fail_reasons = []
    for cand in apk_candidates(devpath):
        ok, reason = be.pull(cand, local_apk, sandbox_path=devpath)
        if ok:
            guest_apk_path = cand
            break
        pull_fail_reasons.append(f"{cand} -> {reason}")
    if guest_apk_path is None:
        log(f"  skip {pkg}, failed to pull an APK from " + "; ".join(pull_fail_reasons))
        return None, False

    rc, badging, stderr = be.badging(local_apk)
    if rc != 0:
        try:
            st = os.stat(local_apk)
            with open(local_apk, "rb") as fh:
                magic = fh.read(4)
            shape = f"{st.st_size}B magic={magic!r}"
        except OSError as e:
            shape = f"os.stat failed ({e})"
        reason = (f"aapt2 dump badging failed with exit status {rc} on the pulled APK "
                  f"({shape}) ({' '.join(stderr.split())[:300] or '<no stderr>'})")
        log(f"  skip {pkg} ({reason})")
        return None, False

    label = badging_label(badging)
    if not label:
        reason = (f"aapt2 dump badging returned 0 without an "
                  f"application-label: line ({len(badging.splitlines())} lines)")
        log(f"  skip {pkg} ({reason})")
        cache[pkg] = {"devpath": devpath, "activity": act, "result": "skip", "reason": reason}
        return None, False

    drawn, not_drawn = android_icon(be, pkg)
    if drawn is not None:
        rasters = {hicolor_size(ANDROID_ICON_PX): (drawn, "Android's launcher")}
        icon_notes = [f"{ANDROID_ICON_PX}x{ANDROID_ICON_PX} drawn by Android's launcher"]
        layers = None
    else:
        rasters, icon_notes = collect_icon_rasters(local_apk, badging)
        icon_notes.insert(0, not_drawn)
        layers = adaptive_layers(be, local_apk, badging)
    if layers:
        composed = {}
        for name, fg in layers[1]:
            out = compose_adaptive(fg, layers[0])
            px = png_square_size(out)[0] if out else None
            size = hicolor_size(px) if px else None
            if size and (size not in composed or px > composed[size][2]):
                composed[size] = (out, "adaptive " + name, px)
        if composed:
            rasters = {s: (out, name) for s, (out, name, _) in composed.items()}
            icon_notes.append("composited the adaptive icon at " + ", ".join(f"{s}x{s}" for s in sorted(composed)))
    icon_sizes = []
    if rasters:
        sizes = sorted(rasters)
        targets = [(dest.icon(f"rhizo-{pkg}", s), rasters[s][0]) for s in sizes]
        written = set(be.push_batch(targets, work))
        for size, (target, _) in zip(sizes, targets):
            if target in written:
                icon_sizes.append(size)
            else:
                icon_notes.append(
                    f"failed to write {target} (from {rasters[size][1]})")
    unused = [dest.icon(f"rhizo-{pkg}", s) for s in STANDARD_ICON_SIZES if s not in icon_sizes]
    be.host_sh("rm -f -- " + " ".join(shlex.quote(p) for p in unused))
    icon_name = f"rhizo-{pkg}" if icon_sizes else GENERIC_ICON
    icon_note = "; ".join(icon_notes)

    text = desktop_entry_text(label, icon_name, pkg, act, mime_types, is_third_party, plasma)
    entry_path = dest.entry(pkg)
    if not put_file(be, work, f"rhizo-{pkg}.desktop", text.encode(), entry_path):
        log(f"  skip {pkg}, failed to write {entry_path}")
        return None, False
    meta_path = dest.metainfo_file(pkg)
    if plasma and act:
        be.host_sh(f"mkdir -p {shlex.quote(dest.metainfo)}")
        if not put_file(be, work, f"rhizo-{pkg}.metainfo.xml", metainfo_text(label, pkg).encode(), meta_path):
            log(f"  failed to write {meta_path} for {pkg}")
    else:
        be.host_sh("rm -f -- " + shlex.quote(meta_path))

    log(f"  synthesized {entry_path} Name='{label}' Icon={icon_name} "
        f"mime={mime_types or 'none'} third_party={int(is_third_party)} "
        f"no_display={int(not act)} icons={icon_sizes or 'none'} ({icon_note})")

    entry = {
        "package": pkg,
        "activity": act,
        "label": label,
        "label_source": "aapt2 dump badging application-label",
        "apk_device_path": devpath,
        "apk_guest_path": guest_apk_path,
        "icon_name": icon_name,
        "icon_sizes": icon_sizes,
        "icon_guest_path": dest.icon(f"rhizo-{pkg}", max(icon_sizes)) if icon_sizes else "",
        "icon_note": icon_note,
        "desktop_guest_path": entry_path,
        "mime_types": mime_types,
        "third_party": is_third_party,
        "no_display": not act,
        "plasma": plasma,
    }
    cache[pkg] = {"devpath": devpath, "activity": act, "result": "ok", "app": entry}
    return entry, False

def sync_apps(be, dest, manifest_path, min_apps, cache_path=CACHE_PATH, claims_path=CLAIMS_PATH):
    """write desktop entries for the installed packages"""
    log(f"aapt2={be.aapt2()} local={be.local} prefix={dest.prefix}")
    failures = 0

    fingerprint = be.android_sh("getprop ro.build.fingerprint").strip()
    code = verdict_code(be.aapt2())
    cache = load_cache(cache_path, fingerprint, dest.prefix, code=code) if fingerprint else {}
    cache_hits = 0
    log(f"fingerprint {fingerprint!r} has {len(cache)} cached package verdicts")

    pairs, raw, stable = enumerate_launchable(be)
    log(f"query-activities output\n{raw}")
    pairs = [p for p in pairs if p[0] not in HIDDEN_PACKAGES]
    if not pairs:
        log("no launchable pkg/activity pairs in query-activities")
        return {}, False
    if not stable:
        log("query-activities output did not stabilize")
        failures += 1
    log(f"{len(pairs)} launchable activities {pairs}")

    apk_paths = resolve_apk_all(be)
    log(f"  pm list packages -f returned {len(apk_paths)} APK paths")

    every_pkg, third_party = installed_packages(be)
    probed_at = time.time()
    handlers, winners = probe_mime_associations(be)

    launchable = {pkg for pkg, _ in pairs}
    handler_only = set()
    for key, pkgs in handlers.items():
        for pkg in pkgs:
            if pkg in launchable or pkg in HIDDEN_PACKAGES:
                continue
            if every_pkg is not None and pkg not in every_pkg:
                log(f"  {key} resolver returned {pkg}, absent from pm list packages")
                continue
            handler_only.add(pkg)
    if handler_only:
        log(f"  handler-only packages without a launcher activity {sorted(handler_only)}")
    targets = list(pairs) + [(pkg, "") for pkg in sorted(handler_only)]

    if third_party is None:
        log("  installed_packages failed")

    apps = []
    plasma = be.plasma_desktop()
    log(f"  plasmashell {'found' if plasma else 'not found'}, entries "
        f"{'without Actions=Uninstall' if plasma else 'with Actions=Uninstall'}")
    with tempfile.TemporaryDirectory() as work:
        be.host_sh(f"mkdir -p {shlex.quote(dest.applications)}")
        for pkg, act in targets:
            mime_types = mime_types_for(pkg, handlers)
            is_third_party = bool(third_party) and pkg in third_party
            devpath = apk_paths.get(pkg)
            reason = None
            if not devpath:
                devpath, reason = resolve_apk(be, pkg)
            if not devpath:
                log(f"  skip {pkg} ({reason})")
                continue

            entry, from_cache = synthesize_entry(be, dest, work, pkg, act, mime_types,
                                                 is_third_party, devpath, cache, plasma)
            cache_hits += 1 if from_cache else 0
            if entry is not None:
                apps.append(entry)

        failures += 0 if ensure_generic_icon(be, dest, work) else 1

        synthesized = {a["package"] for a in apps}
        defaults = host_defaults(winners, synthesized,
                                 capabilities.policy_or_deny(log=log), log)
        if not write_defaults(be, dest, work, defaults, {f"rhizo-{p}.desktop" for p in synthesized},
                              claims_path, probed_at):
            failures += 1

        live_now = installed_packages(be)[0] if every_pkg is not None else None
        removed = reconcile_entries(be, dest, live_now, stable, work)

        ok, detail = be.refresh_desktop_db(dest.applications)
        log("  " + detail)
        failures += 0 if ok else 1
        log("  " + be.bump_icon_theme(dest.icons))

    manifest = {
        "apps": apps,
        "query_activities_raw": raw,
        "stable": stable,
        "mimeapps_defaults": defaults,
        "removed": removed,
    }
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)
    log(f"wrote {manifest_path} apps={len(apps)} cached={cache_hits} "
        f"removed={len(removed)}")
    if fingerprint:
        try:
            save_cache(cache_path, fingerprint, dest.prefix, cache, code=code)
        except OSError as e:
            log(f"failed to write {cache_path} ({e})")

    if len(apps) < min_apps:
        log(f"synthesized {len(apps)} .desktop entries, fewer than --min-apps {min_apps}")
        failures += 1
    return manifest, failures == 0


QUEUE_DIR_RE = re.compile(r"^[A-Za-z0-9~=_.+-]{1,255}$")
PACKAGE_MAP_DEADLINE_S = 60


def packages_for_dirs(be, dirs):
    """return the package for each queued directory"""
    found = {}
    for pkg, path in resolve_apk_all(be).items():
        if not PKG_RE.match(pkg) or not path.startswith("/data/app/"):
            continue
        top = path[len("/data/app/"):].split("/", 1)[0]
        if top in dirs:
            found[top] = pkg
    return found


def launcher_activities(be, pkg, deadline_s):
    """return the launcher activities of a package"""
    deadline = time.monotonic() + deadline_s
    while True:
        raw = be.android_sh(f"{QUERY_ACTIVITIES_CMD} {pkg}")
        pairs = [(p, a) for p, a in brief_components(raw) if p == pkg]
        if pairs or time.monotonic() >= deadline:
            break
        time.sleep(be.poll_s)
    disabled = disabled_activities(be, pkg) if pairs else set()
    return [(p, a) for p, a in pairs if (p + a if a.startswith(".") else a) not in disabled]


def sync_package(be, dest, pkg, deadline_s=PACKAGE_MAP_DEADLINE_S, claims_path=CLAIMS_PATH):
    """write the entry and defaults for a package"""
    every, third = installed_packages(be)
    if every is None or pkg not in every:
        log(f"  package {pkg} is absent from pm list packages")
        return False
    pairs = launcher_activities(be, pkg, deadline_s)
    probed_at = time.time()
    handlers, winners = probe_mime_associations(be)
    mime_types = mime_types_for(pkg, handlers)
    act = pairs[-1][1] if pairs else ""
    if not act and not mime_types:
        log(f"  package {pkg} has no launcher activity and no handled type")
        return False
    devpath = resolve_apk_all(be).get(pkg)
    reason = None
    if not devpath:
        devpath, reason = resolve_apk(be, pkg)
    if not devpath:
        log(f"  skip {pkg} ({reason})")
        return False
    with tempfile.TemporaryDirectory() as work:
        be.host_sh(f"mkdir -p {shlex.quote(dest.applications)}")
        entry, _ = synthesize_entry(be, dest, work, pkg, act, mime_types,
                                    bool(third) and pkg in third, devpath, {}, be.plasma_desktop())
        if entry is None:
            return False
        ok = ensure_generic_icon(be, dest, work)
        pkg_defaults = {k: v for k, v in winners.items() if v == pkg}
        defaults = host_defaults(pkg_defaults, {pkg}, capabilities.policy_or_deny(log=log), log)
        if not write_defaults(be, dest, work, defaults, {f"rhizo-{pkg}.desktop"}, claims_path, probed_at):
            log(f"  failed to merge the {pkg} defaults into {dest.mimeapps}")
            ok = False
        db_ok, detail = be.refresh_desktop_db(dest.applications)
        log("  " + detail)
        log("  " + be.bump_icon_theme(dest.icons))
    if not (ok and db_ok):
        log(f"package {pkg} entry {dest.entry(pkg)} written, defaults or update-desktop-database "
            f"failed")
        return False
    log(f"package {pkg} entry {dest.entry(pkg)} written, defaults {defaults}")
    return True


QUEUE_MAX_BYTES = 1 << 20


def read_queue(queue_path, offset):
    """read the complete lines past an offset"""
    try:
        fd = os.open(queue_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return [], 0
    except OSError as e:
        raise OSError(e.errno, f"failed to open {queue_path} ({e.strerror})") from e
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > QUEUE_MAX_BYTES:
            raise OSError(errno.EINVAL, f"{queue_path} mode={st.st_mode:o} "
                                        f"size={st.st_size} is not a regular file of at most {QUEUE_MAX_BYTES} bytes")
        data = fh.read(QUEUE_MAX_BYTES)
    if len(data) < offset:
        offset = 0
    chunk = data[offset:]
    end = chunk.rfind(b"\n") + 1
    lines = [raw.decode("utf-8", "replace") for raw in chunk[:end].split(b"\n") if raw]
    return lines, offset + end


def drain_queue(be, dest, queue_path, state_path, running, wait,
                map_deadline_s=PACKAGE_MAP_DEADLINE_S):
    """sync each package in the appwatch queue"""
    try:
        with open(state_path) as fh:
            offset = int(fh.read().strip() or 0)
    except (FileNotFoundError, ValueError):
        offset = 0
    pending, synced, ignored, failed = {}, [], [], []
    while True:
        lines, offset = read_queue(queue_path, offset)
        for name in lines:
            if not QUEUE_DIR_RE.match(name) or name in (".", ".."):
                log(f"ignored a {len(name)}-character queue line that does not match QUEUE_DIR_RE")
                ignored.append(name)
            elif name not in pending:
                pending[name] = time.monotonic()
        if pending:
            for d, pkg in sorted(packages_for_dirs(be, set(pending)).items()):
                del pending[d]
                log(f"queue entry {d} maps to {pkg} in pm list packages -f")
                if sync_package(be, dest, pkg, map_deadline_s):
                    synced.append(pkg)
                else:
                    log(f"failed to write the queued {pkg} entry")
                    failed.append(pkg)
            for d, t0 in list(pending.items()):
                if time.monotonic() - t0 >= map_deadline_s:
                    log(f"ignored queue entry {d}, no package after {map_deadline_s:.0f}s")
                    ignored.append(d)
                    del pending[d]
        if not pending:
            with open(state_path + ".tmp", "w") as fh:
                fh.write(f"{offset}\n")
            os.replace(state_path + ".tmp", state_path)
            if not running():
                more, _ = read_queue(queue_path, offset)
                if not more:
                    return synced, ignored, failed
                continue
        wait(be.poll_s if pending else 1.0)


def sleep_wait(s):
    """sleep s seconds"""
    time.sleep(s)


def pid_waiter(pid):
    """return poll and wait functions for a pid"""
    try:
        pidfd = os.pidfd_open(pid)
    except ProcessLookupError:
        return (lambda: False), sleep_wait

    def running():
        """return whether the pid has not exited"""
        return not select.select([pidfd], [], [], 0)[0]

    def wait(s):
        """wait for the pid's exit or s seconds"""
        if running():
            select.select([pidfd], [], [], s)
        else:
            sleep_wait(s)
    return running, wait


def drain_waiter(while_pid):
    """return poll and wait functions for while_pid, or sleep_wait when while_pid is unset"""
    return pid_waiter(while_pid) if while_pid else ((lambda: False), sleep_wait)


def main():
    """parse the arguments and run appsync"""
    ap = argparse.ArgumentParser()
    ap.add_argument("init_pid", nargs="?")
    ap.add_argument("--manifest", default="/tmp/rhizo-apps.json")
    ap.add_argument("--min-apps", type=int, default=2)
    ap.add_argument("--prefix", default=DEFAULT_PREFIX,
                    help="/usr/share root for the entries, icons and mimeapps.list")
    ap.add_argument("--local", action="store_true",
                    help="run on the guest without ssh")
    ap.add_argument("--reconcile-only", action="store_true",
                    help="remove the entries of uninstalled packages and exit")
    ap.add_argument("--package", metavar="P",
                    help="sync the entry, icons and mimeapps defaults of package P")
    ap.add_argument("--drain-queue", metavar="QUEUE",
                    help="sync the package of each /data/app directory in QUEUE "
                         "until --while-pid exits")
    ap.add_argument("--queue-state", metavar="FILE",
                    help="file for the --drain-queue offset")
    ap.add_argument("--while-pid", type=int, metavar="PID",
                    help="drain QUEUE while process PID runs")
    ap.add_argument("--mimeapps-only", action="store_true",
                    help="write the .apk and appstream:// handler defaults on the local host")
    args = ap.parse_args()

    dest = Dest(args.prefix)
    if args.mimeapps_only:
        with tempfile.TemporaryDirectory() as work:
            be = HostBackend(local=True, init_pid=None)
            return 0 if seed_apk_default(be, dest, work) and claim_appstream_handler(be, dest, work) else 1
    if not args.init_pid:
        ap.error("init_pid is required unless --mimeapps-only is given")
    be = HostBackend(local=args.local, init_pid=args.init_pid)
    if args.reconcile_only:
        return reconcile_only(be, dest)
    if args.package:
        if not PKG_RE.match(args.package):
            ap.error(f"--package {args.package!r} does not match PKG_RE")
        return 0 if sync_package(be, dest, args.package) else 1
    if args.drain_queue:
        if not args.queue_state:
            ap.error("--drain-queue without --queue-state")
        running, wait = drain_waiter(args.while_pid)
        synced, ignored, failed = drain_queue(be, dest, args.drain_queue, args.queue_state, running, wait)
        log(f"queue drained synced={len(synced)} {synced} ignored={len(ignored)} "
            f"failed={len(failed)} {failed}")
        return 1 if failed else 0
    _, ok = sync_apps(be, dest, args.manifest, args.min_apps)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
