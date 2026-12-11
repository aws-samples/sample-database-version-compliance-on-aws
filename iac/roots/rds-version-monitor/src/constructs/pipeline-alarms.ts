/**
 * Date: October 13, 2026
 * Summary: Alarms that watch the monitor itself, so a broken pipeline is never
 *   mistaken for a compliant estate:
 *   - PipelineFailed: the state machine failed or timed out.
 *   - ScanOverdue: no completed scan (ScanCycleCompleted heartbeat) within the
 *     schedule interval plus a grace period. Missing data counts as breaching,
 *     so it also fires when scans stop running at all.
 *   - NotificationsFailed: at least one email couldn't be sent in the latest run.
 *   - CleanupIssue: removed-account cleanup was blocked or failed.
 *   - SetupCheck: a leftover alarm stack, or a failed Email Subscribed lookup.
 *   Each description points to its runbook in the README. When an operator
 *   topic exists, every alarm notifies it on ALARM and on recovery.
 * Inputs: PipelineAlarmsProps (config, stateMachine, operatorTopic?).
 * Outputs: alarms (PipelineFailed, ScanOverdue, NotificationsFailed, SetupCheck,
 *   and CleanupIssue when the cleanup function is passed; for tests and wiring).
 */

import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { AppConfig, MAX_SCAN_OVERDUE_HOURS as MAX_ALARM_HOURLY_PERIODS } from '../utils/config';

export interface PipelineAlarmsProps {
  readonly config: AppConfig;
  readonly stateMachine: sfn.IStateMachine;
  /** Removed-account cleanup function, for the CleanupIssue alarm. */
  readonly cleanupFn?: lambda.IFunction;
  /** Operator alerts topic; alarms have no action when it's absent. */
  readonly operatorTopic?: sns.ITopic;
}

const NAMESPACE = 'RDS/VersionCompliance';
const RUNBOOK = 'Runbook: README.md, Troubleshooting > Pipeline alarms >';

/** Names of the pipeline alarms, shared with the dashboard's Scanner health widget. */
export function pipelineAlarmNames(config: AppConfig): string[] {
  const prefix = `${config.appName}-${config.envName}`;
  return [`${prefix}-PipelineFailed`, `${prefix}-ScanOverdue`, `${prefix}-NotificationsFailed`,
    `${prefix}-CleanupIssue`, `${prefix}-SetupCheck`];
}

/**
 * Summary: Adds ALARM and OK actions to an alarm when an operator topic exists.
 * Args: alarm, topic (optional).
 * Returns: None.
 */
export function notifyOperators(alarm: cloudwatch.Alarm, topic?: sns.ITopic): void {
  if (!topic) return;
  alarm.addAlarmAction(new actions.SnsAction(topic));
  alarm.addOkAction(new actions.SnsAction(topic));
}

/**
 * Summary: Creates the pipeline-health alarms.
 * Attributes: alarms - [PipelineFailed, ScanOverdue, NotificationsFailed,
 *   SetupCheck] plus CleanupIssue when cleanupFn is set.
 * Functions: constructor.
 */
export class PipelineAlarms extends Construct {
  public readonly alarms: cloudwatch.Alarm[];

