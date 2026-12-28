#!/usr/bin/env python3
import collections
import fnmatch
import glob
import hashlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "test", "system", "run")))

HERE = os.path.dirname(os.path.abspath(__file__))

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VAR_DIR = os.path.join(ROOT, "var")
TABLE = os.path.join(HERE, "artifacts.tsv")
SHARE = os.path.join(VAR_DIR, "share")
AFFECTS = os.path.join(ROOT, "test", "system", "run", "affects.tsv")
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
DEB_DEFAULT_DIR = os.path.join(VAR_DIR, "debs")
DEB_TEST = "installer.sh"


class InputsChangedError(Exception):
    """exception for a deb whose routed inputs changed during dpkg-buildpackage"""


Entry = collections.namedtuple("Entry", "name build sources set after")


def test_table(path):
    """return the path of the test artifact table"""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(path))), "test", "artifacts.tsv")


def entries(path=TABLE, text=None):
    """return the rows of the artifact and test tables"""
    if text is None:
        with open(path) as f:
            text = f.read()
        tests = test_table(path)
        if os.path.exists(tests):
            with open(tests) as f:
                text += "\n" + f.read()
    out = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) != 5:
            raise ValueError("artifacts.tsv row has %d tab-separated "
                             "columns, expected 5 (%r)" % (len(parts), line))
        name, build, sources, kind, after = parts
        if kind not in ("payload", "test"):
            raise ValueError("artifacts.tsv row %s has set %r, expected payload or test" % (name, kind))
        out.append(Entry(name, build, sources.split(), kind, [] if after == "-" else after.split()))
    return out


def rows(path=TABLE):
    """return each row as a name, build command and sources tuple"""
    return [(e.name, e.build, e.sources) for e in entries(path)]


def as_entries(table=None):
    """return a table's rows as entries"""
    if table is None:
        return entries()
    return [r if isinstance(r, Entry) else Entry(r[0], r[1], list(r[2]), "payload", []) for r in table]


def source_files(sources, root=ROOT):
    """return the sorted files under the paths"""
    found = []
    for rel in sources:
        path = os.path.join(root, rel)
        if os.path.isdir(path):
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = sorted(d for d in dirnames
                                     if d not in (".git", "__pycache__", "build", "out"))
                for fn in sorted(filenames):
                    found.append(os.path.join(dirpath, fn))
        elif os.path.exists(path):
            found.append(path)
        else:
            found.append(path)
    return sorted(set(found))


def source_hash(sources, root=ROOT):
    """return the sha256 of the relative paths and contents of the source files"""
    h = hashlib.sha256()
    for path in source_files(sources, root):
        h.update(os.path.relpath(path, root).encode("utf-8"))
        h.update(b"\0")
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
        except OSError:
            h.update(b"<absent>")
        h.update(b"\0")
    return h.hexdigest()


def artifact_path(name, share=SHARE, root=ROOT):
    """return the artifact path of a row"""
    if name.startswith("toolchain/"):
        return os.path.join(root, name)
    return os.path.join(share, name)


def product_path(name):
    """return a row's artifact path from the repo root"""
    return name if name.startswith("toolchain/") else "var/share/" + name


def stamp_path(name, share=SHARE, root=ROOT):
    """return the stamp file path for an artifact"""
    return artifact_path(name, share, root) + ".srchash"


def hashed_after(table):
    """return a map of each row to the after-rows another build command builds"""
    build = {e.name: e.build for e in table}
    return {e.name: [a for a in e.after if a in build and build[a] != e.build] for e in table}


def manifest_after(name, root=ROOT):
    """return hashed_after() of tools/build/artifacts.tsv for row name"""
    path = os.path.join(root, "tools", "build", "artifacts.tsv")
    if not os.path.exists(path):
        return []
    return hashed_after(entries(path)).get(name, [])


