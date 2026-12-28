"use client";

import { useAdminLanguage, useAdminTranslation } from "./use-admin-translation";

export function InterfaceLanguageSelector() {
  const [preference, setPreference] = useAdminLanguage();
  const tr = useAdminTranslation();
  return (
    <label className="block text-sm console-muted">
      {tr("Interface language")}
      <select
        value={preference}
        onChange={(event) => setPreference(event.target.value)}
        className="console-input mt-2 h-11 w-full rounded-xl px-4"
      >
        <option value="system">{tr("System default")}</option>
        <option value="en">English</option>
        <option value="ja" lang="ja">日本語 (Japanese)</option>
      </select>
      <span className="mt-2 block">{tr("Changes apply immediately in this browser.")}</span>
    </label>
  );
}
