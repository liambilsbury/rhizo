#!/usr/bin/env python3
import gzip
import json
import os
import sqlite3
import sys
import re

GPL_TEXT = re.compile(r"GNU (LESSER |LIBRARY |AFFERO )?GENERAL PUBLIC LICENSE|GNU (Lesser |Library |Affero )?General Public"
                      r" License|SPDX-License-Identifier:\s*\(?\s*(A|L)?GPL", re.I)
GPL_KIND = re.compile(r"SPDX-license-identifier-(A|L)?GPL|legacy_restricted")
PREBUILT_TYPES = re.compile(r"prebuilt|_import$")

USAGE = """gsi-share-list.py <aosp dir> <product out under aosp dir> <compliance-metadata.db> <apex listing>
                  <image listing> [<prebuilt table>]"""


def notice_gpl_files(notice_gz):
    """return {installed path: lib} for the files with GPL-family notice text"""
    text = gzip.open(notice_gz).read().decode("utf-8", "replace")
    contents = dict(re.findall(r'<file-content contentId="([0-9a-f]+)"><!\[CDATA\[(.*?)\]\]></file-content>', text, re.S))
    hits = {}
    for cid, lib, path in re.findall(r'<file-name contentId="([0-9a-f]+)" lib="([^"]*)">([^<]*)</file-name>', text):
        if GPL_TEXT.search(contents.get(cid, "")):
            hits.setdefault(path, lib)
    return hits


def prebuilts_only(project):
    """return whether a project path starts with prebuilts/ or ends with prebuilts"""
    return project.startswith("prebuilts/") or project.split("/")[-1].endswith("prebuilts")


def nearest(package, by_package):
    """return by_package of package or of the nearest ancestor directory, else None"""
    p = package
    while p:
        if p in by_package:
            return by_package[p]
        p = os.path.dirname(p)
    return None


def share_list(aosp, product_out, db, apex_listing, image_listing, prebuilt_table):
    """return the sorted project,reason rows and the sorted unmapped notice files and unreviewed prebuilts"""
    with open(os.path.join(aosp, ".repo/project.list")) as f:
        projects = sorted((p.strip() for p in f if p.strip()), key=len, reverse=True)

    def project_of(path):
        return next((p for p in projects if path == p or path.startswith(p + "/")), None)

    con = sqlite3.connect(db)
    mods = con.execute("select name, package, module_type, variant, installed_files, built_files, static_deps,"
                       " whole_static_deps, lic_license_kinds from modules").fetchall()
    con.close()
    kinds_by_package = {}
    by_name = {}
    for name, package, mtype, variant, installed, built, sdeps, wsdeps, kinds in mods:
        if mtype == "license":
            kinds_by_package.setdefault(package, set()).update((kinds or "").split())
        else:
            by_name.setdefault(name, []).append((name, package, mtype, variant, installed, built, sdeps, wsdeps))

    apex_files = {}
    apex_paths = set()
    with open(apex_listing) as f:
        for line in f:
            apex, _, inner = line.rstrip("\n").partition("\t")
            if inner and not inner.endswith("/"):
                apex_files.setdefault(os.path.basename(inner), apex)
                apex_paths.add("apex:%s/%s" % (apex, inner))
    table = {}
    with open(prebuilt_table) as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                match, verdict, note = (line.rstrip("\n").split("\t") + ["", ""])[:3]
                table[match] = (verdict, note)

    with open(image_listing) as f:
        image = {line.strip() for line in f if line.strip()}
    system = product_out + "/system/"
    picked = {}
    in_apex = {}
    for rows in by_name.values():
        for r in rows:
            name, variant, installed, built = r[0], r[3], r[4] or "", r[5] or ""
            if not variant.startswith("android"):
                continue
            if any(f.startswith(system) and f[len(system):] in image for f in installed.split()):
                picked.setdefault((name, r[1]), (r, "system"))
            elif "apex" in variant:
                for f in built.split():
                    if "/unstripped/" not in f and os.path.basename(f) in apex_files:
                        in_apex.setdefault(os.path.basename(f), []).append(r)
    for base, cands in in_apex.items():
        built_here = [r for r in cands if not PREBUILT_TYPES.search(r[2])]
        for r in built_here or cands:
            picked.setdefault((r[0], r[1]), (r, "apex " + apex_files[base]))
    queue = list(picked.values())
    while queue:
        r, reason = queue.pop()
        for dep in ((r[6] or "") + " " + (r[7] or "")).split():
            for d in by_name.get(dep, []):
                if d[3].startswith("android") and (dep, d[1]) not in picked:
                    picked[(dep, d[1])] = (d, "static dep of %s (%s)" % (r[0], reason))
                    queue.append(picked[(dep, d[1])])

    out = set()
    problems = []
    for (name, package), (r, reason) in picked.items():
        kinds = nearest(package, kinds_by_package) or set()
        if not any(GPL_KIND.search(k) for k in kinds):
            continue
        project = project_of(package)
        if project is None:
            continue
        if prebuilts_only(project):
            verdict = table.get(project, ("", ""))[0]
            if verdict == "gpl":
                out.add("%s,PREBUILT:%s %s" % (project, name, table[project][1]))
            elif verdict != "not-gpl":
                problems.append("unreviewed prebuilt %s %s" % (project, name))
        else:
            out.add("%s,module:%s %s" % (project, name, reason))
    for match, (verdict, note) in table.items():
        if verdict == "gpl" and match in apex_paths:
            out.add("UPSTREAM,%s %s" % (match, note))

    with open(os.path.join(aosp, product_out, "module-info.json")) as f:
        info = json.load(f)
    source_of = {}
    for mod in info.values():
        for inst in mod.get("installed") or []:
            for src in mod.get("path") or []:
                source_of.setdefault(inst, src)
    unmapped = problems
    for path, lib in notice_gpl_files(os.path.join(aosp, product_out, "system/etc/NOTICE.xml.gz")).items():
        src = source_of.get(product_out + path)
        project = project_of(src) if src else None
        if project is None:
            unmapped.append("no AOSP project for " + path)
        else:
            out.add("%s,notice:%s %s" % (project, path, lib))
    return sorted(out), sorted(unmapped)


def main(argv):
    if len(argv) not in (6, 7):
        print(USAGE, file=sys.stderr)
        return 2
    table = argv[6] if len(argv) == 7 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "gsi-prebuilt-licenses.tsv")
    rows, unmapped = share_list(*argv[1:6], table)
    for r in rows:
        print(r)
    for u in unmapped:
        print("%s" % u, file=sys.stderr)
    return 1 if unmapped else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
