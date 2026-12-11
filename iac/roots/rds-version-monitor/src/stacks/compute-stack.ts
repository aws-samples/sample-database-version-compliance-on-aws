/**
 * Date: August 29, 2026
 * Summary: ComputeStack — the core monitoring pipeline: Account Scanner,
 *   Metrics Publisher, and the Step Functions orchestration + EventBridge
 *   schedule, plus the pipeline-health alarms. Consumes DataStack resources (compliance/history tables, layer).
 *   The Notification Handler lives in NotificationStack and is passed in so the
 *   state machine can invoke it.
 * Inputs: ComputeStackProps (config, tables, layer, notificationFn).
 * Outputs: Stack exposing scannerFn, scannerRole, metricsFn, stateMachine.
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as sns from 'aws-cdk-lib/aws-sns';
import { AppConfig } from '../utils/config';
import { AccountScanner } from '../constructs/account-scanner';
import { MetricsPublisher } from '../constructs/metrics-publisher';
import { Orchestrator } from '../constructs/orchestrator';
import { AccountsLayer } from '../constructs/accounts-layer';
import { PipelineAlarms } from '../constructs/pipeline-alarms';
import { AccountCleanup } from '../constructs/account-cleanup';

export interface ComputeStackProps extends cdk.StackProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.Table;
  readonly historyTable: dynamodb.Table;
  /** Planned-upgrades table, cleaned up for removed accounts. */
  readonly ackTable: dynamodb.Table;
  readonly versionlibLayer: lambda.LayerVersion;
  readonly notificationFn: lambda.Function;
  /** Alerts topics, read once per scan to record each account's Email Subscribed status. */
  readonly topics: sns.ITopic[];
  /** Operator alerts topic for the pipeline-health alarms (optional). */
  readonly operatorTopic?: sns.ITopic;
}

export class ComputeStack extends cdk.Stack {
  public readonly scannerFn: lambda.Function;
  public readonly scannerRole: iam.Role;
  public readonly metricsFn: lambda.Function;
  public readonly stateMachine: sfn.StateMachine;

  constructor(scope: Construct, id: string, props: ComputeStackProps) {
    super(scope, id, props);

    // accounts.json generated from cdk.json, shared by the orchestrator (scan
    // list) and the metrics publisher (account groups).
    const accounts = new AccountsLayer(this, 'Accounts', { config: props.config });

    const scanner = new AccountScanner(this, 'Scanner', {
      config: props.config,
      complianceTable: props.complianceTable,
      historyTable: props.historyTable,
      versionlibLayer: props.versionlibLayer,
      accountsLayer: accounts.layer,
    });
    this.scannerFn = scanner.fn;
    this.scannerRole = scanner.role;

    const metrics = new MetricsPublisher(this, 'Metrics', {
      config: props.config,
      historyTable: props.historyTable,
      versionlibLayer: props.versionlibLayer,
      accountsLayer: accounts.layer,
    });
    this.metricsFn = metrics.fn;

    const cleanup = new AccountCleanup(this, 'Cleanup', {
      config: props.config,
      complianceTable: props.complianceTable,
      ackTable: props.ackTable,
      versionlibLayer: props.versionlibLayer,
      accountsLayer: accounts.layer,
    });

    const orchestrator = new Orchestrator(this, 'Orchestration', {
      config: props.config,
      scannerFn: this.scannerFn,
      metricsFn: this.metricsFn,
      notificationFn: props.notificationFn,
      topics: props.topics,
      historyTable: props.historyTable,
      cleanupFn: cleanup.fn,
      versionlibLayer: props.versionlibLayer,
      accountsLayer: accounts.layer,
    });
    this.stateMachine = orchestrator.stateMachine;

    new PipelineAlarms(this, 'PipelineAlarms', {
      config: props.config,
      stateMachine: this.stateMachine,
      cleanupFn: cleanup.fn,
      operatorTopic: props.operatorTopic,
    });
    if (props.config.operatorEmails.length === 0) {
      cdk.Annotations.of(this).addWarningV2('rds-version-monitor:noOperatorEmails',
        'operatorEmails is not set in cdk.json, so the pipeline alarms (PipelineFailed, ScanOverdue, ScanFailed, ' +
        'NotificationsFailed, SetupCheck, CleanupIssue) notify no one; they only show on the dashboard. ' +
        'Set operatorEmails to be emailed when the solution itself stops working.');
    }
    if (props.config.scanOverdueWarning) {
      cdk.Annotations.of(this).addWarningV2('rds-version-monitor:scanOverdue', props.config.scanOverdueWarning);
    }

    new cdk.CfnOutput(this, 'StateMachineArn', { value: this.stateMachine.stateMachineArn });
    new cdk.CfnOutput(this, 'ScannerRoleArn', { value: this.scannerRole.roleArn });
  }
}
