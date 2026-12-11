# Cross-Account Monitoring Role — Deployment Guide

This CloudFormation template (`cross-account-role.yaml`) creates the read-only IAM role that lets the central monitoring account of the **Multi-Account Database Version Monitor on AWS** scan Amazon RDS and Amazon Aurora versions in your account. It is **decoupled** from the monitoring account's CDK pipeline — you deploy it yourself, once, in each account you want monitored. IAM is global, so **one deployment per account** (not per region).

## What it grants

A role (default name `RDSVersionMonitoringRole`) that:
- Can be assumed **only** by the monitoring account's scanner role (`ScannerRoleName`), not by other users or roles in that account (optionally also gated by an `ExternalId`).
- Has **read-only** permissions: `rds:DescribeDBInstances`, `rds:DescribeDBClusters`, `rds:DescribeDBEngineVersions`, `rds:DescribeDBMajorEngineVersions` (support-window / RDS Extended Support dates), and `ec2:DescribeRegions` (to enumerate this account's enabled regions, including opt-in regions). No write/modify permissions.

## Parameters

| Parameter | Required | Description |
|---|---|---|
| `MonitoringAccountId` | Yes | 12-digit account ID of the central monitoring account (get this from the monitoring team). |
| `RoleName` | No | Defaults to `RDSVersionMonitoringRole`. Must match `crossAccountRoleName` in the monitoring account's `cdk.json`. A plain IAM role name; wildcards are rejected. |
| `ScannerRoleName` | Yes | The monitoring account's scanner role, `<appName>-<envName>-scanner` from its `cdk.json` (get this from the monitoring team, for example `rds-version-monitor-prod-scanner`). Only this role can assume yours. There's no default, so you can't trust the wrong deployment (such as someone's `dev` one) by accepting defaults. The template only accepts names ending in `-scanner`. |
| `ExternalId` | No | If the monitoring team configured an `externalId`, set the same value here. Leave blank to omit. Must be 2 to 1224 characters of letters, digits and `+=,.@:/-`. |

## Option 1 — AWS CLI (self-service)

```bash
aws cloudformation deploy \
  --template-file cross-account-role.yaml \
  --stack-name rds-version-monitoring-role \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
      MonitoringAccountId=111111111111 \
      RoleName=RDSVersionMonitoringRole \
      ScannerRoleName=<APP_NAME>-<ENV_NAME>-scanner \
      ExternalId=<EXTERNAL_ID_OR_EMPTY> \
  --region us-east-1
```

Replace `<APP_NAME>-<ENV_NAME>-scanner` and `<EXTERNAL_ID_OR_EMPTY>` with the
values the monitoring team gives you. If they don't use an ExternalId, pass
`ExternalId=` with nothing after the `=`.
Updating an existing stack with `aws cloudformation deploy` keeps its current
`ScannerRoleName` if you leave that override out. If you already deployed this
stack in another Region, use that Region instead.

## Option 2 — Console (1-click)

Open the CloudFormation console → **Create stack** → **Upload a template file** → choose `cross-account-role.yaml` → fill in `MonitoringAccountId` and `ScannerRoleName` (and `ExternalId` if provided) → acknowledge the IAM capability → **Create stack**. A pre-filled launch URL can be published by the monitoring team, with both values set for their deployment:

```
https://console.aws.amazon.com/cloudformation/home#/stacks/create/review?templateURL=<S3_URL_TO_TEMPLATE>&stackName=rds-version-monitoring-role&param_MonitoringAccountId=111111111111&param_ScannerRoleName=<APP_NAME>-<ENV_NAME>-scanner
```

## Option 3 — CloudFormation StackSets (centralized push)

An org/management admin can roll this out to many accounts at once. The **same template** works unchanged as a StackSet. First create the StackSet:

```bash
aws cloudformation create-stack-set \
  --stack-set-name rds-version-monitoring-role \
  --template-body file://cross-account-role.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --permission-model SERVICE_MANAGED \
  --auto-deployment Enabled=true,RetainStacksOnAccountRemoval=false \
  --parameters ParameterKey=MonitoringAccountId,ParameterValue=111111111111 \
               ParameterKey=ScannerRoleName,ParameterValue=<APP_NAME>-<ENV_NAME>-scanner \
               ParameterKey=ExternalId,ParameterValue=<EXTERNAL_ID>
```

`ExternalId` must match `externalId` in the monitoring account's `cdk.json`. If
the monitoring team doesn't use one, delete that last parameter line and the `\` before it. Leaving it
out when they do use one creates roles without the ExternalId check; scans still
work, so nothing would show that the check is missing.

Then create the stack instances for your OUs, in **one Region only**. IAM is
global, so a second Region would try to create the same role again and fail
with "already exists". Any Region works:

```bash
aws cloudformation create-stack-instances \
  --stack-set-name rds-version-monitoring-role \
  --deployment-targets OrganizationalUnitIds=<OU_ID> \
  --regions us-east-1
```

- **The management account isn't covered.** StackSets with service-managed
  permissions never deploy to the organization's management account, even if
  it's in a targeted OU. If the management account is in `targetAccounts`,
  deploy the role there with Option 1 or 2.
- **Running from a delegated administrator account:** add
  `--call-as DELEGATED_ADMIN` to both commands. The default, `SELF`, is for
  running them from the management account.

## After deployment

Share the account ID with the monitoring team so they can add it to `targetAccounts` in the monitoring account's `cdk.json`. The role name must equal `crossAccountRoleName` there: it's one name for every account, and `targetAccounts` has no per-account role field. The monitoring account's scanner role generates one `sts:AssumeRole` grant per target account from that list.
