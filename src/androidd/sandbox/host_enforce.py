import errno, glob, os, pwd, re, signal, subprocess, sys, time
# host enforce script for the kernel domain exit and enforce=1
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGUSR1})
def ctx():
    try:
        with open("/proc/self/attr/current") as f: return f.read().strip("\0").strip()
    except OSError: return ""

def log(m):
    try:
        os.makedirs("@RHIZO_LOG_DIR@", exist_ok=True)
        with open("@RHIZO_LOG_DIR@/rhizo-host-enforce.log","a") as f:
            f.write("%.3f %s\n" % (time.time(), m)); f.flush()
    except OSError: pass
    try:
        with open("/dev/kmsg","w") as f: f.write("<5>host-enforce: %s\n" % m)
    except OSError: pass

# return the argument after flag, or exit 2
def _arg_value(flag):
    try:
        return sys.argv[sys.argv.index(flag) + 1]
    except (ValueError, IndexError):
        log("%s <value> is missing" % flag)
        sys.exit(2)

_RUN_ROOT = _arg_value("--run-root")
_AFTER_ENFORCE = "--after-enforce" in sys.argv
_INIT_PID_FILE = "" if _AFTER_ENFORCE else _arg_value("--init-pid-file")
_SANDBOX_ID_ARG = _arg_value("--sandbox-id")
if not _SANDBOX_ID_ARG.isdigit():
    log("--sandbox-id %r is not a number" % _SANDBOX_ID_ARG)
    sys.exit(2)
_SANDBOX_ID = int(_SANDBOX_ID_ARG)
_NO_SANDBOX = "--no-sandbox" in sys.argv
_CALLER_UNIT = sys.argv[sys.argv.index("--caller-unit") + 1] \
    if "--caller-unit" in sys.argv[:-1] else ""

# --- relabel scope guard, identical in sandbox/selinux_labels.py and the host enforce script
import re as _guard_re


def _mount_serving(path, mountinfo):
    best = None
    for line in mountinfo.splitlines():
        f = line.split()
        if len(f) < 6:
            continue
        dev, root, mnt = f[2], f[3].replace("\\040", " "), f[4].replace("\\040", " ")
        if path == mnt or path.startswith(mnt.rstrip("/") + "/"):
            if best is None or len(mnt) > len(best[0]):
                best = (mnt, root, dev)
    return best


IMAGE_ROOTS = ("/var/lib/rhizo/prepared/",)


def _gsi_backed(path, mountinfo, gsi):
    if path == gsi or path.startswith(gsi + "/"):
        return True
    if path.startswith(IMAGE_ROOTS):
        return True
    served = _mount_serving(path, mountinfo)
    if served is None:
        return False
    if served[1].rstrip("/").startswith(tuple(r.rstrip("/") for r in IMAGE_ROOTS)):
        return True
    home = _mount_serving(gsi, mountinfo)
    if home is None:
        return False
    gsi_root = (home[1].rstrip("/") + "/" + gsi[len(home[0]):].lstrip("/")).rstrip("/") or "/"
    under = served[1] == gsi_root or served[1].startswith(gsi_root + "/")
    if gsi_root == "/":
        return served[2] == home[2]
    if home[0] != "/":
        return under and served[2] == home[2]
    return under




def inode_is_ours(path):
    probe = (os.path.dirname(path) or ".") if os.path.islink(path) else path
    try:
        if os.statvfs(probe).f_flag & os.ST_RDONLY:
            return False
    except OSError:
        return False
    m = _guard_re.match(r"(/proc/\d+)/root(/.*)?$", probe)
    table = (m.group(1) + "/mountinfo") if m else "/proc/self/mountinfo"
    inner = os.path.normpath(m.group(2) or "/") if m else os.path.normpath(probe)
    try:
        mountinfo = open(table).read()
    except OSError:
        return False
    gsi = os.environ.get("RHIZO_GSI", "/srv/rhizo/gsi_system").rstrip("/")
    return not _gsi_backed(inner, mountinfo, gsi)


def label_write(path, want, follow_symlinks=True, skipped=None):
    if not inode_is_ours(path):
        if skipped is not None:
            skipped.append(path)
        return False
    os.setxattr(path, "security.selinux", want, follow_symlinks=follow_symlinks)
    return True
# --- end relabel scope guard


_STAGED_ROOTS = [
    ("/system_ext/", _RUN_ROOT + "/system_ext_flat/"),
    ("/product/", _RUN_ROOT + "/product_flat/"),
    ("/system/", _RUN_ROOT + "/system_flat/"),
    ("/vendor/", _RUN_ROOT + "/vendor/"),
]
_UPPER_TREES = [(_RUN_ROOT + "/system_flat", _RUN_ROOT + "/system_upper"),
                (_RUN_ROOT + "/system_ext_flat", _RUN_ROOT + "/system_ext_upper"),
                (_RUN_ROOT + "/product_flat", _RUN_ROOT + "/product_upper")]


# map each staged flat-tree path to the upper-tree file
def staged_uppers():
    found = {}
    for _flat, _upper in _UPPER_TREES:
        for _dp, _dn, _fn in os.walk(_upper):
            for _n in _fn:
                _p = os.path.join(_dp, _n)
                if os.path.isfile(_p) and not os.path.islink(_p):
                    found[_flat + _p[len(_upper):]] = _p
    return found


