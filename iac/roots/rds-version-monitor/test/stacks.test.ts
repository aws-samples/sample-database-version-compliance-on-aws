/**
 * Date: August 29, 2026
 * Summary: Synthesis tests for the four stacks. Asserts key resources exist with
 *   the expected security-relevant properties (encryption, retention, alarms,
 *   filter policies, least-privilege markers) using aws-cdk-lib assertions.
 * Inputs: None.
 * Outputs: Jest test results.
 */

import { Template, Match } from 'aws-cdk-lib/assertions';
import { makeApp } from './helpers';
import { DataStack } from '../src/stacks/data-stack';
import { NotificationStack } from '../src/stacks/notification-stack';
import { ComputeStack } from '../src/stacks/compute-stack';
import { DashboardStack } from '../src/stacks/dashboard-stack';
import { addAlarmStacks } from '../src/stacks/alarms-stack';

function synthAll(overrides: Record<string, unknown> = {}) {
  const { app, config } = makeApp(overrides);
  const env = { account: config.monitoringAccountId, region: config.region };
  const data = new DataStack(app, 'Data', { config, env });
  const notification = new NotificationStack(app, 'Notification', {
    config, env,
    complianceTable: data.complianceTable,
    ackTable: data.ackTable,
    historyTable: data.historyTable,
    versionlibLayer: data.versionlibLayer,
  });
  const compute = new ComputeStack(app, 'Compute', {
    config, env,
    complianceTable: data.complianceTable,
    historyTable: data.historyTable,
    ackTable: data.ackTable,
    versionlibLayer: data.versionlibLayer,
    notificationFn: notification.notificationFn,
    topics: notification.topics,
    operatorTopic: notification.operatorTopic,
  });
  const dashboard = new DashboardStack(app, 'Dashboard', {
    config, env,
    complianceTable: data.complianceTable,
    ackTable: data.ackTable,
    historyTable: data.historyTable,
    versionlibLayer: data.versionlibLayer,
  });
  const alarmStacks = addAlarmStacks(app, config, env, 'App');
  return {
    data: Template.fromStack(data),
    notification: Template.fromStack(notification),
    compute: Template.fromStack(compute),
    dashboard: Template.fromStack(dashboard),
    alarms: alarmStacks.map((s) => Template.fromStack(s)),
  };
}

/** The state machine's ASL definition as a string, with CloudFormation tokens dropped. */
function stateMachineDefinition(t: Template): string {
  const sm = Object.values(t.findResources('AWS::StepFunctions::StateMachine'))[0] as any;
  const def = sm.Properties.DefinitionString;
  if (typeof def === 'string') return def;
  return (def['Fn::Join'][1] as unknown[]).filter((p) => typeof p === 'string').join('');
}

/** All states, including those inside Map iterators and Parallel branches, keyed by name. */
function allStates(d: any): Record<string, any> {
  const out: Record<string, any> = { ...d.States };
  for (const s of Object.values(d.States) as any[]) {
    const inner = [s.Iterator, s.ItemProcessor, ...(s.Branches ?? [])].filter(Boolean);
    for (const i of inner) Object.assign(out, allStates(i));
  }
  return out;
}

describe('DataStack', () => {
  const t = synthAll().data;
  test('creates 3 DynamoDB tables with SSE + on-demand', () => {
    t.resourceCountIs('AWS::DynamoDB::Table', 3);
    t.hasResourceProperties('AWS::DynamoDB::Table', {
      BillingMode: 'PAY_PER_REQUEST',
      SSESpecification: { SSEEnabled: true },
    });
  });
  test('creates the versionlib Lambda layer', () => {
    t.resourceCountIs('AWS::Lambda::LayerVersion', 1);
  });
  test('every table is retained on stack delete and has deletion protection', () => {
    const tables = Object.values(t.findResources('AWS::DynamoDB::Table')) as any[];
    expect(tables.length).toBe(3);
    for (const table of tables) {
      expect(table.DeletionPolicy).toBe('Retain');
      expect(table.Properties.DeletionProtectionEnabled).toBe(true);
    }
  });
});

describe('ComputeStack', () => {
  const t = synthAll().compute;
  test('creates scanner, metrics, orchestrator Lambdas (python3.14)', () => {
    t.hasResourceProperties('AWS::Lambda::Function', { Runtime: 'python3.14' });
  });
  test('creates a Step Functions state machine', () => {
    t.resourceCountIs('AWS::StepFunctions::StateMachine', 1);
  });
  test('creates the EventBridge schedule rule', () => {
    t.hasResourceProperties('AWS::Events::Rule', { ScheduleExpression: 'rate(1 day)' });
  });
  test('scanner role grants per-account sts:AssumeRole in a managed policy (no wildcard)', () => {
    t.resourceCountIs('AWS::IAM::ManagedPolicy', 1);
    t.hasResourceProperties('AWS::IAM::ManagedPolicy', {
      PolicyDocument: {
        Statement: [
          Match.objectLike({
            Action: 'sts:AssumeRole',
            Resource: [
              'arn:aws:iam::222222222222:role/RDSVersionMonitoringRole',
              'arn:aws:iam::333333333333:role/RDSVersionMonitoringRole',
            ],
          }),
        ],
      },
    });
    // The orchestrator (sharing this role) can read subscriptions on the alerts
    // topic only, to record Email Subscribed once per scan.
    const statements = (Object.values(t.findResources('AWS::IAM::Policy')) as any[])
      .flatMap((p) => p.Properties.PolicyDocument.Statement);
    const snsStmt = statements.filter((s: any) =>
      ([] as string[]).concat(s.Action).some((a) => a.startsWith('sns:')));
    expect(snsStmt).toHaveLength(1);
    expect(([] as string[]).concat(snsStmt[0].Action).sort())
      .toEqual(['sns:GetSubscriptionAttributes', 'sns:ListSubscriptionsByTopic']);
    expect(snsStmt[0].Resource).not.toBe('*');
    // The grants are no longer in the role's inline policy.
    const inline = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    const inlineActions = inline.flatMap((p) => p.Properties.PolicyDocument.Statement)
      .flatMap((s: any) => ([] as string[]).concat(s.Action));
    expect(inlineActions).not.toContain('sts:AssumeRole');
  });
});

/**
 * Synthesize only the Compute stack for a large account list. The Notification
 * stack is built from a 2-account copy of the config, because at this scale it
 * would exceed CloudFormation's 500-resources-per-stack limit (handled
 * separately by splitting notification stacks).
 */
function synthComputeOnly(targetAccounts: unknown[]) {
  const { app, config } = makeApp({ targetAccounts });
  const env = { account: config.monitoringAccountId, region: config.region };
  const small = { ...config, targetAccounts: config.targetAccounts.slice(0, 2) };
  const data = new DataStack(app, 'Data', { config, env });
  const notification = new NotificationStack(app, 'Notification', {
    config: small, env,
    complianceTable: data.complianceTable,
    ackTable: data.ackTable,
    historyTable: data.historyTable,
    versionlibLayer: data.versionlibLayer,
  });
  const compute = new ComputeStack(app, 'Compute', {
    config, env,
    complianceTable: data.complianceTable,
    historyTable: data.historyTable,
    ackTable: data.ackTable,
    versionlibLayer: data.versionlibLayer,
    notificationFn: notification.notificationFn,
    topics: notification.topics,
  });
  return Template.fromStack(compute);
}

const accounts = (n: number, start: number) => Array.from({ length: n }, (_, i) => ({
  accountId: String(start + i),
  ownerEmails: [`owner${i}@example.com`],
}));

