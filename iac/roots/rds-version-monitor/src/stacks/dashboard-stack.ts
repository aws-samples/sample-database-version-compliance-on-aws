/**
 * Date: August 29, 2026
 * Summary: DashboardStack — the DBA presentation layer: the custom widget Lambda
 *   and the CloudWatch dashboard. Consumes the compliance table and the
 *   versionlib layer from DataStack. Isolated from data/compute so dashboard
 *   iteration has a small blast radius.
 * Inputs: DashboardStackProps (config, complianceTable, layer).
 * Outputs: Stack (dashboard is a side effect; widget fn exposed).
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { AppConfig } from '../utils/config';
import { Widget } from '../constructs/widget';
import { ComplianceDashboard } from '../constructs/dashboard';

export interface DashboardStackProps extends cdk.StackProps {
  readonly config: AppConfig;
  readonly complianceTable: dynamodb.Table;
  readonly ackTable: dynamodb.Table;
  /** History table, for the widget's failed-scan banner. */
  readonly historyTable: dynamodb.Table;
  readonly versionlibLayer: lambda.LayerVersion;
}

export class DashboardStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: DashboardStackProps) {
    super(scope, id, props);

    const widget = new Widget(this, 'Widget', {
      config: props.config,
      complianceTable: props.complianceTable,
      ackTable: props.ackTable,
      historyTable: props.historyTable,
      versionlibLayer: props.versionlibLayer,
    });

    new ComplianceDashboard(this, 'Dashboard', {
      config: props.config,
      widgetFn: widget.fn,
    });
  }
}