def relabel_staged_files():
    _entries = []
    _srcs = ["@RHIZO_CACHE_DIR@/plat_file_contexts",
             "@RHIZO_CACHE_DIR@/system_ext_file_contexts",
             "@RHIZO_CACHE_DIR@/product_file_contexts",
             _RUN_ROOT + "/vendor/etc/selinux/vendor_file_contexts"]
    for _fc in _srcs:
        try:
            _lines = open(_fc, errors="replace").read().splitlines()
        except OSError as _e:
            log("failed to read %s (%s)" % (_fc, _e))
            continue
        for _ln in _lines:
            _ln = _ln.strip()
            if not _ln or _ln.startswith("#"):
                continue
            _parts = _ln.split()
            if len(_parts) < 2:
                continue
            _pat, _lbl = _parts[0], _parts[-1]
            _m = re.search(r"[.\[\](){}*+?|^$\\]", _pat)
            _stem = len(_pat) if _m is None else _m.start()
            try:
                _rx = re.compile(_pat + r"\Z")
            except re.error:
                continue
            _entries.append((_rx, _stem, _lbl))
    if not _entries:
        log("0 file_contexts entries loaded")
        return

    def _expected(_sp):
        _best = None
        for _i, (_rx, _stem, _lbl) in enumerate(_entries):
            if _rx.match(_sp):
                if _best is None or (_stem, _i) > _best[0]:
                    _best = ((_stem, _i), _lbl)
        return _best[1] if _best else None

    _named = 0
    _failed = []
    _foreign = []
    _retry = []
    _uppers = staged_uppers()
    for _rx, _stem, _lbl in _entries:
        _pat = _rx.pattern[:-2]
        _lit = re.sub(r"\\(.)", r"\1", _pat)
        if re.search(r"[.\[\](){}*+?|^$]", _lit):
            continue
        _host = None
        for _hroot2, _sroot2 in ((_RUN_ROOT + "/vendor", "/vendor"),
                                 (_RUN_ROOT + "/system_flat", "/system"),
                                 (_RUN_ROOT + "/system_ext_flat", "/system_ext"),
                                 (_RUN_ROOT + "/product_flat", "/product")):
            if _lit.startswith(_sroot2 + "/"):
                _host = _hroot2 + _lit[len(_sroot2):]
                _host = _uppers.get(_host, _host)
                break
        if _host is None or not os.path.lexists(_host):
            continue
        _lnk = os.path.islink(_host)
        try:
            _cur = os.getxattr(_host, "security.selinux",
                               follow_symlinks=not _lnk).decode(
                                   errors="replace").rstrip("\x00")
            if _cur == _lbl:
                continue
            if label_write(_host, _lbl.encode() + b"\x00",
                           follow_symlinks=not _lnk, skipped=_foreign):
                _named += 1
        except OSError as _e:
            if _e.errno == errno.EOPNOTSUPP:
                _retry.append((_host, _lit, _lbl, not _lnk))
            elif _e.errno != 30 and len(_failed) < 12:
                _failed.append("%s -> %s (%s)" % (_lit, _lbl, _e))

    _applied = 0
    _correct = 0
    _norule = 0
    _pairs = [(_RUN_ROOT + "/system_apex_flat", "/system/apex"),
              (_RUN_ROOT + "/system_flat", "/system"),
              (_RUN_ROOT + "/system_ext_flat", "/system_ext"),
              (_RUN_ROOT + "/product_flat", "/product"),
              (_RUN_ROOT + "/vendor", "/vendor")]
    _todo = []
    for _hroot, _sroot in _pairs:
        if os.path.isdir(_hroot):
            _todo.append((_hroot, _sroot))
        for _fp, _up in sorted(_uppers.items()):
            if _fp.startswith(_hroot + "/"):
                _todo.append((_up, _sroot + _fp[len(_hroot):]))
        for _dp, _dn, _fn in os.walk(_hroot):
            for _n in _dn + _fn:
                _p = os.path.join(_dp, _n)
                if _p in _uppers:
                    continue
                _lnk = os.path.islink(_p)
                if not _lnk and os.path.isfile(_p):
                    try:
                        if os.lstat(_p).st_size == 0:
                            continue
                    except OSError:
                        continue
                _todo.append((_p, _sroot + _p[len(_hroot):]))
    for _p, _sp in _todo:
        _want = _expected(_sp)
        if _want is None:
            _norule += 1
            continue
        try:
            _cur = os.getxattr(_p, "security.selinux",
                               follow_symlinks=False).decode(
                                   errors="replace").rstrip("\x00")
        except OSError:
            _cur = ""
        if _cur == _want:
            _correct += 1
            continue
        try:
            if label_write(_p, _want.encode() + b"\x00",
                           follow_symlinks=False, skipped=_foreign):
                _applied += 1
        except OSError as _e:
            if _e.errno == 30:
                _correct += 1
                continue
            if _e.errno == errno.EOPNOTSUPP:
                _retry.append((_p, _sp, _want, False))
                continue
            if len(_failed) < 12:
                _failed.append("%s -> %s (%s)" % (_sp, _want, _e))
    _waited, _late = time.time(), 0
    while _retry and time.time() - _waited < 10:
        time.sleep(0.05)
        _left = []
        for _p, _sp, _want, _follow in _retry:
            try:
                if label_write(_p, _want.encode() + b"\x00", follow_symlinks=_follow, skipped=_foreign):
                    _late += 1
            except OSError as _e:
                if _e.errno == errno.EOPNOTSUPP:
                    _left.append((_p, _sp, _want, _follow))
                elif len(_failed) < 12:
                    _failed.append("%s -> %s (%s)" % (_sp, _want, _e))
        _retry = _left
    for _p, _sp, _want, _follow in _retry[:max(0, 12 - len(_failed))]:
        _failed.append("%s -> %s (EOPNOTSUPP after 10s)" % (_sp, _want))
    log("staged-file relabel by_name=%d relabeled=%d after_retry=%d correct=%d no_rule=%d gsi_backed=%d "
        "uppers=%d%s%s"
        % (_named, _applied, _late, _correct, _norule, len(_foreign), len(_uppers),
           (" first_gsi_backed=" + "; ".join(_foreign[:4])) if _foreign else "",
           (" failures=" + "; ".join(_failed)) if _failed else ""))
    _DB_LABELS = {
        "vendor_file_contexts":     "u:object_r:file_contexts_file:s0",
        "vendor_service_contexts":  "u:object_r:vendor_service_contexts_file:s0",
        "vendor_property_contexts": "u:object_r:property_contexts_file:s0",
        "vendor_seapp_contexts":    "u:object_r:seapp_contexts_file:s0",
        "vendor_hwservice_contexts": "u:object_r:hwservice_contexts_file:s0",
    }
    for _db, _lbl in _DB_LABELS.items():
        _p = _RUN_ROOT + "/vendor/etc/selinux/" + _db
        try:
            _cur = os.getxattr(_p, "security.selinux").decode(
                errors="replace").rstrip("\x00")
            if _cur != _lbl and not label_write(_p, _lbl.encode() + b"\x00"):
                log("skipped GSI-backed %s" % _db)
                continue
            _got = os.getxattr(_p, "security.selinux").decode(
                errors="replace").rstrip("\x00")
            log("%s was=%s got=%s" % (_db, _cur, _got))
        except OSError as _e:
            log("failed to label %s (%s)" % (_db, _e))


def relabel_flat_trees():
    _FLAT_LINK_LABEL = b"u:object_r:system_file:s0\x00"
    try:
        _relabeled = 0
        _dirs_relabeled = 0
        _relabel_failed = []
        _flat_foreign = []
        _uppers = staged_uppers()
        _fbase = _RUN_ROOT
        for _froot in sorted(os.path.join(_fbase, _d) for _d in os.listdir(_fbase)
                             if _d.endswith("_flat") and os.path.isdir(os.path.join(_fbase, _d))):
            for _fdir, _fsubs, _ffiles in os.walk(_froot):
                if _fdir != _froot:
                    try:
                        _dcur = os.getxattr(_fdir, "security.selinux", follow_symlinks=False)
                    except OSError:
                        _dcur = b""
                    if _dcur.decode(errors="replace").rstrip("\x00") == "u:object_r:tmpfs:s0":
                        try:
                            if label_write(_fdir, _FLAT_LINK_LABEL,
                                           follow_symlinks=False,
                                           skipped=_flat_foreign):
                                _dirs_relabeled += 1
                        except OSError as _e:
                            if len(_relabel_failed) < 5:
                                _relabel_failed.append("%s (%s)" % (_fdir, _e))
                for _fn in _ffiles + _fsubs:
                    _fp = os.path.join(_fdir, _fn)
                    _fp = _uppers.get(_fp, _fp)
                    if not (os.path.islink(_fp) or os.path.isfile(_fp)):
                        continue
                    try:
                        _cur = os.getxattr(_fp, "security.selinux", follow_symlinks=False)
                    except OSError:
                        _cur = b""
                    if _cur.decode(errors="replace").rstrip("\x00") != "u:object_r:tmpfs:s0":
                        continue
                    try:
                        if label_write(_fp, _FLAT_LINK_LABEL,
                                       follow_symlinks=False,
                                       skipped=_flat_foreign):
                            _relabeled += 1
                    except OSError as _e:
                        if len(_relabel_failed) < 5:
                            _relabel_failed.append("%s (%s)" % (_fp, _e))
        log("flat-tree relabel tmpfs->system_file symlinks=%d dirs=%d gsi_backed=%d%s"
            % (_relabeled, _dirs_relabeled, len(_flat_foreign),
               (" failures=" + "; ".join(_relabel_failed)) if _relabel_failed else ""))
    except Exception as _e:
        log("flat-tree relabel failed (%s)" % _e)


