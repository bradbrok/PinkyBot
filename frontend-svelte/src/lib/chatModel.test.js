import assert from 'node:assert/strict';
import test from 'node:test';

import { createModelPicker, saveChatModel } from './chatModel.js';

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
        model: 'chosen', message: 'Model set to chosen (takes effect on next session)',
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
    ['pending', { applied: 'pending_restart' }, 'Model set to chosen, applies on next restart'],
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

function pickerFixture(api) {
    let session = 0;
    let selected, saving;
    const picker = createModelPicker({
        api,
        onChange(model, pending) { selected = model; saving = pending; },
    });
    picker.reset('A');
    return {
        get selected() { return selected; },
        get saving() { return saving; },
        startPoll: picker.startPoll,
        switchTo(model) {
            session++;
            picker.reset(model);
        },
        save(model) {
            const current = session;
            return picker.save({ agent: 'sample', model, isCurrent: () => session === current });
        },
    };
}

for (const applied of ['live', 'pending_restart', 'saved', '404 then PUT']) {
    test(`after ${applied}, a refusal and failed reload restore the confirmed model`, async () => {
        const calls = [];
        const picker = pickerFixture(async (method, path, body) => {
            calls.push(method);
            if (method === 'GET') throw new Error('reload failed');
            if (body.model === 'A') throw Object.assign(new Error('refused'), { status: 400 });
            if (applied === '404 then PUT' && method === 'POST') {
                throw Object.assign(new Error('no session'), { status: 404 });
            }
            return method === 'PUT' ? {} : { applied };
        });
        await picker.save('B');
        const result = await picker.save('A');
        assert.match(result.error, /refused/);
        assert.equal(picker.selected, 'B');
        assert.deepEqual(calls, applied === '404 then PUT'
            ? ['POST', 'PUT', 'POST', 'GET'] : ['POST', 'POST', 'GET']);
    });
}

for (const timing of ['before', 'during']) {
    test(`a late poll started ${timing} a save cannot replace the confirmed model`, async () => {
        const picker = pickerFixture(async (method, path, body) => {
            if (body?.model === 'B') return { applied: 'live' };
            throw new Error('unavailable');
        });
        const before = picker.startPoll();
        const pending = picker.save('B');
        const poll = timing === 'before' ? before : picker.startPoll();
        await pending;
        poll('stale');
        assert.equal(picker.selected, 'B');
        await picker.save('C');
        assert.equal(picker.selected, 'B');
    });
}

test('a poll during a pending save leaves the selection alone', async () => {
    const picker = pickerFixture(async () => ({}));
    const pending = picker.save('B');
    picker.startPoll()('A');
    assert.equal(picker.selected, 'B');
    assert.equal(picker.saving, true);
    await pending;
    assert.equal(picker.saving, false);
});

test('returning during a slow save reconciles the picker on the next idle poll', async () => {
    let finish;
    const picker = pickerFixture(() => new Promise(resolve => { finish = resolve; }));
    const pending = picker.save('B');
    picker.switchTo('other');
    picker.switchTo('A');
    finish({ applied: 'live', model: 'B' });
    assert.equal(await pending, undefined);
    assert.equal(picker.selected, 'A');
    assert.equal(picker.saving, false);
    picker.startPoll()('B');
    assert.equal(picker.selected, 'B');
});

for (const applied of ['live', 'pending_restart', 'saved', 'restarted']) {
    test(`${applied} reports and selects the model returned by the server`, async () => {
        const picker = pickerFixture(async (method, path, body) => {
            if (body?.model === 'asked-for') return { applied, model: 'provider-model' };
            throw new Error('unavailable');
        });
        const result = await picker.save('asked-for');
        assert.match(result.message, /provider-model/);
        assert.doesNotMatch(result.message, /asked-for/);
        assert.equal(picker.selected, 'provider-model');
        await picker.save('another');
        assert.equal(picker.selected, 'provider-model');
    });
}
