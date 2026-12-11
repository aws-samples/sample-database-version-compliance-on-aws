/**
 * Date: August 29, 2026 (multiple topics and reconciler: October 13, 2026)
 * Summary: Owner alert topics and their email subscriptions.
 *   - Topics: one per OWNERS_PER_TOPIC (180) distinct owner emails, at least
 *     one. Topic 1 is the original <prefix>-alerts (same construct ID, so it's
 *     never replaced); more are <prefix>-alerts-002, ... Each is encrypted with
 *     the AWS-managed SNS key and accepts TLS publishes only. The notification
 *     handler publishes every alert to every topic; filter policies on the
 *     accountId message attribute deliver it to that account's owners only.
 *   - Subscriptions: not CloudFormation resources. A deploy-time custom
 *     resource (SubscriptionReconciler) compares owners.json, built here from
 *     cdk.json, with what's subscribed in SNS and changes only what differs,
 *     so an edit anywhere in cdk.json affects only the emails edited.
 *   An owner can cover at most 150 accounts (SNS's limit on filter policy
 *   values); synth fails with the owner named if one covers more.
 * Inputs: NotificationTopicProps (config, versionlibLayer).
 * Outputs: topics (sns.Topic[]), topic (the first).
 */

import * as cdk from 'aws-cdk-lib';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { lambdaLogGroup, restrictLogsToOwnGroup } from './log-group';

/** Owners placed per topic; leaves room under SNS's 200 filter policies per topic. */
export const OWNERS_PER_TOPIC = 180;
/** SNS's limit on the values in one filter policy, so accounts per owner. */
export const MAX_ACCOUNTS_PER_OWNER = 150;
/** Where the reconciler reads the owners file (from its layer). */
export const OWNERS_FILE = '/opt/owners.json';

export interface OwnerEntry {
  email: string;
  accounts: string[];
}

/**
 * Summary: Build owners.json: each distinct owner email (lower-cased) with
 *   the sorted account IDs it receives alerts for, in first-appearance order.
 * Args: config.
 * Returns: { owners: OwnerEntry[] }.
 * Exceptions: Error naming the owner if one covers more than 150 accounts.
 */
export function buildOwnersFile(config: AppConfig): { owners: OwnerEntry[] } {
  const accountsByEmail = new Map<string, Set<string>>();
  for (const account of config.targetAccounts) {
    for (const raw of account.ownerEmails) {
      const email = raw.trim().toLowerCase();
      if (!accountsByEmail.has(email)) accountsByEmail.set(email, new Set());
      accountsByEmail.get(email)!.add(account.accountId);
    }
  }
  const owners: OwnerEntry[] = [];
  for (const [email, ids] of accountsByEmail) {
    if (ids.size > MAX_ACCOUNTS_PER_OWNER) {
      throw new Error(
        `Owner ${email} covers ${ids.size} accounts, but an SNS filter policy holds at most ` +
          `${MAX_ACCOUNTS_PER_OWNER}. Split it into more than one address (for example, a list per ` +
          'business unit), each covering 150 accounts or fewer.'
      );
    }
    owners.push({ email, accounts: Array.from(ids).sort() });
  }
  return { owners };
}

/** Number of alerts topics for an owner count: one per 180 owners, at least one. */
export function topicCount(owners: number): number {
  return Math.max(1, Math.ceil(owners / OWNERS_PER_TOPIC));
}

/** Write owners.json into a content-named temp directory for a layer asset. */
function writeOwnersAsset(body: string): string {
  const hash = crypto.createHash('sha256').update(body).digest('hex').slice(0, 16);
  // Semgrep flags the path and fs calls below as user-controlled. They aren't:
  // the path is the OS temp dir, a fixed folder name and a SHA-256 hex hash of
  // the contents, so it can't contain '../'. The contents come from cdk.json
  // at synth time, not from outside input.
  const dir = path.join(os.tmpdir(), 'rds-version-monitor-owners', hash);  // nosemgrep: path-join-resolve-traversal
  fs.mkdirSync(dir, { recursive: true });  // nosemgrep: detect-non-literal-fs-filename
  fs.writeFileSync(path.join(dir, 'owners.json'), body);  // nosemgrep: detect-non-literal-fs-filename, path-join-resolve-traversal
  return dir;
}

export interface NotificationTopicProps {
  readonly config: AppConfig;
  /** Shared library layer (logging and AWS helpers for the reconciler). */
  readonly versionlibLayer: lambda.LayerVersion;
}

/**
 * Summary: The alerts topics plus the subscription reconciler.
 * Attributes: topics - every alerts topic in order; topic - the first.
 * Functions: constructor.
 */
export class NotificationTopic extends Construct {
  public readonly topics: sns.Topic[];
  public readonly topic: sns.Topic;

