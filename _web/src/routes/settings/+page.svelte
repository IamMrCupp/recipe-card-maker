<script>
	import { onMount } from 'svelte';
	import { importCapabilities } from '$lib/api';
	import { clearKey, getKey, maskKey, setKey } from '$lib/byok';

	// Where the user's own Anthropic API key is entered (issue #52). The key is
	// kept in this browser and sent to this app's own API only when an assisted
	// import asks for it — the server never stores it.
	let stored = $state(/** @type {string | null} */ (null));
	let entry = $state('');
	let error = $state('');
	let saved = $state(false);
	let caps = $state(/** @type {{ llm_extraction: boolean, byok: boolean } | null} */ (null));

	onMount(() => {
		stored = getKey();
		importCapabilities()
			.then((c) => {
				caps = c;
			})
			.catch(() => {});
	});

	function save() {
		error = '';
		try {
			setKey(entry);
			stored = getKey();
			entry = '';
			saved = true;
		} catch (e) {
			error = String(e instanceof Error ? e.message : e);
		}
	}

	function forget() {
		clearKey();
		stored = null;
		saved = false;
	}
</script>

<p><a href="/">← All recipes</a></p>
<h1>AI import key</h1>

{#if caps?.llm_extraction}
	<p class="hint">
		This server already has AI import configured — you don't need your own key. Adding one here
		makes assisted imports run on your account instead.
	</p>
{:else if caps && !caps.byok}
	<p class="hint">
		This server doesn't accept a personal API key, so there's nothing to set here.
	</p>
{/if}

{#if stored}
	<p class="status">
		A key is saved in this browser: <code>{maskKey(stored)}</code>
	</p>
	<div class="actions">
		<button class="danger" onclick={forget}>Forget this key</button>
	</div>
{:else}
	<form
		onsubmit={(e) => {
			e.preventDefault();
			save();
		}}
	>
		<label>
			Anthropic API key
			<input
				bind:value={entry}
				type="password"
				placeholder="sk-ant-…"
				autocomplete="off"
				spellcheck="false"
			/>
		</label>
		<div class="actions">
			<button type="submit" disabled={!entry.trim()}>Save key</button>
		</div>
		{#if error}<p class="error">{error}</p>{/if}
	</form>
{/if}

{#if saved && stored}
	<p class="status">Saved. Photo and paste import are available now.</p>
{/if}

<section class="custody">
	<h2>What happens to this key</h2>
	<ul>
		<li>It's stored <strong>in this browser only</strong> — not on the server, not in the recipe
			database, and not in the nightly backups.</li>
		<li>It's sent to this app's own API, over the same encrypted connection you logged in with,
			only on an import you asked for. It goes to no one else.</li>
		<li>Each assisted import is a <strong>billed call on your Anthropic account</strong>. A recipe
			costs a fraction of a cent, but the spend is yours.</li>
		<li>"Forget this key" removes it from this browser. Other devices keep their own.</li>
		<li>Clearing your browser's site data also removes it.</li>
	</ul>
	<p class="hint">
		Keys come from <code>console.anthropic.com</code> → API keys. A Claude subscription is not an
		API key — the two are billed separately.
	</p>
</section>

<style>
	form {
		display: grid;
		gap: 0.75rem;
		max-width: 32rem;
	}
	label {
		display: grid;
		gap: 0.25rem;
		font-weight: 600;
	}
	input {
		font-size: 1rem;
		padding: 0.5rem 0.6rem;
		border: 1px solid var(--border);
		border-radius: 8px;
		font-family: inherit;
	}
	.actions {
		display: flex;
		align-items: center;
		gap: 0.6rem;
		margin: 0.75rem 0;
	}
	button {
		padding: 0.5rem 1rem;
		border: 1px solid var(--accent);
		background: var(--accent);
		color: var(--on-accent);
		border-radius: 8px;
		cursor: pointer;
	}
	button:disabled {
		opacity: 0.6;
		cursor: default;
	}
	button.danger {
		border-color: var(--danger);
		background: transparent;
		color: var(--danger);
	}
	.status {
		color: var(--muted);
	}
	.hint {
		color: var(--muted);
	}
	.error {
		color: var(--danger);
	}
	.custody {
		margin-top: 2rem;
		border-top: 1px solid var(--border);
		padding-top: 1rem;
	}
	.custody h2 {
		font-size: 1.05rem;
	}
	.custody li {
		margin-bottom: 0.35rem;
	}
</style>