if "--relabel-flat" in sys.argv:
    relabel_staged_files()
    relabel_flat_trees()
    sys.exit(0)


_MARKER_LAUNCH_START = re.compile(
    rb"RHIZO_MARKER launch_start sandbox=%d(?![0-9])" % _SANDBOX_ID)
_MARKER_BOOT_COMPLETED = re.compile(
    rb"RHIZO_MARKER sys\.boot_completed=1 sandbox=%d(?![0-9])" % _SANDBOX_ID)

# /dev/kmsg reader for the launch_start and boot_completed markers
class _KmsgWatch:
    def __init__(self, read=None, path="/dev/kmsg", batch=16384):
        self._read, self._path, self._batch = read, path, batch
        self._fd = None
        self.anchored = False
        self._completed = False
        self.done = False

    def _next(self):
        if self._read is not None:
            try:
                return self._read(65536) or None
            except BlockingIOError:
                return None
        if self._fd is None:
            self._fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        while True:
            try:
                return os.read(self._fd, 65536) or None
            except BlockingIOError:
                return None
            except OSError as e:
                if e.errno != errno.EPIPE:
                    raise

    def seen(self):
        if self.done:
            return True
        for _ in range(self._batch):
            rec = self._next()
            if rec is None:
                self.done = self._completed
                break
            starts = [m.end() for m in _MARKER_LAUNCH_START.finditer(rec)]
            if starts:
                self.anchored, self._completed = True, False
            if self.anchored and _MARKER_BOOT_COMPLETED.search(rec, starts[-1] if starts else 0):
                self._completed = True
        return self.done

_boot_watch = _KmsgWatch()

def _boot_marker_seen():
    try:
        return _boot_watch.seen()
    except OSError as e:
        log("failed to read /dev/kmsg (%s)" % e)
        return False


# grant com.rhizo.networklocation the location permissions
def _grant_network_location(client, sock, at_s=(0, 10, 30, 60, 120, 180)):
    perms = ("ACCESS_COARSE_LOCATION", "ACCESS_FINE_LOCATION", "ACCESS_BACKGROUND_LOCATION")
    script = ("export PATH=/system/bin; p=com.rhizo.networklocation; d=$(dumpsys package $p); "
              "for x in %s; do l=$(echo \"$d\" | grep -m1 \" android.permission.$x: granted=\"); "
              "case \"$l\" in '') pm grant $p android.permission.$x >/dev/null 2>&1 "
              "&& s=granted-now:unlisted || s=no-line;; *granted=true*) s=granted;; "
              "*USER_SET*|*USER_FIXED*) s=user-set;; *POLICY_FIXED*) s=policy-fixed;; "
              "*) pm grant $p android.permission.$x >/dev/null 2>&1 && s=granted-now || s=grant-failed:$?;; "
              "esac; echo nl:$x=$s; done" % " ".join(perms))
    t0 = time.time()
    for i, at in enumerate(at_s):
        time.sleep(max(0.0, t0 + at - time.time()))
        seen = {}
        try:
            r = subprocess.run(["/usr/bin/python3", client, sock, "60", script],
                               timeout=120, check=False, capture_output=True, text=True)
            seen = dict(w[3:].split("=", 1) for w in (r.stdout or "").split() if w.startswith("nl:") and "=" in w)
            err = "rc=%s err=%r" % (r.returncode, (r.stderr or "").strip()[-160:])
        except Exception as e:
            err = repr(e)
        listed = (" ".join("%s=%s" % (x.split("_")[1], seen.get(x, "?")) for x in perms) if seen
                else "0 nl: lines (%s)" % err)
        if all(seen.get(x) in ("granted", "user-set", "policy-fixed") for x in perms):
            log("network location grants at +%ds %s, all granted" % (at, listed))
            return True
        log("network location grants at +%ds %s, %s" % (
            at, listed, "retry at +%ds" % at_s[i + 1] if i + 1 < len(at_s) else "not granted after the last retry"))
    return False


