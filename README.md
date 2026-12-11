# Multi-Account Database Version Monitor on AWS

A serverless, multi-account monitoring system that continuously scans RDS and
Aurora database instances across an entire AWS estate, classifies each database instance's
version-compliance posture (EOL / outdated-minor / outdated-major / RDS Extended
Support), publishes CloudWatch metrics and alarms, notifies account owners, and
presents a DBA dashboard for drill-down. Built as an AWS CDK (TypeScript)
application deploying to a central monitoring account, with Python 3.14 Lambdas
doing the work.

The application lives under [`iac/roots/rds-version-monitor/`](iac/roots/rds-version-monitor/);
all commands below are run from that directory unless noted.

> **Warning:** This is sample code, for non-production usage. You should work with your
> security and legal teams to meet your organizational security, regulatory and
> compliance requirements before deployment.

## Quick start

You need Node.js 22 or later, Python 3.14 (for the tests) and the AWS CLI, with
credentials for the central monitoring account. Run the commands from
`iac/roots/rds-version-monitor/`.

1. **Deploy the read-only role in each account you want to monitor**, from
   `cross-account/cross-account-role.yaml`. Set `MonitoringAccountId` to the
   central monitoring account's ID, and `ScannerRoleName` to
   `<appName>-<envName>-scanner` from `cdk.json` (`rds-version-monitor-dev-scanner`
   with the defaults). See [Prerequisites](#prerequisites), step 2.
2. **Edit `cdk.json`.** Set `monitoringAccountId`, list each account in
   `targetAccounts` with its `ownerEmails`, and replace the `externalId`
   placeholder with a random value such as a UUID (or `""` for none). See
   [Configuration](#configuration-cdkjson--context).
3. **Install, test and deploy:**

   ```bash
   npm install
   npm test
   npx cdk bootstrap aws://<MONITORING_ACCOUNT_ID>/<REGION>
   npx cdk deploy '*'
   ```

4. **Finish setup.** Each owner confirms the SNS subscription email they
   receive. Then start the first scan and open the dashboard (see
   [After deploying](#after-deploying)).

[Prerequisites](#prerequisites) and [Build, test, deploy](#build-test-deploy)
have the full steps, including the Python tests.

## The problem it solves

Organizations running database instances across dozens or hundreds of AWS accounts have no
single, reliable view of which RDS and Aurora database instances are falling behind on
versions — and that blind spot has real cost and risk:

- **Unplanned RDS Extended Support charges.** Each major engine version has a
  published end of standard support date. After that date, database instances
  still on that version are automatically enrolled in
  [Amazon RDS Extended Support](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/extended-support.html),
  a paid offering that continues to provide critical security and bug fixes
  while you plan your upgrade. Without central tracking, teams often learn about
  the enrollment from their bill.
- **Automatic upgrades when Extended Support ends.** If a database instance is
  still on that version when Extended Support ends, Amazon RDS upgrades it
  automatically to a supported version. An upgrade the team hasn't planned and
  tested can affect the application. EOL database instances also carry security
  and compliance exposure.
- **No estate-wide visibility.** Version and support-window data lives
  per-instance, per-account, per-region, behind different APIs, and every engine
  family expresses versions differently. Tracking this manually across an org is
  impractical and error-prone.
- **Ownership gaps.** Even when a problem is spotted centrally, getting the right
  account owner to act is a manual chase.

This system turns that reactive work into proactive, automated,
estate-wide governance: a central team sees every out-of-date, extended-support,
and EOL database instance across all accounts, with the exact upgrade targets and
support-end dates, and owners are alerted automatically — so upgrades get planned
before they become emergencies or unexpected costs.

## What gets counted: database instances

Everything in this system — the dashboard, the metrics, the alarm thresholds, and
this document — counts **database instances** (RDS DB instances):

- **Standalone instances** (RDS for PostgreSQL, MySQL, MariaDB, SQL Server, Oracle,
  Db2) are one database instance each.
- **Members of a DB cluster** — Aurora provisioned, Aurora Serverless v2, or a
  Multi-AZ DB cluster — are each counted as their **own** database instance. A cluster with a
  writer and two readers is three database instances, each with its own row on the dashboard
  and its own contribution to every count, graph, and alarm.
- **A cluster with no member instances** (for example, an Aurora Serverless v2
  cluster with no instances provisioned) is shown as a single cluster-level row so it
  stays visible.

Amazon DocumentDB and Amazon Neptune resources aren't counted. The RDS describe
APIs also return them, but those services use their own version numbering and
end-of-life dates, so the scanner skips them.

**Why per instance.** Counting every instance reflects **blast radius**: if a
version reaches end of life or is upgraded automatically, every running node on it is
affected, not one abstract "cluster." It also lines up with cost, since Aurora
compute and RDS Extended Support are billed per instance. And because each member is
evaluated on its own reported engine version and settings, a member that differs
from the rest of its cluster is never hidden behind a single rollup.

A count of "42 database instances outdated" means 42 instances, so a cluster with
a writer and two readers contributes 3.

CloudWatch metric names follow the same terminology. Only metrics the
dashboard or alarms read are published:

- **Per account** (3 per account, dimensions `AccountId` + `AccountGroup`):
  `EOLDatabaseInstanceCount`, `OutdatedMinorVersionCount` and
  `OutdatedMajorVersionCount`. These drive the alarms and the per-account bar
  graphs.
- **Estate-wide totals** (no `AccountId`): the same three counts plus
  `ExtendedSupportDatabaseInstanceCount` and `StatusUpToDate`, and
  `ExtendedSupportDatabaseInstanceCount` per `Engine`. These drive the
  estate-wide graphs. `AccountsScanFailed` counts accounts whose scan failed
  (see [Failed scans](#failed-scans)).

The pipeline also publishes `ScanCycleCompleted`, `NotificationsFailed`,
`LeftoverStacks`, `SubscriptionLookupFailed`, `CleanupBlocked` and
`CleanupFailed` for its own alarms. So the custom-metric count is 3 per
account plus about 16 (with the four default `extendedSupportEngines`): about
3,016 at 1,000 accounts.

## Version classification

Each database instance is classified using RDS's own authoritative data
(`DescribeDBEngineVersions` for versions/upgrade paths and
`DescribeDBMajorEngineVersions` for support-window dates):

- **Outdated minor** — behind the latest available minor build in its major track
  (threshold-configurable via `minorVersionThreshold`; currently set to flag any
  database instance not on the latest minor).
- **Outdated major** — a newer major upgrade target is available.
- **On extended support** — standard support has ended but RDS Extended Support
  has not (`standard_support_end < today <= extended_support_end`). The database instance
  is still supported; this is an early-warning state, not end-of-life. Only
  open-source engines (MySQL / PostgreSQL and their Aurora variants) are eligible
  for RDS Extended Support. This flag shows which database instances are
  incurring Extended Support charges. The exception: databases with RDS
  Extended Support turned off
  (`open-source-rds-extended-support-disabled`) aren't billed for Extended
  Support. After standard support ends, they show as on Extended Support until
  RDS upgrades them automatically.
- **EOL** — support has fully ended, or the version's lifecycle status is EOL.
  "Fully ended" means **extended**-support end for engines eligible for RDS
  Extended Support, and **standard**-support end for MariaDB, which has no
  extended-support window. EOL and "on extended support" are therefore
  **mutually exclusive**: a database instance on extended support is not EOL.

**SQL Server, Oracle and Db2 are never flagged EOL.** The support dates come
from `DescribeDBMajorEngineVersions`, which
[returns them only](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_SupportedEngineLifecycle.html)
for MySQL, PostgreSQL, MariaDB, Aurora MySQL and Aurora PostgreSQL. For the
commercial engines the EOL flag stays `false` and the support-date columns stay
blank, because AWS doesn't publish the dates through the API, not because the
version is still supported. Their databases are still flagged as outdated minor
or outdated major. For their end-of-support dates, watch
[AWS Health planned lifecycle events](https://docs.aws.amazon.com/health/latest/ug/aws-health-planned-lifecycle-events.html).

Support-window dates (`StandardSupportEndDate`, `ExtendedSupportEndDate`) and an
`OnExtendedSupport` flag are stored per database instance in the compliance table and are
surfaced on the dashboard, along with two upgrade targets: the latest minor
version available in the database instance's major version (from the
`DescribeDBEngineVersions` version list), and the latest major upgrade target
(from RDS's authoritative `ValidUpgradeTarget` data). The version list
includes versions RDS no longer offers for new databases, so a database still
running one of them gets its real upgrade targets. Aurora PostgreSQL Limitless
Database versions (such as `16.6-limitless`) are only compared with other
Limitless versions, because a Limitless cluster can't move to a standard
version.

**Versions are compared against one region per account.** Each account's scan
compares every database instance against the version list from the first region
it scans. While RDS is still rolling out a new version, a database instance in
another region can be flagged with an upgrade target that isn't available in its
region yet, or show `Err` in the upgrade columns. Check the targets RDS lists for
your region before upgrading:

```bash
aws rds describe-db-engine-versions --engine <engine> --engine-version <version> \
  --include-all --region <region> --query "DBEngineVersions[].ValidUpgradeTarget[].EngineVersion"
```

## Architecture

![How the components connect: an EventBridge schedule starts a Step Functions workflow in the central monitoring account, which scans each target account through a read-only role, stores results in DynamoDB, emails owners through SNS, and publishes CloudWatch metrics; the CloudWatch dashboard's custom widget reads the tables.](docs/architecture.jpg)

The solution is one AWS CDK app with four core stacks. It also adds one alarm
stack for every 150 target accounts.

- **DataStack** — three DynamoDB tables and the shared `versionlib` Lambda layer: `RDSVersionCompliance` (one row per DB instance), `…History` (each scan's per-account summaries and the run lock) and `…Ack` (planned upgrades; see [Planned upgrades](#planned-upgrades)). The compliance and planned-upgrade tables have point-in-time recovery.
- **ComputeStack** — the orchestrator, Account Scanner, Metrics Publisher and account cleanup functions, the Step Functions Distributed Map workflow, the EventBridge schedule, and the pipeline-health alarms.
- **NotificationStack** — the alerts topics, the subscription reconciler, Notification Handler, the estate-wide `ScanFailed` alarm, and (when `operatorEmails` is set) the operator alerts topic. Each owner email is an SNS subscription filtered to that owner's accounts, and there's one alerts topic for every 180 owner emails. On each deploy, the subscription reconciler compares `ownerEmails` in `cdk.json` with SNS and changes only what differs. A new or expired address gets one confirmation email, and a removed address is unsubscribed. Changing an owner's accounts doesn't need a new confirmation. Other kinds of subscriptions on the topics are left alone. For the deploy safety checks and limits, see `subscriptionMaxRemovedPercent` in [Configuration](#configuration-cdkjson--context), [Scaling limits](#scaling-limits) and [Troubleshooting](#troubleshooting).
- **AlarmsStack (`<prefix>-Alarms-001`, `-002`, …)** — the per-account CloudWatch alarms, three per account and 150 accounts per stack, created automatically from `targetAccounts`. Alarm names include the stack's number, for example `<prefix>-A001-EOL-<account>`. Add new accounts at the end of `targetAccounts` (see [Removed accounts](#removed-accounts)).
- **DashboardStack** — the CloudWatch dashboard + custom DynamoDB-backed widget Lambda. The widget reads the compliance table, can write planned upgrades to the Ack table (`PutItem` / `DeleteItem` on that table only). It doesn't call SNS; Email Subscribed is read from the compliance table.

**How a scan cycle runs.** The step numbers match the numbers in the
architecture diagram above.

- **Step 1.** An EventBridge schedule (`scheduleExpression`, default
  `rate(1 day)`) starts the Step Functions state machine.
- **Step 2.** The state machine runs steps 3 to 10 in order, retries transient
  failures, and records an account's scan failure instead of stopping the
  cycle.
- **Step 3.** The orchestrator Lambda takes a **run lock** in the history
  table. If another scan is still running, this run ends cleanly and logs why.
  It then reads the target accounts from `cdk.json` and checks the alerts
  topics once for which accounts have a confirmed email subscription.
- **Step 4.** A **Distributed Map** runs one child workflow per account, in
  parallel. Up to `mapMaxConcurrency` accounts (default 50) are scanned at the
  same time, and one account's failure doesn't stop the others.
- **Step 5.** In each child, the state machine invokes the Account Scanner for
  that account.
- **Step 6.** The scanner assumes the read-only cross-account role in the
  target account.
- **Step 7.** The scanner calls the RDS Describe APIs in each Region and writes
  the account's records to the compliance table, including `EmailSubscribed`.
  It deletes rows for database instances that no longer exist, matched by
  resource ARN, and keeps the rows in any Region whose scan failed. It then
  writes the account's summary for the cycle to the history table. If the
  scanner still fails after its retries, the child writes a failure record
  instead, so the account is reported as failed and never shown as clean.
- **Step 8A.** Still in that child, the Notification Handler checks the
  account against the alert thresholds. If any threshold is reached, it
  publishes one alert to the alerts topics (see [Notifications](#notifications)).
- **Step 8B.** SNS emails the alert to that account's owners. Each owner's
  subscription filters on account ID, so owners get alerts only for their own
  accounts.
- **Step 9.** After every account is done, the Metrics Publisher reads each
  account's summary back from the history table and writes the CloudWatch
  metrics. It uses the account list this run started with, so a deploy during
  a scan can't change it.
- **Step 10.** Removed-account cleanup runs (see
  [Removed accounts](#removed-accounts)). The run lock is then released,
  whether the run succeeded or failed. A run you stop by hand doesn't release
  it (see [Troubleshooting](#troubleshooting)).
- **Step 11.** Separately from the schedule, each time someone opens the
  dashboard, the detail table's custom widget invokes the widget Lambda with
  the viewer's own IAM credentials. The Lambda reads the compliance table and
  returns the table as HTML.

**Accounts come from `cdk.json` only:** `targetAccounts` in `cdk.json` is the
single source of truth for which accounts are monitored. At deploy time CDK
uses that one list to build everything account-specific:

- the scan list, as `accounts.json` in a Lambda layer that the orchestrator
  reads at the start of each scan (account IDs, any `regions`, and each
  account's [dashboard group](#account-groups); no emails);
- the scanner role's `sts:AssumeRole` grants, as an exact allowlist split
  across customer managed policies (no wildcard);
- the per-account alarms, owner email subscriptions and dashboard bars.

**In each target account**, you deploy a read-only cross-account role that the
scanner assumes. It's a separate CloudFormation template (or StackSet), not part
of this CDK app, and can optionally require an ExternalId.

### Removed accounts

When you remove an account from `targetAccounts`, the last step of the next
scan deletes its rows from the compliance table and its planned upgrades. Its
history rows are kept until they expire after 365 days, so trend data isn't
lost. If you add the account back later, its teams re-enter any planned
upgrades. As a safety check, the step deletes nothing if the deployed account
list is missing or empty, or if one run would remove more than 5 accounts and
more than `cleanupMaxRemovedPercent` of the accounts in DynamoDB (see
[Configuration](#configuration-cdkjson--context)). It can only delete rows in
those two tables.

To add or remove an account, edit `targetAccounts` in `cdk.json` and run
`npx cdk deploy '*'`. The change takes effect from the next scan. Deploy the
cross-account role in a new account first (see [Prerequisites](#prerequisites)).
Add new accounts at the end of the list. Inserting or removing one mid-list
moves the last account of each later alarm stack and dashboard group into the
next one: that account's 3 alarms are recreated under new names (their history
restarts), and its dashboard bars show only data from after the next scan.
Owner subscriptions aren't affected.

## Dashboard

![Top of the dashboard: the Account group dropdown, six green Scanner health alarms, the Database Instances by Status line graph, the Extended Support by Engine line graph, and the EOL Database Instances bar chart by account.](docs/dashboard-1.png)

![Lower part of the dashboard: the Outdated Minor Version and Outdated Major Version bar charts by account, then the Database Instance Detail table with its filter bar and one row per DB instance.](docs/dashboard-2.png)

The CloudWatch dashboard (`…-RDS-Version-Compliance-Dashboard`) shows:

- **Scanner health** — six alarms that watch the monitor itself: `ScanFailed`
  (an account's latest scan failed, see [Failed scans](#failed-scans)),
  `PipelineFailed`, `ScanOverdue`, `NotificationsFailed`, `SetupCheck` and
  `CleanupIssue`. See
  [Pipeline alarms](#pipeline-alarms) for what each means and how to fix it.
- **Database Instances by Status (estate-wide)** — a time-series line graph summed across
  all accounts, with overlapping per-category lines: EOL, Major version outdated,
  Minor version outdated, Up to date, and On extended support. A database instance appears
  on every line for a category it is in (so a database instance outdated on both minor and
  major shows on both lines), matching the per-account bars; the lines therefore
  do not sum to the fleet total.
- **Database Instances on Extended Support by Engine (estate-wide)** — one line per
  eligible engine (`extendedSupportEngines`).
- **EOL / Outdated Minor / Outdated Major (by account)** — three per-account bar
  graphs, stacked full width, with one bar per account in the selected
  [account group](#account-groups). Pick the group from **Account group** at
  the top of the dashboard; all three graphs switch together.
- **Database Instance Detail** — a custom widget rendering the per-instance compliance
  table from DynamoDB, including the parent `Cluster`, `Extended Support Ends`,
  `Instance Auto Minor Upgrade` / `Cluster Auto Minor Upgrade`, `Planned
  Upgrade` and `Email Subscribed` columns, with a **Plan** button on each row that
  needs an upgrade (see [Planned upgrades](#planned-upgrades)). **Email
  Subscribed** shows whether at least one owner of the account has confirmed
  their alert email subscription, as of the last scan (see
  [Troubleshooting](#troubleshooting) if it's `false`). A filter bar above the
  table starts with **Sort** (highlighted in blue): account/cluster,
  extended support end date (soonest first), or engine/version. It then narrows
  the table by:
  - **Account**, **Engine**, **Region**, **Cluster**
  - **Status**: EOL / On extended support / Outdated major / Outdated minor /
    Up to date minor version / Up to date major version / Completely up to date.
    "Up to date minor" means on the latest minor of its major (the major may
    still be outdated); "Up to date major" means no newer major is available
    (the minor may still be outdated); "Completely up to date" means neither,
    and not EOL. Three more options cover [planned upgrades](#planned-upgrades):
    Upgrade planned / Planned upgrade overdue / Needs upgrade, no plan.
  - **Auto-upgrade**: Instance on / Instance off / Cluster on / Cluster off /
    Instance and cluster on / Mismatch (instance ≠ cluster). Rows where a
    setting doesn't apply, such as the cluster setting on a standalone
    instance, don't match an on/off option for that setting.

  Filters combine. Choose **Apply** to refresh the table or **Clear** to reset.
  The **Rows** dropdown (next to Sort) chooses between paging (25, 50 or 100 per
  page) and **All**, which turns paging off and lists every matching row in a
  scrolling widget. All is capped at 5,000 rows.

**Auto minor version upgrade at both levels.** `AutoMinorVersionUpgrade` is
configured separately on the DB cluster (`ModifyDBCluster`) and on each DB instance
(`ModifyDBInstance`), for both provisioned and Aurora Serverless v2 clusters. Aurora
only applies automatic minor upgrades to a cluster when the setting is turned on for
every instance in it (see
[Performing a minor version upgrade](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_UpgradeDBInstance.PostgreSQL.MinorUpgrade.html#USER_UpgradeDBInstance.PostgreSQL.Minor)).
The detail table therefore shows **Instance Auto Minor Upgrade** (that instance's own
`AutoMinorVersionUpgrade`) next to **Cluster Auto Minor Upgrade** (its parent
cluster's setting), plus the parent **Cluster** ID. When the two disagree, that
instance is misconfigured relative to its cluster. Instance is blank on a
cluster-only row; Cluster is blank for a standalone instance.

Line-graph note: the estate graphs read estate-wide totals that the Metrics
Publisher sums across every account each scan (published without an
`AccountId`). They're wrapped in `FILL(…, REPEAT)` so lines stay connected
across empty buckets (e.g. between once-per-day scans, or a skipped scan). A
line still needs ≥2 datapoints in the visible time range to render — a
freshly-deployed metric shows a single point until the next cycle.

### Account groups

The per-account bar graphs show one account group at a time, so the dashboard
works the same with 10 accounts or 2,000.

- **How groups are formed:** `targetAccounts` is split into consecutive runs of
  `accountsPerGroup` (default 100) in the order listed in `cdk.json`. With
  250 accounts and the default, accounts 1–100 are Group 1, 101–200 Group 2,
  and 201–250 Group 3. The split is done once, at synth, by
  `assignAccountGroups` in `src/utils/account-groups.ts`.
- **Where the group is used:** the group is written into `accounts.json`, and
  the Metrics Publisher adds it as an `AccountGroup` dimension on each
  account's `EOLDatabaseInstanceCount`, `OutdatedMinorVersionCount` and
  `OutdatedMajorVersionCount`. The per-account alarms use the same dimensions.
  Each bar graph is a single `SEARCH` for the selected group.
- **Add new accounts at the end of `targetAccounts`.** Inserting or removing one
  in the middle moves the last account of each later group into the next group.
  That account's bars then show only data from after the next scan, and its
  alarms switch to the new group's metric. Changing `accountsPerGroup` regroups everything the same
  way.
- **Group size:** set `accountsPerGroup` from 1 to 500. Larger groups mean fewer
  groups to click through but thinner bars on the graphs; around 100 stays
  readable.
- **Shared dashboards:** people a dashboard is
  [shared](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-dashboard-sharing.html)
  with can't change dashboard variables, including this dropdown, so they only
  see Group 1. To let someone switch groups, give them IAM access to the
  dashboard in the monitoring account instead of sharing it. The estate-wide
  graphs still cover every account. The detail table shows only for viewers
  with `lambda:InvokeFunction` on the widget function (see
  [Security](#security)).

## Configuration (`cdk.json` → `context`)

| Key | Purpose |
|---|---|
| `monitoringAccountId` | **Required.** The hub account where everything deploys. |
| `appName` / `envName` | Optional. Prefix for every resource name, as `<appName>-<envName>-…` (defaults `rds-version-monitor` / `dev`). Letters, digits and hyphens only (`appName` must start with a letter), and `<appName>-<envName>` at most 39 characters. Give each copy you deploy in the same account and Region its own `envName`. Changing a value doesn't rename an existing deployment; the next deploy creates a second one. To rename, delete the old deployment first (see [Clean up](#clean-up)), then change the values, deploy, and redeploy each target account's cross-account role with the new `ScannerRoleName` (see [Prerequisites](#prerequisites)). |
| `region` | Deploy region (default `us-east-1`); must be a Region name such as `eu-west-1`. |
| `scheduleExpression` | EventBridge schedule (`rate()`/`cron()`; default `rate(1 day)`). |
| `crossAccountRoleName` | Read-only role name deployed in each target account (default `RDSVersionMonitoringRole`). Must be a plain IAM role name: letters, digits and `+=,.@_-`, up to 64 characters, no wildcards. |
| `externalId` | Recommended. STS ExternalId for cross-account assume-role hardening: 2 to 1,224 characters of letters, digits and `+=,.@:/-`. To turn it off, change both places: (1) in `cdk.json`, set `"blank"` or `""`, or remove the key, and (2) redeploy the cross-account template in every target account with an empty `ExternalId` (`ExternalId=`); leaving the parameter out keeps an existing stack's old value. Don't pass `blank` to the template; it makes the role require the literal value "blank". See [Cross-account ExternalId](#cross-account-externalid-optional). |
| `targetAccounts` | **Required.** The accounts to monitor; **redeploy after any change** (see [Removed accounts](#removed-accounts)). Each entry has `accountId` (the 12-digit account to scan), `ownerEmails` (a list of addresses that get that account's alerts; each confirms one SNS subscription email first) and, optionally, `regions` (a list of Regions to scan). Without `regions`, the scanner looks up the account's enabled Regions from the monitoring `region`; set `regions` for an account whose SCPs block that lookup. Example: `{ "accountId": "222222222222", "regions": ["us-east-1", "us-west-2"], "ownerEmails": ["team@example.com"] }` |
| `Communication_Channel` | **Required.** Notification channel. Only `email` is supported (delivered via native SNS email subscriptions). |
| `thresholds` | Per-alarm count thresholds: `{ eolCount, outdatedMinorCount, outdatedMajorCount }`. Whole numbers, `1` or more (default `1`). An alarm fires for an account when the matching count is `>=` its threshold (`1` = alarm on the first offending database instance). Counts are per DB instance, so an Aurora cluster with a writer and two readers on an EOL version adds `3` to `eolCount`. |
| `minorVersionThreshold` | Number of newer builds (within the same major track) allowed before a database instance is flagged "outdated minor". `0` (the default) = any database instance not on the latest minor is flagged (so the dashboard bars show every impacted database instance); a higher value only flags database instances that many builds behind. Counted by engine-aware ordering, so Aurora MySQL's aurora track (e.g. `3.04` vs `3.13`) is compared correctly. Removing this key from `cdk.json` falls back to the default of `0` (see [minorVersionThreshold default](#minorversionthreshold-default)). Read the NOTE in [minorVersionThreshold default](#minorversionthreshold-default) before raising it above `0`. |
| `mapMaxConcurrency` | How many accounts are scanned in parallel (1–1000, default 50). The Step Functions Distributed Map runs one child workflow per target account, and this caps how many run at once. Each uses one Lambda concurrency slot, shared with everything else in the monitoring account. |
| `cleanupMaxRemovedPercent` | Optional (0–100, default 20). At the end of each scan, the rows and planned upgrades of accounts no longer in `targetAccounts` are deleted (see [Removed accounts](#removed-accounts)). As a guard against a mistaken edit to `cdk.json`, a run is blocked only when both are true: it would remove more than 5 accounts, **and** those accounts are more than this percentage of the accounts in DynamoDB. A blocked run deletes nothing and raises the `CleanupIssue` alarm. Removing 5 or fewer accounts is never blocked. For example, with 100 accounts and the default 20%, removing up to 20 accounts goes ahead and removing 21 or more is blocked. |
| `subscriptionMaxRemovedPercent` | Optional (0–100, default 20). A deploy that would unsubscribe more than 5 owner emails **and** more than this share of the confirmed subscriptions changes nothing and fails (see [Troubleshooting](#troubleshooting)). Raise it for one deploy to remove many owners on purpose, then set it back. A deploy that would delete an alerts topic (the number of distinct owner emails dropped below a multiple of 180) also fails unless this is 100. |
| `scanToleratedFailurePercent` | Optional (0–100, default 10). Share of per-account child workflows that may fail without failing the whole run. A child only fails when even its failure record couldn't be written; ordinary scan failures are caught and reported per account. |
| `accountsPerGroup` | How many accounts each dashboard account group holds (1–500, default 100). The per-account bar graphs show one group at a time, chosen from the dashboard's **Account group** dropdown. Groups follow `targetAccounts` order, so add new accounts at the end. See [Account groups](#account-groups). |
| `managedPoliciesPerRoleQuota` | Optional. Your account's IAM "Managed policies per role" quota (default `20`; up to `25` with a quota increase). The scanner role's `sts:AssumeRole` grants are split across managed policies of up to 6,144 characters each, so this sets how many target accounts it can hold (roughly 95–100 accounts per policy, one slot kept free as headroom). Synth fails with a clear error if `targetAccounts` needs more. See [Scaling limits](#scaling-limits). |
| `operatorEmails` | Optional. Addresses for the people who run the solution (not account owners). When set, the [pipeline alarms](#pipeline-alarms) email them through a separate operator topic encrypted with its own KMS key. Each address confirms one SNS subscription email. Leave unset to show the alarms on the dashboard only; `cdk synth` then warns that the pipeline alarms notify no one. |
| `staleScanAlarmHours` | Optional. Hours without a completed scan before `ScanOverdue` fires (1–168). Defaults to the `rate()` interval plus 2 hours (26 for `rate(1 day)`). For a `cron()` schedule, set it to your longest gap between scans plus a couple of hours; if you don't, it assumes a daily scan (26 hours). |
| `extendedSupportEngines` | Optional. Engines plotted on the per-engine "Extended Support by Engine" graph and for which a per-engine metric is always emitted (flat `0` when none are on extended support, so the graph never shows "No data"). Defaults to the eligible open-source engines: `aurora-postgresql`, `aurora-mysql`, `postgres`, `mysql`. |

### `minorVersionThreshold` default

**NOTE: setting `minorVersionThreshold` above `0` hides outdated minor versions until they pass the threshold.**

A database instance is only counted as "outdated minor" once it is **more than** `minorVersionThreshold` newer minor builds behind. Until then it is treated as up to date on minor everywhere that flag is used:

- The `OutdatedMinorVersionCount` metric, the "Minor version outdated" and "Up to date" graph lines, and the per-account bars.
- The outdated-minor alarm and the notification emails.
- The widget's Status filter ("Outdated minor", "Up to date minor version", "Completely up to date") and the Plan button.

For example, with `minorVersionThreshold: 2`, an instance 1 or 2 builds behind is **not** reported as outdated, and counts as "Up to date" if it has no other issue. It is flagged once it's 3 or more builds behind. The detail table's **Latest Minor Upgrade** column still shows the newer build, so that row can show an available upgrade while counting as up to date. Keep the value at `0` to report every instance that isn't on the latest minor.

The default for `minorVersionThreshold` is **`0`** ("flag any database instance not on the
latest minor"). If you remove the key from `cdk.json`, this default is what
takes effect. The default is defined in **three** places, which are kept in sync
so that an unset value behaves identically regardless of which layer resolves it
— if you ever change the default, change all three:

1. **CDK config** — `src/utils/config.ts`, in `getConfig()`:
   `parseIntSetting(ctx('minorVersionThreshold'), 'minorVersionThreshold', 0, 0, …)`.
   This resolves the value from `cdk.json` context, applies the default when the
   key is absent or `blank`, and fails synth unless it's a whole number of `0` or
   more.
2. **Scanner Lambda env-var default** — `src/lambdas/account_scanner/index.py`:
   `MINOR_THRESHOLD = int(os.environ.get("MINOR_VERSION_THRESHOLD", "0"))`. The
   fallback used if the env var (set from the CDK config above) is missing.
3. **Library default** — `layers/versionlib/python/versionlib/lifecycle.py`,
   the `is_outdated_minor(..., threshold: int = 0)` parameter default. Used only
   when the function is called without an explicit threshold (e.g. in tests /
   standalone reuse); the scanner always passes the value from #2.

In normal operation the value flows #1 → env var → #2 → passed explicitly into
the `is_outdated_minor` call, so #3's default is not used at runtime — it exists
so the pure library is usable on its own.

### Cross-account ExternalId (optional)

The `externalId` is a shared value that hardens cross-account role assumption
against the
["confused deputy" problem](https://docs.aws.amazon.com/IAM/latest/UserGuide/confused-deputy.html).
It isn't a secret, but it should be hard to guess. When set, the scanner passes it on every
`sts:AssumeRole` call, and the target account's `RDSVersionMonitoringRole` trust
policy requires a matching `sts:ExternalId`.

It flows through three places and **all must match**:
1. `cdk.json` → `externalId` (this app).
2. The scanner's runtime `AssumeRole` call (automatic when set).
3. The `ExternalId` parameter of `cross-account/cross-account-role.yaml` (set by each account owner).

**We recommend setting one.** Use a random value, such as a UUID from
`uuidgen`, and give the same value to each account owner to enter when they
deploy the cross-account template. It matters most when target accounts belong
to other teams or business units, or sit outside your trust boundary. If every
target account is inside your own trust boundary and you'd rather not keep a
value in sync, you can turn it off, as described below. The shipped `cdk.json`
has a placeholder.

**Turning it off takes both of these changes, and each works differently.**
Until both are done, scans of an account can fail with `AccessDenied`.

- **`cdk.json`:** set `"externalId": "blank"`, set it to `""`, or remove the key.
  All three mean "no ExternalId", and the scanner omits it from `AssumeRole`.
- **Cross-account template:** set the `ExternalId` parameter to an empty value:
  pass `ExternalId=` with nothing after the `=` (in the console, clear the
  field). Leaving the override out isn't enough on an existing stack:
  `aws cloudformation deploy` keeps the current value of any parameter you
  leave out, so the role would still require the old ExternalId. Don't pass
  the word `blank` here. The template only skips the trust condition for an
  empty value, so `ExternalId=blank` would make the role require the
  ExternalId `"blank"`, and scans of that account would fail with
  `AccessDenied`.

## Prerequisites

1. **Tools.** Install Node.js 22 or later, Python 3.14 and the AWS CLI, and configure
   CLI credentials for the monitoring account.

2. **Deploy the read-only cross-account role in each database account.** The
   scanner assumes this role to enumerate RDS/Aurora versions. It is a standalone
   CloudFormation template
   ([`iac/roots/rds-version-monitor/cross-account/cross-account-role.yaml`](iac/roots/rds-version-monitor/cross-account/cross-account-role.yaml)),
   deployed **once per database account**, using that account's credentials:

   From `iac/roots/rds-version-monitor/`:

   ```bash
   aws cloudformation deploy \
     --template-file cross-account/cross-account-role.yaml \
     --stack-name rds-version-monitoring-role \
     --capabilities CAPABILITY_NAMED_IAM \
     --parameter-overrides \
         MonitoringAccountId=<MONITORING_ACCOUNT_ID> \
         RoleName=RDSVersionMonitoringRole \
         ScannerRoleName=<APP_NAME>-<ENV_NAME>-scanner \
         ExternalId=<EXTERNAL_ID_OR_EMPTY> \
     --region us-east-1 --no-cli-pager
   ```

   - `MonitoringAccountId` — the 12-digit account where this app is deployed
     (must match `monitoringAccountId` in `cdk.json`).
   - `RoleName` — must match `crossAccountRoleName` in `cdk.json` (default
     `RDSVersionMonitoringRole`).
   - `ScannerRoleName` — required: the monitoring account's scanner role,
     `<appName>-<envName>-scanner` from `cdk.json` (with the `cdk.json`
     defaults, `rds-version-monitor-dev-scanner`). The role trusts only this
     role in the monitoring account, so other users and roles there can't
     assume it even with a broad `sts:AssumeRole` permission. The template has
     no default for it, so an account owner who accepts the defaults can't
     trust the wrong deployment by mistake.
   - `ExternalId` — recommended; it must match `externalId` in `cdk.json`
     (see [Cross-account ExternalId](#cross-account-externalid-optional)). If
     you turned it off, pass `ExternalId=` with nothing after the `=`.
     Leaving the override out also works for a new stack, but an existing
     stack keeps its current value.

   The role grants read-only RDS describe permissions (including
   `rds:DescribeDBMajorEngineVersions` for support-window dates) and
   `ec2:DescribeRegions`. For 1-click Console and org-wide StackSet deployment
   options, see
   [`cross-account/README.md`](iac/roots/rds-version-monitor/cross-account/README.md).

3. **Configure `cdk.json`.** Set at least `monitoringAccountId`, `targetAccounts`
   and `Communication_Channel` (see [Configuration](#configuration-cdkjson--context)).
   Also replace the `externalId` placeholder with a random value such as a
   UUID (recommended), or with `""` to turn it off (see
   [Cross-account ExternalId](#cross-account-externalid-optional)).
   `npm run synth`, `cdk bootstrap` and `cdk deploy` fail until you do.

## Build, test, deploy

Run these from `iac/roots/rds-version-monitor/`. First, install the packages,
compile the TypeScript, run the Jest infra tests and synthesize the app:

```bash
npm install
npm run build
npm test
npm run synth
```

Then run the Python Lambda and `versionlib` tests. `run-python-tests.sh` runs
each suite in its own process (see [Testing approach](#testing-approach)).
Create the virtual environment with `python3.14`, not `python3`: on many
systems `python3` is an older version, and `pip install` then fails with
`No matching distribution found for pytest==9.0.3`.

```bash
python3.14 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
./run-python-tests.sh
```

Then bootstrap and deploy all stacks. CDK deploys them in dependency order.
Keep the quotes around `'*'` so the shell doesn't expand it:

```bash
npx cdk bootstrap aws://<MONITORING_ACCOUNT_ID>/<REGION>
npx cdk deploy '*'
```

`npx cdk bootstrap` is needed once per monitoring account and Region
(`<REGION>` is `region` in `cdk.json`); skip it if they're already
bootstrapped. Bootstrap and deploy both synthesize the app from `cdk.json`, so
run them after `npm install` and after the `cdk.json` settings in
Prerequisites step 3.

To preview changes without deploying, run `npx cdk diff`. It always shows one
change in the Notification stack, `Custom::OwnerEmailSubscriptions`, because
every deploy re-checks the owner email subscriptions.

## After deploying

1. **Confirm the SNS subscriptions.** Every address in `ownerEmails` receives an
   "AWS Notification - Subscription Confirmation" email. Each owner must click
   the link once; until then, alerts to that address are not delivered. The
   detail table's **Email Subscribed** column shows `true` once an account has at
   least one confirmed owner, as of the most recent scan (run one by hand to see a
   new confirmation right away). SNS deletes email subscriptions that aren't
   confirmed within about 48 hours (see
   [Deleting an Amazon SNS topic and subscription](https://docs.aws.amazon.com/sns/latest/dg/sns-delete-subscription-topic.html)),
   so confirm promptly; see Troubleshooting if the link expired.
2. **Run the first scan.** The schedule runs daily, so the dashboard stays empty
   until the first run. Start one by hand:

   ```bash
   SM=$(aws stepfunctions list-state-machines \
     --query "stateMachines[?name=='<APP_NAME>-<ENV_NAME>-monitoring'].stateMachineArn | [0]" \
     --output text --region <REGION>)
   aws stepfunctions start-execution --state-machine-arn "$SM" --region <REGION>
   ```

   The state machine is named `<appName>-<envName>-monitoring`. A scan usually
   finishes within a few minutes; check the execution in the Step Functions
   console.
3. **Open the dashboard.** In the CloudWatch console, open **Dashboards** →
   `<appName>-<envName>-RDS-Version-Compliance-Dashboard` (by default
   `rds-version-monitor-dev-RDS-Version-Compliance-Dashboard`). The line graphs
   need at least two scans before a line appears.

## Notifications

Each account's owners are emailed right after that account's scan, from its own
child workflow, so emails go out during the scan rather than at the end. An
email is sent when any of the account's counts reaches its `thresholds` value,
the same test its per-account CloudWatch alarms apply, so emails and alarms
agree. Each account is emailed at most once per scan: a send marker on its
history row stops a retried or redriven run from emailing twice. The email lists every database instance in
that account that is EOL, outdated on a minor version, or outdated on a major
version, with the recommended upgrade (the minor target first, as the
lowest-risk step) and any available major upgrade called out separately. Each
database instance appears once, under its most severe category (EOL, then outdated
minor, then outdated major). SNS rejects messages over 256 KiB, so an email
that would be larger lists as many database instances as fit and ends with "... and N more
database instance(s) not listed"; the counts at the top still cover all of them,
and the dashboard's detail table lists every one.

If a database instance has a [planned upgrade](#planned-upgrades), it's left out of the
email until the planned date, or until it reaches the plan's target version. If
the date passes and it still needs an upgrade, it's included again with
"(planned upgrade for YYYY-MM-DD is overdue)".

### Failed scans

A scan fails for an account when the scanner can't assume its cross-account
role (for example `AccessDenied`, a missing role, or a `ScannerRoleName` or
ExternalId mismatch), or when every region it tries fails. A failed account is
reported, not shown as clean:

- **No zero counts.** Its per-account metrics aren't published for that cycle,
  and its alarms treat the missing data as "ignore", so they keep their last
  state instead of clearing.
- **Email.** The failed account's owners (the `ownerEmails` listed for that
  account in `targetAccounts`) get an email with the subject
  `RDS Version Monitor - scan failed - <account>`, with the error and common
  causes, instead of a findings email built from stale data. Operators (`operatorEmails`) are told through the
  `ScanFailed` alarm below.
- **Alarm.** One estate-wide alarm, `<appName>-<envName>-ScanFailed`, goes to
  `ALARM` while any account's latest scan failed (metric `AccountsScanFailed`).
- **Dashboard.** A **Scanner health** alarm widget near the top of the
  dashboard shows the `ScanFailed` alarm (red while any account's latest scan
  failed). The status graph shows "Accounts with failed scans" on its
  right axis (failed accounts are left out of the other lines), and the detail
  table shows a banner listing them. Their rows are from their last successful
  scan.
- **History.** The history table records `ScanFailed` and `ScanError` for the
  account that cycle.

Some regions failing while others succeed (for example, an SCP denies RDS
reads in one region) isn't a failed scan: the account's other regions are
reported, and rows in the failed regions are kept from their last successful
scan. Those regions' databases aren't in that cycle's counts, alarms or email,
so the detail table shows a second banner, "Latest scan was partial", listing
each such account, its failed regions and the first error. It's dashboard-only:
no metric or alarm.

## Planned upgrades

A team that already knows when it will upgrade a database instance can record that date
on the dashboard, so the system stops emailing about it until then and flags it
if the date slips.

**Setting a plan.** In the Database Instance Detail table, each row that needs an upgrade
(EOL, outdated minor or outdated major) has a **Plan** button. It opens a form
above the filter bar with:
- **Planned upgrade date** (required).
- **Target version** (optional), chosen from that database instance's latest minor and
  major upgrade targets.
- **Ticket / change ID** (optional, up to 100 characters).

**Save plan** stores it, **Cancel** closes the form, and **Remove plan** (shown
when a plan exists) deletes it after a confirmation. Rows with a plan show
**Edit plan** instead, and the **Planned Upgrade** column shows the date and
target, plus "(overdue)" once the date has passed.

**One plan per cluster.** An Aurora or Multi-AZ cluster upgrades as a unit, so a
plan set on any member applies to every instance in that cluster. A standalone
instance has its own plan.

**Date rules.** The date can't be in the past or more than two years out, and it
can't be later than the database instance's support deadline:
- On RDS Extended Support: the Extended Support end date, after which Amazon
  RDS upgrades it automatically to a supported version.
- Not yet on Extended Support: the standard support end date, after which the
  database instance is enrolled in RDS Extended Support.

For a cluster, the earliest deadline among its instances applies. The form
shows the deadline, and a date past it is rejected with the reason.

Plan dates are UTC dates, the same calendar the emails use to decide whether a
plan is overdue.

**What a plan does.**
- **Before the date:** emails about that database instance are held. It still appears on
  the dashboard and still counts toward metrics and alarms.
- **Upgraded in time:** once a scan finds it no longer needs an upgrade, the plan
  stops showing and has no effect.
- **Target version reached:** if the plan has a target version, the plan is done
  once a scan finds the database instance on that version or later, even if it
  needs another upgrade by then (for example, a newer minor came out). The plan
  stops showing, and emails resume if it still needs an upgrade. A plan without
  a target version holds emails until its date.
- **Date passed, still outdated:** it's marked **overdue** on the dashboard and
  emails resume, labelled as overdue.
- **Database deleted or recreated:** a plan belongs to the database it was set
  on, identified by RDS's resource ID (`DbClusterResourceId` for a cluster,
  `DbiResourceId` for a standalone instance), not just its name. If the
  database is deleted, or deleted and created again with the same name, the
  plan holds no emails for it. These plans are listed under **Plans that no
  longer match a database**, below the table, each with a **Remove** button.

The **Status** filter has **Upgrade planned**, **Planned upgrade overdue** and
**Needs upgrade, no plan** options for finding database instances by plan state.

**Where plans are stored.** Each plan is a row in the `…-RDSVersionMonitoringAck`
table keyed by `AccountId` and `ResourceId`, where `ResourceId` is the cluster
ARN for cluster members or the instance ARN for a standalone instance. The row
holds `PlannedUpgradeDate`, `AckUntil` (the same date, which is what holds the
emails), `PlanResourceUid` (the database's RDS resource ID), and optionally
`TargetVersion` and `Ticket`, plus `SetAt`. Saving a plan replaces the whole
row. The scanner stores the same resource ID on each compliance row, so the
two can be compared. Plans for database instances that have since been upgraded stay in
the table but are ignored.

**Who can set plans.** Anyone who can open the dashboard and invoke the widget
Lambda can set or remove a plan for any database instance shown, and remove any
leftover plan. The widget only writes to the Ack table. It saves plans only for
database instances currently in the compliance table, and removes a leftover plan only
if that plan row exists, but it can't limit a team to its own accounts. Saves and removals are logged in the
widget's log group (`/aws/lambda/<appName>-<envName>-widget`, kept 90 days); the log doesn't
record who made the change.

**Requires form submission.** Save reads the entered values from the form
values CloudWatch sends with the button click. If those values don't arrive,
the widget shows "The plan form values didn't reach the widget" and saves
nothing.

## Scaling limits

This solution has been tested by synthesis and unit tests at up to **2,000
target accounts**, but not yet in a deployed 2,000-account environment. Above
about 1,900 accounts, you need an IAM quota increase (see the table below). If
a setting would push a stack or the scan past an AWS limit, `cdk synth` stops
before anything deploys and names the setting to change.

How each part scales:

| Part | How it grows | Ceiling |
|---|---|---|
| Per-account alarms | 3 per account, in `<prefix>-Alarms-NNN` stacks of 150 accounts (450 alarms), created automatically. 2,000 accounts = 14 stacks. | None in practice ([CloudFormation allows 300,000 stacks per account](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/cloudformation-limits.html)). |
| Alerts topics | One per 180 distinct owner emails, created automatically. 2,000 owners = 12 topics. Subscriptions are managed by the deploy-time reconciler, not as stack resources. | [10,000 filtered subscriptions per AWS account](https://docs.aws.amazon.com/general/latest/gr/sns.html) (SNS default). |
| Scan run | One Distributed Map child per account, `mapMaxConcurrency` (default 50) at a time. Summaries go through DynamoDB, not Step Functions state. | The account list in the run's state: about 3,850 accounts (synth fails above 200 KiB, under [Step Functions' 256 KiB limit](https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html)). The run timeout is 6 hours. |
| Scanner IAM permissions | One `sts:AssumeRole` grant per account, about 95–100 per managed policy. | [20 managed policies per role by default](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html) (about 1,900 accounts); 25 with a quota increase (about 2,400). |
| Detail table | Without an Account filter, each refresh reads the whole compliance table; with one, only that account's rows. | Not load-tested. Load time and DynamoDB read cost per refresh grow with the number of DB instances, and the widget function stops after 60 seconds. At very large sizes, filter by Account. |

Limits to plan for:

| Limit | Value | What to do |
|---|---|---|
| [IAM managed policies per role](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html) | 20 | Above about 1,900 accounts, request the increase in Service Quotas, then set `managedPoliciesPerRoleQuota: 25`. |
| [SNS filter policy values](https://docs.aws.amazon.com/sns/latest/dg/subscription-filter-policy-constraints.html) | 150 | One owner email can cover at most 150 accounts. Synth fails with the address named; give that owner more than one address (for example, a list per business unit). |
| [SNS pending subscriptions per account](https://docs.aws.amazon.com/general/latest/gr/sns.html) | 5,000 | Only matters if one deploy adds thousands of new owners. The reconciler checks before subscribing and fails the deploy with the reason; add owners in batches. |
| [CloudWatch `PutMetricAlarm` rate](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_limits.html) | 3 per second | The first deploy at 2,000 accounts creates 6,000 alarms, which takes 35 minutes or more. Later deploys change only the alarms that changed. |
| [CloudWatch time series per graph](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/search-expression-syntax.html) | 500 | Keep `accountsPerGroup` at 500 or less (synth enforces it). |
| [Lambda concurrency per account](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html) | 1,000 (default) | A scan uses up to `mapMaxConcurrency` (50) concurrent functions, shared with everything else in the monitoring account. In a new account, check the quota in Service Quotas first, or lower `mapMaxConcurrency`. |

## Cost

You are responsible for the cost of the AWS services used while running this
solution. Cost grows with the number of target accounts. Estimate it for your
estate with the
[AWS Pricing Calculator](https://calculator.aws/).

The main cost drivers:

- **Amazon CloudWatch:** 3 custom metrics and 3 alarms per target account,
  about 16 estate-wide metrics, 6 pipeline alarms, and 1 dashboard. At
  larger sizes, the per-account metrics and alarms are usually the largest
  part of the bill.
- **Amazon CloudWatch Logs:** the scanner, orchestrator, metrics publisher and
  notification handler logs (kept 7 days); the widget, account cleanup and
  subscription reconciler logs and the notification audit log group (kept 90
  days); and the Step Functions workflow logs (kept 30 days). The three CDK
  custom resource Provider functions log to groups Lambda creates, which never
  expire; they only run during deploys.
- **AWS Lambda and AWS Step Functions:** each scheduled scan (daily by default)
  runs one Standard workflow child per account, which invokes the scanner and
  the notification handler for that account, plus the orchestrator, metrics
  publisher and account cleanup once per scan. The dashboard's custom widget
  runs each time someone opens or refreshes it.
- **AWS X-Ray:** tracing is on for the scan workflow, so each run and each
  per-account child workflow records a trace.
- **Amazon DynamoDB:** three on-demand tables, two with point-in-time recovery.
- **Amazon SNS:** email notifications to account owners and operators.
- **AWS KMS:** one customer managed key, created only when `operatorEmails` is set.
- **Amazon S3:** the CDK assets bucket created by `cdk bootstrap`.

The DynamoDB tables and the audit log group are kept after `cdk destroy` and
keep billing until you delete them (see [Clean up](#clean-up)).

## Security

**What the solution can reach.** In each target account, the scanner assumes a
read-only role that can call only `rds:DescribeDBInstances`,
`rds:DescribeDBClusters`, `rds:DescribeDBEngineVersions`,
`rds:DescribeDBMajorEngineVersions` and `ec2:DescribeRegions`. It has no access
to database contents, snapshots, logs or credentials. The role's trust policy
admits only the scanner role (`aws:PrincipalArn`), plus your
[ExternalId](#cross-account-externalid-optional) if you set one, and each
session lasts 15 minutes.

**Who can run its functions.** The five functions the scan state machine runs
(orchestrator, account scanner, notification handler, metrics publisher and
account cleanup) each have a resource-based policy that denies
`lambda:InvokeFunction` and `lambda:InvokeAsync` to everyone except the state
machine's role.

Two sets of functions aren't restricted this way:
- **The dashboard widget** (`<appName>-<envName>-widget`), because viewers
  invoke it. See "Who can invoke the widget function" below.
- **The deploy-time subscription functions**: the reconciler's
  `<appName>-<envName>-subscriptions-onevent` and
  `<appName>-<envName>-subscriptions-iscomplete`, and the three CDK custom
  resource Provider functions that call them (their descriptions start with
  "AWS CDK resource provider framework"), because CloudFormation calls them
  during deploys. Invoking them directly can only re-apply the owner list
  that's already deployed, but a crafted request can send owners new
  confirmation emails. Grant `lambda:InvokeFunction` on these functions only
  to the people who deploy the solution.

**What it stores.** DB instance metadata (identifiers, RDS resource IDs, engine
versions, upgrade targets, support dates, instance class, Multi-AZ, Region) in
DynamoDB, and
owner email addresses in `cdk.json`, the owners Lambda layer and SNS
subscriptions. At synth, CDK also writes `accounts.json` and `owners.json`
(account IDs, and owner emails mapped to accounts) under your system's temp
directory (`os.tmpdir()`, folders `rds-version-monitor-accounts` and
`rds-version-monitor-owners`), and doesn't delete them. Resource tags,
endpoints and master usernames aren't stored.
Tables and the alerts topics are encrypted at rest with AWS managed keys; the
operator alerts topic uses its own customer managed key, because CloudWatch
alarms can't publish to a topic encrypted with the AWS managed SNS key. Owner emails are
masked in the subscription reconciler's logs.

**What you're responsible for.** With all open source code, this artifact should be reviewed by your security team before deploying to ensure it aligns with your organization's policies. These depend on how your monitoring account is
run, so the solution can't set them for you:

- **Who can change the scanner.** Anyone in the monitoring account who can edit
  the scanner role (`<appName>-<envName>-scanner`), change the scanner
  function's code, or attach the role to another function (`iam:PassRole`) can
  read the same RDS metadata in every target account. Limit those IAM and
  Lambda permissions to the people who deploy the solution. A dedicated
  monitoring account makes this easier.
- **Who can use the state machine's role.** Anyone who can pass that role to a
  new state machine (`iam:PassRole` plus `states:CreateStateMachine`) or change
  the `<appName>-<envName>-monitoring` state machine
  (`states:UpdateStateMachine`) can run the five functions with any input: for
  example, email an account's owners or delete an account's rows. The role is
  `<appName>-<envName>-state-machine`. Its trust policy admits the Step
  Functions service acting for any state machine in this account and Region
  (`aws:SourceAccount` and `aws:SourceArn` conditions), not one specific
  state machine, so limit those
  permissions to the people who deploy the solution.
- **Use an ExternalId.** See [Cross-account ExternalId](#cross-account-externalid-optional).
  It isn't a secret, but it stops the role from being usable without it.
- **Who can invoke the widget function.** Invoking it shows every account's
  databases and lets the caller set or remove planned upgrades, which pause
  owner emails (see [Planned upgrades](#planned-upgrades)). Grant
  `lambda:InvokeFunction` on `<appName>-<envName>-widget` only to the people
  who should do that.
- **Don't share the dashboard with custom-widget access.** A shared dashboard
  shows the widget only if you grant the dashboard-sharing role
  `lambda:InvokeFunction` on the widget function. Doing so gives shared viewers
  the same read and planned-upgrade access.
- **Who can subscribe to the alerts topics.** The topic policies restrict
  publishing to the notification handler, not subscribing. Anyone with
  `sns:Subscribe` on the `<appName>-<envName>-alerts` topics can add their own
  subscription and receive every account's alerts.
- **Set `operatorEmails`.** Without it, the [pipeline alarms](#pipeline-alarms)
  notify no one and only show on the dashboard. `cdk synth` warns when it's
  unset.
- **Who can disable the operator topic's key.** The operator alerts topic
  (`<appName>-<envName>-operator-alerts`) is encrypted with its own customer
  managed KMS key, and the key policy leaves access to your IAM policies.
  Anyone with `kms:DisableKey`, `kms:ScheduleKeyDeletion` or `kms:PutKeyPolicy`
  on that key can stop every pipeline-alarm email: CloudWatch can't publish to
  the topic while the key is disabled or pending deletion, or once the key
  policy no longer lets CloudWatch use it. The alarms still change state on the
  dashboard, and each alarm's history shows "Failed to execute action", but no
  email arrives and nothing in the solution reports it. Limit those KMS
  permissions to the people who deploy the solution. To be told when it
  happens, see
  [Create an alarm that detects use of a KMS key pending deletion](https://docs.aws.amazon.com/kms/latest/developerguide/deleting-keys-creating-cloudwatch-alarm.html).
  Deleting the stack schedules the key for deletion after 7 days, which is
  expected.
- **Know who changed a planned upgrade.** The widget can't see who invoked it,
  so its log records what changed but not who. To see who, turn on CloudTrail
  data events (Lambda `Invoke`) for the widget function; they cost extra. Every
  dashboard view is also an `Invoke`, so match the time of the widget's
  "planned upgrade saved" or "removed" log line to the `Invoke` event at the
  same time.
- **Keep your `cdk.json` private.** Once filled in, it holds your account IDs,
  owner email addresses and ExternalId.

The synthesized stacks are checked against the cdk-nag AWS Solutions rules on
every `npm test` (see [Testing approach](#testing-approach)).

## Troubleshooting

- **Deploy fails with "would unsubscribe N of M confirmed owners".** The
  owner emails in `cdk.json` changed for more than 5 owners and more than
  `subscriptionMaxRemovedPercent` of them at once, so the subscription
  reconciler changed nothing and CloudFormation rolled the deploy back.
  Everyone is still subscribed. If the change is intended (for example, a
  domain rename), raise `subscriptionMaxRemovedPercent` in `cdk.json`,
  deploy, then set it back. Otherwise fix `ownerEmails`.
- **Deploy fails with "would delete alerts topic(s)".** The number of distinct
  owner emails dropped below a multiple of 180, so the app needs one fewer
  alerts topic. Deleting it would delete its owners' subscriptions, so the
  reconciler changed nothing and CloudFormation rolled the deploy back. If the
  change is intended, set `subscriptionMaxRemovedPercent` to 100 in `cdk.json`,
  deploy, then set it back. Each owner from the deleted topic gets one
  confirmation email and gets no alerts until they confirm it.
- **Deploy fails with "Resource ... already exists".** A resource with a
  `RETAIN` removal policy (a DynamoDB table or log group) was left behind when a
  stack was deleted, and CloudFormation can't create it again. Confirm the
  leftover resource isn't needed, delete it (for example
  `aws logs delete-log-group --log-group-name <name> --region <REGION>`; a table needs its
  deletion protection turned off first, see [Clean up](#clean-up)), then
  redeploy.
- **The detail widget shows "Unable to load compliance detail."** The widget
  Lambda hit an error; its log (`/aws/lambda/<appName>-<envName>-widget`) has the
  traceback. The most common cause is a missing compliance table
  (`ResourceNotFoundException`) — see the next item.
- **The Data stack shows `CREATE_COMPLETE` but its tables are missing.** The
  tables were deleted outside CloudFormation, so CloudFormation still thinks
  they exist and a normal deploy won't recreate them. Delete the Data stack
  (`aws cloudformation delete-stack --stack-name <appName>-<envName>-Data`),
  wait for it to finish, then redeploy all stacks and run a scan.
- **An owner you removed still gets emails.** This happens if you removed the
  owner, or changed their accounts, before they confirmed their subscription.
  SNS doesn't allow an unconfirmed subscription to be changed or deleted, so
  the reconciler leaves it alone, and its confirmation link keeps working for
  about 2 days with the accounts it was created for. If the owner confirms in
  that time, they get those accounts' emails until your next deploy, which
  unsubscribes them (or updates their filter). So deploy again once the link
  has expired, about 2 days after the removal. To stop the emails sooner, the
  owner can use the unsubscribe link in any alert email.
- **A deleted database instance still shows up.** Rows are removed on the next
  successful scan of that account and region. If the region's scan failed, its
  rows are kept on purpose until a scan succeeds.
- **Email Subscribed is `false` for an account.** No owner of that account has a
  confirmed subscription. If the confirmation email is still in the owner's
  inbox (and less than about 48 hours old), click its link. If SNS already
  deleted the unconfirmed subscription, run `npx cdk deploy '*'` again: the
  subscription reconciler sees the address is missing and sends a new
  confirmation email. The column updates on the next scan. If every account
  shows `false` after a scan, the subscription lookup may have failed; check the
  orchestrator log (`/aws/lambda/<appName>-<envName>-orchestrator`) for
  "email subscription lookup failed".
- **The widget says "Invalid widget parameters."** A filter value was rejected,
  usually from a Prev/Next button rendered by an older deploy. Choose **Clear**
  or refresh the dashboard.
- **An alarm stays red after you fixed the problem and ran a scan.**
  `ScanFailed` and the per-account alarms (`EOL`, `OutdatedMinorVersion` and
  `OutdatedMajorVersion`) use the highest value reported in the last scan
  interval: 24 hours with the default `rate(1 day)` schedule, or 1 day for a
  `cron()` schedule. A scan you start by hand doesn't replace the earlier
  result, so the alarm stays in `ALARM` until that result is more than one
  scan interval old. It then returns to `OK` on its own; you don't need to do
  anything. The detail table shows the new result as soon as the scan
  finishes.
- **A scan you started after stopping one does nothing.** Stopping an
  execution in the Step Functions console doesn't release its run lock, so each
  new run ends at `SkippedAnotherRunInProgress` until the lock expires, 6 hours
  after the stopped run started. The orchestrator log
  (`/aws/lambda/<appName>-<envName>-orchestrator`) says "skipping this run" and
  names the execution that holds the lock. Check in the Step Functions console
  that this execution is no longer running, then delete the lock and start a
  scan (see [After deploying](#after-deploying)):

  ```bash
  aws dynamodb delete-item --table-name <appName>-<envName>-RDSVersionComplianceHistory --key '{"AccountId":{"S":"_run_lock"},"CycleTimestamp":{"S":"lock"}}' --region <REGION>
  ```

  Don't delete the lock while a scan is still running, or a second scan will
  run at the same time.

### Pipeline alarms

These alarms watch the monitor itself, so a broken scan never looks like a
compliant estate. They appear under **Scanner health** on the dashboard. If
`operatorEmails` is set in `cdk.json`, they also email those addresses when
they go into `ALARM` and when they recover.

- **ScanFailed** — at least one account couldn't be scanned in the latest
  cycle. The banner above the detail table names each account and its error,
  and that account's owners got a "scan failed" email. Usual causes: the
  read-only role isn't deployed in the account, or its `ScannerRoleName` or
  `ExternalId` doesn't match `cdk.json`. Fix the role, then run a scan. The
  alarm can stay red for up to one scan interval after that scan (see
  [Troubleshooting](#troubleshooting)).
- **PipelineFailed** — the state machine run failed or timed out, so that
  cycle's metrics, history or emails may be missing. Open the failed execution
  in the Step Functions console (`<appName>-<envName>-monitoring`) and check the
  failed step's error and its Lambda log group (`/aws/lambda/<appName>-<envName>-<function>`).
  The state machine also logs every step to CloudWatch Logs, without input or
  output data; the log group is shown on the state machine's **Logging** settings.
  After fixing the cause, start a new execution. This alarm clears on its own
  after an hour; `ScanOverdue` stays red until a scan succeeds.
- **ScanOverdue** — no scan has completed within the schedule interval plus 2
  hours (or `staleScanAlarmHours`). Check that the EventBridge rule
  `<appName>-<envName>-schedule` is enabled, then look for failed executions
  (see PipelineFailed). It's also red right after the first deploy, until the
  first scan finishes; start one by hand (see [After deploying](#after-deploying)).
- **NotificationsFailed** — at least one owner email couldn't be sent in the
  latest run. The notification audit log
  (`/<appName>/<envName>/notification-audit`) has a
  `*_send_failed` entry for each one with the error; the handler's log has the
  details. Usual causes: SNS throttling or a changed topic policy. The handler
  stops publishing 90 seconds before its 5-minute timeout and reports the
  topics it didn't reach ("not reached before the time limit"). If the handler
  didn't finish at all (it was stopped at its timeout or crashed), the state
  machine's `CountNotificationFailure` step counts it instead; that account has
  no audit entry, so look for a failed `NotifyAccount` step in the account's
  child execution in the Step Functions console. It looks back one scan
  interval (24 hours with the default daily schedule), so it stays red until
  the failure is that old. By then the next run has started; if that run sends
  every email, the alarm clears.
- **SetupCheck** — checked at the start of every scan; stays on the latest
  scan's result:
  - **Leftover alarm stack.** The account count dropped enough that an alarm
    stack (`<prefix>-Alarms-<NNN>`) is no longer needed, and CDK doesn't delete
    stacks that leave the app. The orchestrator log
    (`/aws/lambda/<appName>-<envName>-orchestrator`) names it and gives the
    command to delete it,
    `aws cloudformation delete-stack --stack-name <stack-name> --region <REGION>`.
  - **Email Subscribed lookup failed.** Every account was recorded as not
    subscribed for this scan. The orchestrator log has the error (usually SNS
    throttling); the next scan retries.
- **CleanupIssue** — removed-account cleanup didn't run to completion, so rows
  for accounts no longer in `cdk.json` are still in the detail table. Check the
  cleanup log (`/aws/lambda/<appName>-<envName>-account-cleanup`):
  - "cleanup blocked" with `cleanupMaxRemovedPercent`: more than 5 accounts and
    more than that share of the accounts in DynamoDB would have been removed
    in one run.
    Nothing was deleted. If you removed them on purpose, raise
    `cleanupMaxRemovedPercent` in `cdk.json`, deploy, run a scan, then set it
    back. If not, restore the missing accounts in `cdk.json`.
  - "accounts.json unreadable" or "lists no accounts": the deployed account
    list couldn't be used, so nothing was deleted. Redeploy.
  - "cleanup failed": a DynamoDB error. The next scan retries.

  The alarm clears on its own after an hour.

## Clean up

From `iac/roots/rds-version-monitor/`, delete the monitoring stacks:

```bash
npx cdk destroy '*'
```

This doesn't delete a leftover alarm stack (see **SetupCheck** under
[Pipeline alarms](#pipeline-alarms)); delete any that remain with
`aws cloudformation delete-stack --stack-name <prefix>-Alarms-<NNN> --region <REGION>`.

Then delete the cross-account role stack in each target account, using that
account's credentials:

```bash
aws cloudformation delete-stack --stack-name rds-version-monitoring-role --region us-east-1
```

The DynamoDB tables (`…-RDSVersionCompliance`, `…-RDSVersionComplianceHistory`,
`…-RDSVersionMonitoringAck`) and the notification audit log group
(`/<appName>/<envName>/notification-audit`) are retained
on stack deletion to protect data. If you no longer need them, delete them by
hand; otherwise a later redeploy will fail with "already exists" (see
Troubleshooting). The tables also have deletion protection, so turn it off
before deleting each one:
```bash
aws dynamodb update-table --table-name <appName>-<envName>-RDSVersionCompliance --no-deletion-protection-enabled --region <REGION>
aws dynamodb delete-table --table-name <appName>-<envName>-RDSVersionCompliance --region <REGION>
```
Repeat for `…-RDSVersionComplianceHistory` and `…-RDSVersionMonitoringAck`.

## Testing approach

- **Infra:** Jest + `aws-cdk-lib/assertions` (`test/`). `test/scale.test.ts` synthesizes the whole app at 2,000 accounts and 400 owners, checks every stack's resource count, and pins the logical IDs of the tables and the original alerts topic.
- **Security rules:** `test/nag.test.ts` runs the [cdk-nag](https://github.com/cdklabs/cdk-nag) AWS Solutions rule pack over every stack and fails on any finding that isn't fixed or acknowledged. Each acknowledgement names one construct and one exact finding, with the reason, in that one file, so a new finding fails `npm test` until someone reviews it. Remaining acknowledgements cover actions that can't be resource-scoped (`cloudwatch:PutMetricData`, limited by namespace; `cloudformation:ListStacks`; Step Functions log delivery and X-Ray), ARNs that need a `:*` suffix (Lambda versions, log streams, SNS subscriptions, Distributed Map child executions), the CDK custom resource Provider framework's internals, and point-in-time recovery on the history table (its data is regenerated by every scan). The check runs in tests only; it doesn't change `cdk deploy`.
- **Lambdas + versionlib:** pytest + **Hypothesis** property-based tests, alongside example-based tests.
- **Note:** every Lambda entry file is named `index.py`, so all Python suites must not share one pytest process (module-name collision). Use `./run-python-tests.sh`, which runs each suite in its own process — mirroring how each Lambda builds independently in CI.

## Repository layout

```
sample-database-version-compliance-on-aws/
├── README.md                       # this document
├── LICENSE                         # MIT No Attribution (MIT-0)
├── CONTRIBUTING.md                 # how to contribute and report security issues
├── CODE_OF_CONDUCT.md              # Amazon Open Source Code of Conduct
├── docs/                           # architecture diagram and dashboard screenshots
└── iac/roots/rds-version-monitor/   # the CDK application
    ├── run-python-tests.sh          # runs each Python test suite in its own process
    ├── requirements-dev.txt         # Python test dependencies (pytest, Hypothesis, boto3)
    ├── jest.config.js               # Jest settings for the infra tests
    ├── cdk.json                     # monitoring account ID + target accounts + config
    ├── src/
    │   ├── app.ts                   # entry point: config, limit checks, synth
    │   ├── build-app.ts             # builds every stack (shared with the tests)
    │   ├── stacks/                  # data / compute / notification / dashboard / alarms
    │   ├── constructs/              # one construct per concern
    │   ├── utils/                   # config.ts, account-groups.ts, shards.ts, validate.ts
    │   └── lambdas/                 # account_scanner, orchestrator, metrics_publisher,
    │                                #   notification_handler, widget, account_cleanup,
    │                                #   subscription_reconciler
    ├── layers/versionlib/           # shared Python layer: versionlib + common
    ├── cross-account/               # standalone cross-account role template + guide
    └── test/                        # Jest infra tests
```

## Reporting security issues

If you find a potential security issue in this project, don't open a public GitHub issue. See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for how to report it.

## License

This project is licensed under the MIT No Attribution License (MIT-0). See the [LICENSE](LICENSE) file for details.