  constructor(scope: Construct, id: string, props: PipelineAlarmsProps) {
    super(scope, id);
    const { config, stateMachine, operatorTopic } = props;
    const [failedName, overdueName, notifyName, cleanupName, setupName] = pipelineAlarmNames(config);
    const hour = cdk.Duration.hours(1);

    // Failed or timed-out executions. Step Functions only emits these when
    // they happen, so missing data is "not breaching"; ScanOverdue below
    // keeps the dashboard red until a scan succeeds again.
    const pipelineFailed = new cloudwatch.Alarm(this, 'PipelineFailed', {
      alarmName: failedName,
      alarmDescription:
        'The scan state machine failed or timed out, so this cycle\'s metrics, history or emails may be ' +
        `missing. ${RUNBOOK} PipelineFailed.`,
      metric: new cloudwatch.MathExpression({
        expression: 'FILL(failed, 0) + FILL(timedOut, 0)',
        usingMetrics: {
          failed: stateMachine.metricFailed({ period: hour, statistic: 'Sum' }),
          timedOut: stateMachine.metricTimedOut({ period: hour, statistic: 'Sum' }),
        },
        period: hour,
        label: 'Failed or timed-out executions',
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // Heartbeat: the metrics publisher writes ScanCycleCompleted = 1 at the
    // end of every cycle. If none arrives for scanOverdueHours, scans have
    // stopped or are failing. Missing data is breaching on purpose; this
    // alarm is also red right after the first deploy until a scan finishes.
    const scanOverdue = new cloudwatch.Alarm(this, 'ScanOverdue', {
      alarmName: overdueName,
      alarmDescription:
        `No scan has completed in the last ${config.scanOverdueHours} hours, so the dashboard and alarms ` +
        `may be stale. ${RUNBOOK} ScanOverdue.`,
      metric: new cloudwatch.Metric({
        namespace: NAMESPACE, metricName: 'ScanCycleCompleted', statistic: 'Sum', period: hour,
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      evaluationPeriods: config.scanOverdueHours,
      datapointsToAlarm: config.scanOverdueHours,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });

    // The notification handler publishes NotificationsFailed (0 or 1) once
    // per account, as each account finishes, so one run's datapoints can span
    // several hours. The alarm looks back one scan interval (in hours) and
    // fires on any failure in it, so 0s from accounts that finish later in the
    // run can't clear it. The failure ages out once the next run has started;
    // if that run sends every email, the alarm clears. IGNORE holds the state
    // when no datapoints arrive (for example, a skipped run).
    const notifyWindowHours = Math.min(MAX_ALARM_HOURLY_PERIODS,
      Math.max(1, Math.ceil(config.metricPeriod.toSeconds() / 3600)));
    const notificationsFailed = new cloudwatch.Alarm(this, 'NotificationsFailed', {
      alarmName: notifyName,
      alarmDescription:
        'At least one owner email could not be sent in the latest run. The audit log lists which. ' +
        `${RUNBOOK} NotificationsFailed.`,
      metric: new cloudwatch.Metric({
        namespace: NAMESPACE, metricName: 'NotificationsFailed', statistic: 'Maximum', period: hour,
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: notifyWindowHours,
      datapointsToAlarm: 1,
      treatMissingData: cloudwatch.TreatMissingData.IGNORE,
    });

    // Published by the orchestrator at the start of every scan: alarm stacks
    // left over after the account list shrank, and a failed Email Subscribed
    // lookup. IGNORE holds the latest scan's result between scans.
    const setupCheck = new cloudwatch.Alarm(this, 'SetupCheck', {
      alarmName: setupName,
      alarmDescription:
        'A leftover alarm stack needs deleting, or the Email Subscribed lookup failed in the latest scan. ' +
        `${RUNBOOK} SetupCheck.`,
      metric: new cloudwatch.MathExpression({
        expression: 'leftover + lookup',
        usingMetrics: {
          leftover: new cloudwatch.Metric({ namespace: NAMESPACE, metricName: 'LeftoverStacks', statistic: 'Maximum', period: hour }),
          lookup: new cloudwatch.Metric({ namespace: NAMESPACE, metricName: 'SubscriptionLookupFailed', statistic: 'Maximum', period: hour }),
        },
        period: hour,
        label: 'Leftover stacks + failed subscription lookups',
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.IGNORE,
    });

    this.alarms = [pipelineFailed, scanOverdue, notificationsFailed, setupCheck];

    // Removed-account cleanup was blocked (mass deletion, or no usable
    // accounts.json), failed, or the function itself errored. Each run
    // publishes CleanupBlocked/CleanupFailed; Lambda Errors covers a crash.
    if (props.cleanupFn) {
      this.alarms.push(new cloudwatch.Alarm(this, 'CleanupIssue', {
        alarmName: cleanupName,
        alarmDescription:
          'Removed-account cleanup was blocked or failed, so rows for accounts no longer in cdk.json were ' +
          `not deleted. ${RUNBOOK} CleanupIssue.`,
        metric: new cloudwatch.MathExpression({
          expression: 'FILL(blocked, 0) + FILL(failed, 0) + FILL(errors, 0)',
          usingMetrics: {
            blocked: new cloudwatch.Metric({ namespace: NAMESPACE, metricName: 'CleanupBlocked', statistic: 'Maximum', period: hour }),
            failed: new cloudwatch.Metric({ namespace: NAMESPACE, metricName: 'CleanupFailed', statistic: 'Maximum', period: hour }),
            errors: props.cleanupFn.metricErrors({ period: hour, statistic: 'Sum' }),
          },
          period: hour,
          label: 'Cleanup blocked, failed or errored',
        }),
        threshold: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      }));
    }
    for (const alarm of this.alarms) notifyOperators(alarm, operatorTopic);
  }
}
