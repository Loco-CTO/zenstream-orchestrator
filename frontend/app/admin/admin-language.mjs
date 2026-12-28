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

export function translateAdminText(language, key, dictionary) {
	return language === "ja" && Object.hasOwn(dictionary, key) && dictionary[key]
		? dictionary[key]
		: key;
}
