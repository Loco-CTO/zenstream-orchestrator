export const LANGUAGE_KEY = "zenstream.admin.interfaceLanguage";

export function normalizePreference(value) {
	return value === "en" || value === "ja" ? value : "system";
}

export function resolveLanguage(preference, browserLanguage) {
	if (preference === "en" || preference === "ja") return preference;
	return typeof browserLanguage === "string" &&
		/^ja(?:-|$)/i.test(browserLanguage)
		? "ja"
		: "en";
}

export function createAdminLanguageStore(getWindow) {
	const listeners = new Set();
	let fallback = "system";
	let storageFailed = false;
	function preference() {
		const win = getWindow();
		if (!win) return "system";
		if (storageFailed) return fallback;
		try {
			return normalizePreference(win.localStorage.getItem(LANGUAGE_KEY));
		} catch {
			return fallback;
		}
	}
	function language() {
		return resolveLanguage(preference(), getWindow()?.navigator.language);
	}
	function notify() {
		for (const listener of listeners) listener();
	}
	function subscribe(listener) {
		const win = getWindow();
		if (!win) return () => {};
		listeners.add(listener);
		function onStorage(event) {
			if (event.key === LANGUAGE_KEY || event.key === null) {
				storageFailed = false;
				notify();
			}
		}
		win.addEventListener("languagechange", listener);
		win.addEventListener("storage", onStorage);
		return () => {
			listeners.delete(listener);
			win.removeEventListener("languagechange", listener);
			win.removeEventListener("storage", onStorage);
		};
	}
	function setPreference(value) {
		const win = getWindow();
		if (!win) return;
		fallback = normalizePreference(value);
		try {
			win.localStorage.setItem(LANGUAGE_KEY, fallback);
			storageFailed = false;
		} catch {
			storageFailed = true;
		}
		notify();
	}
	return { preference, language, subscribe, setPreference };
}

const templateCache = new WeakMap();
function translationTemplates(dictionary) {
	let templates = templateCache.get(dictionary);
	if (templates) return templates;
	templates = Object.entries(dictionary).flatMap(([source, translated]) => {
		if (!/\{[a-zA-Z][a-zA-Z0-9]*\}/.test(source) || !translated) return [];
		const parts = source.split(/(\{[a-zA-Z][a-zA-Z0-9]*\})/);
		const names = [];
		const pattern = parts
			.map((part) => {
				if (/^\{[a-zA-Z][a-zA-Z0-9]*\}$/.test(part)) {
					const name = part.slice(1, -1);
					names.push(name);
					return [
						"count",
						"fingerprints",
						"ranges",
						"episodes",
						"records",
						"sheets",
						"directories",
					].includes(name)
						? "(\\d+)"
						: "([\\s\\S]+?)";
				}
				return Array.from(part, (char) =>
					"\\^$.*+?()[]{}|".includes(char) ? "\\" + char : char,
				).join("");
			})
			.join("");
		return [{ pattern: new RegExp("^" + pattern + "$"), names, translated }];
	});
	templateCache.set(dictionary, templates);
	return templates;
}

export function translateAdminText(language, key, dictionary) {
	if (language !== "ja") return key;
	if (Object.hasOwn(dictionary, key) && dictionary[key]) return dictionary[key];
	for (const { pattern, names, translated } of translationTemplates(
		dictionary,
	)) {
		const match = pattern.exec(key);
		if (!match) continue;
		const values = Object.fromEntries(
			names.map((name, index) => [name, match[index + 1]]),
		);
		if (values.direction && !["up", "down"].includes(values.direction)) continue;
		if (
			values.scope &&
			![
				"the selected library",
				"all TV libraries",
				"all movie and TV libraries",
			].includes(values.scope)
		)
			continue;
		if (
			values.provider &&
			!["Sonarr", "Radarr", "Bazarr"].includes(values.provider)
		)
			continue;
		return translated.replace(/\{([a-zA-Z][a-zA-Z0-9]*)\}/g, (token, name) => {
			const value = values[name];
			if (value === undefined) return token;
			return ["scope", "direction"].includes(name) &&
				Object.hasOwn(dictionary, value)
				? dictionary[value]
				: value;
		});
	}
	return key;
}
