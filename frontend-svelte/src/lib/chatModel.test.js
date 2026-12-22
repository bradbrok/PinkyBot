import assert from 'node:assert/strict';
import test from 'node:test';

import { saveChatModel } from './chatModel.js';

function request({ post, get, put } = {}) {
    const calls = [];
    let switchSeq = 0;
    const save = () => {
        const seq = switchSeq;
        return saveChatModel({
            agent: 'sample',
            model: 'chosen',
            isCurrent: () => seq === switchSeq,
            getLastSavedModel: () => 'last-read',
            async api(method, path, body) {
                calls.push([method, path, body]);
                return { POST: post, GET: get, PUT: put }[method]?.() ?? {};
            },
        });
    };
    return { calls, save, switchSession: () => { switchSeq++; } };
}

function fail(status, message) {
    return () => { throw Object.assign(new Error(message), { status }); };
}

const post = ['POST', '/agents/sample/streaming/model', { model: 'chosen' }];
const put = ['PUT', '/agents/sample', { model: 'chosen' }];
const get = ['GET', '/agents/sample', undefined];

for (const [status, reason] of [
    [400, '400: model rejected'],
    [409, '409: session disconnected'],
    [500, '500: restart failed'],
    [undefined, '404: network error without an HTTP status'],
]) {
    test(`failed switch (${status ?? 'network'}) reloads the agent without saving`, async () => {
        const { save, calls } = request({
            post: fail(status, reason),
            get: () => ({ model: 'saved-on-server' }),
        });
        const result = await save();
        assert.deepEqual(calls, [post, get]);
        assert.equal(result.model, 'saved-on-server');
        assert.ok(result.error.includes(reason));
        assert.doesNotMatch(result.error, /saved for the next session/);
    });
}

test('only a missing session saves the choice with one PUT', async () => {
    const { save, calls } = request({ post: fail(404, 'no session') });
    assert.deepEqual(await save(), {
        message: 'Model set to chosen (takes effect on next session)',
    });
    assert.deepEqual(calls, [post, put]);
});

test('a failed fallback PUT reloads the saved value and reports its reason', async () => {
    const { save, calls } = request({
        post: fail(404, 'no session'),
        put: fail(409, 'save refused'),
        get: () => ({ model: 'current' }),
    });
    const result = await save();
    assert.deepEqual(calls, [post, put, get]);
    assert.equal(result.model, 'current');
    assert.match(result.error, /save refused/);
});

test('restart failure can occur after the model was persisted', async () => {
    const { save, calls } = request({
        post: fail(500, 'restart failed'),
        get: () => ({ model: 'chosen' }),
    });
    const result = await save();
    assert.deepEqual(calls, [post, get]);
    assert.equal(result.model, 'chosen');
    assert.match(result.error, /restart failed/);
    assert.match(result.error, /chosen is saved for the next session/);
});

test('a failed reload keeps the first error and the last model read from the agent', async () => {
    const { save, calls } = request({
        post: fail(400, 'model refused'),
        get: fail(404, 'reload failed'),
    });
    const result = await save();
    assert.deepEqual(calls, [post, get]);
    assert.equal(result.model, 'last-read');
    assert.match(result.error, /model refused/);
    assert.doesNotMatch(result.error, /reload failed|saved for the next session/);
});

for (const [name, reply, message] of [
    ['saved', { applied: 'saved' }, 'Model chosen saved (takes effect on next session)'],
    ['pending', { applied: 'pending_restart' }, 'Model set to chosen — session busy, applies on next restart'],
    ['restarted', { restarted: true, old_turns: 3 }, 'Model changed to chosen — session restarted for new context window (3 turns saved)'],
    ['rebuilt', { restarted: true, applied: 'restarted' }, 'Model changed to chosen — session restarted'],
    ['live', {}, 'Model switched to chosen (mid-session, no restart needed)'],
]) {
    test(`model change reports ${name}`, async () => {
        const { save, calls } = request({ post: () => reply });
        const result = await save();
        assert.equal(result.message, message);
        assert.equal(!!result.restarted, !!reply.restarted);
        assert.deepEqual(calls, [post]);
    });
}

for (const [name, count] of [['switch', 1], ['switch away and back', 2]]) {
    test(`${name} ignores a late restart`, async () => {
        const { save, calls, switchSession } = request({ post: () => ({ restarted: true }) });
        const pending = save();
        for (let i = 0; i < count; i++) switchSession();
        assert.equal(await pending, undefined);
        assert.deepEqual(calls, [post]);
    });
}

test('a stale 404 cannot start a fallback write', async () => {
    const { save, calls, switchSession } = request({ post: fail(404, 'no session') });
    const pending = save();
    switchSession();
    assert.equal(await pending, undefined);
    assert.deepEqual(calls, [post]);
});

for (const [status, method] of [[400, 'get'], [404, 'put']]) {
    test(`a switch during the ${method.toUpperCase()} suppresses its result`, async () => {
        const { save, calls, switchSession } = request({
            post: fail(status, 'switch failed'),
            [method]: () => { switchSession(); return { model: 'stale' }; },
        });
        assert.equal(await save(), undefined);
        assert.deepEqual(calls, [post, status === 404 ? put : get]);
    });
}
