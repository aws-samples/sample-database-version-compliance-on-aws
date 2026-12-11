/**
 * Date: August 29, 2026
 * Summary: DynamoDB construct for the RDS Version Monitoring System. Creates the
 *   three tables (detail compliance, history, acknowledgments),
 *   AWS-managed encryption at rest, on-demand billing,
 *   and TTL where applicable. Compliance rows: written by the scanner, read by
 *   the notification handler and widget, deleted by cleanup. History: the run
 *   lock (orchestrator), per-account cycle summaries (scanner), NotifiedAt
 *   markers (notification handler) and the scan-status item (metrics
 *   publisher). Planned upgrades: written by the widget, read by the handler,
 *   deleted by cleanup.
 * Inputs: DynamoDBProps (appName, envName).
 * Outputs: complianceTable, historyTable, ackTable.
 */

import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import { Construct } from 'constructs';

export interface DynamoDBProps {
  readonly appName: string;
  readonly envName: string;
}

/**
 * Summary: Provisions the three DynamoDB tables used by the system.
 * Attributes: complianceTable, historyTable, ackTable.
 * Functions: constructor (defines the tables).
 */
export class DynamoDBConstruct extends Construct {
  public readonly complianceTable: dynamodb.Table;
  public readonly historyTable: dynamodb.Table;
  public readonly ackTable: dynamodb.Table;

  constructor(scope: Construct, id: string, props: DynamoDBProps) {
    super(scope, id);
    const prefix = `${props.appName}-${props.envName}`;

    // Detail compliance table. Retained on stack delete to protect data.
    this.complianceTable = new dynamodb.Table(this, 'ComplianceTable', {
      tableName: `${prefix}-RDSVersionCompliance`,
      partitionKey: { name: 'AccountId', type: dynamodb.AttributeType.STRING },
      // Sort key attribute is named ResourceId, but the scanner writes the
      // resource ARN into it (globally unique: encodes region + type + name).
      // The bare identifier is not unique within an account (instance vs
      // cluster, or same name across regions) and would collide, dropping
      // records. Storing the ARN as the value keeps the key unique without a
      // key-schema change.
      sortKey: { name: 'ResourceId', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      // DeleteTable fails until protection is turned off, so a mistaken or
      // malicious delete can't remove the table (see README Clean up).
      deletionProtection: true,
    });

    // History table for trend analysis; TTL-aged.
    this.historyTable = new dynamodb.Table(this, 'HistoryTable', {
      tableName: `${prefix}-RDSVersionComplianceHistory`,
      partitionKey: { name: 'AccountId', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'CycleTimestamp', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      timeToLiveAttribute: 'ttl',
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      // DeleteTable fails until protection is turned off, so a mistaken or
      // malicious delete can't remove the table (see README Clean up).
      deletionProtection: true,
    });

    // Acknowledgment/suppression table.
    this.ackTable = new dynamodb.Table(this, 'AckTable', {
      tableName: `${prefix}-RDSVersionMonitoringAck`,
      partitionKey: { name: 'AccountId', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'ResourceId', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      // Planned upgrades are entered by people and can't be rebuilt from a
      // scan, so they can be restored to any point in the last 35 days.
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      // DeleteTable fails until protection is turned off, so a mistaken or
      // malicious delete can't remove the table (see README Clean up).
      deletionProtection: true,
    });
  }
}
