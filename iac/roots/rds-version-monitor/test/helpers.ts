/**
 * Date: August 29, 2026
 * Summary: Test helpers that build a CDK App seeded with representative cdk.json
 *   context so stacks can be synthesized and asserted with aws-cdk-lib assertions.
 * Inputs: optional context overrides.
 * Outputs: an initialized cdk.App and the resolved AppConfig.
 */

import * as cdk from 'aws-cdk-lib';
import { AppConfig, getConfig } from '../src/utils/config';

export const BASE_CONTEXT: Record<string, unknown> = {
  appName: 'rds-version-monitor',
  envName: 'test',
  monitoringAccountId: '111111111111',
  region: 'us-east-1',
  scheduleExpression: 'rate(1 day)',
  crossAccountRoleName: 'RDSVersionMonitoringRole',
  externalId: 'blank',
  targetAccounts: [
    { accountId: '222222222222', ownerEmails: ['a@example.com'] },
    { accountId: '333333333333', regions: ['us-east-1'], ownerEmails: ['b@example.com'] },
  ],
  Communication_Channel: 'email',
  thresholds: { eolCount: 1, outdatedMinorCount: 1, outdatedMajorCount: 1 },
  minorVersionThreshold: 3,
  mapMaxConcurrency: 20,
};

export function makeApp(overrides: Record<string, unknown> = {}): { app: cdk.App; config: AppConfig } {
  const app = new cdk.App({ context: { ...BASE_CONTEXT, ...overrides } });
  const config = getConfig(app);
  return { app, config };
}

/**
 * Summary: Build the whole app exactly as app.ts does (same stack names and
 *   wiring) and synthesize it.
 * Args: overrides - cdk.json context overrides.
 * Returns: the CloudAssembly.
 */
export function synthFull(overrides: Record<string, unknown> = {}) {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const { buildApp } = require('../src/build-app');
  const { app, config } = makeApp(overrides);
  buildApp(app, config);
  return app.synth();
}
