# Northflank build and storage guide

**Current scope is build only.** This branch ships no credentials, production data or approval. Building the image validates its environment offline. No cloud worker, order, volume or subscription upgrade is needed to link the repository.

## Connect the private repository

1. Sign in to [Northflank](https://app.northflank.com/) and select a Sandbox team. Check the current price and remaining free allocation. The free plan can require a valid payment method. Decline upgrades.
2. Choose **Integrations → Git → Link** next to GitHub. Install or configure the GitHub App for the account that owns the repository. Select **Only select repositories** and grant access to **day-trader** only.
3. In the desired project choose **Create new → Service → Build**. Combined services have automatic deployment by default. Keep deployment services and deployment pipelines disconnected.
4. Select **day-trader** and branch **cloud-deployment**. Use an exact branch build rule for this branch, with PR builds disabled. Select **Dockerfile**, repository root as the context and the root **Dockerfile**. Use a Linux AMD64 build. Leave build arguments, secrets and runtime variables empty.
5. Choose a free-eligible resource configuration. Check the estimate and remaining allocation before saving. If any cost or upgrade is indicated, stop. Build the reviewed commit only. Confirm that the build step reports a successful runtime check. Stop at the image. Do not deploy, activate the worker or supply keys.

See [Git integration instructions](https://northflank.com/docs/v1/application/collaborate/manage-git-integrations), [build services](https://northflank.com/docs/v1/application/build/build-code-from-a-git-repository) and [Dockerfile builds](https://northflank.com/docs/v1/application/build/build-with-a-dockerfile).

## Free plan and SQLite

At review, [Sandbox pricing](https://northflank.com/pricing) listed up to USD 20 a month of resources, two projects, two services, two jobs and one database, limited compute, always-on availability and volume support. This is a shared allowance. The public matrix does not establish what this team can allocate for zero additional cost. The free container filesystem is ephemeral. A database add-on is not the same as a persistent disk. The site lists persistent disks separately at USD 0.11657 per GiB per month on its usage-based schedule. Check the team estimate before provisioning.

SQLite can stay if a single suitable persistent disk is available. Use the following [volume settings](https://northflank.com/docs/v1/application/databases-and-persistence/add-a-volume) only after separate deployment approval.

| Setting | Required value |
|---|---|
| Service instances | Exactly 1, horizontal autoscaling and HA off |
| Disk | Persistent single read/write, ReadWriteOnce, local block filesystem, start at 1 GiB if supported and within the allowance |
| Mount path | `/data`, writable by UID and GID 10001 |
| State | `/data/state/forward.sqlite3` and adjacent SQLite WAL and shared-memory files |
| Reports | `/data/reports` |
| Public ports and domains | None |
| Credentials | Runtime secret group only, never Docker arguments or build variables |
| Execution mode | Default `check` exits. No trading mode is supported in this image. |

The single-writer service must be stopped before replacement. The adapter rejects missing, read-only, temporary and unrecognized mounts. Its allowlist is ext4, XFS and Btrfs. Confirm both filesystem support and SQLite locking on the actual platform. Do not attach an RWX file share or run a second writer, including scheduled jobs. A 1 GiB volume is a starting estimate. Monitor usage and keep independent, encrypted backups.

## Deferred storage acceptance test

Only after explicit deployment and cost approval, use the same retained volume for two successive containers. The entry point accepts the argument `volume-init` once to create a small SQLite WAL probe. Replace the container without deleting the disk and use `volume-check`. Compare the printed non-secret marker. A mismatch, a failed lock or an unsupported filesystem blocks further setup. Remove the test container before attaching the volume to the sole observer. The probe contains no account or trade information.

If there is no free suitable disk, leave the service undeployed. The proposed fallback is one private PostgreSQL add-on if eligible for the free allocation. Before any migration, review cost, implement a journal adapter with transactions and unique intent/fill constraints, replace local locking with a database advisory lock, test crash recovery and concurrent submissions, and compare reconciled balances and reports in a dry run. No PostgreSQL migration or data transfer has been performed.

## Deferred observer configuration

This is an independent read-only observation service. The Windows order engine remains the only implementation with an approval path. The cloud image has a root-owned observer lock and enforces GET-only broker traffic even with an invalid approval record. No environment flag can enable orders. It makes fresh observations from Alpaca Paper. It never imports the Windows journal. Reports can contain incomplete sessions until there are actual observations.

Before observation, stop and reconcile the local worker and disable its startup. The Windows-stopped flag is an operator attestation. It cannot prove the laptop is off. The cloud observer does not submit or cancel orders. A later change to allow execution would require a separate reviewed handoff, durable single-owner lock and explicit approval.

Only after separate authorization, configure a [runtime-only secret group](https://northflank.com/docs/v1/application/secure/manage-secret-groups) with the two paper credential variables listed in `.env.example`. Keep values out of shell commands, Git and build logs. Set the verified disk marker, attest local shutdown with `DAYTRADER_WINDOWS_STOPPED=confirmed` and select `DAYTRADER_MODE=observe`. Set the entry point argument to `observe`. There is no default activation. Changing the credential profile requires a restart. A changed paper account fails the existing account binding check.

Use [command health checks](https://northflank.com/docs/v1/application/observe/configure-health-checks) after deployment. Set a startup grace period of 90 seconds, liveness every 30 seconds, timeout 8 seconds and 3 failures before restart. The commands run inside the container.

| Purpose | Command |
|---|---|
| Liveness, heartbeat up to 120 seconds old | `python -I -B /service/app/northflank.py health` |
| Readiness, recent paper verification and data checks | `python -I -B /service/app/northflank.py ready` |
| Emergency latch for the observer | `python -I -B /service/app/northflank.py emergency` |

A failed connection removes readiness. The monitoring process retries with backoff. The emergency latch makes readiness fail. Stop the service in Northflank to stop polling. The observer has no order authority. For outstanding orders, use the active Windows controller or Alpaca Paper directly. Revoke exposed keys at Alpaca and rotate any affected runtime secrets.

## Local verification

The main README covers the Windows and skill suites. Run `python -I -B -X utf8 app/test_northflank.py` for portable offline storage, authorization, provider and probe checks. Run `python -I -B -X utf8 app/northflank.py check` in the pinned Python environment for a credential-free startup check. The Linux image uses binary wheels pinned by both version and SHA-256. Review and regenerate pins for a different architecture.
