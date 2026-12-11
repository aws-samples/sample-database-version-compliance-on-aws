/**
 * Date: October 13, 2026
 * Summary: Full-scale synthesis test: the real app (build-app.ts) at 2,000
 *   target accounts and 400 distinct owner emails. Checks that every stack
 *   stays under the resource limit, alarms are split across 14 stacks with
 *   unique names, the right number of alerts topics exist, and the state
 *   machine payload and IAM policies fit. Also snapshots the logical IDs of
 *   the stateful and identity-bearing resources, so a refactor that would
 *   replace them fails here first (AWS CDK best practice).
 * Inputs: None.
 * Outputs: Jest test results.
 */
import { synthFull, makeApp } from './helpers';
import { validateAssembly, mapItemsBytes } from '../src/utils/validate';

const ACCOUNTS = 2000;
const OWNERS = 400;
const targetAccounts = Array.from({ length: ACCOUNTS }, (_, i) => ({
  accountId: String(i + 1).padStart(12, '0'),
  ownerEmails: [`team${i % OWNERS}@example.com`],
}));

describe(`The app at ${ACCOUNTS} accounts and ${OWNERS} owners`, () => {
  const assembly = synthFull({ targetAccounts, managedPoliciesPerRoleQuota: 25 });
  const stacks = assembly.stacks;
  const resources = (name: string) => stacks.find((s) => s.stackName.endsWith(name))!.template.Resources as Record<string, any>;
  const ofType = (type: string) => stacks.flatMap((s) =>
    Object.values(s.template.Resources as Record<string, any>).filter((r) => r.Type === type));

  test('passes every synth-time limit check', () => {
    expect(() => validateAssembly(assembly)).not.toThrow();
    for (const s of stacks) expect(Object.keys(s.template.Resources).length).toBeLessThanOrEqual(450);
  });

  test('4 core stacks plus 14 alarm stacks', () => {
    const names = stacks.map((s) => s.stackName);
    expect(names.filter((n) => /-Alarms-\d{3}$/.test(n))).toHaveLength(14);
    expect(names).toEqual(expect.arrayContaining([
      'rds-version-monitor-test-Data', 'rds-version-monitor-test-Notification',
      'rds-version-monitor-test-Compute', 'rds-version-monitor-test-Dashboard']));
  });

  test('6,000 per-account alarms with unique names, plus the estate and pipeline alarms', () => {
    const names = ofType('AWS::CloudWatch::Alarm').map((a) => a.Properties.AlarmName as string);
    const perAccount = names.filter((n) => /-A\d{3}-/.test(n));
    expect(perAccount).toHaveLength(6000);
    expect(new Set(names).size).toBe(names.length);
  });

  test('3 alerts topics for 400 owners, one reconciler, no owner subscription resources', () => {
    const topics = Object.values(resources('-Notification')).filter((r) => r.Type === 'AWS::SNS::Topic');
    expect(topics.map((t) => t.Properties.TopicName).sort()).toEqual([
      'rds-version-monitor-test-alerts', 'rds-version-monitor-test-alerts-002', 'rds-version-monitor-test-alerts-003']);
    expect(ofType('Custom::OwnerEmailSubscriptions')).toHaveLength(1);
    expect(ofType('AWS::SNS::Subscription')).toHaveLength(0);
  });

  test('the scan account list fits Step Functions state with room to spare', () => {
    const { config } = makeApp({ targetAccounts, managedPoliciesPerRoleQuota: 25 });
    expect(mapItemsBytes(config)).toBeLessThan(110 * 1024);
  });

  test('the scanner\'s AssumeRole grants fit within 25 managed policies', () => {
    const policies = Object.values(resources('-Compute')).filter((r) => r.Type === 'AWS::IAM::ManagedPolicy');
    expect(policies.length).toBeGreaterThan(19);
    expect(policies.length).toBeLessThanOrEqual(24); // one slot is the Lambda execution policy
  });

  test('stateful and identity-bearing resources keep their logical IDs', () => {
    const ids = (stack: string, type: string) =>
      Object.entries(resources(stack)).filter(([, r]) => r.Type === type).map(([id]) => id).sort();
    expect(ids('-Data', 'AWS::DynamoDB::Table')).toMatchInlineSnapshot(`
[
  "TablesAckTableC34F47DD",
  "TablesComplianceTable42131F3C",
  "TablesHistoryTableA0C18509",
]
`);
    expect(ids('-Notification', 'AWS::SNS::Topic')[0]).toBe('Topic85E630E2');
  });
});
