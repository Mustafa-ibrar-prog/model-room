#!/usr/bin/env python3
"""Fake OCI CLI for offline tests of provision.sh (no network, no Oracle account).
State in $FAKE_STATE (JSON); every call is appended to $FAKE_LOG. Env FAKE_CAPACITY=none makes launches fail."""
import json
import os
import re
import sys

import jmespath

args = sys.argv[1:]
state_f = os.environ["FAKE_STATE"]
st = json.load(open(state_f))
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")


def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default


def out(obj):
    # Real OCI CLI: a "list" with zero items prints nothing at all (exit 0), unless FAKE_EMPTY=json.
    if args[2:3] == ["list"] and isinstance(obj, dict) and obj.get("data") == [] and not opt("--query") \
            and os.environ.get("FAKE_EMPTY") != "json":
        return
    q = opt("--query")
    if q:
        obj = jmespath.search(q, obj)
        if "--raw-output" in args and isinstance(obj, (str, int, float, bool)):
            print(str(obj).lower() if isinstance(obj, bool) else obj)
            return
    print(json.dumps(obj))


def save():
    json.dump(st, open(state_f, "w"))


def kebab(o):
    if isinstance(o, dict):
        return {re.sub(r"[A-Z]", lambda m: "-" + m.group(0).lower(), k): kebab(v) for k, v in o.items()}
    if isinstance(o, list):
        return [kebab(x) for x in o]
    return o


def load(v):
    return json.load(open(v[7:])) if v.startswith("file://") else json.loads(v)


a3 = args[:3]
if a3 == ["iam", "region-subscription", "list"]:
    out({"data": [{"region-name": "us-sanjose-1", "is-home-region": True}]})
elif a3 == ["iam", "availability-domain", "list"]:
    out({"data": [{"name": "Xx:US-SANJOSE-1-AD-1"}]})
elif a3 == ["network", "vcn", "list"]:
    out({"data": [{"id": "ocid1.vcn.1", "display-name": "model-room-vcn"}]})
elif a3 == ["network", "subnet", "list"]:
    out({"data": [{"id": "ocid1.subnet.1", "prohibit-public-ip-on-vnic": False, "route-table-id": "ocid1.rt.1",
                   "security-list-ids": list(st["sls"].keys())}]})
elif a3 == ["network", "route-table", "get"]:
    out({"data": {"route-rules": [{"destination": "0.0.0.0/0", "network-entity-id": "ocid1.internetgateway.1"}]}})
elif a3 == ["network", "internet-gateway", "get"]:
    out({"data": {"is-enabled": True}})
elif a3 == ["network", "security-list", "get"]:
    i = opt("--security-list-id")
    sl = st["sls"][i]
    out({"etag": sl["etag"], "data": {"id": i, "display-name": sl["name"], "ingress-security-rules": sl["in"], "egress-security-rules": sl["out"]}})
elif a3 == ["network", "security-list", "update"]:
    i = opt("--security-list-id")
    sl = st["sls"][i]
    if opt("--if-match") != sl["etag"]:
        print("etag mismatch", file=sys.stderr)
        sys.exit(1)
    ing, egr = load(opt("--ingress-security-rules")), load(opt("--egress-security-rules"))
    st["camel_seen"] = any("tcpOptions" in r for r in ing if r.get("protocol") == "6")
    sl["in"], sl["out"], sl["etag"] = kebab(ing), kebab(egr), sl["etag"] + "x"
    save()
    out({"data": {}})
elif a3 == ["compute", "instance", "list"]:
    mode = st.get("instance_list")
    if mode == "error":
        print('ServiceError: {"code": "NotAuthorizedOrNotFound", "status": 404}', file=sys.stderr)
        sys.exit(1)
    elif mode == "garbage":
        print("<html>502 Bad Gateway</html>")
    elif mode == "nodata":
        print(json.dumps({"opc-next-page": "x"}))
    elif mode == "truncated":
        print('{"data": [{"id": "ocid1.instance.1", ')
    elif mode == "badsize":
        out({"data": [dict(i, **{"shape-config": {"ocpus": "two", "memory-in-gbs": None}}) for i in st["instances"]]})
    else:
        out({"data": st["instances"]})
