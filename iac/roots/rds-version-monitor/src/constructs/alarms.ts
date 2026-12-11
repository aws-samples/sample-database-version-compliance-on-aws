/**
 * Date: August 29, 2026 (alarm shards: October 13, 2026)
 * Summary: CloudWatch alarm constructs.
 *   - AccountAlarms: for each account in one alarm shard, three alarms named
 *     for what they detect: EOL (EOLDatabaseInstanceCount), Outdated Minor
 *     Version (OutdatedMinorVersionCount) and Outdated Major Version
 *     (OutdatedMajorVersionCount). Each fires when its count is >= the
 *     matching threshold in cdk.json (1 = alarm on the first offending
 *     database instance). Each alarm's metric has AccountId + AccountGroup
 *     dimensions, matching what the metrics publisher writes. Names include
 *     the shard ID (<prefix>-<shard>-<kind>-<account>), so an alarm that moves
 *     to another shard stack gets a new name instead of colliding.
 *     The alarms have no actions: emails are sent per account by the
 *     notification handler, using the same thresholds.
 *   - Alarms: the estate-wide ScanFailed alarm, which notifies the operator
 *     topic when operatorEmails is set.
 * Inputs: AccountAlarmsProps (config, shardId, accountIds); AlarmsProps.
 * Outputs: none (alarms are side effects).
 */

import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { notifyOperators } from './pipeline-alarms';
import { AppConfig } from '../utils/config';
import { groupByAccount } from '../utils/account-groups';

const NAMESPACE = 'RDS/VersionCompliance';

export interface AccountAlarmsProps {
  readonly config: AppConfig;
  /** The alarm shard, e.g. "A001" (see utils/shards.ts). */
  readonly shardId: string;
  /** The shard's accounts, in cdk.json order. */
  readonly accountIds: string[];
}

/**
 * Summary: Three per-account alarms for every account in one shard.
 * Attributes: none.
 * Functions: constructor.
 */
export class AccountAlarms extends Construct {
  constructor(scope: Construct, id: string, props: AccountAlarmsProps) {
    super(scope, id);
    const { config, shardId } = props;
    const prefix = `${config.appName}-${config.envName}`;

    const groupOf = groupByAccount(config.accountGroups);
    for (const accountId of props.accountIds) {
      // Must match the dimensions the metrics publisher writes: these three
      // counts carry the account's dashboard group as well as its ID.
      const dims = { AccountId: accountId, AccountGroup: groupOf.get(accountId) as string };

      const specs: Array<{
        id: string; nameSeg: string; metric: string; threshold: number; desc: string;
      }> = [
        {
          id: `Eol-${accountId}`, nameSeg: 'EOL', metric: 'EOLDatabaseInstanceCount',
          threshold: config.thresholds.eolCount,
          desc: `Account ${accountId} has database instances on EOL versions`,
        },
        {
          id: `OutdatedMinor-${accountId}`, nameSeg: 'OutdatedMinorVersion',
          metric: 'OutdatedMinorVersionCount', threshold: config.thresholds.outdatedMinorCount,
          desc: `Account ${accountId} has database instances on an outdated minor version`,
        },
        {
          id: `OutdatedMajor-${accountId}`, nameSeg: 'OutdatedMajorVersion',
          metric: 'OutdatedMajorVersionCount', threshold: config.thresholds.outdatedMajorCount,
          desc: `Account ${accountId} has database instances not on the latest major version`,
        },
      ];

      for (const s of specs) {
        // No alarm action: owners are emailed per account by the notification
        // handler with the same thresholds. An SNS action couldn't deliver to
        // the alerts topic anyway: CloudWatch can't publish to a topic
        // encrypted with the AWS-managed alias/aws/sns key, and alarm messages
        // carry no accountId attribute for the subscription filters.
        new cloudwatch.Alarm(this, s.id, {
          alarmName: `${prefix}-${shardId}-${s.nameSeg}-${accountId}`,
          alarmDescription: s.desc,
          metric: new cloudwatch.Metric({
            namespace: NAMESPACE, metricName: s.metric,
            dimensionsMap: dims, statistic: 'Maximum', period: config.metricPeriod,
          }),
          threshold: s.threshold,
          comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          evaluationPeriods: 1,
          // A failed scan publishes no datapoint for the account. IGNORE keeps
          // the alarm in its last state then, instead of treating the gap as
          // "not breaching" and clearing a real finding.
          treatMissingData: cloudwatch.TreatMissingData.IGNORE,
        });
      }
    }
  }
}

export interface AlarmsProps {
  readonly config: AppConfig;
  /** Operator alerts topic for the ScanFailed alarm; no action when absent. */
  readonly operatorTopic?: sns.ITopic;
}

/**
 * Summary: The estate-wide ScanFailed alarm (kept in the Notification stack
 *   under its original construct path, so its logical ID doesn't change).
 * Attributes: none.
 * Functions: constructor.
 */
export class Alarms extends Construct {
  constructor(scope: Construct, id: string, props: AlarmsProps) {
    super(scope, id);
    const { config } = props;
    const prefix = `${config.appName}-${config.envName}`;

    // One estate-wide alarm for failed scans (AccountsScanFailed >= 1), so a
    // failure is visible in CloudWatch without a metric or alarm per account.
    // Each failed account's owners are emailed from its own child workflow.
    const scanFailed = new cloudwatch.Alarm(this, 'ScanFailed', {
      alarmName: `${prefix}-ScanFailed`,
      alarmDescription:
        'One or more target accounts could not be scanned in the latest cycle. The banner above the ' +
        'detail table names them. Runbook: README.md, Troubleshooting > Pipeline alarms > ScanFailed.',
      metric: new cloudwatch.Metric({
        namespace: NAMESPACE, metricName: 'AccountsScanFailed',
        statistic: 'Maximum', period: config.metricPeriod,
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    notifyOperators(scanFailed, props.operatorTopic);
  }
}
