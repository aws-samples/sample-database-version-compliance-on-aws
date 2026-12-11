/**
 * Date: August 29, 2026 (Distributed Map and run lock: October 13, 2026)
 * Summary: Orchestration construct. Builds the Step Functions Standard state
 *   machine for one scan cycle:
 *   (1) the orchestrator Lambda takes a run lock in the history table (so two
 *       scans never overlap) and returns the account list from accounts.json
 *       (generated from cdk.json); a run that finds the lock held ends cleanly;
 *   (2) a Distributed Map runs one child workflow per account, with bounded
 *       concurrency and a tolerated-failure percentage. Each child scans its
 *       account (the scanner writes its summary to the history table, and a
 *       catch writes a failure record if the scanner crashes), then emails
 *       that account's owners, at most once per cycle. Children return
 *       nothing, so the run's payload stays small at any account count;
 *   (3) the Metrics Publisher reads every account's summary back from
 *       DynamoDB, using the account list this run started with;
 *   (4) (emails are sent in step 2, per account);
 *   (5) removed-account cleanup deletes the rows of accounts no longer in
 *       cdk.json;
 *   (6) the lock is released, on success or failure.
 *   An EventBridge rule triggers it on schedule.
 * Inputs: OrchestratorProps (config, scannerFn, metricsFn, notificationFn,
 *   topics, historyTable, layers).
 * Outputs: stateMachine, orchestratorFn.
 */

import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as tasks from 'aws-cdk-lib/aws-stepfunctions-tasks';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';
import { ACCOUNTS_FILE } from './accounts-layer';
import { assignShards } from '../utils/shards';
import { denyInvokeExcept, stateMachineRoleName } from './invoke-restriction';

/**
 * Transient Lambda service errors that AWS recommends retrying on every Lambda
 * task (Step Functions best practices, "Handle transient Lambda service
 * exceptions"), plus throttling.
 */
export const LAMBDA_SERVICE_ERRORS = [
  'Lambda.ClientExecutionTimeoutException',
  'Lambda.ServiceException',
  'Lambda.AWSLambdaException',
  'Lambda.SdkClientException',
  'Lambda.TooManyRequestsException',
];

/** CloudWatch namespace of this solution's custom metrics. */
const METRICS_NAMESPACE = 'RDS/VersionCompliance';

/** How long one scan cycle may run. The run lock expires after the same time. */
export const RUN_TIMEOUT = cdk.Duration.hours(6);

/** History-table key of the run lock (see the orchestrator Lambda). */
const LOCK_KEY = { AccountId: '_run_lock', CycleTimestamp: 'lock' };

/**
 * Summary: Retry the AWS-recommended transient Lambda errors with exponential
 *   backoff and full jitter, so many retries don't line up.
 * Args: task - the Lambda task state.
 * Returns: None.
 */
export function retryLambdaServiceErrors(task: tasks.LambdaInvoke): void {
  task.addRetry({
    errors: LAMBDA_SERVICE_ERRORS,
    interval: cdk.Duration.seconds(2),
    maxAttempts: 6,
    backoffRate: 2,
    jitterStrategy: sfn.JitterType.FULL,
  });
}

export interface OrchestratorProps {
  readonly config: AppConfig;
  readonly scannerFn: lambda.Function;
  readonly metricsFn: lambda.Function;
  readonly notificationFn: lambda.Function;
  /** Alerts topics, checked once per scan for confirmed email subscriptions. */
  readonly topics: sns.ITopic[];
  /** History table: run lock, per-account summaries, failure records. */
  readonly historyTable: dynamodb.ITable;
  /** Removed-account cleanup, run last while the lock is held. */
  readonly cleanupFn: lambda.IFunction;
  readonly versionlibLayer: lambda.LayerVersion;
  /**
   * accounts.json generated from cdk.json: the scan list. Adding or removing
   * an account takes a cdk.json edit and a redeploy.
   */
  readonly accountsLayer: lambda.LayerVersion;
}

export class Orchestrator extends Construct {
  public readonly stateMachine: sfn.StateMachine;
  public readonly orchestratorFn: lambda.Function;

