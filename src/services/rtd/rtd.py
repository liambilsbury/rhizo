#!/usr/bin/env python3
"""host service for rt.budgets and rt.contain"""
import argparse
import collections
import ctypes
import json
import math
import os
import re
import selectors
import signal
import socket
import struct
import sys
import time

MAX_PACKET = 4096
INT64_MAX = 2 ** 63 - 1
REQUIRED_PEER_CTX = "u:r:rhizo_power:s0"
REFUSALS_MAX = 32
MIN_SHARE = 0.15
KEEP_SHARE = 0.08
SHARE_WINDOW_S = 1.0
IDLE_RELEASE_S = 1.0
MIN_THREAD_RUNTIME_NS = 200_000
HELPER_COMM_PREFIX = "hwuiTask"
BINDER_HELPER_RUNTIME_NS = MIN_THREAD_RUNTIME_NS
FRAME_CPU_HEADROOM = 1.25
FRAME_INTERVAL_HISTORY = 32
FRAME_PERIOD_STEPS = 4
FRAME_PERIOD_MAX_TARGETS = 4
REAPPLY_RUNTIME_DELTA = 0.10
REAPPLY_MIN_INTERVAL_S = 0.100
RESCAN_INTERVAL_S = 1.0
STATUS_WRITE_INTERVAL_S = 0.5
DRAIN_PASSES_MAX = 64
HISTORY_MAX = 16
SAMPLE_GAP_MIN_NS = 1_000_000

SELF_RESERVE_RUNTIME_NS = 2_000_000
SELF_RESERVE_PERIOD_NS = int(REAPPLY_MIN_INTERVAL_S * 1_000_000_000)

DEFAULT_SOCKET = "/run/rhizo-rt/rtd"
DEFAULT_STATUS_PATH = "/run/rhizo-rtd/status.json"
QUOTA_RECORD_NAME = "quotas.json"

CGROUP_FS = "/sys/fs/cgroup"
INIT_CGROUP_LEAF = "init"
UNIT_CGROUP_CHILD = "android"
TENANT_JOINT_CAP = 0.9
DEDUCT_STEP_BW = 0.05
QUOTA_RAISE_MIN_S = 10.0
CPU_MAX_MIN_QUOTA_US = 1000
BW_EPS = 1e-9
RECLAIM_OVERRUN_MARGIN = 0.02
DEMAND_LOG_MIN_S = 10.0
HARD_PERIOD_NS = 2_000_000
HARD_PERIOD_ENV = "RHIZO_RTD_HARD_PERIOD"
CONTAIN_HEADROOM = 1.25
CONTAIN_RUN_HEADROOM = 2
CONTAIN_MIN_WINDOW_S = 0.5

SCHED_OTHER = 0
SCHED_FIFO = 1
SCHED_RR = 2
SCHED_BATCH = 3
SCHED_DEADLINE = 6
_POLICY_NAME = {SCHED_OTHER: "other", SCHED_BATCH: "batch"}
_POLICY_FOR_NAME = {"other": SCHED_OTHER, "batch": SCHED_BATCH}


def thread_is_eligible(policy):
    """return true for SCHED_OTHER and SCHED_BATCH"""
    return policy in _POLICY_FOR_NAME.values()


def is_fifo_rr(policy):
    """return true for SCHED_FIFO and SCHED_RR"""
    return policy in (SCHED_FIFO, SCHED_RR)


_RT_POLICY_NAME = {SCHED_FIFO: "fifo", SCHED_RR: "rr"}
_RT_POLICY_FOR_NAME = {"fifo": SCHED_FIFO, "rr": SCHED_RR}
ANDROID_INIT_CTX = "u:r:init:s0"
ANDROID_INIT_ARGV = [b"/system/bin/init", b"second_stage"]
RHIZO_STACK_RE = re.compile(
    r"^/(rhizo(-[0-9]+)?|system\.slice/(system-androidd\.slice/)?androidd(@[0-9]+)?\.service/android)/")
AID_SYSTEM = 1000
POWER_HAL_PATH = "/vendor/bin/hw/rhizo-power-service"


def _in_sandbox_ns(view, pid, namespaces):
    """return whether view.ns_ino(pid) is in namespaces"""
    return view.ns_ino(pid) in namespaces


def _contain_restore_args(ct):
    """return ct.prior_policy, 0 and ct.prior_priority"""
    return ct.prior_policy, 0, ct.prior_priority


BINDER_POOL_RE = re.compile(r"^binder:(\d+)_\d+$")


def _binder_pool_tgid(comm):
    """return the pid in a binder comm"""
    m = BINDER_POOL_RE.match(comm)
    return int(m.group(1)) if m else None


def is_helper(comm, tgid_ns):
    """return whether comm starts with hwuiTask or matches binder:<tgid_ns>_N"""
    return comm.startswith(HELPER_COMM_PREFIX) or _binder_pool_tgid(comm) == tgid_ns


def helper_runtime_ns(comm, samples, period_ns):
    """return the runtime for hwuiTask and binder threads"""
    if comm.startswith(HELPER_COMM_PREFIX):
        return frame_cpu_runtime_ns(samples, period_ns) or MIN_THREAD_RUNTIME_NS
    return BINDER_HELPER_RUNTIME_NS


SCHED_FLAG_RESET_ON_FORK = 0x01
SCHED_FLAG_RECLAIM = 0x02

SYS_SCHED_SETATTR = 314
SYS_SCHED_GETATTR = 315

SID_RE = re.compile(r"^[^\s:]+$")


def log(msg):
    """write a message to stderr"""
    print(msg, file=sys.stderr, flush=True)


class ProtocolError(Exception):
    """exception for a malformed wire message"""


LIBC = ctypes.CDLL("libc.so.6", use_errno=True)


class SchedAttr(ctypes.Structure):
    """layout of struct sched_attr"""
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("sched_policy", ctypes.c_uint32),
        ("sched_flags", ctypes.c_uint64),
        ("sched_nice", ctypes.c_int32),
        ("sched_priority", ctypes.c_uint32),
        ("sched_runtime", ctypes.c_uint64),
        ("sched_deadline", ctypes.c_uint64),
        ("sched_period", ctypes.c_uint64),
    ]


SCHED_ATTR_SIZE = ctypes.sizeof(SchedAttr)


def sched_setattr(tid, policy, flags=0, nice=0, priority=0, runtime=0, deadline=0, period=0):
    """call sched_setattr on a host tid"""
    attr = SchedAttr(size=SCHED_ATTR_SIZE, sched_policy=policy, sched_flags=flags,
                      sched_nice=nice, sched_priority=priority, sched_runtime=runtime,
                      sched_deadline=deadline, sched_period=period)
    ctypes.set_errno(0)
    rc = LIBC.syscall(SYS_SCHED_SETATTR, ctypes.c_int(tid), ctypes.byref(attr), ctypes.c_uint(0))
    if rc < 0:
        return False, ctypes.get_errno()
    return True, 0


def sched_getattr(tid):
    """call sched_getattr on a host tid"""
    attr = SchedAttr(size=SCHED_ATTR_SIZE)
    ctypes.set_errno(0)
    rc = LIBC.syscall(SYS_SCHED_GETATTR, ctypes.c_int(tid), ctypes.byref(attr),
                       ctypes.c_uint(SCHED_ATTR_SIZE), ctypes.c_uint(0))
    if rc < 0:
        return None, ctypes.get_errno()
    return attr, 0


def grant_deadline(tid, runtime_ns, period_ns, reclaim=True):
    """set SCHED_DEADLINE on a thread"""
    flags = SCHED_FLAG_RESET_ON_FORK | (SCHED_FLAG_RECLAIM if reclaim else 0)
    return sched_setattr(tid, SCHED_DEADLINE, flags=flags,
                          runtime=runtime_ns, deadline=period_ns, period=period_ns)