describe('ComputeStack at large scale', () => {
  const t = synthComputeOnly(accounts(800, 200000000000));
  const policies = Object.values(t.findResources('AWS::IAM::ManagedPolicy')) as any[];

  test('800 accounts split into managed policies that each fit the 6,144-character limit', () => {
    expect(policies.length).toBeGreaterThan(1);
    expect(policies.length).toBeLessThanOrEqual(19);
    for (const p of policies) {
      const size = JSON.stringify(p.Properties.PolicyDocument).replace(/\s/g, '').length;
      expect(size).toBeLessThanOrEqual(6144);
    }
    const arns = policies.flatMap((p) => p.Properties.PolicyDocument.Statement[0].Resource);
    expect(new Set(arns).size).toBe(800);
  });

  test('scanner role has no IAM read permissions (scan list comes from cdk.json)', () => {
    const inline = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    const actions = inline.flatMap((p) => p.Properties.PolicyDocument.Statement)
      .flatMap((s: any) => ([] as string[]).concat(s.Action));
    expect(actions.filter((a) => a.startsWith('iam:'))).toEqual([]);
  });

  test('orchestrator reads the account list from the accounts layer', () => {
    t.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: Match.stringLikeRegexp('-orchestrator$'),
      Environment: { Variables: Match.objectLike({ ACCOUNTS_FILE: '/opt/accounts.json' }) },
      Layers: Match.arrayWith([Match.objectLike({ Ref: Match.stringLikeRegexp('AccountsLayer') })]),
    });
  });

  test('too many accounts for the managed-policy quota fails at synth with a clear message', () => {
    expect(() => synthComputeOnly(accounts(2500, 300000000000))).toThrow(/managedPoliciesPerRoleQuota/);
  });
});

describe('NotificationStack', () => {
  const t = synthAll().notification;
  test('creates the SNS topic', () => {
    t.resourceCountIs('AWS::SNS::Topic', 1);
  });
  test('owner subscriptions are reconciled at deploy time, not CloudFormation resources', () => {
    t.resourceCountIs('AWS::SNS::Subscription', 0);
    t.hasResourceProperties('Custom::OwnerEmailSubscriptions', {
      TopicArns: [Match.objectLike({ Ref: Match.stringLikeRegexp('^Topic[0-9A-F]{8}$') })],
      OwnersHash: Match.stringLikeRegexp('^[0-9a-f]{64}$'),
    });
  });
  test('the reconciler runs on every deploy, even when the owner list is unchanged', () => {
    const deployedAt = (tpl: Template) =>
      (Object.values(tpl.findResources('Custom::OwnerEmailSubscriptions')) as any[])[0].Properties.DeployedAt;
    const first = deployedAt(synthAll().notification);
    const later = new Date(Date.parse(first) + 1000);
    jest.useFakeTimers({ now: later });
    try {
      expect(deployedAt(synthAll().notification)).toBe(later.toISOString());
    } finally {
      jest.useRealTimers();
    }
  });
  test('creates 3 alarms per account (EOL / Outdated Minor / Outdated Major) in the shard stack', () => {
    // 2 target accounts x 3 alarms = 6 in shard 1; the Notification stack keeps only ScanFailed.
    const [shard] = synthAll().alarms;
    shard.resourceCountIs('AWS::CloudWatch::Alarm', 6);
    t.resourceCountIs('AWS::CloudWatch::Alarm', 1);
  });
  test('alarms are named for what they detect, with their shard', () => {
    const [shard] = synthAll().alarms;
    shard.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'rds-version-monitor-test-A001-EOL-222222222222',
    });
    shard.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'rds-version-monitor-test-A001-OutdatedMajorVersion-222222222222',
    });
    shard.hasResourceProperties('AWS::CloudWatch::Alarm', {
      MetricName: 'OutdatedMajorVersionCount',
    });
  });
  test('alarms fire at >= threshold 1 (first offending database)', () => {
    synthAll().alarms[0].hasResourceProperties('AWS::CloudWatch::Alarm', {
      ComparisonOperator: 'GreaterThanOrEqualToThreshold',
      Threshold: 1,
    });
  });
});

describe('Owners file (desired subscriptions)', () => {
  const { buildOwnersFile, topicCount } = require('../src/constructs/sns-topic');
  const cfg = (targetAccounts: unknown) => makeApp({ targetAccounts }).config;

  test('one entry per distinct email, lower-cased, covering all its accounts', () => {
    const file = buildOwnersFile(cfg([
      { accountId: '222222222222', ownerEmails: ['Shared@Example.com', 'a@example.com'] },
      { accountId: '333333333333', ownerEmails: ['shared@example.com'] },
    ]));
    expect(file.owners).toEqual([
      { email: 'shared@example.com', accounts: ['222222222222', '333333333333'] },
      { email: 'a@example.com', accounts: ['222222222222'] },
    ]);
  });

  test('an owner covering more than 150 accounts fails synth with the owner named', () => {
    const accounts = Array.from({ length: 151 }, (_, i) => ({
      accountId: String(i + 1).padStart(12, '0'), ownerEmails: ['big@example.com'] }));
    expect(() => buildOwnersFile(cfg(accounts))).toThrow(/big@example.com covers 151 accounts/);
  });

  test('one topic per 180 owners, at least one', () => {
    expect([0, 1, 180, 181, 2000].map(topicCount)).toEqual([1, 1, 1, 2, 12]);
  });
});

describe('DashboardStack', () => {
  const t = synthAll().dashboard;
  test('creates the dashboard and widget Lambda', () => {
    t.resourceCountIs('AWS::CloudWatch::Dashboard', 1);
    t.hasResourceProperties('AWS::Lambda::Function', { Runtime: 'python3.14' });
  });
  test('widget can write planned upgrades only to the Ack table, and only Put/Delete', () => {
    const policies = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    const statements = policies.flatMap((p) => p.Properties.PolicyDocument.Statement);
    const writes = statements.filter((s: any) => {
      const actions = ([] as string[]).concat(s.Action);
      return actions.some((a) => /dynamodb:(PutItem|DeleteItem|UpdateItem|BatchWriteItem)/.test(a));
    });
    expect(writes).toHaveLength(1);
    expect(([] as string[]).concat(writes[0].Action).sort())
      .toEqual(['dynamodb:DeleteItem', 'dynamodb:PutItem']);
    expect(JSON.stringify(writes[0].Resource)).toContain('AckTable');
    expect(JSON.stringify(writes[0].Resource)).not.toContain('ComplianceTable');
  });
  test('widget no longer calls SNS (Email Subscribed is read from DynamoDB)', () => {
    const policies = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    const actions = policies.flatMap((p) => p.Properties.PolicyDocument.Statement)
      .flatMap((s: any) => ([] as string[]).concat(s.Action));
    expect(actions.some((a: string) => a.startsWith('sns:'))).toBe(false);
  });
  test('dashboard has the estate-wide stacked status graph and count bars', () => {
    const dash = Object.values(t.findResources('AWS::CloudWatch::Dashboard'))[0] as any;
    const bodyStr = JSON.stringify(dash.Properties.DashboardBody);
    expect(bodyStr).toContain('Database Instances by Status (estate-wide)');
    // Option A: the status graph plots OVERLAPPING per-category counts using the
    // independent problem-count metrics (a DB outdated on both minor and major
    // shows on both lines), NOT the old mutually-exclusive buckets. So the
    // exclusive Minor-only / Major-only / Minor&Major status metrics are gone
    // from this graph, replaced by the independent counts.
    expect(bodyStr).not.toContain('StatusMinorAndMajor');
    expect(bodyStr).not.toContain('StatusMinorOnly');
    expect(bodyStr).not.toContain('StatusMajorOnly');
    expect(bodyStr).toContain('EOLDatabaseInstanceCount');
    expect(bodyStr).toContain('OutdatedMinorVersionCount');
    expect(bodyStr).toContain('OutdatedMajorVersionCount');
    expect(bodyStr).toContain('StatusUpToDate');   // up-to-date remains a genuine standalone count
    expect(bodyStr).toContain('Outdated Major Version (by account)');
    expect(bodyStr).not.toContain('Compliance %');       // compliance removed
  });
  test('extended-support is an overlay line on the status graph (no standalone estate widget)', () => {
    const dash = Object.values(t.findResources('AWS::CloudWatch::Dashboard'))[0] as any;
    const bodyStr = JSON.stringify(dash.Properties.DashboardBody);
    // The estate-wide extended-support count is now a line on the status graph,
    // labelled "On extended support" — not its own widget.
    expect(bodyStr).toContain('On extended support');
    expect(bodyStr).toContain('ExtendedSupportDatabaseInstanceCount');
    // The standalone estate-wide extended-support widget was removed.
    expect(bodyStr).not.toContain('Databases on Extended Support (estate-wide)');
  });
  test('dashboard keeps the per-engine extended-support graph', () => {
    const dash = Object.values(t.findResources('AWS::CloudWatch::Dashboard'))[0] as any;
    const bodyStr = JSON.stringify(dash.Properties.DashboardBody);
    // Per-engine extended-support graph with the (AccountId, Engine) SEARCH.
    expect(bodyStr).toContain('Database Instances on Extended Support by Engine (estate-wide)');
    expect(bodyStr).toContain('Aurora PostgreSQL');
    expect(bodyStr).toContain('Aurora MySQL');
    // Per-engine lines read the Engine-only estate totals for each eligible engine.
    expect(bodyStr).toContain('aurora-postgresql');
    expect(bodyStr).toContain('aurora-mysql');
  });
});

