# Model Room TEST server on Oracle Cloud Always Free

TEST only. Production, Vercel, Supabase data, the Model Room schedules and GitHub Actions are not touched.

Files:
- `provision.sh`: discover / plan / costs (read-only), apply, rollback-network. OCI CLI, run in Oracle Cloud Shell.
- `cloud-init.yaml`: first-boot base setup, with no secrets.
- `test/run_tests.sh`: offline tests against a fake OCI CLI and a fake sshd (`bash test/run_tests.sh`).

## Read-only commands

`discover`, `plan` and `costs` only list and read. Every Oracle call goes through one wrapper that refuses any write
verb (create, update, delete, launch, terminate, attach, detach, action, …) outside `apply` and `rollback-network`,
and exits 90 instead. `plan` prints your home IP masked as `<home-ip>/32`, so its output is safe to share.

```bash
git clone --depth 1 --branch oracle/provision-script https://github.com/Mustafa-ibrar-prog/model-room.git mr && cd mr/deploy/oracle
nano ~/modelroom_oracle.pub            # paste your PUBLIC key (one line). Never the private key: it is refused.
./provision.sh discover
./provision.sh plan --home-ip <your-home-ip> --ssh-public-key ~/modelroom_oracle.pub
```

## Cost and eligibility: "eligible" is not a guarantee of $0

`plan` and `apply` print one line per item. The status is one of these:

| Status | Meaning |
| --- | --- |
| VERIFIED | Checked against Oracle's published Always Free limits and live account data. |
| NOT BILLABLE | No new resource is created (security-list edits, the existing VCN). |
| UNKNOWN | It cannot be verified from published sources. `apply` stops before any change. |
| STOP | A limit would be exceeded. `apply` stops before any change. |

The script checks these items:
- A1 compute: everything already running plus 1 OCPU / 2 GB must stay within 2 OCPU / 12 GB.
- A1 quota from the limits service.
- Disk: the actual sizes of existing boot and block volumes in any live state, plus the 50 GB requested, must stay within 200 GB. The image size is not used.
- Volume backups: no more than 5.
- Outbound data.
- Boot volume performance (10 VPU/GB) and the ephemeral public IPv4: these two are UNKNOWN, because Oracle's Always Free page gives no price or free line for them.

After you have verified an UNKNOWN item yourself, pass `--confirm-verified public-ipv4` and/or
`--confirm-verified boot-performance`. You can verify one with Oracle's Cost Estimator, with Oracle support, or by checking that Cost Analysis shows $0 for an existing ephemeral IP. Without both flags, `apply` stops with nothing changed.

`./provision.sh costs` on day 2 and day 7 reads the real charges from the Usage API. That is the only actual proof.

## Apply: the exact sequence

```bash
./provision.sh apply --home-ip <your-home-ip> --ssh-public-key ~/modelroom_oracle.pub \
  --confirm-verified public-ipv4 --confirm-verified boot-performance
```

1. **Preflight (read-only).** The script stops, with nothing changed, if any of these is true:
   - an UNKNOWN or STOP item;
   - a leftover unattached boot volume from an earlier run;
   - another instance tagged `project=model-room-test`;
   - `model-room-test-1` in PROVISIONING or another unusual state, or two instances with that name;
   - ambiguous SSH rules. Those are: two public SSH rules in one list; public SSH rules in two attached lists; a broader rule (all protocols, or a TCP range that includes 22) that opens SSH to the internet; or no SSH rule and several lists.
2. **Restrict SSH first, before any VM exists.**
   - The script writes a full backup of the security list (ingress and egress, mode 600) to `~/model-room-oci/backups/`.
   - It shows the exact diff and the exact rollback command, then asks you to type `yes`.
   - Only the one public SSH rule (TCP 22–22) has its source changed to your `/32`. If you already have a home-only SSH rule, it is kept and nothing is added for SSH.
   - 80 and 443 are added only if no rule opens them yet. Every other rule, every other list and the egress rules stay as they are. The update uses the list's etag, and the read-back is verified.
   - If the rules are already as intended, for example after an earlier partial run, nothing is changed.
