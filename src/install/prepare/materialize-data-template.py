#!/usr/bin/env python3
"""decompressed APEX seed writer for a directory of capex files"""
import argparse
import hashlib
import os
import sys
import zipfile

MANIFEST_ENTRY = "apex_manifest.pb"
ORIGINAL_APEX_ENTRY = "original_apex"
PAYLOAD_SUFFIX = ".decompressed.apex"
PAYLOAD_MODE = 0o644
DIR_LABEL = b"u:object_r:apex_data_file:s0"
PAYLOAD_LABEL = b"u:object_r:staging_data_file:s0"
DEFAULT_MTIME = 0
BUILDER_VERSION = "2"


class ManifestError(ValueError):
    """exception for an unusable capex"""


def _read_varint(buf, i):
    """read a protobuf varint at an offset"""
    result = 0
    shift = 0
    n = len(buf)
    while True:
        if i >= n:
            raise ManifestError("truncated varint at offset %d" % i)
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7
        if shift > 63:
            raise ManifestError("varint at offset %d exceeds 64 bits" % i)


def parse_protobuf_fields(buf):
    """parse protobuf wire-format fields into a dict"""
    fields = {}
    i, n = 0, len(buf)
    while i < n:
        tag, i = _read_varint(buf, i)
        field_no, wire_type = tag >> 3, tag & 0x7
        if wire_type == 0:
            val, i = _read_varint(buf, i)
        elif wire_type == 1:
            val, i = buf[i:i + 8], i + 8
        elif wire_type == 2:
            length, i = _read_varint(buf, i)
            if i + length > n:
                raise ManifestError("length-delimited field %d overruns buffer" % field_no)
            val, i = buf[i:i + length], i + length
        elif wire_type == 5:
            val, i = buf[i:i + 4], i + 4
        else:
            raise ManifestError("unsupported wire type %d (field %d) at offset %d" % (wire_type, field_no, i))
        fields.setdefault(field_no, []).append(val)
    return fields


def parse_apex_manifest(buf):
    """return the name and version from the manifest"""
    fields = parse_protobuf_fields(buf)
    if 1 not in fields:
        raise ManifestError("no field 1 (name) in apex_manifest.pb")
    if 2 not in fields:
        raise ManifestError("no field 2 (version) in apex_manifest.pb")
    name_raw = fields[1][-1]
    version_raw = fields[2][-1]
    if not isinstance(name_raw, (bytes, bytearray)):
        raise ManifestError("field 1 (name) is not length-delimited")
    if not isinstance(version_raw, int):
        raise ManifestError("field 2 (version) is not a varint")
    try:
        name = name_raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ManifestError("failed to decode field 1 (name) as UTF-8 (%s)" % e)
    if not name:
        raise ManifestError("field 1 (name) is empty")
    if version_raw <= 0:
        raise ManifestError("field 2 (version) is not positive (%d)" % version_raw)
    return name, version_raw


def read_capex(path):
    """read the manifest and payload from a capex"""
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ManifestError("failed to open %s as a zip (%s)" % (path, e))
    with zf:
        names = set(zf.namelist())
        if MANIFEST_ENTRY not in names:
            raise ManifestError("%s has no %s entry" % (path, MANIFEST_ENTRY))
        if ORIGINAL_APEX_ENTRY not in names:
            raise ManifestError("%s has no %s entry" % (path, ORIGINAL_APEX_ENTRY))
        try:
            manifest_bytes = zf.read(MANIFEST_ENTRY)
        except (zipfile.BadZipFile, OSError, RuntimeError) as e:
            raise ManifestError("failed to read %s!%s (%s)" % (path, MANIFEST_ENTRY, e))
        try:
            name, version = parse_apex_manifest(manifest_bytes)
        except ManifestError as e:
            raise ManifestError("%s (%s)" % (path, e))
        try:
            payload = zf.read(ORIGINAL_APEX_ENTRY)
        except (zipfile.BadZipFile, OSError, RuntimeError) as e:
            raise ManifestError("failed to read %s!%s (%s)" % (path, ORIGINAL_APEX_ENTRY, e))
    return name, version, payload


def package_id(name, version):
    """return the name@version package id"""
    return "%s@%d" % (name, version)