  constructor(scope: Construct, id: string, props: NotificationTopicProps) {
    super(scope, id);
    const { config } = props;
    const prefix = `${config.appName}-${config.envName}`;
    const ownersFile = buildOwnersFile(config);
    const count = topicCount(ownersFile.owners.length);

    // AWS-managed SNS encryption at rest. Passing masterKey as undefined does
    // NOT enable encryption by default, so it's set explicitly.
    const managedKey = kms.Alias.fromAliasName(this, 'SnsManagedKey', 'alias/aws/sns');
    this.topics = [];
    for (let i = 1; i <= count; i++) {
      const number = String(i).padStart(3, '0');
      const topic = new sns.Topic(this, i === 1 ? 'Topic' : `Topic${number}`, {
        topicName: i === 1 ? `${prefix}-alerts` : `${prefix}-alerts-${number}`,
        displayName: 'RDS/Aurora Version Compliance Alerts',
        masterKey: managedKey,
      });
      // Enforce TLS for all publishers (encryption in transit).
      topic.addToResourcePolicy(new iam.PolicyStatement({
        sid: 'EnforceTLS',
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sns:Publish'],
        resources: [topic.topicArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }));
      this.topics.push(topic);
    }
    this.topic = this.topics[0];

    if (config.communicationChannels.includes('email')) {
      new SubscriptionReconciler(this, 'Subscriptions', {
        config,
        topics: this.topics,
        ownersJson: JSON.stringify(ownersFile, null, 2) + '\n',
        versionlibLayer: props.versionlibLayer,
      });
    }
  }
}

interface SubscriptionReconcilerProps {
  readonly config: AppConfig;
  readonly topics: sns.Topic[];
  readonly ownersJson: string;
  readonly versionlibLayer: lambda.LayerVersion;
}

/**
 * Summary: Custom resource that reconciles the owner email subscriptions on
 *   every deploy (see src/lambdas/subscription_reconciler). owners.json ships
 *   in its own layer (stored in the CDK asset bucket, private and
 *   encrypted); its hash is a resource
 *   property, so any change to owners or accounts triggers a reconcile. The
 *   work runs in isComplete, which the Provider framework calls until done,
 *   for up to 2 hours.
 */
class SubscriptionReconciler extends Construct {
  constructor(scope: Construct, id: string, props: SubscriptionReconcilerProps) {
    super(scope, id);
    const { config } = props;
    const prefix = `${config.appName}-${config.envName}`;
    const ownersHash = crypto.createHash('sha256').update(props.ownersJson).digest('hex');

    const ownersLayer = new lambda.LayerVersion(this, 'OwnersLayer', {
      code: lambda.Code.fromAsset(writeOwnersAsset(props.ownersJson)),
      compatibleRuntimes: [lambda.Runtime.PYTHON_3_14],
      description: 'RDS version monitor: owner emails and their accounts, generated from cdk.json',
    });

    const fn = (handler: string, name: string) => new lambda.Function(this, name, {
      functionName: `${prefix}-subscriptions-${name.toLowerCase()}`,
      runtime: lambda.Runtime.PYTHON_3_14,
      handler: `index.${handler}`,
      code: lambda.Code.fromAsset(path.join(__dirname, '../lambdas/subscription_reconciler')),
      layers: [props.versionlibLayer, ownersLayer],
      timeout: cdk.Duration.minutes(10),
      memorySize: 256,
      logGroup: lambdaLogGroup(this, `${name}LogGroup`, `${prefix}-subscriptions-${name.toLowerCase()}`,
        logs.RetentionDays.THREE_MONTHS),
      environment: {
        OWNERS_FILE,
        SUBSCRIPTION_MAX_REMOVED_PERCENT: String(config.subscriptionMaxRemovedPercent),
        LOG_LEVEL: 'INFO',
      },
    });
    const onEvent = fn('on_event', 'OnEvent');
    const isComplete = fn('is_complete', 'IsComplete');
    // Each logs only to its own log group (no AWS managed policy).
    restrictLogsToOwnGroup(onEvent);
    restrictLogsToOwnGroup(isComplete);

    // Only the subscription actions it calls, on these topics and their
    // subscriptions (subscription ARNs are <topicArn>:<id>).
    const resources = props.topics.flatMap((t) => [t.topicArn, `${t.topicArn}:*`]);
    isComplete.addToRolePolicy(new iam.PolicyStatement({
      actions: ['sns:ListSubscriptionsByTopic', 'sns:GetSubscriptionAttributes', 'sns:Subscribe',
        'sns:Unsubscribe', 'sns:SetSubscriptionAttributes'],
      resources,
    }));

    const provider = new cr.Provider(this, 'Provider', {
      onEventHandler: onEvent,
      isCompleteHandler: isComplete,
      queryInterval: cdk.Duration.seconds(30),
      totalTimeout: cdk.Duration.hours(2),
    });
    const resource = new cdk.CustomResource(this, 'Resource', {
      serviceToken: provider.serviceToken,
      resourceType: 'Custom::OwnerEmailSubscriptions',
      properties: {
        TopicArns: props.topics.map((t) => t.topicArn),
        OwnersHash: ownersHash,
        // Changes on every synth, so every deploy runs the reconciler (for example, to
        // re-send an expired confirmation email) even when the owner list is unchanged.
        DeployedAt: new Date().toISOString(),
      },
    });
    for (const t of props.topics) resource.node.addDependency(t);
  }
}