/** Parse the synthesized dashboard body (an Fn::Join of strings and tokens). */
function dashboardBody(t: Template): any {
  const dash = Object.values(t.findResources('AWS::CloudWatch::Dashboard'))[0] as any;
  const body = dash.Properties.DashboardBody;
  const text = typeof body === 'string' ? body
    : body['Fn::Join'][1].map((p: any) => (typeof p === 'string' ? p : 'TOKEN')).join('');
  return JSON.parse(text);
}

function graphExpressions(widget: any): string[] {
  return (widget.properties.metrics ?? []).flatMap((row: any[]) =>
    row.filter((x) => x && typeof x === 'object' && x.expression).map((x) => x.expression));
}

describe('Dashboard account groups', () => {
  // Small numbers keep the Notification stack (3 alarms per account) under
  // CloudFormation's 500-resource limit; grouping works the same at any size.
  const ids = Array.from({ length: 5 }, (_, i) => ({
    accountId: String(400000000000 + i), ownerEmails: [`o${i}@example.com`],
  }));
  const body = dashboardBody(synthAll({ targetAccounts: ids, accountsPerGroup: 2 }).dashboard);
  const titled = (s: string) => body.widgets.find((w: any) => w.properties?.title === s);

  test('dropdown lists one value per group and opens on Group001', () => {
    expect(body.variables).toHaveLength(1);
    const v = body.variables[0];
    expect(v.type).toBe('pattern');
    expect(v.pattern).toBe('Group001');
    expect(v.values.map((x: any) => x.value)).toEqual(['Group001', 'Group002', 'Group003']);
    expect(v.values[2].label).toBe('Group 3 (accounts 5-5)');
  });

  test('each bar graph is one full-width SEARCH over the selected group', () => {
    for (const title of ['EOL Database Instances (by account)',
      'Outdated Minor Version (by account)', 'Outdated Major Version (by account)']) {
      const w = titled(title);
      expect(w.width).toBe(24);
      const exprs = graphExpressions(w);
      expect(exprs).toHaveLength(1);
      expect(exprs[0]).toContain('AccountGroup="Group001"');
    }
  });

  test('estate graphs use no SEARCH, so they work at any account count', () => {
    for (const title of ['Database Instances by Status (estate-wide)',
      'Database Instances on Extended Support by Engine (estate-wide)']) {
      expect(graphExpressions(titled(title)).every((e) => !e.includes('SEARCH'))).toBe(true);
    }
  });

  test('the group ID appears only in the bar-graph searches', () => {
    const widgetsText = JSON.stringify(body.widgets);
    expect(widgetsText.split('Group001').length - 1).toBe(3);
  });
});

describe('Account group config', () => {
  test('accountsPerGroup defaults to 100 and is validated', () => {
    expect(makeApp().config.accountsPerGroup).toBe(100);
    expect(() => makeApp({ accountsPerGroup: 0 }).config).toThrow(/accountsPerGroup/);
    expect(() => makeApp({ accountsPerGroup: 501 }).config).toThrow(/accountsPerGroup/);
    expect(() => makeApp({ accountsPerGroup: 2.5 }).config).toThrow(/accountsPerGroup/);
  });

  test('groups are consecutive runs in cdk.json order with same-width IDs', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { assignAccountGroups } = require('../src/utils/account-groups');
    const groups = assignAccountGroups(['a', 'b', 'c', 'b', 'd', 'e'], 2);
    expect(groups.map((g: any) => [g.id, g.accountIds])).toEqual([
      ['Group001', ['a', 'b']], ['Group002', ['c', 'd']], ['Group003', ['e']],
    ]);
    const many = assignAccountGroups(Array.from({ length: 1200 }, (_, i) => `x${i}`), 1);
    expect(many[0].id).toBe('Group0001');
    expect(many[1199].id).toBe('Group1200');
  });

  test('alarms use the same AccountId + AccountGroup dimensions as the metrics', () => {
    const [t] = synthAll({ accountsPerGroup: 1 }).alarms;
    t.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: Match.stringLikeRegexp('-EOL-333333333333$'),
      Dimensions: [
        { Name: 'AccountGroup', Value: 'Group002' },
        { Name: 'AccountId', Value: '333333333333' },
      ],
    });
  });
});

describe('accounts.json (generated from cdk.json)', () => {
  test('keeps cdk.json order, carries group and regions, and omits owner emails', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { buildAccountsFile } = require('../src/constructs/accounts-layer');
    const { config } = makeApp({
      accountsPerGroup: 1,
      targetAccounts: [
        { accountId: '333333333333', ownerEmails: ['a@example.com'] },
        { accountId: '222222222222', regions: ['us-west-2'], ownerEmails: ['b@example.com'] },
      ],
    });
    expect(buildAccountsFile(config)).toEqual({
      accounts: [
        { accountId: '333333333333', group: 'Group001' },
        { accountId: '222222222222', group: 'Group002', regions: ['us-west-2'] },
      ],
    });
  });
});

