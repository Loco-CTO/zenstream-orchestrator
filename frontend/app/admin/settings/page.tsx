"use client";
import { useAdminTranslation } from "../use-admin-translation";

import { useState, useEffect } from "react";
import {
	adminFetch,
	readSession,
} from "../../web/dashboard/components/admin-client";
import {
	PageHeader,
	SurfaceCard,
} from "../../web/dashboard/components/dashboard-surface";

const fields = {
	publicWebUrl: [
		"Public web URL",
		"ZENSTREAM_PUBLIC_WEB_URL",
		"Address used for web links. Leave empty to use the default.",
	],
	corsOrigins: [
		"Allowed browser origins",
		"CORS_ORIGINS",
		"One HTTP or HTTPS origin per line, without paths or wildcards.",
	],
	playbackIdleSeconds: [
		"Playback session idle timeout (seconds)",
		"PLAYBACK_SESSION_IDLE_TIMEOUT_SECONDS",
		"Close inactive sessions after 15 to 3600 seconds. Applies immediately.",
	],
	metadataProviderTimeout: [
		"Metadata provider timeout (seconds)",
		"METADATA_PROVIDER_TIMEOUT_SECONDS",
		"Limit how long to wait for a metadata provider response.",
	],
	metadataImageTimeout: [
		"Artwork request timeout (seconds)",
		"METADATA_IMAGE_TIMEOUT_SECONDS",
		"Limit how long to wait for an artwork download.",
	],
} as const;
type Key = keyof typeof fields;
const keys = Object.keys(fields) as Key[];
const durations: Partial<Record<Key, [number, number]>> = {
	playbackIdleSeconds: [15, 3600],
	metadataProviderTimeout: [3, 60],
	metadataImageTimeout: [3, 60],
};
const groups = [
	{ title: "Network", restart: true, keys: ["publicWebUrl", "corsOrigins"] },
	{ title: "Playback", restart: false, keys: ["playbackIdleSeconds"] },
	{
		title: "Metadata request limits",
		restart: true,
		keys: ["metadataProviderTimeout", "metadataImageTimeout"],
	},
] satisfies { title: string; restart: boolean; keys: Key[] }[];
type Value = string | string[] | boolean | number;
type Snapshot = {
	revision: number;
	settings: Record<
		Key,
		{ value: Value; source: string; editable: boolean; restartRequired: boolean }
	>;
};
type Draft = Partial<Record<Key, string | boolean>>;

