#!/usr/bin/env python3
"""Fake OCI CLI for offline tests of provision.sh. State lives in $FAKE_STATE (JSON). Logs every call to $FAKE_LOG."""
import json, os, sys
args = sys.argv[1:]
state_f = os.environ["FAKE_STATE"]
st = json.load(open(state_f))
open(os.environ["FAKE_LOG"], "a").write(" ".join(args) + "\n")
def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default
def out(obj):
    q = opt("--query")
    if q:
        import jmespath  # noqa
        obj = jmespath.search(q, obj)
        if "--raw-output" in args and isinstance(obj, (str, int, float, bool)):
            print(str(obj).lower() if isinstance(obj, bool) else obj); return
    print(json.dumps(obj))
def save(): json.dump(st, open(state_f, "w"))
cmd = " ".join(a for a in args if not a.startswith("-"))[:80]
T = "ocid1.tenancy.oc1..t"
if args[:3] == ["iam", "region-subscription", "list"]: out({"data": [{"region-name": "us-sanjose-1", "is-home-region": True}]})
elif args[:3] == ["iam", "availability-domain", "list"]: out({"data": [{"name": "Xx:US-SANJOSE-1-AD-1"}]})
elif args[:3] == ["network", "vcn", "list"]: out({"data": [{"id": "ocid1.vcn.1", "display-name": "model-room-vcn"}]})
elif args[:3] == ["network", "subnet", "list"]: out({"data": [{"id": "ocid1.subnet.1", "prohibit-public-ip-on-vnic": False, "route-table-id": "ocid1.rt.1", "security-list-ids": ["ocid1.sl.1"]}]})
elif args[:3] == ["network", "route-table", "get"]: out({"data": {"route-rules": [{"destination": "0.0.0.0/0", "network-entity-id": "ocid1.internetgateway.1"}]}})
elif args[:3] == ["network", "internet-gateway", "get"]: out({"data": {"is-enabled": True}})
elif args[:3] == ["network", "security-list", "get"]: out({"etag": st["etag"], "data": {"id": "ocid1.sl.1", "display-name": "Default Security List", **st["sl"]}})
elif args[:3] == ["network", "security-list", "update"]:
    if opt("--if-match") != st["etag"]: print("etag mismatch", file=sys.stderr); sys.exit(1)
    def kebab(o):
        import re
        if isinstance(o, dict): return {re.sub(r"[A-Z]", lambda m: "-" + m.group(0).lower(), k): kebab(v) for k, v in o.items()}
        if isinstance(o, list): return [kebab(x) for x in o]
        return o
    def load(v): return json.load(open(v[7:])) if v.startswith("file://") else json.loads(v)
    ing, egr = load(opt("--ingress-security-rules")), load(opt("--egress-security-rules"))
    st["camel_seen"] = any("tcpOptions" in r for r in ing if r.get("protocol") == "6")
    st["sl"] = {"ingress-security-rules": kebab(ing), "egress-security-rules": kebab(egr)}; st["etag"] = st["etag"] + "x"; save(); out({"data": {}})
elif args[:3] == ["compute", "instance", "list"]: out({"data": st["instances"]})
elif args[:3] == ["limits", "resource-availability", "get"]: print("available 4 used 0")
elif args[:3] == ["bv", "boot-volume", "list"]: out({"data": [b for b in st.get("boots", [])]})
elif args[:3] == ["bv", "volume", "list"]: out({"data": []})
elif args[:3] == ["compute", "image", "list"]: out({"data": [{"id": "ocid1.image.1", "display-name": "Canonical-Ubuntu-24.04-aarch64-2026.11.01-0", "size-in-mbs": 47694}]})
elif args[:3] == ["compute", "instance", "launch"]:
    if os.environ.get("FAKE_CAPACITY") == "none":
        print('ServiceError: {"code": "InternalError", "message": "Out of host capacity.", "opc-request-id": "abc"}', file=sys.stderr); sys.exit(1)
    st["instances"].append({"id": "ocid1.instance.1", "display-name": "model-room-test-1", "shape": "VM.Standard.A1.Flex", "lifecycle-state": "RUNNING", "shape-config": {"ocpus": 1.0, "memory-in-gbs": 2.0}})
    save(); out({"data": {"id": "ocid1.instance.1"}})
elif args[:3] == ["compute", "instance", "get"]: out({"data": {"shape": "VM.Standard.A1.Flex", "shape-config": {"ocpus": 1.0, "memory-in-gbs": 2.0}, "lifecycle-state": "RUNNING"}})
elif args[:3] == ["compute", "boot-volume-attachment", "list"]: out({"data": [{"boot-volume-id": "ocid1.bv.1"}]})
elif args[:3] == ["bv", "boot-volume", "get"]: out({"data": {"size-in-gbs": 47, "vpus-per-gb": 10}})
elif args[:3] == ["compute", "vnic-attachment", "list"]: out({"data": [{"vnic-id": "ocid1.vnic.1"}]})
elif args[:3] == ["network", "vnic", "get"]: out({"data": {"public-ip": "129.146.0.10"}})
elif args[:3] == ["network", "public-ip", "get"]: out({"data": {"lifetime": "EPHEMERAL"}})
elif args[:2] == ["usage-api", "usage-summary"]: out({"data": {"items": [{"service": "Compute", "computed-amount": 0}, {"service": "Block Storage", "computed-amount": 0.0}]}})
else: print("fake oci: unhandled " + cmd, file=sys.stderr); sys.exit(2)