# start rhizo-display-pool.service and write the Android settings
def after_enforce_jobs():
    _pw_deadline = time.time() + 300
    _pw_seen = False
    if os.environ.get("RHIZO_POLICY_ONLY") == "1":
        log("skipped the display pool wait with RHIZO_POLICY_ONLY=1")
    else:
        while time.time() < _pw_deadline:
            if _boot_marker_seen():
                _pw_seen = True
                break
            time.sleep(0.5)
    if _SANDBOX_ID != 0:
        log("skipped the display pool prime for instance %d" % _SANDBOX_ID)
    elif _pw_seen:
        try:
            subprocess.run(["systemctl", "reset-failed", "rhizo-display-pool.service", "rhizo-display-pool.path"],
                           timeout=15, check=False, capture_output=True)
            subprocess.run(["systemctl", "restart", "rhizo-display-pool.path"],
                           timeout=15, check=False, capture_output=True)
            _pw = subprocess.run(["systemctl", "start", "--no-block", "rhizo-display-pool.service"],
                                 timeout=15, check=False, capture_output=True, text=True)
            log("started rhizo-display-pool.service rc=%s%s" %
                (_pw.returncode, (" err=%r" % _pw.stderr[:200]) if _pw.returncode != 0 else ""))
        except Exception as e:
            log("failed to start rhizo-display-pool.service (%r)" % e)
    else:
        log("skipped the display pool prime with no sys.boot_completed marker in 300s")

    _so_ms = "@RHIZO_SCREEN_OFF_MS@"
    _so_client = "@RHIZO_PROBE_CLIENT@"
    _so_sock = _RUN_ROOT + "/data/local/tmp/rhizo-probe.sock"
    if not _pw_seen:
        if _so_ms not in ("", "0"):
            log("skipped screen_off_timeout with no boot_completed marker")
    elif _so_ms in ("", "0"):
        pass
    elif not os.path.exists(_so_client):
        log("skipped screen_off_timeout with no probe client at %s" % _so_client)
    else:
        try:
            _so = subprocess.run(
                ["/usr/bin/python3", _so_client, _so_sock, "30",
                 "export PATH=/system/bin:/system/xbin:/vendor/bin; "
                 "settings put system screen_off_timeout %s" % _so_ms],
                timeout=90, check=False, capture_output=True, text=True)
            _rb = subprocess.run(
                ["/usr/bin/python3", _so_client, _so_sock, "30",
                 "export PATH=/system/bin:/system/xbin:/vendor/bin; "
                 "settings get system screen_off_timeout"],
                timeout=90, check=False, capture_output=True, text=True)
            _got = (_rb.stdout or "").strip().splitlines()
            _got = _got[-1].strip() if _got else ""
            if _got == _so_ms:
                log("set screen_off_timeout to %sms" % _so_ms)
            else:
                log("screen_off_timeout expected=%s got=%r put_rc=%s put_err=%r" % (_so_ms, _got, _so.returncode,
                                                                                    (_so.stderr or "")[:200]))
        except Exception as e:
            log("failed to set screen_off_timeout (%r)" % e)
    if _pw_seen and os.path.exists(_so_client) and "@RHIZO_FREEFORM@" == "1":
        try:
            subprocess.run(["/usr/bin/python3", _so_client, _so_sock, "30",
                            "export PATH=/system/bin; settings put global force_resizable_activities 1; "
                            "settings put global enable_freeform_support 1"],
                           timeout=90, check=False, capture_output=True, text=True)
        except Exception as e:
            log("failed to set the freeform settings (%r)" % e)
    if _pw_seen and os.path.exists(_so_client):
        try:
            _dn = subprocess.run(
                ["/usr/bin/python3", _so_client, _so_sock, "30",
                 "export PATH=/system/bin:/system/xbin:/vendor/bin; "
                 "[ \"$(settings get global device_name)\" = 'AOSP on x86_64' ] "
                 "&& settings put global device_name \"$(getprop ro.product.model)\" && echo renamed"],
                timeout=90, check=False, capture_output=True, text=True)
            if "renamed" in (_dn.stdout or ""):
                log("set device_name to ro.product.model")
        except Exception as e:
            log("failed to set device_name (%r)" % e)
    if _pw_seen and os.path.exists(_so_client) and "@RHIZO_BLUETOOTH_ARMED@" == "0":
        try:
            _bt = subprocess.run(
                ["/usr/bin/python3", _so_client, _so_sock, "30",
                 "export PATH=/system/bin; [ \"$(settings get global bluetooth_on)\" = 0 ] "
                 "|| { settings put global bluetooth_on 0 && echo turned-off; }"],
                timeout=90, check=False, capture_output=True, text=True)
            if "turned-off" in (_bt.stdout or ""):
                log("set bluetooth_on to 0")
        except Exception as e:
            log("failed to set bluetooth_on (%r)" % e)
    if _pw_seen and os.path.exists(_so_client) and "@RHIZO_NETWORK_LOCATION@" == "1":
        try:
            _nl_pid = os.fork()
        except OSError as e:
            _nl_pid = -1
            log("fork failed (%s)" % e)
        if _nl_pid == 0:
            try:
                _nl_null = os.open(os.devnull, os.O_RDWR)
                for _fd in (0, 1, 2):
                    os.dup2(_nl_null, _fd)
                _grant_network_location(_so_client, _so_sock)
            except Exception as e:
                log("failed to grant the network location permissions (%r)" % e)
            finally:
                os._exit(0)


if _AFTER_ENFORCE:
    after_enforce_jobs()
    sys.exit(0)


try:
    os.makedirs("/sys/fs/cgroup/rhizo-host", exist_ok=True)
    with open("/sys/fs/cgroup/rhizo-host/cgroup.procs", "w") as _f:
        _f.write(str(os.getpid()))
    log("moved the host enforce script to /sys/fs/cgroup/rhizo-host")
except OSError as e:
    log("failed to move the host enforce script to /sys/fs/cgroup/rhizo-host (%s)" % e)

_first_boot = ctx() != "u:r:rhizo_host:s0"
if _first_boot:
    log("ctx=%r before policy load" % ctx())
    deadline = time.time() + 180
    while time.time() < deadline:
        c = ctx()
        if c.startswith("u:r:") and c != "u:r:rhizo_host:s0":
            log("policy loaded ctx=%r, exec --policy-loaded" % c)
            try:
                os.execv(sys.executable, [sys.executable, __file__] + sys.argv[1:] + ["--policy-loaded"])
            except OSError as e:
                log("execv failed (%s)" % e); sys.exit(1)
        if c == "u:r:rhizo_host:s0": break
        time.sleep(0.05)
    else:
        log("no policy load in 180s"); sys.exit(1)

log("host-enforce ctx=%s" % ctx())

# wait for getxattr on path to return a label other than unlabeled
def _wait_labelable(path, limit=10):
    t0 = time.time()
    while time.time() - t0 < limit:
        try:
            cur = os.getxattr(path, "security.selinux")
            if cur.rstrip(b"\0") != b"u:object_r:unlabeled:s0":
                if not label_write(path, cur):
                    return "label_write returned False"
                return "ok after %.2fs" % (time.time() - t0)
        except OSError as e:
            if e.errno != errno.EOPNOTSUPP:
                return "<%s>" % e.strerror
        time.sleep(0.02)
    return "timeout after %ds" % limit


if "--policy-loaded" in sys.argv and not _NO_SANDBOX:
    log("_wait_labelable returned %s" % _wait_labelable(_RUN_ROOT))
    relabel_staged_files()
if "--relabel-only" in sys.argv:
    sys.exit(0)

HOST_KMSG = "/dev/kmsg"
HOST_KMSG_CONTEXT = "u:object_r:rhizo_host_kmsg_device:s0"


def relabel_host_kmsg():
    def label():
        return os.getxattr(HOST_KMSG, "security.selinux").decode().rstrip("\0")
    try:
        was = label()
    except OSError as e:
        log("failed to read the label of %s (%s)" % (HOST_KMSG, e)); return
    if was == HOST_KMSG_CONTEXT:
        log("/dev/kmsg is already %s" % was); return
    try:
        if not label_write(HOST_KMSG, (HOST_KMSG_CONTEXT + "\0").encode()):
            log("label_write returned False for %s, label is %s" % (HOST_KMSG, was))
            return
        now = label()
    except OSError as e:
        log("failed to label /dev/kmsg (%s), label is %s" % (e, was))
        return
    log("relabeled /dev/kmsg %s -> %s%s" % (was, now, "" if now == HOST_KMSG_CONTEXT
                                         else ", not the written label"))


relabel_host_kmsg()

HOST_INPUT_NODES = (("/dev/cuse", "u:object_r:rhizo_cuse_host_device:s0"),
                    ("/dev/uhid", "u:object_r:rhizo_uhid_host_device:s0"))