def hard_grant(runtime_ns, period_ns, hard_period_ns=HARD_PERIOD_NS):
    """return runtime and period at hard_period_ns"""
    if hard_period_ns is None or period_ns <= hard_period_ns:
        return runtime_ns, period_ns
    return max(DL_RUNTIME_MIN_NS, runtime_ns * hard_period_ns // period_ns), hard_period_ns


def load_hard_period(environ=os.environ):
    """return the name and period for RHIZO_RTD_HARD_PERIOD, or None"""
    return {None: ("2ms", HARD_PERIOD_NS), "2ms": ("2ms", HARD_PERIOD_NS),
            "frame": ("frame", None)}.get(environ.get(HARD_PERIOD_ENV))


def reserve_self(tid, runtime_ns=SELF_RESERVE_RUNTIME_NS, period_ns=SELF_RESERVE_PERIOD_NS):
    """reserve SCHED_DEADLINE bandwidth for a thread"""
    return sched_setattr(tid, SCHED_DEADLINE, flags=SCHED_FLAG_RECLAIM,
                          runtime=runtime_ns, deadline=period_ns, period=period_ns)


DL_RUNTIME_MIN_NS = 1 << 10
PERIOD_MAX_PATH = "/proc/sys/kernel/sched_deadline_period_max_us"


def max_period_ns(path=PERIOD_MAX_PATH):
    """return sched_deadline_period_max_us x 1000"""
    with open(path, "rb", buffering=0) as f:
        return int(f.read().strip()) * 1000


def min_bw_units(period_ns):
    """convert the minimum runtime to bandwidth units"""
    return (DL_RUNTIME_MIN_NS << 20) // period_ns


def revoke_to_prior(tid, policy, nice, priority=0):
    """restore a thread to the prior policy, nice and priority"""
    try:
        period = max_period_ns()
    except (OSError, ValueError) as e:
        log("tid=%d failed to read %s (%s)" % (tid, PERIOD_MAX_PATH, e))
        return False, getattr(e, "errno", 0) or 22
    ok, errno = sched_setattr(tid, SCHED_DEADLINE, flags=SCHED_FLAG_RESET_ON_FORK,
                              runtime=DL_RUNTIME_MIN_NS, deadline=period, period=period)
    if not ok:
        return ok, errno
    return sched_setattr(tid, policy, nice=nice, priority=priority)


def set_rt_policy(tid, policy, priority):
    """set SCHED_FIFO or SCHED_RR on a thread"""
    return sched_setattr(tid, policy, priority=priority)


def online_cpu_count(path="/sys/devices/system/cpu/online"):
    """return the number of online CPUs"""
    try:
        with open(path) as f:
            spec = f.read().strip()
        total = 0
        for part in spec.split(","):
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-")
                total += int(b) - int(a) + 1
            else:
                total += 1
        if total > 0:
            return total
    except (OSError, ValueError):
        pass
    return os.cpu_count() or 1


def cap_bandwidth(cap_percent, cpus):
    """return the CPU bandwidth cap in CPUs"""
    return (cap_percent / 100.0) * cpus


def bandwidth(runtime_ns, period_ns):
    """return the bandwidth fraction of a runtime in a period"""
    return runtime_ns / period_ns if period_ns > 0 else 0.0


def percentile(values, q):
    """return the nearest-rank percentile of values"""
    ordered = sorted(values)
    n = len(ordered)
    return ordered[min(n - 1, max(0, math.ceil(q * n) - 1))]


def p90(values):
    """return the 90th percentile of values"""
    return percentile(values, 0.9)


def frame_cpu_ns(samples):
    """return the CPU time per frame"""
    if not samples:
        return None
    return max(p90(samples), sum(samples) / len(samples))


def frame_cpu_runtime_ns(samples, period_ns):
    """return the runtime to reserve per frame"""
    need = frame_cpu_ns(samples)
    hi = 0.9 * period_ns
    if need is None or hi < MIN_THREAD_RUNTIME_NS:
        return None
    return int(max(MIN_THREAD_RUNTIME_NS, min(hi, FRAME_CPU_HEADROOM * need)))


def frame_period_ns(intervals, target_ns):
    """return the grant period for a session"""
    if not intervals or target_ns <= 0:
        return target_ns
    steps = sum(intervals) * FRAME_PERIOD_STEPS // (len(intervals) * target_ns)
    steps = max(FRAME_PERIOD_STEPS, min(FRAME_PERIOD_STEPS * FRAME_PERIOD_MAX_TARGETS, steps))
    return target_ns * steps // FRAME_PERIOD_STEPS


def thread_share(cpu_delta_ns, total_delta_ns):
    """return a thread's share of session CPU time"""
    if total_delta_ns <= 0:
        return 0.0
    return cpu_delta_ns / total_delta_ns


def next_held_shares(held, window_shares):
    """return the thread shares at or above threshold"""
    return {tid: sh for tid, sh in window_shares.items()
            if sh >= (KEEP_SHARE if tid in held else MIN_SHARE)}


def rate_limit_ok(last_apply_s, now_s, min_interval_s=REAPPLY_MIN_INTERVAL_S):
    """return whether now_s - last_apply_s >= min_interval_s"""
    return (now_s - last_apply_s) >= min_interval_s


def plan_grants(requests, cap_bw):
    """plan thread runtimes under the bandwidth cap"""
    best = {}
    for period_ns, runtimes in requests:
        for tid, rt in runtimes.items():
            if tid not in best or bandwidth(rt, period_ns) > bandwidth(*best[tid]):
                best[tid] = (rt, period_ns)
    requested_bw = sum(bandwidth(rt, period) for rt, period in best.values())
    if requested_bw <= cap_bw:
        return best, requested_bw, requested_bw, False
    floors = {tid: min(rt, MIN_THREAD_RUNTIME_NS) for tid, (rt, _period) in best.items()}
    floor_bw = sum(bandwidth(floors[tid], period) for tid, (_rt, period) in best.items())
    if floor_bw > cap_bw:
        kept, used = {}, 0.0
        for tid, (_rt, period) in sorted(best.items(), key=lambda kv: (bandwidth(floors[kv[0]], kv[1][1]), kv[0])):
            if used + bandwidth(floors[tid], period) <= cap_bw:
                kept[tid] = (floors[tid], period)
                used += bandwidth(floors[tid], period)
        return kept, requested_bw, used, True
    scale = (cap_bw - floor_bw) / (requested_bw - floor_bw)
    planned = {tid: (floors[tid] + int((rt - floors[tid]) * scale + 1e-6), period) for tid, (rt, period) in best.items()}
    return planned, requested_bw, sum(bandwidth(rt, period) for rt, period in planned.values()), True


def parse_cpu_max(text):
    """parse a cpu.max line"""
    parts = text.split()
    if (len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0
            or not (parts[0] == "max" or parts[0].isdigit())):
        raise ValueError("failed to parse cpu.max line %r" % text)
    return (None if parts[0] == "max" else int(parts[0])), int(parts[1])


def format_cpu_max(cpu_max):
    """format a quota and period as a cpu.max value"""
    quota, period = cpu_max
    return "%s %d" % ("max" if quota is None else quota, period)


def tenant_weight(cpu_max, cpus):
    """return a tenant's size in CPUs"""
    if cpu_max is None or cpu_max[0] is None:
        return float(cpus)
    return cpu_max[0] / cpu_max[1]


def plan_slices(tenants, budgets_cap_bw, contain_cap_bw):
    """split the bandwidth caps across tenants"""
    total = sum(weight for weight, _capped in tenants.values())
    out = {}
    for key, (weight, capped) in tenants.items():
        share = weight / total
        budgets, contain = budgets_cap_bw * share, contain_cap_bw * share
        if capped and budgets + contain > TENANT_JOINT_CAP * weight:
            scale = TENANT_JOINT_CAP * weight / (budgets + contain)
            budgets, contain = budgets * scale, contain * scale
        out[key] = (budgets, contain)
    return out


def round_up_bw(reserved_bw):
    """round reserved_bw up in DEDUCT_STEP_BW steps"""
    return math.ceil(reserved_bw / DEDUCT_STEP_BW - BW_EPS) * DEDUCT_STEP_BW if reserved_bw > BW_EPS else 0.0


def next_deducted_bw(deducted_bw, reserved_bw, last_raise_s, now_s, max_deducted_bw):
    """return the bandwidth to take from cpu.max, or None"""
    need = round_up_bw(reserved_bw)
    ceiling = max(max_deducted_bw, reserved_bw)
    if reserved_bw > deducted_bw + BW_EPS:
        return min(need + DEDUCT_STEP_BW, ceiling)
    if deducted_bw <= BW_EPS or now_s - last_raise_s < QUOTA_RAISE_MIN_S:
        return None
    if reserved_bw <= BW_EPS:
        return 0.0
    if deducted_bw - need >= 2 * DEDUCT_STEP_BW - BW_EPS:
        return min(need + DEDUCT_STEP_BW, ceiling)
    return None


def reduced_quota_us(configured, deducted_bw):
    """return the cpu.max quota without deducted_bw"""
    quota, period = configured
    return min(quota, max(CPU_MAX_MIN_QUOTA_US, quota - math.ceil(deducted_bw * period - 1e-6)))


def ceiling_cgroup(init_cgroup):
    """trim the leaf cgroup from a cgroup path"""
    path = init_cgroup.strip()
    if path.endswith(" (deleted)"):
        return None
    for leaf in (INIT_CGROUP_LEAF, UNIT_CGROUP_CHILD):
        if path.endswith("/" + leaf):
            path = path[:-len(leaf) - 1]
    return path.rstrip("/") or None


def contain_thread_runtime_ns(rate, period_ns, ceiling_ns, run_ns=None):
    """return the runtime for a contained thread"""
    return int(min(ceiling_ns, max(MIN_THREAD_RUNTIME_NS, rate * period_ns * CONTAIN_HEADROOM,
                                   CONTAIN_RUN_HEADROOM * (run_ns or 0))))


def _nonneg_int(token, what):
    """parse a non-negative 64-bit integer"""
    if not token.isdigit():
        raise ProtocolError("%s %r is not a non-negative integer" % (what, token))
    if len(token) > 19 or int(token) > INT64_MAX:
        raise ProtocolError("%s of %d digits exceeds INT64_MAX" % (what, len(token)))
    return int(token)


def _id_list(token, what):
    """parse a comma-separated list of non-negative integers"""
    pieces = token.split(",") if token else []
    if not pieces or any(p == "" for p in pieces):
        raise ProtocolError("%s %r is empty or has an empty element" % (what, token))
    return [_nonneg_int(p, what) for p in pieces]


def _sid(token):
    """check and return a session id"""
    if not SID_RE.match(token):
        raise ProtocolError("sid %r does not match SID_RE" % token)
    return token


def parse_message(line):
    """parse a wire line into a dict"""
    parts = line.split()
    if not parts:
        raise ProtocolError("empty message")
    cmd = parts[0]
    if cmd == "open":
        if len(parts) != 6:
            raise ProtocolError("open has %d arguments, expected 5" % (len(parts) - 1))
        return {"cmd": "open", "sid": _sid(parts[1]), "tgid": _nonneg_int(parts[2], "tgid"),
                "uid": _nonneg_int(parts[3], "uid"), "target_ns": _nonneg_int(parts[4], "target_ns"),
                "tids": _id_list(parts[5], "tid list")}
    if cmd == "threads":
        if len(parts) != 3:
            raise ProtocolError("threads has %d arguments, expected 2" % (len(parts) - 1))
        return {"cmd": "threads", "sid": _sid(parts[1]), "tids": _id_list(parts[2], "tid list")}
    if cmd == "target":
        if len(parts) != 3:
            raise ProtocolError("target has %d arguments, expected 2" % (len(parts) - 1))
        return {"cmd": "target", "sid": _sid(parts[1]), "target_ns": _nonneg_int(parts[2], "target_ns")}
    if cmd == "actual":
        if len(parts) != 3:
            raise ProtocolError("actual has %d arguments, expected 2" % (len(parts) - 1))
        return {"cmd": "actual", "sid": _sid(parts[1]),
                "durations_ns": _id_list(parts[2], "actual duration list")}
    if cmd in ("pause", "resume", "close"):
        if len(parts) != 2:
            raise ProtocolError("%s has %d arguments, expected 1" % (cmd, len(parts) - 1))
        return {"cmd": cmd, "sid": _sid(parts[1])}
    raise ProtocolError("unknown command %r" % cmd)


class RealProcView:
    def pids(self):
        """return the process ids listed in /proc"""
        try:
            return [int(n) for n in os.listdir("/proc") if n.isdigit()]
        except OSError:
            return []

    def tids_of(self, pid):
        """return the thread ids of a process"""
        try:
            return [int(n) for n in os.listdir("/proc/%d/task" % pid) if n.isdigit()]
        except OSError:
            return []

    def _status_field(self, tid, name):
        """return the fields of a /proc/<tid>/status line"""
        try:
            with open("/proc/%d/status" % tid) as f:
                for line in f:
                    if line.startswith(name + ":"):
                        return line.split()[1:]
        except OSError:
            return None
        return None

    def nspid_last(self, tid):
        """return the last namespace thread id of a thread, or None"""
        fields = self._status_field(tid, "NSpid")
        if not fields:
            return None
        try:
            return int(fields[-1])
        except ValueError:
            return None

    def ns_ino(self, tid):
        """return the pid namespace inode of a thread, or None"""
        try:
            return os.stat("/proc/%d/ns/pid" % tid).st_ino
        except OSError:
            return None

    def tgid_of(self, tid):
        """return the thread group id of a thread, or None"""
        fields = self._status_field(tid, "Tgid")
        if not fields:
            return None
        try:
            return int(fields[0])
        except ValueError:
            return None

    def real_uid(self, tid):
        """return the real user id of a thread, or None"""
        fields = self._status_field(tid, "Uid")
        if not fields:
            return None
        try:
            return int(fields[0])
        except ValueError:
            return None

    def comm(self, tid):
        """return the command name of a thread, or an empty string"""
        try:
            with open("/proc/%d/comm" % tid) as f:
                return f.read().strip()
        except OSError:
            return ""

    def schedstat_sum_exec(self, tid):
        """return the total run time of a thread from schedstat"""
        try:
            with open("/proc/%d/schedstat" % tid) as f:
                fields = f.read().split()
            return int(fields[0])
        except (OSError, IndexError, ValueError):
            return None

    def schedstat_run(self, tid):
        """read sum_exec_ns and pcount from schedstat"""
        try:
            with open("/proc/%d/schedstat" % tid) as f:
                fields = f.read().split()
            return int(fields[0]), int(fields[2])
        except (OSError, IndexError, ValueError):
            return None

    def sched_probe(self, tid):
        """read the scheduling attributes of a thread"""
        attr, errno = sched_getattr(tid)
        if attr is None:
            return None
        return attr.sched_policy, attr.sched_nice, attr.sched_priority

    def start_time(self, tid):
        """return a thread's start time in ticks"""
        try:
            with open("/proc/%d/stat" % tid) as f:
                stat = f.read()
            return int(stat[stat.rindex(")") + 2:].split()[19])
        except (OSError, ValueError, IndexError):
            return None

    def context(self, pid):
        """return the security context of a process"""
        return read_proc_attr_current(pid)

    def cmdline(self, pid):
        """return the argv of a process"""
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                return f.read().split(b"\0")
        except OSError:
            return []

    def exe_id(self, pid):
        """return the device and inode of a process's executable"""
        try:
            st = os.stat("/proc/%d/exe" % pid)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def root_file_id(self, pid, path):
        """return the device and inode of a path under a process's root"""
        try:
            st = os.stat("/proc/%d/root%s" % (pid, path))
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def cgroup_path(self, pid):
        """return the cgroup2 path of a process"""
        try:
            with open("/proc/%d/cgroup" % pid) as f:
                for line in f:
                    if line.startswith("0::"):
                        return line[3:].rstrip("\n")
        except OSError:
            return None
        return None


def translate_tgid(view, ns_ino, tgid_ns):
    """return the host tgid for a sandbox tgid"""
    for pid in view.pids():
        if view.ns_ino(pid) == ns_ino and view.nspid_last(pid) == tgid_ns:
            return pid
    return None


def translate_tid(view, ns_ino, host_tgid, tid_ns, uid):
    """return the host tid for a sandbox tid"""
    candidate = None
    for pid in view.pids():
        if view.ns_ino(pid) != ns_ino:
            continue
        for tid in view.tids_of(pid):
            if view.nspid_last(tid) == tid_ns:
                candidate = tid
                break
        if candidate is not None:
            break
    if candidate is None:
        return None, "no host thread maps sandbox tid %d in this peer's namespace" % tid_ns
    owner_tgid = view.tgid_of(candidate)
    if owner_tgid != host_tgid:
        return None, ("tid %d tgid=%s is not session host tgid %s"
                       % (tid_ns, owner_tgid, host_tgid))
    real_uid = view.real_uid(candidate)
    if real_uid != uid:
        return None, "tid %d real uid=%s is not session uid %d" % (tid_ns, real_uid, uid)
    return candidate, None


def so_peercred(conn):
    """return the pid, uid and gid of the peer of a socket"""
    data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", data)
    return pid, uid, gid


def read_proc_attr_current(pid):
    """return the security context of a process"""
    try:
        with open("/proc/%d/attr/current" % pid) as f:
            return f.read().strip("\0").strip()
    except OSError:
        return None


def read_cgroup_file(path):
    """read a cgroup file unbuffered"""
    with open(path, "rb", buffering=0) as f:
        return f.read().decode()


def write_cgroup_file(path, text):
    """write text to a cgroup file"""
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def write_status_atomic(path, status):
    """write status as JSON to path.tmp.<pid> and replace path"""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(status, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def build_status(cpus, cap_percent, cap_bw, granted_bw, sessions, refusals, grants=None, tenants=None):
    """build the status dictionary from the caps, grants and sessions"""
    return {
        "cpus": cpus,
        "cap_percent": cap_percent,
        "cap_bw": cap_bw,
        "granted_bw": granted_bw,
        "grants": {str(tid): [rt, period] for tid, (rt, period, _prior) in (grants or {}).items()},
        "sessions": sessions,
        "refusals": list(refusals),
        "tenants": tenants or {},
    }


class RefusalLog:
    """log of refusal and cap lines"""

    def __init__(self, maxlen=REFUSALS_MAX):
        """create a deque of at most maxlen lines"""
        self._d = collections.deque(maxlen=maxlen)
        self._last = {}

    def record(self, line, key=None):
        """append a line to the refusal log unless the line equals the last line for key"""
        if self._last.get(key) == line:
            return
        self._last[key] = line
        self._d.append(line)
        log(line)

    def snapshot(self):
        """return the recorded refusal lines"""
        return list(self._d)


def refuse_peer(refusals, pid, ctx, reason=None):
    """record a refused peer"""
    refusals.record("refused peer pid=%d ctx=%r" % (pid, ctx) + ("" if reason is None else " why=%s" % reason))


def refuse_tid(refusals, tid, sid_key, reason):
    """record a refused thread and the reason"""
    refusals.record("refused tid=%d session=%s: %s" % (tid, sid_key, reason))


def record_cap_decision(refusals, requested_bw, granted_bw, cap_bw, pool, tenant):
    """record a bandwidth cap decision for a pool and tenant"""
    refusals.record("cap: requested=%.6f granted=%.6f cap=%.6f pool=%s tenant=%s"
                    % (requested_bw, granted_bw, cap_bw, pool, tenant), key=(pool, tenant))


class Thread:
    __slots__ = ("ns_tid", "comm", "policy", "prior")

    def __init__(self, ns_tid, comm, policy, prior):
        """set the thread fields"""
        self.ns_tid = ns_tid
        self.comm = comm
        self.policy = policy
        self.prior = prior

    def to_status(self, grant):
        """return the status entry of a thread and grant"""
        return {"ns_tid": self.ns_tid, "comm": self.comm,
                "policy": "deadline" if grant else self.policy,
                "runtime_ns": grant[0] if grant else 0, "prior": self.prior}


class ContainedThread:
    """record of a contained thread"""
    __slots__ = ("ns_tid", "comm", "prior_policy", "prior_priority", "tenant", "sample_t", "sample_ns",
                 "sample_pc", "rate", "run_ns", "unreadable", "sized_by")

    def __init__(self, ns_tid, comm, prior_policy, prior_priority, tenant=None):
        """set the contained thread fields"""
        self.ns_tid = ns_tid
        self.comm = comm
        self.prior_policy = prior_policy
        self.prior_priority = prior_priority
        self.tenant = tenant
        self.sample_t = None
        self.sample_ns = None
        self.sample_pc = None
        self.rate = None
        self.run_ns = None
        self.unreadable = False
        self.sized_by = None

    def to_status(self, grant):
        """return the status entry of a contained thread"""
        return {"ns_tid": self.ns_tid, "comm": self.comm,
                "policy": "deadline" if grant else _RT_POLICY_NAME.get(self.prior_policy, "?"),
                "runtime_ns": grant[0] if grant else 0, "cpu_rate": self.rate, "cpu_run_ns": self.run_ns, "sized_by": self.sized_by,
                "prior": "%s:%d" % (_RT_POLICY_NAME.get(self.prior_policy, "?"), self.prior_priority)}


class Session:
    def __init__(self, sid, conn_id, peer_pid, tgid_ns, host_tgid, uid, period_ns):
        """set the session fields"""
        self.sid = sid
        self.conn_id = conn_id
        self.peer_pid = peer_pid
        self.tgid_ns = tgid_ns
        self.host_tgid = host_tgid
        self.uid = uid
        self.period_ns = period_ns
        self.state = "active"
        self.threads = {}
        self.history = collections.deque(maxlen=HISTORY_MAX)
        self.frame_cpu = {}
        self.frame_interval = collections.deque(maxlen=FRAME_INTERVAL_HISTORY)
        self.reports = collections.deque(maxlen=2 * HISTORY_MAX)
        self.report_schedstat = {}
        self.sample_time = None
        self.frames_since_sample = 0
        self.prev_schedstat = {}
        self.window_start = None
        self.held = {}
        self.last_actual = None
        self.helpers = {}
        self.helpers_for = frozenset()
        self.helpers_scanned = None

    def idle(self, now):
        """return whether last_actual is None or older than IDLE_RELEASE_S"""
        return self.last_actual is None or now - self.last_actual > IDLE_RELEASE_S

    def grant_period_ns(self):
        """return the period to grant for the session's frame interval"""
        return frame_period_ns(self.frame_interval, self.period_ns)

    def drop_thread(self, tid):
        """delete tid from frame_cpu and report_schedstat"""
        self.frame_cpu.pop(tid, None)
        self.report_schedstat.pop(tid, None)

    def thread_status(self, tid, th, grants):
        """return the status entry of a thread with frame_cpu_ns"""
        out = th.to_status(grants.get(tid))
        out["frame_cpu_ns"] = frame_cpu_ns(self.frame_cpu.get(tid))
        return out

    def to_status(self, grants, now):
        """return the status entry of a session"""
        state = "idle" if self.state == "active" and self.idle(now) else self.state
        return {
            "peer_pid": self.peer_pid, "tgid_ns": self.tgid_ns, "uid": self.uid,
            "state": state, "period_ns": self.period_ns,
            "frame_interval_mean_ns": sum(self.frame_interval) // len(self.frame_interval) if self.frame_interval else None,
            "grant_period_ns": self.grant_period_ns(),
            "reports": [[round((t - self.reports[-1][0]) * 1e3, 3), n] for t, n in self.reports],
            "reported_p90_ns": p90(self.history) if self.history else 0,
            "threads": {str(tid): self.thread_status(tid, th, grants) for tid, th in self.threads.items()},
            "helpers": {str(tid): self.thread_status(tid, th, grants) for tid, th in self.helpers.items()},
        }


class Connection:
    def __init__(self, conn_id, sock, peer_pid, ns_ino):
        """set the connection fields"""
        self.conn_id = conn_id
        self.sock = sock
        self.peer_pid = peer_pid
        self.ns_ino = ns_ino
        self.sessions = {}


class Tenant:
    """sandbox pid namespace and cgroup"""
    __slots__ = ("key", "ns_ino", "cgroup")

    def __init__(self, ns_ino, cgroup):
        """store the pid namespace inode and cgroup"""
        self.ns_ino = ns_ino
        self.cgroup = cgroup
        self.key = cgroup if cgroup is not None else "ns-%s" % ns_ino


class QuotaState:
    __slots__ = ("configured", "written", "deducted_bw", "last_raise", "read_error")

    def __init__(self):
        """set the QuotaState fields"""
        self.configured = None
        self.written = None
        self.deducted_bw = 0.0
        self.last_raise = -math.inf
        self.read_error = None


class QuotaTable:
    """bandwidth taken from tenant cpu.max quotas"""

    def __init__(self, cgroup_fs, record_path, log_fn=log):
        """set the QuotaTable fields"""
        self.cgroup_fs = cgroup_fs
        self.record_path = record_path
        self.log = log_fn
        self.states = {}
        self.grant_records = []

    def _path(self, key):
        """return the path of a cgroup's cpu.max file"""
        return os.path.join(self.cgroup_fs, key.lstrip("/"), "cpu.max")

    def _read(self, key):
        """read the cpu.max of a tenant cgroup"""
        try:
            return parse_cpu_max(read_cgroup_file(self._path(key))), None
        except FileNotFoundError:
            return None, None
        except (OSError, ValueError) as exc:
            return None, str(exc)

    def _persist(self):
        """write the cpu.max and grant records to the record file"""
        quotas = {key: {"configured": format_cpu_max(st.configured), "written": format_cpu_max(st.written)}
                 for key, st in self.states.items() if st.written is not None}
        record = {"quotas": quotas, "grants": self.grant_records}
        try:
            write_status_atomic(self.record_path, record)
        except OSError as exc:
            self.log("failed to write %s (%s)" % (self.record_path, exc))

    def set_grants(self, records):
        """set grant_records to records and call _persist when records differ"""
        if records != self.grant_records:
            self.grant_records = records
            self._persist()

    def sync(self, key):
        """read the live cpu.max of a tenant"""
        st = self.states.setdefault(key, QuotaState())
        live, error = self._read(key)
        if error is not None and error != st.read_error:
            self.log("tenant=%s failed to read cpu.max (%s)" % (key, error))
        st.read_error = error
        if live is None:
            changed = st.written is not None
            st.configured, st.written, st.deducted_bw = None, None, 0.0
            if changed:
                self._persist()
            return st
        if st.written is not None and live != st.written:
            self.log("tenant=%s live=%s written=%s configured=live"
                     % (key, format_cpu_max(live), format_cpu_max(st.written)))
            st.written, st.deducted_bw = None, 0.0
            self._persist()
        if st.written is None:
            st.configured = live
        return st

    def capped(self, key):
        """return whether a cgroup has a CPU quota"""
        st = self.states.get(key)
        return st is not None and st.configured is not None and st.configured[0] is not None

    def configured_weight(self, key, cpus):
        """return the weight of a cgroup's configured cpu.max"""
        st = self.states.get(key)
        return tenant_weight(st.configured if st is not None else None, cpus)

    def _max_deducted(self, st):
        """return TENANT_JOINT_CAP x the configured weight of a cgroup"""
        return TENANT_JOINT_CAP * tenant_weight(st.configured, 0)

    def _write(self, key, st, target_bw, reserved_bw, now):
        """write the cgroup's cpu.max for a target bandwidth"""
        period = st.configured[1]
        new = (reduced_quota_us(st.configured, target_bw), period) if target_bw > BW_EPS else st.configured
        try:
            write_cgroup_file(self._path(key), format_cpu_max(new))
        except OSError as exc:
            self.log("tenant=%s failed to write cpu.max=%s (%s)" % (key, format_cpu_max(new), exc))
            return False
        if target_bw < st.deducted_bw:
            st.last_raise = now
        st.deducted_bw = target_bw
        if target_bw > BW_EPS:
            st.written = new
            self.log("tenant=%s reserved=%.6f cpu.max=%s configured=%s"
                     % (key, reserved_bw, format_cpu_max(new), format_cpu_max(st.configured)))
        else:
            st.written = None
            self.log("restored tenant=%s cpu.max=%s" % (key, format_cpu_max(new)))
        self._persist()
        return True

    def ensure(self, key, reserved_bw, now):
        """lower the cpu.max quota to fit reserved_bw"""
        if not self.capped(key):
            return True
        st = self.states[key]
        if reserved_bw <= st.deducted_bw + BW_EPS:
            return True
        st = self.sync(key)
        if not self.capped(key):
            return True
        target = next_deducted_bw(st.deducted_bw, reserved_bw, st.last_raise, now, self._max_deducted(st))
        return target is None or self._write(key, st, target, reserved_bw, now)

    def raise_quota(self, key, reserved_bw, now, check_live=False):
        """raise the cpu.max quota"""
        st = self.sync(key) if check_live else self.states.get(key)
        if st is None or not self.capped(key):
            return
        target = next_deducted_bw(st.deducted_bw, reserved_bw, st.last_raise, now, self._max_deducted(st))
        if target is not None:
            self._write(key, st, target, reserved_bw, now)

    def restore(self, key):
        """write the configured cpu.max back"""
        st = self.states.get(key)
        if st is None or st.written is None:
            return False
        wrote = False
        live, error = self._read(key)
        if live is None and error is None:
            self.log("skipped the restore of tenant=%s, cpu.max not found" % key)
        elif live is None:
            self.log("skipped the restore of tenant=%s, failed to read cpu.max (%s)" % (key, error))
        elif live != st.written:
            self.log("skipped the restore of tenant=%s live=%s written=%s"
                     % (key, format_cpu_max(live), format_cpu_max(st.written)))
        else:
            try:
                write_cgroup_file(self._path(key), format_cpu_max(st.configured))
                wrote = True
                self.log("restored tenant=%s cpu.max=%s" % (key, format_cpu_max(st.configured)))
            except OSError as exc:
                self.log("failed to restore tenant=%s cpu.max=%s (%s)"
                         % (key, format_cpu_max(st.configured), exc))
        st.written, st.deducted_bw = None, 0.0
        self._persist()
        return wrote

    def release(self, key):
        """restore a cgroup's cpu.max and delete the QuotaState"""
        self.restore(key)
        self.states.pop(key, None)

    def restore_all(self):
        """restore the cpu.max of each cgroup in states"""
        for key in list(self.states):
            self.restore(key)

    def recover(self, revoke_grants=None):
        """revoke recorded grants and restore quotas"""
        try:
            with open(self.record_path) as f:
                record = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self.log("failed to read %s (%s)" % (self.record_path, exc))
            return
        quota_rec, grants = (record.get("quotas", {}), record.get("grants", [])) if (
            "quotas" in record or "grants" in record) else (record, [])
        revoked = skipped = restored = 0
        if grants and revoke_grants is not None:
            revoked, skipped = revoke_grants(grants)
        loaded = []
        for key, rec in quota_rec.items():
            try:
                written, configured = parse_cpu_max(rec["written"]), parse_cpu_max(rec["configured"])
            except (KeyError, TypeError, ValueError) as exc:
                self.log("failed to parse record tenant=%s %r (%s)" % (key, rec, exc))
                continue
            st = QuotaState()
            st.configured, st.written = configured, written
            self.states[key] = st
            loaded.append(key)
        for key in loaded:
            restored += bool(self.restore(key))
        for key in loaded:
            self.states.pop(key, None)
        self.grant_records = []
        self._persist()
        if grants or quota_rec:
            self.log("recover revoked=%d skipped=%d restored=%d" % (revoked, skipped, restored))


def sd_notify_ready():
    """sendto READY=1 on NOTIFY_SOCKET"""
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    addr = "\0" + path[1:] if path.startswith("@") else path
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
    try:
        s.sendto(b"READY=1", addr)
    except OSError as exc:
        log("sendto NOTIFY_SOCKET failed (%s)" % exc)
    finally:
        s.close()


class Daemon:
    def __init__(self, socket_path, status_path, cap_percent, view=None, clock=time.monotonic,
                 contain_enabled=False, contain_cap_percent=0,
                 contain_runtime_ns=0, contain_period_ns=0, self_reserve=False, cgroup_fs=CGROUP_FS,
                 hard_period=("2ms", HARD_PERIOD_NS), selinux_mode="host"):
        """set the initial rhizo-rtd state"""
        self.selinux_mode = selinux_mode
        self.socket_path = socket_path
        self.status_path = status_path
        self.cap_percent = cap_percent
        self.hard_period_name, self.hard_period_ns = hard_period
        self.cpus = online_cpu_count()
        self.cap_bw = cap_bandwidth(cap_percent, self.cpus)
        self.view = view if view is not None else RealProcView()
        self.clock = clock
        self.refusals = RefusalLog()
        self.connections = {}
        self.grants = {}
        self.identity = {}
        self._last_apply = {}
        self._next_conn_id = 1
        self._last_rescan = clock()
        self.sel = selectors.DefaultSelector()
        self.contain_enabled = contain_enabled
        self.contain_cap_percent = contain_cap_percent
        self.contain_cap_bw = cap_bandwidth(contain_cap_percent, self.cpus) if contain_enabled else 0.0
        self.contain_runtime_ns = contain_runtime_ns
        self.contain_period_ns = contain_period_ns
        self.contained = {}
        self.contain_grants = {}
        self.quotas = QuotaTable(cgroup_fs, os.path.join(os.path.dirname(status_path), QUOTA_RECORD_NAME))
        self.tenant_table = {}
        self.grant_tenant = {}
        self.dl_cpu_ns = {}
        self.dl_sample = {}
        self.reclaim_revoked = {}
        self.reclaim_check = {}
        self.reclaim_retry = {}
        self.demand = {}
        self.demand_opened = clock()
        self.demand_last = {}
        self.demand_over = {}
        self.demand_logged = {}
        self._warned_tenants = set()
        self.sandbox_ns_ino = None
        self.self_reserve = self_reserve
        self.self_reservation = ({"runtime_ns": SELF_RESERVE_RUNTIME_NS,
                                   "period_ns": SELF_RESERVE_PERIOD_NS, "granted": False}
                                  if self_reserve else None)
        self._tick_needed = True
        self._status_at = None
        self._status_grants = None

    def total_granted_bw(self):
        """return the total granted bandwidth"""
        return sum(bandwidth(rt, period) for rt, period, _prior in self.grants.values())

    def _contain_tenant(self, tid):
        """return the tenant of a contained thread, or None"""
        ct = self.contained.get(tid)
        return ct.tenant if ct is not None else None

    def _tid_tenant(self, tid):
        """return the tenant of a contained or granted thread"""
        ct = self.contained.get(tid)
        return ct.tenant if ct is not None else self.grant_tenant.get(tid)

    def reserved_bw(self, key):
        """return a tenant's reserved bandwidth"""
        total = sum(bandwidth(rt, period) for tid, (rt, period, _prior) in self.grants.items()
                    if self.grant_tenant.get(tid) == key)
        return total + sum(bandwidth(rt, period) for tid, (rt, period) in self.contain_grants.items()
                           if self._contain_tenant(tid) == key)

    def sandbox_init_pids(self):
        """return the host pid of each sandbox init"""
        self_ino = self.view.ns_ino(os.getpid())
        wanted = {c.ns_ino for c in self.connections.values() if c.ns_ino is not None}
        if self.sandbox_ns_ino is not None:
            wanted.add(self.sandbox_ns_ino)
        found = {ino: None for ino in wanted}
        for pid in self.view.pids():
            if self.view.nspid_last(pid) != 1:
                continue
            ino = self.view.ns_ino(pid)
            if ino is not None and ino != self_ino and (ino in wanted or self.is_sandbox_init(pid)):
                found[ino] = pid
        return found

    def is_sandbox_init(self, pid):
        """return whether a pid namespace's pid 1 is a sandbox init"""
        if self.selinux_mode != "namespace":
            return self.view.context(pid) == ANDROID_INIT_CTX
        cgroup = self.view.cgroup_path(pid)
        return (self.view.cmdline(pid)[:2] == ANDROID_INIT_ARGV and cgroup is not None
                and RHIZO_STACK_RE.match(cgroup.rstrip("/") + "/") is not None)

    def namespace_peer_refusal(self, pid, uid):
        """return why a namespace-mode peer is not the power HAL, or None"""
        ino = self.view.ns_ino(pid)
        if ino is None:
            return "pid-namespace-unreadable"
        if ino == self.view.ns_ino(os.getpid()):
            return "not-in-a-sandbox-pid-namespace"
        init = None
        for cand in self.view.pids():
            if self.view.nspid_last(cand) == 1 and self.view.ns_ino(cand) == ino and self.is_sandbox_init(cand):
                init = cand
                break
        if init is None:
            return "pid-namespace-has-no-sandbox-init"
        if uid != AID_SYSTEM:
            return "uid-%d-not-%d" % (uid, AID_SYSTEM)
        want = self.view.root_file_id(init, POWER_HAL_PATH)
        if want is None or self.view.exe_id(pid) != want:
            return "executable-not-the-sandbox's-%s" % POWER_HAL_PATH
        return None

    def _resolve_tenant(self, ino, pid1):
        """find the tenant of a namespace from the pid 1 cgroup"""
        if pid1 is None:
            reason = "no pid 1 in the pid namespace"
        else:
            line = self.view.cgroup_path(pid1)
            cgroup = ceiling_cgroup(line) if line else None
            if cgroup is not None:
                return Tenant(ino, cgroup)
            reason = "pid 1 host_pid=%d cgroup=%r" % (pid1, line)
        if ino not in self._warned_tenants:
            self._warned_tenants.add(ino)
            log("tenant ns=%s has no ceiling cgroup (%s)" % (ino, reason))
        return Tenant(ino, None)

    def refresh_tenants(self):
        """refresh the tenant table and cpu.max values"""
        table = {ino: self._resolve_tenant(ino, pid1) for ino, pid1 in self.sandbox_init_pids().items()}
        self.tenant_table = table
        live = {t.cgroup for t in table.values() if t.cgroup is not None}
        for cgroup in sorted(live):
            self.quotas.sync(cgroup)
        for key in [k for k in self.quotas.states if k not in live]:
            self.quotas.release(key)

    def tenant_of_ino(self, ino):
        """return the tenant of a namespace inode"""
        return self.tenant_table.get(ino) or Tenant(ino, None)

    def tenants_now(self):
        """return the tenants of all sandboxes and connections"""
        out = {t.key: t for t in self.tenant_table.values()}
        for c in self.connections.values():
            tenant = self.tenant_of_ino(c.ns_ino)
            out.setdefault(tenant.key, tenant)
        return out

    def slices(self):
        """return the cap slice of each tenant"""
        weights = {key: (self.quotas.configured_weight(key, self.cpus), self.quotas.capped(key))
                   for key in self.tenants_now()}
        return plan_slices(weights, self.cap_bw, self.contain_cap_bw)

    def tenants_status(self):
        """return the status entry of each tenant"""
        slices = self.slices()
        out = {}
        for key, tenant in self.tenants_now().items():
            st = self.quotas.states.get(key)
            budgets, contain = slices.get(key, (0.0, 0.0))
            last = self.demand_last.get(key, {})
            out[key] = {
                "ns_ino": tenant.ns_ino,
                "weight": self.quotas.configured_weight(key, self.cpus),
                "slice_budgets": budgets, "slice_contain": contain,
                "reserved_bw": self.reserved_bw(key),
                "cpu_max_configured": format_cpu_max(st.configured) if st is not None and st.configured else None,
                "cpu_max_written": format_cpu_max(st.written) if st is not None and st.written else None,
                "reclaim": self._reclaim_for(key),
                "reclaim_revoked_at": self.reclaim_revoked.get(key),
                "dl_cpu_ns": self.dl_cpu_ns.get(key, 0),
                "request_p50": last.get("p50"), "request_p95": last.get("p95"), "request_max": last.get("max"),
                "request_samples": last.get("samples", 0), "request_window_s": last.get("window_s"),
                "request_windows": last.get("windows", 0), "windows_over_slice": self.demand_over.get(key, 0),
            }
        return out

    def _sample_demand(self, requested, slices):
        """append each tenant's planned bandwidth and slice to demand"""
        for key, (budgets, _contain) in slices.items():
            self.demand.setdefault(key, []).append((requested.get(key, 0.0), budgets))

    def _close_demand_window(self, now):
        """close the demand window into per-tenant stats"""
        live = set(self.tenants_now())
        window_s, self.demand_opened = now - self.demand_opened, now
        plans_by_key, self.demand = self.demand, {}
        for table in (self.demand_last, self.demand_over, self.demand_logged):
            for key in [k for k in table if k not in live]:
                del table[key]
        for key in sorted(live, key=str):
            plans = plans_by_key.get(key, [])
            reqs = [r for r, _slice in plans]
            self.demand_last[key] = {
                "p50": percentile(reqs, 0.5) if reqs else 0.0, "p95": percentile(reqs, 0.95) if reqs else 0.0,
                "max": max(reqs) if reqs else 0.0, "samples": len(reqs), "window_s": window_s,
                "windows": self.demand_last.get(key, {}).get("windows", 0) + 1}
            if not plans or not self.quotas.capped(key) or any(r <= sl + BW_EPS for r, sl in plans):
                continue
            self.demand_over[key] = self.demand_over.get(key, 0) + 1
            if now - self.demand_logged.get(key, -math.inf) >= DEMAND_LOG_MIN_S:
                self.demand_logged[key] = now
                last = self.demand_last[key]
                log("demand-over-slice: tenant=%s p50=%.3f p95=%.3f max=%.3f slice=%.3f windows=%d"
                    % (key, last["p50"], last["p95"], last["max"], plans[-1][1], self.demand_over[key]))

    def _reclaim_for(self, key):
        """return whether key is not in reclaim_revoked"""
        return key not in self.reclaim_revoked

    def _for_tenant(self, desired, key):
        """return desired, or hard_grant of each entry when key is in reclaim_revoked"""
        if self._reclaim_for(key):
            return desired
        return {tid: hard_grant(rt, period, self.hard_period_ns) for tid, (rt, period) in desired.items()}

    def _check_overruns(self, now):
        """revoke RECLAIM from overrunning capped tenants"""
        live = set(self.tenants_now())
        for key in [k for k in self.reclaim_revoked if k not in live]:
            del self.reclaim_revoked[key]
            self.reclaim_retry.pop(key, None)
        for key in list(self.reclaim_check):
            if key not in live or not self.quotas.capped(key):
                del self.reclaim_check[key]
        for key in sorted(live, key=str):
            if not self.quotas.capped(key):
                continue
            used_ns, reserved = self.dl_cpu_ns.get(key, 0), self.reserved_bw(key)
            prev = self.reclaim_check.get(key)
            if prev is not None and now - prev[1] <= 0:
                continue
            self.reclaim_check[key] = (used_ns, now, reserved)
            if prev is None or key in self.reclaim_revoked:
                continue
            used = (used_ns - prev[0]) / 1e9 / (now - prev[1])
            if used > max(prev[2], reserved) + RECLAIM_OVERRUN_MARGIN:
                self.reclaim_revoked[key] = now
                log("reclaim-off: tenant=%s used=%.3f reserved=%.3f" % (key, used, reserved))
                self.reclaim_retry[key] = {tid for tid in self.grants if self.grant_tenant.get(tid) == key} | {
                    tid for tid in self.contain_grants if self._contain_tenant(tid) == key}
        for key in [k for k, tids in self.reclaim_retry.items() if tids]:
            self._regrant_without_reclaim(key)

    def _regrant_without_reclaim(self, key):
        """regrant a tenant's threads with RECLAIM off"""
        failed = set()
        for tid in sorted(self.reclaim_retry.get(key, ())):
            if tid in self.grants and self.grant_tenant.get(tid) == key:
                rt, period = hard_grant(*self.grants[tid][:2], hard_period_ns=self.hard_period_ns)
            elif tid in self.contain_grants and self._contain_tenant(tid) == key:
                rt, period = hard_grant(*self.contain_grants[tid], hard_period_ns=self.hard_period_ns)
            else:
                continue
            if not self._same_thread(tid):
                continue
            ok, errno = grant_deadline(tid, rt, period, reclaim=False)
            if not ok:
                log("tid=%d grant_deadline(reclaim=False) failed with errno=%d runtime=%d period=%d" % (tid, errno, rt, period))
                failed.add(tid)
            elif tid in self.grants:
                self.grants[tid] = (rt, period, self.grants[tid][2])
            else:
                self.contain_grants[tid] = (rt, period)
        self.reclaim_retry[key] = failed

    def _dl_start(self, tid):
        """store schedstat_sum_exec(tid) in dl_sample"""
        v = self.view.schedstat_sum_exec(tid)
        if v is not None:
            self.dl_sample[tid] = v

    def _dl_account(self, tid):
        """add the schedstat growth of a thread since dl_sample to the tenant's dl_cpu_ns"""
        prev, v = self.dl_sample.get(tid), self.view.schedstat_sum_exec(tid)
        if prev is None or v is None:
            return
        key = self._tid_tenant(tid)
        self.dl_cpu_ns[key] = self.dl_cpu_ns.get(key, 0) + max(0, v - prev)
        self.dl_sample[tid] = v

    def _dl_stop(self, tid):
        """call _dl_account and delete the dl_sample of a thread"""
        self._dl_account(tid)
        self.dl_sample.pop(tid, None)

    def _grant_records(self, ahead=()):
        """return a record per grant in grants and contain_grants"""
        out = []
        for tid, (_rt, _period, prior) in sorted(self.grants.items()):
            ident = self.identity.get(tid)
            if ident is not None:
                out.append({"tid": tid, "pool": "budgets", "identity": list(ident), "prior": prior,
                            "tenant": self.grant_tenant.get(tid)})
        for tid in sorted(self.contain_grants):
            ident, ct = self.identity.get(tid), self.contained.get(tid)
            if ident is not None and ct is not None:
                out.append({"tid": tid, "pool": "contain", "identity": list(ident), "policy": ct.prior_policy,
                            "priority": ct.prior_priority, "tenant": ct.tenant})
        return out + list(ahead)

    def _sync_record(self):
        """call quotas.set_grants with _grant_records()"""
        self.quotas.set_grants(self._grant_records())

    def _record_ahead(self, rec):
        """call quotas.set_grants with _grant_records() and rec"""
        self.quotas.set_grants(self._grant_records([rec]))

    def _recover_grants(self, records):
        """revoke each recorded grant"""
        revoked = skipped = 0
        for rec in records:
            try:
                tid, ident = int(rec["tid"]), tuple(rec["identity"])
                if rec["pool"] == "budgets":
                    name, nice = rec["prior"].split(":")
                    policy, nice, priority = _POLICY_FOR_NAME.get(name, SCHED_OTHER), int(nice), 0
                else:
                    policy, nice, priority = int(rec["policy"]), 0, int(rec["priority"])
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                log("failed to parse grant record %r (%s)" % (rec, exc))
                skipped += 1
                continue
            have = (self.view.tgid_of(tid), self.view.real_uid(tid), self.view.start_time(tid))
            if have != ident:
                log("recover skipped tid=%d identity=%r live=%r" % (tid, ident, have))
                skipped += 1
                continue
            probe = self.view.sched_probe(tid)
            if probe is None or probe[0] != SCHED_DEADLINE:
                log("recover skipped tid=%d sched_probe=%r" % (tid, probe))
                skipped += 1
                continue
            ok, errno = revoke_to_prior(tid, policy, nice, priority)
            if not ok:
                log("recover tid=%d revoke_to_prior failed with errno=%d" % (tid, errno))
                skipped += 1
                continue
            log("recover revoke tid=%d -> policy %d nice %d priority %d" % (tid, policy, nice, priority))
            revoked += 1
        return revoked, skipped

    def _deduct_ahead(self, tenant, desired, held, now):
        """call quotas.ensure with the tenant bandwidth at the batch peak"""
        peak = sum(max(held.get(tid, 0.0), bandwidth(*d)) for tid, d in desired.items())
        others = self.reserved_bw(tenant) - sum(held.get(tid, 0.0) for tid in desired)
        self.quotas.ensure(tenant, others + peak, now)

    def _reserve_self(self):
        """call reserve_self for the rhizo-rtd pid"""
        if not self.self_reserve:
            return
        ok, errno = reserve_self(os.getpid())
        if ok:
            self.self_reservation = {"runtime_ns": SELF_RESERVE_RUNTIME_NS,
                                      "period_ns": SELF_RESERVE_PERIOD_NS, "granted": True}
            log("self-reserve runtime=%d period=%d granted" % (SELF_RESERVE_RUNTIME_NS, SELF_RESERVE_PERIOD_NS))
        else:
            self.self_reservation = {"runtime_ns": SELF_RESERVE_RUNTIME_NS,
                                      "period_ns": SELF_RESERVE_PERIOD_NS, "granted": False, "errno": errno}
            log("self-reserve failed runtime=%d period=%d errno=%d (%s)"
                % (SELF_RESERVE_RUNTIME_NS, SELF_RESERVE_PERIOD_NS, errno, os.strerror(errno)))

    def write_status(self):
        """write the status file"""
        sessions = {}
        for conn in self.connections.values():
            for sid, s in conn.sessions.items():
                sessions["%s:%s" % (conn.conn_id, sid)] = s.to_status(self.grants, self.clock())
        status = build_status(self.cpus, self.cap_percent, self.cap_bw,
                               self.total_granted_bw(), sessions, self.refusals.snapshot(), self.grants,
                               self.tenants_status())
        status["hard_period"] = self.hard_period_name
        if self.contain_enabled:
            status["contain_percent"] = self.contain_cap_percent
            status["contain_cap_bw"] = self.contain_cap_bw
            status["contain_granted_bw"] = sum(bandwidth(rt, period)
                                                for rt, period in self.contain_grants.values())
            status["contain_grants"] = {str(tid): [rt, period]
                                         for tid, (rt, period) in self.contain_grants.items()}
            status["contained"] = {str(tid): th.to_status(self.contain_grants.get(tid))
                                    for tid, th in self.contained.items()}
        if self.self_reserve:
            status["self_reservation"] = self.self_reservation
        try:
            write_status_atomic(self.status_path, status)
        except OSError as exc:
            log("failed to write %s (%s)" % (self.status_path, exc))
        self._status_at, self._status_grants = self.clock(), self._grant_signature()

    def _grant_signature(self):
        """return the granted runtimes and periods of both pools"""
        return (sorted((tid, rt, period) for tid, (rt, period, _prior) in self.grants.items()),
                sorted(self.contain_grants.items()))

    def _write_status_when_due(self):
        """call write_status after a grant change or STATUS_WRITE_INTERVAL_S"""
        if (self._status_at is None or self._grant_signature() != self._status_grants
                or self.clock() - self._status_at >= STATUS_WRITE_INTERVAL_S):
            self.write_status()

    def accept(self, listener):
        """call accept and check the peer of the connection"""
        try:
            conn, _ = listener.accept()
        except OSError as exc:
            log("accept failed (%s)" % exc)
            return
        try:
            pid, uid, _gid = so_peercred(conn)
        except OSError as exc:
            log("getsockopt SO_PEERCRED failed (%s)" % exc)
            conn.close()
            return
        ctx = read_proc_attr_current(pid)
        reason = self.namespace_peer_refusal(pid, uid) if self.selinux_mode == "namespace" else None
        if reason is not None or (self.selinux_mode != "namespace" and ctx != REQUIRED_PEER_CTX):
            refuse_peer(self.refusals, pid, ctx, reason)
            conn.close()
            return
        try:
            ns_ino = os.stat("/proc/%d/ns/pid" % pid).st_ino
        except OSError as exc:
            log("refused peer pid=%d failed to stat /proc/<pid>/ns/pid (%s)" % (pid, exc))
            conn.close()
            return
        conn_id = self._next_conn_id
        self._next_conn_id += 1
        c = Connection(conn_id, conn, pid, ns_ino)
        self.connections[conn_id] = c
        conn.setblocking(False)
        self.sel.register(conn, selectors.EVENT_READ, c)
        self.sandbox_ns_ino = ns_ino
        self.refresh_tenants()
        log("accepted peer pid=%d as conn=%d" % (pid, conn_id))

    def on_readable(self, c):
        """read and dispatch a message"""
        try:
            data = c.sock.recv(MAX_PACKET + 1)
        except BlockingIOError:
            return False
        except OSError as exc:
            log("conn=%d recv failed (%s)" % (c.conn_id, exc))
            self.drop_connection(c)
            return False
        if not data:
            log("conn=%d (peer pid=%d) closed" % (c.conn_id, c.peer_pid))
            self.drop_connection(c)
            return False
        if len(data) > MAX_PACKET:
            log("conn=%d message of %d bytes exceeds MAX_PACKET" % (c.conn_id, len(data)))
            self.drop_connection(c)
            return False
        try:
            line = data.decode("ascii")
        except UnicodeDecodeError as exc:
            log("conn=%d failed to decode the message as ASCII (%s)" % (c.conn_id, exc))
            return True
        try:
            msg = parse_message(line)
        except ProtocolError as exc:
            log("conn=%d %s" % (c.conn_id, exc))
            return True
        self.dispatch(c, msg)
        return True

    def drop_connection(self, c):
        """drop a connection and the connection's sessions"""
        c.sessions.clear()
        try:
            self.sel.unregister(c.sock)
        except (KeyError, ValueError):
            pass
        c.sock.close()
        del self.connections[c.conn_id]
        self.tick()
        self.write_status()

    def dispatch(self, c, msg):
        """run the method for the message command"""
        cmd = msg["cmd"]
        if cmd == "open":
            self.handle_open(c, msg)
        elif cmd == "threads":
            self.handle_threads(c, msg)
        elif cmd == "target":
            self.handle_target(c, msg)
        elif cmd == "actual":
            self.handle_actual(c, msg)
        elif cmd == "pause":
            self.handle_pause(c, msg)
        elif cmd == "resume":
            self.handle_resume(c, msg)
        elif cmd == "close":
            self.handle_close(c, msg)

    def _status_key(self, c, sid):
        """return the status key of a session"""
        return "%s:%s" % (c.conn_id, sid)

    def _register_tids(self, c, s, tid_list):
        """register the sandbox tids of a session"""
        for tid_ns in tid_list:
            host_tid, reason = translate_tid(self.view, c.ns_ino, s.host_tgid, tid_ns, s.uid)
            if host_tid is None:
                refuse_tid(self.refusals, tid_ns, self._status_key(c, s.sid), reason)
                continue
            if host_tid in s.threads:
                continue
            ident = (s.host_tgid, s.uid, self.view.start_time(host_tid))
            if host_tid in self.identity and self.identity[host_tid] != ident:
                self._drop_thread(host_tid)
            self.identity[host_tid] = ident
            comm = self.view.comm(host_tid)
            if host_tid in self.grants:
                s.threads[host_tid] = Thread(tid_ns, comm, "other", prior=self.grants[host_tid][2])
                continue
            probe = self.view.sched_probe(host_tid)
            if probe is None:
                refuse_tid(self.refusals, tid_ns, self._status_key(c, s.sid),
                           "sched_getattr failed")
                continue
            policy, nice, _priority = probe
            if not thread_is_eligible(policy):
                s.threads[host_tid] = Thread(tid_ns, comm, "skipped", prior=None)
            else:
                s.threads[host_tid] = Thread(tid_ns, comm, "other", prior="%s:%d" % (_POLICY_NAME[policy], nice))

    def handle_open(self, c, msg):
        """open a session for a connection"""
        sid = msg["sid"]
        if sid in c.sessions:
            log("conn=%d open re-uses sid=%s" % (c.conn_id, sid))
            del c.sessions[sid]
        host_tgid = translate_tgid(self.view, c.ns_ino, msg["tgid"])
        if host_tgid is None:
            refuse_tid(self.refusals, msg["tgid"], self._status_key(c, sid),
                       "translate_tgid returned None")
            self.tick()
            return
        leader_uid = self.view.real_uid(host_tgid)
        if leader_uid != msg["uid"]:
            refuse_tid(self.refusals, msg["tgid"], self._status_key(c, sid),
                       "tgid real uid=%s does not match claimed uid=%d" % (leader_uid, msg["uid"]))
            self.tick()
            return
        s = Session(sid, c.conn_id, c.peer_pid, msg["tgid"], host_tgid, msg["uid"], msg["target_ns"])
        c.sessions[sid] = s
        log("session %s:%s opened tgid=%d uid=%d target_ns=%d tids=%s"
            % (c.conn_id, sid, msg["tgid"], msg["uid"], msg["target_ns"], ",".join(map(str, msg["tids"]))))
        self._register_tids(c, s, msg["tids"])
        self.tick()

    def handle_threads(self, c, msg):
        """update a session's thread list"""
        s = c.sessions.get(msg["sid"])
        if s is None:
            return
        wanted_ns = set(msg["tids"])
        for tid in [tid for tid, th in s.threads.items() if th.ns_tid not in wanted_ns]:
            del s.threads[tid]
            s.held.pop(tid, None)
            s.drop_thread(tid)
        have_ns = {th.ns_tid for th in s.threads.values()}
        self._register_tids(c, s, sorted(wanted_ns - have_ns))
        self.tick()

    def handle_target(self, c, msg):
        """set a session's target frame period"""
        s = c.sessions.get(msg["sid"])
        if s is None:
            return
        s.period_ns = msg["target_ns"]
        self.tick()

    def handle_actual(self, c, msg):
        """record the frame durations of an actual message"""
        s = c.sessions.get(msg["sid"])
        if s is None:
            return
        now = self.clock()
        self._frame_sample(s, len(msg["durations_ns"]), now)
        for d in msg["durations_ns"]:
            s.history.append(d)
        s.last_actual = now
        self.tick()

    def _frame_sample(self, s, n, now):
        """record each thread's CPU per frame at a sample point"""
        if n < 1:
            return
        live = s.last_actual is not None and now - s.last_actual <= IDLE_RELEASE_S
        s.reports.append((now, n))
        interval_ns = sum(s.frame_interval) // len(s.frame_interval) if s.frame_interval else 0
        if live:
            interval = int((now - s.last_actual) * 1e9) // n
            s.frame_interval.extend([interval] * n)
        elapsed_ns = int((now - s.sample_time) * 1e9) if live and s.sample_time is not None else None
        if elapsed_ns is not None and elapsed_ns < (interval_ns // 4 if interval_ns > 0 else SAMPLE_GAP_MIN_NS):
            s.frames_since_sample += n
            return
        frames, s.frames_since_sample, s.sample_time = s.frames_since_sample + n, 0, now
        for tid in s.threads:
            v = self.view.schedstat_sum_exec(tid)
            if v is None:
                s.report_schedstat.pop(tid, None)
                continue
            prev = s.report_schedstat.get(tid)
            if prev is not None and elapsed_ns is not None:
                cpu = max(0, v - prev)
                sample = cpu // frames
                if interval_ns > 0 and elapsed_ns > 0:
                    sample = min(sample, cpu * interval_ns // elapsed_ns)
                s.frame_cpu.setdefault(tid, collections.deque(maxlen=HISTORY_MAX)).append(sample)
            s.report_schedstat[tid] = v

    def handle_pause(self, c, msg):
        """pause a session"""
        s = c.sessions.get(msg["sid"])
        if s is None:
            return
        s.state = "paused"
        log("session %s:%s paused" % (s.conn_id, s.sid))
        self.tick()

    def handle_resume(self, c, msg):
        """resume a session"""
        s = c.sessions.get(msg["sid"])
        if s is None:
            return
        s.state = "active"
        log("session %s:%s resumed" % (s.conn_id, s.sid))
        self.tick()

    def handle_close(self, c, msg):
        """close a session"""
        if c.sessions.pop(msg["sid"], None) is not None:
            log("session %s:%s closed" % (c.conn_id, msg["sid"]))
            self.tick()

    def _prior_of(self, host_tid):
        """return the prior policy of a thread"""
        for c in self.connections.values():
            for s in c.sessions.values():
                th = s.threads.get(host_tid) or s.helpers.get(host_tid)
                if th is not None and th.prior:
                    return th.prior, th.ns_tid
        return None, None

    def _same_thread(self, host_tid):
        """compare the live identity of a tid with identity[tid]"""
        want = self.identity.get(host_tid)
        have = (self.view.tgid_of(host_tid), self.view.real_uid(host_tid), self.view.start_time(host_tid))
        return want is not None and have == want

    def _drop_thread(self, host_tid):
        """drop the thread's session and grant records"""
        log("tid(host)=%d is no longer the thread registered under it, dropping it" % host_tid)
        for c in self.connections.values():
            for s in c.sessions.values():
                s.threads.pop(host_tid, None)
                s.held.pop(host_tid, None)
                s.helpers.pop(host_tid, None)
                s.drop_thread(host_tid)
        self.grants.pop(host_tid, None)
        self.grant_tenant.pop(host_tid, None)
        self.contained.pop(host_tid, None)
        self.contain_grants.pop(host_tid, None)
        self.dl_sample.pop(host_tid, None)
        self.identity.pop(host_tid, None)

    def _grant(self, host_tid, runtime_ns, period_ns, tenant=None):
        """grant a deadline reservation to a thread"""
        if not self._same_thread(host_tid):
            self._drop_thread(host_tid)
            return
        if host_tid in self.grants:
            prior, ns_tid = self.grants[host_tid][2], None
        else:
            prior, ns_tid = self._prior_of(host_tid)
            if prior is None:
                return
        who = ns_tid if ns_tid is not None else host_tid
        held = bandwidth(*self.grants[host_tid][:2]) if host_tid in self.grants else 0.0
        need = self.reserved_bw(tenant) - held + bandwidth(runtime_ns, period_ns)
        if not self.quotas.ensure(tenant, need, self.clock()):
            refuse_tid(self.refusals, who, "-", "quotas.ensure failed for tenant %s runtime=%r period=%r"
                       % (tenant, runtime_ns, period_ns))
            return
        if host_tid not in self.grants:
            self._record_ahead({"tid": host_tid, "pool": "budgets", "identity": list(self.identity[host_tid]),
                                "prior": prior, "tenant": tenant})
        ok, errno = grant_deadline(host_tid, runtime_ns, period_ns, reclaim=self._reclaim_for(tenant))
        if not ok:
            refuse_tid(self.refusals, who, "-",
                       "grant_deadline failed with errno=%d runtime=%r period=%r"
                       % (errno, runtime_ns, period_ns))
            return
        log("%s tid=%d runtime=%d period=%d"
            % ("regrant" if host_tid in self.grants else "grant", host_tid, runtime_ns, period_ns))
        if host_tid not in self.grants:
            self._dl_start(host_tid)
        self.grants[host_tid] = (runtime_ns, period_ns, prior)
        self.grant_tenant[host_tid] = tenant

    def _revoke(self, host_tid):
        """revoke a thread's grant"""
        if not self._same_thread(host_tid):
            self._drop_thread(host_tid)
            return
        _rt, _period, prior = self.grants[host_tid]
        name, nice = prior.split(":")
        ok, errno = revoke_to_prior(host_tid, _POLICY_FOR_NAME.get(name, SCHED_OTHER), int(nice))
        if not ok:
            log("tid=%d revoke_to_prior failed with errno=%d" % (host_tid, errno))
            return
        self._dl_stop(host_tid)
        del self.grants[host_tid]
        self.grant_tenant.pop(host_tid, None)
        log("revoke tid=%d -> %s" % (host_tid, prior))

    def sandbox_namespaces(self):
        """return the pid namespaces of all sandboxes"""
        return set(self.sandbox_init_pids())

    def contain_scan(self, refresh=True):
        """register FIFO and RR threads in sandboxes"""
        if not self.contain_enabled:
            return
        if refresh:
            self.refresh_tenants()
        namespaces = set(self.tenant_table)
        for pid in self.view.pids():
            if not _in_sandbox_ns(self.view, pid, namespaces):
                continue
            tenant = self.tenant_of_ino(self.view.ns_ino(pid)).key
            tids = self.view.tids_of(pid)
            for tid in tids:
                if tid in self.contained or tid in self.grants or tid in self.contain_grants:
                    continue
                probe = self.view.sched_probe(tid)
                if probe is None:
                    continue
                policy, _nice, priority = probe
                if not is_fifo_rr(policy):
                    continue
                ident = (self.view.tgid_of(tid), self.view.real_uid(tid), self.view.start_time(tid))
                if any(x is None for x in ident):
                    continue
                self.identity[tid] = ident
                self.contained[tid] = ContainedThread(tid, self.view.comm(tid), policy, priority, tenant)
            self._contain_pool_siblings(tids)
        for tid in [t for t in self.contained if not self._same_thread(t)]:
            self._drop_thread(tid)

    def _contain_pool_siblings(self, tids):
        """register the binder pool siblings of contained threads"""
        prior = pool = tenant = None
        for tid in tids:
            ct = self.contained.get(tid)
            if ct is not None and is_fifo_rr(ct.prior_policy):
                pool = _binder_pool_tgid(ct.comm)
                if pool is not None:
                    prior = (ct.prior_policy, ct.prior_priority)
                    tenant = ct.tenant
                    break
        if prior is None:
            return
        prior_policy, prior_priority = prior
        for tid in tids:
            if tid in self.contained or tid in self.grants or tid in self.contain_grants:
                continue
            comm = self.view.comm(tid)
            if _binder_pool_tgid(comm) != pool:
                continue
            probe = self.view.sched_probe(tid)
            if probe is None or probe[0] != SCHED_OTHER:
                continue
            ident = (self.view.tgid_of(tid), self.view.real_uid(tid), self.view.start_time(tid))
            if any(x is None for x in ident):
                continue
            self.identity[tid] = ident
            self.contained[tid] = ContainedThread(tid, comm, prior_policy, prior_priority, tenant)

    def _contain_measure(self, now):
        """measure each contained thread's CPU use"""
        for tid, ct in self.contained.items():
            got = self.view.schedstat_run(tid)
            if got is None:
                if not ct.unreadable:
                    ct.unreadable = True
                    log("contain tid=%d failed to read /proc/%d/schedstat" % (tid, tid))
                continue
            ct.unreadable = False
            v, pc = got
            if ct.sample_ns is None:
                ct.sample_t, ct.sample_ns, ct.sample_pc = now, v, pc
                continue
            window = now - ct.sample_t
            if window < CONTAIN_MIN_WINDOW_S:
                continue
            ct.rate = max(0, v - ct.sample_ns) / (window * 1e9)
            runs = pc - ct.sample_pc
            ct.run_ns = max(0, v - ct.sample_ns) // runs if runs > 0 else None
            ct.sample_t, ct.sample_ns, ct.sample_pc = now, v, pc

    def _contain_requests(self):
        """return the runtime and period per sized thread"""
        now = self.clock()
        named = {}
        for c in self.connections.values():
            for s in c.sessions.values():
                if s.state != "active" or s.period_ns <= 0 or s.idle(now):
                    continue
                for tid in s.threads:
                    if tid not in self.contained:
                        continue
                    rt = frame_cpu_runtime_ns(s.frame_cpu.get(tid), s.period_ns)
                    if rt is None:
                        continue
                    cur = named.get(tid)
                    if cur is None or bandwidth(rt, s.period_ns) > bandwidth(*cur):
                        named[tid] = (rt, s.period_ns)
        sized = {}
        for tid, ct in self.contained.items():
            if tid in named:
                sized[tid], ct.sized_by = named[tid], "session"
            elif ct.rate is not None:
                sized[tid] = (contain_thread_runtime_ns(ct.rate, self.contain_period_ns, self.contain_runtime_ns,
                                                         ct.run_ns),
                              self.contain_period_ns)
                ct.sized_by = "measured"
            else:
                ct.sized_by = None
        return sized

    def _grant_contain(self, host_tid, runtime_ns, period_ns):
        """grant a contained reservation to a thread"""
        if not self._same_thread(host_tid):
            self._drop_thread(host_tid)
            return
        tenant = self._contain_tenant(host_tid)
        held = bandwidth(*self.contain_grants[host_tid]) if host_tid in self.contain_grants else 0.0
        need = self.reserved_bw(tenant) - held + bandwidth(runtime_ns, period_ns)
        if not self.quotas.ensure(tenant, need, self.clock()):
            refuse_tid(self.refusals, host_tid, "contain", "quotas.ensure failed for tenant %s runtime=%r period=%r" % (tenant, runtime_ns, period_ns))
            return
        ct = self.contained.get(host_tid)
        if host_tid not in self.contain_grants and ct is not None:
            self._record_ahead({"tid": host_tid, "pool": "contain", "identity": list(self.identity[host_tid]),
                                "policy": ct.prior_policy, "priority": ct.prior_priority, "tenant": ct.tenant})
        ok, errno = grant_deadline(host_tid, runtime_ns, period_ns, reclaim=self._reclaim_for(tenant))
        if not ok:
            refuse_tid(self.refusals, host_tid, "contain",
                       "grant_deadline failed with errno=%d runtime=%r period=%r"
                       % (errno, runtime_ns, period_ns))
            return
        if host_tid not in self.contain_grants:
            log("contain-grant tid=%d runtime=%d period=%d" % (host_tid, runtime_ns, period_ns))
            self._dl_start(host_tid)
        self.contain_grants[host_tid] = (runtime_ns, period_ns)

    def _revoke_contain(self, host_tid):
        """revoke a contained thread's grant"""
        if not self._same_thread(host_tid):
            self._drop_thread(host_tid)
            return
        ct = self.contained.get(host_tid)
        if ct is None:
            self.contain_grants.pop(host_tid, None)
            return
        policy, nice, priority = _contain_restore_args(ct)
        ok, errno = revoke_to_prior(host_tid, policy, nice, priority)
        if not ok:
            log("contain tid=%d revoke_to_prior failed with errno=%d" % (host_tid, errno))
            return
        self._dl_stop(host_tid)
        del self.contain_grants[host_tid]
        log("contain-revoke tid=%d -> %s:%d" % (host_tid, _RT_POLICY_NAME.get(ct.prior_policy, "?"), ct.prior_priority))

    def _apply_contain(self, desired, cap_bw=None, tenant=None):
        """apply a tenant's contain plan"""
        cap = self.contain_cap_bw if cap_bw is None else cap_bw
        for tid in [tid for tid in self.contain_grants
                    if self._contain_tenant(tid) == tenant and tid not in desired]:
            self._revoke_contain(tid)
        near = {tid: self.contain_grants[tid] for tid, (rt, period) in desired.items()
                if tid in self.contain_grants and self.contain_grants[tid][1] == period
                and abs(rt - self.contain_grants[tid][0]) < REAPPLY_RUNTIME_DELTA * self.contain_grants[tid][0]}
        worst = sum(bandwidth(*near.get(tid, d)) for tid, d in desired.items())
        kept = {tid for tid, cur in near.items()
                if not (worst > cap and bandwidth(*cur) > bandwidth(*desired[tid]))}
        todo = {tid: d for tid, d in desired.items() if tid not in kept and self.contain_grants.get(tid) != d}
        held = {tid: bandwidth(*self.contain_grants[tid]) for tid in todo if tid in self.contain_grants}
        order = sorted(todo, key=lambda tid: bandwidth(*todo[tid]) - held.get(tid, 0.0))
        if any(bandwidth(*todo[tid]) > held.get(tid, 0.0) for tid in order):
            self._deduct_ahead(tenant, todo, held, self.clock())
        for tid in order:
            self._grant_contain(tid, *todo[tid])

    def _update_window(self, s, now):
        """update s.held from the session's thread shares"""
        if s.window_start is not None and now - s.window_start < SHARE_WINDOW_S:
            return
        vals = {}
        for tid, th in s.threads.items():
            if th.policy == "skipped":
                continue
            v = self.view.schedstat_sum_exec(tid)
            if v is not None:
                vals[tid] = v
        if s.window_start is None:
            s.window_start, s.prev_schedstat = now, vals
        else:
            deltas = {tid: max(0, v - s.prev_schedstat.get(tid, v)) for tid, v in vals.items()}
            total_delta = sum(deltas.values())
            if total_delta > 0:
                s.held = next_held_shares(s.held, {tid: thread_share(d, total_delta) for tid, d in deltas.items()})
            s.window_start, s.prev_schedstat = now, vals

    def _held_render_threads(self, s):
        """return the threads in s.held whose comm is RenderThread"""
        return frozenset(tid for tid in s.held if tid in s.threads and s.threads[tid].comm == "RenderThread")

    def _refresh_helpers(self, s, now):
        """refresh the session's hwuiTask and binder threads"""
        rts = self._held_render_threads(s)
        if not rts:
            s.helpers, s.helpers_for, s.helpers_scanned = {}, rts, None
            return
        if rts == s.helpers_for and s.helpers_scanned is not None and now - s.helpers_scanned < SHARE_WINDOW_S:
            return
        s.helpers_for, s.helpers_scanned = rts, now
        found = {}
        for tid in self.view.tids_of(s.host_tgid):
            if tid in s.threads:
                th = s.threads[tid]
                if tid not in s.held and th.policy != "skipped" and is_helper(th.comm, s.tgid_ns):
                    found[tid] = th
                continue
            comm = self.view.comm(tid)
            if not comm or not is_helper(comm, s.tgid_ns):
                continue
            if tid in s.helpers and self._same_thread(tid):
                found[tid] = s.helpers[tid]
                continue
            ident = (self.view.tgid_of(tid), self.view.real_uid(tid), self.view.start_time(tid))
            if ident[0] != s.host_tgid or ident[1] != s.uid or ident[2] is None:
                continue
            if tid in self.identity and self.identity[tid] != ident:
                self._drop_thread(tid)
            if tid in self.grants:
                self.identity[tid] = ident
                found[tid] = Thread(self.view.nspid_last(tid), comm, "other", prior=self.grants[tid][2])
                continue
            probe = self.view.sched_probe(tid)
            if probe is None or not thread_is_eligible(probe[0]):
                continue
            self.identity[tid] = ident
            found[tid] = Thread(self.view.nspid_last(tid), comm, "other",
                                prior="%s:%d" % (_POLICY_NAME[probe[0]], probe[1]))
        s.helpers = found

    def tick(self):
        """plan and apply session budgets"""
        self._tick_needed = False
        now = self.clock()
        requests = {}
        for c in self.connections.values():
            key = self.tenant_of_ino(c.ns_ino).key
            for s in c.sessions.values():
                self._update_window(s, now)
                if s.state != "active" or s.period_ns <= 0 or s.idle(now):
                    continue
                reqs = {}
                for tid in s.held:
                    rt = frame_cpu_runtime_ns(s.frame_cpu.get(tid), s.period_ns) if tid in s.threads else None
                    if rt is not None:
                        reqs[tid] = rt
                self._refresh_helpers(s, now)
                if reqs and s.helpers:
                    for tid, th in s.helpers.items():
                        reqs.setdefault(tid, helper_runtime_ns(th.comm, s.frame_cpu.get(tid), s.period_ns))
                if reqs:
                    requests.setdefault(key, []).append((s.grant_period_ns(), reqs))
        slices = self.slices()
        keys = set(requests) | {self.grant_tenant.get(tid) for tid in self.grants}
        requested = {}
        for key in sorted(keys, key=lambda k: (k is None, str(k))):
            cap = slices.get(key, (0.0, 0.0))[0]
            desired, requested[key], grant_bw, capped = plan_grants(requests.get(key, []), cap)
            if capped:
                record_cap_decision(self.refusals, requested[key], grant_bw, cap, "budgets", key)
            self._apply(self._for_tenant(desired, key), now, cap, key)
        self._sample_demand(requested, slices)
        for key in list(self.quotas.states):
            self.quotas.raise_quota(key, self.reserved_bw(key), now)
        self._sync_record()

    def _apply(self, desired, now, cap_bw=None, tenant=None):
        """apply a tenant's budgets plan"""
        cap = self.cap_bw if cap_bw is None else cap_bw
        for tid in [tid for tid in self.grants if self.grant_tenant.get(tid) == tenant and tid not in desired]:
            self._revoke(tid)
        down = {tid: d for tid, d in desired.items()
                if tid in self.grants and bandwidth(*self.grants[tid][:2]) > bandwidth(*d)}
        small = {tid for tid, (rt, period) in down.items()
                 if self.grants[tid][1] == period
                 and self.grants[tid][0] - rt < REAPPLY_RUNTIME_DELTA * self.grants[tid][0]}
        worst = sum(bandwidth(*(self.grants[tid][:2] if tid in small else d)) for tid, d in desired.items())
        for tid, (rt, period) in down.items():
            if tid not in small or worst > cap:
                self._grant(tid, rt, period, tenant)
        up = {tid: d for tid, d in desired.items()
              if tid not in self.grants
              or (bandwidth(*d) > bandwidth(*self.grants[tid][:2])
                  and (self.grants[tid][1] != d[1]
                       or d[0] - self.grants[tid][0] >= REAPPLY_RUNTIME_DELTA * self.grants[tid][0]))}
        if up and rate_limit_ok(self._last_apply.get(tenant, 0.0), now):
            held = {tid: bandwidth(*self.grants[tid][:2]) for tid in desired if tid in self.grants}
            self._deduct_ahead(tenant, desired, held, now)
            for tid, (rt, period) in up.items():
                self._grant(tid, rt, period, tenant)
            self._last_apply[tenant] = now

    def rescan(self, write=True):
        """drop exited threads and apply contain plans"""
        now = self.clock()
        for tid in list(self.dl_sample):
            self._dl_account(tid)
        for pool in (self.grants, self.contain_grants):
            for tid in list(pool):
                probe = self.view.sched_probe(tid)
                if probe is not None and probe[0] != SCHED_DEADLINE:
                    log("tid(host)=%d sched_policy=%d is not SCHED_DEADLINE"
                        % (tid, probe[0]))
                    del pool[tid]
        for c in list(self.connections.values()):
            for sid, s in list(c.sessions.items()):
                exited = False
                for tid in list(s.threads):
                    if not self._same_thread(tid):
                        log("session=%s tid(host)=%d exited, dropping it" % (sid, tid))
                        del s.threads[tid]
                        s.held.pop(tid, None)
                        s.drop_thread(tid)
                        self.grants.pop(tid, None)
                        exited = True
                for tid in list(s.helpers):
                    if not self._same_thread(tid):
                        log("session=%s helper tid(host)=%d exited, dropping it" % (sid, tid))
                        del s.helpers[tid]
                        self.grants.pop(tid, None)
                if exited and not s.threads:
                    del c.sessions[sid]
                    log("session %s:%s dropped with no live thread" % (c.conn_id, sid))
        if self.contain_enabled or self.connections:
            self.refresh_tenants()
        self._check_overruns(now)
        self.contain_scan(refresh=False)
        referenced = set(self.grants) | set(self.contained) | set(self.contain_grants)
        for c in self.connections.values():
            for s in c.sessions.values():
                referenced.update(s.threads)
                referenced.update(s.helpers)
        for tid in [t for t in self.identity if t not in referenced]:
            del self.identity[tid]
        for tid in [t for t in self.grant_tenant if t not in self.grants]:
            del self.grant_tenant[tid]
        for tid in [t for t in self.dl_sample if t not in self.grants and t not in self.contain_grants]:
            del self.dl_sample[tid]
        if self.contain_enabled:
            self._contain_measure(now)
            slices = self.slices()
            sized = {}
            for tid, size in self._contain_requests().items():
                sized.setdefault(self._contain_tenant(tid), {})[tid] = size
            keys = set(sized) | {self._contain_tenant(tid) for tid in self.contain_grants}
            for key in sorted(keys, key=lambda k: (k is None, str(k))):
                cap = slices.get(key, (0.0, 0.0))[1]
                cdesired, creq_bw, cgrant_bw, ccapped = plan_grants(
                    [(period, {tid: rt}) for tid, (rt, period) in sized.get(key, {}).items()], cap)
                if ccapped:
                    record_cap_decision(self.refusals, creq_bw, cgrant_bw, cap, "contain", key)
                self._apply_contain(self._for_tenant(cdesired, key), cap, key)
        for key in list(self.quotas.states):
            self.quotas.raise_quota(key, self.reserved_bw(key), now)
        self._sync_record()
        self._close_demand_window(now)
        if write:
            self.write_status()

    def run(self):
        """listen on the socket and serve connections"""
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        self.quotas.recover(self._recover_grants)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        listener.bind(self.socket_path)
        os.chmod(self.socket_path, 0o666)
        listener.listen(16)
        listener.setblocking(False)
        self.sel.register(listener, selectors.EVENT_READ, None)
        log("listening on %s cap_percent=%d cpus=%d cap_bw=%.3f"
            % (self.socket_path, self.cap_percent, self.cpus, self.cap_bw))
        period = max_period_ns()
        units = min_bw_units(period)
        log("revoke_to_prior runtime=%d period=%d min_bw_units=%d%s"
            % (DL_RUNTIME_MIN_NS, period, units,
               "" if units == 0 else " sched_deadline_period_max_us<=1073741"))
        self._reserve_self()
        self.write_status()
        sd_notify_ready()
        try:
            self._serve(listener)
        finally:
            self.revoke_everything()
            self._sync_record()
            self.quotas.restore_all()
            self.write_status()
            log("stopped")

    def revoke_everything(self):
        """revoke grants and contain_grants and restore the contained threads"""
        for tid in list(self.grants):
            self._revoke(tid)
        done = set()
        while True:
            self.contain_scan(refresh=False)
            todo = [t for t in dict.fromkeys([*self.contained, *self.contain_grants]) if t not in done]
            if not todo:
                break
            for tid in todo:
                if tid in self.contain_grants:
                    self._revoke_contain(tid)
                else:
                    self._restore_ungranted_sibling(tid)
            done.update(todo)

    def _restore_ungranted_sibling(self, tid):
        """restore a thread's FIFO or RR policy"""
        ct = self.contained[tid]
        probe = self.view.sched_probe(tid)
        if not self._same_thread(tid) or probe is None or probe[0] != SCHED_OTHER or not is_fifo_rr(ct.prior_policy):
            return
        ok, errno = set_rt_policy(tid, ct.prior_policy, ct.prior_priority)
        if not ok:
            log("contain tid=%d set_rt_policy %s:%d failed with errno=%d"
                % (tid, _RT_POLICY_NAME.get(ct.prior_policy, "?"), ct.prior_priority, errno))
            return
        log("contain-restore tid=%d -> %s:%d"
            % (tid, _RT_POLICY_NAME.get(ct.prior_policy, "?"), ct.prior_priority))

    def _wake(self, listener, events):
        """call accept, on_readable, rescan and tick for selector events"""
        self._tick_needed = True
        swept = False
        ready = []
        for key, _mask in events:
            if key.data is None:
                self.accept(listener)
                self._tick_needed = True
            elif self.on_readable(key.data):
                ready.append(key.data)
        passes = 1
        while True:
            now = self.clock()
            if now - self._last_rescan >= RESCAN_INTERVAL_S:
                self._last_rescan = now
                self.rescan(write=False)
                swept = True
                self._tick_needed = True
            if self._tick_needed:
                self.tick()
            if not ready or passes >= DRAIN_PASSES_MAX:
                break
            passes += 1
            ready = [c for c in ready if c.conn_id in self.connections and self.on_readable(c)]
        if swept:
            self.write_status()
        else:
            self._write_status_when_due()

    def _serve(self, listener):
        """serve socket events and call rescan"""
        while True:
            self._wake(listener, self.sel.select(timeout=REAPPLY_MIN_INTERVAL_S))


def _import_capabilities():
    """import the capabilities module"""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.normpath(os.path.join(here, "..", "..", "androidd")), here):
        if os.path.exists(os.path.join(candidate, "sandbox/capabilities.py")):
            sys.path.insert(0, candidate)
            break
    from sandbox import capabilities as rc
    return rc


def load_cap_percent(log_fn=log):
    """read rt.budget_percent from policy.conf"""
    rc = _import_capabilities()
    policy = rc.policy_or_deny(log=log_fn)
    percent = policy.scope("rt.budget_percent")
    if not isinstance(percent, int) or not 1 <= percent <= 90:
        log_fn("rt.budget_percent=%r is outside 1..90" % (percent,))
        sys.exit(1)
    return percent


def rt_budgets_enabled(log_fn=log):
    """read rt.budgets from policy.conf"""
    rc = _import_capabilities()
    policy = rc.policy_or_deny(log=log_fn)
    return policy.allows("rt.budgets")


def load_contain_config(log_fn=log):
    """read the rt.contain settings from policy.conf"""
    rc = _import_capabilities()
    policy = rc.policy_or_deny(log=log_fn)
    if not policy.allows("rt.contain"):
        return False, 0, 0, 0
    percent = policy.scope("rt.contain_percent")
    runtime_us = policy.scope("rt.contain_runtime_us")
    period_us = policy.scope("rt.contain_period_us")
    if not isinstance(percent, int) or not 1 <= percent <= 50:
        log_fn("rt.contain_percent=%r is outside 1..50" % (percent,))
        sys.exit(1)
    if not isinstance(runtime_us, int) or not 100 <= runtime_us <= 10000:
        log_fn("rt.contain_runtime_us=%r is outside 100..10000" % (runtime_us,))
        sys.exit(1)
    if not isinstance(period_us, int) or not 1000 <= period_us <= 1000000:
        log_fn("rt.contain_period_us=%r is outside 1000..1000000" % (period_us,))
        sys.exit(1)
    return True, percent, runtime_us * 1000, period_us * 1000


DOMAIN = "u:r:rhizo_rtd:s0"
SELINUXFS = "/sys/fs/selinux"
ATTR_DIR = "/proc/self/attr"
ENTERING_ENV = "RHIZO_RTD_ENTERING"


SELINUX_MODE_EXIT = 78


def read_selinux_mode(path=os.environ.get("RHIZO_SELINUX_MODE_FILE", "/run/rhizo-selinux-mode")):
    """return host or namespace from path, or None"""
    try:
        with open(path) as f:
            mode = f.read().rstrip("\n")
    except OSError as e:
        log("RHIZO_MARKER rtd_domain failed reason=selinux-mode mode-file=%s errno=%s" % (path, e.errno))
        return None
    if mode not in ("host", "namespace"):
        log("RHIZO_MARKER rtd_domain failed reason=selinux-mode mode-file=%s value=%r" % (path, mode))
        return None
    return mode


def enter_domain(ctx, argv):
    """re-exec argv in the SELinux context ctx and return the mode"""
    mode = read_selinux_mode()
    if mode is None:
        sys.exit(SELINUX_MODE_EXIT)
    if mode == "namespace":
        log("RHIZO_MARKER rtd_domain state=no-selinux mode=namespace want=%s" % ctx)
        return mode
    try:
        os.stat(SELINUXFS)
    except FileNotFoundError:
        log("RHIZO_MARKER rtd_domain state=no-selinux want=%s" % ctx)
        return mode
    except OSError:
        pass
    with open(os.path.join(ATTR_DIR, "current")) as f:
        cur = f.read().rstrip("\0\n")
    if cur == ctx:
        os.environ.pop(ENTERING_ENV, None)
        log("RHIZO_MARKER rtd_domain entered=%s" % ctx)
        return mode
    if cur == "kernel":
        log("RHIZO_MARKER rtd_domain state=deferred current=%s want=%s" % (cur, ctx))
        return mode
    if cur == "u:r:kernel:s0":
        log("RHIZO_MARKER rtd_domain failed reason=domain-kernel current=%s want=%s" % (cur, ctx))
        sys.exit(1)
    if os.environ.get(ENTERING_ENV):
        log("RHIZO_MARKER rtd_domain failed reason=domain-refused current=%s want=%s" % (cur, ctx))
        sys.exit(1)
    with open(os.path.join(ATTR_DIR, "exec"), "w") as f:
        f.write(ctx)
    os.environ[ENTERING_ENV] = "1"
    os.execv(sys.executable, [sys.executable] + argv)


def main(argv=None):
    """parse arguments and run rhizo-rtd"""
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--status-path", default=DEFAULT_STATUS_PATH)
    args = parser.parse_args(argv)

    selinux_mode = enter_domain(DOMAIN, sys.argv)
    hard_period = load_hard_period()
    if hard_period is None:
        log("%s=%r is neither 2ms nor frame" % (HARD_PERIOD_ENV, os.environ.get(HARD_PERIOD_ENV)))
        return 1
    log("hard_period=%s" % hard_period[0])
    cap_percent = load_cap_percent()
    contain_enabled, contain_percent, contain_runtime_ns, contain_period_ns = load_contain_config()
    budgets_enabled = rt_budgets_enabled()
    os.makedirs(os.path.dirname(args.status_path), exist_ok=True)
    daemon = Daemon(args.socket, args.status_path, cap_percent,
                     contain_enabled=contain_enabled, contain_cap_percent=contain_percent,
                     contain_runtime_ns=contain_runtime_ns, contain_period_ns=contain_period_ns,
                     self_reserve=(budgets_enabled or contain_enabled), hard_period=hard_period,
                     selinux_mode=selinux_mode)
    signal.signal(signal.SIGTERM, lambda _sig, _frame: sys.exit(0))
    daemon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
