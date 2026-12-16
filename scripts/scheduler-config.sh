#!/usr/bin/env bash
# TEST scheduler branch setting (Model Room, prepared 2026-12-11). Run by hand, from the Preview workflow on a TEST
# branch (mode scheduler-check / scheduler-install / scheduler-ref / scheduler-uninstall), or locally against a
# scratch database in tests.
#
# Every mode first prints the project ref (scripts/supabase_project_ref.py) and, with SCHEDCFG_EXPECT_REF set,
# refuses any other project.
#   bash scripts/scheduler-config.sh check                 read-only: which version is live, which branch it asks for,
#                                                          and the lease heartbeat's security (RLS, privileges, definer)
#   bash scripts/scheduler-config.sh install               supabase/test-only/scheduler_ref/install.sql
#   bash scripts/scheduler-config.sh ref main|test/pipeline   set_ref.sql
#   bash scripts/scheduler-config.sh uninstall             uninstall.sql (the original function, byte for byte)
#   bash scripts/scheduler-config.sh backup                read-only: save the backup below and nothing else
#                                                          (refused unless test_account_controls is 'on')
#   bash scripts/scheduler-config.sh verify-backup <dir> [original|installed|lease]
#                                                          read-only: check a saved backup's SHA256SUMS and that its
#                                                          dispatch_refresh() body matches the live function and the
#                                                          expected version (default: the 20261113 original)
#
# Lease heartbeat (2026-12-15, supabase/test-only/lease_heartbeat; needs install above in place):
#   bash scripts/scheduler-config.sh lease-install         lease_heartbeat/install.sql (setting stays off)
#   bash scripts/scheduler-config.sh lease on|off          lease_heartbeat/set_lease.sql (off = first rollback step)
#   bash scripts/scheduler-config.sh lease-uninstall       lease_heartbeat/uninstall.sql (back to the installed version,
#                                                          7ee37d95, byte for byte; the branch setting is kept)
#
# Connection: $MODELROOM_ODDS_DB_URL (set by scripts/odds-store-connect.sh), else $SUPABASE_DB_URL. Never printed.
# Before any change the live state is saved to $SCHEDCFG_BACKUP_DIR (default $RUNNER_TEMP/scheduler-backup):
# the full pg_get_functiondef() text of every scheduler function, the md5 of dispatch_refresh's body, the
# refresh_ref setting and the function privileges. No secrets: the GitHub token stays in Vault and is not read.
# Each change runs as ONE transaction, so a failure or a dropped connection leaves everything as it was.
set -euo pipefail

MODE="${1:?mode: check | install | ref <branch> | uninstall | backup | verify-backup <dir> [version] | lease-install | lease on|off | lease-uninstall}"
REF="${2:-}"
HERE="$(cd "$(dirname "$0")/.." && pwd)/supabase/test-only/scheduler_ref"
LHERE="$(cd "$(dirname "$0")/.." && pwd)/supabase/test-only/lease_heartbeat"
URL="${MODELROOM_ODDS_DB_URL:-${SUPABASE_DB_URL:-}}"
[ -n "$URL" ] || { echo "::error::no database URL (MODELROOM_ODDS_DB_URL / SUPABASE_DB_URL)"; exit 2; }
[ -z "${GITHUB_ACTIONS:-}" ] || echo "::add-mask::$URL"
BK="${SCHEDCFG_BACKUP_DIR:-${RUNNER_TEMP:-/tmp}/scheduler-backup}/$(date -u +%Y%m%dT%H%M%SZ)-$MODE"
ORIG=bc43bf62833713201a77a683fb09ab0e
NEW=7ee37d95aec3b758eda1cdd139dce7c5
LEASE=0001fc73647d309a0a91eba6a584dd9e

# Every read goes through q(), always in a read-only transaction (the database refuses any write). Changes are
# made only by apply(), with the reviewed SQL files.
q() { PGCONNECT_TIMEOUT=10 PGOPTIONS="-c default_transaction_read_only=on" psql "$URL" -v ON_ERROR_STOP=1 -qtA "$@"; }