def relabel_host_input_nodes():
    for path, want in HOST_INPUT_NODES:
        try:
            was = os.getxattr(path, "security.selinux").decode().rstrip("\0")
        except FileNotFoundError:
            log("%s is absent" % path); continue
        except OSError as e:
            log("failed to read the label of %s (%s)" % (path, e)); continue
        if was == want:
            log("%s is already %s" % (path, was)); continue
        try:
            if not label_write(path, (want + "\0").encode()):
                log("label_write returned False for %s, label is %s" % (path, was))
                continue
            now = os.getxattr(path, "security.selinux").decode().rstrip("\0")
        except OSError as e:
            log("failed to label %s (%s), label is %s" % (path, e, was))
            continue
        log("relabeled %s %s -> %s%s" % (path, was, now, "" if now == want
                                                     else ", not the written label"))


relabel_host_input_nodes()

# return /proc/1/attr/current, or "" on OSError
def _pid1_ctx():
    try:
        with open("/proc/1/attr/current") as f:
            return f.read().strip("\0").strip()
    except OSError:
        return ""


# return the system.slice services with a process in the kernel domain
def _units_still_kernel(cg_root="/sys/fs/cgroup/system.slice", proc="/proc"):
    def _members(path):
        try:
            with open(os.path.join(path, "cgroup.procs")) as f:
                return f.read().split()
        except OSError:
            return []
    in_kernel = {}
    for dirpath, dirnames, _files in os.walk(cg_root):
        if not dirpath.endswith(".service"):
            continue
        children = sorted(dirnames)
        dirnames[:] = []
        unit = os.path.basename(dirpath)
        pids = _members(dirpath)
        if not pids and not unit.startswith("androidd"):
            for c in children:
                pids += _members(os.path.join(dirpath, c))
        for e in pids:
            try:
                with open("%s/%s/attr/current" % (proc, e)) as f:
                    c = f.read().strip("\0").strip()
            except OSError:
                continue
            if c in ("kernel", "u:r:kernel:s0"):
                in_kernel.setdefault(unit, e)
                break
    return in_kernel


_SELF_UNITS = ("androidd.service", "rhizo-policy.service")
_SELF_FAMILIES = ("androidd@", "rhizo-host-enforce.")
_SESSION_UNITS = ("gdm.service", "gdm3.service", "lightdm.service", "sddm.service",
                  "greetd.service", "plasmalogin.service")
_SESSION_FAMILIES = ("user@", "user-runtime-dir@", "session-")


def _restart_class(unit, caller_unit="", dm_unit=""):
    if unit == caller_unit or unit in _SELF_UNITS or unit.startswith(_SELF_FAMILIES):
        return "self"
    if unit == dm_unit or unit in _SESSION_UNITS or unit.startswith(_SESSION_FAMILIES):
        return "session"
    return "restart"


# return the units in in_kernel whose _restart_class is not self
def _leftovers(in_kernel, caller_unit="", dm_unit=""):
    return sorted(u for u in in_kernel if _restart_class(u, caller_unit, dm_unit) != "self")