describe('Least privilege: each Lambda role has only the actions its code calls', () => {
  const all = synthAll();

  /** Statements in the inline policies attached to the role whose logical ID matches. */
  function statementsFor(t: Template, rolePattern: RegExp): any[] {
    return (Object.values(t.findResources('AWS::IAM::Policy')) as any[])
      .filter((p) => JSON.stringify(p.Properties.Roles).match(rolePattern))
      .flatMap((p) => p.Properties.PolicyDocument.Statement);
  }

  /** What each function's role gets for writing to its own log group. */
  const OWN_LOGS = ['logs:CreateLogStream', 'logs:PutLogEvents'];

  /** Actions in the inline policies attached to the role whose logical ID matches. */
  function roleActions(t: Template, rolePattern: RegExp): string[] {
    const policies = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    return policies
      .filter((p) => JSON.stringify(p.Properties.Roles).match(rolePattern))
      .flatMap((p) => p.Properties.PolicyDocument.Statement)
      .flatMap((s: any) => ([] as string[]).concat(s.Action))
      .sort();
  }

  test('orchestrator: SNS subscription reads, setup checks, and PutItem on the run lock only', () => {
    expect(roleActions(all.compute, /OrchestrationRole/)).toEqual([
      'cloudformation:ListStacks', 'cloudwatch:PutMetricData', 'dynamodb:PutItem',
      ...OWN_LOGS, 'sns:GetSubscriptionAttributes', 'sns:ListSubscriptionsByTopic']);
    const stmt = statementsFor(all.compute, /OrchestrationRole/).find((x: any) => x.Action === 'dynamodb:PutItem');
    expect(stmt.Condition).toEqual({ 'ForAllValues:StringEquals': { 'dynamodb:LeadingKeys': ['_run_lock'] } });
  });

  test('scanner: compliance-table writes, plus PutItem on history with internal rows denied', () => {
    expect(roleActions(all.compute, /ScannerRole/)).toEqual([
      'dynamodb:BatchWriteItem', 'dynamodb:PutItem', 'dynamodb:PutItem', 'dynamodb:Query', ...OWN_LOGS]);
    const deny = statementsFor(all.compute, /ScannerRole/).find((x: any) => x.Effect === 'Deny');
    expect(deny.Action).toBe('dynamodb:PutItem');
    expect(deny.Condition).toEqual({ 'ForAnyValue:StringLike': { 'dynamodb:LeadingKeys': ['_*'] } });
  });

  test('metrics publisher: PutMetricData + BatchGetItem/BatchWriteItem on history only', () => {
    expect(roleActions(all.compute, /MetricsFunctionServiceRole/)).toEqual([
      'cloudwatch:PutMetricData', 'dynamodb:BatchGetItem', 'dynamodb:BatchWriteItem', ...OWN_LOGS]);
  });

  test('notification handler: Query on compliance/ack, Get/Update on history with internal rows denied', () => {
    const actions = roleActions(all.notification, /HandlerFunctionServiceRole/);
    expect(actions.filter((a) => a.startsWith('dynamodb:'))).toEqual([
      'dynamodb:GetItem', 'dynamodb:GetItem', 'dynamodb:Query', 'dynamodb:UpdateItem', 'dynamodb:UpdateItem']);
    expect(actions).not.toContain('cloudwatch:DescribeAlarms');
    const deny = statementsFor(all.notification, /HandlerFunctionServiceRole/).find((x: any) => x.Effect === 'Deny');
    expect(deny.Condition).toEqual({ 'ForAnyValue:StringLike': { 'dynamodb:LeadingKeys': ['_*'] } });
  });

  test('widget: Scan on both tables, Query on compliance, Put/Delete on Ack, GetItem on history', () => {
    expect(roleActions(all.dashboard, /WidgetFunctionServiceRole/)).toEqual([
      'dynamodb:DeleteItem', 'dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:Query', 'dynamodb:Scan',
      ...OWN_LOGS]);
  });

  test('every function of ours logs only to its own log group, with no AWS managed policy', () => {
    let checked = 0;
    for (const t of [all.compute, all.notification, all.dashboard]) {
      const functions = Object.entries(t.findResources('AWS::Lambda::Function'))
        .filter(([id]) => !id.includes('Provider')); // CDK Provider framework internals
      for (const [id, fn] of functions as Array<[string, any]>) {
        const roleId = fn.Properties.Role['Fn::GetAtt'][0];
        const logGroupId = fn.Properties.LoggingConfig?.LogGroup?.Ref;
        expect([id, logGroupId]).toEqual([id, expect.any(String)]);
        expect([id, t.toJSON().Resources[roleId].Properties.ManagedPolicyArns]).toEqual([id, undefined]);
        const logStatements = statementsFor(t, new RegExp(`"${roleId}"`))
          .filter((s: any) => ([] as string[]).concat(s.Action).includes('logs:PutLogEvents'));
        expect(logStatements.length).toBeGreaterThan(0);
        // The notification handler also writes its audit trail to a second, dedicated log group.
        const allowed = id.startsWith('HandlerFunction') ? `(${logGroupId}|HandlerAuditLog)` : logGroupId;
        for (const s of logStatements) {
          for (const r of [].concat(s.Resource)) {
            expect([id, JSON.stringify(r)]).toEqual([id, expect.stringMatching(new RegExp(`"${allowed}[0-9A-F]*"`))]);
          }
        }
        checked++;
      }
    }
    expect(checked).toBe(8);
  });

  /** The Deny statement of an AWS::Lambda::ResourcePolicy, checked for shape. */
  function denyStatement(p: any): any {
    const [stmt] = p.Properties.PolicyDocument.Statement;
    expect(stmt).toEqual(expect.objectContaining({
      Effect: 'Deny', Principal: '*', Action: ['lambda:InvokeFunction', 'lambda:InvokeAsync'],
    }));
    // The unqualified function ARN plus every qualified form (<arn>:*), so
    // an invoke with --qualifier '$LATEST' is denied too.
    expect(stmt.Resource).toHaveLength(2);
    expect(stmt.Resource[0]).toEqual(p.Properties.ResourceArn);
    expect(JSON.stringify(stmt.Resource[1])).toContain(':*');
    expect(JSON.stringify(stmt.Resource[1])).toContain(JSON.stringify(p.Properties.ResourceArn));
    return stmt;
  }

  test('only the scan state machine can invoke the functions it runs', () => {
    // The four Compute functions: the policy is in the Compute stack.
    const t = all.compute;
    const policies = Object.values(t.findResources('AWS::Lambda::ResourcePolicy')) as any[];
    expect(policies.length).toBe(4);
    const roleId = Object.keys(t.findResources('AWS::IAM::Role'))
      .find((id) => id.startsWith('OrchestrationStateMachineRole'))!;
    const targets = policies.map((p) => JSON.stringify(p.Properties.ResourceArn));
    for (const fn of ['OrchestrationFunction', 'ScannerFunction', 'MetricsFunction', 'CleanupFunction']) {
      expect(targets.some((a) => a.includes(fn))).toBe(true);
    }
    for (const p of policies) {
      expect(denyStatement(p).Condition)
        .toEqual({ ArnNotEquals: { 'aws:PrincipalArn': { 'Fn::GetAtt': [roleId, 'Arn'] } } });
    }
    // AWS advises not to combine these with AWS::Lambda::Permission resources.
    for (const stack of [all.compute, all.notification]) {
      expect(Object.keys(stack.findResources('AWS::Lambda::Permission'))).toEqual([]);
    }
  });

  test('the state machine role has a fixed name, so other stacks can name it', () => {
    all.compute.hasResourceProperties('AWS::IAM::Role', {
      RoleName: 'rds-version-monitor-test-state-machine',
      AssumeRolePolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
        Principal: { Service: 'states.amazonaws.com' } })]) },
    });
  });

  test('the notification handler\'s policy is in its own stack, with no reference to Compute', () => {
    // In the same stack as the function, so the handler never exists without
    // it (first deploy, a failed Compute deploy, or a Compute-only destroy).
    const policies = Object.values(all.notification.findResources('AWS::Lambda::ResourcePolicy')) as any[];
    expect(policies.length).toBe(1);
    const [p] = policies;
    expect(p.Properties.ResourceArn).toEqual({ 'Fn::GetAtt': [expect.stringMatching(/^HandlerFunction/), 'Arn'] });
    const condition = JSON.stringify(denyStatement(p).Condition);
    expect(condition).toContain(':role/rds-version-monitor-test-state-machine');
    // No import from the Compute stack (which already depends on this one).
    expect(JSON.stringify(all.notification.toJSON())).not.toMatch(/"Compute:|"StackName":"Compute"/);
  });

  test('the notification audit log group is named after appName and envName', () => {
    const names = (t: any) => Object.values(t.findResources('AWS::Logs::LogGroup'))
      .map((r: any) => r.Properties.LogGroupName);
    expect(names(all.notification)).toContain('/rds-version-monitor/test/notification-audit');
    expect(names(synthAll({ appName: 'other-app' }).notification)).toContain('/other-app/test/notification-audit');
  });

  test('the widget log, the record of plan saves and removals, is kept 90 days', () => {
    const groups = Object.values(all.dashboard.findResources('AWS::Logs::LogGroup')) as any[];
    const widget = groups.find((g) => g.Properties.LogGroupName === '/aws/lambda/rds-version-monitor-test-widget');
    expect(widget.Properties.RetentionInDays).toBe(90);
  });

  test('the dashboard widget is not restricted (viewers invoke it directly)', () => {
    const arns = JSON.stringify([all.compute, all.notification, all.dashboard]
      .map((t) => Object.values(t.findResources('AWS::Lambda::ResourcePolicy'))));
    expect(arns).not.toContain('Widget');
  });

  test('widget has 1 GB of memory and the account list', () => {
    all.dashboard.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: 'rds-version-monitor-test-widget',
      MemorySize: 1024,
      Environment: { Variables: Match.objectLike({ ACCOUNTS_FILE: '/opt/accounts.json' }) },
    });
  });
});

