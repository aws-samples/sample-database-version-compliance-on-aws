/**
 * Date: August 29, 2026
 * Summary: Loads and validates deployment configuration for the RDS & Aurora
 *   Version Monitoring System from the CDK `cdk.json` context. The monitoring
 *   account ID and the target-account list are the source of truth here; the
 *   scanner role's sts:AssumeRole policy is generated from `targetAccounts`.
 * Inputs: CDK App context (cdk.json `context` block).
 * Outputs: A validated `AppConfig` object consumed by app.ts and the stacks.
 */

import * as cdk from 'aws-cdk-lib';
import {
  AccountGroup,
  assignAccountGroups,
  DEFAULT_ACCOUNTS_PER_GROUP,
  MAX_ACCOUNTS_PER_GROUP,
} from './account-groups';

/** A single account to be scanned, with optional region scoping and its owners. */
export interface TargetAccount {
  readonly accountId: string;
  /** If omitted, the scanner enumerates all enabled regions for the account. */
  readonly regions?: string[];
  /** Owner notification endpoints (email addresses) for this account. */
  readonly ownerEmails: string[];
}

/** Per-alarm count thresholds (whole numbers, 1 or more); an alarm fires when its count is >= the value. */
export interface Thresholds {
  readonly eolCount: number;
  readonly outdatedMinorCount: number;
  readonly outdatedMajorCount: number;
}

/**
 * Summary: Fully-resolved, validated application configuration.
 * Attributes: deployment identity, schedule, cross-account access, target
 *   accounts, notification channels, and alarm thresholds.
 */
export interface AppConfig {
  readonly appName: string;
  readonly envName: string;
  readonly monitoringAccountId: string;
  readonly region: string;
  readonly scheduleExpression: string;
  /** Metric/alarm period derived from scheduleExpression so buckets align with the cycle cadence. */
  readonly metricPeriod: cdk.Duration;
  readonly crossAccountRoleName: string;
  readonly externalId?: string;
  readonly targetAccounts: TargetAccount[];
  readonly communicationChannels: string[];
  readonly thresholds: Thresholds;
  readonly minorVersionThreshold: number;
  /** Accounts scanned in parallel by the Distributed Map (default 50, 1-1000). */
  readonly mapMaxConcurrency: number;
  /**
   * Share of per-account child workflows (0-100) that may fail without
   * failing the whole run (default 10). A child only fails when even its
   * failure record couldn't be written.
   */
  readonly scanToleratedFailurePercent: number;
  /**
   * Removed-account cleanup deletes nothing in a run that would remove more
   * than 5 accounts and more than this share (0-100, default 20) of the
   * accounts in DynamoDB.
   */
  readonly cleanupMaxRemovedPercent: number;
  /** Mass-unsubscribe guard for the subscription reconciler (0-100, default 20). */
  readonly subscriptionMaxRemovedPercent: number;
  /**
   * The account's IAM "Managed policies per role" quota (default 20, up to 25
   * with an increase). Bounds how many target accounts the scanner role can
   * hold; synth fails with a clear message if targetAccounts needs more.
   */
  readonly managedPoliciesPerRoleQuota: number;
  /**
   * How many accounts each dashboard account group holds (default 100, 1-500).
   * The per-account bar graphs show one group at a time, picked from the
   * dashboard's account-group dropdown.
   */
  readonly accountsPerGroup: number;
  /** targetAccounts split into groups of accountsPerGroup, in cdk.json order. */
  readonly accountGroups: AccountGroup[];
  /**
   * Engines to plot on the per-engine "Extended Support by Engine" dashboard
   * graph. Only open-source engines (MySQL/PostgreSQL and their Aurora variants)
   * are eligible for RDS Extended Support; commercial engines would always be
   * zero. Overridable via cdk.json context "extendedSupportEngines".
   */
  readonly extendedSupportEngines: string[];
  /**
   * Optional addresses for the people who run the solution (not account
   * owners). When set, the pipeline-health alarms email them through a
   * dedicated operator topic. Empty = the alarms show on the dashboard only.
   */
  readonly operatorEmails: string[];
  /**
   * Hours without a completed scan before the ScanOverdue alarm fires: the
   * schedule interval plus 2 hours for rate() schedules, or
   * staleScanAlarmHours from cdk.json (required to be accurate for cron()).
   */
  readonly scanOverdueHours: number;
  /** Set when scanOverdueHours fell back to a default the user should review. */
  readonly scanOverdueWarning?: string;
}