3. **Final check, then launch.**
   - Oracle is read again. If `model-room-test-1` exists in any state, no second VM is launched.
   - The cost table is re-run, and every item must be VERIFIED, CONFIRMED or NOT BILLABLE.
   - The launch details are shown and you type `yes`. The script launches one `VM.Standard.A1.Flex`: 1 OCPU, 2 GB, 50 GB boot at 10 VPU/GB, ephemeral public IP, on-demand.
   - If capacity is out, the script reports it and stops. No other shape is ever tried. With `--try-fault-domains` it tries FAULT-DOMAIN-1..3 once each, same shape.
4. **Verify what exists.** The script checks the shape and size, that the VM is not preemptible, that the boot volume is exactly 50 GB at 10 VPU/GB, and that the public IP is EPHEMERAL.

A re-run is safe. An existing VM is never launched again, and a security list that is already correct is not touched.

## If the launch fails (for example, no A1 capacity)

The security list was already restricted in step 2. Without a VM, that change is harmless. The script:
- confirms that no instance exists;
- prints `./provision.sh rollback-network --backup ~/model-room-oci/backups/security-list-<time>.json`;
- asks: **type `rollback`** to restore the original rules now (verified identical), or **press Enter** to keep them.

If you press Enter, a later `apply` finds the rules already correct and goes straight to the launch. You can also run the
rollback command at any time.

## SSH hardening and the recovery path (no lockout)

cloud-init installs `/usr/local/sbin/modelroom-ssh-harden`. It adds `PasswordAuthentication no`, `PermitRootLogin no`
and `KbdInteractiveAuthentication no` only when two things are true:
- your public key is already in `ubuntu`'s `authorized_keys`;
- `sshd -t` accepts the current configuration and also the hardened one.

ssh is then *reloaded*. It is never restarted on a configuration that has not been validated. If any check fails, the drop-in is removed, the working configuration
stays, and the reason is written to `/var/lib/modelroom/ssh-hardening` and `/var/lib/modelroom/cloud-init.done`. Key
login for `ubuntu` is the same before and after.

Recovery, if you still cannot log in:
1. Check the source IP. If your home IP changed, edit the SSH rule's source in Console > Networking > the security list, or run `rollback-network`.
2. Use the Cloud Shell or serial console connection (Console > the instance > Console connection).
3. The guaranteed path: terminate the VM, tick "delete boot volume", and re-run `apply`. No data lives on this server.

## Rollback for every change

| Change | Rollback |
| --- | --- |
| Security list (step 2) | `./provision.sh rollback-network --backup <file>` restores ingress and egress exactly. It shows the diff, asks for `yes` and verifies the read-back. `apply` prints the exact command. Manual alternative: Console > Networking > VCN > Security Lists > edit the rules back to the backup file. |
| VM firewall 80/443 (cloud-init) | On the VM: `for p in 80 443; do sudo iptables -D INPUT -p tcp -m state --state NEW --dport $p -j ACCEPT; done; sudo netfilter-persistent save` |
| SSH hardening (cloud-init) | On the VM: `sudo rm /etc/ssh/sshd_config.d/60-modelroom.conf && sudo sshd -t && sudo systemctl reload ssh` |
| The VM | Console > Compute > Instances > model-room-test-1 > Terminate, with "delete boot volume" ticked. This is not scripted on purpose. |

The VCN, subnet, internet gateway and route table are never changed. `~/model-room-oci/journal.log` records what each
apply did.

## Limitations

- The script has been tested only offline, against a fake OCI CLI. It has never run against a real Oracle account.
- The public IPv4 and boot volume performance prices are UNKNOWN until you verify them yourself.
- Empty list results (the OCI CLI prints nothing when there are zero items) count as zero. A failed list call, or a response that is not JSON with a `data` list, stops the run. It is never read as "none".
- The instance list covers only the root compartment. A1 usage is cross-checked against the limits service's tenancy-wide count, and the script uses the larger of the two. If that count cannot be read, the A1 quota is UNKNOWN and `apply` stops.
- The limits service reports quota, not physical A1 capacity. "Out of capacity" shows up only at launch.
- cloud-init has been tested only as an extracted script with a fake `sshd`. It has not run on a real VM.
