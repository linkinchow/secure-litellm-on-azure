import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { once } from 'node:events';
import { createProxy } from '../src/proxy.js';
import type { Budget, RecordEnvelope } from '../src/record.js';

async function listen(server: http.Server): Promise<URL> {
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('no address');
  return new URL(`http://127.0.0.1:${address.port}`);
}
async function until(check: () => boolean, ms = 3000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!check()) {
    if (Date.now() > deadline) throw new Error('condition not reached');
    await new Promise(r => setTimeout(r, 20));
  }
}
async function close(...servers: http.Server[]): Promise<void> {
  for (const server of servers) server.closeAllConnections();
  await Promise.all(servers.map(server => new Promise<void>(r => server.close(() => r()))));
}

// A long reasoning call: the upstream has the whole request but has not answered yet when the client gives up.
test('client disconnect before the upstream answers releases the memory budget and records the call', async () => {
  let release: () => void = () => {};
  const answered = new Promise<void>(resolve => { release = resolve; });
  let upstreamSawClose = false;
  const bodyReceived: Promise<void>[] = [];
  const upstream = http.createServer((request, response) => {
    bodyReceived.push(once(request, 'end').then(() => undefined));
    request.resume();
    response.on('close', () => { upstreamSawClose = true; });
    void answered.then(() => {
      if (!response.destroyed) response.writeHead(200, { 'content-type': 'application/json' }).end('{"id":"chatcmpl-late"}');
    });
  });
  const upstreamUrl = await listen(upstream), records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
  const proxy = createProxy(upstreamUrl, r => records.push(r), () => ({}), budget), url = await listen(proxy);
  try {
    const controller = new AbortController();
    const body = JSON.stringify({ model: 'coding', input: 'x'.repeat(200_000) });
    const call = fetch(new URL('/v1/responses', url), { method: 'POST', body, signal: controller.signal,
      headers: { authorization: 'Bearer local-test-secret', 'content-type': 'application/json' } }).catch(() => undefined);
    await until(() => bodyReceived.length === 1);
    await bodyReceived[0];
    await until(() => budget.bytes > 0);
    controller.abort();
    await call;
    await until(() => records.length === 1);
    assert.equal(budget.bytes, 0, 'captured bytes must return to the shared budget');
    assert.equal(records[0]!.index.outcome, 'disconnected');
    assert.equal(records[0]!.index.observedBytes, Buffer.byteLength(body));
    // The proxy stops waiting upstream too, so LiteLLM can cancel the model call.
    await until(() => upstreamSawClose);
    release();
  } finally { release(); await close(proxy, upstream); }
});

test('a capture that never finishes is reclaimed by the watchdog and marked as a gap', async () => {
  const upstream = http.createServer(request => { request.resume(); });
  const upstreamUrl = await listen(upstream), records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
  const proxy = createProxy(upstreamUrl, r => records.push(r), () => ({}), budget, { maxCaptureMs: 200, sweepMs: 50 }),
    url = await listen(proxy);
  try {
    const call = fetch(new URL('/v1/chat/completions', url), { method: 'POST', body: '{"model":"coding"}',
      headers: { authorization: 'Bearer local-test-secret' } }).catch(() => undefined);
    await until(() => records.length === 1);
    assert.equal(budget.bytes, 0);
    assert.equal(records[0]!.index.gap, 'capture-timeout');
    void call;
  } finally { await close(proxy, upstream); }
});

test('normal and streamed calls still release exactly what they captured', async () => {
  const upstream = http.createServer((request, response) => {
    request.resume();
    request.on('end', () => {
      if (request.url === '/v1/chat/completions') {
        response.writeHead(200, { 'content-type': 'text/event-stream' });
        response.write('data: {"id":"chatcmpl-1","choices":[]}\n\n'); response.end('data: [DONE]\n\n'); return;
      }
      response.writeHead(200, { 'content-type': 'application/json' }).end('{"id":"resp_1"}');
    });
  });
  const upstreamUrl = await listen(upstream), records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
  const proxy = createProxy(upstreamUrl, r => records.push(r), () => ({}), budget), url = await listen(proxy);
  try {
    for (const path of ['/v1/responses', '/v1/chat/completions']) {
      const response = await fetch(new URL(path, url), { method: 'POST', body: '{"model":"coding"}' });
      await response.text();
    }
    await until(() => records.length === 2);
    assert.deepEqual(records.map(r => r.index.outcome), ['completed', 'completed']);
    assert.equal(budget.bytes, 0);
  } finally { await close(proxy, upstream); }
});