/**
 * Summary: Parse an optional integer setting within a range.
 * Args: raw (context value), key (for the error message), def, min, max.
 * Returns: the integer, or def when unset.
 * Exceptions: Error naming the key and the allowed range.
 */
function parseIntSetting(raw: unknown, key: string, def: number, min: number, max: number): number {
  if (raw === undefined || raw === null || raw === '' || raw === BLANK) return def;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < min || n > max) {
    throw new Error(`cdk.json context "${key}" must be an integer from ${min} to ${max}.`);
  }
  return n;
}

/** Upper bound for count thresholds (a typo guard, far above any real estate). */
const MAX_THRESHOLD = 100000;

/** Hourly periods a CloudWatch alarm can evaluate (7 days). */
export const MAX_SCAN_OVERDUE_HOURS = 168;
/** Grace period added to the schedule interval before a scan counts as overdue. */
const SCAN_OVERDUE_GRACE_HOURS = 2;

/** IAM role name characters (no wildcards), 1-64 long. */
const ROLE_NAME_RE = /^[A-Za-z0-9+=,.@_-]{1,64}$/;

/**
 * Summary: Parse crossAccountRoleName. It becomes part of the scanner's
 *   sts:AssumeRole resource ARNs, so a wildcard such as "*" or "Admin*" would
 *   let the scanner assume any matching role in every target account.
 * Args: raw - the context value.
 * Returns: the role name (default RDSVersionMonitoringRole).
 * Exceptions: Error if it isn't a valid IAM role name.
 */
export function parseRoleName(raw: unknown): string {
  const name = optional(raw) ?? 'RDSVersionMonitoringRole';
  if (!ROLE_NAME_RE.test(name)) {
    throw new Error(`cdk.json context "crossAccountRoleName" "${name}" must be a plain IAM role name ` +
      '(letters, digits and +=,.@_- only, up to 64 characters; no wildcards).');
  }
  return name;
}

/**
 * appName and envName become part of stack, function, role, table, topic and
 * alarm names, and of IAM conditions such as the operator topic's
 * `alarm:<appName>-<envName>-*`. Letters, digits and hyphens only (the
 * strictest of those name rules, CloudFormation stack names), so no
 * wildcard can widen a condition; appName must start with a letter (stack
 * names do).
 */
const APP_NAME_RE = /^[A-Za-z][A-Za-z0-9-]*$/;
const ENV_NAME_RE = /^[A-Za-z0-9-]+$/;
/** The longest name built from them: Lambda function names allow 64 characters. */
const LONGEST_NAME_SUFFIX = '-subscriptions-iscomplete';
const MAX_FUNCTION_NAME = 64;

/**
 * Summary: Parse appName and envName (see APP_NAME_RE).
 * Args: rawApp, rawEnv - the context values.
 * Returns: { appName, envName } (defaults rds-version-monitor and dev).
 * Exceptions: Error naming the setting if a value has other characters, or
 *   if together they make a function name longer than 64 characters.
 */
export function parseNames(rawApp: unknown, rawEnv: unknown): { appName: string; envName: string } {
  const appName = optional(rawApp) ?? 'rds-version-monitor';
  const envName = optional(rawEnv) ?? 'dev';
  if (!APP_NAME_RE.test(appName)) {
    throw new Error(`cdk.json context "appName" "${appName}" must start with a letter and use only letters, ` +
      'digits and hyphens.');
  }
  if (!ENV_NAME_RE.test(envName)) {
    throw new Error(`cdk.json context "envName" "${envName}" must use only letters, digits and hyphens.`);
  }
  // The error below prints <appName>-<envName> as a placeholder in a synth
  // error on the terminal. It isn't HTML (semgrep html-in-template-string).
  const longest = `${appName}-${envName}${LONGEST_NAME_SUFFIX}`;
  if (longest.length > MAX_FUNCTION_NAME) {
    throw new Error(`cdk.json context "appName" and "envName" are too long together: "${longest}" is ` +
      `${longest.length} characters, and Lambda function names allow ${MAX_FUNCTION_NAME}. Keep ` +
      `"<appName>-<envName>" to ${MAX_FUNCTION_NAME - LONGEST_NAME_SUFFIX.length} characters or fewer.`);  // nosemgrep: html-in-template-string
  }
  return { appName, envName };
}

