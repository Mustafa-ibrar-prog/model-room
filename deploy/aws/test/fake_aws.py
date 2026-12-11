#!/usr/bin/env python3
"""Fake AWS CLI for offline tests of provision.sh (no network, no AWS account).
State in $FAKE_STATE (JSON); every call is appended to $FAKE_LOG (one line, args joined by spaces)."""
import json
import os
import sys

args = sys.argv[1:]
st = json.load(open(os.environ["FAKE_STATE"]))
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(args) + "\n")

# drop global options
clean, i = [], 0
while i < len(args):
    if args[i] in ("--profile", "--region", "--output"):
        i += 2
        continue
    clean.append(args[i]); i += 1
svc, op, rest = clean[0], clean[1], clean[2:]


def opt(name, default=None):
    return rest[rest.index(name) + 1] if name in rest else default


def save():
    json.dump(st, open(os.environ["FAKE_STATE"], "w"))


def out(obj):
    q = opt("--query")
    if q:
        import jmespath
        obj = jmespath.search(q, obj)
    print(json.dumps(obj))


def tagged(items):
    return [x for x in items if {"Key": "project", "Value": "model-room-test"} in x.get("Tags", [])]


T = [{"Key": "project", "Value": "model-room-test"}]
key = (svc, op)
if key == ("sts", "get-caller-identity"):
    out({"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/x/y", "UserId": "z"})
elif key == ("freetier", "get-account-plan-state"):
    out(st["plan"])
elif key == ("ec2", "describe-vpcs"):
    out({"Vpcs": [{"VpcId": "vpc-1"}]})
elif key == ("ec2", "describe-subnets"):
    out({"Subnets": [{"SubnetId": "subnet-b", "AvailabilityZone": "us-east-2b"}, {"SubnetId": "subnet-a", "AvailabilityZone": "us-east-2a"}]})
elif key == ("ec2", "describe-instances"):
    ids = opt("--instance-ids")
    live = [x for x in st["instances"] if x["State"]["Name"] != "terminated"]
    if ids:
        live = [x for x in st["instances"] if x["InstanceId"] == ids]
    out({"Reservations": [{"Instances": live}] if live else []})
elif key == ("ec2", "describe-addresses"):
    out({"Addresses": tagged(st["eips"])})
elif key == ("ec2", "describe-security-groups"):
    out({"SecurityGroups": st["sgs"]})
elif key == ("iam", "list-instance-profiles-for-role"):
    if not st["role"]:
        print("NoSuchEntity", file=sys.stderr); sys.exit(254)
    out({"InstanceProfiles": [{"InstanceProfileName": "modelroom-test-ec2"}] if st["profile"] else []})
elif key == ("ssm", "describe-parameters"):
    out({"Parameters": [{"Name": "/modelroom/test/env", "Type": "SecureString"}] if st["param"] else []})
elif key == ("ssm", "get-parameter"):
    if "--with-decryption" in rest:
        st["decrypted_read"] = True; save()
    out({"Parameter": {"Value": "ami-0abc"}})
elif key == ("ec2", "describe-instance-types"):
    out({"InstanceTypes": [{"InstanceType": t} for t in st["eligible"]]})
elif key == ("iam", "create-role"):
    st["role"] = True; save(); out({"Role": {}})
elif key == ("iam", "create-instance-profile"):
    st["profile"] = True; save(); out({})
elif key in {("iam", "attach-role-policy"), ("iam", "put-role-policy"), ("iam", "add-role-to-instance-profile"),
             ("iam", "remove-role-from-instance-profile"), ("iam", "delete-role-policy"), ("iam", "detach-role-policy")}:
    pass
elif key == ("iam", "delete-instance-profile"):
    st["profile"] = False; save()
elif key == ("iam", "delete-role"):
    st["role"] = False; save()
elif key == ("ec2", "create-security-group"):
    st["sgs"].append({"GroupId": "sg-1", "GroupName": opt("--group-name")}); save(); out({"GroupId": "sg-1"})
elif key == ("ec2", "authorize-security-group-ingress"):
    st["ingress"] = rest[rest.index("--ip-permissions") + 1:]; save(); out({})
elif key == ("ec2", "delete-security-group"):
    st["sgs"] = []; save()
elif key == ("ec2", "allocate-address"):
    st["eips"].append({"PublicIp": "3.14.15.92", "AllocationId": "eipalloc-1", "Tags": T}); save()
    out({"PublicIp": "3.14.15.92", "AllocationId": "eipalloc-1"})
elif key == ("ec2", "release-address"):
    st["eips"] = []; save()
elif key == ("ec2", "run-instances"):
    if st.get("capacity") == "none":
        print("InsufficientInstanceCapacity", file=sys.stderr); sys.exit(254)
    ud = open(opt("--user-data")[7:]).read()
    st["launch"] = {"type": opt("--instance-type"), "credit": opt("--credit-specification"), "meta": opt("--metadata-options"),
                    "bdm": opt("--block-device-mappings"), "profile": opt("--iam-instance-profile"), "user_data": ud}
    st["instances"].append({"InstanceId": "i-1", "InstanceType": opt("--instance-type"), "State": {"Name": "running"},
                            "PublicIpAddress": None, "Tags": T})
    save(); out({"Instances": [{"InstanceId": "i-1"}]})
elif key == ("ec2", "wait"):
    pass
elif key == ("ec2", "associate-address"):
    for x in st["instances"]:
        x["PublicIpAddress"] = "3.14.15.92"
    save(); out({})
elif key == ("ec2", "terminate-instances"):
    for x in st["instances"]:
        x["State"]["Name"] = "terminated"
    save(); out({})
elif key == ("ec2", "describe-instance-credit-specifications"):
    out({"InstanceCreditSpecifications": [{"CpuCredits": "standard"}]})
elif key == ("ssm", "describe-instance-information"):
    out({"InstanceInformationList": [{"PingStatus": "Online"}]})
elif key == ("ssm", "send-command"):
    st["sent"] = json.loads(opt("--parameters"))["commands"][0]; save(); out({"Command": {"CommandId": "c-1"}})
elif key == ("ssm", "get-command-invocation"):
    out({"Status": "Success", "StandardOutputContent": "fake output", "StandardErrorContent": ""})
else:
    print("fake aws: unhandled " + " ".join(clean[:3]), file=sys.stderr)
    sys.exit(2)
