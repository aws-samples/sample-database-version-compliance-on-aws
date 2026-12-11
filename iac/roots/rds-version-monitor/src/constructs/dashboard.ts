/**
 * Date: August 29, 2026
 * Summary: CloudWatch dashboard construct. Builds the DBA dashboard:
 *   - an estate-wide time-series LINE graph of database instances by status
 *     (EOL / Major outdated / Minor outdated / Up to date / On extended support);
 *   - a per-engine extended-support line graph;
 *   - three stacked, full-width per-account bar graphs (EOL / Outdated Minor /
 *     Outdated Major) showing one account group at a time, picked from an
 *     "Account group" dropdown (a dashboard pattern variable);
 *   - a custom widget backed by the widget Lambda for per-instance drill-down.
 *   The estate graphs read the estate-total metrics (no AccountId), so they
 *   need no SEARCH and work at any number of accounts. Each bar graph is a
 *   single SEARCH over one account group (at most accountsPerGroup <= 500
 *   series), so dashboard size and SEARCH usage don't grow with the account
 *   count. Lines and bars use FILL(..., REPEAT) so they stay populated across
 *   empty buckets between daily scans.
 * Inputs: DashboardProps (config, widgetFn).
 * Outputs: dashboard (cloudwatch.Dashboard).
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { pipelineAlarmNames } from './pipeline-alarms';
import * as lambda from 'aws-cdk-lib/aws-lambda';

export interface DashboardProps {
  readonly config: AppConfig;
  readonly widgetFn: lambda.Function;
}

const NAMESPACE = 'RDS/VersionCompliance';

export class ComplianceDashboard extends Construct {
  public readonly dashboard: cdk.aws_cloudwatch.Dashboard;

  constructor(scope: Construct, id: string, props: DashboardProps) {
    super(scope, id);
    const cw = cdk.aws_cloudwatch;
    const { config } = props;
    const groups = config.accountGroups;
    // The group the dashboard opens on. Its ID is written into the bar-graph
    // searches; the dropdown swaps it for the selected group's ID.
    const defaultGroup = groups.length > 0 ? groups[0].id : 'Group001';

    // "Account group" dropdown. A pattern variable finds its value (the default
    // group ID, e.g. "Group001") anywhere in the dashboard definition and
    // replaces it with the selected group's ID. Group IDs appear only in the
    // three bar-graph searches, and all have the same width, so no other text
    // matches. Note: people a dashboard is shared with can't change variables,
    // so they always see the default group.
    const variables = [new cw.DashboardVariable({
      id: 'accountGroup',
      type: cw.VariableType.PATTERN,
      inputType: cw.VariableInputType.SELECT,
      value: defaultGroup,
      label: 'Account group',
      values: cw.Values.fromValues(
        ...(groups.length > 0 ? groups : [{ id: defaultGroup, label: 'Group 1' }])
          .map((g) => ({ label: g.label, value: g.id }))
      ),
      defaultValue: cw.DefaultValue.value(defaultGroup),
    })];

    this.dashboard = new cw.Dashboard(this, 'Dashboard', {
      dashboardName: `${config.appName}-${config.envName}-RDS-Version-Compliance-Dashboard`,
      variables,
    });

    // One estate-wide line from an estate-total metric (published by the
    // metrics publisher with no AccountId). FILL(..., REPEAT) carries the last
    // value across empty buckets so the line stays connected between daily
    // scans and across a missed scan. A line still needs >= 2 datapoints in
    // view to appear. Each metric gets its own expression ID within a graph.
    const estateLine = (
      key: string, metricName: string, label: string, dimensionsMap?: Record<string, string>
    ) => new cw.MathExpression({
      expression: `FILL(${key}, REPEAT)`,
      usingMetrics: {
        [key]: new cw.Metric({ namespace: NAMESPACE, metricName, dimensionsMap, statistic: 'Maximum' }),
      },
      label,
    });

    // "Database Instances by Status" plots per-category counts as OVERLAPPING
    // lines. An instance appears on every line for a category it is in (an
    // instance outdated on both minor and major is on both lines), matching
    // the per-account bar graphs, so the lines don't sum to the fleet total.
    // "Up to date" is the count of instances with no problems.
    const statusByCategory = new cw.GraphWidget({
      title: 'Database Instances by Status (estate-wide)',
      left: [
        estateLine('eol', 'EOLDatabaseInstanceCount', 'EOL'),
        estateLine('major', 'OutdatedMajorVersionCount', 'Major version outdated'),
        estateLine('minor', 'OutdatedMinorVersionCount', 'Minor version outdated'),
        estateLine('uptodate', 'StatusUpToDate', 'Up to date'),
        estateLine('extended', 'ExtendedSupportDatabaseInstanceCount', 'On extended support'),
      ],
      // Counted in accounts, not instances, so it gets its own axis. Failed
      // accounts are left out of the lines on the left; this explains a drop.
      right: [estateLine('failed', 'AccountsScanFailed', 'Accounts with failed scans')],
      rightYAxis: { label: 'Accounts', min: 0, showUnits: false },
      width: 24, height: 8,
    });

    // Per-engine extended-support lines, from the estate totals that carry an
    // Engine dimension only. Only open-source engines (MySQL/PostgreSQL and
    // their Aurora variants) are eligible for RDS Extended Support.
    const engineLabels: Record<string, string> = {
      'aurora-postgresql': 'Aurora PostgreSQL',
      'aurora-mysql': 'Aurora MySQL',
      'postgres': 'RDS PostgreSQL',
      'mysql': 'RDS MySQL',
    };
    const extendedSupportByEngine = new cw.GraphWidget({
      title: 'Database Instances on Extended Support by Engine (estate-wide)',
      left: config.extendedSupportEngines.map((engine, i) => estateLine(
        `engine${i}`, 'ExtendedSupportDatabaseInstanceCount',
        engineLabels[engine] ?? engine, { Engine: engine },
      )),
      width: 24, height: 8,
    });

    // Per-account bar graph for the selected account group: one SEARCH
    // returning one series per account in the group. FILL(..., REPEAT) keeps
    // each bar at its last known count when the time window has no scan
    // datapoint. The label shows each series' AccountId.
    const groupBar = (metricName: string, title: string) => new cw.GraphWidget({
      title,
      view: cw.GraphWidgetView.BAR,
      left: [new cw.MathExpression({
        expression:
          `FILL(SEARCH('{${NAMESPACE},AccountGroup,AccountId} MetricName="${metricName}" ` +
          `AccountGroup="${defaultGroup}"', 'Maximum'), REPEAT)`,
        label: "${PROP('Dim.AccountId')}",
      })],
      width: 24, height: 8,
    });

    this.dashboard.addWidgets(
      new cw.TextWidget({
        markdown:
          '# RDS & Aurora Version Compliance\nDBA overview across monitored accounts. ' +
          'The per-account bar graphs show one account group at a time; pick it from ' +
          '**Account group** at the top of the dashboard.',
        width: 24, height: 2,
      })
    );
    // Scanner health, near the top: the estate-wide failed-scan alarm plus the
    // pipeline-health alarms (state machine failed, no scan completed, emails
    // failed, setup problem, cleanup blocked or failed). They live in the Notification and Compute stacks; importing
    // them by their fixed names avoids cross-stack references.
    const prefix = `${config.appName}-${config.envName}`;
    const healthAlarms = [`${prefix}-ScanFailed`, ...pipelineAlarmNames(config)]
      .map((name, i) => cw.Alarm.fromAlarmName(this, `HealthAlarm${i}`, name));
    this.dashboard.addWidgets(new cw.AlarmStatusWidget({
      title: 'Scanner health (red = a scan, the pipeline or an email failed; see README Troubleshooting)',
      alarms: healthAlarms,
      width: 24, height: 3,
    }));
    this.dashboard.addWidgets(statusByCategory);
    this.dashboard.addWidgets(extendedSupportByEngine);
    // Stacked full width so up to accountsPerGroup bars stay readable.
    this.dashboard.addWidgets(groupBar('EOLDatabaseInstanceCount', 'EOL Database Instances (by account)'));
    this.dashboard.addWidgets(groupBar('OutdatedMinorVersionCount', 'Outdated Minor Version (by account)'));
    this.dashboard.addWidgets(groupBar('OutdatedMajorVersionCount', 'Outdated Major Version (by account)'));
    // Custom widget: per-database detail from DynamoDB.
    this.dashboard.addWidgets(
      new cw.CustomWidget({
        functionArn: props.widgetFn.functionArn,
        title: 'Database Instance Detail (from DynamoDB)',
        // Tall enough for the filter bar plus roughly 25 rows before the widget
        // scrolls; users can still resize it on the dashboard.
        width: 24, height: 24,
      })
    );
  }
}
