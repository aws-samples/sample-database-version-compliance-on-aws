/**
 * Date: August 29, 2026
 * Summary: Accounts layer construct. Generates accounts.json from cdk.json's
 *   targetAccounts at synth and packages it as a Lambda layer, so it is read
 *   at /opt/accounts.json. The orchestrator uses it as the scan list, the
 *   scanner for each account's regions, the metrics publisher to tag metrics
 *   with the dashboard account group, cleanup to find removed accounts, and
 *   the widget for its account and group lists. cdk.json stays the single source of truth: changing the
 *   account list or accountsPerGroup takes a redeploy.
 * Inputs: AccountsLayerProps (config).
 * Outputs: layer (lambda.LayerVersion), ACCOUNTS_FILE path constant.
 */

import * as crypto from 'crypto';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { groupByAccount } from '../utils/account-groups';

/** Layers are extracted under /opt, so the file is read from here. */
export const ACCOUNTS_FILE = '/opt/accounts.json';

export interface AccountsFileEntry {
  accountId: string;
  /** Dashboard account group, e.g. "Group001". */
  group: string;
  regions?: string[];
}

/**
 * Summary: Build the accounts.json document. Keeps cdk.json order and carries
 *   only what the Lambdas need: account ID, account group, and any regions.
 *   Owner emails are left out.
 * Args: config - the app config.
 * Returns: { accounts: AccountsFileEntry[] }.
 */
export function buildAccountsFile(config: AppConfig): { accounts: AccountsFileEntry[] } {
  const groups = groupByAccount(config.accountGroups);
  const seen = new Set<string>();
  const accounts: AccountsFileEntry[] = [];
  for (const a of config.targetAccounts) {
    if (seen.has(a.accountId)) continue;
    seen.add(a.accountId);
    accounts.push({
      accountId: a.accountId,
      group: groups.get(a.accountId) as string,
      ...(a.regions && a.regions.length > 0 ? { regions: a.regions } : {}),
    });
  }
  return { accounts };
}

/**
 * Summary: Write accounts.json into a directory named after its content, for
 *   use as a layer asset. Reusing the directory avoids leaving a new temporary
 *   directory behind on every synth; CDK hashes the contents, so the layer only
 *   changes when the file does.
 * Args: config - the app config.
 * Returns: path of the directory holding accounts.json.
 */
function writeAccountsAsset(config: AppConfig): string {
  const body = JSON.stringify(buildAccountsFile(config), null, 2) + '\n';
  const hash = crypto.createHash('sha256').update(body).digest('hex').slice(0, 16);
  // Semgrep flags the path and fs calls below as user-controlled. They aren't:
  // the path is the OS temp dir, a fixed folder name and a SHA-256 hex hash of
  // the contents, so it can't contain '../'. The contents come from cdk.json
  // at synth time, not from outside input.
  const dir = path.join(os.tmpdir(), 'rds-version-monitor-accounts', hash);  // nosemgrep: path-join-resolve-traversal
  fs.mkdirSync(dir, { recursive: true });  // nosemgrep: detect-non-literal-fs-filename
  fs.writeFileSync(path.join(dir, 'accounts.json'), body);  // nosemgrep: detect-non-literal-fs-filename, path-join-resolve-traversal
  return dir;
}

export interface AccountsLayerProps {
  readonly config: AppConfig;
}

export class AccountsLayer extends Construct {
  public readonly layer: lambda.LayerVersion;

  constructor(scope: Construct, id: string, props: AccountsLayerProps) {
    super(scope, id);
    this.layer = new lambda.LayerVersion(this, 'Layer', {
      code: lambda.Code.fromAsset(writeAccountsAsset(props.config)),
      compatibleRuntimes: [lambda.Runtime.PYTHON_3_14],
      description: 'RDS version monitor: target accounts and account groups generated from cdk.json',
    });
  }
}
