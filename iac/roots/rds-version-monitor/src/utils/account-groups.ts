/**
 * Date: August 29, 2026
 * Summary: Splits cdk.json's targetAccounts into dashboard account groups.
 *   Accounts are taken in cdk.json order and put into consecutive groups of
 *   accountsPerGroup (the last group may be smaller). Each group gets an ID
 *   such as "Group001" that the metrics publisher writes as the AccountGroup
 *   metric dimension, and the dashboard's account-group dropdown switches
 *   between. This is the only place groups are calculated: the accounts.json
 *   layer, the alarms and the dashboard all call it.
 * Inputs: account IDs and a group size.
 * Outputs: AccountGroup list.
 */

/** A CloudWatch SEARCH returns at most 500 time series, so a group can't be bigger. */
export const MAX_ACCOUNTS_PER_GROUP = 500;
export const DEFAULT_ACCOUNTS_PER_GROUP = 100;

/** One dashboard account group. */
export interface AccountGroup {
  /** Metric dimension value and dropdown value, e.g. "Group001". */
  readonly id: string;
  /** Dropdown label, e.g. "Group 1 (accounts 1-100)". */
  readonly label: string;
  /** Account IDs in this group, in cdk.json order. */
  readonly accountIds: string[];
}

/**
 * Summary: Assign accounts to groups of `size`, in the order given. Duplicate
 *   account IDs keep their first position. IDs are zero-padded to the same
 *   width (at least 3 digits) so no ID is a prefix of another; the dashboard
 *   dropdown relies on that when it replaces the group ID in the graph
 *   definitions.
 * Args: accountIds - account IDs in cdk.json order; size - accounts per group.
 * Returns: AccountGroup list (empty if there are no accounts).
 * Exceptions: Error if size is not an integer from 1 to 500.
 */
export function assignAccountGroups(accountIds: string[], size: number): AccountGroup[] {
  if (!Number.isInteger(size) || size < 1 || size > MAX_ACCOUNTS_PER_GROUP) {
    throw new Error(`accountsPerGroup must be an integer from 1 to ${MAX_ACCOUNTS_PER_GROUP}.`);
  }
  const unique = [...new Set(accountIds)];
  const count = Math.ceil(unique.length / size);
  const width = Math.max(3, String(count).length);
  const groups: AccountGroup[] = [];
  for (let g = 0; g < count; g++) {
    const start = g * size;
    const members = unique.slice(start, start + size);
    groups.push({
      id: `Group${String(g + 1).padStart(width, '0')}`,
      label: `Group ${g + 1} (accounts ${start + 1}-${start + members.length})`,
      accountIds: members,
    });
  }
  return groups;
}

/**
 * Summary: Map each account ID to its group ID.
 * Args: groups - output of assignAccountGroups.
 * Returns: Map of accountId to group ID.
 */
export function groupByAccount(groups: AccountGroup[]): Map<string, string> {
  const map = new Map<string, string>();
  for (const g of groups) {
    for (const a of g.accountIds) map.set(a, g.id);
  }
  return map;
}
