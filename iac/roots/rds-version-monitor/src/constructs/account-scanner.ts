/**
 * Date: August 29, 2026
 * Summary: Account Scanner Lambda construct. Least-privilege role:
 *   an exact sts:AssumeRole allowlist of target-account roles (generated from
 *   cdk.json), split across customer managed policies so it
 *   scales past the inline-policy size limit; BatchWriteItem + Query on the
 *   compliance table; and PutItem on the history table for its cycle summary. The role is used by the scanner alone (the
 *   orchestrator has its own role) and has the fixed name
 *   `<appName>-<envName>-scanner`, which the target accounts' cross-account
 *   roles trust. Attaches the versionlib layer.
 * Inputs: AccountScannerProps (config, complianceTable, versionlibLayer).
 * Outputs: fn (lambda.Function), role.
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import { RegionInfo } from 'aws-cdk-lib/region-info';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';
import { ACCOUNTS_FILE } from './accounts-layer';

export interface AccountScannerProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.Table;
  /** History table, where the scanner writes its per-cycle summary. */
  readonly historyTable: dynamodb.ITable;
  readonly versionlibLayer: lambda.LayerVersion;
  /** accounts.json: each account's optional regions list. */
  readonly accountsLayer: lambda.LayerVersion;
}

/** IAM's size limit for a managed policy document, in non-whitespace characters. */
export const MANAGED_POLICY_MAX_CHARS = 6144;
/** Headroom kept under that limit for the policy wrapper and IAM's own counting. */
const POLICY_CHAR_BUDGET = MANAGED_POLICY_MAX_CHARS - 300;

/**
 * Summary: Split role ARNs into groups that each fit in one managed policy.
 *   Each ARN costs its length plus 3 characters (quotes and comma) in the
 *   policy JSON; the remaining headroom covers the statement wrapper.
 * Args: arns - the role ARNs to grant.
 * Returns: groups of ARNs, at least one group (possibly empty).
 */
export function chunkArnsForManagedPolicies(arns: string[]): string[][] {
  const chunks: string[][] = [];
  let current: string[] = [];
  let size = 0;
  for (const arn of arns) {
    const cost = arn.length + 3;
    if (current.length > 0 && size + cost > POLICY_CHAR_BUDGET) {
      chunks.push(current);
      current = [];
      size = 0;
    }
    current.push(arn);
    size += cost;
  }
  chunks.push(current);
  return chunks;
}

/**
 * Summary: The ARN partition for a region, e.g. "aws-us-gov" for
 *   us-gov-west-1 or "aws-cn" for cn-north-1. Uses the CDK region fact table,
 *   with a prefix check for regions the table doesn't know yet.
 * Args: region - a region name.
 * Returns: the partition name.
 */
export function partitionForRegion(region: string): string {
  const known = RegionInfo.get(region).partition;
  if (known) return known;
  if (region.startsWith('us-gov-')) return 'aws-us-gov';
  if (region.startsWith('cn-')) return 'aws-cn';
  return 'aws';
}

/**
 * Summary: The scanner role's fixed name, `<appName>-<envName>-scanner`. Each
 *   target account's cross-account role trusts only this role, so the same
 *   value is passed as ScannerRoleName when deploying cross-account-role.yaml.
 * Args: config - the app config.
 * Returns: the role name.
 */
export function scannerRoleName(config: AppConfig): string {
  return `${config.appName}-${config.envName}-scanner`;
}

export class AccountScanner extends Construct {
  public readonly fn: lambda.Function;
  public readonly role: iam.Role;
  /** Managed policies holding the per-account sts:AssumeRole grants. */
  public readonly assumeRolePolicies: iam.ManagedPolicy[];

