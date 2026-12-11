/**
 * Date: October 13, 2026
 * Summary: AlarmsStack — one stack per alarm shard, holding the per-account
 *   alarms for that shard's accounts (up to 150 accounts = 450 alarms, under
 *   CloudFormation's 500-resources-per-stack limit). addAlarmStacks creates as
 *   many as the account list needs, so the app scales without code edits. The
 *   stacks have no dependencies: alarms reference metrics by name only.
 * Inputs: AlarmsStackProps (config, shard).
 * Outputs: the stacks (from addAlarmStacks).
 */

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { AppConfig } from '../utils/config';
import { AlarmShard, assignShards } from '../utils/shards';
import { AccountAlarms } from '../constructs/alarms';

export interface AlarmsStackProps extends cdk.StackProps {
  readonly config: AppConfig;
  readonly shard: AlarmShard;
}

/**
 * Summary: The per-account alarms for one shard.
 * Attributes: none.
 * Functions: constructor.
 */
export class AlarmsStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: AlarmsStackProps) {
    super(scope, id, props);
    new AccountAlarms(this, 'Alarms', {
      config: props.config,
      shardId: props.shard.id,
      accountIds: props.shard.accountIds,
    });
  }
}

/**
 * Summary: Create one AlarmsStack per alarm shard, named
 *   <prefix>-Alarms-<NNN>. Accounts are split in cdk.json order, so adding
 *   accounts at the end never changes an existing stack's contents.
 * Args: app (scope), config, env, prefix.
 * Returns: the created stacks.
 */
export function addAlarmStacks(app: Construct, config: AppConfig, env: cdk.Environment,
  prefix: string): AlarmsStack[] {
  const shards = assignShards(config.targetAccounts.map((t) => t.accountId));
  return shards.map((shard) => new AlarmsStack(app, `${prefix}-Alarms-${shard.number}`, {
    config, env, shard,
    description: `RDS version monitor: per-account alarms, shard ${shard.id} (${shard.accountIds.length} accounts)`,
  }));
}