/** An AWS Region name, such as us-east-1, eu-central-2 or us-gov-west-1. */
// Not vulnerable to ReDoS (semgrep detect-redos): each (-[a-z]+) group must
// start with '-' and can only end before the next '-', so there is one way
// to match any input and no catastrophic backtracking. The input is a Region
// name from cdk.json, checked at synth time.
const REGION_RE = /^[a-z]{2}(-[a-z]+)+-\d+$/;

/**
 * Summary: Check a Region name.
 * Args: value, key (for the error message).
 * Returns: the Region name.
 * Exceptions: Error naming the setting if it isn't a Region name.
 */
function parseRegion(value: unknown, key: string): string {
  const region = String(value ?? '').trim();
  if (!REGION_RE.test(region)) {  // nosemgrep: detect-redos
    throw new Error(`cdk.json context ${key} "${region}" must be an AWS Region name, such as us-east-1.`);
  }
  return region;
}

/**
 * The characters and length STS accepts for an ExternalId (AssumeRole API
 * reference: 2-1224 characters of letters, digits and +=,.@:/-).
 */
const EXTERNAL_ID_RE = /^[\w+=,.@:/-]{2,1224}$/;

/**
 * Summary: Parse the optional externalId. A value STS would reject makes
 *   every scan fail with an AssumeRole error, so it's caught at synth.
 * Args: raw - the context value.
 * Returns: the ExternalId, or undefined when unset ("blank" or empty).
 * Exceptions: Error if it doesn't meet STS's rules.
 */
export function parseExternalId(raw: unknown): string | undefined {
  const value = optional(raw);
  if (value !== undefined && !EXTERNAL_ID_RE.test(value)) {
    throw new Error('cdk.json context "externalId" must be 2 to 1224 characters of letters, digits and ' +
      '+=,.@:/- (STS rejects anything else), or "" (empty) for none.');
  }
  return value;
}

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

/** True if the value looks like a single email address. */
export function isValidEmail(value: unknown): boolean {
  return typeof value === 'string' && EMAIL_RE.test(value.trim());
}

/**
 * Summary: Parse the optional operatorEmails context value.
 * Args: raw - the context value (array of strings, or absent).
 * Returns: a de-duplicated list of addresses (empty when not set).
 * Exceptions: Error if it isn't an array or an entry isn't an email address.
 */
export function parseOperatorEmails(raw: unknown): string[] {
  if (raw === undefined || raw === null || raw === '' || raw === BLANK) return [];
  // `cdk synth -c operatorEmails='["a@example.com"]'` passes the list as a string.
  if (typeof raw === 'string' && raw.trim().startsWith('[')) {
    try {
      raw = JSON.parse(raw);
    } catch {
      // Falls through to the "must be a list" error below.
    }
  }
  if (!Array.isArray(raw)) {
    throw new Error('cdk.json context "operatorEmails" must be a list of email addresses.');
  }
  const emails = raw.map((e) => String(e).trim());
  const bad = emails.filter((e) => !isValidEmail(e));
  if (bad.length > 0) {
    throw new Error(`cdk.json context "operatorEmails" has invalid address(es): ${bad.join(', ')}`);
  }
  return Array.from(new Set(emails));
}

/**
 * Summary: Work out how many hours without a completed scan should fire the
 *   ScanOverdue alarm. For rate() schedules it's the interval (rounded up to
 *   whole hours) plus a 2-hour grace period. cron() schedules can't be
 *   converted reliably, so staleScanAlarmHours is used if set; otherwise 26
 *   hours (a daily schedule) with a synth warning.
 * Args: scheduleExpression, raw - the staleScanAlarmHours context value.
 * Returns: { hours, warning? }.
 * Exceptions: Error if staleScanAlarmHours is invalid, or the result exceeds
 *   the 168 hourly periods an alarm can evaluate.
 */
