/**
 * Date: October 13, 2026
 * Summary: Operator alert topic for the people who run the solution (not the
 *   account owners). The pipeline-health alarms (ScanFailed, PipelineFailed,
 *   ScanOverdue, NotificationsFailed, SetupCheck, CleanupIssue) publish to it
 *   as alarm actions. CloudWatch
 *   alarm actions can't publish to a topic encrypted with the AWS-managed
 *   alias/aws/sns key, so this topic uses its own customer managed KMS key with
 *   automatic rotation. The key and topic only accept CloudWatch alarm
 *   publishes from this account. Created only when operatorEmails is set.
 * Inputs: OperatorTopicProps (config).
 * Outputs: topic (sns.Topic).
 */

import * as cdk from 'aws-cdk-lib';
import * as crypto from 'crypto';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';

export interface OperatorTopicProps {
  readonly config: AppConfig;
}

/**
 * Summary: KMS-encrypted SNS topic plus one email subscription per operator.
 * Attributes: topic - the operator alerts topic; key - its encryption key.
 * Functions: constructor.
 */
export class OperatorTopic extends Construct {
  public readonly topic: sns.Topic;
  public readonly key: kms.Key;

  /**
   * Summary: Create the key, the topic with its policy, and the operator
   *   email subscriptions.
   * Args: scope, id, props.
   * Returns: None.
   * Exceptions: None.
   */
  constructor(scope: Construct, id: string, props: OperatorTopicProps) {
    super(scope, id);
    const { config } = props;
    const stack = cdk.Stack.of(this);
    const prefix = `${config.appName}-${config.envName}`;
    const cloudwatch = new iam.ServicePrincipal('cloudwatch.amazonaws.com');
    const sourceAccount = { 'aws:SourceAccount': stack.account };

    // The key protects only alarm notifications, which are regenerated on the
    // next state change, so it's deleted (after the 7-day KMS waiting period)
    // with the stack rather than retained.
    this.key = new kms.Key(this, 'Key', {
      description: `Encrypts the ${prefix} operator alerts topic`,
      enableKeyRotation: true,
      pendingWindow: cdk.Duration.days(7),
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    // CloudWatch needs the key to publish an alarm notification to the topic.
    this.key.addToResourcePolicy(new iam.PolicyStatement({
      sid: 'AllowCloudWatchAlarmsFromThisAccount',
      principals: [cloudwatch],
      actions: ['kms:Decrypt', 'kms:GenerateDataKey*'],
      resources: ['*'],
      conditions: { StringEquals: sourceAccount },
    }));

    this.topic = new sns.Topic(this, 'Topic', {
      topicName: `${prefix}-operator-alerts`,
      displayName: 'RDS Version Monitor - Operator Alerts',
      masterKey: this.key,
      enforceSSL: true,
    });
    // enforceSSL creates a topic policy, which replaces SNS's default policy,
    // so CloudWatch's publish permission has to be granted explicitly. Scoped
    // to this solution's alarms in this account.
    this.topic.addToResourcePolicy(new iam.PolicyStatement({
      sid: 'AllowThisSolutionsAlarms',
      principals: [cloudwatch],
      actions: ['sns:Publish'],
      resources: [this.topic.topicArn],
      conditions: {
        StringEquals: sourceAccount,
        ArnLike: {
          'aws:SourceArn': `arn:${stack.partition}:cloudwatch:${stack.region}:${stack.account}:alarm:${prefix}-*`,
        },
      },
    }));

    for (const email of config.operatorEmails) {
      // Logical ID from a hash of the address, so adding or removing one
      // operator never changes another's subscription.
      const uid = crypto.createHash('sha256').update(email).digest('hex').slice(0, 12);
      new sns.Subscription(this, `Sub-${uid}`, {
        topic: this.topic,
        protocol: sns.SubscriptionProtocol.EMAIL,
        endpoint: email,
      });
    }
  }
}
