/**
 * Date: October 19, 2026
 * Summary: Runs the cdk-nag AWS Solutions rule pack against the whole app
 *   (every stack, with the optional operator topic on) and fails if any
 *   finding is neither fixed nor acknowledged below with a written reason.
 *   The acknowledgements live here, in one reviewable list, rather than in the
 *   application code. Each one names the construct it applies to and the exact
 *   finding (cdk-nag v3 has no rule-wide wildcards), so a new or changed
 *   finding fails the test until someone reviews it.
 *   This check runs in `npm test` only; it doesn't affect `cdk deploy`.
 * Inputs: None.
 * Outputs: Jest test results.
 */
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { AwsSolutionsChecks } from 'cdk-nag';
import { BASE_CONTEXT } from './helpers';
import { getConfig } from '../src/utils/config';
import { buildApp } from '../src/build-app';

const P = 'rds-version-monitor-test';

/** Why each kind of finding is acceptable. */
const WHY = {
  metricsNamespace:
    'cloudwatch:PutMetricData does not support resource-level permissions. The statement is limited by the ' +
    'cloudwatch:namespace condition to this solution\'s RDS/VersionCompliance namespace.',
  listStacks:
    'cloudformation:ListStacks does not support resource-level permissions. It is read-only and returns only stack ' +
    'names and statuses, used to detect leftover alarm stacks.',
  sfnDelivery:
    'Added by CDK for Step Functions logging and X-Ray tracing, plus cloudwatch:PutMetricData for counting a ' +
    'failed notify step. None of these actions support resource-level permissions; PutMetricData is limited by ' +
    'the cloudwatch:namespace condition to RDS/VersionCompliance.',
  lambdaVersions:
    'Added by CDK when the state machine invokes a Lambda function: grants the function and its versions/aliases ' +
    '(<function ARN>:*) only.',
  ownLogStreams:
    'Write access to the log streams of one specific log group that this function owns (<log group ARN>:*).',
  topicSubscriptions:
    'Subscription ARNs are <topic ARN>:<subscription id>, so managing the subscriptions of one specific alerts topic ' +
    'requires <topic ARN>:*. Limited to the subscription actions the reconciler calls.',
  topicSubscriptionsRead:
    'Subscription ARNs are <topic ARN>:<subscription id>, so reading the subscriptions of the alerts topic requires ' +
    '<topic ARN>:*. Read-only (ListSubscriptionsByTopic, GetSubscriptionAttributes), for the Email Subscribed metric.',
  orchestratorStar:
    'Two statements: cloudformation:ListStacks (read-only, no resource-level permissions; used to detect leftover ' +
    'alarm stacks) and cloudwatch:PutMetricData (no resource-level permissions; limited by the cloudwatch:namespace ' +
    'condition to RDS/VersionCompliance).',
  distributedMap:
    'Added by CDK for the Distributed Map: lets the state machine describe and stop its own child executions only.',
  cdkProvider:
    'Part of the CDK custom resource Provider framework (aws-cdk-lib/custom-resources), which this app uses as-is ' +
    'for the deploy-time subscription reconciler. Its internal roles, functions and waiter state machine are ' +
    'managed by CDK.',
  historyPitr:
    'The history table holds per-cycle account summaries (365 days of trend history, each cycle written once and ' +
    'then expired by TTL), plus the run lock and latest scan status. The scan pipeline needs only the current cycle, ' +
    'which every scan writes fresh; losing older cycles loses trend history but nothing the pipeline depends on.',
};

/** Every acknowledged finding: construct path (under the app), exact finding ID, reason. */
const ACKS: Array<{ path: string; id: string; reason: string }> = [];

/** Adds one acknowledgement per finding ID for the construct at `p` (relative to the stack prefix). */
function ack(p: string, reason: string, ...ids: string[]): void {
  for (const id of ids) ACKS.push({ path: `${P}-${p}`, id, reason });
}
const iam5 = (resource: string) => `AwsSolutions-IAM5[Resource::${resource}]`;
const BASIC_EXEC = 'AwsSolutions-IAM4[Policy::arn:<AWS::Partition>:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole]';
const PROVIDER = 'Notification/Topic/Subscriptions/Provider';
const FRAMEWORK_FNS = ['framework-onEvent', 'framework-isComplete', 'framework-onTimeout'];

// cloudwatch:PutMetricData, scoped by namespace condition.
for (const p of ['Compute/Metrics/Function', 'Compute/Cleanup', 'Notification/Handler/Function']) {
  const policy = p.endsWith('/Function') ? `${p}/ServiceRole/DefaultPolicy/Resource` : `${p}/Role/DefaultPolicy/Resource`;
  ack(policy, WHY.metricsNamespace, iam5('*'));
}

// Orchestrator Lambda: ListStacks + PutMetricData, and reading the topic's subscriptions.
ack('Compute/Orchestration/Role/DefaultPolicy/Resource', WHY.orchestratorStar, iam5('*'));
ack('Compute/Orchestration/Role/DefaultPolicy/Resource', WHY.topicSubscriptionsRead,
  iam5(`${P}-Notification:ExportsOutputRefTopic85E630E2312570FB:*`));

