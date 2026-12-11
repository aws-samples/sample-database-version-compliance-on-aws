/**
 * Date: October 13, 2026
 * Summary: Builds every stack of the RDS & Aurora Version Monitoring System
 *   into a CDK app: Data, Notification, Compute and Dashboard, with their
 *   cross-stack dependencies wired so `cdk deploy '*'` orders them, plus one
 *   per-account alarm stack per 150 accounts. Shared by the CLI entry point
 *   (app.ts) and the tests, so tests exercise the real wiring.
 * Inputs: a cdk.App and its validated AppConfig.
 * Outputs: the created stacks.
 */

import * as cdk from 'aws-cdk-lib';
import { AppConfig } from './utils/config';
import { DataStack } from './stacks/data-stack';
import { NotificationStack } from './stacks/notification-stack';
import { ComputeStack } from './stacks/compute-stack';
import { DashboardStack } from './stacks/dashboard-stack';
import { AlarmsStack, addAlarmStacks } from './stacks/alarms-stack';

export interface BuiltApp {
  readonly data: DataStack;
  readonly notification: NotificationStack;
  readonly compute: ComputeStack;
  readonly dashboard: DashboardStack;
  readonly alarms: AlarmsStack[];
}

/**
 * Summary: Create all stacks in the monitoring account and Region.
 * Args: app, config.
 * Returns: BuiltApp.
 */
export function buildApp(app: cdk.App, config: AppConfig): BuiltApp {
  const env: cdk.Environment = { account: config.monitoringAccountId, region: config.region };
  cdk.Tags.of(app).add('App', config.appName);
  cdk.Tags.of(app).add('Env', config.envName);
  const prefix = `${config.appName}-${config.envName}`;

  // DataStack first (no dependencies): tables + versionlib layer.
  const data = new DataStack(app, `${prefix}-Data`, { config, env });

  // NotificationStack: alerts topics, subscription reconciler, handler,
  // ScanFailed alarm. Needs the data tables.
  const notification = new NotificationStack(app, `${prefix}-Notification`, {
    config,
    env,
    complianceTable: data.complianceTable,
    ackTable: data.ackTable,
    historyTable: data.historyTable,
    versionlibLayer: data.versionlibLayer,
  });

  // ComputeStack: scanner, metrics, cleanup, Step Functions, pipeline alarms.
  // Needs the data tables and the notification handler (each account's
  // child workflow invokes it).
  const compute = new ComputeStack(app, `${prefix}-Compute`, {
    config,
    env,
    complianceTable: data.complianceTable,
    historyTable: data.historyTable,
    ackTable: data.ackTable,
    versionlibLayer: data.versionlibLayer,
    notificationFn: notification.notificationFn,
    topics: notification.topics,
    operatorTopic: notification.operatorTopic,
  });
  compute.addStackDependency(notification);

  // DashboardStack: dashboard + widget. Needs the compliance table, the Ack
  // table for planned upgrades, and the history table for the failed-scan banner.
  const dashboard = new DashboardStack(app, `${prefix}-Dashboard`, {
    config,
    env,
    complianceTable: data.complianceTable,
    ackTable: data.ackTable,
    historyTable: data.historyTable,
    versionlibLayer: data.versionlibLayer,
  });

  // Per-account alarms: one stack per 150 accounts (<prefix>-Alarms-001, ...),
  // created from cdk.json so the app scales without code edits.
  const alarms = addAlarmStacks(app, config, env, prefix);

  return { data, notification, compute, dashboard, alarms };
}
