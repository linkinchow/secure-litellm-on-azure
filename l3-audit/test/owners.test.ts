import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { LiteLLM, main, OWNER_STREAM, ownerRow, syncOwners, type OwnerRow } from '../src/owners.js';
import { render } from '../src/render.js';
import { AzureDelivery, type Settings } from '../src/azure.js';
import { runAdmin } from '../src/admin.js';

const hash = (n: number): string => n.toString(16).padStart(64, '0');
const now = new Date('2026-11-23T08:00:00Z');

type Page = { keys: object[]; total_pages: number };
function fakeLiteLLM(live: object[][], deleted: object[][], teams: unknown, seen: string[] = []): LiteLLM {
  const fetcher = (async (input: URL | RequestInfo) => {
    const url = new URL(String(input)); seen.push(url.pathname + url.search);
    if (url.pathname === '/team/list') return teams instanceof Response ? teams : Response.json(teams);
    const pages = url.searchParams.get('status') === 'deleted' ? deleted : live;
    const page = Number(url.searchParams.get('page'));
    const body: Page = { keys: pages[page - 1] ?? [], total_pages: pages.length };
    return Response.json(body);
  }) as typeof fetch;
  return new LiteLLM(new URL('http://litellm.test:4000'), 'sk-synthetic', fetcher);
}

test('owner row maps a key, derives status and skips UI session keys and malformed hashes', () => {
  const teams = new Map([['t1', 'Finance']]);
  const row = ownerRow({ token: hash(1), key_alias: 'dev', user_id: 'u1', team_id: 't1', created_at: '2026-11-01T00:00:00Z',
    user: { user_email: 'a@example.com', user_alias: 'A' } }, false, teams, now, 's');
  assert.deepEqual([row?.KeyHash, row?.UserEmail, row?.TeamAlias, row?.Status, row?.DeletedAt], [hash(1), 'a@example.com', 'Finance', 'active', null]);
  assert.equal(ownerRow({ token: hash(2), blocked: true }, false, teams, now, 's')?.Status, 'blocked');
  assert.equal(ownerRow({ token: hash(3), expires: '2026-11-22T00:00:00Z' }, false, teams, now, 's')?.Status, 'expired');
  const gone = ownerRow({ token: hash(4), user_id: 'u2', deleted_at: '2026-11-20T01:02:03Z', deleted_by: 'admin' }, true, teams, now, 's');
  assert.deepEqual([gone?.Status, gone?.DeletedAt, gone?.DeletedBy], ['deleted', '2026-11-20T01:02:03.000Z', 'admin']);
  assert.equal(ownerRow({ token: hash(5), team_id: 'litellm-dashboard' }, false, teams, now, 's'), undefined);
  assert.equal(ownerRow({ token: 'sk-raw-key-value' }, false, teams, now, 's'), undefined);
});

test('sync pages through live and deleted keys, prefers live rows and writes in bounded batches', async () => {
  const live = [Array.from({ length: 100 }, (_, i) => ({ token: hash(i), user_id: `u${i}` })),
    Array.from({ length: 350 }, (_, i) => ({ token: hash(100 + i), user_id: `u${100 + i}` }))];
  const deleted = [[{ token: hash(0), user_id: 'old', deleted_at: '2026-11-01T00:00:00Z' },
    { token: hash(999), user_id: 'gone', deleted_at: '2026-11-01T00:00:00Z' },
    { token: hash(999), user_id: 'gone-later', deleted_at: '2026-11-02T00:00:00Z' }]];
  const seen: string[] = [], batches: OwnerRow[][] = [];
  const result = await syncOwners(fakeLiteLLM(live, deleted, [{ team_id: 't', team_alias: 'T' }], seen),
    async rows => { batches.push(rows); }, now, 'sync-1');
  assert.deepEqual(result, { syncId: 'sync-1', live: 450, deleted: 3, written: 451, teamAliases: true });
  assert.deepEqual(batches.map(batch => batch.length), [400, 51]);
  const rows = new Map(batches.flat().map(row => [row.KeyHash, row]));
  assert.equal(rows.get(hash(0))?.Status, 'active');
  assert.equal(rows.get(hash(999))?.UserId, 'gone-later');
  assert.ok(seen.every(path => path === '/team/list' || (path.includes('expand=user') && path.includes('return_full_object=true'))));
  assert.ok(seen.some(path => path.includes('status=deleted')));
});