state() {  # one line: version, branch dispatched, refresh_ref row, scheduler on/off
  q <<'SQL'
select json_build_object(
  'dispatch_refresh_md5', (select md5(prosrc) from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()')),
  'dispatch_ref_exists', to_regprocedure('scheduler.dispatch_ref()') is not null,
  'refresh_ref_setting', (select value from private.app_settings where key = 'refresh_ref'),
  'refresh_scheduler', (select value from private.app_settings where key = 'refresh_scheduler'),
  'test_account_controls', (select value from private.app_settings where key = 'test_account_controls'),
  'current_user', current_user::text,
  'session_user', session_user::text,
  'function_owner', (select pg_get_userbyid(proowner) from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()')),
  'can_replace_function', (select pg_has_role(current_user, proowner, 'USAGE') from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()')),
  'can_create_in_scheduler', has_schema_privilege(current_user, 'scheduler', 'CREATE'),
  'lease_table_exists', to_regclass('scheduler.lease') is not null,
  'lease_heartbeat_setting', (select value from private.app_settings where key = 'lease_heartbeat'))
SQL
}

describe() {
  python3 -c '
import json, sys
d = json.loads(sys.argv[1]); o, n, l = sys.argv[2], sys.argv[3], sys.argv[4]
v = {o: "original (20261113 migration)", n: "installed (branch from the refresh_ref setting)",
     l: "installed + lease heartbeat (branch from the refresh_ref setting)"}.get(d["dispatch_refresh_md5"], "UNKNOWN")
ref = (d["refresh_ref_setting"] or "main") if d["dispatch_refresh_md5"] in (n, l) else "main (hardcoded)"
row, fn, on = d["refresh_ref_setting"], d["dispatch_ref_exists"], d["refresh_scheduler"]
print(f"dispatch_refresh: {v} | dispatches ask for: {ref} | refresh_ref row: {row} | dispatch_ref(): {fn} | scheduler: {on}")
tac, cu, su = d["test_account_controls"], d["current_user"], d["session_user"]
own, rep, crt = d["function_owner"], d["can_replace_function"], d["can_create_in_scheduler"]
db = "TEST database" if tac == "on" else "NOT the TEST database: install and switching are refused"
print(f"  database: test_account_controls={tac} ({db}) | current_user={cu} session_user={su}"
      f" | dispatch_refresh owner={own} | can replace it: {rep} | can create in scheduler: {crt}")
lt = bool(d.get("lease_table_exists"))
if d["dispatch_refresh_md5"] == l or lt:
    lh = d.get("lease_heartbeat_setting") or "off"
    sends = lh == "on" and d["dispatch_refresh_md5"] == l and lt and ref.split()[0] != "main"
    print(f"  lease heartbeat: setting={lh} | lease table: {lt} | dispatches carry a lease token: {bool(sends)}")
' "$1" "$ORIG" "$NEW" "$LEASE"
}

backup() {
  mkdir -p "$BK"
  q -c "select pg_get_functiondef(p.oid) || E';\n' from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'scheduler' order by p.proname" > "$BK/scheduler_functions.sql"
  q -c "select p.proname || ' ' || coalesce(p.proacl::text, '(default)') from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'scheduler' order by 1" > "$BK/privileges.txt"
  q -c "select 'schema scheduler ' || coalesce(nspacl::text, '(default)') from pg_namespace where nspname = 'scheduler'" >> "$BK/privileges.txt"
  state > "$BK/state.json"
  (cd "$BK" && sha256sum scheduler_functions.sql privileges.txt state.json > SHA256SUMS)   # relative names: checkable anywhere
  echo "backup of the live state: $BK ($(wc -l < "$BK/scheduler_functions.sql") lines of function definitions)"
}

verify_backup() {  # verify_backup <dir> [original|installed|lease]: read-only; exit 1 on any mismatch
  local d="$1" want="${2:-original}" exp label live
  case "$want" in
    original)  exp=$ORIG;  label="20261113 original" ;;
    installed) exp=$NEW;   label="installed (scheduler_ref)" ;;
    lease)     exp=$LEASE; label="installed + lease heartbeat" ;;
    *) echo "::error::verify-backup: expected version must be original, installed or lease"; return 2 ;;
  esac
  [ -f "$d/SHA256SUMS" ] || { echo "::error::no SHA256SUMS in $d"; return 1; }
  if (cd "$d" && sha256sum --quiet -c SHA256SUMS); then echo "checksums: OK ($(wc -l < "$d/SHA256SUMS") files)"
  else echo "::error::checksums: FAILED"; return 1; fi
  live=$(q -c "select md5(prosrc) from pg_proc where oid = to_regprocedure('scheduler.dispatch_refresh()')")
  python3 - "$d" "$live" "$exp" "$label" <<'PY'