def row_hash(sources, after=(), share=SHARE, root=ROOT):
    """return a row's stamp value"""
    digest = source_hash(sources, root)
    if not after:
        return digest
    h = hashlib.sha256(digest.encode())
    for a in sorted(after):
        h.update(b"\0" + a.encode("utf-8") + b"\0")
        try:
            with open(stamp_path(a, share, root)) as f:
                h.update(f.read().strip().encode())
        except OSError:
            h.update(b"<absent>")
    return h.hexdigest()


def verdict(name, build, sources, require, share=SHARE, root=ROOT, after=None):
    """return the stamp finding for an artifact, else None"""
    artifact = artifact_path(name, share, root)
    if not os.path.exists(artifact):
        if not require:
            return None
        return ("%s is not staged by %s" % (name, build))
    stamp = stamp_path(name, share, root)
    if not os.path.exists(stamp):
        return ("%s has no source stamp from "
                "%s" % (name, build))
    with open(stamp) as f:
        recorded = f.read().strip()
    current = row_hash(sources, manifest_after(name, root) if after is None else after, share, root)
    if recorded != current:
        return ("%s was built from different sources or after-rows "
                "(stamped %s, current %s) by %s"
                % (name, recorded[:12], current[:12], build))
    return None


def check(require_names=(), table=None, share=SHARE, root=ROOT):
    """return the stamp findings for the table rows"""
    findings = []
    table = as_entries(table)
    after = hashed_after(table)
    for name, build, sources, _set, _after in table:
        if require_names and name not in require_names:
            continue
        bad = verdict(name, build, sources, bool(require_names), share, root, after[name])
        if bad:
            findings.append(bad)
    if require_names:
        known = {e.name for e in table}
        for name in require_names:
            if name not in known:
                findings.append("%s has no row in "
                                "artifacts.tsv" % name)
    return findings


def changed(table=None, share=SHARE, root=ROOT):
    """return the stamps make must rebuild, from the repo root"""
    owed = set()
    table = as_entries(table)
    after = hashed_after(table)
    for name, _build, sources, _set, _after in table:
        stamp = stamp_path(name, share, root)
        ok = os.path.exists(artifact_path(name, share, root)) and os.path.exists(stamp)
        if ok:
            with open(stamp) as f:
                ok = f.read().strip() == row_hash(sources, after[name], share, root)
        if not ok:
            owed.add(name)
    grew = True
    while grew:
        grew = False
        for e in table:
            if e.name not in owed and owed.intersection(e.after):
                owed.add(e.name)
                grew = True
    return [os.path.relpath(stamp_path(e.name, share, root), root) for e in table if e.name in owed]


BUILD_TREES = {"tools/build/graphics/gpu-driver.sh": ("mesa-src",)}


def pending_path(name, root=ROOT):
    """return the path of a row's pre-build hash"""
    return os.path.join(root, "var", "build-pending", name + ".srchash")


def outside_checkout(names, share=SHARE, root=ROOT, table=None):
    """return a finding for each row whose paths resolve outside the checkout"""
    top = os.path.realpath(root)
    scripts = {e.name: build_script(e.build) for e in as_entries(table)}
    refused = []
    for name in names:
        trees = [os.path.join(root, t) for t in BUILD_TREES.get(scripts.get(name, ""), ())]
        for path in [artifact_path(name, share, root), stamp_path(name, share, root), pending_path(name, root)] + trees:
            real = os.path.realpath(path)
            if real.startswith(top + os.sep):
                continue
            rel = os.path.relpath(path, root)
            parts = rel.split(os.sep)
            link = next((os.path.join(*parts[:i]) for i in range(1, len(parts) + 1)
                         if os.path.islink(os.path.join(root, *parts[:i]))), rel)
            target = os.path.realpath(os.path.join(root, link))
            refused.append("row %s path %s resolves to %s outside the checkout "
                           "through the link %s -> %s" % (name, rel, real, link, target))
            break
    return refused


def hasher(table, share, root):
    """return a function giving each row's current hash"""
    table = as_entries(table)
    sources = {e.name: e.sources for e in table}
    after = hashed_after(table)
    return lambda name: row_hash(sources[name], after[name], share, root)


