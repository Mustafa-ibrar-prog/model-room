# Model Room TEST site on AWS (Free plan)

TEST only. Production, the Vercel deployment and its settings, Supabase data, GitHub Actions, the models, the schedules
and every ledger stay exactly as they are. Vercel remains the fallback. Nothing in this folder has been run against AWS
except read-only checks.

## How it works

```
GitHub Actions (unchanged) ── refreshes every slot ──▶ `preview` branch (public)
                                                          │  every 2 min: git fetch (ledgers never downloaded)
                                                          ▼
 Internet ─HTTPS 443─▶ Caddy (free Let's Encrypt cert) ─▶ Next.js 16 on 127.0.0.1:3000 (384 MB heap)
                       └─────────────── one EC2 t4g.small, Ubuntu 24.04 arm64, us-east-2 ───────────────┘
 Site settings: one encrypted Systems Manager parameter, read by the server's own role (never printed).
 Admin: Systems Manager from this workspace (no SSH, port 22 closed).
```

- **Data refreshes** (`modeling/` only) swap the published boards in place in under a second. No rebuild.
  The site reads them from disk on every request (`src/server/engine/board.ts`).
- **Code changes** (anything outside `modeling/`) are built as a new release, started on a spare port and checked on `/`
  and `/picks`. Only a healthy build goes live. A failed build keeps the old release and isn't retried until the code
  changes again.
- **Python** isn't needed on the server: the engines keep running in GitHub Actions, as now.
- **Supabase, R2, Gemini and Polymarket** are reached by the site exactly as on Vercel, using the same settings.

## Cost (us-east-2, AWS Price List API, Dec 11 2026)

| Item | Monthly |
| --- | --- |
| EC2 t4g.small (2 vCPU, 2 GB), Free plan eligible | $12.26 |
| Public IPv4 (one Elastic IP) | $3.65 |
| 20 GB gp3 disk | $1.60 |
| Security group, IAM role, Systems Manager, standard parameter | $0.00 |
| **Total at list price** | **$17.51** |

- **On the Free plan you pay $0.** The Free plan cannot charge a card. Usage comes out of credits.
- **Credits:** $100 now. Six months of the server is about $104, so earn at least one more $20 activity. Launching the EC2 server earns one; setting up a cost budget earns another.
- **The Free plan ends Jun 11 2027, or earlier if credits run out.** The account then closes unless you upgrade. After an upgrade, this server would cost about $17.51 a month out of pocket. Nothing upgrades automatically.

## Commands (run from this folder, profile `modelroom`)

| Command | Changes anything? |
| --- | --- |
| `./provision.sh discover` / `plan` / `costs` / `status` | No. A guard refuses every non-read AWS call (exit 90). |
| `./provision.sh apply --approve-cost` | Creates the role, security group, Elastic IP and server. Asks for `yes`. |
| `./provision.sh server status\|logs\|redeploy\|rollback\|unpin\|refresh-env\|rebootstrap` | Runs one fixed action on the server through Systems Manager. |
| `./provision.sh teardown` | Deletes the TEST resources. You type the server name to confirm. |

`apply` stops before creating anything unless all of these hold:
- the account is on the Free plan and active;
- the settings parameter exists;
- credits cover at least a month;
- t4g.small is Free plan eligible;
- no server is mid-change.

It never launches a second server. It always uses standard CPU credits (no surplus charges), IMDSv2 and an encrypted disk.

## Deployment sequence

1. **You:** approve the architecture and cost.
2. **You:** create the settings parameter. Console → Systems Manager → Parameter Store → Create parameter.
   - Name: `/modelroom/test/env`
   - Tier: Standard
   - Type: SecureString, with the default `aws/ssm` key
   - Value: one `NAME=value` per line, copied from Vercel → Settings → Environment Variables → Preview (see the checklist below)

   I never read this value. The server reads it itself.
