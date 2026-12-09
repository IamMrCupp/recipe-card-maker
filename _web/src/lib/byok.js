// BYOK (bring-your-own-key) key custody — client side, issue #52.
//
// The hosted app can't borrow a Claude subscription (interactive keychain OAuth,
// no `claude` binary in the container), so assisted import runs on the user's own
// Anthropic API key. That key is kept **here, in this browser**, and sent to our
// own API — same origin, over the already-authenticated channel — only on the
// requests that need it. The server never stores it: it has no user model to
// store it against, and the nightly SQLite backup would otherwise carry keys
// off-box. See `plan-byok-assisted-web.md`.
//
// Deliberately plain JS with an injectable `storage`, so `node --test` can cover
// it without a DOM.

export const STORAGE_KEY = 'rcm.anthropic_api_key';
/** The header the key rides on. Mirrors `HEADER_NAME` in `_app/byok.py`. */
export const BYOK_HEADER = 'X-Anthropic-Api-Key';
export const KEY_PREFIX = 'sk-ant-';
export const MIN_KEY_LENGTH = 24; // mirrors _app/byok.py

/**
 * `localStorage`, or null where it isn't usable (SSR prerender, private mode
 * with storage denied). Every function here degrades to "no key" rather than
 * throwing — a missing key is a supported state, not an error.
 */
function defaultStorage() {
	try {
		return globalThis.localStorage ?? null;
	} catch {
		return null; // access itself can throw when storage is blocked
	}
}

/**
 * Shape check only — same rule as the server's, so a typo is caught before a
 * billed API call. Says nothing about whether the key is valid or funded.
 * @param {unknown} value
 */
export function looksLikeKey(value) {
	if (typeof value !== 'string') return false;
	const key = value.trim();
	return key.startsWith(KEY_PREFIX) && key.length >= MIN_KEY_LENGTH && !/\s/.test(key);
}

/** @param {Storage | null} [storage] */
export function getKey(storage = defaultStorage()) {
	try {
		const key = storage?.getItem(STORAGE_KEY);
		return key && looksLikeKey(key) ? key : null;
	} catch {
		return null;
	}
}

/** @param {Storage | null} [storage] */
export function hasKey(storage = defaultStorage()) {
	return getKey(storage) !== null;
}

/**
 * Store a key, trimmed. Throws on a value that doesn't look like a key, so a
 * mis-paste never gets saved and silently fails later.
 * @param {string} value
 * @param {Storage | null} [storage]
 */
export function setKey(value, storage = defaultStorage()) {
	const key = String(value ?? '').trim();
	if (!looksLikeKey(key)) {
		throw new Error(`that doesn't look like an Anthropic API key (expected ${KEY_PREFIX}…)`);
	}
	if (!storage) throw new Error("this browser won't let the app store a key");
	storage.setItem(STORAGE_KEY, key);
	return key;
}

/** @param {Storage | null} [storage] */
export function clearKey(storage = defaultStorage()) {
	try {
		storage?.removeItem(STORAGE_KEY);
	} catch {
		/* nothing stored anyway */
	}
}

/**
 * A key as it's safe to show on screen: the prefix and the last four characters.
 * Enough to tell two keys apart, not enough to use.
 * @param {string | null} key
 */
export function maskKey(key) {
	if (!key) return '';
	return `${KEY_PREFIX}…${key.slice(-4)}`;
}

/**
 * What assisted import can do for *this* client — the whole of the per-user
 * gating rule. The server reports what it can do unaided (`llm_extraction`) and
 * what it accepts (`byok`); only the browser knows whether it holds a key.
 *
 * @param {{ llm_extraction?: boolean, byok?: boolean } | null} caps
 * @param {boolean} keyPresent
 * @returns {'checking' | 'ready' | 'needs-key' | 'unsupported'}
 */
export function assistStatus(caps, keyPresent) {
	if (!caps) return 'checking';
	if (caps.llm_extraction) return 'ready'; // server has its own key (or the CLI provider)
	if (caps.byok) return keyPresent ? 'ready' : 'needs-key';
	return 'unsupported'; // server won't take a caller's key — e.g. the cli provider
}

/**
 * @param {{ llm_extraction?: boolean, byok?: boolean } | null} caps
 * @param {boolean} keyPresent
 */
export function assistAvailable(caps, keyPresent) {
	return assistStatus(caps, keyPresent) === 'ready';
}

/**
 * Request headers carrying the key, or `{}` when there isn't one. Only ever
 * applied to same-origin `/api` requests — the key goes nowhere else.
 * @param {Storage | null} [storage]
 */
export function keyHeaders(storage = defaultStorage()) {
	const key = getKey(storage);
	return key ? { [BYOK_HEADER]: key } : {};
}
