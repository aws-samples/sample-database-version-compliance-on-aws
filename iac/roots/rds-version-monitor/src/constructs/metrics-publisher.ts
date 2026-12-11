/**
 * Date: August 29, 2026
 * Summary: Metrics Publisher Lambda construct. Least-privilege role:
 *   cloudwatch:PutMetricData (namespace-scoped via condition) and write access
 *   to the history table. Attaches the versionlib layer (for common utilities).
 * Inputs: MetricsPublisherProps (config, historyTable, versionlibLayer).
 * Outputs: fn (lambda.Function).
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';
import { ACCOUNTS_FILE } from './accounts-layer';

export interface MetricsPublisherProps {
  readonly config: AppConfig;
  readonly historyTable: dynamodb.Table;
  readonly versionlibLayer: lambda.LayerVersion;
  /** accounts.json generated from cdk.json; gives each account's dashboard group. */
  readonly accountsLayer: lambda.LayerVersion;
}

export class MetricsPublisher extends Construct {
  public readonly fn: lambda.Function;

  constructor(scope: Construct, id: string, props: MetricsPublisherProps) {
    super(scope, id);
    const { config } = props;

    const functionName = `${config.appName}-${config.envName}-metrics-publisher`;
    this.fn = new lambda.Function(this, 'Function', {
      functionName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/metrics_publisher')),
      layers: [props.versionlibLayer, props.accountsLayer],
      timeout: cdk.Duration.minutes(5),
      memorySize: 256,
      logGroup: lambdaLogGroup(this, 'LogGroup', functionName),
      environment: {
        HISTORY_TABLE_NAME: props.historyTable.tableName,
        // Each account's dashboard group (AccountGroup metric dimension).
        ACCOUNTS_FILE,
        LOG_LEVEL: 'INFO',
        // Eligible engines for RDS Extended Support. The publisher emits an
        // estate-wide per-Engine ExtendedSupportDatabaseInstanceCount of 0 for each of
        // these even when nothing is on extended support, so the per-engine
        // dashboard graph always renders a (flat-zero) line instead of "No data".
        // Single source of truth shared with the dashboard's engine lines.
        EXTENDED_SUPPORT_ENGINES: config.extendedSupportEngines.join(','),
      },
    });
    // Logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(this.fn);

    // PutMetricData cannot be resource-scoped; restrict by namespace condition.
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      effect: iam.Effect.ALLOW,
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'RDS/VersionCompliance' } },
    }));

    // History table, exact actions only: BatchGetItem reads the cycle's
    // per-account summaries (written by the scanners); BatchWriteItem writes
    // the status item through boto3's batch_writer (and, for runs started by
    // an older version, per-account snapshots).
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:BatchGetItem', 'dynamodb:BatchWriteItem'],
      resources: [props.historyTable.tableArn],
    }));
  }
}
