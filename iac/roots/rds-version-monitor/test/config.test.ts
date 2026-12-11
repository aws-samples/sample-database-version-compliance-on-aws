/**
 * Date: August 29, 2026
 * Summary: Tests for the config loader/parsers: channel
 *   parsing/normalization, account-ID validation, and fail-closed behavior.
 * Inputs: None.
 * Outputs: Jest test results.
 */

import { parseChannels, isValidAccountId, getConfig, periodFromSchedule } from '../src/utils/config';
import { makeApp } from './helpers';
import { Duration } from 'aws-cdk-lib';

describe('config parsers', () => {
  test('parseChannels normalizes and dedups', () => {
    expect(parseChannels('email')).toEqual(['email']);
    expect(parseChannels(' EMAIL , email ')).toEqual(['email']);
  });

  test('parseChannels rejects unknown channels', () => {
    expect(() => parseChannels('email, carrierpigeon')).toThrow(/Invalid/);
    // Teams/Slack are no longer supported channels.
    expect(() => parseChannels('teams')).toThrow(/Invalid/);
    expect(() => parseChannels('email, slack')).toThrow(/Invalid/);
  });

  test('parseChannels fails closed on missing/blank/empty (no silent default)', () => {
    expect(() => parseChannels('blank')).toThrow(/required/);
    expect(() => parseChannels('')).toThrow(/required/);
    expect(() => parseChannels('   ')).toThrow(/required/);
    expect(() => parseChannels(undefined)).toThrow(/required/);
  });

  test('isValidAccountId enforces 12 digits', () => {
    expect(isValidAccountId('123456789012')).toBe(true);
    expect(isValidAccountId('12345')).toBe(false);
    expect(isValidAccountId('abcdefghijkl')).toBe(false);
  });

  test('getConfig fails closed on missing monitoringAccountId', () => {
    expect(() => makeApp({ monitoringAccountId: 'blank' }).config).toThrow(/monitoringAccountId/);
  });

  test('getConfig fails closed on empty targetAccounts', () => {
    expect(() => makeApp({ targetAccounts: [] }).config).toThrow(/targetAccounts/);
  });

  test('getConfig rejects a chat channel (teams/slack no longer supported)', () => {
    expect(() => makeApp({ Communication_Channel: 'teams' }).config).toThrow(/Invalid/);
  });

  test('periodFromSchedule derives metric period from rate() expressions', () => {
    expect(periodFromSchedule('rate(1 day)').toSeconds()).toBe(Duration.days(1).toSeconds());
    expect(periodFromSchedule('rate(6 hours)').toSeconds()).toBe(Duration.hours(6).toSeconds());
    expect(periodFromSchedule('rate(30 minutes)').toSeconds()).toBe(Duration.minutes(30).toSeconds());
  });

  test('periodFromSchedule defaults cron/unrecognized to 1 day', () => {
    expect(periodFromSchedule('cron(0 8 * * ? *)').toSeconds()).toBe(Duration.days(1).toSeconds());
    expect(periodFromSchedule('garbage').toSeconds()).toBe(Duration.days(1).toSeconds());
  });

  test('getConfig sets metricPeriod from scheduleExpression', () => {
    const { config } = makeApp({ scheduleExpression: 'rate(1 day)' });
    expect(config.metricPeriod.toSeconds()).toBe(Duration.days(1).toSeconds());
  });

  test('extendedSupportEngines defaults to the open-source eligible engines', () => {
    const { config } = makeApp();
    expect(config.extendedSupportEngines).toEqual([
      'aurora-postgresql', 'aurora-mysql', 'postgres', 'mysql',
    ]);
  });

  test('extendedSupportEngines is overridable and normalized/deduped from context', () => {
    const { config } = makeApp({
      extendedSupportEngines: ['Aurora-PostgreSQL', ' aurora-mysql ', 'aurora-mysql'],
    });
    expect(config.extendedSupportEngines).toEqual(['aurora-postgresql', 'aurora-mysql']);
  });
});

describe('operatorEmails', () => {
  test('optional, defaults to none', () => {
    expect(makeApp().config.operatorEmails).toEqual([]);
  });
  test('trims and de-duplicates addresses', () => {
    const { config } = makeApp({ operatorEmails: [' ops@example.com', 'ops@example.com', 'oncall@example.com'] });
    expect(config.operatorEmails).toEqual(['ops@example.com', 'oncall@example.com']);
  });
  test('rejects a non-list or an invalid address with the bad value named', () => {
    expect(() => makeApp({ operatorEmails: 'ops@example.com' })).toThrow(/must be a list/);
    expect(() => makeApp({ operatorEmails: ['ops@example.com', 'not-an-email'] })).toThrow(/not-an-email/);
  });
});