3. **Me:** `./provision.sh plan`, then `apply --approve-cost --yes` once you say go.
4. **Me:** `./provision.sh status` and `server status`. First boot takes about 10 minutes, including the first build.
5. **Me:** check every page and integration with real data, as was planned for Oracle.
6. **You (approval needed, outside AWS):** add `https://<address>/auth/callback` to Supabase → Authentication → Redirect URLs. Keep the Vercel entries.

## Settings checklist (names only; copy the values from Vercel Preview)

| Name | Needed for | Notes |
| --- | --- | --- |
| `NEXT_PUBLIC_SUPABASE_URL` | sign-in, accounts | required |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` or `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | sign-in | public key only; a secret key here is refused |
| `SUPABASE_SERVICE_ROLE_KEY` (or `SUPABASE_SECRET_KEY`) | server-side account checks | secret |
| `MODELROOM_OWNER_DB_URL` | owner dashboard (read-only) | secret |
| `R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_READ_ACCESS_KEY_ID`, `R2_READ_SECRET_ACCESS_KEY` | archive reads | recommended: a **new read-only R2 token** just for AWS |
| `GEMINI_API_KEY`, `GEMINI_MODEL`, `MODELROOM_GEMINI`, `GEMINI_SITE_DAILY`, `GEMINI_USER_DAILY`, `MODELROOM_PM_TO_GEMINI` | Model Picks / Parlay analysis | as on Vercel |
| `MODELROOM_TEST_OPEN_ACCESS`, `MODELROOM_POTD_LIVE`, `MODELROOM_OWNER_LIVE_MARKETS`, `MODELROOM_ENV` | TEST behaviour | as on Vercel |
| `APP_URL` | links in emails | `https://<address>` |
| `VERCEL_ENV=preview`, `VERCEL=1` | keeps TEST behaviour identical: noindex header, dev-only shortcuts off | not secrets |

Never put these in the file: `NODE_ENV`, `NODE_OPTIONS`, `PORT` or `MODELROOM_PUBLISHED_DIR` (the service sets them and the file is refused if they're there). Also leave out `MODELROOM_DEV_SESSION_EMAIL` and `MODELROOM_PM_FIXTURE`, which are for laptop development only. `ENABLE_TIER_PREVIEW` already comes from the preview branch's `.env.production`.

## Cost-monitoring checklist

- Day 1, day 2 and then weekly: `./provision.sh costs`. It reads the Free plan state and remaining credits (free API).
- Console → Billing and Cost Management → Free Tier: credits remaining and the plan end date.
- Earn activity credits, which needs your approval: create a cost budget (+$20). Launching EC2 earns +$20 by itself.
- Watch for anything other than EC2 instance hours, public IPv4 and EBS gp3 in Cost Explorer. If something else appears, stop and investigate.
- About 30 days before Jun 11 2027: decide whether to upgrade (about $17.51 a month), move, or tear down. Teardown leaves Vercel as it was.

## Rollback

| Problem | Rollback |
| --- | --- |
| A new site release misbehaves | `./provision.sh server rollback` switches to the previous release and pins it, so data keeps updating. `server unpin` resumes automatic deploys. |
| Settings wrong | Fix the parameter in the console, then `server refresh-env`. |
| Server broken | `server rebootstrap` re-runs the idempotent setup. If that fails, `teardown` and `apply`: the server holds no unique data. |
| Give up on AWS | `teardown` removes everything this folder created. Vercel, GitHub, Supabase and R2 never changed. |

## Not done yet, on purpose

- **No AWS resources exist.** `apply` waits for your approval.
- **Next.js 16.4.3:** the self-hosting security issue found during the Oracle prep still applies. The proposed fix, 16.4.5, is a separate decision. Until then the AWS address stays unannounced.
- **Repository privacy:** the server clones the public repo. If the repo is made private, the server will need a read-only deploy key.
- **Backups:** not needed on the server, because nothing unique lives there. The originals are in GitHub, R2 and Supabase.
- **Supabase redirect URL:** a change outside AWS, so it needs your approval.