import hashlib, json, re, sys
d, live, orig, label = sys.argv[1:5]
sql = open(f"{d}/scheduler_functions.sql").read()
i = sql.find("CREATE OR REPLACE FUNCTION scheduler.dispatch_refresh()")
m = re.compile(r"\nAS (\$[A-Za-z_]*\$)(.*?)\1", re.S).search(sql, i) if i >= 0 else None
if not m:
    print("::error::fingerprint: scheduler.dispatch_refresh() not found in the backup"); sys.exit(1)
saved = hashlib.md5(m.group(2).encode()).hexdigest()
recorded = json.load(open(f"{d}/state.json"))["dispatch_refresh_md5"]
print(f"fingerprint: backup {saved} | recorded at backup time {recorded} | live now {live} | {label} {orig}")
if not (saved == recorded == live == orig):
    print(f"::error::fingerprint: MISMATCH (the backup is not of the live {label} function)"); sys.exit(1)
print(f"fingerprint: OK (backup = live = {label})")
PY
}

# Read-only security check of the lease heartbeat objects (2026-12-16). Catalog queries only, in a read-only
# transaction like every other read here. Exit 1 (with ::error:: lines) if any check fails; nothing to check (and
# exit 0) when the lease heartbeat is not installed. The intended privileged role is the objects' owner.
lease_security() {
  local js
  js=$(q <<'SQL'
select case when to_regclass('scheduler.lease') is null then 'null'::json else json_build_object(
  'table_owner', (select pg_get_userbyid(relowner) from pg_class where oid = to_regclass('scheduler.lease')),
  'rls', (select relrowsecurity from pg_class where oid = to_regclass('scheduler.lease')),
  'policies', (select count(*) from pg_policy where polrelid = to_regclass('scheduler.lease')),
  'table_grants', (select coalesce(json_agg(json_build_object(
        'grantee', case when a.grantee = 0 then 'PUBLIC' else pg_get_userbyid(a.grantee) end, 'privilege', a.privilege_type)), '[]'::json)
      from pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a where c.oid = to_regclass('scheduler.lease')),
  'column_grants', (select count(*) from pg_attribute where attrelid = to_regclass('scheduler.lease') and attacl is not null),
  'functions', (select coalesce(json_agg(json_build_object(
        'name', p.proname, 'owner', pg_get_userbyid(p.proowner), 'security_definer', p.prosecdef, 'config', p.proconfig,
        'execute', (select coalesce(json_agg(case when a.grantee = 0 then 'PUBLIC' else pg_get_userbyid(a.grantee) end), '[]'::json)
                      from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a where a.privilege_type = 'EXECUTE'))
        order by p.proname), '[]'::json)
      from pg_proc p join pg_namespace n on n.oid = p.pronamespace
     where n.nspname = 'scheduler' and p.proname in ('claim_lease', 'renew_lease', 'release_lease')),
  'effective', (select coalesce(json_object_agg(r.rolname, json_build_object(
        'table', has_table_privilege(r.oid, to_regclass('scheduler.lease'), 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER'),
        'execute', exists (select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
                            where n.nspname = 'scheduler' and p.proname in ('claim_lease', 'renew_lease', 'release_lease')
                              and has_function_privilege(r.oid, p.oid, 'EXECUTE')))), '{}'::json)
      from pg_roles r where r.rolname in ('anon', 'authenticated', 'owner_reader'))
) end
SQL
) || { echo "::error::lease security: the catalog query failed"; return 1; }
  python3 - "$js" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
if d is None:
    print("lease security: the lease heartbeat is not installed (nothing to check)")
    sys.exit(0)
bad = []
def check(ok, label, detail):
    print(("  PASS  " if ok else "  FAIL  ") + label + ": " + detail)
    if not ok:
        bad.append(label)
owner = d["table_owner"]
print(f"lease security (read-only; intended privileged role = the owner, {owner}):")
check(d["rls"] is True, "RLS on scheduler.lease", f"enabled={d['rls']}, policies={d['policies']}")
others = sorted({g["grantee"] for g in d["table_grants"]} - {owner})
check(not others and d["column_grants"] == 0, "table privileges",
      "owner only" if not others and d["column_grants"] == 0 else f"also granted to {', '.join(others) or '-'}; column grants {d['column_grants']}")
check("PUBLIC" not in others, "PUBLIC on scheduler.lease", "no privileges" if "PUBLIC" not in others else "HAS privileges")
for role in ("anon", "authenticated", "owner_reader"):
    e = d["effective"].get(role)
    if e is None:
        print(f"  n/a   {role}: role does not exist")
        continue
    check(not e["table"], f"{role} on scheduler.lease", "no access" if not e["table"] else "HAS access")
    check(not e["execute"], f"{role} EXECUTE on the lease functions", "none" if not e["execute"] else "HAS EXECUTE")
names = [f["name"] for f in d["functions"]]
check(names == ["claim_lease", "release_lease", "renew_lease"], "lease functions present", ", ".join(names) or "none")
for f in d["functions"]:
    ex = sorted(set(f["execute"]))
    check(ex == [owner] and f["owner"] == owner, f"{f['name']} EXECUTE", f"owner {f['owner']}; granted to {', '.join(ex) or 'nobody'}")
    check(f["security_definer"] is True and f["config"] == ['search_path=""'], f"{f['name']} SECURITY DEFINER, empty search_path",
          f"definer={f['security_definer']}, config={f['config']}")
if bad:
    print("::error::lease security: FAILED: " + "; ".join(bad))
    sys.exit(1)
print("lease security: all checks passed")
PY
}

apply() {  # apply <file> [psql -v args]: one transaction, all or nothing
  local f="$1" dir="$HERE"; shift
  case "$f" in lease/*) dir="$LHERE"; f="${f#lease/}" ;; esac
  (cd "$dir" && PGCONNECT_TIMEOUT=10 psql "$URL" --single-transaction -v ON_ERROR_STOP=1 -q "$@" -f "$f")
}

# Which Supabase project (2026-12-16): the ref only, taken from the address; the address itself is never printed.
# With SCHEDCFG_EXPECT_REF set (the workflow sets the TEST project's ref), every mode stops here, before any
# database query, unless the address is exactly that project.
if [ -n "${SCHEDCFG_EXPECT_REF:-}" ]; then
  PROJECT_DB_URL="$URL" python3 "$(dirname "$0")/supabase_project_ref.py" --expect "$SCHEDCFG_EXPECT_REF" || exit 1
else
  PROJECT_DB_URL="$URL" python3 "$(dirname "$0")/supabase_project_ref.py"
fi
before=$(state); echo "before: $(describe "$before")"
case "$MODE" in
  check) lease_security; exit $? ;;
  backup)    python3 -c 'import json,sys; sys.exit(0 if json.loads(sys.argv[1])["test_account_controls"] == "on" else 1)' "$before" \
               || { echo "::error::test_account_controls is not on: not the Model Room TEST database, backup refused"; exit 3; }
             backup; echo "backup only: nothing installed, uninstalled or switched"; exit 0 ;;
  verify-backup) python3 -c 'import json,sys; sys.exit(0 if json.loads(sys.argv[1])["test_account_controls"] == "on" else 1)' "$before" \
               || { echo "::error::test_account_controls is not on: not the Model Room TEST database, refused"; exit 3; }
             verify_backup "${REF:?verify-backup needs the backup folder}" "${3:-original}"; exit $? ;;
  install)   backup; apply install.sql ;;
  ref)       case "$REF" in main|test/pipeline) ;; *) echo "::error::ref must be main or test/pipeline"; exit 2;; esac
             backup; apply set_ref.sql -v ref="$REF" ;;
  uninstall) backup; apply uninstall.sql ;;
  lease-install)   backup; apply lease/install.sql ;;
  lease)     case "$REF" in on|off) ;; *) echo "::error::lease must be on or off"; exit 2;; esac
             backup; apply lease/set_lease.sql -v state="$REF" ;;
  lease-uninstall) backup; apply lease/uninstall.sql ;;
  *) echo "::error::unknown mode $MODE"; exit 2 ;;
esac
after=$(state); echo "after:  $(describe "$after")"
