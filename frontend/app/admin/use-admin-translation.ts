"use client";

import { useEffect, useSyncExternalStore } from "react";
import ja from "./ja.json";
import {
	createAdminLanguageStore,
	translateAdminText,
} from "./admin-language.mjs";

const store = createAdminLanguageStore(() =>
	typeof window === "undefined" ? undefined : window,
);
const english = (key: string) => key;
const japanese = (key: string) => translateAdminText("ja", key, ja);

export function useAdminLanguage() {
	const preference = useSyncExternalStore(
		store.subscribe,
		store.preference,
		() => "system",
	);
	return [preference, store.setPreference] as const;
}

export function useAdminTranslation() {
	const language = useSyncExternalStore(
		store.subscribe,
		store.language,
		() => "en",
	);
	useEffect(() => {
		document.documentElement.lang = language;
	}, [language]);
	return language === "ja" ? japanese : english;
}