export function scanOverdueHours(scheduleExpression: string, raw: unknown): { hours: number; warning?: string } {
  let hours: number;
  let warning: string | undefined;
  if (raw !== undefined && raw !== null && raw !== '' && raw !== BLANK) {
    hours = Number(raw);
    if (!Number.isInteger(hours) || hours < 1) {
      throw new Error('cdk.json context "staleScanAlarmHours" must be a whole number of hours (1 or more).');
    }
  } else if (/^rate\(/i.test(scheduleExpression.trim())) {
    const intervalHours = Math.ceil(periodFromSchedule(scheduleExpression).toSeconds() / 3600);
    hours = intervalHours + SCAN_OVERDUE_GRACE_HOURS;
  } else {
    hours = 24 + SCAN_OVERDUE_GRACE_HOURS;
    warning = `scheduleExpression "${scheduleExpression}" isn't a rate(), so the ScanOverdue alarm assumes a ` +
      `daily scan (${hours} hours). Set "staleScanAlarmHours" in cdk.json to your longest gap between ` +
      'scans plus a couple of hours.';
  }
  if (hours > MAX_SCAN_OVERDUE_HOURS) {
    throw new Error(
      `The ScanOverdue alarm would need ${hours} hours, but an alarm can watch at most ` +
        `${MAX_SCAN_OVERDUE_HOURS}. Scan at least every 6 days, or set "staleScanAlarmHours" to ` +
        `${MAX_SCAN_OVERDUE_HOURS} or less.`
    );
  }
  return { hours, warning };
}

/** Open-source engines eligible for RDS Extended Support (default graph set). */
export const DEFAULT_EXTENDED_SUPPORT_ENGINES = [
  'aurora-postgresql',
  'aurora-mysql',
  'postgres',
  'mysql',
];

// Email is the only supported notification channel. (Teams/Slack chat delivery
// was removed as untested; the parser rejects any other value, failing closed.)
const VALID_CHANNELS = ['email'];
const BLANK = 'blank';

/**
 * Summary: Parse the managedPoliciesPerRoleQuota context value. Defaults to
 *   IAM's default of 20; IAM allows up to 25 with a quota increase.
 * Args: raw - the context value.
 * Returns: an integer from 2 to 25.
 * Exceptions: Error if set to anything outside that range.
 */
function parseManagedPolicyQuota(raw: unknown): number {
  if (raw === undefined || raw === null || raw === '' || raw === BLANK) return 20;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 2 || n > 25) {
    throw new Error('cdk.json context "managedPoliciesPerRoleQuota" must be an integer from 2 to 25 (IAM default is 20).');
  }
  return n;
}

/**
 * Summary: Parse the accountsPerGroup context value. Defaults to 100.
 * Args: raw - the context value.
 * Returns: an integer from 1 to 500.
 * Exceptions: Error if set to anything outside that range.
 */
function parseAccountsPerGroup(raw: unknown): number {
  if (raw === undefined || raw === null || raw === '' || raw === BLANK) return DEFAULT_ACCOUNTS_PER_GROUP;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 1 || n > MAX_ACCOUNTS_PER_GROUP) {
    throw new Error(
      `cdk.json context "accountsPerGroup" must be an integer from 1 to ${MAX_ACCOUNTS_PER_GROUP} ` +
        '(a dashboard graph search returns at most 500 time series).'
    );
  }
  return n;
}

/** Treats the env framework's 'blank' sentinel and empty strings as undefined. */
function optional(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const v = value.trim();
  return v === '' || v === BLANK ? undefined : v;
}

/**
 * Summary: Derive a CloudWatch metric/alarm period from the EventBridge
 *   schedule expression so metric buckets align with how often data is
 *   published (one datapoint per cycle). A `rate(N unit)` maps directly to a
 *   Duration. `cron(...)` cannot be converted precisely, so we default to 1 day
 *   (the common case) — override by using a rate() expression if you need a
 *   different period.
 * Args: scheduleExpression - e.g. "rate(1 day)", "rate(6 hours)", "cron(...)".
 * Returns: cdk.Duration for the metric/alarm period.
 * Functions: none.
 * Exceptions: none (falls back to 1 day on anything unrecognized).
 */
