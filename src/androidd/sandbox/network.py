import os
import subprocess
import time

from sandbox import capabilities, core, uplinks, wifi
from sandbox.core import (GSI_DEBUGGABLE, NETBRIDGED_LOG, NETBRIDGED_RUNTIME_DIR, NETBRIDGED_UNIT,
    NET_GUEST_MAC, NET_HOST_ADDR, NET_POOL_END, NET_POOL_START, NET_SUBNET, RHIZO_ADB_ROOT,
    RHIZO_PERMISSIVE, SANDBOX_ID, VETH_HOST_IF, kmsg)

NET_ULA_PREFIX = os.environ.get(
    "RHIZO_ULA_PREFIX",
    "fd00:12ab:cd34::" if SANDBOX_ID == 0 else f"fd00:12ab:cd34:{SANDBOX_ID:x}::")


def rule_add_args(chain, spec, top=None):
    """return the iptables arguments adding spec to chain"""
    if top is None:
        return ["-A", chain, *spec]
    pos = top.get(chain, 1)
    top[chain] = pos + 1
    return ["-I", chain, str(pos), *spec]


DUMMY0_STEP_TIMEOUT_S = 30


def add_android_dummy0(netns_pid, run=subprocess.run):
    """create dummy0 in the sandbox's netns"""
    for reason, cmd in (("modprobe", ["modprobe", "dummy", "numdummies=0"]),
                        ("link-add", ["nsenter", "-t", str(netns_pid), "-n", "ip", "link", "add", "dummy0",
                                      "type", "dummy"])):
        try:
            r = run(cmd, capture_output=True, text=True, timeout=DUMMY0_STEP_TIMEOUT_S)
            err = f"rc={r.returncode} {r.stderr.strip()}" if r.returncode != 0 else ""
        except subprocess.TimeoutExpired:
            err = f"timeout after {DUMMY0_STEP_TIMEOUT_S}s"
        except OSError as e:
            err = repr(e)
        if err:
            kmsg(f"RHIZO_MARKER dummy0=failed reason={reason} {err}")
            return False
    kmsg(f"RHIZO_MARKER dummy0=created netns_pid={netns_pid}")
    return True