async function request(
	method: "GET" | "POST" | "PATCH",
	body?: string,
): Promise<Snapshot> {
	const session = readSession();
	if (!session) throw new Error("Sign in again.");
	const response = await adminFetch(
		"/api/admin/settings" + (method === "POST" ? "/validate" : ""),
		session,
		{
			method,
			cache: "no-store",
			headers: body ? { "Content-Type": "application/json" } : undefined,
			body,
		},
	);
	if (response.status === 403)
		throw new Error("Only a root administrator can manage server settings.");
	if (response.status === 409)
		throw new Error(
			"Settings changed elsewhere. Copy your edits and reload before saving.",
		);
	if (response.status === 422)
		throw new Error(
			"Check the public URL, allowed origins and idle timeout (15 to 3600 seconds). Environment overrides cannot be changed here.",
		);
	if (!response.ok)
		throw new Error(
			"Unable to access server settings. Reload to check the saved values.",
		);
	return response.json();
}
function display(value: Value) {
	return Array.isArray(value)
		? value.join("\n")
		: typeof value === "number"
			? String(value)
			: value;
}
export default function Settings() {
	const tr = useAdminTranslation();
	const [saved, setSaved] = useState<Snapshot>();
	const [draft, setDraft] = useState<Draft>({});
	const [preview, setPreview] = useState<Snapshot>();
	const [message, setMessage] = useState("");
	const [busy, setBusy] = useState(false);
	useEffect(() => {
		request("GET")
			.then(setSaved)
			.catch((error) => setMessage(error.message));
	}, []);
	const changes: Partial<Record<Key, Value>> = {};
	for (const key of keys) {
		const input = draft[key];
		if (input === undefined || !saved?.settings[key]?.editable) continue;
		const value =
			typeof input === "boolean"
				? input
				: key === "corsOrigins"
					? input
							.split("\n")
							.map((s) => s.trim())
							.filter(Boolean)
					: durations[key]
						? Number(input)
						: input.trim();
		if (JSON.stringify(value) !== JSON.stringify(saved.settings[key].value))
			changes[key] = value;
	}
	function edit(key: Key, value: string | boolean) {
		setDraft({ ...draft, [key]: value });
		setPreview(undefined);
		setMessage("");
	}
	async function submit() {
		if (!saved || busy) return;
		setBusy(true);
		try {
			const result = await request(
				preview ? "PATCH" : "POST",
				JSON.stringify({ revision: saved.revision, settings: changes }),
			);
			if (preview) {
				setSaved(result);
				setDraft({});
				setPreview(undefined);
				setMessage(tr("Server settings saved."));
			} else {
				setPreview(result);
				setMessage(tr("Review the changes below before saving."));
			}
		} catch (error) {
			setPreview(undefined);
			setMessage(error instanceof Error ? error.message : tr("Request failed."));
		} finally {
			setBusy(false);
		}
	}
	return (
		<div className="max-w-3xl space-y-6">
			<PageHeader
				title={tr("Server settings")}
				description={tr(
					"Manage network access and metadata preferences for this installation.",
				)}
			/>
			{saved && (
				<>
					<p className="console-muted text-sm">
						Revision {saved.revision} · {tr("Environment overrides are read-only.")}
					</p>
					{keys.some((k) => saved.settings[k]?.restartRequired) && (
						<p role="status" className="text-amber-300">
							{tr("Restart the Orchestrator to apply saved network changes.")}
						</p>
					)}
					{groups.map(({ title, restart, keys }) => (
						<SurfaceCard key={title} className="p-6">
							<h2 className="text-xl font-bold">{tr(title)}</h2>
							<p className="console-muted text-sm mt-2">
								{restart
									? tr("Changes take effect after a server restart.")
									: tr("Changes apply immediately.")}
							</p>
							{keys.map((key) => {
								const item = saved.settings[key];
								if (!item) return null;
								const value = draft[key] ?? display(item.value);
								const props = {
									id: key,
									disabled: busy || !item.editable,
									className:
										"console-input mt-3 w-full rounded-xl px-4 py-3 text-sm disabled:opacity-60",
								};
								return (
									<div key={key} className="mt-6">
										<div className="flex flex-wrap items-center justify-between gap-2">
											<label htmlFor={key} className="font-semibold">
												{tr(fields[key][0])}
											</label>
											<span className="console-muted text-xs">
												{item.editable ? item.source : fields[key][1]}
												{item.restartRequired ? " · Restart pending" : ""}
											</span>
										</div>
										<p className="console-muted mt-1 text-sm">{tr(fields[key][2])}</p>
										{typeof value === "boolean" ? (
											<input
												{...props}
												className="mt-3 size-5 accent-teal-300"
												type="checkbox"
												checked={value}
												onChange={(e) => edit(key, e.target.checked)}
											/>
										) : key === "corsOrigins" ? (
											<textarea
												{...props}
												rows={4}
												value={value}
												onChange={(e) => edit(key, e.target.value)}
											/>
										) : (
											<input
												{...props}
												type={durations[key] ? "number" : "url"}
												min={durations[key]?.[0]}
												max={durations[key]?.[1]}
												step="any"
												value={value}
												onChange={(e) => edit(key, e.target.value)}
											/>
										)}
									</div>
								);
							})}
						</SurfaceCard>
					))}
				</>
			)}
			<p role="status">{tr(message) || (!saved ? tr("Loading settings…") : "")}</p>
			{preview && (
				<SurfaceCard className="p-6 space-y-3">
					{keys
						.filter((k) => k in changes)
						.map((k) => (
							<div key={k}>
								<strong>{tr(fields[k][0])}</strong>
								<p className="whitespace-pre-wrap break-all">
									{String(display(preview.settings[k].value)) || tr("Empty")}
									{preview.settings[k].restartRequired ? " · Restart required" : ""}
								</p>
							</div>
						))}
				</SurfaceCard>
			)}
			<div className="flex gap-5 pb-8">
				<button
					className="rounded-xl bg-teal-300 px-5 py-3 font-semibold text-black disabled:opacity-50"
					disabled={busy || !Object.keys(changes).length}
					onClick={submit}
				>
					{preview ? tr("Save changes") : tr("Review changes")}
				</button>
				<button disabled={busy} onClick={() => window.location.reload()}>
					{tr("Discard and reload")}
				</button>
			</div>
		</div>
	);
}