def materialize_one(capex_path, out_dir, mtime, write=True, set_labels=True):
    """write the payload of a capex to out_dir"""
    name, version, payload = read_capex(capex_path)
    pkg_id = package_id(name, version)
    sha = hashlib.sha256(payload).hexdigest()
    if write:
        dest_path = os.path.join(out_dir, pkg_id + PAYLOAD_SUFFIX)
        with open(dest_path, "wb") as f:
            f.write(payload)
        os.chmod(dest_path, PAYLOAD_MODE)
        os.utime(dest_path, (mtime, mtime))
        if set_labels:
            os.setxattr(dest_path, "security.selinux", PAYLOAD_LABEL)
    return pkg_id, sha, len(payload)


def materialize(apex_dir, out_dir, exclude, mtime=DEFAULT_MTIME, active_dir=None,
                write=True, set_labels=True, apex_root_dir=None, seed="decompressed"):
    """write the payloads of the capex files"""
    capex_files = sorted(f for f in os.listdir(apex_dir) if f.endswith(".capex"))
    if not capex_files:
        raise ManifestError("no *.capex files under %s" % apex_dir)
    if write:
        if apex_root_dir:
            os.makedirs(apex_root_dir, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)
        if active_dir:
            os.makedirs(active_dir, exist_ok=True)
    results = []
    skipped = []
    for fname in capex_files:
        if fname in exclude:
            skipped.append(fname)
            continue
        pkg_id, sha, size = materialize_one(os.path.join(apex_dir, fname), out_dir, mtime,
                                            write=write and seed != "none",
                                            set_labels=set_labels)
        results.append((pkg_id, sha, size, fname))
    results.sort()
    if write:
        if set_labels:
            os.setxattr(out_dir, "security.selinux", DIR_LABEL)
        if active_dir:
            os.makedirs(active_dir, exist_ok=True)
            if set_labels:
                os.setxattr(active_dir, "security.selinux", DIR_LABEL)
        if apex_root_dir and set_labels:
            os.setxattr(apex_root_dir, "security.selinux", DIR_LABEL)
    return results, skipped


def write_manifest(path, results, skipped):
    """write the manifest file"""
    with open(path, "w") as f:
        f.write("builder_version=%s\n" % BUILDER_VERSION)
        for pkg_id, sha, size, fname in results:
            f.write("%s\t%s\t%d\t%s\n" % (pkg_id, sha, size, fname))
        for fname in skipped:
            f.write("excluded\t-\t-\t%s\n" % fname)


def main():
    """materialize the modules"""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apex-dir", metavar="DIR", help="directory of *.capex files")
    ap.add_argument("--out-dir", metavar="DIR",
                    help="directory for the decompressed payloads")
    ap.add_argument("--active-dir", metavar="DIR", help="active directory to create and label, /data/apex/active")
    ap.add_argument("--apex-root-dir", metavar="DIR",
                    help="parent directory to create and label, /data/apex")
    ap.add_argument("--exclude", metavar="NAME", action="append", default=[],
                    help=".capex file name to exclude, repeatable")
    ap.add_argument("--manifest-out", metavar="FILE",
                    help="write each module's name, version, sha256 and size to FILE")
    ap.add_argument("--manifest-only", action="store_true",
                    help="print the manifest without writing or labelling files")
    ap.add_argument("--mtime", metavar="EPOCH", type=int, default=DEFAULT_MTIME,
                    help="mtime of the written payloads, default %(default)s")
    ap.add_argument("--seed", choices=("decompressed", "none"), default="decompressed",
                    help="decompressed writes all payloads, none writes the labeled directories only, "
                         "default %(default)s")
    a = ap.parse_args()

    if not a.apex_dir or (not a.manifest_only and not a.out_dir):
        ap.error("requires --apex-dir with --out-dir or --manifest-only")

    try:
        results, skipped = materialize(a.apex_dir, a.out_dir or "", set(a.exclude),
                                       mtime=a.mtime, active_dir=a.active_dir,
                                       write=not a.manifest_only,
                                       apex_root_dir=a.apex_root_dir, seed=a.seed)
    except ManifestError as e:
        print("MATERIALIZE_FAILED %s" % e, file=sys.stderr)
        sys.exit(1)

    if a.manifest_out:
        write_manifest(a.manifest_out, results, skipped)
    for pkg_id, sha, size, fname in results:
        print("MODULE %s\t%s\t%d\t%s" % (pkg_id, sha, size, fname))
    for fname in skipped:
        print("EXCLUDED\t%s" % fname)
    seeded = 0 if (a.manifest_only or a.seed == "none") else len(results)
    print("MATERIALIZE_OK modules=%d skipped=%d seed=%s seeded=%d builder_version=%s"
          % (len(results), len(skipped), a.seed, seeded, BUILDER_VERSION))
    sys.exit(0)


if __name__ == "__main__":
    main()