describe('ScanOverdue window', () => {
  const hours = (schedule: string, extra: Record<string, unknown> = {}) =>
    makeApp({ scheduleExpression: schedule, ...extra }).config;
  test('rate() schedules use the interval plus 2 hours', () => {
    expect(hours('rate(1 day)').scanOverdueHours).toBe(26);
    expect(hours('rate(6 hours)').scanOverdueHours).toBe(8);
    expect(hours('rate(30 minutes)').scanOverdueHours).toBe(3);
  });
  test('cron() falls back to a daily window with a warning', () => {
    const config = hours('cron(0 6 * * ? *)');
    expect(config.scanOverdueHours).toBe(26);
    expect(config.scanOverdueWarning).toMatch(/staleScanAlarmHours/);
  });
  test('staleScanAlarmHours overrides the window and clears the warning', () => {
    const config = hours('cron(0 6 ? * MON *)', { staleScanAlarmHours: 170 - 2 });
    expect(config.scanOverdueHours).toBe(168);
    expect(config.scanOverdueWarning).toBeUndefined();
  });
  test('windows longer than an alarm can watch fail with a clear message', () => {
    expect(() => hours('rate(7 days)')).toThrow(/at most 168/);
    expect(() => hours('rate(1 day)', { staleScanAlarmHours: 200 })).toThrow(/at most 168/);
    expect(() => hours('rate(1 day)', { staleScanAlarmHours: 0 })).toThrow(/whole number/);
  });
});

describe('Synth-time validation', () => {
  const cdk = require('aws-cdk-lib');
  const sns = require('aws-cdk-lib/aws-sns');
  const lambda = require('aws-cdk-lib/aws-lambda');
  const { validateAssembly, validateConfigLimits, mapItemsBytes } = require('../src/utils/validate');
  const account = (i: number) => ({ accountId: String(i).padStart(12, '0'), ownerEmails: ['team@example.com'] });

  test('duplicate account IDs fail with both positions named', () => {
    expect(() => makeApp({ targetAccounts: [account(1), account(2), account(1)] }))
      .toThrow(/targetAccounts\[2\]\.accountId 000000000001 is already listed at targetAccounts\[0\]/);
  });

  test('invalid owner emails fail with the account and address named', () => {
    expect(() => makeApp({ targetAccounts: [{ accountId: '222222222222', ownerEmails: ['ok@example.com', 'nope'] }] }))
      .toThrow(/targetAccounts\[0\] \(222222222222\) has invalid ownerEmails: nope/);
  });

  test('the scan account list stays well under 256 KiB at 2,000 accounts', () => {
    const { config } = makeApp({ targetAccounts: Array.from({ length: 2000 }, (_, i) => account(i + 1)) });
    expect(mapItemsBytes(config)).toBeLessThan(110 * 1024);
    expect(() => validateConfigLimits(config)).not.toThrow();
  });

  test('a list too large for one run fails with a clear message', () => {
    const { config } = makeApp({ targetAccounts: Array.from({ length: 5000 }, (_, i) => account(i + 1)) });
    expect(() => validateConfigLimits(config)).toThrow(/targetAccounts: the scan's account list would be about/);
  });

  test('a stack over 450 resources fails, naming the stack', () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, 'Big');
    for (let i = 0; i < 451; i++) new sns.Topic(stack, `T${i}`);
    expect(() => validateAssembly(app.synth())).toThrow(/Big has 45\d resources, over the 450/);
  });

  test('a Lambda environment over 4 KB fails, naming the function', () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, 'Env');
    new lambda.Function(stack, 'Fn', {
      runtime: lambda.Runtime.PYTHON_3_14, handler: 'index.handler', code: lambda.Code.fromInline('x'),
      environment: { BIG: 'x'.repeat(5000) },
    });
    expect(() => validateAssembly(app.synth())).toThrow(/Env\/Fn[0-9A-F]+: environment variables are about/);
  });

  test('the real app at 2,000 accounts passes every check', () => {
    const { synthFull } = require('./helpers');
    const assembly = synthFull({
      targetAccounts: Array.from({ length: 2000 }, (_, i) => ({
        accountId: String(i + 1).padStart(12, '0'), ownerEmails: [`team${Math.floor(i / 5)}@example.com`] })),
      managedPoliciesPerRoleQuota: 25,
    });
    expect(() => validateAssembly(assembly)).not.toThrow();
  });

  test('a full alarm stack passes with the metadata resource the CDK CLI adds', () => {
    // The CLI turns on version reporting, which adds AWS::CDK::Metadata to
    // every stack; makeApp's plain cdk.App doesn't, so build the app here.
    const { BASE_CONTEXT } = require('./helpers');
    const { buildApp } = require('../src/build-app');
    const app = new cdk.App({
      analyticsReporting: true,
      context: { ...BASE_CONTEXT, targetAccounts: Array.from({ length: 150 }, (_, i) => account(i + 1)) },
    });
    buildApp(app, getConfig(app));
    const assembly = app.synth();
    const alarmStack = assembly.stacks.find((s: any) => s.stackName.endsWith('-Alarms-001'));
    const types = Object.values(alarmStack.template.Resources).map((r: any) => r.Type);
    expect(types.filter((t) => t === 'AWS::CloudWatch::Alarm')).toHaveLength(450);
    expect(types).toContain('AWS::CDK::Metadata');
    expect(() => validateAssembly(assembly)).not.toThrow();
  });
});

