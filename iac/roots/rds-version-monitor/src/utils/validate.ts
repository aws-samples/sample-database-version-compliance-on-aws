/**
 * Date: October 13, 2026
 * Summary: Checks that run at `cdk synth`, before anything deploys, for AWS
 *   limits the configuration could hit. Each problem names the setting or
 *   stack to fix, and all problems are reported together.
 *   - validateConfigLimits (before the stacks are built): the Distributed
 *     Map's item list fits Step Functions' 256 KiB state limit with room.
 *   - validateAssembly (after synth): every stack has at most 450 resources,
 *     not counting the CDK CLI's metadata resource (CloudFormation allows
 *     500), and every Lambda function's environment is under 4 KB.
 *   Other limits are checked where the values are built: account IDs,
 *   duplicates, emails and numeric settings in config.ts; 150 accounts per
 *   owner in sns-topic.ts; the IAM managed-policy quota in account-scanner.ts.
 * Inputs: AppConfig; the synthesized CloudAssembly.
 * Outputs: none; throws on a problem.
 */

import * as cxapi from 'aws-cdk-lib/cx-api';
import { AppConfig } from './config';

/** Headroom under CloudFormation's 500 resources per stack. */
export const MAX_RESOURCES_PER_STACK = 450;
/**
 * The resource the CDK CLI adds to every stack for version reporting. It isn't
 * counted, so a full alarm stack (450 alarms plus this one) passes; with it the
 * stack is still far under CloudFormation's 500.
 */
const CDK_METADATA_TYPE = 'AWS::CDK::Metadata';
/** Headroom under Step Functions' 256 KiB per state. */
export const MAX_MAP_ITEMS_BYTES = 200 * 1024;
/** Lambda's limit on a function's environment variables. */
export const MAX_LAMBDA_ENV_BYTES = 4 * 1024;

/**
 * Summary: Estimate the size of the account list the orchestrator returns
 *   for the Distributed Map (the largest value in the run's state).
 * Args: config.
 * Returns: bytes.
 */
export function mapItemsBytes(config: AppConfig): number {
  const items = config.targetAccounts.map((t) => ({ accountId: t.accountId, emailSubscribed: false }));
  return JSON.stringify({ skipped: false, targetAccounts: items, cycleTimestamp: '2026-01-01T00:00:00.000000+00:00',
    historyTtl: 0 }).length;
}

/**
 * Summary: Config checks that don't need the synthesized templates.
 * Args: config.
 * Returns: None.
 * Exceptions: Error listing every problem.
 */
export function validateConfigLimits(config: AppConfig): void {
  const problems: string[] = [];
  const bytes = mapItemsBytes(config);
  if (bytes > MAX_MAP_ITEMS_BYTES) {
    problems.push(
      `targetAccounts: the scan's account list would be about ${Math.round(bytes / 1024)} KiB, over the ` +
        `${MAX_MAP_ITEMS_BYTES / 1024} KiB this app allows (Step Functions' limit is 256 KiB per state). ` +
        'That is roughly 4,000 accounts; split the estate across monitoring Regions or accounts.'
    );
  }
  if (problems.length > 0) throw new Error(`cdk.json configuration problems:\n- ${problems.join('\n- ')}`);
}

/** Byte length of a Lambda environment as deployed (tokens counted as their template JSON). */
function envBytes(variables: Record<string, unknown>): number {
  return Object.entries(variables).reduce((n, [k, v]) =>
    n + k.length + (typeof v === 'string' ? v.length : JSON.stringify(v).length), 0);
}

/**
 * Summary: Checks on the synthesized templates.
 * Args: assembly - the result of app.synth().
 * Returns: None.
 * Exceptions: Error listing every problem, naming the stack and resource.
 */
export function validateAssembly(assembly: cxapi.CloudAssembly): void {
  const problems: string[] = [];
  for (const stack of assembly.stacks) {
    const resources: Record<string, any> = (stack.template && stack.template.Resources) || {};
    const count = Object.values(resources).filter((r) => r?.Type !== CDK_METADATA_TYPE).length;
    if (count > MAX_RESOURCES_PER_STACK) {
      problems.push(`${stack.stackName} has ${count} resources, over the ${MAX_RESOURCES_PER_STACK} this app ` +
        'allows (CloudFormation\'s limit is 500 per stack).');
    }
    for (const [id, res] of Object.entries(resources)) {
      if (res.Type !== 'AWS::Lambda::Function') continue;
      const vars = res.Properties?.Environment?.Variables;
      if (vars && envBytes(vars) > MAX_LAMBDA_ENV_BYTES) {
        problems.push(`${stack.stackName}/${id}: environment variables are about ${envBytes(vars)} bytes, over ` +
          `Lambda's ${MAX_LAMBDA_ENV_BYTES}-byte limit.`);
      }
    }
  }
  if (problems.length > 0) throw new Error(`Synthesized stacks exceed AWS limits:\n- ${problems.join('\n- ')}`);
}
