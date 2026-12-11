/**
 * Date: August 29, 2026
 * Summary: Custom widget Lambda construct. Reads the compliance,
 *   planned-upgrades and history tables and writes planned upgrades
 *   (PutItem/DeleteItem on the Ack table); invoked by the CloudWatch dashboard
 *   custom widget to render per-database detail.
 * Inputs: WidgetProps (config, complianceTable, layer).
 * Outputs: fn (lambda.Function).
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';
import { ACCOUNTS_FILE, AccountsLayer } from './accounts-layer';

export interface WidgetProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.Table;
  /** Ack table, where planned upgrades are stored. */
  readonly ackTable: dynamodb.Table;
  /** History table; the widget reads its one scan-status item for failed scans. */
  readonly historyTable: dynamodb.Table;
  readonly versionlibLayer: lambda.LayerVersion;
}

export class Widget extends Construct {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: WidgetProps) {
    super(scope, id);
    const { config } = props;

    const functionName = `${config.appName}-${config.envName}-widget`;
    this.fn = new lambda.Function(this, 'Function', {
      functionName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/widget')),
      layers: [props.versionlibLayer, new AccountsLayer(this, 'Accounts', { config }).layer],
      timeout: cdk.Duration.seconds(60),
      // More memory also means more CPU, for filtering and sorting tens of
      // thousands of rows within CloudWatch's widget timeout.
      memorySize: 1024,
      // Kept 90 days (like the notification audit log), not the 7-day
      // default: this log is the record of planned-upgrade saves and removals.
      logGroup: lambdaLogGroup(this, 'LogGroup', functionName, logs.RetentionDays.THREE_MONTHS),
      environment: {
        COMPLIANCE_TABLE_NAME: props.complianceTable.tableName,
        ACK_TABLE_NAME: props.ackTable.tableName,
        HISTORY_TABLE_NAME: props.historyTable.tableName,
        // Account dropdown values (cdk.json order).
        ACCOUNTS_FILE,
        LOG_LEVEL: 'INFO',
      },
    });
    // Logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(this.fn);
    // Failed-scan banner: one GetItem of the scan-status item per render.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:GetItem'],
      resources: [props.historyTable.tableArn],
    }));
    // Reads the compliance table with a parallel Scan for the all-accounts
    // view, or a Query for one account, and the Ack table (Scan).
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:Scan'],
      resources: [props.complianceTable.tableArn, props.ackTable.tableArn],
    }));
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:Query'],
      resources: [props.complianceTable.tableArn],
    }));
    // Planned upgrades: add/remove a plan from the widget. Write access is
    // limited to PutItem/DeleteItem on the Ack table only; the compliance table
    // and the target accounts stay read-only.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:PutItem', 'dynamodb:DeleteItem'],
      resources: [props.ackTable.tableArn],
    }));
  }
}