test('sync still writes owners when team aliases are unavailable, and fails closed on key list errors', async () => {
  const result = await syncOwners(fakeLiteLLM([[{ token: hash(1) }]], [[]], new Response(null, { status: 403 })),
    async () => {}, now, 's');
  assert.deepEqual([result.written, result.teamAliases], [1, false]);
  const failing = new LiteLLM(new URL('http://litellm.test:4000'), 'sk-synthetic',
    (async () => new Response('{"error":"detail with sk-secret"}', { status: 401 })) as typeof fetch);
  await assert.rejects(syncOwners(failing, async () => {}), error => (error as Error).message === 'LiteLLM /key/list failed: 401');
});

test('main reads the mounted key and posts owner rows to the owner stream only', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'l3-owner-'));
  const keyFile = join(directory, 'key');
  await writeFile(keyFile, 'sk-synthetic-owner-key\n');
  const posted: { url: string; auth: string; body: string }[] = [];
  mock.method(globalThis, 'fetch', async (input: URL | RequestInfo, init?: RequestInit) => {
    const url = String(input), headers = new Headers(init?.headers);
    if (url.includes('ingest.monitor.azure.com')) {
      posted.push({ url, auth: headers.get('authorization') ?? '', body: String(init?.body) });
      return new Response(null, { status: 204 });
    }
    assert.equal(headers.get('authorization'), 'Bearer sk-synthetic-owner-key');
    if (url.includes('/team/list')) return Response.json([]);
    return Response.json({ keys: url.includes('status=deleted') ? [] : [{ token: hash(7), user_id: 'u7' }], total_pages: 1 });
  });
  try {
    const credential = { getToken: async () => ({ token: 'monitor-token', expiresOnTimestamp: Date.now() + 1000 }) };
    const result = await main({ L3_DCE_URL: 'https://synthetic.eastus-1.ingest.monitor.azure.com', L3_DCR_ID: 'dcr-' + 'a'.repeat(32),
      L3_OWNER_KEY_FILE: keyFile, L3_UPSTREAM: 'http://litellm.test:4000' }, credential);
    assert.equal(result.written, 1);
    assert.equal(posted.length, 1);
    assert.ok(posted[0]!.url.endsWith(`/streams/${OWNER_STREAM}?api-version=2023-01-01`));
    assert.equal(posted[0]!.auth, 'Bearer monitor-token');
    assert.ok(!posted[0]!.body.includes('sk-synthetic'));
    await writeFile(keyFile, '\n');
    await assert.rejects(main({ L3_DCE_URL: 'https://synthetic.eastus-1.ingest.monitor.azure.com', L3_DCR_ID: 'dcr-' + 'a'.repeat(32),
      L3_OWNER_KEY_FILE: keyFile }, credential), /malformed/);
  } finally { mock.restoreAll(); await rm(directory, { recursive: true }); }
});

const settings = { image: 'example.azurecr.io/l3@sha256:' + 'a'.repeat(64),
  clientId: '11111111-1111-4111-8111-111111111111', storageUrl: 'https://example.blob.core.windows.net',
  dce: 'https://example.eastus-1.ingest.monitor.azure.com', dcr: 'dcr-' + 'a'.repeat(32),
  privateEndpointIps: ['10.0.1.4', '10.0.1.5'] };
type Doc = { kind: string; metadata: { name: string }; spec?: Record<string, unknown> };