# return the Id of display-manager.service
def _display_manager_unit():
    try:
        r = subprocess.run(["systemctl", "show", "-p", "Id", "--value", "display-manager.service"],
                           timeout=10, check=False, capture_output=True, text=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        log("failed to resolve display-manager.service (%s)" % e)
        return ""
    dm = r.stdout.strip()
    return dm if dm.endswith(".service") and dm != "display-manager.service" else ""
# return /proc/<_init_pid>/root + rel
def _ns_path(rel):
    if _init_pid is None:
        raise _NoSandboxInit("_init_pid is None for %s" % rel)
    return "/proc/%d/root%s" % (_init_pid, rel)

# exception for _ns_path with _init_pid None
class _NoSandboxInit(Exception):
    pass

# return why pid is not the sandbox init, or None
def _init_pid_refusal(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            argv = [a for a in f.read().split(b"\0") if a]
    except OSError as e:
        return "failed to read cmdline (%s)" % e
    if not argv:
        return "cmdline is empty"
    if os.path.basename(argv[0].decode(errors="replace")) != "init":
        return "argv[0] is %r, not init" % argv[0].decode(errors="replace")
    if b"second_stage" not in argv:
        return "second_stage is not in argv %r" % [a.decode(errors="replace") for a in argv]
    try:
        cand = os.stat("/proc/%d/root" % pid)
        host = os.stat("/proc/1/root")
    except OSError as e:
        return "failed to stat root (%s)" % e
    if (cand.st_dev, cand.st_ino) == (host.st_dev, host.st_ino):
        return "root is the root of /proc/1"
    return None

_init_pid = None
_refused = {}
if _NO_SANDBOX:
    log("skipped the sandbox init wait and the /proc/<pid>/root relabels with --no-sandbox")
else:
    _deadline = time.time() + 60
    while time.time() < _deadline:
        try:
            with open(_INIT_PID_FILE) as f: _cand = int(f.read().strip())
        except (OSError, ValueError):
            time.sleep(0.1)
            continue
        _reason = _init_pid_refusal(_cand)
        if _reason is None:
            _init_pid = _cand
            break
        if _refused.get(_cand) != _reason:
            _refused[_cand] = _reason
            log("pid %d is not the sandbox init (%s)" % (_cand, _reason))
        time.sleep(0.1)
if _init_pid is None:
    log("no sandbox init in %s after 60s, skipped the /proc/<pid>/root relabels (refusals %s)"
        % (_INIT_PID_FILE, _refused))
else:
    log("sandbox init pid=%d" % _init_pid)
    _RELABEL_SPEC = [
        ("/sys/fs/selinux/enforce",          "u:object_r:rhizo_enforce_shadow:s0"),
        ("/vendor/manifest.xml",             "u:object_r:vendor_configs_file:s0"),
        ("/vendor/compatibility_matrix.xml", "u:object_r:vendor_configs_file:s0"),
        ("/system/apex",                     "u:object_r:system_file:s0"),
        ("/system_ext/overlay",              "u:object_r:vendor_overlay_file:s0"),
        ("/product/etc/permissions",         "u:object_r:system_file:s0"),
        ("/dev/dri/renderD128",              "u:object_r:gpu_device:s0"),
        ("/dev/dri/card0",                   "u:object_r:gpu_device:s0"),
        ("/dev/tun",                         "u:object_r:tun_device:s0"),
        ("/dev/uinput",                      "u:object_r:uhid_device:s0"),
        ("/dev/uhid",                        "u:object_r:uhid_device:s0"),
        ("/sys/power/state",                 "u:object_r:rhizo_power_shadow:s0"),
        ("/sys/kernel/wakeup_reasons",                    "u:object_r:rhizo_wakeup_reasons_shadow:s0"),
        ("/sys/kernel/wakeup_reasons/last_resume_reason", "u:object_r:rhizo_wakeup_reasons_shadow:s0"),
        ("/sys/kernel/wakeup_reasons/last_suspend_time",  "u:object_r:rhizo_wakeup_reasons_shadow:s0"),
        ("/",                                "u:object_r:rootfs:s0"),
        ("/etc",                             "u:object_r:rootfs:s0"),
        ("/sdcard",                          "u:object_r:rootfs:s0"),
        ("/bin",                             "u:object_r:rootfs:s0"),
        ("/proc",                            "u:object_r:rootfs:s0"),
        ("/dev/ptmx",                        "u:object_r:ptmx_device:s0"),
        ("/adb_keys",                        "u:object_r:system_file:s0"),
        ("/dev/rhizo_iio",                   "u:object_r:rhizo_iio_dir:s0"),
    ]
    _RELABEL_SPEC += [tuple(_e.split("=", 1)) for _e in "@RHIZO_COLDBOOT_RELABEL@".split(",")
                      if "=" in _e]
    _dri_dir = _ns_path("/dev/dri")
    _RELABEL_SPEC += [("/dev/dri/" + _n, "u:object_r:gpu_device:s0")
                      for _n in (sorted(os.listdir(_dri_dir)) if os.path.isdir(_dri_dir) else ())
                      if "/dev/dri/" + _n not in dict(_RELABEL_SPEC)]
    _spec_foreign = []
    for _rel, _want in _RELABEL_SPEC:
        _p = _ns_path(_rel)
        if not os.path.lexists(_p):
            log("skipped absent %s" % _rel); continue
        _lnk = os.path.islink(_p)
        try:
            _cur = os.getxattr(_p, "security.selinux",
                               follow_symlinks=not _lnk).decode().rstrip("\0")
            if _cur == _want:
                log("%s is already %s" % (_rel, _want))
                continue
        except OSError:
            pass
        try:
            if not label_write(_p, (_want + "\0").encode(),
                               follow_symlinks=not _lnk, skipped=_spec_foreign):
                log("skipped GSI-backed %s" % _rel); continue
        except OSError as e:
            log("failed to relabel %s (%s)" % (_rel, e)); continue
        try:
            _got = os.getxattr(_p, "security.selinux",
                               follow_symlinks=not _lnk).decode().rstrip("\0")
        except OSError as e:
            _got = "<unreadable:%s>" % e.errno
        if _got == _want:
            log("relabeled %s -> %s" % (_rel, _want))
        else:
            log("%s expected=%s got=%s" % (_rel, _want, _got))
    log("relabel spec gsi_backed=%d %s"
        % (len(_spec_foreign), _spec_foreign[:4]))
    relabel_staged_files()
try:
    subprocess.Popen(["/bin/sh", "@RHIZO_PAYLOAD_DIR@/rhizo-avc-capture.sh", "@RHIZO_LOG_DIR@/rhizo-avc.log"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    log("started rhizo-avc-capture.sh -> @RHIZO_LOG_DIR@/rhizo-avc.log")
except Exception as e:
    log("failed to start rhizo-avc-capture.sh (%r)" % e)
_pid1_before = _pid1_ctx()
if _pid1_before != "u:r:rhizo_host:s0":
    r = subprocess.run(["systemctl", "daemon-reexec"], timeout=60, check=False,
                       capture_output=True, text=True)
    log("pid1 ctx=%s, systemctl daemon-reexec rc=%s err=%r"
        % (_pid1_before, r.returncode, (r.stderr or "")[:200]))
    _deadline = time.time() + 30
    _p1 = ""
    while time.time() < _deadline:
        _p1 = _pid1_ctx()
        if _p1 == "u:r:rhizo_host:s0": break
        time.sleep(0.1)
    log("pid1 ctx=%s deadline_hit=%s" % (_p1, time.time() >= _deadline))
else:
    log("pid1 is already %s" % _pid1_before)

if _init_pid is not None:
    _deadline = time.time() + 60
    _init_ctx = ""
    while time.time() < _deadline:
        try:
            with open("/proc/%d/attr/current" % _init_pid) as f: _init_ctx = f.read().strip("\0").strip()
        except OSError as e:
            log("failed to read /proc/%d/attr/current (%s)" % (_init_pid, e)); break
        if _init_ctx and _init_ctx != "kernel" and _init_ctx != "u:r:kernel:s0": break
        time.sleep(0.2)
    log("sandbox init ctx=%r deadline_hit=%s" % (_init_ctx, time.time() >= _deadline))



_DM_UNIT = _display_manager_unit()
_kernel_units = _units_still_kernel()
_BUS_UNITS = ("dbus-broker.service", "dbus.service")


# return the sort key with the bus units first and ssh units last
def _restart_order(unit):
    return (unit.startswith("ssh"), unit not in _BUS_UNITS, unit)


# restart the BoundBy units of bus
def _restart_bus_dependents(bus):
    try:
        deadline = time.time() + 15
        while True:
            st = subprocess.run(["systemctl", "show", bus, "-p", "Job", "-p", "ActiveState"], timeout=10,
                                check=False, capture_output=True, text=True).stdout.split()
            if "Job=" in st and "ActiveState=active" in st:
                break
            if time.time() >= deadline:
                log("%s is still restarting after 15s (%s)" % (bus, " ".join(st)))
                break
            time.sleep(0.2)
        bound = subprocess.run(["systemctl", "show", bus, "-p", "BoundBy", "--value"], timeout=10,
                               check=False, capture_output=True, text=True).stdout.split()
        for b in bound:
            if b in _kernel_units:
                continue
            log("restart %s bound_to=%s" % (b, bus))
            subprocess.run(["systemctl", "restart", "--no-block", "--job-mode=ignore-dependencies", b],
                           timeout=20, check=False, capture_output=True, text=True)
    except subprocess.TimeoutExpired as e:
        log("failed to restart the BoundBy units of %s (%s)" % (bus, e))


# restart the system.slice services in the kernel domain
def _restart_pass():
    if _kernel_units:
        log("host services in the kernel domain %s (caller=%s display-manager=%s)"
            % (" ".join("%s(pid %s)" % kv for kv in sorted(_kernel_units.items())),
               _CALLER_UNIT or "-", _DM_UNIT or "-"))
        for u in sorted(_kernel_units, key=_restart_order):
            if _restart_class(u, _CALLER_UNIT, _DM_UNIT) != "restart": continue
            log("restart %s" % u)
            try:
                rr = subprocess.run(["systemctl", "restart", "--no-block", "--job-mode=ignore-dependencies", u],
                                    timeout=20, check=False,
                                    capture_output=True, text=True)
            except subprocess.TimeoutExpired:
                log("systemctl restart %s timed out after 20s" % u)
                continue
            if rr.returncode != 0: log("restart %s rc=%s err=%r" % (u, rr.returncode, (rr.stderr or "")[:120]))
            if u in _BUS_UNITS:
                _restart_bus_dependents(u)
        _left = _units_still_kernel()
        _deadline = time.time() + 20
        while any(_restart_class(u, _CALLER_UNIT, _DM_UNIT) == "restart" for u in _left) \
                and time.time() < _deadline:
            time.sleep(1)
            _left = _units_still_kernel()
        log("restart pass pid1=%s kernel_domain=%s exempt=%s"
            % (_pid1_ctx(), " ".join(_leftovers(_left, _CALLER_UNIT, _DM_UNIT)) or "none",
               " ".join(sorted(set(_left) - set(_leftovers(_left, _CALLER_UNIT, _DM_UNIT)))) or "none"))
    else:
        log("0 host services in the kernel domain")



# return the user@ units whose systemd process is in the kernel domain
def _user_managers_still_kernel(cg_root="/sys/fs/cgroup/user.slice", proc="/proc"):
    in_kernel = {}
    for unit_dir in sorted(glob.glob(os.path.join(cg_root, "user-*.slice", "user@*.service"))):
        pids = []
        for sub in ("init.scope", ""):
            try:
                with open(os.path.join(unit_dir, sub, "cgroup.procs")) as f:
                    pids += f.read().split()
            except OSError:
                pass
        for pid in pids:
            try:
                with open("%s/%s/comm" % (proc, pid)) as f:
                    if f.read().strip() != "systemd":
                        continue
                with open("%s/%s/attr/current" % (proc, pid)) as f:
                    domain = f.read().strip("\0").strip()
            except OSError:
                continue
            if domain in ("kernel", "u:r:kernel:s0"):
                in_kernel[os.path.basename(unit_dir)] = pid
            break
    return in_kernel


# return the version systemctl --version prints, or 0
def _systemd_version():
    try:
        out = subprocess.run(["systemctl", "--version"], timeout=10, check=False,
                             capture_output=True, text=True).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0
    m = re.match(r"systemd (\d+)", out)
    return int(m.group(1)) if m else 0


# return whether systemctl --user is-system-running prints running or degraded
def _user_manager_answers(unit):
    uid = unit[len("user@"):-len(".service")]
    try:
        name = pwd.getpwuid(int(uid)).pw_name
        r = subprocess.run(["runuser", "-u", name, "--", "env", "XDG_RUNTIME_DIR=/run/user/%s" % uid,
                            "systemctl", "--user", "is-system-running"], timeout=5, check=False,
                           capture_output=True, text=True)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return False
    return r.stdout.strip() in ("running", "degraded")


# os.kill each in_kernel user manager with SIGRTMIN+25 and return the units left
def _reexec_user_managers(in_kernel, wait_s=10):
    for unit, pid in sorted(in_kernel.items()):
        log("re-exec %s (pid %s) with SIGRTMIN+25" % (unit, pid))
        try:
            os.kill(int(pid), signal.SIGRTMIN + 25)
        except (OSError, ValueError) as e:
            log("failed to signal %s (%s)" % (unit, e))
    deadline = time.time() + wait_s
    left = dict(in_kernel)
    while left:
        kernel = _user_managers_still_kernel()
        left = {u: p for u, p in left.items() if u in kernel or not _user_manager_answers(u)}
        if not left or time.time() >= deadline:
            break
        time.sleep(0.2)
    log("user managers left=%s"
        % (" ".join("%s(pid %s)" % kv for kv in sorted(left.items())) or "none"))
    return left


# return /sys/fs/selinux/enforce, or "" on OSError
def _enforce_value():
    try:
        with open("/sys/fs/selinux/enforce") as f:
            return f.read().strip()
    except OSError:
        return ""


# re-exec the kernel-domain user managers and return the units left
def _clear_user_managers():
    in_kernel = _user_managers_still_kernel()
    if not in_kernel:
        return in_kernel
    if _enforce_value() != "0":
        log("enforce is not 0, skipped the re-exec of %s" % " ".join(sorted(in_kernel)))
        return in_kernel
    version = _systemd_version()
    if version < 250:
        log("systemd %d is below 250, skipped the SIGRTMIN+25 re-exec of %s"
            % (version, " ".join(sorted(in_kernel))))
        return in_kernel
    return _reexec_user_managers(in_kernel)


_POLICY_REFUSED = "/run/rhizo-policy-refused"
_ENFORCE_RESULT = "/run/rhizo-enforce-result"


# write text to path through a temp file and os.replace
def _write_state(path, text):
    tmp = os.path.join(os.path.dirname(path), ".%s.tmp" % os.path.basename(path))
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# write the refusal records, kill the sandbox init and exit 1
def _refuse_enforce(left):
    reason = "%s still in the kernel domain" % ", ".join(sorted(left))
    log("refused enforce=1 (%s)" % reason)
    try:
        _write_state(_POLICY_REFUSED, "refused_by=rhizo-host-enforce\nreason=%s\n" % reason)
        if _NO_SANDBOX:
            _write_state(_ENFORCE_RESULT, "enforce=%s\nstill_in_kernel_domain=%s\n"
                         % (_enforce_value() or "?", ",".join(sorted(left))))
    except OSError as e:
        log("failed to write the refusal (%s)" % e)
    if _init_pid is not None:
        try:
            os.kill(_init_pid, signal.SIGKILL)
            log("killed sandbox init pid=%d" % _init_pid)
        except OSError as e:
            log("failed to kill sandbox init pid=%d (%s)" % (_init_pid, e))
    sys.exit(1)


# return /proc/<pid>/attr/current, or "" on OSError
def _pid_domain(pid, proc="/proc"):
    try:
        with open("%s/%s/attr/current" % (proc, pid)) as f:
            return f.read().strip("\0").strip()
    except OSError:
        return ""


# return the loginctl Class of session sid
def _session_class(sid):
    try:
        return subprocess.run(["loginctl", "show-session", sid, "-p", "Class", "--value"], timeout=10,
                              check=False, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


# return the session scopes with a kernel-domain process and a user Class
def _kernel_logins(cg_root="/sys/fs/cgroup/user.slice", proc="/proc"):
    names = []
    for scope in sorted(glob.glob(os.path.join(cg_root, "user-*.slice", "session-*.scope"))):
        try:
            with open(os.path.join(scope, "cgroup.procs")) as f:
                pids = f.read().split()
        except OSError:
            continue
        if not any(_pid_domain(p, proc) in ("kernel", "u:r:kernel:s0") for p in pids):
            continue
        sid = os.path.basename(scope)[len("session-"):-len(".scope")]
        if _session_class(sid) in ("background", "background-light", "manager", "manager-early", "none"):
            continue
        names.append("session %s (uid %s)" % (sid, os.path.basename(os.path.dirname(scope))[len("user-"):-len(".slice")]))
    return names


# return _kernel_logins(), or [] with RHIZO_RIG_LOAD_UNDER_LOGIN=1
def _logins_refusing_enforce():
    if os.environ.get("RHIZO_RIG_LOAD_UNDER_LOGIN") == "1":
        return []
    return _kernel_logins()


_logins_left = _logins_refusing_enforce()
if _logins_left:
    _refuse_enforce(_logins_left)
_user_managers_left = _clear_user_managers()
if _user_managers_left:
    _refuse_enforce(_user_managers_left)
_restart_pass()

try:
    open(_ns_path("/sys/fs/selinux/enforce"), "w").write("1")
    log("wrote 1 to the sandbox /sys/fs/selinux/enforce")
except _NoSandboxInit as e:
    log(("skipped the sandbox /sys/fs/selinux/enforce with --no-sandbox" if _NO_SANDBOX
         else "failed to write the sandbox /sys/fs/selinux/enforce (%s)" % e))
except OSError as e:
    log("failed to write the sandbox /sys/fs/selinux/enforce (%s)" % e)

try:
    _census = []
    for _e in (sorted(os.listdir("/proc")) if _first_boot else []):
        if not _e.isdigit(): continue
        try:
            with open("/proc/%s/attr/current" % _e) as _f:
                _c = _f.read().strip("\0").strip()
            with open("/proc/%s/comm" % _e) as _f:
                _cm = _f.read().strip()
            with open("/proc/%s/stat" % _e) as _f:
                _fields = _f.read().rsplit(")", 1)[1].split()
            _ppid = _fields[1]
            _stt = _fields[19] if len(_fields) > 19 else "?"
        except (OSError, IndexError):
            continue
        _census.append("%s(ppid %s,start %s) %s = %s" % (_e, _ppid, _stt, _cm, _c))
    if _first_boot:
        log("processes before enforce=1 (%d)\n    %s" % (len(_census), "\n    ".join(_census)))
    else:
        log("skipped the pre-enforce process list with ctx u:r:rhizo_host:s0")
except OSError as e:
    log("pre-enforce process list failed (%s)" % e)

_RESIDUE_ROOTS = ("/system_ext","/product","/vendor","/dev",
                   "/system/apex","/system/bin","/sys/fs/selinux",
                   "/linkerconfig","/metadata")
_RESIDUE_BAD = ("u:object_r:tmpfs:s0", "u:object_r:unlabeled:s0")

if not _NO_SANDBOX:
    relabel_staged_files()
relabel_flat_trees()
try:
    _residue_enforcing = open("/sys/fs/selinux/enforce").read().strip() == "1"
except OSError:
    _residue_enforcing = False
try:
    _residue = []
    _unreadable = []
    _rchecked = 0
    _nsprefix = _ns_path("")
    if _residue_enforcing:
        log("skipped the pre-enforce residue check with enforce 1")
    for _rroot in ([] if _residue_enforcing else _RESIDUE_ROOTS):
        _rbase = _ns_path(_rroot)
        if not os.path.exists(_rbase): continue
        try: _rbase_dev = os.lstat(_rbase).st_dev
        except OSError: continue
        _rstack = [_rbase]
        while _rstack:
            _rp = _rstack.pop()
            _rchecked += 1
            try:
                _rlb = os.getxattr(_rp, "security.selinux", follow_symlinks=False).decode().rstrip("\0")
            except OSError as e:
                _rlb = None
                _unreadable.append("%s getxattr failed (%s)" %
                                    (_rp[len(_nsprefix):], errno.errorcode.get(e.errno, e.errno)))
            if _rlb in _RESIDUE_BAD:
                _residue.append("%s = %s" % (_rp[len(_nsprefix):], _rlb))
            if os.path.islink(_rp) or not os.path.isdir(_rp): continue
            try:
                if os.lstat(_rp).st_dev != _rbase_dev: continue
                for _rname in os.listdir(_rp): _rstack.append(os.path.join(_rp, _rname))
            except OSError as e:
                _unreadable.append("%s listdir failed (%s)" %
                                    (_rp[len(_nsprefix):], errno.errorcode.get(e.errno, e.errno)))
    if _residue:
        log("%d of %d objects are tmpfs or unlabeled\n    %s" %
            (len(_residue), _rchecked, "\n    ".join(sorted(_residue))))
    if _unreadable:
        log("getxattr or listdir failed on %d of %d objects\n    %s" %
            (len(_unreadable), _rchecked, "\n    ".join(sorted(_unreadable))))
    if not _residue and not _unreadable and not _residue_enforcing:
        log("0 of %d objects are tmpfs or unlabeled" % _rchecked)
except _NoSandboxInit as e:
    log(("skipped the pre-enforce residue check with --no-sandbox" if _NO_SANDBOX
         else "pre-enforce residue check failed (%s)" % e))
except OSError as e:
    log("pre-enforce residue check failed (%s)" % e)


try:
    _already_enforcing = open("/sys/fs/selinux/enforce").read().strip() == "1"
except OSError:
    _already_enforcing = False
if _already_enforcing:
    log("/sys/fs/selinux/enforce is already 1")
elif os.environ.get("RHIZO_ENFORCE_EARLY") != "1":
    _deadline = time.time() + 300
    _found = False
    while time.time() < _deadline:
        if _boot_marker_seen():
            _found = True
            break
        time.sleep(0.5)
    log("sys.boot_completed marker %s" % ("found" if _found else "missing after 300s"))

_post_restart_kernel = _leftovers(_units_still_kernel(), _CALLER_UNIT, _DM_UNIT)

if not _already_enforcing:
    _user_managers_left = _clear_user_managers()
    if _user_managers_left:
        _refuse_enforce(_user_managers_left)
    _logins_left = _logins_refusing_enforce()
    if _logins_left:
        _refuse_enforce(_logins_left)
    try:
        open("/sys/fs/selinux/enforce","w").write("1")
        log("wrote 1 to /sys/fs/selinux/enforce enforce=%s" %
            open("/sys/fs/selinux/enforce").read().strip())
    except OSError as e:
        log("failed to write /sys/fs/selinux/enforce (%s)" % e)
    if _enforce_value() == "1":
        try:
            os.unlink(_POLICY_REFUSED)
        except OSError:
            pass

if _NO_SANDBOX:
    try:
        _enforce_now = open("/sys/fs/selinux/enforce").read().strip()
    except OSError:
        _enforce_now = "?"
    try:
        _result_tmp = "/run/.rhizo-enforce-result.tmp"
        with open(_result_tmp, "w") as _ff:
            _ff.write("enforce=%s\n" % _enforce_now)
            _ff.write("still_in_kernel_domain=%s\n" % ",".join(sorted(_post_restart_kernel)))
        os.replace(_result_tmp, "/run/rhizo-enforce-result")
        log("wrote /run/rhizo-enforce-result enforce=%s still_in_kernel_domain=%s"
            % (_enforce_now, ",".join(sorted(_post_restart_kernel)) or "none"))
    except OSError as e:
        log("failed to write /run/rhizo-enforce-result (%s)" % e)

try:
    subprocess.Popen(["/bin/sh", "@RHIZO_PAYLOAD_DIR@/rhizo-avc-capture.sh", "@RHIZO_LOG_DIR@/rhizo-avc.log"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    log("started rhizo-avc-capture.sh -> @RHIZO_LOG_DIR@/rhizo-avc.log")
except Exception as e:
    log("failed to start rhizo-avc-capture.sh (%r)" % e)

after_enforce_jobs()