// Main state machine: log delivery / X-Ray, and invoking its Lambda functions (with versions).
ack('Compute/Orchestration/StateMachine/Role/DefaultPolicy/Resource', WHY.sfnDelivery, iam5('*'));
ack('Compute/Orchestration/StateMachine/Role/DefaultPolicy/Resource', WHY.lambdaVersions,
  iam5('<CleanupFunction47C7F3CA.Arn>:*'),
  iam5('<MetricsFunctionB5D3CECE.Arn>:*'),
  iam5('<OrchestrationFunction4A69CEE7.Arn>:*'),
  iam5('<ScannerFunction7895B5B5.Arn>:*'),
  iam5(`${P}-Notification:ExportsOutputFnGetAttHandlerFunction0D87A48CArn72FEC762:*`));

// Distributed Map child executions.
const execArn = 'arn:<AWS::Partition>:states:us-east-1:111111111111:execution:'
  + '{"Fn::Select":[6,{"Fn::Split":[":",{"Ref":"OrchestrationStateMachine4A805A55"}]}]}';
ack('Compute/Orchestration/StateMachine/DistributedMapPolicy/Resource', WHY.distributedMap,
  iam5(`${execArn}:*`), iam5(`${execArn}/*:*`));

// Notification handler: its own audit log group's streams.
ack('Notification/Handler/Function/ServiceRole/DefaultPolicy/Resource', WHY.ownLogStreams,
  iam5('<HandlerAuditLogE321732A.Arn>:*'));

// Subscription reconciler (isComplete) managing the alerts topic's subscriptions.
ack('Notification/Topic/Subscriptions/IsComplete/ServiceRole/DefaultPolicy/Resource', WHY.topicSubscriptions,
  iam5('<Topic85E630E2>:*'));

// CDK custom resource Provider framework internals.
for (const fn of FRAMEWORK_FNS) {
  ack(`${PROVIDER}/${fn}/ServiceRole/Resource`, WHY.cdkProvider, BASIC_EXEC);
  ack(`${PROVIDER}/${fn}/ServiceRole/DefaultPolicy/Resource`, WHY.cdkProvider,
    iam5('<TopicSubscriptionsIsCompleteE9C846C6.Arn>:*'), iam5('<TopicSubscriptionsOnEvent485102B1.Arn>:*'));
}
ack(`${PROVIDER}/waiter-state-machine/Role/DefaultPolicy/Resource`, WHY.cdkProvider,
  iam5('<TopicSubscriptionsProviderframeworkisComplete08E9CCD5.Arn>:*'),
  iam5('<TopicSubscriptionsProviderframeworkonTimeout741C5AC0.Arn>:*'));
ack(`${PROVIDER}/waiter-state-machine/Resource`, WHY.cdkProvider, 'AwsSolutions-SF1', 'AwsSolutions-SF2');

// History table point-in-time recovery.
ack('Data/Tables/HistoryTable/Resource', WHY.historyPitr, 'AwsSolutions-DDB3');

describe('cdk-nag AWS Solutions checks', () => {
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'nag-'));
  const app = new cdk.App({ outdir, context: { ...BASE_CONTEXT, operatorEmails: ['ops@example.com'] } });
  buildApp(app, getConfig(app));
  cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
  for (const ack of ACKS) {
    const target = app.node.findAll().find((c) => c.node.path === ack.path);
    if (!target) throw new Error(`Acknowledged construct not found: ${ack.path}`);
    if (ack.id.split('::').length > 2) {
      // Validations.acknowledge() rejects IDs with more than one '::', but
      // cdk-nag puts the resource text in the ID, and ARNs contain
      // <AWS::Partition>. Record the acknowledgement the same way
      // acknowledge() does; cdk-nag matches the metadata key exactly.
      target.node.addMetadata(cdk.Validations.ACKNOWLEDGED_RULES_METADATA_KEY, { [ack.id]: ack.reason });
    } else {
      cdk.Validations.of(target).acknowledge({ id: ack.id, reason: ack.reason });
    }
  }
  let synthError = '';
  try {
    app.synth();
  } catch (e: any) {
    synthError = String(e?.message ?? e);
  }
  const report = JSON.parse(fs.readFileSync(path.join(outdir, 'validation-report.json'), 'utf-8'));
  fs.rmSync(outdir, { recursive: true, force: true });
  const open: string[] = report.pluginReports.flatMap((p: any) => p.violations.flatMap((v: any) =>
    v.violatingConstructs.map((c: any) => `${v.severity} ${v.ruleName} @ ${c.constructPath}`)));

  test('every finding is fixed or acknowledged with a reason', () => {
    expect(open).toEqual([]);
    expect(synthError).toBe('');
  });

  test('every acknowledgement has a reason', () => {
    for (const ack of ACKS) expect(ack.reason.length).toBeGreaterThan(40);
  });
});

// A clean report is also what you'd get if the rule pack silently didn't run,
// so prove it runs: the same wiring must flag a queue with no SSL policy.
describe('cdk-nag wiring', () => {
  test('flags a known-bad resource', () => {
    const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'nag-canary-'));
    const app = new cdk.App({ outdir });
    new sqs.Queue(new cdk.Stack(app, 'Canary'), 'Queue');
    cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));
    expect(() => app.synth()).toThrow();
    const report = JSON.parse(fs.readFileSync(path.join(outdir, 'validation-report.json'), 'utf-8'));
    fs.rmSync(outdir, { recursive: true, force: true });
    const rules = report.pluginReports.flatMap((p: any) => p.violations.map((v: any) => v.ruleName));
    expect(rules).toContain('AwsSolutions-SQS4');
  });
});