def record_pending(names, table=None, share=SHARE, root=ROOT):
    """write each row hash to var/build-pending and delete the row stamp"""
    current = hasher(table, share, root)
    for name in names:
        path = pending_path(name, root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(current(name) + "\n")
        try:
            os.remove(stamp_path(name, share, root))
        except FileNotFoundError:
            pass


def write_stamps(names, done=False, table=None, share=SHARE, root=ROOT):
    """write each row's stamp and return the refusals"""
    hash_of = hasher(table, share, root)
    refused = []
    for name in names:
        stamp = stamp_path(name, share, root)
        pending = pending_path(name, root)
        current = hash_of(name)
        want = current
        if os.path.exists(pending):
            with open(pending) as f:
                want = f.read().strip()
        if want != current:
            refused.append("%s sources changed during the build (pre-build %s, current %s)"
                           % (name, want[:12], current[:12]))
            try:
                os.remove(stamp)
            except FileNotFoundError:
                pass
        else:
            os.makedirs(os.path.dirname(stamp), exist_ok=True)
            with open(stamp, "w") as f:
                f.write(want + "\n")
        if done and os.path.exists(pending):
            os.remove(pending)
    return refused


def build_script(build):
    """return the script path from a build command"""
    return build.split()[0]


def is_rhizo_deb(deb):
    """return whether the basename of deb matches rhizo_*.deb"""
    return fnmatch.fnmatch(os.path.basename(deb), "rhizo_*.deb")


def deb_stamp_path(deb):
    """return the stamp file path for a .deb"""
    return deb + ".inputs"


def deb_dir():
    """return RHIZO_DEB_DIR or var/debs"""
    return os.environ.get("RHIZO_DEB_DIR") or DEB_DEFAULT_DIR


def find_deb(directory=None):
    """return the last sorted rhizo amd64 deb"""
    cands = sorted(glob.glob(os.path.join(directory or deb_dir(), "rhizo_*_amd64.deb")))
    return cands[-1] if cands else None


def tracked_files(root, include_untracked=True):
    """return the git-listed files in a root"""
    args = ["git", "ls-files", "-z", "-c"]
    if include_untracked:
        args += ["-o", "--exclude-standard"]
    out = subprocess.run(args, cwd=root, capture_output=True, env=GIT_ENV)
    if out.returncode != 0:
        raise RuntimeError("git ls-files failed in %s with exit status %d (%s)"
                            % (root, out.returncode,
                               out.stderr.decode(errors="replace").strip()))
    return [p for p in out.stdout.decode().split("\0") if p]


def git_head(root):
    """return the current git commit of a folder"""
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                         capture_output=True, text=True, env=GIT_ENV)
    if out.returncode != 0:
        raise RuntimeError("git rev-parse HEAD failed in %s with exit status %d (%s)"
                            % (root, out.returncode, out.stderr.strip()))
    return out.stdout.strip()


