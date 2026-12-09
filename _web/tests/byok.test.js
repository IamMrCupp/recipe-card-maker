// BYOK key custody (issue #52). The key never leaves the browser except on this
// app's own /api requests, so the rules that decide where it is stored, how it is
// displayed and when assisted import is offered are worth pinning down.
//
// `storage` is injected throughout — node has no localStorage, which also proves
// the "storage unavailable" path is handled rather than thrown.

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
	BYOK_HEADER,
	MIN_KEY_LENGTH,
	STORAGE_KEY,
	assistAvailable,
	assistStatus,
	clearKey,
	getKey,
	hasKey,
	keyHeaders,
	looksLikeKey,
	maskKey,
	setKey
} from '../src/lib/byok.js';

// Obviously fake, and long enough to pass the shape check. No real key belongs
// in a test fixture — the whole point of this module is that keys stay with the
// user.
const FAKE_KEY = 'sk-ant-api03-0000000000000000TEST';

class FakeStorage {
	constructor() {
		this.map = new Map();
	}
	getItem(k) {
		return this.map.has(k) ? this.map.get(k) : null;
	}
	setItem(k, v) {
		this.map.set(k, String(v));
	}
	removeItem(k) {
		this.map.delete(k);
	}
}

// --- shape checking ---------------------------------------------------------

test('looksLikeKey accepts an sk-ant- key of a plausible length', () => {
	assert.equal(looksLikeKey(FAKE_KEY), true);
	assert.equal(looksLikeKey(`  ${FAKE_KEY}  `), true); // trimmed before checking
});

test('looksLikeKey rejects the usual paste mistakes', () => {
	assert.equal(looksLikeKey('hunter2'), false, 'a password');
	assert.equal(looksLikeKey('sk-ant-123'), false, 'truncated');
	assert.equal(looksLikeKey(`export ANTHROPIC_API_KEY=${FAKE_KEY}`), false, 'a whole shell line');
	assert.equal(looksLikeKey(`sk-ant-api03 ${'0'.repeat(30)}`), false, 'interior whitespace');
	assert.equal(looksLikeKey(''), false);
	assert.equal(looksLikeKey(null), false);
	assert.equal(looksLikeKey(undefined), false);
	assert.equal(looksLikeKey(12345), false, 'not a string');
});

test('MIN_KEY_LENGTH matches the server (_app/byok.py)', () => {
	assert.equal(MIN_KEY_LENGTH, 24);
});

// --- storing ----------------------------------------------------------------

test('setKey then getKey round-trips, trimmed', () => {
	const storage = new FakeStorage();
	setKey(`  ${FAKE_KEY}\n`, storage);
	assert.equal(getKey(storage), FAKE_KEY);
	assert.equal(hasKey(storage), true);
});

test('setKey refuses a value that is not key-shaped, and stores nothing', () => {
	const storage = new FakeStorage();
	assert.throws(() => setKey('not-a-key', storage), /Anthropic API key/);
	assert.equal(storage.getItem(STORAGE_KEY), null);
	assert.equal(hasKey(storage), false);
});

test('getKey re-checks the shape on read, so junk in storage reads as no key', () => {
	const storage = new FakeStorage();
	storage.setItem(STORAGE_KEY, 'leftover-garbage'); // e.g. an older format
	assert.equal(getKey(storage), null);
	assert.equal(hasKey(storage), false);
});

test('clearKey removes it', () => {
	const storage = new FakeStorage();
	setKey(FAKE_KEY, storage);
	clearKey(storage);
	assert.equal(getKey(storage), null);
	assert.equal(storage.getItem(STORAGE_KEY), null);
});

test('no storage at all degrades to "no key" rather than throwing', () => {
	assert.equal(getKey(null), null);
	assert.equal(hasKey(null), false);
	assert.doesNotThrow(() => clearKey(null));
	assert.throws(() => setKey(FAKE_KEY, null), /store a key/);
});

test('storage that throws on read is treated as no key', () => {
	const hostile = {
		getItem() {
			throw new Error('storage disabled');
		},
		setItem() {},
		removeItem() {}
	};
	assert.equal(getKey(hostile), null);
	assert.equal(hasKey(hostile), false);
});

// --- display ----------------------------------------------------------------

test('maskKey shows the prefix and last four only', () => {
	assert.equal(maskKey(FAKE_KEY), 'sk-ant-…TEST');
	assert.equal(maskKey(null), '');
	assert.equal(maskKey(''), '');
});

test('maskKey never reveals the middle of the key', () => {
	const masked = maskKey(FAKE_KEY);
	assert.ok(!masked.includes('api03'), masked);
	assert.ok(masked.length < FAKE_KEY.length);
});

// --- request headers --------------------------------------------------------

test('keyHeaders carries the key under the header the server reads', () => {
	const storage = new FakeStorage();
	setKey(FAKE_KEY, storage);
	assert.deepEqual(keyHeaders(storage), { 'X-Anthropic-Api-Key': FAKE_KEY });
	assert.equal(BYOK_HEADER, 'X-Anthropic-Api-Key');
});

test('keyHeaders is empty without a key, so requests go out unchanged', () => {
	assert.deepEqual(keyHeaders(new FakeStorage()), {});
	assert.deepEqual(keyHeaders(null), {});
});

// --- the gating rule --------------------------------------------------------

test('assistStatus: null capabilities means still checking', () => {
	assert.equal(assistStatus(null, false), 'checking');
	assert.equal(assistStatus(undefined, true), 'checking');
});

test('assistStatus: a server with its own key is ready, key or no key', () => {
	const caps = { llm_extraction: true, byok: true };
	assert.equal(assistStatus(caps, false), 'ready');
	assert.equal(assistStatus(caps, true), 'ready');
});

test('assistStatus: BYOK server is ready only once this browser holds a key', () => {
	const caps = { llm_extraction: false, byok: true };
	assert.equal(assistStatus(caps, false), 'needs-key');
	assert.equal(assistStatus(caps, true), 'ready');
});

test('assistStatus: a server that takes no caller key is unsupported', () => {
	// The `cli` provider: it authenticates as the logged-in CLI, so our key is
	// useless to it and must not be offered.
	const caps = { llm_extraction: false, byok: false };
	assert.equal(assistStatus(caps, true), 'unsupported');
	assert.equal(assistStatus(caps, false), 'unsupported');
});

test('assistStatus: a configured cli provider is ready without BYOK', () => {
	assert.equal(assistStatus({ llm_extraction: true, byok: false }, false), 'ready');
});

test('assistStatus tolerates a capabilities payload from an older server', () => {
	// Pre-#52 servers answer `{llm_extraction}` with no `byok` field.
	assert.equal(assistStatus({ llm_extraction: true }, false), 'ready');
	assert.equal(assistStatus({ llm_extraction: false }, true), 'unsupported');
});

test('assistAvailable is assistStatus === ready', () => {
	assert.equal(assistAvailable({ llm_extraction: false, byok: true }, true), true);
	assert.equal(assistAvailable({ llm_extraction: false, byok: true }, false), false);
	assert.equal(assistAvailable(null, true), false);
});
