import ctypes
import os
import struct

from sandbox import core
from sandbox.core import SANDBOX_ID, kmsg, libc
from sandbox.rootfs import (DEVICE_MAP_KEY, DeviceFilterMap, FENCE_MINORS, allowlist_admits,
    device_allowlist, withheld_device_majors)

_SYS_BPF = 321
_BPF_MAP_CREATE = 0
_BPF_PROG_LOAD = 5
_BPF_PROG_ATTACH = 8
_BPF_PROG_DETACH = 9
_BPF_LINK_CREATE = 28
_BPF_PROG_TYPE_CGROUP_DEVICE = 15
_BPF_CGROUP_DEVICE = 6
_BPF_MAP_TYPE_HASH = 1
_BPF_PSEUDO_MAP_FD = 1
_BPF_FUNC_MAP_LOOKUP_ELEM = 1
DEVICE_MAP_ENTRIES = 1024


def _bpf(cmd, attr):
    """call bpf(2) with cmd and a packed bpf_attr"""
    buf = ctypes.create_string_buffer(attr, len(attr))
    return libc.syscall(_SYS_BPF, cmd, ctypes.byref(buf), len(attr))


_ALU64, _JMP = 0x07, 0x05
_MOV, _JNE, _EXIT = 0xb0, 0x50, 0x90
_AND, _JEQ, _ADD = 0x50, 0x10, 0x00
_K, _X = 0x00, 0x08
_LD, _LDX, _STX, _MEM, _W, _DW, _IMM = 0x00, 0x01, 0x03, 0x60, 0x00, 0x18, 0x00
_CALL = 0x80
_DEVCG_TYPE = {"b": 1, "c": 2}
UHID_ALLOW_WAIT_S = 10


def _insn(code, dst=0, src=0, off=0, imm=0):
    """pack an eBPF instruction"""
    return struct.pack("<BBhi", code, (src << 4) | dst, off, imm)


def _mov64_imm(dst, imm):
    """return the instruction moving imm into register dst"""
    return _insn(_ALU64 | _MOV | _K, dst=dst, imm=imm)


def _ldx_w(dst, src, off):
    """return the instruction loading the 32-bit word at src+off into dst"""
    return _insn(_LDX | _MEM | _W, dst=dst, src=src, off=off)


def _jne_imm(reg, imm, off):
    """return the instruction jumping off when reg is not imm"""
    return _insn(_JMP | _JNE | _K, dst=reg, imm=imm, off=off)


def _jeq_imm(reg, imm, off):
    """return the instruction jumping off when reg is imm"""
    return _insn(_JMP | _JEQ | _K, dst=reg, imm=imm, off=off)


def _and64_imm(dst, imm):
    """return the instruction masking register dst with imm"""
    return _insn(_ALU64 | _AND | _K, dst=dst, imm=imm)


def _bpf_exit():
    """return the exit instruction"""
    return _insn(_JMP | _EXIT)


def _stx_w(dst, src, off):
    """return the instruction storing the low 32 bits of src at dst+off"""
    return _insn(_STX | _MEM | _W, dst=dst, src=src, off=off)


def _mov64_reg(dst, src):
    """return the instruction copying register src into dst"""
    return _insn(_ALU64 | _MOV | _X, dst=dst, src=src)


def _add64_imm(dst, imm):
    """return the instruction adding imm to register dst"""
    return _insn(_ALU64 | _ADD | _K, dst=dst, imm=imm)


def _ld_map_fd(dst, fd):
    """return the two-slot instruction loading the map behind fd into dst"""
    return _insn(_LD | _DW | _IMM, dst=dst, src=_BPF_PSEUDO_MAP_FD, imm=fd) + _insn(0)


def _call(func):
    """return the instruction calling helper func"""
    return _insn(_JMP | _CALL, imm=func)


def _map_lookup_body(map_fd):
    """return the instructions allowing the device when map_fd has the (type, major, minor) key"""
    body = _stx_w(10, 6, -12) + _stx_w(10, 7, -8) + _stx_w(10, 8, -4)
    body += _mov64_reg(2, 10) + _add64_imm(2, -DEVICE_MAP_KEY.size) + _ld_map_fd(1, map_fd)
    body += _call(_BPF_FUNC_MAP_LOOKUP_ELEM) + _jeq_imm(0, 0, 2)
    return body + _mov64_imm(0, 1) + _bpf_exit()