  constructor(scope: Construct, id: string, props: OrchestratorProps) {
    super(scope, id);
    const { config, historyTable } = props;

    // The orchestrator's own role. It reads accounts.json from its layer,
    // lists the alerts topic's subscriptions once per scan for Email
    // Subscribed, and takes the run lock. It never assumes target-account
    // roles. Its only DynamoDB permission is PutItem on the lock item: the
    // LeadingKeys condition stops it writing any other row.
    const role = new iam.Role(this, 'Role', {
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['sns:ListSubscriptionsByTopic', 'sns:GetSubscriptionAttributes'],
      resources: props.topics.flatMap((t) => [t.topicArn, `${t.topicArn}:*`]),
    }));
    // Leftover alarm stack check. ListStacks can't be resource-scoped; it's
    // read-only and returns only stack names and statuses.
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['cloudformation:ListStacks'],
      resources: ['*'],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': METRICS_NAMESPACE } },
    }));
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['dynamodb:PutItem'],
      resources: [historyTable.tableArn],
      conditions: { 'ForAllValues:StringEquals': { 'dynamodb:LeadingKeys': [LOCK_KEY.AccountId] } },
    }));

    const orchestratorFnName = `${config.appName}-${config.envName}-orchestrator`;
    this.orchestratorFn = new lambda.Function(this, 'Function', {
      functionName: orchestratorFnName,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/orchestrator')),
      role,
      layers: [props.versionlibLayer, props.accountsLayer],
      // Reads every owner subscription once per scan (in parallel).
      timeout: cdk.Duration.minutes(10),
      memorySize: 256,
      logGroup: lambdaLogGroup(this, 'OrchestratorLogGroup', orchestratorFnName),
      environment: {
        ACCOUNTS_FILE,
        TOPIC_ARNS: cdk.Fn.join(',', props.topics.map((t) => t.topicArn)),
        STACK_PREFIX: `${config.appName}-${config.envName}`,
        EXPECTED_ALARM_STACKS: String(assignShards(config.targetAccounts.map((t) => t.accountId)).length),
        HISTORY_TABLE_NAME: historyTable.tableName,
        RUN_TIMEOUT_SECONDS: String(RUN_TIMEOUT.toSeconds()),
        LOG_LEVEL: 'INFO',
      },
    });
    // Logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(this.orchestratorFn);

    // ---- (1) Take the run lock and list the accounts --------------------
    const discover = new tasks.LambdaInvoke(this, 'DiscoverAccounts', {
      lambdaFunction: this.orchestratorFn,
      payloadResponseOnly: true,
      // Replaced by retryLambdaServiceErrors (adds jitter and throttling).
      retryOnServiceExceptions: false,
      payload: sfn.TaskInput.fromObject({ executionId: sfn.JsonPath.stringAt('$$.Execution.Id') }),
      resultPath: '$.discovery',
    });
    retryLambdaServiceErrors(discover);

    // ---- (2) One child workflow per account ------------------------------
    const scanOne = new tasks.LambdaInvoke(this, 'ScanAccount', {
      lambdaFunction: props.scannerFn,
      payloadResponseOnly: true,
      // Replaced by retryLambdaServiceErrors (adds jitter and throttling).
      retryOnServiceExceptions: false,
      // The scanner writes its summary to DynamoDB; nothing is carried forward.
      resultPath: sfn.JsonPath.DISCARD,
    });
    // Retriers are checked in order and the first match wins:
    // 1. Setup errors (the role is missing or its trust doesn't match) and a
    //    scanner that ran out of time won't fix themselves, so they aren't
    //    retried; the account fails fast and gets its scan-failure email.
    // 2. Transient Lambda service errors, per AWS guidance.
    // 3. Anything else the scanner raised, a couple more times.
    scanOne.addRetry({ errors: ['PermanentScanError', 'Sandbox.Timedout'], maxAttempts: 0 });
    retryLambdaServiceErrors(scanOne);
    scanOne.addRetry({
      errors: ['States.TaskFailed'],
      interval: cdk.Duration.seconds(5),
      maxAttempts: 2,
      backoffRate: 2.0,
      jitterStrategy: sfn.JitterType.FULL,
    });

    // If the scanner fails after its retries, record the failure in the
    // history table directly (no Lambda involved), so the account is reported
    // as a failed scan and its owners are emailed, never shown as clean.
    const recordScanError = new tasks.DynamoPutItem(this, 'RecordScanError', {
      table: historyTable,
      item: {
        AccountId: tasks.DynamoAttributeValue.fromString(sfn.JsonPath.stringAt('$.accountId')),
        CycleTimestamp: tasks.DynamoAttributeValue.fromString(sfn.JsonPath.stringAt('$.cycleTimestamp')),
        ScanFailed: tasks.DynamoAttributeValue.fromBoolean(true),
        ScanErrorInfo: tasks.DynamoAttributeValue.fromString(
          sfn.JsonPath.jsonToString(sfn.JsonPath.objectAt('$.errorInfo'))),
        ttl: tasks.DynamoAttributeValue.numberFromString(
          // $.ttl is a number; States.Format turns it into the string a
          // DynamoDB number attribute is sent as.
          sfn.JsonPath.format('{}', sfn.JsonPath.stringAt('$.ttl'))),
      },
      resultPath: sfn.JsonPath.DISCARD,
    });
    recordScanError.addRetry({
      errors: ['States.TaskFailed'],
      interval: cdk.Duration.seconds(2),
      maxAttempts: 5,
      backoffRate: 2,
      jitterStrategy: sfn.JitterType.FULL,
    });

    // Email this account's owners right after its scan, from the child, so
    // emails go out in parallel and one account can't delay the rest. The
    // handler reads the account's result from DynamoDB (the scanner's summary
    // or the failure record), so both paths call the same state. Only Lambda
    // service errors are retried (the invoke failed, so the handler didn't
    // run); the handler itself never raises, and a send marker in DynamoDB
    // stops a retried or redriven child from emailing twice.
    const notifyOne = new tasks.LambdaInvoke(this, 'NotifyAccount', {
      lambdaFunction: props.notificationFn,
      payloadResponseOnly: true,
      retryOnServiceExceptions: false,
      payload: sfn.TaskInput.fromObject({
        accountId: sfn.JsonPath.stringAt('$.accountId'),
        cycleTimestamp: sfn.JsonPath.stringAt('$.cycleTimestamp'),
      }),
      resultPath: sfn.JsonPath.DISCARD,
    });
    retryLambdaServiceErrors(notifyOne);

    // Each child returns an empty object, so the Map's combined output is a
    // few kilobytes even for thousands of accounts.
    const accountDone = new sfn.Pass(this, 'AccountDone', { result: sfn.Result.fromObject({}) });
    // The handler counts its own send failures. If it didn't finish at all
    // (killed at its timeout, crashed, or never started), this state counts
    // it instead, with the same NotificationsFailed metric, so the alarm
    // still fires. A failure to count is ignored so the account still ends.
    const countNotifyFailure = new sfn.CustomState(this, 'CountNotificationFailure', {
      stateJson: {
        Type: 'Task',
        Resource: `arn:${cdk.Aws.PARTITION}:states:::aws-sdk:cloudwatch:putMetricData`,
        Parameters: {
          Namespace: METRICS_NAMESPACE,
          MetricData: [{ MetricName: 'NotificationsFailed', Value: 1, Unit: 'Count' }],
        },
        ResultPath: null,
      },
    });
    countNotifyFailure.addCatch(accountDone, { errors: ['States.ALL'], resultPath: sfn.JsonPath.DISCARD });
    countNotifyFailure.next(accountDone);
    notifyOne.addCatch(countNotifyFailure, { errors: ['States.ALL'], resultPath: sfn.JsonPath.DISCARD });
    scanOne.addCatch(recordScanError, { errors: ['States.ALL'], resultPath: '$.errorInfo' });
    recordScanError.next(notifyOne);
    scanOne.next(notifyOne);
    notifyOne.next(accountDone);

    const mapState = new sfn.DistributedMap(this, 'ScanAllAccounts', {
      itemsPath: '$.discovery.targetAccounts',
      itemSelector: {
        accountId: sfn.JsonPath.stringAt('$$.Map.Item.Value.accountId'),
        emailSubscribed: sfn.JsonPath.stringAt('$$.Map.Item.Value.emailSubscribed'),
        cycleTimestamp: sfn.JsonPath.stringAt('$.discovery.cycleTimestamp'),
        ttl: sfn.JsonPath.numberAt('$.discovery.historyTtl'),
      },
      maxConcurrency: config.mapMaxConcurrency,
      // Children catch scan failures themselves, so a child only fails if
      // recording its failure also failed. A few of those don't stop the
      // run; more than this share fails it (and PipelineFailed fires).
      toleratedFailurePercentage: config.scanToleratedFailurePercent,
      // The scanner can run for up to 15 minutes, longer than an Express
      // workflow allows.
      mapExecutionType: sfn.StateMachineType.STANDARD,
      resultPath: sfn.JsonPath.DISCARD,
    });
    mapState.itemProcessor(scanOne);

    // ---- (3) Metrics from the summaries in DynamoDB ----------------------
    const publishMetrics = new tasks.LambdaInvoke(this, 'PublishMetrics', {
      lambdaFunction: props.metricsFn,
      payloadResponseOnly: true,
      // Replaced by retryLambdaServiceErrors (adds jitter and throttling).
      retryOnServiceExceptions: false,
      payload: sfn.TaskInput.fromObject({
        // The list this run started with, not the deployed accounts.json, so
        // a deploy partway through a scan can't change what the run expects.
        accounts: sfn.JsonPath.objectAt('$.discovery.targetAccounts'),
        cycleTimestamp: sfn.JsonPath.stringAt('$.discovery.cycleTimestamp'),
      }),
      resultPath: '$.metrics',
    });
    retryLambdaServiceErrors(publishMetrics);
    // The publisher raises when DynamoDB or CloudWatch keeps failing (for
    // example, unprocessed history keys or PutMetricData throttling), so
    // retry the step instead of failing the whole cycle. Re-running it is
    // safe: it re-reads the same summaries and overwrites the same status
    // item, and every alarm and graph uses Maximum, so duplicate datapoints
    // don't change any value.
    publishMetrics.addRetry({
      errors: ['States.TaskFailed'],
      interval: cdk.Duration.seconds(10),
      maxAttempts: 2,
      backoffRate: 2,
      jitterStrategy: sfn.JitterType.FULL,
    });


    // Removed-account cleanup, last, while the run lock is still held so no
    // scanner is writing rows at the same time. A failed cleanup is caught
    // and doesn't fail the scan; the CleanupIssue alarm reports it.
    const cleanupRemoved = new tasks.LambdaInvoke(this, 'CleanupRemovedAccounts', {
      lambdaFunction: props.cleanupFn,
      payloadResponseOnly: true,
      retryOnServiceExceptions: false,
      resultPath: '$.cleanup',
    });
    retryLambdaServiceErrors(cleanupRemoved);
    cleanupRemoved.addCatch(new sfn.Pass(this, 'CleanupFailedContinue'), {
      errors: ['States.ALL'], resultPath: '$.cleanupError',
    });

    // ---- (5) The run, wrapped so the lock is always released --------------
    const skipped = new sfn.Succeed(this, 'SkippedAnotherRunInProgress', {
      comment: 'Another scan holds the run lock; this run ends without scanning.',
    });
    const lockFree = new sfn.Choice(this, 'AnotherRunInProgress')
      .when(sfn.Condition.booleanEquals('$.discovery.skipped', true), skipped)
      .otherwise(mapState.next(publishMetrics).next(cleanupRemoved));

    const cycle = new sfn.Parallel(this, 'RunScanCycle', { resultPath: sfn.JsonPath.DISCARD });
    cycle.branch(discover.next(lockFree));

    const failed = new sfn.Fail(this, 'ScanCycleFailed', {
      errorPath: '$.cycleError.Error',
      causePath: '$.cycleError.Cause',
    });
    cycle.addCatch(this.releaseLock('ReleaseRunLockAfterFailure', historyTable).next(failed), {
      errors: ['States.ALL'],
      resultPath: '$.cycleError',
    });

    const definition = cycle.next(this.releaseLock('ReleaseRunLock', historyTable));

    this.stateMachine = new sfn.StateMachine(this, 'StateMachine', {
      stateMachineName: `${config.appName}-${config.envName}-monitoring`,
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      stateMachineType: sfn.StateMachineType.STANDARD,
      timeout: RUN_TIMEOUT,
      tracingEnabled: true,
      logs: {
        destination: new logs.LogGroup(this, 'SfnLogs', {
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        }),
        // Every step, for troubleshooting, but not the input or output
        // data (account IDs, results).
        level: sfn.LogLevel.ALL,
        includeExecutionData: false,
      },
    });

    // CountNotificationFailure publishes NotificationsFailed directly.
    // PutMetricData can't be resource-scoped, so it's limited to this
    // solution's namespace (as for the Lambda roles).
    this.stateMachine.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': METRICS_NAMESPACE } },
    }));

    // The role has a fixed name, so the Notification stack can build its ARN
    // for the notification handler's invoke policy without referring to this
    // stack (see invoke-restriction.ts).
    (this.stateMachine.role.node.defaultChild as iam.CfnRole).roleName = stateMachineRoleName(config);

    // Only this state machine may invoke the functions it runs: each gets a
    // resource-based policy that denies lambda:InvokeFunction and
    // lambda:InvokeAsync to every other
    // principal, so a direct invoke (even by an admin) can't send owner
    // emails, write scan results or delete rows. Distributed Map children
    // run with the parent's role. The notification handler's policy is in the
    // Notification stack, with the function.
    const stateMachineOnly: Array<[string, lambda.IFunction]> = [
      ['Orchestrator', this.orchestratorFn],
      ['Scanner', props.scannerFn],
      ['Metrics', props.metricsFn],
      ['Cleanup', props.cleanupFn],
    ];
    for (const [name, fn] of stateMachineOnly) {
      denyInvokeExcept(this, `${name}InvokePolicy`, fn, this.stateMachine.role.roleArn);
    }

    // EventBridge schedule trigger.
    new events.Rule(this, 'Schedule', {
      ruleName: `${config.appName}-${config.envName}-schedule`,
      description: 'Triggers the RDS/Aurora version monitoring cycle',
      schedule: events.Schedule.expression(config.scheduleExpression),
      targets: [new targets.SfnStateMachine(this.stateMachine)],
    });
  }

  /**
   * Summary: A state that deletes the run lock, but only if this execution
   *   holds it. If the lock already expired and another run took it, the
   *   condition fails and is ignored, so this run never releases someone
   *   else's lock. A run that skipped (another run held the lock) also lands
   *   here and leaves the holder's lock alone.
   * Args: id - state name; table - the history table.
   * Returns: a chain that starts at the delete and ends in a Pass, so more
   *   states can follow it.
   */
  private releaseLock(id: string, table: dynamodb.ITable): sfn.Chain {
    const release = new tasks.DynamoDeleteItem(this, id, {
      table,
      key: {
        AccountId: tasks.DynamoAttributeValue.fromString(LOCK_KEY.AccountId),
        CycleTimestamp: tasks.DynamoAttributeValue.fromString(LOCK_KEY.CycleTimestamp),
      },
      conditionExpression: 'ExecutionArn = :me',
      expressionAttributeValues: {
        ':me': tasks.DynamoAttributeValue.fromString(sfn.JsonPath.stringAt('$$.Execution.Id')),
      },
      resultPath: sfn.JsonPath.DISCARD,
    });
    release.addRetry({
      errors: ['DynamoDB.ProvisionedThroughputExceededException', 'DynamoDB.RequestLimitExceeded',
        'DynamoDB.InternalServerErrorException', 'DynamoDB.ThrottlingException'],
      interval: cdk.Duration.seconds(2),
      maxAttempts: 5,
      backoffRate: 2,
      jitterStrategy: sfn.JitterType.FULL,
    });
    const done = new sfn.Pass(this, `${id}Done`);
    release.addCatch(done, { errors: ['DynamoDB.ConditionalCheckFailedException'], resultPath: sfn.JsonPath.DISCARD });
    release.next(done);
    return sfn.Chain.custom(release, [done], done);
  }
}
