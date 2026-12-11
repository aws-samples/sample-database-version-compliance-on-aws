/**
 * Date: August 29, 2026
 * Summary: Notification Handler Lambda construct. Least-privilege: read the
 *   compliance + ack tables, read and mark the account's history item, and
 *   Publish to this deployment's alerts topics only. Also writes a 90-day audit trail of delivery outcomes to a
 *   dedicated log group via explicit logs:PutLogEvents calls
 *   — separate from the function's own 7-day operational log group, since a
 *   Lambda can only stream stdout to one bound log group. Publish is restricted
 *   to this role on each alerts topic.
 * Inputs: NotificationHandlerProps (config, topics, complianceTable, ackTable,
 *   historyTable, layer).
 * Outputs: fn (lambda.Function).
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';
import { denyInvokeExcept, stateMachineRoleArn } from './invoke-restriction';

export interface NotificationHandlerProps {
  readonly config: AppConfig;
  /** Every alerts topic; each alert is published to all of them. */
  readonly topics: sns.Topic[];
  readonly complianceTable: dynamodb.Table;
  readonly ackTable: dynamodb.Table;
  /** History table: the account's cycle result, and the once-per-cycle send marker. */
  readonly historyTable: dynamodb.ITable;
  readonly versionlibLayer: lambda.LayerVersion;
}

export class NotificationHandler extends Construct {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: NotificationHandlerProps) {
    super(scope, id);
    const { config } = props;

    // 90-day audit log group for delivery outcomes. This is
    // a SEPARATE, durable audit trail from the function's own 7-day operational
    // log group below — a Lambda can only stream stdout/stderr to the ONE log
    // group bound via `logGroup:`, so the handler writes audit entries into this
    // group explicitly via logs:PutLogEvents (see index.py `_write_audit_log`),
    // rather than relying on the regular execution logs.
    const auditLogGroup = new logs.LogGroup(this, 'AuditLog', {
      // Includes appName like every other resource name, so two deployments
      // with the same envName in one account and Region don't collide.
      logGroupName: `/${config.appName}/${config.envName}/notification-audit`,
      retention: logs.RetentionDays.THREE_MONTHS,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    const functionName = `${config.appName}-${config.envName}-notification-handler`;
    this.fn = new lambda.Function(this, 'Function', {
      functionName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/notification_handler')),
      layers: [props.versionlibLayer],
      // One account per invocation. Publishing stops 90 seconds before this
      // (PUBLISH_SAFETY_MS in index.py), so a slow send is released and
      // counted rather than cut off; normal runs take a few seconds.
      timeout: cdk.Duration.minutes(5),
      memorySize: 256,
      logGroup: lambdaLogGroup(this, 'LogGroup', functionName),
      environment: {
        TOPIC_ARNS: cdk.Fn.join(',', props.topics.map((t) => t.topicArn)),
        COMPLIANCE_TABLE_NAME: props.complianceTable.tableName,
        ACK_TABLE_NAME: props.ackTable.tableName,
        HISTORY_TABLE_NAME: props.historyTable.tableName,
        // Same thresholds as the per-account CloudWatch alarms.
        THRESHOLD_EOL_COUNT: String(config.thresholds.eolCount),
        THRESHOLD_OUTDATED_MINOR_COUNT: String(config.thresholds.outdatedMinorCount),
        THRESHOLD_OUTDATED_MAJOR_COUNT: String(config.thresholds.outdatedMajorCount),
        AUDIT_LOG_GROUP_NAME: auditLogGroup.logGroupName,
        LOG_LEVEL: 'INFO',
      },
    });
    // Logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(this.fn);

    // Only the scan state machine's role may invoke the handler, so a direct
    // invoke can't send owner emails. The policy is in this stack, with the
    // function, so the handler never exists without it; the role's ARN is
    // built from its fixed name (no reference to the Compute stack).
    denyInvokeExcept(this, 'InvokePolicy', this.fn, stateMachineRoleArn(this, config));

    // History table: read this account's result for the cycle and set or
    // clear its NotifiedAt send marker. Internal rows (the run lock and the
    // scan-status item, keys starting with "_") are denied.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['dynamodb:GetItem', 'dynamodb:UpdateItem'],
      resources: [props.historyTable.tableArn],
    }));
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.DENY,
      actions: ['dynamodb:GetItem', 'dynamodb:UpdateItem'],
      resources: [props.historyTable.tableArn],
      conditions: { 'ForAnyValue:StringLike': { 'dynamodb:LeadingKeys': ['_*'] } },
    }));
    // Write access to the dedicated audit log group only (not logs:* broadly).
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [auditLogGroup.logGroupArn, `${auditLogGroup.logGroupArn}:*`],
    }));
    // Reads one account's rows from each table by partition key: Query only.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['dynamodb:Query'],
      resources: [props.complianceTable.tableArn, props.ackTable.tableArn],
    }));
    // NotificationsFailed metric for the pipeline alarm. PutMetricData can't
    // be resource-scoped, so it's limited to this solution's namespace.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'RDS/VersionCompliance' } },
    }));
    // Publish to every alerts topic, and only this handler may publish to them.
    for (const topic of props.topics) {
      topic.grantPublish(this.fn);
      topic.addToResourcePolicy(new iam.PolicyStatement({
        sid: 'RestrictPublishToHandler',
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sns:Publish'],
        resources: [topic.topicArn],
        conditions: {
          StringNotEquals: { 'aws:PrincipalArn': this.fn.role!.roleArn },
        },
      }));
    }
  }
}
