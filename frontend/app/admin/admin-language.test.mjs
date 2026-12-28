import test from "node:test";
import assert from "node:assert/strict";
import {
	createAdminLanguageStore,
	LANGUAGE_KEY,
	normalizePreference,
	resolveLanguage,
	translateAdminText,
} from "./admin-language.mjs";

function browser() {
	const data = new Map(),
		events = new EventTarget();
	return {
		navigator: { language: "en-US" },
		localStorage: {
			getItem: (key) => data.get(key) ?? null,
			setItem: (key, value) => data.set(key, value),
		},
		addEventListener: events.addEventListener.bind(events),
		removeEventListener: events.removeEventListener.bind(events),
		dispatchEvent: events.dispatchEvent.bind(events),
	};
}
test("defaults, unsupported values and explicit overrides", () => {
	assert.equal(normalizePreference("fr"), "system");
	assert.equal(resolveLanguage("system", "ja-JP"), "ja");
	assert.equal(resolveLanguage("system", "fr-FR"), "en");
	assert.equal(resolveLanguage("en", "ja-JP"), "en");
	assert.equal(resolveLanguage("ja", "en-US"), "ja");
});
test("selection persists and system follows browser language changes", () => {
	const win = browser(),
		store = createAdminLanguageStore(() => win);
	let changes = 0;
	const stop = store.subscribe(() => changes++);
	store.setPreference("ja");
	assert.equal(createAdminLanguageStore(() => win).language(), "ja");
	assert.equal(win.localStorage.getItem(LANGUAGE_KEY), "ja");
	store.setPreference("system");
	win.navigator.language = "ja-JP";
	win.dispatchEvent(new Event("languagechange"));
	assert.equal(store.language(), "ja");
	win.navigator.language = "de-DE";
	win.dispatchEvent(new Event("languagechange"));
	assert.equal(store.language(), "en");
	assert.equal(changes, 4);
	stop();
});
test("server rendering defaults to system and English", () => {
	const store = createAdminLanguageStore(() => undefined);
	assert.equal(store.preference(), "system");
	assert.equal(store.language(), "en");
});

test("missing and empty translations fall back to English", () => {
	const dictionary = { Save: "保存", Missing: "" };
	assert.equal(translateAdminText("ja", "Save", dictionary), "保存");
	assert.equal(translateAdminText("ja", "Missing", dictionary), "Missing");
	assert.equal(translateAdminText("ja", "Unknown", dictionary), "Unknown");
	assert.equal(translateAdminText("en", "Save", dictionary), "Save");
});

test("translated notifications preserve names and counts", () => {
	const dictionary = {
		"Scan queued for {name}.": "{name} をキューに追加しました。",
		"Count: {count}.": "件数 {count}。",
	};
	assert.equal(
		translateAdminText("ja", "Scan queued for A$&.", dictionary),
		"A$& をキューに追加しました。",
	);
	assert.equal(translateAdminText("ja", "Count: 12.", dictionary), "件数 12。");
	assert.equal(
		translateAdminText("ja", "Count: unknown.", dictionary),
		"Count: unknown.",
	);
	assert.equal(
		translateAdminText("en", "Scan queued for A.", dictionary),
		"Scan queued for A.",
	);
});