def build_device_allowlist_program(allowed, map_fd=None):
    """return the cgroup device program allowing allowed, FENCE_MINORS entries by map_fd lookup, and denying the rest"""
    prog = _mov64_imm(0, 0)
    prog += _ldx_w(6, 1, 0)
    prog += _and64_imm(6, 0xffff)
    prog += _ldx_w(7, 1, 4)
    prog += _ldx_w(8, 1, 8)
    for kind, major, minor, *excluded in allowed:
        guards = [(_jne_imm, 6, _DEVCG_TYPE[kind]), (_jne_imm, 7, major)]
        if minor == FENCE_MINORS:
            if map_fd is None:
                raise ValueError(f"{kind} {major}:{minor} is FENCE_MINORS and map_fd is None")
            body = _map_lookup_body(map_fd)
        else:
            if minor is not None:
                guards.append((_jne_imm, 8, minor))
            else:
                guards += [(_jeq_imm, 8, m) for m in (excluded[0] if excluded else ())]
            body = _mov64_imm(0, 1) + _bpf_exit()
        for i, (jump, reg, imm) in enumerate(guards):
            prog += jump(reg, imm, len(guards) - i - 1 + len(body) // 8)
        prog += body
    prog += _bpf_exit()
    return prog


def open_device_filter_map(bpf_fn=_bpf, log=kmsg):
    """create a BPF_MAP_TYPE_HASH map and return a DeviceFilterMap for the map fd, or None"""
    attr = struct.pack("<IIIIIII16s", _BPF_MAP_TYPE_HASH, DEVICE_MAP_KEY.size, 4, DEVICE_MAP_ENTRIES, 0, 0, 0,
                       b"rhizo_devmap\0")
    fd = bpf_fn(_BPF_MAP_CREATE, attr)
    if fd < 0:
        log(f"BPF_MAP_CREATE failed ({os.strerror(ctypes.get_errno())})")
        return None
    return DeviceFilterMap(fd, bpf_fn)


def drop_device_filter_map():
    """close and clear core.device_filter_map()"""
    devmap = core.device_filter_map()
    if devmap is not None:
        devmap.close()
    core.set_device_filter_map(None)


def describe_allowlist(allowed):
    """return the allow-list as kind major:minor words"""
    words = []
    for kind, major, minor, *excluded in allowed:
        word = f"{kind} {major}:{'*' if minor is None else minor}"
        if excluded and excluded[0]:
            word += " less " + "/".join(str(m) for m in excluded[0])
        words.append(word)
    return ", ".join(words)


def install_device_cgroup_filter(cgroup_dir, policy, log=kmsg, bpf_fn=_bpf,
                                  paths=None, stat_fn=os.stat, sys_root="/sys", proc_root="/proc",
                                  sandbox_id=None, uhid_wait_s=0, devmap=None):
    """attach the default-deny device allow-list program to cgroup_dir with BPF_LINK_CREATE"""
    withheld = withheld_device_majors(policy, log=log, paths=paths, stat_fn=stat_fn)
    if withheld is None:
        return False
    allowed = device_allowlist(policy, log=log, paths=paths, stat_fn=stat_fn, sys_root=sys_root,
                               proc_root=proc_root, sandbox_id=SANDBOX_ID if sandbox_id is None else sandbox_id,
                               uhid_wait_s=uhid_wait_s)
    if allowed is None:
        return False
    shadowed = [w for w in withheld if allowlist_admits(allowed, "c", *w)]
    if shadowed:
        log(f"allowlist_admits is True for the withheld devices {shadowed}")
        return False
    if devmap is None and any(dev[2] == FENCE_MINORS for dev in allowed):
        log("devices.uinput is on and devmap is None")
        return False
    prog = build_device_allowlist_program(allowed, None if devmap is None else devmap.fd)
    prog_buf = ctypes.create_string_buffer(prog, len(prog))
    lic_buf = ctypes.create_string_buffer(b"Rhizo-device-filter")
    name_buf = b"rhizo_devfilt\0"
    load_attr = struct.pack(
        "<IIQQIIQII16sII",
        _BPF_PROG_TYPE_CGROUP_DEVICE, len(prog) // 8,
        ctypes.addressof(prog_buf), ctypes.addressof(lic_buf),
        0, 0, 0, 0, 0, name_buf, 0, 0)
    prog_fd = bpf_fn(_BPF_PROG_LOAD, load_attr)
    if prog_fd < 0:
        log(f"BPF_PROG_LOAD failed ({os.strerror(ctypes.get_errno())})")
        return False
    try:
        try:
            cgroup_fd = os.open(cgroup_dir, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as e:
            log(f"failed to open {cgroup_dir} ({e})")
            return False
        try:
            # BPF_PROG_DETACH does not detach a BPF_LINK_CREATE link
            link_attr = struct.pack("<IIII", prog_fd, cgroup_fd, _BPF_CGROUP_DEVICE, 0) + b"\0" * 32
            link_fd = bpf_fn(_BPF_LINK_CREATE, link_attr)
            if link_fd < 0:
                log(f"BPF_LINK_CREATE on {cgroup_dir} failed ({os.strerror(ctypes.get_errno())})")
                return False
            core.set_device_filter_link(link_fd)
        finally:
            os.close(cgroup_fd)
    finally:
        os.close(prog_fd)
    described = ", ".join(
        ("major %d" % m) if n is None else ("major %d minor %d" % (m, n))
        for m, n in withheld) or "none"
    mapped = "devmap=None" if devmap is None else f"devmap_fd={devmap.fd} admitted={len(devmap.admitted)}"
    log(f"attached the device cgroup filter to {cgroup_dir} allowed={len(allowed)} "
        f"({describe_allowlist(allowed)}) withheld={len(withheld)} ({described}) {mapped}")
    return True