def setup_veth_and_nat(netns_pid):
    """set up the sandbox's veth or wireless pair and NAT"""
    POLICY = capabilities.policy_or_deny(log=kmsg, instance_id=SANDBOX_ID)
    if not POLICY.allows("network.enabled"):
        kmsg("network.enabled is off")
        return
    HOST_IF=VETH_HOST_IF; GUEST_IF="eth0"
    HOST_ADDR=NET_HOST_ADDR; SUBNET=NET_SUBNET
    POOL_START=NET_POOL_START; POOL_END=NET_POOL_END
    GUEST_MAC=NET_GUEST_MAC
    ULA_PREFIX=NET_ULA_PREFIX
    NETBRIDGED_MAIN = wifi.netbridged_main()
    NETBRIDGED_USER = "rhizo-netbridged"
    NETBRIDGED_EXTRA_ARGS=[a for a in os.environ.get("RHIZO_NETBRIDGED_ARGS", "").split(",") if a]
    for mod in ("veth","nf_tables","nf_nat","x_tables","ip_tables","iptable_nat","iptable_filter",
                "nf_conntrack","xt_state","xt_conntrack","xt_MASQUERADE","xt_bpf",
                "ip6_tables","ip6table_nat","ip6table_filter","tun"):
        subprocess.run(["modprobe", mod], capture_output=True)
    UPLINK = None
    _route = subprocess.run(["ip", "-4", "route", "show", "default"],
                             capture_output=True, text=True)
    for _line in _route.stdout.splitlines():
        _parts = _line.split()
        if "dev" in _parts:
            UPLINK = _parts[_parts.index("dev") + 1]
            break
    if UPLINK is None:
        kmsg("no default route")
    def run(*args, check=True):
        """run a command and log a failure"""
        r = subprocess.run(list(args), capture_output=True, text=True)
        if r.returncode != 0:
            kmsg(f"{' '.join(args)} failed rc={r.returncode} ({r.stderr.strip()})")
            if check: raise RuntimeError(args)
        return r
    def ufw_chains(binary):
        """return whether ufw's before-input chain exists"""
        name = "ufw-before-input" if binary == "iptables" else "ufw6-before-input"
        return subprocess.run([binary, "-S", name], capture_output=True).returncode == 0
    tops = {b: ({} if ufw_chains(b) else None) for b in ("iptables", "ip6tables")}
    if tops["iptables"] is not None or tops["ip6tables"] is not None:
        kmsg("ufw-before-input exists")
    def add_once(binary, table, chain, *spec):
        """add an iptables rule unless iptables -C matches the rule"""
        args = [binary] + (["-t", table] if table else [])
        top = tops[binary] if table is None else None
        if run(*args, "-C", chain, *spec, check=False).returncode != 0:
            run(*args, *rule_add_args(chain, spec, top), check=False)
        elif top is not None:
            rule_add_args(chain, spec, top)
    def drop_uplink_forms(binary, source):
        """delete an older launch's NAT and FORWARD rules"""
        for table, chain in (("nat", "POSTROUTING"), (None, "FORWARD")):
            args = [binary] + (["-t", table] if table else [])
            for _line in run(*args, "-S", chain, check=False).stdout.splitlines():
                _rule = _line.split()
                if uplinks.old_nat_rule(_rule, HOST_IF, source):
                    run(*args, "-D", *_rule[1:], check=False)
    try:
        wifi.destroy_pair(HOST_IF)
        run("ip","link","del",HOST_IF, check=False)
        TMP_GUEST_IF = f"rhzg{SANDBOX_ID}"
        run("ip","link","del",TMP_GUEST_IF, check=False)
        _pair_reason = wifi.create_pair(HOST_IF, GUEST_MAC, netns_pid, NETBRIDGED_USER) if core.wifi_armed() else None
        if core.wifi_armed() and _pair_reason is None:
            GUEST_IF = wifi.GUEST_WLAN_IF
        else:
            if _pair_reason:
                wifi.disarm(_pair_reason)
                if not wifi.clear_pair(HOST_IF):
                    kmsg(f"RHIZO_MARKER wifi_pair_not_removed={HOST_IF}")
            run("ip","link","add",TMP_GUEST_IF,"address",GUEST_MAC,"type","veth","peer","name",HOST_IF)
            run("ip","link","set",TMP_GUEST_IF,"netns",str(netns_pid),"name",GUEST_IF)
        run("ip","addr","add",HOST_ADDR,"dev",HOST_IF)
        run("ip","link","set",HOST_IF,"up")
        run("nsenter","-t",str(netns_pid),"-n","ip","link","set","lo","up", check=False)
        run("sysctl","-w","net.ipv4.ip_forward=1")
        drop_uplink_forms("iptables", SUBNET)
        uplinks.ensure_chains(run, "iptables")
        uplinks.fill_chains(run, "iptables", uplinks.default_route_ifaces("-4"))
        add_once("iptables","nat","POSTROUTING","-s",SUBNET,"-j",uplinks.NAT_CHAIN)
        add_once("iptables",None,"FORWARD","-i",HOST_IF,"-j",uplinks.FWD_CHAIN)
        add_once("iptables",None,"FORWARD","-o",HOST_IF,"-m","state",
                    "--state","ESTABLISHED,RELATED","-j","ACCEPT")

        ADB_REACH = POLICY.scope("server.adb_reach")
        PROFILE = POLICY.scope("rhizo.profile")
        has_key = capabilities.has_adb_key((capabilities.OPERATOR_ADB_KEYS,))
        arm_lan = (ADB_REACH == "lan" and SANDBOX_ID == 0 and PROFILE == "server"
                   and not GSI_DEBUGGABLE
                   and not RHIZO_ADB_ROOT and not RHIZO_PERMISSIVE
                   and UPLINK is not None and has_key)
        if ADB_REACH == "lan" and not arm_lan:
            reasons = []
            if SANDBOX_ID != 0:
                reasons.append(f"RHIZO_SANDBOX_ID={SANDBOX_ID} is not 0")
                kmsg("RHIZO_MARKER adb_lan_refused=instance_above_zero")
            if PROFILE != "server":
                reasons.append(f"rhizo.profile={PROFILE} is not server")
            if GSI_DEBUGGABLE:
                reasons.append("the GSI is debuggable")
            if RHIZO_ADB_ROOT:
                reasons.append("RHIZO_ADB_ROOT is set")
            if RHIZO_PERMISSIVE:
                reasons.append("RHIZO_PERMISSIVE is set")
            if UPLINK is None:
                reasons.append("no default route")
            if not has_key:
                reasons.append(f"no operator key at {capabilities.OPERATOR_ADB_KEYS}")
            kmsg("server.adb_reach=lan refused (" + "; ".join(reasons) + ")")
        DNAT_ARGS = DNAT_FWD_ARGS = None
        if UPLINK is not None:
            DNAT_ARGS = ["-i", UPLINK, "-p", "tcp", "--dport", "5555",
                         "-j", "DNAT", "--to-destination", f"{POOL_START}:5555"]
            DNAT_FWD_ARGS = ["-i", UPLINK, "-o", HOST_IF, "-p", "tcp", "-d", POOL_START,
                             "--dport", "5555", "-j", "ACCEPT"]
        if arm_lan:
            add_once("iptables", "nat", "PREROUTING", *DNAT_ARGS)
            add_once("iptables", None, "FORWARD", *DNAT_FWD_ARGS)
            kmsg(f"server.adb_reach=lan armed DNAT {UPLINK}:5555 -> {POOL_START}:5555")
        elif DNAT_ARGS is not None:
            run("iptables", "-t", "nat", "-D", "PREROUTING", *DNAT_ARGS, check=False)
            run("iptables", "-D", "FORWARD", *DNAT_FWD_ARGS, check=False)

        NB_SERVICES = sorted(POLICY.scope("network.services"))
        PROXY_PORT = 8118
        for _nb_i, _nb_a in enumerate(NETBRIDGED_EXTRA_ARGS):
            if _nb_a == "--proxy-port" and _nb_i + 1 < len(NETBRIDGED_EXTRA_ARGS):
                try:
                    PROXY_PORT = int(NETBRIDGED_EXTRA_ARGS[_nb_i + 1])
                except ValueError:
                    pass
        DESKD_PORT = int(os.environ.get("RHIZO_DESKD_PORT", "47100"))

        def _input_allow(proto, port):
            """add an ACCEPT rule for proto traffic to port on HOST_IF"""
            spec = ["-i", HOST_IF, "-p", proto, "--dport", str(port), "-j", "ACCEPT"]
            add_once("iptables", None, "INPUT", *spec)
            add_once("ip6tables", None, "INPUT", *spec)

        for _bin in ("iptables", "ip6tables"):
            for _line in run(_bin, "-S", "INPUT", check=False).stdout.splitlines():
                _rule = _line.split()
                if _rule[:4] == ["-A", "INPUT", "-i", HOST_IF]:
                    run(_bin, "-D", *_rule[1:], check=False)

        _est_spec = ["-i", HOST_IF, "-m", "state", "--state",
                     "ESTABLISHED,RELATED", "-j", "ACCEPT"]
        add_once("iptables", None, "INPUT", *_est_spec)
        add_once("ip6tables", None, "INPUT", *_est_spec)

        for _proto, _port in capabilities.sandbox_input_ports(
                NB_SERVICES, PROXY_PORT, DESKD_PORT):
            _input_allow(_proto, _port)
        for _spec in os.environ.get("RHIZO_GATE_EXTRA_INPUT_PORTS", "").split(","):
            _spec = _spec.strip()
            if not _spec:
                continue
            _xproto, _, _xport = _spec.partition(":")
            if _xproto in ("tcp", "udp") and _xport.isdigit():
                _input_allow(_xproto, int(_xport))
        for _nd in ("router-solicitation", "neighbour-solicitation", "neighbour-advertisement"):
            add_once("ip6tables", None, "INPUT", "-i", HOST_IF, "-p", "ipv6-icmp", "--icmpv6-type", _nd,
                     "-j", "ACCEPT")
        _deny_spec = ["-i", HOST_IF, "-j", "DROP"]
        add_once("iptables", None, "INPUT", *_deny_spec)
        add_once("ip6tables", None, "INPUT", *_deny_spec)

        run("sysctl","-w","net.ipv6.conf.all.forwarding=1", check=False)
        run("sysctl","-w",f"net.ipv6.conf.{HOST_IF}.disable_ipv6=0", check=False)
        run("ip","-6","addr","add",f"{ULA_PREFIX}1/64","dev",HOST_IF, check=False)
        drop_uplink_forms("ip6tables", f"{ULA_PREFIX}/64")
        uplinks.ensure_chains(run, "ip6tables")
        uplinks.fill_chains(run, "ip6tables", uplinks.default_route_ifaces("-6"))
        add_once("ip6tables","nat","POSTROUTING","-s",f"{ULA_PREFIX}/64","-j",uplinks.NAT_CHAIN)
        add_once("ip6tables",None,"FORWARD","-i",HOST_IF,"-j",uplinks.FWD_CHAIN)
        add_once("ip6tables",None,"FORWARD","-o",HOST_IF,"-m","state",
                    "--state","ESTABLISHED,RELATED","-j","ACCEPT")

        try:
            run("systemctl", "stop", f"{NETBRIDGED_UNIT}.service", check=False)
            run("systemctl", "reset-failed", f"{NETBRIDGED_UNIT}.service", check=False)
            try:
                os.unlink(NETBRIDGED_LOG)
            except FileNotFoundError:
                pass
            uplinks.stop_unit(run)
            try:
                uplinks.start_unit(run)
            except Exception as e:
                kmsg(f"RHIZO_MARKER nat_uplinks_start_failed=1 ({e})")
            wifi.stop_push_unit(run)
            if core.wifi_armed():
                try:
                    wifi.start_push_unit(run)
                except Exception as e:
                    kmsg(f"RHIZO_MARKER wifi_push_start_failed=1 ({e})")
            run("systemd-run", f"--unit={NETBRIDGED_UNIT}", "--collect",
                "-p", f"RuntimeDirectory={NETBRIDGED_RUNTIME_DIR}",
                "-p", f"User={NETBRIDGED_USER}",
                "-p", "CapabilityBoundingSet=CAP_NET_RAW CAP_NET_BIND_SERVICE",
                "-p", "AmbientCapabilities=CAP_NET_RAW CAP_NET_BIND_SERVICE",
                "-p", "NoNewPrivileges=yes",
                "-p", f"StandardOutput=file:{NETBRIDGED_LOG}",
                "-p", f"StandardError=file:{NETBRIDGED_LOG}",
                "python3", NETBRIDGED_MAIN,
                "--veth-if", HOST_IF, "--veth-addr", HOST_ADDR.split("/")[0],
                "--subnet", SUBNET, "--uplink", UPLINK or "",
                "--pool-start", POOL_START, "--pool-end", POOL_END,
                "--ula-prefix", ULA_PREFIX,
                "--services", ",".join(NB_SERVICES),
                "--proxy-connect-policy", POLICY.scope("network.proxy_connect"),
                "--state-dir", f"/run/{NETBRIDGED_RUNTIME_DIR}",
                *wifi.netbridged_args(POLICY),
                *NETBRIDGED_EXTRA_ARGS,
                check=True)
        except Exception as e:
            kmsg(f"RHIZO_MARKER netbridged_start_failed=1 ({e})")
        kmsg(f"{'wireless pair' if core.wifi_armed() else 'veth'} {GUEST_IF} netns_pid={netns_pid} "
             f"{HOST_IF}={HOST_ADDR} nat={uplinks.FWD_CHAIN}/{uplinks.NAT_CHAIN} "
             f"default_route={UPLINK or '<none>'} ula={ULA_PREFIX}/64")
        return True
    except Exception as e:
        kmsg(f"RHIZO_MARKER veth_setup_failed=1 ({e})")
        return False


def report_netbridged_liveness():
    """log the NB_READY line from NETBRIDGED_LOG"""
    deadline = time.time() + 2.0
    ready = ""
    while time.time() < deadline:
        try:
            with open(NETBRIDGED_LOG) as f:
                for line in f:
                    if "NB_READY " in line:
                        ready = line.strip()
                        break
        except OSError:
            pass
        if ready:
            break
        time.sleep(0.1)
    if ready:
        kmsg(f"netbridged {ready}")
    else:
        kmsg(f"no NB_READY line in {NETBRIDGED_LOG}")
