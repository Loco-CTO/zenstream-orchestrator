"use client";
import { useSyncExternalStore } from "react";
import ja from "./ja.json";

function subscribe(update: () => void) {
	window.addEventListener("languagechange", update);
	return () => window.removeEventListener("languagechange", update);
}
const english = (key: string) => key;
const japanese = (key: string) =>
	Object.hasOwn(ja, key) ? ja[key as keyof typeof ja] : key;
export function useAdminTranslation() {
	const local = useSyncExternalStore(
		subscribe,
		() => navigator.language.split("-")[0] === "ja",
		() => false,
	);
	return local ? japanese : english;
}