export function periodFromSchedule(scheduleExpression: string): cdk.Duration {
  const m = /^rate\(\s*(\d+)\s+(second|minute|hour|day)s?\s*\)$/i.exec(scheduleExpression.trim());
  if (!m) {
    // cron() or unrecognized -> sensible default of 1 day.
    return cdk.Duration.days(1);
  }
  const n = Number(m[1]);
  switch (m[2].toLowerCase()) {
    case 'second': return cdk.Duration.seconds(n);
    case 'minute': return cdk.Duration.minutes(n);
    case 'hour': return cdk.Duration.hours(n);
    case 'day': return cdk.Duration.days(n);
    default: return cdk.Duration.days(1);
  }
}

/**
 * Summary: Parses the comma-separated `Communication_Channel` context value
 *   into a normalized, de-duplicated, validated list of channels. Email is the
 *   only supported channel.
 * Args: raw - the raw context string (e.g. "email").
 * Returns: string[] of lowercased channel names.
 * Exceptions: Error if an unknown channel is supplied.
 */
export function parseChannels(raw: unknown): string[] {
  // Fail closed: an unspecified/blank notification channel is a config error,
  // not something to guess. Defaulting could silently misdirect compliance
  // alerts, so require it explicitly.
  if (typeof raw !== 'string' || raw.trim() === '' || raw.trim() === BLANK) {
    throw new Error(
      'cdk.json context "Communication_Channel" is required and must list at least one channel ' +
        `(${VALID_CHANNELS.join(', ')}), e.g. "email".`
    );
  }
  const parsed = raw
    .split(',')
    .map((c) => c.trim().toLowerCase())
    .filter((c) => c.length > 0);
  const deduped = Array.from(new Set(parsed));
  const invalid = deduped.filter((c) => !VALID_CHANNELS.includes(c));
  if (invalid.length > 0) {
    throw new Error(
      `Invalid Communication_Channel value(s): ${invalid.join(', ')}. Valid: ${VALID_CHANNELS.join(', ')}`
    );
  }
  if (deduped.length === 0) {
    throw new Error('Communication_Channel resolved to an empty channel list.');
  }
  return deduped;
}

const ACCOUNT_ID_RE = /^\d{12}$/;

/** Validates a 12-digit AWS account ID. */
export function isValidAccountId(id: unknown): boolean {
  return typeof id === 'string' && ACCOUNT_ID_RE.test(id);
}

/**
 * Summary: Reads the CDK context and produces a validated AppConfig.
 *   Fails closed (throws) on missing/invalid required values.
 * Args: app - the CDK App whose node context holds cdk.json values.
 * Returns: AppConfig.
 * Functions: parseChannels, isValidAccountId, optional.
 * Exceptions: Error on missing monitoringAccountId, empty/invalid targetAccounts,
 *   or an invalid notification channel.
 */