  constructor(scope: Construct, id: string, props: AccountScannerProps) {
    super(scope, id);
    const { config } = props;

    // Fixed, predictable name so each target account's cross-account role can
    // trust exactly this role (its trust policy matches aws:PrincipalArn
    // against this name; see cross-account-role.yaml, ScannerRoleName).
    // (Its 64-character IAM limit is never reached first: the Lambda function
    // names use longer suffixes and fail synth sooner.)
    this.role = new iam.Role(this, 'Role', {
      roleName: scannerRoleName(config),
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });

    // One assume-role grant per target account (least privilege, no wildcards),
    // split across customer managed policies. A role's inline policies are
    // capped at 10,240 characters in total (not adjustable), which holds only
    // ~170 role ARNs. Managed policies hold up to 6,144 characters each, and a
    // role can attach 20 of them (25 with a quota increase), so this scales to
    // roughly 1,900 accounts while keeping an exact allowlist.
    // The partition comes from the deploy region in cdk.json (aws, aws-us-gov
    // or aws-cn) rather than a hard-coded "aws", so the grants match the
    // deploy region's partition. Looking it up from the region keeps it a literal
    // string (not a CloudFormation token), so the policy-size math stays exact.
    const partition = partitionForRegion(config.region);
    const targetRoleArns = config.targetAccounts.map(
      (t) => `arn:${partition}:iam::${t.accountId}:role/${config.crossAccountRoleName}`
    );
    const chunks = chunkArnsForManagedPolicies(targetRoleArns);
    // One managed-policy slot is kept free as headroom.
    const available = config.managedPoliciesPerRoleQuota - 1;
    if (chunks.length > available) {
      throw new Error(
        `targetAccounts needs ${chunks.length} assume-role managed policies, but the scanner role ` +
          `can attach only ${available} more (managedPoliciesPerRoleQuota is ` +
          `${config.managedPoliciesPerRoleQuota}). Request an IAM "Managed policies per role" ` +
          'quota increase (up to 25) and set managedPoliciesPerRoleQuota in cdk.json to match.'
      );
    }
    this.assumeRolePolicies = chunks.map((resources, i) => new iam.ManagedPolicy(this, `AssumeTargets${i + 1}`, {
      description: `RDS version monitor: sts:AssumeRole into target accounts (part ${i + 1} of ${chunks.length})`,
      roles: [this.role],
      statements: [new iam.PolicyStatement({
        effect: iam.Effect.ALLOW,
        actions: ['sts:AssumeRole'],
        resources,
      })],
    }));

    // Note: ec2:DescribeRegions and the RDS Describe actions are NOT granted
    // here. They run against the ASSUMED cross-account role (each account may
    // enable different opt-in regions), so they live in cross-account-role.yaml.

    // Compliance table, exact actions only. The scanner writes rows and
    // deletes stale ones through boto3's batch_writer, which sends every put
    // and delete as BatchWriteItem (IAM checks only that action). Stale-record
    // cleanup first lists the account's rows with Query (no Scan). The table
    // uses AWS-owned encryption, so no KMS permissions are needed.
    this.role.addToPolicy(new iam.PolicyStatement({
      actions: ['dynamodb:BatchWriteItem', 'dynamodb:Query'],
      resources: [props.complianceTable.tableArn],
    }));
    // History table: writes this account's summary for the cycle (one
    // PutItem). Internal rows (the run lock and the scan-status item) have
    // keys starting with "_", and an explicit deny keeps the scanner off them.
    this.role.addToPolicy(new iam.PolicyStatement({
      actions: ['dynamodb:PutItem'],
      resources: [props.historyTable.tableArn],
    }));
    this.role.addToPolicy(new iam.PolicyStatement({
      effect: iam.Effect.DENY,
      actions: ['dynamodb:PutItem'],
      resources: [props.historyTable.tableArn],
      conditions: { 'ForAnyValue:StringLike': { 'dynamodb:LeadingKeys': ['_*'] } },
    }));

    const functionName = `${config.appName}-${config.envName}-account-scanner`;
    this.fn = new lambda.Function(this, 'Function', {
      functionName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/account_scanner')),
      role: this.role,
      layers: [props.versionlibLayer, props.accountsLayer],
      timeout: cdk.Duration.minutes(15),
      memorySize: 512,
      // app logs 7d; explicit logGroup avoids deprecated logRetention
      logGroup: lambdaLogGroup(this, 'LogGroup', functionName, logs.RetentionDays.ONE_WEEK),
      environment: {
        COMPLIANCE_TABLE_NAME: props.complianceTable.tableName,
        HISTORY_TABLE_NAME: props.historyTable.tableName,
        // Each account's optional regions list.
        ACCOUNTS_FILE,
        CROSS_ACCOUNT_ROLE_NAME: config.crossAccountRoleName,
        EXTERNAL_ID: config.externalId ?? '',
        MINOR_VERSION_THRESHOLD: String(config.minorVersionThreshold),
        LOG_LEVEL: 'INFO',
      },
    });
    // Logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(this.fn);
  }
}