def sha256_file(path):
    """return the sha256 of a file"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def deb_input_digest(root, affects_tsv=None, path_is_input=None, tracked=None):
    """return the sha256 digest of the routed inputs"""
    affects_tsv = affects_tsv or AFFECTS
    if tracked is None:
        tracked = tracked_files(root)
    if os.path.exists(affects_tsv):
        import affects
        rows = affects.load_affects(affects_tsv)
        tracked = [p for p in tracked if (path_is_input or affects.path_is_input)(p, DEB_TEST, rows)]
    h = hashlib.sha256()
    for rel in sorted(tracked):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        try:
            with open(os.path.join(root, rel), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"<absent>")
        h.update(b"\0")
    return h.hexdigest()


def read_stamp(path):
    """read a stamp file into a dict"""
    out = {}
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or "\t" not in line:
                continue
            k, v = line.split("\t", 1)
            out[k] = v
    return out


def deb_stamp(deb, root=ROOT, affects_tsv=None, path_is_input=None, tracked=None,
              expect_inputs=None):
    """write the stamp file for a deb"""
    digest = deb_input_digest(root, affects_tsv, path_is_input, tracked)
    if expect_inputs is not None and expect_inputs != digest:
        raise InputsChangedError(
            "%s routed inputs changed during dpkg-buildpackage (pre-build %s, "
            "post-build %s)"
            % (os.path.basename(deb), expect_inputs[:12], digest[:12]))
    with open(deb_stamp_path(deb), "w") as f:
        f.write("sha256\t%s\n" % sha256_file(deb))
        f.write("commit\t%s\n" % git_head(root))
        f.write("inputs\t%s\n" % digest)


def deb_require(deb, root=ROOT, affects_tsv=None, path_is_input=None,
                tracked=None, check_sha=True):
    """return the deb stamp finding, else None"""
    stamp = deb_stamp_path(deb)
    if not os.path.exists(stamp):
        return "no stamp"
    recorded = read_stamp(stamp)
    if check_sha and recorded.get("sha256") != sha256_file(deb):
        return "not the stamped package"
    try:
        current = deb_input_digest(root, affects_tsv, path_is_input, tracked)
    except RuntimeError as e:
        return "%s" % e
    if recorded.get("inputs") != current:
        return "inputs changed since the build at commit %s" % recorded.get("commit", "unknown")
    return None


def main(argv):
    """run the argv[1] mode"""
    mode = argv[1] if len(argv) > 1 else "check"
    if mode in ("begin", "stamp"):
        done = mode == "stamp" and argv[2:3] == ["--done"]
        names = argv[3:] if done else argv[2:]
        if not names:
            print("stamps.py begin <name>... | stamp [--done] <name>...", file=sys.stderr)
            return 2
        table = entries()
        known = {e.name for e in table}
        missing = [n for n in names if n not in known]
        if missing:
            print("%s has no row in artifacts.tsv" % " ".join(missing),
                  file=sys.stderr)
            return 2
        linked = outside_checkout(names, table=table)
        if linked:
            for r in linked:
                print(r, file=sys.stderr)
            return 1
        if mode == "begin":
            record_pending(names, table)
            return 0
        refused = write_stamps(names, done, table)
        for r in refused:
            print(r, file=sys.stderr)
        return 1 if refused else 0
    if mode == "changed":
        for stamp in changed():
            print(stamp)
        return 0
    if mode == "products":
        for e in entries():
            if e.set == "payload":
                print(product_path(e.name))
        return 0
    if mode == "deb-digest":
        print(deb_input_digest(ROOT))
        return 0
    if mode == "deb-stamp":
        if len(argv) not in (3, 4):
            print("stamps.py deb-stamp <deb> [pre-digest|@file]", file=sys.stderr)
            return 2
        deb = argv[2]
        if not is_rhizo_deb(deb):
            print("%s is not a rhizo_*.deb" % deb, file=sys.stderr)
            return 2
        pre = None
        if len(argv) == 4:
            pre = argv[3]
            if pre.startswith("@"):
                with open(pre[1:]) as f:
                    pre = f.read().strip()
        try:
            deb_stamp(deb, expect_inputs=pre)
        except InputsChangedError as e:
            print("%s" % e, file=sys.stderr)
            return 3
        return 0
    if mode == "deb-require":
        if len(argv) >= 3:
            deb = argv[2]
        else:
            deb = find_deb()
            if deb is None:
                print("no rhizo_*.deb in %s" % deb_dir(),
                      file=sys.stderr)
                return 1
        reason = deb_require(deb)
        if reason:
            print("%s" % reason)
            return 1
        return 0
    if mode == "require":
        findings = check(require_names=set(argv[2:]))
    elif mode == "check" and argv[2:] == ["--names"]:
        for name, build, sources in rows():
            if verdict(name, build, sources, False):
                print(name)
        return 0
    elif mode == "check":
        findings = check()
    else:
        print("stamps.py "
              "{begin <name>...|stamp [--done] <name>...|changed|products|check [--names]|require <name>...|deb-stamp <deb>|deb-require [deb]}",
              file=sys.stderr)
        return 2
    for f in findings:
        print(f)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
