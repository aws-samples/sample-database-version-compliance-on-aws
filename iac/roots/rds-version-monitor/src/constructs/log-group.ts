/**
 * Date: August 29, 2026
 * Summary: Helper to create an explicit CloudWatch LogGroup for a Lambda with a
 *   given retention, using the current (non-deprecated) `logGroup` API. Default
 *   retention is 7 days for application logs.
 * Inputs: scope, id, logGroupName, optional retention.
 * Outputs: a logs.LogGroup.
 */

import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';

/**
 * Summary: Limit a Lambda function's logging permission to its own log group.
 *   Lambda's default role carries the AWS managed AWSLambdaBasicExecutionRole
 *   policy, which can create and write to any log group in the account. Every
 *   function here has an explicit log group, so its role only needs to create
 *   streams and write events in that one group. Removes the managed policy
 *   (keeping the role's logical ID) and grants exactly that.
 * Args: fn - a function created with an explicit logGroup.
 * Returns: None.
 * Exceptions: Error if the function has no role or log group to scope to.
 */
export function restrictLogsToOwnGroup(fn: lambda.Function): void {
  const role = fn.role as iam.Role | undefined;
  const cfnRole = role?.node.defaultChild as iam.CfnRole | undefined;
  if (!role || !cfnRole) throw new Error(`${fn.node.path}: no role to scope logging permissions on`);
  // Clearing the L1 property (rather than a raw template override) also lets
  // cdk-nag see that the managed policy is gone.
  cfnRole.managedPolicyArns = undefined;
  fn.logGroup.grantWrite(role);
}

export function lambdaLogGroup(
  scope: Construct,
  id: string,
  functionName: string,
  retention: logs.RetentionDays = logs.RetentionDays.ONE_WEEK
): logs.LogGroup {
  return new logs.LogGroup(scope, id, {
    logGroupName: `/aws/lambda/${functionName}`,
    retention,
    removalPolicy: cdk.RemovalPolicy.DESTROY,
  });
}