describe('Failed scans are reported, not shown as clean', () => {
  const all = synthAll();

  test('per-account alarms keep their last state when an account has no data', () => {
    const alarms = Object.values(all.alarms[0].findResources('AWS::CloudWatch::Alarm')) as any[];
    const perAccount = alarms.filter((a) => (a.Properties.Dimensions ?? []).length > 0);
    expect(perAccount.length).toBe(6);
    expect(perAccount.every((a) => a.Properties.TreatMissingData === 'ignore')).toBe(true);
  });

  test('dashboard shows the failed-scan alarm near the top', () => {
    const body = dashboardBody(all.dashboard);
    const idx = body.widgets.findIndex((w: any) => w.type === 'alarm');
    expect(idx).toBe(1); // right after the title text
    expect(JSON.stringify(body.widgets[idx].properties.alarms)).toContain(':alarm:rds-version-monitor-test-ScanFailed');
  });

  test('alarms have no actions (the notification handler sends the emails)', () => {
    const alarms = [all.notification, ...all.alarms]
      .flatMap((t) => Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[]);
    expect(alarms.length).toBe(7);
    expect(alarms.every((a) => !a.Properties.AlarmActions)).toBe(true);
  });

  test('one estate-wide failed-scan alarm, with no per-account dimensions', () => {
    all.notification.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: Match.stringLikeRegexp('-ScanFailed$'),
      MetricName: 'AccountsScanFailed',
      Threshold: 1,
      Dimensions: Match.absent(),
    });
  });

  test('the catch step records the account as a failed scan with no counts', () => {
    const states = allStates(JSON.parse(stateMachineDefinition(all.compute)));
    const record = states.RecordScanError;
    expect(record.Resource).toContain(':dynamodb:putItem');
    expect(Object.keys(record.Parameters.Item).sort()).toEqual(
      ['AccountId', 'CycleTimestamp', 'ScanErrorInfo', 'ScanFailed', 'ttl']);
    expect(states.ScanAccount.Catch[0].Next).toBe('RecordScanError');
  });
});

describe('Scanner role name (trusted by the target accounts)', () => {
  test('has the fixed name <appName>-<envName>-scanner', () => {
    synthAll().compute.hasResourceProperties('AWS::IAM::Role', {
      RoleName: 'rds-version-monitor-test-scanner',
    });
  });
});

describe('ARN partition follows the deploy region', () => {
  test('partitionForRegion maps commercial, GovCloud and China regions', () => {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const { partitionForRegion } = require('../src/constructs/account-scanner');
    expect(partitionForRegion('us-east-1')).toBe('aws');
    expect(partitionForRegion('us-gov-west-1')).toBe('aws-us-gov');
    expect(partitionForRegion('cn-north-1')).toBe('aws-cn');
  });

  test('a GovCloud deploy grants aws-us-gov role ARNs', () => {
    const t = synthAll({ region: 'us-gov-west-1' }).compute;
    const policy = Object.values(t.findResources('AWS::IAM::ManagedPolicy'))[0] as any;
    expect(policy.Properties.PolicyDocument.Statement[0].Resource).toContain(
      'arn:aws-us-gov:iam::222222222222:role/RDSVersionMonitoringRole');
  });
});


describe('Pipeline health alarms (the monitor watches itself)', () => {
  const all = synthAll();
  const byName = (t: Template, suffix: string) =>
    (Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[])
      .find((a) => String(a.Properties.AlarmName).endsWith(suffix));

  test('PipelineFailed counts failed and timed-out executions', () => {
    const alarm = byName(all.compute, '-PipelineFailed');
    expect(alarm).toBeDefined();
    const metricNames = alarm.Properties.Metrics
      .filter((m: any) => m.MetricStat).map((m: any) => m.MetricStat.Metric.MetricName).sort();
    expect(metricNames).toEqual(['ExecutionsFailed', 'ExecutionsTimedOut']);
    expect(alarm.Properties.TreatMissingData).toBe('notBreaching');
  });

  test('ScanOverdue treats a missing heartbeat as breaching, over interval + 2 hours', () => {
    const alarm = byName(all.compute, '-ScanOverdue');
    expect(alarm.Properties).toMatchObject({
      MetricName: 'ScanCycleCompleted',
      ComparisonOperator: 'LessThanThreshold',
      Threshold: 1,
      Period: 3600,
      EvaluationPeriods: 26,
      DatapointsToAlarm: 26,
      TreatMissingData: 'breaching',
    });
  });

  test('ScanOverdue follows a faster rate() schedule', () => {
    const alarm = byName(synthAll({ scheduleExpression: 'rate(6 hours)' }).compute, '-ScanOverdue');
    expect(alarm.Properties.EvaluationPeriods).toBe(8);
  });

  test('NotificationsFailed holds the latest run\'s result between runs', () => {
    const alarm = byName(all.compute, '-NotificationsFailed');
    expect(alarm.Properties).toMatchObject({
      MetricName: 'NotificationsFailed', Threshold: 1, TreatMissingData: 'ignore',
      // Any failure in the last scan interval (24 hourly periods for a daily
      // scan), so 0s from accounts finishing in later hours can't clear it.
      Period: 3600, EvaluationPeriods: 24, DatapointsToAlarm: 1,
    });
    const fast = byName(synthAll({ scheduleExpression: 'rate(6 hours)' }).compute, '-NotificationsFailed');
    expect(fast.Properties).toMatchObject({ EvaluationPeriods: 6, DatapointsToAlarm: 1 });
  });

  test('every pipeline alarm links to its README runbook', () => {
    for (const suffix of ['-PipelineFailed', '-ScanOverdue', '-NotificationsFailed']) {
      expect(byName(all.compute, suffix).Properties.AlarmDescription).toContain('Runbook: README.md');
    }
    expect(byName(all.notification, '-ScanFailed').Properties.AlarmDescription).toContain('Runbook: README.md');
  });

  test('Scanner health on the dashboard shows all four health alarms', () => {
    const body = dashboardBody(all.dashboard);
    const widget = body.widgets.find((w: any) => w.type === 'alarm');
    const text = JSON.stringify(widget.properties.alarms);
    for (const name of ['ScanFailed', 'PipelineFailed', 'ScanOverdue', 'NotificationsFailed']) {
      expect(text).toContain(`:alarm:rds-version-monitor-test-${name}`);
    }
  });

  test('without operatorEmails there is no operator topic or key, and no alarm actions', () => {
    all.notification.resourceCountIs('AWS::KMS::Key', 0);
    all.notification.resourceCountIs('AWS::SNS::Topic', 1);
    const alarms = Object.values(all.compute.findResources('AWS::CloudWatch::Alarm')) as any[];
    expect(alarms.every((a) => !a.Properties.AlarmActions && !a.Properties.OKActions)).toBe(true);
  });
});

