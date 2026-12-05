# Model Room TEST server on Oracle Cloud Always Free

TEST only. Production, Vercel, Supabase data, the Model Room schedules and GitHub Actions are not touched.

Files:
- `provision.sh`: discover / plan / apply / costs / rollback-network (OCI CLI, run in Oracle Cloud Shell).
- `cloud-init.yaml`: first-boot base setup, with no secrets.
- `test/run_tests.sh`: offline tests against a fake OCI CLI (`bash test/run_tests.sh`).

## Run (Oracle Cloud Shell, region US West (San Jose))

```bash
git clone --depth 1 --branch oracle/provision-script https://github.com/Mustafa-ibrar-prog/model-room.git mr && cd mr/deploy/oracle
# paste your PUBLIC key into a file (never the private key):
nano ~/modelroom_oracle.pub
./provision.sh discover                                                          # read-only
./provision.sh plan  --home-ip <your-home-ip> --ssh-public-key ~/modelroom_oracle.pub   # read-only, safe to share
./provision.sh apply --home-ip <your-home-ip> --ssh-public-key ~/modelroom_oracle.pub   # only after approval; asks "yes" per change
./provision.sh costs                                                             # day 2 and day 7: must be $0.00
```

## Rollback for every networking change

| Change | Rollback |
| --- | --- |
| Security list: SSH narrowed to your IP, 80/443 added | `./provision.sh rollback-network --backup ~/model-room-oci/backups/security-list-<time>.json` restores ingress and egress exactly as backed up (shows the diff, asks "yes", verifies the read-back). Apply prints the exact command for its backup. Manual alternative: Console > Networking > VCN > Security Lists > the list > edit the rules back to the backup file's contents. |
| VM firewall: ports 80/443 opened (cloud-init) | On the VM: `for p in 80 443; do sudo iptables -D INPUT -p tcp -m state --state NEW --dport $p -j ACCEPT; done; sudo netfilter-persistent save` |
| SSH hardening (cloud-init) | On the VM: `sudo rm /etc/ssh/sshd_config.d/60-modelroom.conf && sudo systemctl restart ssh` |
| The VM itself (if ever needed) | Console > Compute > Instances > model-room-test-1 > Terminate, with "delete boot volume" ticked. Nothing else depends on it; no data lives on it. Not scripted on purpose. |

The VCN, subnet, internet gateway and route table are never changed, so they need no rollback.