test('owner sync renders nothing unless enabled, then a CronJob that only the gateway admits', () => {
  const plain = render(settings) as Doc[];
  assert.deepEqual(render({ ...settings, ownerSync: null }), plain);
  assert.ok(!plain.some(doc => doc.metadata.name.startsWith('l3-owner-sync')));
  const documents = render({ ...settings, ownerSync: { vaultName: 'kv-lt-prod-abc', secretName: 'l3-owner-sync-key',
    tenantId: '22222222-2222-4222-8222-222222222222' } }) as Doc[];
  const added = documents.filter(doc => doc.metadata.name.startsWith('l3-owner-sync'));
  assert.deepEqual(added.map(doc => `${doc.kind}/${doc.metadata.name}`), ['SecretProviderClass/l3-owner-sync', 'CronJob/l3-owner-sync',
    'NetworkPolicy/l3-owner-sync-backend-ingress', 'NetworkPolicy/l3-owner-sync-egress']);
  const text = JSON.stringify(added);
  assert.ok(text.includes('objectName: l3-owner-sync-key')); assert.ok(text.includes('"keyvaultName":"kv-lt-prod-abc"'));
  assert.ok(text.includes('"concurrencyPolicy":"Forbid"')); assert.ok(text.includes('"schedule":"17 * * * *"'));
  assert.ok(!text.includes('LITELLM_MASTER_KEY'));
  const job = added[1] as unknown as { spec: { jobTemplate: { spec: { template: { metadata: { labels: Record<string, string> },
    spec: { serviceAccountName: string; containers: { command: string[] }[] } } } } } };
  const pod = job.spec.jobTemplate.spec.template;
  // A distinct pod name keeps the sync job out of the l3-audit Service and PDB selectors.
  assert.equal(pod.metadata.labels['app.kubernetes.io/name'], 'l3-owner-sync');
  assert.equal(pod.spec.serviceAccountName, 'l3-audit');
  assert.deepEqual(pod.spec.containers[0]!.command, ['node', 'dist/src/owners.js']);
  for (const [field, value] of [['vaultName', 'bad vault'], ['secretName', 'a/b'], ['tenantId', 'tenant'], ['schedule', 'hourly']] as const) {
    assert.throws(() => render({ ...settings, ownerSync: { vaultName: 'kv-lt-prod-abc', secretName: 's',
      tenantId: '22222222-2222-4222-8222-222222222222', [field]: value } }), new RegExp(`ownerSync.${field}`));
  }
});

test('administrator query joins owners and filters by user only when asked', async () => {
  const config: Settings = { storageUrl: 'https://syntheticaudit.blob.core.windows.net',
    dce: 'https://synthetic.eastus-1.ingest.monitor.azure.com', dcr: 'dcr-' + 'a'.repeat(32),
    subscription: '11111111-1111-4111-8111-111111111111', resourceGroup: 'synthetic', storageAccount: 'syntheticaudit' };
  const sink = new AzureDelivery(config), queries: string[] = [];
  mock.method(sink.credential, 'getToken', async () => ({ token: 't', expiresOnTimestamp: Date.now() + 10000 }));
  mock.method(globalThis, 'fetch', async (_input: unknown, init?: RequestInit) => {
    queries.push(JSON.parse(String(init?.body)).query); return Response.json({ tables: [] });
  });
  mock.method(console, 'log', () => {});
  const workspace = '22222222-2222-4222-8222-222222222222';
  try {
    await runAdmin(['query', '--workspace', workspace], sink);
    await runAdmin(['query', '--workspace', workspace, '--with-owner'], sink);
    await runAdmin(['query', '--workspace', workspace, '--user', 'a.b@example.com'], sink);
    assert.ok(!queries[0]!.includes('L3KeyOwner_CL'));
    assert.ok(queries[1]!.includes('join kind=leftouter owners on KeyHash') && !queries[1]!.includes('UserEmail =~'));
    // A key deleted before its first snapshot has only a user ID; its email comes from the same user's other keys.
    assert.ok(queries[1]!.includes('summarize arg_max(TimeGenerated, UserEmail) by UserId')
      && queries[1]!.includes('UserEmail=coalesce(EmailByKey, EmailByUser)'));
    assert.ok(queries[2]!.includes("| where UserEmail =~ 'a.b@example.com' or UserId == 'a.b@example.com'"));
    await assert.rejects(runAdmin(['query', '--workspace', workspace, '--user', "x' or 1==1"], sink), /Invalid query filter/);
  } finally { mock.restoreAll(); }
});
