/**
 * Date: August 29, 2026
 * Summary: NotificationStack — the highest-churn layer: the SNS alerts topics with per-owner
 *   filter policies, the notification handler, the estate-wide ScanFailed
 *   alarm (per-account alarms live in the Alarms-NNN stacks), and (when operatorEmails is set) the operator alerts topic. Isolated so notification iteration cannot affect data or compute
 *   (blast-radius). Exposes notificationFn for the ComputeStack's state machine
 *   to invoke.
 * Inputs: NotificationStackProps (config, complianceTable, ackTable, layer).
 * Outputs: Stack exposing topics (and topic, the first one), notificationFn and
 *   operatorTopic.
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sns from 'aws-cdk-lib/aws-sns';
import { AppConfig } from '../utils/config';
import { NotificationTopic } from '../constructs/sns-topic';
import { NotificationHandler } from '../constructs/notification-handler';
import { Alarms } from '../constructs/alarms';
import { OperatorTopic } from '../constructs/operator-topic';

export interface NotificationStackProps extends cdk.StackProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.Table;
  readonly ackTable: dynamodb.Table;
  readonly historyTable: dynamodb.Table;
  readonly versionlibLayer: lambda.LayerVersion;
}

export class NotificationStack extends cdk.Stack {
  /** The first alerts topic. */
  public readonly topic: sns.Topic;
  /** Every alerts topic (one per 180 owners). */
  public readonly topics: sns.Topic[];
  public readonly notificationFn: lambda.Function;
  /** Operator alerts topic; only created when operatorEmails is set. */
  public readonly operatorTopic?: sns.Topic;

  constructor(scope: Construct, id: string, props: NotificationStackProps) {
    super(scope, id, props);

    if (props.config.operatorEmails.length > 0) {
      this.operatorTopic = new OperatorTopic(this, 'Operator', { config: props.config }).topic;
    }

    const topicConstruct = new NotificationTopic(this, 'Topic', {
      config: props.config,
      versionlibLayer: props.versionlibLayer,
    });
    this.topic = topicConstruct.topic;
    this.topics = topicConstruct.topics;

    const handler = new NotificationHandler(this, 'Handler', {
      config: props.config,
      topics: this.topics,
      complianceTable: props.complianceTable,
      ackTable: props.ackTable,
      historyTable: props.historyTable,
      versionlibLayer: props.versionlibLayer,
    });
    this.notificationFn = handler.fn;

    new Alarms(this, 'Alarms', { config: props.config, operatorTopic: this.operatorTopic });

    new cdk.CfnOutput(this, 'TopicArn', { value: this.topic.topicArn });
  }
}