elif a3 == ["limits", "resource-availability", "get"]:
    if st.get("limits") == "error":
        print("NotAuthorized", file=sys.stderr)
        sys.exit(1)
    key = "cores" if "core" in opt("--limit-name") else "mem"
    a1 = [i for i in st["instances"] if i.get("shape") == "VM.Standard.A1.Flex" and i.get("lifecycle-state") != "TERMINATED"]
    used = st.get("limits_used") or {"cores": sum(i["shape-config"]["ocpus"] for i in a1), "mem": sum(i["shape-config"]["memory-in-gbs"] for i in a1)}
    out({"data": {"available": st.get("limits", {"cores": 4, "mem": 24})[key], "used": used[key]}})
elif a3 == ["bv", "boot-volume", "list"]:
    out({"data": st.get("boots", [])})
elif a3 == ["bv", "volume", "list"]:
    out({"data": st.get("vols", [])})
elif a3 == ["bv", "backup", "list"]:
    out({"data": st.get("vbackups", [])})
elif a3 == ["bv", "boot-volume-backup", "list"]:
    out({"data": st.get("backups", [])})
elif a3 == ["compute", "boot-volume-attachment", "list"]:
    iid = opt("--instance-id")
    atts = st.get("atts", [])
    out({"data": [a for a in atts if iid is None or a["instance-id"] == iid]})
elif a3 == ["compute", "image", "list"]:
    out({"data": [{"id": "ocid1.image.1", "display-name": "Canonical-Ubuntu-24.04-aarch64-2026.11.01-0", "size-in-mbs": 47694}]})
elif a3 == ["compute", "instance", "launch"]:
    if os.environ.get("FAKE_CAPACITY") == "none":
        print('ServiceError: {"code": "InternalError", "message": "Out of host capacity.", "opc-request-id": "abc"}', file=sys.stderr)
        sys.exit(1)
    src = json.loads(opt("--source-details"))
    st["launched_boot_gb"] = src.get("bootVolumeSizeInGBs")
    st["instances"].append({"id": "ocid1.instance.new", "display-name": opt("--display-name"), "shape": opt("--shape"),
                            "lifecycle-state": "RUNNING", "shape-config": {"ocpus": 1.0, "memory-in-gbs": 2.0},
                            "freeform-tags": json.loads(opt("--freeform-tags"))})
    st.setdefault("boots", []).append({"id": "ocid1.bv.new", "display-name": opt("--display-name") + " (Boot Volume)",
                                       "size-in-gbs": src.get("bootVolumeSizeInGBs", 47), "vpus-per-gb": src.get("bootVolumeVpusPerGB"),
                                       "lifecycle-state": "AVAILABLE", "freeform-tags": {}})
    st.setdefault("atts", []).append({"instance-id": "ocid1.instance.new", "boot-volume-id": "ocid1.bv.new", "lifecycle-state": "ATTACHED"})
    save()
    out({"data": {"id": "ocid1.instance.new"}})
elif a3 == ["compute", "instance", "get"]:
    i = next(x for x in st["instances"] if x["id"] == opt("--instance-id"))
    out({"data": i})
elif a3 == ["bv", "boot-volume", "get"]:
    b = next(x for x in st["boots"] if x["id"] == opt("--boot-volume-id"))
    out({"data": b})
elif a3 == ["compute", "vnic-attachment", "list"]:
    out({"data": [{"vnic-id": "ocid1.vnic.1"}]})
elif a3 == ["network", "vnic", "get"]:
    out({"data": {"public-ip": "129.146.0.10"}})
elif a3 == ["network", "public-ip", "get"]:
    out({"data": {"lifetime": "EPHEMERAL"}})
elif args[:2] == ["usage-api", "usage-summary"]:
    out({"data": {"items": [{"service": "Compute", "computed-amount": 0}, {"service": "Block Storage", "computed-amount": 0.0}]}})
else:
    print("fake oci: unhandled " + " ".join(args[:4]), file=sys.stderr)
    sys.exit(2)
