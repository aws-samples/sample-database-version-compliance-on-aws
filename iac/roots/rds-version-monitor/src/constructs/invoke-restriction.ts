/**
 * Date: October 22, 2026
 * Summary: The invoke restriction shared by every function the scan state
 *   machine runs: a resource-based policy that denies lambda:InvokeFunction
 *   and lambda:InvokeAsync to every principal except the state machine's
 *   role. The role has a fixed
 *   name, so a stack that doesn't contain the state machine (the Notification
 *   stack, for the notification handler) can build its ARN without a
 *   cross-stack reference, which would make the two stacks depend on each
 *   other. Each policy then lives in the same stack as its function, so a
 *   function never exists without it.
 * Inputs: the app config, a function and the ARN of the role allowed to
 *   invoke it.
 * Outputs: the role name / ARN, and the policy resource.
 */

import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';

/**
 * Summary: The scan state machine role's fixed name,
 *   `<appName>-<envName>-state-machine`.
 * Args: config - the app config.
 * Returns: the role name.
 */
export function stateMachineRoleName(config: AppConfig): string {
  return `${config.appName}-${config.envName}-state-machine`;
}

/**
 * Summary: The scan state machine role's ARN, built from its fixed name in
 *   the given stack's account and partition. Matching by ARN means the
 *   condition still holds if the role is ever recreated with the same name,
 *   and before the role exists it matches nothing, so the deny applies to
 *   everyone (fail closed).
 * Args: scope - any construct in the stack; config - the app config.
 * Returns: the role ARN (a token that renders per partition and account).
 */
export function stateMachineRoleArn(scope: Construct, config: AppConfig): string {
  return cdk.Stack.of(scope).formatArn({
    service: 'iam', region: '', resource: 'role', resourceName: stateMachineRoleName(config),
  });
}

/**
 * Summary: Attach a resource-based policy to a function that denies
 *   lambda:InvokeFunction and lambda:InvokeAsync, on the function and every
 *   qualified form of it
 *   ($LATEST, versions, aliases), to every principal whose aws:PrincipalArn
 *   isn't the allowed role. An explicit deny wins over any identity-based
 *   allow, so even an admin can't invoke the function directly.
 *   AWS::Lambda::ResourcePolicy has no CDK construct in this version, so
 *   it's a raw CloudFormation resource. AWS advises not to mix it with
 *   AWS::Lambda::Permission resources on the same function; these functions
 *   have none. A function has one resource policy, so create only one per
 *   function.
 * Args: scope, id - where to create it; fn - the function; allowedRoleArn -
 *   the only principal that may invoke it.
 * Returns: the policy resource.
 */
export function denyInvokeExcept(scope: Construct, id: string, fn: lambda.IFunction,
  allowedRoleArn: string): cdk.CfnResource {
  const policy = new cdk.CfnResource(scope, id, {
    type: 'AWS::Lambda::ResourcePolicy',
    properties: {
      ResourceArn: fn.functionArn,
      PolicyDocument: {
        Version: '2012-10-17',
        Statement: [{
          Sid: 'OnlyTheScanStateMachine',
          Effect: 'Deny',
          Principal: '*',
          // InvokeAsync is the deprecated asynchronous API. It's a separate
          // IAM action, so it's denied too; the state machine doesn't use it.
          Action: ['lambda:InvokeFunction', 'lambda:InvokeAsync'],
          // The function and every qualified form of it, so a caller can't
          // get past the deny by adding a qualifier.
          Resource: [fn.functionArn, `${fn.functionArn}:*`],
          Condition: { ArnNotEquals: { 'aws:PrincipalArn': allowedRoleArn } },
        }],
      },
    },
  });
  // CDK's built-in template check uses a resource list bundled with
  // aws-cdk-lib that predates this resource type; CloudFormation itself
  // supports it (it's in the public registry).
  cdk.Validations.of(policy).acknowledge({
    id: 'CloudFormation-Validate::F3006',
    reason: 'AWS::Lambda::ResourcePolicy is a public CloudFormation resource type; the bundled resource list ' +
      'used by CDK validation is older than it.',
  });
  return policy;
}
