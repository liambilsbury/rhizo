#!/usr/bin/env python3
import os
import re
import sys

LIST_PATHS = {"enable": "/usr/lib/rhizo/install/units.enable", "start": "/usr/lib/rhizo/install/units.start"}
UNITS = r"((?:'[^'\s]+' ?)+)>/dev/null \|\| true"
PATTERNS = (
    ("enable", re.compile(r"^[ \t]*deb-systemd-helper enable %s$" % UNITS)),
    ("start", re.compile(r"^[ \t]*deb-systemd-invoke \$_dh_action %s$" % UNITS)),
    (None, re.compile(r"^[ \t]*deb-systemd-helper --user enable %s$" % UNITS)),
)
CANDIDATE = re.compile(r"\bdeb-systemd-invoke\b|\bdeb-systemd-helper(?:[ \t]+-\S+)*[ \t]+enable\b")


def unit_lists(postinst):
    """return the enable and start unit lists"""
    lists, problems = {"enable": set(), "start": set()}, []
    for n, line in enumerate(postinst.split("\n"), 1):
        if not CANDIDATE.search(line):
            continue
        for kind, rx in PATTERNS:
            m = rx.match(line)
            if m:
                if kind:
                    lists[kind].update(re.findall(r"'([^']+)'", m.group(1)))
                break
        else:
            problems.append("line %d matches CANDIDATE and no PATTERNS entry (%s)" % (n, line.strip()))
    for kind, units in lists.items():
        if not units:
            problems.append("no %s unit" % kind)
    return {k: sorted(v) for k, v in lists.items()}, problems


def main(argv):
    """write the unit lists of a postinst to a folder"""
    if len(argv) != 3:
        print("deb_unit_lists.py <postinst> <dir>", file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as fh:
        lists, problems = unit_lists(fh.read())
    for p in problems:
        print("%s %s" % (argv[1], p), file=sys.stderr)
    if problems:
        return 1
    for kind, units in lists.items():
        with open(os.path.join(argv[2], os.path.basename(LIST_PATHS[kind])), "w") as fh:
            fh.write("".join(u + "\n" for u in units))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