describe('Operator alerts topic (operatorEmails set)', () => {
  const all = synthAll({ operatorEmails: ['ops@example.com', 'ops@example.com', 'oncall@example.com'] });

  test('uses a customer managed KMS key with rotation on', () => {
    all.notification.resourceCountIs('AWS::KMS::Key', 1);
    all.notification.hasResourceProperties('AWS::KMS::Key', { EnableKeyRotation: true });
    all.notification.hasResourceProperties('AWS::SNS::Topic', {
      TopicName: 'rds-version-monitor-test-operator-alerts',
      KmsMasterKeyId: Match.objectLike({ 'Fn::GetAtt': Match.anyValue() }),
    });
  });

  test('key policy lets only CloudWatch from this account use the key', () => {
    const key = Object.values(all.notification.findResources('AWS::KMS::Key'))[0] as any;
    const stmt = key.Properties.KeyPolicy.Statement.find((s: any) => s.Sid === 'AllowCloudWatchAlarmsFromThisAccount');
    expect(stmt.Principal).toEqual({ Service: 'cloudwatch.amazonaws.com' });
    expect(stmt.Action.sort()).toEqual(['kms:Decrypt', 'kms:GenerateDataKey*']);
    expect(stmt.Condition.StringEquals['aws:SourceAccount']).toBe('111111111111');
  });

  test('topic policy allows only this solution\'s alarms and enforces TLS', () => {
    const policies = Object.values(all.notification.findResources('AWS::SNS::TopicPolicy')) as any[];
    const statements = policies.flatMap((p) => p.Properties.PolicyDocument.Statement);
    const allow = statements.find((s: any) => s.Sid === 'AllowThisSolutionsAlarms');
    expect(allow.Principal).toEqual({ Service: 'cloudwatch.amazonaws.com' });
    expect(allow.Condition.StringEquals['aws:SourceAccount']).toBe('111111111111');
    expect(JSON.stringify(allow.Condition.ArnLike)).toContain(':alarm:rds-version-monitor-test-*');
    expect(statements.some((s: any) => s.Effect === 'Deny'
      && JSON.stringify(s.Condition ?? {}).includes('aws:SecureTransport'))).toBe(true);
  });

  test('one subscription per distinct operator address', () => {
    const subs = Object.values(all.notification.findResources('AWS::SNS::Subscription')) as any[];
    const operator = subs.map((s) => s.Properties.Endpoint)
      .filter((e) => e === 'ops@example.com' || e === 'oncall@example.com').sort();
    expect(operator).toEqual(['oncall@example.com', 'ops@example.com']);
  });

  test('ScanFailed and the pipeline alarms notify operators on ALARM and OK', () => {
    const notificationAlarms = Object.values(all.notification.findResources('AWS::CloudWatch::Alarm')) as any[];
    const scanFailed = notificationAlarms.find((a) => String(a.Properties.AlarmName).endsWith('-ScanFailed'));
    expect(scanFailed.Properties.AlarmActions).toHaveLength(1);
    expect(scanFailed.Properties.OKActions).toHaveLength(1);
    const pipeline = Object.values(all.compute.findResources('AWS::CloudWatch::Alarm')) as any[];
    expect(pipeline).toHaveLength(5); // PipelineFailed, ScanOverdue, NotificationsFailed, SetupCheck, CleanupIssue
    expect(pipeline.every((a) => a.Properties.AlarmActions?.length === 1 && a.Properties.OKActions?.length === 1)).toBe(true);
  });

  test('per-account alarms still have no actions', () => {
    const alarms = all.alarms.flatMap((t) => Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[]);
    expect(alarms.length).toBe(6);
    const perAccount = alarms.filter((a) => (a.Properties.Dimensions ?? []).length > 0);
    expect(perAccount.every((a) => !a.Properties.AlarmActions)).toBe(true);
  });
});

describe('Retries follow AWS Step Functions guidance', () => {
  const def = JSON.parse(stateMachineDefinition(synthAll().compute));
  const all = allStates(def);

  test('permanent scan errors and scanner timeouts are never retried', () => {
    const [first] = all.ScanAccount.Retry;
    expect(first.ErrorEquals).toEqual(['PermanentScanError', 'Sandbox.Timedout']);
    expect(first.MaxAttempts).toBe(0);
  });

  test('metrics publisher errors are retried, so one transient failure does not fail the cycle', () => {
    const retrier = all.PublishMetrics.Retry.find((r: any) => r.ErrorEquals.includes('States.TaskFailed'));
    expect(retrier).toBeDefined();
    expect(retrier.MaxAttempts).toBe(2);
    expect(retrier.JitterStrategy).toBe('FULL');
  });

  test('every Lambda task retries the recommended service errors with jitter', () => {
    for (const name of ['DiscoverAccounts', 'ScanAccount', 'NotifyAccount', 'PublishMetrics', 'CleanupRemovedAccounts']) {
      const retrier = all[name].Retry.find((r: any) => r.ErrorEquals.includes('Lambda.ServiceException'));
      expect(retrier).toBeDefined();
      expect(retrier.ErrorEquals).toEqual(expect.arrayContaining([
        'Lambda.ClientExecutionTimeoutException', 'Lambda.AWSLambdaException',
        'Lambda.SdkClientException', 'Lambda.TooManyRequestsException']));
      expect(retrier.JitterStrategy).toBe('FULL');
    }
  });

  test('notification handler errors are not retried (that would re-send emails)', () => {
    const errors = all.NotifyAccount.Retry.flatMap((r: any) => r.ErrorEquals);
    expect(errors.every((e: string) => e.startsWith('Lambda.'))).toBe(true);
  });

  test('CDK\'s default un-jittered retrier is replaced, not stacked', () => {
    for (const name of ['DiscoverAccounts', 'ScanAccount', 'NotifyAccount', 'PublishMetrics', 'CleanupRemovedAccounts']) {
      expect(all[name].Retry.every((r: any) => r.MaxAttempts === 0 || r.JitterStrategy === 'FULL')).toBe(true);
    }
  });
});

describe('Notification handler metrics permission', () => {
  test('PutMetricData only in the solution namespace', () => {
    const t = synthAll().notification;
    const policies = Object.values(t.findResources('AWS::IAM::Policy')) as any[];
    const stmt = policies
      .filter((p) => JSON.stringify(p.Properties.Roles).match(/HandlerFunctionServiceRole/))
      .flatMap((p) => p.Properties.PolicyDocument.Statement)
      .find((s: any) => s.Action === 'cloudwatch:PutMetricData');
    expect(stmt.Condition).toEqual({ StringEquals: { 'cloudwatch:namespace': 'RDS/VersionCompliance' } });
  });
});

