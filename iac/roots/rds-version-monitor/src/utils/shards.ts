/**
 * Date: October 13, 2026
 * Summary: Splits the target accounts into alarm shards: consecutive blocks
 *   of ALARM_ACCOUNTS_PER_SHARD accounts in cdk.json order. Each shard becomes
 *   its own CloudFormation stack, so the per-account alarms never hit the
 *   500-resources-per-stack limit (150 accounts x 3 alarms = 450, plus CDK's
 *   metadata resource). The shard ID is part of each alarm's name, so an
 *   alarm that moves to another shard (an account inserted or removed
 *   mid-list) is created under a new name instead of colliding with the old
 *   one. Adding accounts at the end of targetAccounts never moves anything.
 * Inputs: account IDs in cdk.json order.
 * Outputs: AlarmShard[].
 */

/** Accounts per alarm stack: 3 alarms each keeps a stack at 450 alarms. */
export const ALARM_ACCOUNTS_PER_SHARD = 150;

/** One alarm stack's accounts. */
export interface AlarmShard {
  /** e.g. "A001"; also the stack-name suffix "001". */
  readonly id: string;
  readonly number: string;
  readonly accountIds: string[];
}

/**
 * Summary: Split accounts into consecutive shards, keeping cdk.json order and
 *   dropping duplicates (first one wins). Shard numbers are zero-padded to at
 *   least 3 digits, the same width for every shard.
 * Args: accountIds; perShard (default ALARM_ACCOUNTS_PER_SHARD).
 * Returns: AlarmShard[] (empty for no accounts).
 * Exceptions: Error if perShard isn't a positive integer.
 */
export function assignShards(accountIds: string[], perShard: number = ALARM_ACCOUNTS_PER_SHARD): AlarmShard[] {
  if (!Number.isInteger(perShard) || perShard < 1) {
    throw new Error(`perShard must be a positive integer, got ${perShard}`);
  }
  const unique = Array.from(new Set(accountIds));
  const count = Math.ceil(unique.length / perShard);
  const width = Math.max(3, String(count).length);
  const shards: AlarmShard[] = [];
  for (let i = 0; i < count; i++) {
    const number = String(i + 1).padStart(width, '0');
    shards.push({ id: `A${number}`, number, accountIds: unique.slice(i * perShard, (i + 1) * perShard) });
  }
  return shards;
}
