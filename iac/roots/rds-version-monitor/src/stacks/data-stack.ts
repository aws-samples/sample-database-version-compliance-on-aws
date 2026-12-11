/**
 * Date: August 29, 2026
 * Summary: DataStack holds the stateful, rarely-changed resources: the three
 *   DynamoDB tables and the versionlib Lambda layer. Isolated from compute churn
 *   so notification/compute iteration cannot threaten data (blast-radius).
 * Inputs: DataStackProps (config).
 * Outputs: Stack exposing complianceTable, historyTable, ackTable, versionlibLayer.
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { AppConfig } from '../utils/config';
import { DynamoDBConstruct } from '../constructs/dynamodb';
import { VersionlibLayer } from '../constructs/versionlib-layer';

export interface DataStackProps extends cdk.StackProps {
  readonly config: AppConfig;
}

export class DataStack extends cdk.Stack {
  public readonly complianceTable: dynamodb.Table;
  public readonly historyTable: dynamodb.Table;
  public readonly ackTable: dynamodb.Table;
  public readonly versionlibLayer: lambda.LayerVersion;

  constructor(scope: Construct, id: string, props: DataStackProps) {
    super(scope, id, props);

    const tables = new DynamoDBConstruct(this, 'Tables', {
      appName: props.config.appName,
      envName: props.config.envName,
    });
    this.complianceTable = tables.complianceTable;
    this.historyTable = tables.historyTable;
    this.ackTable = tables.ackTable;

    this.versionlibLayer = new VersionlibLayer(this, 'Versionlib', {
      appName: props.config.appName,
      envName: props.config.envName,
    }).layer;

    new cdk.CfnOutput(this, 'ComplianceTableName', { value: this.complianceTable.tableName });
    new cdk.CfnOutput(this, 'HistoryTableName', { value: this.historyTable.tableName });
    new cdk.CfnOutput(this, 'AckTableName', { value: this.ackTable.tableName });
  }
}
