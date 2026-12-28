import ctypes
import errno
import os
import time

from sandbox import core
from sandbox.core import (RHIZO_APEX_DIR, RHIZO_DATA_IMG, RHIZO_VENDOR_DIR, RUN_ROOT, SANDBOX_ID,
    beside, current_domain, kmsg, libc)

VBMETA_LOOP_FILE = ("/run/rhizo-vbmeta-loop" if SANDBOX_ID == 0
                    else f"/run/rhizo-vbmeta-loop-{SANDBOX_ID}")
UNMOUNT_TREE_TRIES = 8
RUN_ROOT_UNMOUNT_TRIES = 64


def _remove_tree(path):
    """remove the tree at path"""
    import shutil
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        kmsg(f"failed to remove {path} ({e})")
        return f"remove:{path}"
    return None


def fd_mount_id(fd):
    """return the mount id of fd"""
    with open(f"/proc/self/fdinfo/{fd}") as f:
        for line in f:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise OSError(errno.ENOENT, f"/proc/self/fdinfo/{fd} has no mnt_id")


DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _empty_dir(path):
    """remove the contents of path"""
    try:
        fd = os.open(path, DIR_OPEN_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as e:
        kmsg(f"failed to open {path} as a directory ({e})")
        return f"not-a-directory:{path}"
    try:
        return _remove_under(path, path, fd, fd_mount_id(fd))
    except OSError as e:
        kmsg(f"failed to empty {path} ({e})")
        return f"remove:{path}"
    finally:
        os.close(fd)


def _remove_under(top, path, dir_fd, mount_id):
    """remove the contents of dir_fd on mount mount_id"""
    import stat
    try:
        names = os.listdir(dir_fd)
    except OSError as e:
        kmsg(f"failed to list {path} ({e})")
        return f"remove:{top}"
    for name in names:
        child = os.path.join(path, name)
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as e:
            kmsg(f"failed to stat {child} ({e})")
            return f"remove:{top}"
        try:
            if stat.S_ISDIR(st.st_mode):
                child_fd = os.open(name, DIR_OPEN_FLAGS, dir_fd=dir_fd)
                try:
                    child_mount = fd_mount_id(child_fd)
                    if child_mount != mount_id:
                        kmsg(f"{child} is on mount {child_mount}, {top} is on mount {mount_id}")
                        return f"mounted:{child}"
                    reason = _remove_under(top, child, child_fd, mount_id)
                finally:
                    os.close(child_fd)
                if reason:
                    return reason
                os.rmdir(name, dir_fd=dir_fd)
            else:
                os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        except OSError as e:
            kmsg(f"removing {child}: {e}")
            return f"remove:{top}"
    return None


def clear_run_root(losetup=None, in_use=None, wait_s=5.0):
    """unmount, detach and empty RUN_ROOT"""
    losetup = losetup or _losetup
    if not _unmount_tree(RUN_ROOT, RUN_ROOT_UNMOUNT_TRIES):
        return f"unmount:{RUN_ROOT}"
    reason = release_unused_data_loops(losetup, in_use or _loop_in_use, wait_s)
    if reason:
        return reason
    return _empty_dir(RUN_ROOT)


def _loop_in_use(dev, table="/proc/self/mountinfo", sysblock="/sys/block", opener=os.open):
    """return where dev is mounted or why dev is busy, or None"""
    try:
        with open(f"{sysblock}/{os.path.basename(dev)}/dev") as f:
            dev_number = f.read().strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"failed to read the device number ({e})"
    rows = core.read_mountinfo(table)
    if rows is None:
        return f"failed to read {table}"
    mounted = [row[4] for row in rows if row[2] == dev_number]
    if mounted:
        return f"mounted at {' '.join(mounted)}"
    try:
        fd = opener(dev, os.O_RDONLY | os.O_EXCL | os.O_CLOEXEC)
    except OSError as e:
        if e.errno != errno.EBUSY:
            return f"failed to open with O_EXCL ({e})"
        holders = _loop_holders(dev, sysblock=sysblock)
        return "claimed by a filesystem" + (f" mounted by pids {' '.join(holders)}" if holders else "")
    os.close(fd)
    return None


def release_unused_data_loops(losetup, in_use, wait_s):
    """detach the unused loops of data.img"""
    loops = _loops_backing(RHIZO_DATA_IMG, losetup)
    if loops is None:
        kmsg(f"failed to list the loop devices of {RHIZO_DATA_IMG}")
        return "data-img-loops-unknown"
    for dev in loops:
        use = in_use(dev)
        if use:
            kmsg(f"{RHIZO_DATA_IMG} is still attached at {dev}, {use}")
            return f"data-img-busy:{dev}"
        rc, _out, err = losetup(["-d", dev])
        if rc:
            kmsg(f"failed to detach data.img loop {dev} ({err})")
        else:
            kmsg(f"RHIZO_MARKER data_img_loop_detached dev={dev}")
    left, deadline = loops, time.time() + wait_s
    while left:
        left = _loops_backing(RHIZO_DATA_IMG, losetup)
        if left is None:
            return "data-img-loops-unknown"
        if not left or time.time() >= deadline:
            break
        time.sleep(0.1)
    if left:
        kmsg(f"{RHIZO_DATA_IMG} is still attached at {' '.join(left)} after losetup -d")
        return f"data-img-busy:{left[0]}"
    return None


def _unmount_tree(path, tries=UNMOUNT_TREE_TRIES):
    """unmount the mounts under path and return whether path has no mounts"""
    real = os.path.realpath(path)
    for unmounted in range(tries + 1):
        rows = core.read_mountinfo()
        if rows is None:
            kmsg(f"failed to read the mount table for {path}")
            return False
        reaching = set(core.mounts_reaching(real, rows))
        below = real.rstrip("/") + "/"
        held = [row[4] for row in rows if row[0] in reaching or row[4] == real or row[4].startswith(below)]
        if not held:
            return True
        if unmounted == tries:
            break
        target = max(held, key=lambda p: p.count("/"))
        if libc.umount2(target.encode(), 0) != 0:
            kmsg(f"umount {target} failed ({os.strerror(ctypes.get_errno())})")
            return False
    kmsg(f"{path} is still mounted at {held} after {tries} unmounts")
    return False


def _staging_mounts(root, reach, table="/proc/self/mountinfo"):
    """return the leaf staging mounts under root and the mount count"""
    rows = core.read_mountinfo(table)
    if rows is None:
        return None
    prefix = root + "/"
    ids = {r[0] for r in rows if r[4] == root or r[4].startswith(prefix)}
    for d in reach:
        ids.update(core.mounts_reaching(d, rows))
    parents = {r[1] for r in rows}
    leaves = [(r[0], r[4]) for r in rows if r[0] in ids and r[0] not in parents]
    return leaves, len(ids)


def _losetup(args, sysblock="/sys/block"):
    """run losetup -j or -d in-process"""
    if len(args) == 2 and args[0] == "-j":
        try:
            devs = core.loops_backed_by(args[1], sysblock)
        except OSError as e:
            return 1, "", f"failed to list {sysblock} ({e.strerror})"
        return 0, "".join(f"{d}: []: ({args[1]})\n" for d in devs), ""
    if len(args) == 2 and args[0] == "-d":
        try:
            core.loop_detach(args[1])
        except OSError as e:
            return 1, "", f"failed to detach {args[1]} ({e.strerror})"
        return 0, "", ""
    return 2, "", f"unsupported losetup arguments {args}"


def _umount2(path, flags):
    """return 0, or the errno umount2(2) failed with"""
    return 0 if libc.umount2(path.encode(), flags) == 0 else (ctypes.get_errno() or errno.EIO)


def _loops_backing(img, losetup, sysblock="/sys/block"):
    """return the loop devices backing img"""
    real = os.path.realpath(img)
    names = {img, real, img + " (deleted)", real + " (deleted)"}
    devs = []
    if os.path.exists(real):
        rc, out, _err = losetup(["-j", real])
        if rc != 0:
            return None
        devs = [line.split(":", 1)[0] for line in out.splitlines() if line.strip()]
    try:
        entries = sorted(os.listdir(sysblock))
    except OSError:
        return None
    for name in entries:
        bf = os.path.join(sysblock, name, "loop", "backing_file")
        if not os.path.lexists(bf):
            continue
        try:
            with open(bf) as f:
                backing = f.read().rstrip("\n")
        except FileNotFoundError:
            continue
        except OSError as e:
            if e.errno != errno.ENXIO:
                return None
            continue
        if backing in names and f"/dev/{name}" not in devs:
            devs.append(f"/dev/{name}")
    return devs


def vbmeta_loop_identity(dev, sysblock="/sys/block"):
    """return the <dev> <diskseq> record of an attach"""
    try:
        with open(f"{sysblock}/{os.path.basename(dev)}/diskseq") as f:
            seq = f.read().strip()
    except OSError:
        return None
    return f"{dev} {seq}" if seq.isdigit() else None


def release_vbmeta_loop(record=None, img=None, losetup=None, sysblock="/sys/block", log=kmsg,
                        who="androidd-stop"):
    """detach the vbmeta.img loop in the loop record"""
    record = VBMETA_LOOP_FILE if record is None else record
    img = beside("vbmeta.img") if img is None else img
    losetup = losetup or _losetup

    def drop():
        """remove the loop record"""
        try:
            os.unlink(record)
        except FileNotFoundError:
            pass
        except OSError as e:
            log(f"{who} failed to remove {record} ({e})")
            return False
        return True

    try:
        with open(record) as f:
            text = f.read().strip()
    except FileNotFoundError:
        return True
    except OSError as e:
        log(f"{who} failed to read {record} ({e})")
        return False
    parts = text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        log(f"{who} {record} is {text or '<empty>'!r}, not <dev> <diskseq>")
        return drop()
    dev, seq = parts
    joined = _loops_backing(img, losetup, sysblock)
    if joined is None:
        log(f"{who} failed to list the loop devices of {img}")
        return False
    if dev not in joined:
        log(f"{who} {dev} is not a vbmeta.img loop")
        return drop()
    try:
        with open(f"{sysblock}/{os.path.basename(dev)}/diskseq") as f:
            cur = f.read().strip()
    except FileNotFoundError:
        cur = None
    except OSError as e:
        log(f"{who} failed to read the diskseq of {dev} ({e})")
        return False
    if cur != seq:
        log(f"{who} {dev} diskseq is {cur}, recorded {seq}")
        return drop()
    rc, _out, err = losetup(["-d", dev])
    if rc != 0:
        log(f"{who} losetup -d {dev} failed ({err or f'rc={rc}'})")
        return False
    if not drop():
        return False
    left = _loops_backing(img, losetup, sysblock)
    if left is None or dev in left:
        log(f"{who} vbmeta.img is still attached at {dev} after losetup -d")
        return False
    log(f"{who} detached vbmeta.img loop {dev}")
    return True


def _loop_holders(dev, proc="/proc", sysblock="/sys/block"):
    """return the pids whose mountinfo contains the maj:min of dev"""
    try:
        mm = open(f"{sysblock}/{os.path.basename(dev)}/dev").read().strip()
    except OSError:
        return []
    pids = []
    for d in os.listdir(proc):
        if not d.isdigit():
            continue
        try:
            with open(f"{proc}/{d}/mountinfo") as f:
                if any(line.split()[2:3] == [mm] for line in f):
                    pids.append(d)
        except OSError:
            continue
    return pids


def release_host_staging(run_root=None, data_img=None, log=kmsg, table="/proc/self/mountinfo",
                         umount2=_umount2, losetup=_losetup, wait_s=5.0, who="androidd-stop",
                         sysblock="/sys/block", reach=None, domain=None,
                         vbmeta_record=VBMETA_LOOP_FILE, vbmeta_img=None):
    """unmount the instance host staging and detach the data.img loops"""
    domain = current_domain() if domain is None else domain
    if domain.startswith("u:r:kernel:"):
        log(f"{who} skipped the host staging release in domain {domain}")
        return False
    run_root = (run_root or RUN_ROOT).rstrip("/")
    data_img = data_img or RHIZO_DATA_IMG
    reach = (RHIZO_VENDOR_DIR, RHIZO_APEX_DIR) if reach is None else tuple(reach)
    unmounted, lazy, failure = 0, [], None
    for _ in range(64):
        found = _staging_mounts(run_root, reach, table)
        if found is None:
            failure = f"failed to read {table}"
            break
        leaves, total = found
        if not total:
            break
        if not leaves:
            failure = f"{total} staging mounts under {run_root} have child mounts outside the staging"
            break
        leaves = sorted({mp for _mid, mp in leaves})
        refused = {}
        for mp in leaves:
            err = umount2(mp, 0)
            if err == 0:
                unmounted += 1
            else:
                refused[mp] = err
        if len(refused) < len(leaves):
            continue
        for mp, err in refused.items():
            lerr = umount2(mp, 2)
            if lerr != 0:
                failure = f"failed to unmount {mp} ({os.strerror(err)}, MNT_DETACH {os.strerror(lerr)})"
                break
            unmounted += 1
            lazy.append(f"{mp} ({os.strerror(err)})")
        if failure:
            break
    else:
        failure = f"{run_root} is still mounted after 64 passes"

    devs = _loops_backing(data_img, losetup, sysblock)
    detach_failed = []
    for dev in devs or []:
        rc, _out, err = losetup(["-d", dev])
        if rc != 0:
            detach_failed.append(f"{dev} ({err or f'rc={rc}'})")
    left = devs
    deadline = time.time() + wait_s
    while left:
        left = _loops_backing(data_img, losetup, sysblock)
        if not left or time.time() >= deadline:
            break
        time.sleep(0.1)

    if lazy:
        log(f"{who} detached lazily {', '.join(lazy)}")
    if failure:
        log(f"{who} failed to release the host staging ({failure})")
    if detach_failed:
        log(f"{who} losetup -d failed for {', '.join(detach_failed)}")
    if devs is None or left is None:
        log(f"{who} failed to list the loop devices of {data_img}")
    elif left:
        holders = {d: _loop_holders(d, sysblock=sysblock) for d in left}
        log(f"{who} {data_img} is still attached at {' '.join(left)} after losetup -d (holders {holders})")
    vbmeta_ok = vbmeta_record is None or release_vbmeta_loop(
        vbmeta_record, vbmeta_img, losetup, sysblock, log, who)
    ok = not failure and devs is not None and left == [] and vbmeta_ok
    if ok:
        log(f"{who} host staging released unmounted={unmounted} root={run_root} "
            f"reach={' '.join(reach) or 'none'} data.img loop {' '.join(devs) if devs else 'none'} detached")
    return ok