export function getConfig(app: cdk.App): AppConfig {
  const ctx = (key: string): unknown => app.node.tryGetContext(key);

  const scheduleExpr = optional(ctx('scheduleExpression')) ?? 'rate(1 day)';

  const monitoringAccountId = optional(ctx('monitoringAccountId'));
  if (!monitoringAccountId) {
    throw new Error('cdk.json context "monitoringAccountId" is required.');
  }
  if (!isValidAccountId(monitoringAccountId)) {
    throw new Error(`monitoringAccountId "${monitoringAccountId}" must be a 12-digit AWS account ID.`);
  }

  const rawTargets = ctx('targetAccounts');
  if (!Array.isArray(rawTargets) || rawTargets.length === 0) {
    throw new Error('cdk.json context "targetAccounts" must be a non-empty array.');
  }
  const seenAccounts = new Map<string, number>();
  const targetAccounts: TargetAccount[] = rawTargets.map((t: any, i: number) => {
    if (!isValidAccountId(t?.accountId)) {
      throw new Error(`targetAccounts[${i}].accountId "${t?.accountId}" must be a 12-digit AWS account ID.`);
    }
    if (seenAccounts.has(t.accountId)) {
      throw new Error(`targetAccounts[${i}].accountId ${t.accountId} is already listed at ` +
        `targetAccounts[${seenAccounts.get(t.accountId)}]. List each account once, with all its owners.`);
    }
    seenAccounts.set(t.accountId, i);
    if (!Array.isArray(t?.ownerEmails) || t.ownerEmails.length === 0) {
      throw new Error(`targetAccounts[${i}] (${t.accountId}) must have a non-empty ownerEmails array.`);
    }
    const badEmails = t.ownerEmails.filter((e: unknown) => !isValidEmail(e));
    if (badEmails.length > 0) {
      throw new Error(`targetAccounts[${i}] (${t.accountId}) has invalid ownerEmails: ${badEmails.join(', ')}`);
    }
    const regions = Array.isArray(t.regions)
      ? t.regions.map((r: unknown, j: number) => parseRegion(r, `targetAccounts[${i}].regions[${j}]`))
      : undefined;
    return { accountId: t.accountId, regions, ownerEmails: t.ownerEmails.map(String) };
  });

  const communicationChannels = parseChannels(ctx('Communication_Channel'));
  const accountsPerGroup = parseAccountsPerGroup(ctx('accountsPerGroup'));

  // An alarm (and the owner email) fires when a count is >= its threshold,
  // so 0 or less would fire for every account on every scan.
  const rawThresholds = ctx('thresholds') ?? {};
  if (typeof rawThresholds !== 'object' || Array.isArray(rawThresholds)) {
    throw new Error('cdk.json context "thresholds" must be an object, e.g. {"eolCount": 1, ...}.');
  }
  const threshold = (key: keyof Thresholds) =>
    parseIntSetting((rawThresholds as any)[key], `thresholds.${key}`, 1, 1, MAX_THRESHOLD);
  const thresholds: Thresholds = {
    eolCount: threshold('eolCount'),
    outdatedMinorCount: threshold('outdatedMinorCount'),
    outdatedMajorCount: threshold('outdatedMajorCount'),
  };

  const rawEsEngines = ctx('extendedSupportEngines');
  const extendedSupportEngines: string[] = Array.isArray(rawEsEngines) && rawEsEngines.length > 0
    ? Array.from(new Set(rawEsEngines.map((e: any) => String(e).trim().toLowerCase()).filter((e: string) => e.length > 0)))
    : DEFAULT_EXTENDED_SUPPORT_ENGINES;

  const overdue = scanOverdueHours(scheduleExpr, ctx('staleScanAlarmHours'));

  const { appName, envName } = parseNames(ctx('appName'), ctx('envName'));

  return {
    appName,
    envName,
    monitoringAccountId,
    region: parseRegion(optional(ctx('region')) ?? 'us-east-1', '"region"'),
    scheduleExpression: scheduleExpr,
    metricPeriod: periodFromSchedule(scheduleExpr),
    crossAccountRoleName: parseRoleName(ctx('crossAccountRoleName')),
    externalId: parseExternalId(ctx('externalId')),
    targetAccounts,
    communicationChannels,
    thresholds,
    minorVersionThreshold: parseIntSetting(
      ctx('minorVersionThreshold'), 'minorVersionThreshold', 0, 0, MAX_THRESHOLD),
    mapMaxConcurrency: parseIntSetting(ctx('mapMaxConcurrency'), 'mapMaxConcurrency', 50, 1, 1000),
    scanToleratedFailurePercent: parseIntSetting(
      ctx('scanToleratedFailurePercent'), 'scanToleratedFailurePercent', 10, 0, 100),
    cleanupMaxRemovedPercent: parseIntSetting(
      ctx('cleanupMaxRemovedPercent'), 'cleanupMaxRemovedPercent', 20, 0, 100),
    subscriptionMaxRemovedPercent: parseIntSetting(
      ctx('subscriptionMaxRemovedPercent'), 'subscriptionMaxRemovedPercent', 20, 0, 100),
    managedPoliciesPerRoleQuota: parseManagedPolicyQuota(ctx('managedPoliciesPerRoleQuota')),
    accountsPerGroup,
    accountGroups: assignAccountGroups(targetAccounts.map((t) => t.accountId), accountsPerGroup),
    extendedSupportEngines,
    operatorEmails: parseOperatorEmails(ctx('operatorEmails')),
    scanOverdueHours: overdue.hours,
    scanOverdueWarning: overdue.warning,
  };
}