describe('crossAccountRoleName', () => {
  test('defaults to RDSVersionMonitoringRole and accepts plain role names', () => {
    expect(makeApp({ crossAccountRoleName: 'blank' }).config.crossAccountRoleName).toBe('RDSVersionMonitoringRole');
    expect(makeApp({ crossAccountRoleName: 'Team_RDS-Monitor.v2' }).config.crossAccountRoleName)
      .toBe('Team_RDS-Monitor.v2');
  });

  test.each(['*', 'Admin*', 'RDS?Role', 'a/b', 'x'.repeat(65)])('rejects %s', (name) => {
    expect(() => makeApp({ crossAccountRoleName: name }).config).toThrow(/crossAccountRoleName/);
  });
});

describe('subscriptionMaxRemovedPercent', () => {
  test('defaults to 20 and reaches the reconciler', () => {
    expect(makeApp({}).config.subscriptionMaxRemovedPercent).toBe(20);
    expect(makeApp({ subscriptionMaxRemovedPercent: 100 }).config.subscriptionMaxRemovedPercent).toBe(100);
  });

  test('rejects values outside 0-100', () => {
    expect(() => makeApp({ subscriptionMaxRemovedPercent: 150 }).config).toThrow(/subscriptionMaxRemovedPercent/);
  });
});


describe('Names, Regions, ExternalId and thresholds are validated at synth', () => {
  const cfg = (overrides: Record<string, unknown>) => makeApp(overrides).config;

  test('appName and envName accept letters, digits and hyphens', () => {
    expect(cfg({ appName: 'rds-monitor2', envName: 'prod-eu' })).toMatchObject({
      appName: 'rds-monitor2', envName: 'prod-eu' });
    expect(cfg({ appName: 'blank', envName: 'blank' })).toMatchObject({
      appName: 'rds-version-monitor', envName: 'dev' });
  });

  test.each([
    ['appName', '*'], ['appName', 'rds*'], ['appName', 'rds_monitor'], ['appName', '1rds'], ['appName', 'a b'],
    ['envName', '*'], ['envName', 'dev?'], ['envName', 'dev/1'], ['envName', 'dev.1'],
  ])('rejects %s %p', (key, value) => {
    expect(() => cfg({ [key]: value })).toThrow(new RegExp(`"${key}"`));
  });

  test('appName and envName together must fit a 64-character function name', () => {
    // 39 characters of "<appName>-<envName>" is the most that fits.
    expect(() => cfg({ appName: 'a'.repeat(30), envName: 'b'.repeat(8) })).not.toThrow();
    expect(() => cfg({ appName: 'a'.repeat(30), envName: 'b'.repeat(9) })).toThrow(/too long together/);
  });

  test('region and per-account regions must be Region names', () => {
    expect(cfg({ region: 'us-gov-west-1' }).region).toBe('us-gov-west-1');
    expect(() => cfg({ region: 'us-east1' })).toThrow(/"region" "us-east1"/);
    const target = (regions: unknown[]) => [{ accountId: '222222222222', ownerEmails: ['a@example.com'], regions }];
    expect(cfg({ targetAccounts: target(['eu-central-2', 'ap-southeast-1']) }).targetAccounts[0].regions)
      .toEqual(['eu-central-2', 'ap-southeast-1']);
    expect(() => cfg({ targetAccounts: target(['us-east-1', 'useast2']) }))
      .toThrow(/targetAccounts\[0\]\.regions\[1\] "useast2"/);
  });

  test('externalId must meet STS rules, or be blank', () => {
    expect(cfg({ externalId: 'e2986cf9-3936-4e7b-91d8-2b6d5f101cc9' }).externalId)
      .toBe('e2986cf9-3936-4e7b-91d8-2b6d5f101cc9');
    expect(cfg({ externalId: '' }).externalId).toBeUndefined();
    expect(cfg({ externalId: 'blank' }).externalId).toBeUndefined();
    for (const bad of ['x', 'has space', 'semi;colon', 'x'.repeat(1225)]) {
      expect(() => cfg({ externalId: bad })).toThrow(/"externalId"/);
    }
  });

  test('thresholds must be whole numbers of 1 or more', () => {
    expect(cfg({ thresholds: { eolCount: 2 } }).thresholds)
      .toEqual({ eolCount: 2, outdatedMinorCount: 1, outdatedMajorCount: 1 });
    for (const bad of [0, -1, 1.5, 'abc']) {
      expect(() => cfg({ thresholds: { outdatedMinorCount: bad } })).toThrow(/thresholds\.outdatedMinorCount/);
    }
    expect(() => cfg({ thresholds: [1, 1, 1] })).toThrow(/"thresholds" must be an object/);
  });

  test('minorVersionThreshold is a whole number of 0 or more, and "blank" means the default', () => {
    expect(cfg({ minorVersionThreshold: 'blank' }).minorVersionThreshold).toBe(0);
    expect(cfg({ minorVersionThreshold: 3 }).minorVersionThreshold).toBe(3);
    for (const bad of [-1, 2.5, 'two']) {
      expect(() => cfg({ minorVersionThreshold: bad })).toThrow(/minorVersionThreshold/);
    }
  });
});
