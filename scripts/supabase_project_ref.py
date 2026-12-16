"""Which Supabase project a database address points at: the project ref only (2026-12-16).

Reads the address from the environment variable PROJECT_DB_URL (never from the command line, so it does not show
up in process lists) and prints ONE line, "project ref: <ref>" or "project ref: unknown (<reason>)". It never
prints the address, host, user name, password or any other part of it.

    python3 scripts/supabase_project_ref.py                     print the ref; exit 0
    python3 scripts/supabase_project_ref.py --expect <ref>      also exit 1 (with a ::error:: line) unless the
                                                                address is exactly that project

Where the ref comes from (both are part of the address, neither is secret):
  * a direct connection:   host db.<ref>.supabase.co
  * the Session pooler:    host <anything>.pooler.supabase.com, user name <role>.<ref>
Both postgresql:// URLs and libpq key=value strings are understood. The URL is parsed by hand, as in
scripts/pooler-url.py, so passwords containing [ ] @ : / # ? still work. A Supabase project ref is 20 lowercase
letters or digits; anything else, an unknown host, or a host and user name naming different projects is "unknown".
"""
import os
import re
import shlex
import sys

REF = re.compile(r"[a-z0-9]{20}")
DIRECT = re.compile(r"db\.([a-z0-9]+)\.supabase\.co")
POOLER = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.pooler\.supabase\.com")


def _parts(raw):
    """(host, user) from a postgresql:// URL or a libpq key=value string; None where absent."""
    m = re.match(r"^postgres(?:ql)?://(.*)@([^@/?#]+?)(?::\d+)?(?:/[^?#]*)?(?:\?.*)?$", raw, re.S)
    if m:
        cred, host = m.groups()
        return host, cred.partition(":")[0] or None
    if "=" in raw and "://" not in raw:
        try:
            pairs = dict(t.partition("=")[::2] for t in shlex.split(raw) if "=" in t)
        except ValueError:
            return None, None
        return pairs.get("host"), pairs.get("user")
    return None, None


def project_ref(raw):
    """(ref, None) for a recognisable Supabase address, else (None, reason). Never returns any other part."""
    raw = (raw or "").strip()
    if not raw:
        return None, "no database address"
    host, user = _parts(raw)
    if not host:
        return None, "not a database address this check understands"
    host = host.strip().lower().rstrip(".")
    found = []
    d = DIRECT.fullmatch(host)
    if d:
        found.append(d.group(1))
    if user and "." in user:
        user_ref = user.rsplit(".", 1)[1].lower()
        if POOLER.fullmatch(host) or d:
            found.append(user_ref)
    if not found:
        return None, "not a Supabase database address"
    if len(set(found)) > 1:
        return None, "the host and the user name name different projects"
    ref = found[0]
    if not REF.fullmatch(ref):
        return None, "not a valid Supabase project ref"
    return ref, None


def main(argv):
    expect = None
    if argv[:1] == ["--expect"]:
        if len(argv) != 2 or not REF.fullmatch(argv[1]):
            print("::error::project ref: --expect needs a valid Supabase project ref")
            return 2
        expect = argv[1]
    elif argv:
        print("usage: supabase_project_ref.py [--expect <ref>]")
        return 2
    ref, why = project_ref(os.environ.get("PROJECT_DB_URL", ""))
    print(f"project ref: {ref}" if ref else f"project ref: unknown ({why})")
    if expect is None:
        return 0
    if ref == expect:
        print(f"project ref: OK (expected {expect})")
        return 0
    print(f"::error::project ref: not the expected project {expect}; refusing")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
