"use client";

import { useEffect, useSyncExternalStore } from "react";
import ja from "./ja.json";
import { createAdminLanguageStore } from "./admin-language.mjs";

const store = createAdminLanguageStore(() =>
  typeof window === "undefined" ? undefined : window,
);
const english = (key: string) => key;
const japanese = (key: string) =>
  Object.hasOwn(ja, key) ? ja[key as keyof typeof ja] || key : key;

export function useAdminLanguage() {
  const preference = useSyncExternalStore(store.subscribe, store.preference, () => "system");
  return [preference, store.setPreference] as const;
}

export function useAdminTranslation() {
  const language = useSyncExternalStore(store.subscribe, store.language, () => "en");
  useEffect(() => { document.documentElement.lang = language; }, [language]);
  return language === "ja" ? japanese : english;
}
