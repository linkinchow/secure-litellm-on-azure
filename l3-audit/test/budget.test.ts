import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { once } from 'node:events';
import { createProxy, sweepCaptures } from '../src/proxy.js';
import { Session } from '../src/websocket.js';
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

test('a WebSocket turn that never ends is reclaimed by the same watchdog', () => {
  const budget: Budget = { bytes: 0, open: new Map() }, records: RecordEnvelope[] = [];
  const session = new Session('/v1/responses', 'Bearer local-test-secret', budget, r => records.push(r), () => {});
  // A masked client text frame with a response.create event; the server never answers.
  const payload = Buffer.from(JSON.stringify({ type: 'response.create', model: 'coding', input: 'x'.repeat(5000) }));
  const mask = Buffer.from([1, 2, 3, 4]);
  const header = Buffer.from([0x81, 0x80 | 126, payload.length >> 8, payload.length & 255]);
  session.client.feed(Buffer.concat([header, mask, Buffer.from(payload.map((byte, i) => byte ^ mask[i % 4]!))]));
  assert.ok(budget.bytes > 0); assert.equal(budget.open?.size, 1);
  assert.equal(sweepCaptures(budget, 30 * 60 * 1000), 0, 'young captures are left alone');
  assert.equal(sweepCaptures(budget, 30 * 60 * 1000, Date.now() + 31 * 60 * 1000), 1);
  assert.equal(budget.bytes, 0); assert.equal(budget.open?.size, 0);
  assert.equal(records.length, 1); assert.equal(records[0]!.index.transport, 'wss'); assert.equal(records[0]!.index.gap, 'capture-timeout');
  session.close();
  assert.equal(records.length, 1, 'closing the session later does not emit the turn twice');
});

for (const kind of ['json', 'sse'] as const) {
  test(`upstream reset in the middle of a ${kind} response still ends the capture`, async () => {
    const upstream = http.createServer((request, response) => {
      request.resume();
      request.on('end', () => {
        response.writeHead(200, { 'content-type': kind === 'sse' ? 'text/event-stream' : 'application/json' });
        response.write(kind === 'sse' ? 'data: {"id":"chatcmpl-1","choices":[]}\n\n' : '{"id":"chatcmpl-1","partial');
        setTimeout(() => response.socket?.destroy(), 100);
      });
    });
    const upstreamUrl = await listen(upstream), records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
    const proxy = createProxy(upstreamUrl, r => records.push(r), () => ({}), budget), url = await listen(proxy);
    try {
      await fetch(new URL('/v1/chat/completions', url), { method: 'POST', body: '{"model":"coding"}' })
        .then(r => r.text()).catch(() => undefined);
      await until(() => records.length === 1);
      assert.equal(records[0]!.index.outcome, 'incomplete');
      assert.equal(budget.bytes, 0);
    } finally { await close(proxy, upstream); }
  });
}
