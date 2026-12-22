import assert from 'node:assert/strict';
import test from 'node:test';

globalThis.window = { location: { origin: '' } };
const { api } = await import('./api.js');

for (const [status, type, body, message] of [
    [400, 'application/json', '{"detail":"model rejected"}', '400: model rejected'],
    [404, 'text/plain', 'missing session', '404: missing session'],
    [500, 'application/json', '{"error":"offline"}', '500: {"error":"offline"}'],
]) {
    test(`HTTP ${status} keeps its message and exposes a numeric status`, async (t) => {
        t.mock.method(globalThis, 'fetch', async () => new Response(body, {
            status, headers: { 'Content-Type': type },
        }));
        await assert.rejects(api('POST', '/fixture'), { name: 'Error', message, status });
    });
}

for (const [detail, reason] of [
    [{ code: 'storage_hold', message: 'Storage on hold' }, 'Storage on hold'],
    [{ code: 'storage_hold' }, '{"code":"storage_hold"}'],
    [{ message: { retry: true } }, '{"message":{"retry":true}}'],
]) {
    test(`HTTP 409 displays the structured detail as ${reason}`, async (t) => {
        t.mock.method(globalThis, 'fetch', async () => Response.json({ detail }, { status: 409 }));
        await assert.rejects(api('POST', '/fixture'), { message: `409: ${reason}`, status: 409 });
    });
}

test('network failures have no HTTP status', async (t) => {
    const failure = new TypeError('404: connection unavailable');
    t.mock.method(globalThis, 'fetch', async () => { throw failure; });
    await assert.rejects(api('GET', '/fixture'), error => error === failure && !('status' in error));
});