describe('Distributed Map scan cycle', () => {
  // mapMaxConcurrency unset, so the default applies.
  const t = synthAll({ mapMaxConcurrency: undefined }).compute;
  const def = JSON.parse(stateMachineDefinition(t));
  const states = allStates(def);

  test('one child workflow per account, with bounded concurrency and failure tolerance', () => {
    const map = states.ScanAllAccounts;
    expect(map.Type).toBe('Map');
    expect(map.ItemProcessor.ProcessorConfig).toEqual({ Mode: 'DISTRIBUTED', ExecutionType: 'STANDARD' });
    expect(map.MaxConcurrency).toBe(50);
    expect(map.ToleratedFailurePercentage).toBe(10);
    expect(map.ResultPath).toBeNull();
    expect(Object.keys(map.ItemSelector).sort()).toEqual(
      ['accountId.$', 'cycleTimestamp.$', 'emailSubscribed.$', 'ttl.$']);
  });

  test('children return nothing, so the run payload stays small', () => {
    expect(states.ScanAccount.ResultPath).toBeNull();
    expect(states.AccountDone).toMatchObject({ Type: 'Pass', Result: {} });
    expect(states.ScanAccount.Next).toBe('NotifyAccount');
    expect(states.RecordScanError.Next).toBe('NotifyAccount');
    expect(states.NotifyAccount.Next).toBe('AccountDone');
    expect(states.NotifyAccount.ResultPath).toBeNull();
  });

  test('each account is emailed from its own child, and the parent has no batch email step', () => {
    expect(Object.keys(states.NotifyAccount.Parameters).sort()).toEqual(['accountId.$', 'cycleTimestamp.$']);
    expect(states.NotifyAccount.Catch[0]).toMatchObject({ ErrorEquals: ['States.ALL'], Next: 'CountNotificationFailure' });
    expect(states.SendNotifications).toBeUndefined();
    expect(states.AlarmSettle).toBeUndefined();
  });

  test('a notify step that fails outright is still counted in NotificationsFailed', () => {
    const count = states.CountNotificationFailure;
    expect(JSON.stringify(count.Resource)).toContain('states:::aws-sdk:cloudwatch:putMetricData');
    expect(count.Parameters).toEqual({
      Namespace: 'RDS/VersionCompliance',
      MetricData: [{ MetricName: 'NotificationsFailed', Value: 1, Unit: 'Count' }],
    });
    expect(count.Next).toBe('AccountDone');
    expect(count.Catch[0]).toMatchObject({ ErrorEquals: ['States.ALL'], Next: 'AccountDone' });
    // The state machine role may publish metrics only in this namespace.
    synthAll().compute.hasResourceProperties('AWS::IAM::Policy', {
      PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
        Action: 'cloudwatch:PutMetricData', Resource: '*',
        Condition: { StringEquals: { 'cloudwatch:namespace': 'RDS/VersionCompliance' } },
      })]) },
      Roles: [{ Ref: Match.stringLikeRegexp('^OrchestrationStateMachineRole') }],
    });
  });

  test('the publisher gets the run\'s own account list', () => {
    expect(states.PublishMetrics.Parameters['accounts.$']).toBe('$.discovery.targetAccounts');
  });

  test('the run lock is taken first, a busy run is skipped, and the lock is released either way', () => {
    expect(def.StartAt).toBe('RunScanCycle');
    expect(states.DiscoverAccounts.Parameters['executionId.$']).toBe('$$.Execution.Id');
    expect(states.AnotherRunInProgress.Choices[0]).toMatchObject({
      Variable: '$.discovery.skipped', BooleanEquals: true, Next: 'SkippedAnotherRunInProgress' });
    expect(def.States.RunScanCycle.Next).toBe('ReleaseRunLock');
    expect(def.States.RunScanCycle.Catch[0].Next).toBe('ReleaseRunLockAfterFailure');
    expect(def.States.ReleaseRunLockAfterFailureDone.Next).toBe('ScanCycleFailed');
    for (const name of ['ReleaseRunLock', 'ReleaseRunLockAfterFailure']) {
      expect(def.States[name].Parameters.ConditionExpression).toBe('ExecutionArn = :me');
      expect(def.States[name].Catch[0].ErrorEquals).toEqual(['DynamoDB.ConditionalCheckFailedException']);
    }
  });

  test('a cycle may run for up to 6 hours, matching the lock expiry', () => {
    expect(def.TimeoutSeconds).toBe(6 * 3600);
    t.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: 'rds-version-monitor-test-orchestrator',
      Environment: { Variables: Match.objectLike({ RUN_TIMEOUT_SECONDS: '21600' }) },
    });
  });

  test('concurrency and failure tolerance are configurable and validated', () => {
    const custom = allStates(JSON.parse(stateMachineDefinition(
      synthAll({ mapMaxConcurrency: 100, scanToleratedFailurePercent: 0 }).compute)));
    expect(custom.ScanAllAccounts.MaxConcurrency).toBe(100);
    // 0 is Step Functions' default, so CDK leaves the field out.
    expect(custom.ScanAllAccounts.ToleratedFailurePercentage ?? 0).toBe(0);
    expect(() => synthAll({ scanToleratedFailurePercent: 101 })).toThrow(/from 0 to 100/);
    expect(() => synthAll({ mapMaxConcurrency: 0 })).toThrow(/from 1 to 1000/);
  });
});

describe('Removed-account cleanup', () => {
  const t = synthAll().compute;
  const def = JSON.parse(stateMachineDefinition(t));
  const states = allStates(def);
  const role = Object.entries(t.findResources('AWS::IAM::Role'))
    .find(([id]) => id.startsWith('CleanupRole')) as [string, any];
  const statements = (Object.values(t.findResources('AWS::IAM::Policy')) as any[])
    .filter((p) => JSON.stringify(p.Properties.Roles).includes(role[0]))
    .flatMap((p) => p.Properties.PolicyDocument.Statement);
  const actions = statements.flatMap((s: any) => ([] as string[]).concat(s.Action)).sort();

  test('runs last in the cycle, while the lock is held, and never fails the scan', () => {
    expect(states.PublishMetrics.Next).toBe('CleanupRemovedAccounts');
    expect(states.CleanupRemovedAccounts.Catch[0]).toMatchObject({
      ErrorEquals: ['States.ALL'], Next: 'CleanupFailedContinue' });
  });

  test('has a dedicated role with only the actions cleanup needs', () => {
    expect(role[1].Properties.ManagedPolicyArns).toBeUndefined();
    expect(actions).toEqual([
      'cloudwatch:PutMetricData', 'dynamodb:DeleteItem', 'dynamodb:Query', 'dynamodb:Scan',
      'logs:CreateLogStream', 'logs:PutLogEvents']);
    expect(actions.some((a) => /PutItem|UpdateItem|BatchWriteItem|\*/.test(a))).toBe(false);
  });

  test('can only read the key attributes, with Select required', () => {
    const read = statements.find((s: any) => ([] as string[]).concat(s.Action).includes('dynamodb:Scan'));
    expect(read.Condition).toEqual({
      StringEquals: { 'dynamodb:Select': 'SPECIFIC_ATTRIBUTES' },
      'ForAllValues:StringEquals': { 'dynamodb:Attributes': ['AccountId', 'ResourceId'] },
    });
  });

  test('deletes return nothing', () => {
    const del = statements.find((s: any) => s.Action === 'dynamodb:DeleteItem');
    expect(del.Condition).toEqual({ StringEqualsIfExists: { 'dynamodb:ReturnValues': 'NONE' } });
  });

  test('reaches only the compliance and planned-upgrades tables, never history or indexes', () => {
    const resources = JSON.stringify(statements.filter((s: any) => String(s.Action).startsWith('dynamodb')
      || ([] as string[]).concat(s.Action).some((a: string) => a.startsWith('dynamodb'))).map((s: any) => s.Resource));
    expect(resources).toContain('ComplianceTable');
    expect(resources).toContain('AckTable');
    expect(resources).not.toMatch(/HistoryTable/);
    expect(resources).not.toContain('/index/');
  });

  test('passes the mass-deletion threshold, configurable and validated', () => {
    t.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: 'rds-version-monitor-test-account-cleanup',
      Environment: { Variables: Match.objectLike({ CLEANUP_MAX_REMOVED_PERCENT: '20' }) },
    });
    expect(() => synthAll({ cleanupMaxRemovedPercent: 150 })).toThrow(/from 0 to 100/);
  });

  test('CleanupIssue alarm covers blocked, failed and crashed cleanups', () => {
    const alarm = (Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[])
      .find((a) => String(a.Properties.AlarmName).endsWith('-CleanupIssue'));
    const names = alarm.Properties.Metrics.filter((m: any) => m.MetricStat)
      .map((m: any) => m.MetricStat.Metric.MetricName).sort();
    expect(names).toEqual(['CleanupBlocked', 'CleanupFailed', 'Errors']);
    expect(alarm.Properties.AlarmDescription).toContain('Runbook: README.md');
  });
});

