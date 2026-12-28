#!/usr/bin/env python3

import argparse
import errno
import os
import re
import select
import sys
import time

ANCHOR_TEXT = "RHIZO_MARKER launch_start sandbox=%d"
DONE_TEXT = "RHIZO_MARKER sys.boot_completed=1 sandbox=%d"
TRIAL_ANCHOR = re.compile(rb"RHIZO_MARKER gsi_update_try(?:_this_boot)?=")
LEGACY_ANCHOR = re.compile(rb"RHIZO_MARKER launch_start(?! sandbox=)")
LEGACY_DONE = re.compile(rb"RHIZO_MARKER sys\.boot_completed=1(?! sandbox=)")


def markers(instance):
    """return the launch and completion marker patterns"""
    anchor = re.compile(re.escape((ANCHOR_TEXT % instance).encode()) + rb"(?![0-9])")
    done = re.compile(re.escape((DONE_TEXT % instance).encode()) + rb"(?![0-9])")
    if instance == 0:
        return ([anchor, TRIAL_ANCHOR, LEGACY_ANCHOR], [done, LEGACY_DONE])
    return ([anchor], [done])


class MarkerStream:
    """boot marker scan of kmsg records"""

    def __init__(self, anchors, dones):
        """store the anchor and done patterns"""
        self.anchors, self.dones = anchors, dones
        self.completed = False

    def feed(self, rec):
        """record whether a done marker follows the latest anchor in a kmsg record"""
        starts = [m.end() for pattern in self.anchors for m in pattern.finditer(rec)]
        if starts:
            self.anchored, self.completed = True, False
        if getattr(self, "anchored", False):
            at = max(starts) if starts else 0
            if any(pattern.search(rec, at) for pattern in self.dones):
                self.completed = True


def drain(read, stream):
    """call read and feed each record to stream"""
    while True:
        try:
            rec = read()
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return None
            if e.errno == errno.EPIPE:
                continue
            return e
        if not rec:
            return None
        stream.feed(rec)


def instance_arg(value):
    """parse an instance number from 0 to 99"""
    if not value.isdigit() or not 0 <= int(value) <= 99:
        raise argparse.ArgumentTypeError("%r is not 0-99" % value)
    return int(value)


def main():
    """wait for the boot completion marker in kmsg"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=900.0)
    ap.add_argument("--instance", type=instance_arg,
                    default=os.environ.get("RHIZO_SANDBOX_ID", "0"))
    ap.add_argument("--kmsg", default=os.environ.get("RHIZO_KMSG", "/dev/kmsg"))
    args = ap.parse_args()
    if args.timeout <= 0:
        print(f"timeout {args.timeout} is not positive", file=sys.stderr)
        return 1
    anchors, dones = markers(args.instance)

    deadline = time.monotonic() + args.timeout
    try:
        fd = os.open(args.kmsg, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        print(f"failed to open {args.kmsg} ({e})", file=sys.stderr)
        return 1

    stream = MarkerStream(anchors, dones)
    read = lambda: os.read(fd, 65536)  # noqa: E731
    try:
        err = drain(read, stream)
        if err is not None:
            print(f"failed to read {args.kmsg} ({err})", file=sys.stderr)
            return 1
        if stream.completed:
            return 0

        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                print("no completion marker for instance %d within %ss"
                      % (args.instance, args.timeout), file=sys.stderr)
                return 1
            if not poller.poll(left * 1000):
                continue
            err = drain(read, stream)
            if err is not None:
                print(f"failed to read {args.kmsg} ({err})", file=sys.stderr)
                return 1
            if stream.completed:
                return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
