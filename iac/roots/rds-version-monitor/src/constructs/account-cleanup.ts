/**
 * Date: October 13, 2026
 * Summary: Removed-account cleanup Lambda construct. The function deletes the
 *   compliance rows and planned upgrades of accounts that are no longer in
 *   cdk.json (see src/lambdas/account_cleanup). Its dedicated role is scoped
 *   to exactly what that needs:
 *   - Scan and Query on the compliance and planned-upgrades table ARNs only
 *     (no indexes), restricted by IAM conditions to reading the AccountId and
 *     ResourceId key attributes, so it can never read versions, plans,
 *     tickets or any other data;
 *   - DeleteItem on the same two tables, with no item contents returned;
 *   - no PutItem, UpdateItem or BatchWriteItem (IAM can't limit BatchWriteItem
 *     to deletes), and no access to the history table, SNS or Step Functions;
 *   - PutMetricData only in the solution's namespace, and its own log group.
 *   The tables use the AWS-managed DynamoDB key, so no KMS permissions are
 *   needed.
 * Inputs: AccountCleanupProps (config, complianceTable, ackTable, layers).
 * Outputs: fn (lambda.Function).
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup } from './log-group';
import { ACCOUNTS_FILE } from './accounts-layer';

export interface AccountCleanupProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.ITable;
  readonly ackTable: dynamodb.ITable;
  readonly versionlibLayer: lambda.LayerVersion;
  /** accounts.json: the desired account list, built from cdk.json. */
  readonly accountsLayer: lambda.LayerVersion;
}

/**
 * Summary: The cleanup function and its least-privilege role.
 * Attributes: fn - the Lambda function.
 * Functions: constructor.
 */
export class AccountCleanup extends Construct {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: AccountCleanupProps) {
    super(scope, id);
    const { config } = props;
    const functionName = `${config.appName}-${config.envName}-account-cleanup`;
    const tables = [props.complianceTable.tableArn, props.ackTable.tableArn];

    // A dedicated role with only an explicit policy. No managed policies:
    // the function's own log group is granted below.
    const role = new iam.Role(this, 'Role', {
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      description: 'Removed-account cleanup: read key attributes, delete rows in two tables',
    });
    const logGroup = lambdaLogGroup(this, 'LogGroup', functionName, logs.RetentionDays.THREE_MONTHS);
    logGroup.grantWrite(role);
    // Read keys only. Select must be sent as SPECIFIC_ATTRIBUTES (StringEquals,
    // not IfExists): otherwise a request with no projection would pass the
    // ForAllValues check on an empty attribute list and read whole items.
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['dynamodb:Scan', 'dynamodb:Query'],
      resources: tables,
      conditions: {
        StringEquals: { 'dynamodb:Select': 'SPECIFIC_ATTRIBUTES' },
        'ForAllValues:StringEquals': { 'dynamodb:Attributes': ['AccountId', 'ResourceId'] },
      },
    }));
    // Deletes return nothing. boto3 doesn't send ReturnValues by default
    // (which means NONE), hence IfExists.
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['dynamodb:DeleteItem'],
      resources: tables,
      conditions: { StringEqualsIfExists: { 'dynamodb:ReturnValues': 'NONE' } },
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'RDS/VersionCompliance' } },
    }));

    this.fn = new lambda.Function(this, 'Function', {
      functionName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/account_cleanup')),
      role,
      layers: [props.versionlibLayer, props.accountsLayer],
      timeout: cdk.Duration.minutes(10),
      memorySize: 512,
      logGroup,
      environment: {
        ACCOUNTS_FILE,
        COMPLIANCE_TABLE_NAME: props.complianceTable.tableName,
        ACK_TABLE_NAME: props.ackTable.tableName,
        CLEANUP_MAX_REMOVED_PERCENT: String(config.cleanupMaxRemovedPercent),
        LOG_LEVEL: 'INFO',
      },
    });
  }
}