describe('Per-account alarms are split into stacks automatically', () => {
  const { makeApp } = require('./helpers');
  const { assignShards, ALARM_ACCOUNTS_PER_SHARD } = require('../src/utils/shards');
  const ids = (n: number, from = 1) => Array.from({ length: n }, (_, i) => String(from + i).padStart(12, '0'));
  /** Synthesize only the alarm stacks for a list of account IDs. */
  function alarmStacks(accountIds: string[]) {
    const { app, config } = makeApp({
      targetAccounts: accountIds.map((accountId) => ({ accountId, ownerEmails: ['team@example.com'] })),
    });
    const stacks = addAlarmStacks(app, config, { account: '111111111111', region: 'us-east-1' }, 'App');
    return stacks.map((s: any) => ({ name: s.stackName, t: Template.fromStack(s) }));
  }
  const names = (t: Template) => (Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[])
    .map((a) => a.Properties.AlarmName as string);

  test('shards are consecutive blocks of 150 in cdk.json order, duplicates dropped', () => {
    const shards = assignShards([...ids(301), '000000000001']);
    expect(shards.map((s: any) => s.id)).toEqual(['A001', 'A002', 'A003']);
    expect(shards.map((s: any) => s.accountIds.length)).toEqual([150, 150, 1]);
    expect(shards[1].accountIds[0]).toBe('000000000151');
    expect(ALARM_ACCOUNTS_PER_SHARD).toBe(150);
  });

  test('2,000 accounts become 14 stacks, each under the 500-resource limit, with unique alarm names', () => {
    const stacks = alarmStacks(ids(2000));
    expect(stacks).toHaveLength(14);
    expect(stacks[13].name).toBe('App-Alarms-014');
    const all: string[] = [];
    for (const { t } of stacks) {
      const count = Object.keys(t.toJSON().Resources).length;
      expect(count).toBeLessThanOrEqual(451); // 450 alarms + CDK metadata at most
      all.push(...names(t));
    }
    expect(all).toHaveLength(6000);
    expect(new Set(all).size).toBe(6000);
  });

  test('appending an account changes no existing stack', () => {
    const before = alarmStacks(ids(300));
    const after = alarmStacks(ids(301));
    expect(after).toHaveLength(3);
    for (let i = 0; i < 2; i++) expect(after[i].t.toJSON()).toEqual(before[i].t.toJSON());
  });

  test('inserting an account mid-list renames only the alarms that moved', () => {
    const before = new Set(alarmStacks(ids(300)).flatMap(({ t }) => names(t)));
    const list = ids(300);
    list.splice(10, 0, '999999999999');
    const after = new Set(alarmStacks(list).flatMap(({ t }) => names(t)));
    const removed = [...before].filter((n) => !after.has(n));
    const added = [...after].filter((n) => !before.has(n));
    // Account 150 moves from A001 to A002 and 300 from A002 to A003: 3 alarms each.
    expect(removed.sort()).toEqual([
      'rds-version-monitor-test-A001-EOL-000000000150',
      'rds-version-monitor-test-A001-OutdatedMajorVersion-000000000150',
      'rds-version-monitor-test-A001-OutdatedMinorVersion-000000000150',
      'rds-version-monitor-test-A002-EOL-000000000300',
      'rds-version-monitor-test-A002-OutdatedMajorVersion-000000000300',
      'rds-version-monitor-test-A002-OutdatedMinorVersion-000000000300',
    ]);
    expect(added).toHaveLength(9); // the moved 6 under new names + the new account's 3
  });
});

describe('Subscription migration, release 2', () => {
  test('owner subscriptions left the template (release 1 retained them), operator ones remain', () => {
    const t = synthAll({ operatorEmails: ['ops@example.com'] }).notification;
    const subs = Object.values(t.findResources('AWS::SNS::Subscription')) as any[];
    expect(subs.map((x) => x.Properties.Endpoint)).toEqual(['ops@example.com']);
  });
});

describe('Alerts topics and the subscription reconciler', () => {
  const ids = (n: number) => Array.from({ length: n }, (_, i) => String(i + 1).padStart(12, '0'));
  const owners = (n: number) => ids(n).map((accountId, i) => ({ accountId, ownerEmails: [`team${i}@example.com`] }));

  test('200 owners keep a single topic with its original name and logical ID', () => {
    const t = synthAll({ targetAccounts: owners(180) }).notification;
    const topics = t.findResources('AWS::SNS::Topic');
    const owner = Object.entries(topics).filter(([, v]: any) => String(v.Properties.TopicName).includes('-alerts'));
    // Same construct path as before multiple topics existed, so the logical ID is unchanged.
    expect(owner.map(([id]) => id)).toEqual(['Topic85E630E2']);
    expect((owner[0][1] as any).Properties.TopicName).toBe('rds-version-monitor-test-alerts');
  });

  test('more owners add topics -002, -003 ..., each locked to TLS and the handler', () => {
    const t = synthAll({ targetAccounts: owners(400) }).notification;
    const names = (Object.values(t.findResources('AWS::SNS::Topic')) as any[]).map((x) => x.Properties.TopicName).sort();
    expect(names).toEqual(['rds-version-monitor-test-alerts', 'rds-version-monitor-test-alerts-002',
      'rds-version-monitor-test-alerts-003']);
    const policies = Object.values(t.findResources('AWS::SNS::TopicPolicy')) as any[];
    expect(policies).toHaveLength(3);
    for (const p of policies) {
      const sids = p.Properties.PolicyDocument.Statement.map((x: any) => x.Sid).sort();
      expect(sids).toEqual(expect.arrayContaining(['EnforceTLS', 'RestrictPublishToHandler']));
    }
    const [reconciler] = Object.values(t.findResources('Custom::OwnerEmailSubscriptions')) as any[];
    expect(reconciler.Properties.TopicArns).toHaveLength(3);
  });

  test('the notifier publishes to every topic', () => {
    const t = synthAll({ targetAccounts: owners(400) }).notification;
    const fn = (Object.values(t.findResources('AWS::Lambda::Function')) as any[])
      .find((f) => String(f.Properties.FunctionName).endsWith('-notification-handler'));
    expect(JSON.stringify(fn.Properties.Environment.Variables.TOPIC_ARNS)).toMatch(/Topic002.*Topic003|Topic003.*Topic002/s);
  });

  test('the reconciler can only manage subscriptions on these topics', () => {
    const t = synthAll().notification;
    const statements = (Object.values(t.findResources('AWS::IAM::Policy')) as any[])
      .filter((p) => JSON.stringify(p.Properties.Roles).includes('IsComplete'))
      .flatMap((p) => p.Properties.PolicyDocument.Statement);
    const sns = statements.find((x: any) => ([] as string[]).concat(x.Action).includes('sns:Subscribe'));
    expect([...sns.Action].sort()).toEqual(['sns:GetSubscriptionAttributes', 'sns:ListSubscriptionsByTopic',
      'sns:SetSubscriptionAttributes', 'sns:Subscribe', 'sns:Unsubscribe']);
    expect(JSON.stringify(sns.Resource)).not.toContain('"*"');
  });

  test('the orchestrator reads every topic and checks for leftover alarm stacks', () => {
    const t = synthAll().compute;
    t.hasResourceProperties('AWS::Lambda::Function', {
      FunctionName: 'rds-version-monitor-test-orchestrator',
      Timeout: 600,
      Environment: { Variables: Match.objectLike({ STACK_PREFIX: 'rds-version-monitor-test', EXPECTED_ALARM_STACKS: '1' }) },
    });
    const alarm = (Object.values(t.findResources('AWS::CloudWatch::Alarm')) as any[])
      .find((a) => String(a.Properties.AlarmName).endsWith('-SetupCheck'));
    const metrics = alarm.Properties.Metrics.filter((m: any) => m.MetricStat).map((m: any) => m.MetricStat.Metric.MetricName).sort();
    expect(metrics).toEqual(['LeftoverStacks', 'SubscriptionLookupFailed']);
    expect(alarm.Properties.TreatMissingData).toBe('ignore');
  });
});
