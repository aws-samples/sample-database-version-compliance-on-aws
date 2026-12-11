#!/usr/bin/env node
/**
 * Date: August 29, 2026
 * Summary: CDK application entry point for the multi-account RDS & Aurora
 *   Version Monitoring System. Reads deployment configuration from cdk.json
 *   context (including the monitoring account ID and the target-account list),
 *   checks it against AWS limits, builds every stack (see build-app.ts), and
 *   checks the synthesized templates before anything deploys. All stacks
 *   deploy to the monitoring account and Region.
 * Inputs: cdk.json context (via getConfig).
 * Outputs: A synthesized CloudFormation app.
 */

import 'source-map-support/register';
import * as cdk from 'aws-cdk-lib';
import { getConfig } from './utils/config';
import { buildApp } from './build-app';
import { validateAssembly, validateConfigLimits } from './utils/validate';

const app = new cdk.App();
const config = getConfig(app);
// Fail at synth, with the setting to fix, before anything deploys.
validateConfigLimits(config);
buildApp(app, config);
validateAssembly(app.synth());
