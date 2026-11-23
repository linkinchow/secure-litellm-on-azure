// Key owner snapshot for L3: who held each virtual key, including keys deleted since.
// L3 only sees the caller's key and stores its hash; this job writes keyHash -> user/team rows to
// L3KeyOwner_CL so an index row can still be attributed after the key (or its user) is deleted.
// It reads LiteLLM through a dedicated read-only key (proxy_admin_viewer); it never sees key values.
import { readFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { WorkloadIdentityCredential, type DefaultAzureCredential } from '@azure/identity';
import { ingest, ingestionTarget } from './azure.js';
import { object } from './record.js';

export const OWNER_STREAM = 'Custom-L3KeyOwner_CL';
// Keys LiteLLM mints for its own UI sessions; they never reach the API plane that L3 records.
const UI_TEAM_ID = 'litellm-dashboard';
const PAGE_SIZE = 100;
const MAX_PAGES = 1000;
const BATCH = 400;

export interface OwnerRow {
  TimeGenerated: string; SyncId: string; KeyHash: string; KeyAlias: string; UserId: string; UserEmail: string;
  UserAlias: string; TeamId: string; TeamAlias: string; Status: 'active' | 'blocked' | 'expired' | 'deleted';
  CreatedAt: string | null; ExpiresAt: string | null; DeletedAt: string | null; DeletedBy: string;
}
type Fetch = typeof fetch;

function text(value: unknown, limit = 512): string {
  return typeof value === 'string' ? value.slice(0, limit) : '';
}
function time(value: unknown): string | null {
  if (typeof value !== 'string' || !value) return null;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : new Date(parsed).toISOString();
}

export class LiteLLM {
  constructor(readonly base: URL, readonly key: string, readonly fetcher: Fetch = fetch) {}
  async get(path: string, query: Record<string, string>): Promise<unknown> {
    const url = new URL(path, this.base);
    for (const [name, value] of Object.entries(query)) url.searchParams.append(name, value);
    const response = await this.fetcher(url, { redirect: 'error', signal: AbortSignal.timeout(60000),
      headers: { authorization: `Bearer ${this.key}` } });
    // Service bodies may echo request details; report only the status.
    if (!response.ok) throw new Error(`LiteLLM ${path} failed: ${response.status}`);
    return response.json();
  }
  async keys(status?: 'deleted'): Promise<Record<string, unknown>[]> {
    const all: Record<string, unknown>[] = [];
    for (let page = 1; page <= MAX_PAGES; page++) {
      const body = object(await this.get('/key/list', { page: String(page), size: String(PAGE_SIZE),
        return_full_object: 'true', expand: 'user', ...(status ? { status } : {}) }));
      if (!Array.isArray(body.keys)) throw new Error('LiteLLM /key/list returned no key list');
      for (const item of body.keys) if (item && typeof item === 'object') all.push(item as Record<string, unknown>);
      const pages = Number(body.total_pages ?? 1);
      if (!Number.isFinite(pages) || page >= pages || !body.keys.length) return all;
    }
    throw new Error('LiteLLM /key/list paging did not finish');
  }
  async teams(): Promise<Map<string, string>> {
    const body = await this.get('/team/list', {});
    const list = Array.isArray(body) ? body : object(body).teams;
    const aliases = new Map<string, string>();
    if (!Array.isArray(list)) throw new Error('LiteLLM /team/list returned no team list');
    for (const item of list) {
      const team = object(item);
      if (typeof team.team_id === 'string') aliases.set(team.team_id, text(team.team_alias));
    }
    return aliases;
  }
}

export function ownerRow(key: Record<string, unknown>, deleted: boolean, teams: Map<string, string>,
  now: Date, syncId: string): OwnerRow | undefined {
  const hash = key.token;
  // LiteLLM stores and lists the SHA-256 of the key, the same value L3 records as keyHash.
  if (typeof hash !== 'string' || !/^[a-f0-9]{64}$/.test(hash) || key.team_id === UI_TEAM_ID) return undefined;
  const user = key.user && typeof key.user === 'object' ? object(key.user) : {};
  const expires = time(key.expires);
  const teamId = text(key.team_id);
  return { TimeGenerated: now.toISOString(), SyncId: syncId, KeyHash: hash, KeyAlias: text(key.key_alias),
    UserId: text(key.user_id), UserEmail: text(user.user_email), UserAlias: text(user.user_alias),
    TeamId: teamId, TeamAlias: teams.get(teamId) ?? '',
    Status: deleted ? 'deleted' : key.blocked === true ? 'blocked' : expires && Date.parse(expires) <= now.getTime() ? 'expired' : 'active',
    CreatedAt: time(key.created_at), ExpiresAt: expires, DeletedAt: deleted ? time(key.deleted_at) : null,
    DeletedBy: deleted ? text(key.deleted_by) : '' };
}

export interface SyncResult { syncId: string; live: number; deleted: number; written: number; teamAliases: boolean }

export async function syncOwners(litellm: LiteLLM, write: (rows: OwnerRow[]) => Promise<void>,
  now = new Date(), syncId: string = randomUUID()): Promise<SyncResult> {
  const [live, deleted] = [await litellm.keys(), await litellm.keys('deleted')];
  let teams = new Map<string, string>(), teamAliases = true;
  try { teams = await litellm.teams(); } catch { teamAliases = false; }
  const rows = new Map<string, OwnerRow>();
  // A live key wins over an archived copy with the same hash; among archives the latest deletion wins.
  for (const key of deleted) {
    const row = ownerRow(key, true, teams, now, syncId);
    const previous = row && rows.get(row.KeyHash);
    if (row && (!previous || (row.DeletedAt ?? '') > (previous.DeletedAt ?? ''))) rows.set(row.KeyHash, row);
  }
  for (const key of live) {
    const row = ownerRow(key, false, teams, now, syncId);
    if (row) rows.set(row.KeyHash, row);
  }
  const values = [...rows.values()];
  for (let start = 0; start < values.length; start += BATCH) await write(values.slice(start, start + BATCH));
  return { syncId, live: live.length, deleted: deleted.length, written: values.length, teamAliases };
}

export async function main(env = process.env, credential: Pick<DefaultAzureCredential, 'getToken'> = new WorkloadIdentityCredential()): Promise<SyncResult> {
  const target = ingestionTarget(env);
  const key = (await readFile(env.L3_OWNER_KEY_FILE ?? '/mnt/owner-sync/key', 'utf8')).trim();
  if (!/^sk-[A-Za-z0-9_-]{8,}$/.test(key)) throw new Error('Owner sync key file is empty or malformed');
  const litellm = new LiteLLM(new URL(env.L3_UPSTREAM ?? 'http://litellm.litellm.svc.cluster.local:4000'), key);
  return syncOwners(litellm, rows => ingest(target, credential, OWNER_STREAM, rows));
}
if (process.argv[1]?.endsWith('/owners.js')) {
  main().then(result => console.log(JSON.stringify({ event: 'l3-owner-sync', ...result })), error => {
    console.error(JSON.stringify({ event: 'l3-owner-sync-failed', message: error instanceof Error ? error.message : 'unknown' }));
    process.exitCode = 1;
  });
}
