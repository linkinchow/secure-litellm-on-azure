import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { once } from 'node:events';
import { createProxy, MAX_SSE_EVENT_CHARS, type ProxyOptions } from '../src/proxy.js';
import { Capture, type Budget, type RecordEnvelope } from '../src/record.js';

async function listen(server: http.Server): Promise<URL> {
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('no address');
  return new URL(`http://127.0.0.1:${address.port}`);
}
async function close(...servers: http.Server[]): Promise<void> {
  for (const server of servers) server.closeAllConnections();
  await Promise.all(servers.map(server => new Promise<void>(r => server.close(() => r()))));
}
const event = (value: Record<string, unknown>) => `event: ${String(value.type)}\ndata: ${JSON.stringify(value)}\n\n`;

// A Codex-like Responses stream: the first and last events echo the request and the whole answer.
function responsesStream(echoChars: number, answerChars: number): string {
  const response = (status: string, text: string) => ({ id: 'resp_big', object: 'response', status,
    instructions: 'i'.repeat(echoChars), output: text ? [{ type: 'message', content: [{ type: 'output_text', text }] }] : [] });
  let body = event({ type: 'response.created', response: response('in_progress', '') });
  for (let i = 0; i < answerChars; i += 500) body += event({ type: 'response.output_text.delta', delta: 'a'.repeat(500) });
  return body + event({ type: 'response.completed', response: response('completed', 'a'.repeat(answerChars)) });
}

async function relay(stream: string, options: ProxyOptions = {}): Promise<{ record: RecordEnvelope; budget: Budget; received: string }> {
  const upstream = http.createServer((request, response) => {
    request.resume();
    response.writeHead(200, { 'content-type': 'text/event-stream' });
    // Real streams arrive in network-sized pieces, so a large event spans many chunks.
    const bytes = Buffer.from(stream);
    for (let i = 0; i < bytes.length; i += 16384) response.write(bytes.subarray(i, i + 16384));
    response.end();
  });
  const records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
  const proxy = createProxy(await listen(upstream), r => records.push(r), () => ({}), budget, options);
  const url = await listen(proxy);
  try {
    const reply = await fetch(new URL('/v1/responses', url), { method: 'POST', body: '{"model":"coding","stream":true}',
      headers: { authorization: 'Bearer local-test-secret', 'content-type': 'application/json' } });
    const received = await reply.text();
    while (records.length === 0) await new Promise(r => setTimeout(r, 20));
    return { record: records[0]!, budget, received };
  } finally { await close(proxy, upstream); }
}

test('Responses events far above 64K chars still give the right outcome and the whole content', async () => {
  const stream = responsesStream(120_000, 300_000);
  const { record, budget, received } = await relay(stream);
  assert.equal(received, stream);
  assert.equal(record.index.outcome, 'completed');
  assert.equal(record.index.gap, '');
  assert.equal(record.index.capturedBytes, record.index.observedBytes);
  assert.ok(record.index.responseHash, 'response id is read from the events');
  assert.equal(budget.bytes, 0);
});

test('the default limit reads events just under 1M chars and only notes larger ones', async () => {
  assert.equal(MAX_SSE_EVENT_CHARS, 1024 * 1024);
  const under = await relay(responsesStream(100_000, 900_000));
  assert.equal(under.record.index.outcome, 'completed');
  assert.equal(under.record.index.gap, '');
  const over = await relay(responsesStream(100_000, 1_000_000));
  assert.equal(over.record.index.gap, 'invalid-sse-metadata');
  assert.equal(over.record.index.capturedBytes, over.record.index.observedBytes);
  assert.equal(over.received.length, over.record.index.observedBytes - '{"model":"coding","stream":true}'.length);
});

test('an event above the parser limit loses only the outcome, never the content', async () => {
  const stream = responsesStream(1_000, 200_000);
  const { record, budget, received } = await relay(stream, { maxSseEventChars: 50_000 });
  assert.equal(received, stream);
  assert.equal(record.index.gap, 'invalid-sse-metadata');
  assert.equal(record.index.outcome, 'incomplete', 'the terminal event could not be read');
  assert.equal(record.index.capturedBytes, record.index.observedBytes, 'content after the oversized event is still captured');
  const response = Buffer.concat(record.parts.filter(p => p.direction === 'response').map(p => Buffer.from(p.data, 'base64')));
  assert.equal(response.toString(), stream);
  assert.equal(budget.bytes, 0);
});

test('a non-JSON event is noted but the rest of the stream is still captured', async () => {
  const stream = 'data: not json\n\n' + responsesStream(100, 60_000);
  const { record } = await relay(stream);
  assert.equal(record.index.gap, 'invalid-sse-metadata');
  assert.equal(record.index.capturedBytes, record.index.observedBytes);
});

test('a real capture gap after a metadata note takes its place', () => {
  const records: RecordEnvelope[] = [], budget: Budget = { bytes: 0 };
  const capture = new Capture('http', '/v1/responses', undefined, budget, r => records.push(r));
  capture.note('invalid-sse-metadata');
  capture.add('response', Buffer.from('kept'));
  for (let i = 0; i < 4100; i++) capture.add('response', Buffer.from('x'));
  capture.note('invalid-sse-metadata');
  capture.finish('incomplete');
  assert.equal(records[0]!.index.gap, 'capture-part-limit');
  assert.equal(records[0]!.index.capturedBytes, 4096 - 1 + 4);
  assert.equal(budget.bytes, 0);
});
