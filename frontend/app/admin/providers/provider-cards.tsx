"use client";
import { useAdminTranslation } from "../use-admin-translation";
import { useEffect, useState } from "react";
import {
	adminFetch,
	readSession,
} from "../../web/dashboard/components/admin-client";
type Plugin = {
	id: string;
	name: string;
	credentialTypes: string[];
	supportsPin: boolean;
	configured: boolean;
	enabled: boolean;
	toggle: boolean;
	capabilities: string[];
	health: string;
	credentialType?: string;
	updatedAt?: string;
};
export function ProviderCards() {
	const tr = useAdminTranslation();
	const [options, setOptions] = useState<Options>({});
	const [plugins, setPlugins] = useState<Plugin[]>();
	const [failed, setFailed] = useState(false);
	const [attempt, retry] = useState(0);
	useEffect(() => {
		const session = readSession();
		if (!session) return;
		let active = true;
		adminFetch("/api/admin/metadata/plugins", session, { cache: "no-store" })
			.then(async (r) => {
				if (!r.ok) throw new Error();
				const body = await r.json();
				{
					const get = async (path: string) => {
						const r = await adminFetch(path, session, { cache: "no-store" });
						return r.ok ? r.json() : undefined;
					};
					const [settings, art] = await Promise.all([
						get("/api/admin/settings"),
						get("/api/admin/metadata/artist-artwork"),
					]);
					if (active) setOptions({ settings, art });
				}
				if (active) setPlugins(body.plugins);
			})
			.catch(() => {
				if (active) setFailed(true);
			});
		return () => {
			active = false;
		};
	}, [attempt]);
	if (failed)
		return (
			<button
				onClick={() => {
					setFailed(false);
					retry(attempt + 1);
				}}
			>
				{tr("Could not load providers. Retry")}
			</button>
		);
	if (!plugins) return <p role="status">{tr("Loading providers…")}</p>;
	return (
		<>
			{plugins.map((plugin) => (
				<Card
					key={plugin.id + "-" + attempt}
					initial={plugin}
					options={options}
					refresh={() => retry((v) => v + 1)}
				/>
			))}
		</>
	);
}
type Options = {
	settings?: {
		revision: number;
		settings: Record<string, { value: boolean; editable: boolean }>;
	};
	art?: Record<string, boolean>;
};
function Card({
	initial,
	options,
	refresh,
}: {
	initial: Plugin;
	options: Options;
	refresh: () => void;
}) {
	const tr = useAdminTranslation();
	const [plugin, setPlugin] = useState(initial);
	const [kind, setKind] = useState(initial.credentialType || "api_key");
	const [key, setKey] = useState("");
	const [pin, setPin] = useState("");
	const [busy, setBusy] = useState(false);
	const [message, setMessage] = useState("");
	const builtIn = !plugin.credentialTypes.length;
	const setting =
		plugin.id === "netease"
			? "neteaseLyrics"
			: plugin.id === "utaitedb"
				? "utaiteMetadata"
				: undefined;
	const feature = setting ? options.settings?.settings[setting] : undefined;
	async function toggle(
		target: "provider" | "text" | "portrait",
		enabled: boolean,
	) {
		const session = readSession();
		if (!session || busy) return;
		if (
			target === "portrait" &&
			enabled &&
			!window.confirm(
				tr("Enable only if you have separate permission for ") +
					plugin.name +
					tr(
						" artist images, server storage and client caching. Provider consent alone does not grant these rights.",
					),
			)
		)
			return;
		setBusy(true);
		try {
			const [path, body] =
				target === "text"
					? [
							"settings",
							{
								revision: options.settings?.revision,
								settings: { [setting!]: enabled },
							},
						]
					: target === "portrait"
						? ["metadata/artist-artwork", { [plugin.id]: enabled }]
						: ["metadata/providers/" + encodeURIComponent(plugin.id), { enabled }];
			const result = await adminFetch("/api/admin/" + path, session, {
				method: target === "provider" ? "PUT" : "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(body),
			});
			if (!result.ok) throw Error();
			refresh();
		} catch {
			setMessage(
				tr(
					"Could not update this provider. Check administrator permissions and reload for current settings.",
				),
			);
		} finally {
			setBusy(false);
		}
	}
	async function run(action: "save" | "clear" | "test" | "stored") {
		const session = readSession();
		if (!session || busy) return;
		if (
			action === "clear" &&
			!window.confirm(
				tr("Clear the saved ") +
					plugin.name +
					tr(" credential? Existing metadata will remain."),
			)
		)
			return;
		const test = action === "test" || action === "stored";
		setBusy(true);
		setMessage("");
		try {
			const response = await adminFetch(
				"/api/admin/metadata/providers/" +
					encodeURIComponent(plugin.id) +
					(test ? "/test" : "?redact=true"),
				session,
				{
					method: test ? "POST" : "PUT",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(
						action === "clear"
							? { clear: true }
							: action === "stored"
								? { useStored: true }
								: {
										credential: key.trim(),
										credentialType: kind,
										...(plugin.supportsPin ? { pin } : {}),
										validate: true,
									},
					),
				},
			);
			if (!response.ok) throw new Error();
			if (test) {
				setMessage(tr("Connection verified."));
				return;
			}
			const result = await response.json();
			setPlugin({
				...plugin,
				health: action === "save" ? "ok" : "missing_credentials",
				configured: result.configured,
				credentialType: result.credentialType,
				updatedAt: result.updatedAt,
			});
			setKey("");
			setPin("");
			setMessage(
				action === "save" ? tr("Credential saved.") : tr("Credential cleared."),
			);
		} catch {
			setMessage(
				test
					? tr(
							"Connection failed. Check for an invalid or expired key, subscriber PIN or provider outage.",
						)
					: tr(
							"Could not confirm the update. Check the credential and reload to verify its status.",
						),
			);
		} finally {
			setBusy(false);
		}
	}
	const input = "console-input mt-2 mb-4 h-11 w-full rounded-xl px-4 text-sm";
	return (
		<section className="console-card rounded-2xl p-6">
			<div className="flex items-center justify-between gap-3">
				<h2 className="text-xl font-bold">{plugin.name}</h2>
				<span
					className={
						plugin.configured ? "text-teal-300 text-sm" : "console-muted text-sm"
					}
				>
					{!plugin.enabled
						? tr("Disabled")
						: builtIn
							? tr("Enabled")
							: plugin.configured
								? tr("Configured")
								: tr("Key required")}
				</span>
			</div>
			<p className="mt-3 text-sm console-muted">
				{plugin.capabilities.join(" · ")}
			</p>
			{plugin.enabled && plugin.configured && plugin.health !== "local" && (
				<p className="mt-2 text-sm console-muted">
					{
						(
							{
								ok: tr("Last request succeeded."),
								untested: tr(
									"No request observed since startup or configuration change.",
								),
								credential_rejected: tr(
									"Credential rejected. Check expiry, key type and PIN.",
								),
								rate_limited: tr("Rate limited. Wait before trying again."),
								unavailable: tr(
									"Provider unavailable. Check connectivity and retry later.",
								),
							} as Record<string, string>
						)[plugin.health]
					}
				</p>
			)}
			{plugin.toggle && (
				<label className="mt-3 flex gap-3">
					<input
						type="checkbox"
						checked={plugin.enabled}
						disabled={busy}
						onChange={(e) => toggle("provider", e.target.checked)}
					/>
					{plugin.name} {tr("Allow requests")}
				</label>
			)}
			{setting &&
				(feature ? (
					<label className="mt-3 flex gap-3">
						<input
							type="checkbox"
							checked={feature.value}
							disabled={busy || !feature.editable}
							onChange={(e) => toggle("text", e.target.checked)}
						/>
						{plugin.id === "netease"
							? tr("Send artist and title when lyrics are missing")
							: tr("Look up aliases for exact MusicBrainz artist links")}
						{!feature.editable ? " (environment override)" : ""}
					</label>
				) : (
					<p>{tr("Root administrator access required for this setting.")}</p>
				))}
			{["deezer", "utaitedb"].includes(plugin.id) && (
				<>
					<label className="mt-3 flex gap-3">
						<input
							type="checkbox"
							checked={options.art?.[plugin.id] === true}
							disabled={busy || !options.art}
							onChange={(e) => toggle("portrait", e.target.checked)}
						/>
						{tr("Use licensed portraits for linked artists missing local artwork")}
					</label>
					<p className="mt-2 text-sm console-muted">
						{tr(
							"Requires independent permission for server storage and client caching.",
						)}
						{tr("Excluded from new offline exports.")}{" "}
						<a
							className="underline"
							href={
								plugin.id === "deezer"
									? "https://developers.deezer.com/termsofuse"
									: "https://wiki.vocadb.net/docs/license"
							}
							rel="noreferrer"
							target="_blank"
						>
							{tr("Review image rights")}
						</a>
					</p>
				</>
			)}
			{builtIn ? (
				<p className="mt-3 console-muted">
					{tr("No API key required.")}{" "}
					{plugin.id === "coverartarchive"
						? tr("Requires MusicBrainz release lookup. Local artwork takes priority.")
						: ""}
				</p>
			) : (
				<>
					{plugin.supportsPin && (
						<p className="mt-3 console-muted">
							{tr(
								"Enter the subscriber PIN with the new key if your account requires one.",
							)}
							{tr("An empty PIN replaces any saved PIN.")}
						</p>
					)}
					{plugin.updatedAt && (
						<p className="mt-3 text-xs console-muted">
							Updated {new Date(plugin.updatedAt).toLocaleString()}
						</p>
					)}
					<fieldset disabled={busy} className="mt-5 text-sm">
						{plugin.credentialTypes.length > 1 && (
							<label>
								{tr("Credential type")}
								<select
									className={input}
									value={kind}
									onChange={(e) => setKind(e.target.value)}
								>
									{plugin.credentialTypes.map((t) => (
										<option key={t} value={t}>
											{t === "api_key"
												? "v3 API key"
												: t === "read_access_token"
													? "v4 read access token"
													: t}
										</option>
									))}
								</select>
							</label>
						)}
						<label>
							{plugin.configured ? tr("Replacement") : tr("New")}{" "}
							{kind === "api_key" ? tr("API key") : "token"}
							<input
								className={input}
								type="password"
								autoComplete="new-password"
								value={key}
								onChange={(e) => {
									setKey(e.target.value);
									setMessage("");
								}}
							/>
						</label>
						{plugin.supportsPin && (
							<label>
								{tr("Subscriber PIN")}
								<input
									className={input}
									type="password"
									autoComplete="new-password"
									value={pin}
									onChange={(e) => setPin(e.target.value)}
								/>
							</label>
						)}
						<div className="flex flex-wrap gap-4">
							<button
								type="button"
								className="rounded-xl bg-teal-300 px-4 py-3 font-semibold text-black disabled:opacity-50"
								disabled={!plugin.enabled || !key.trim()}
								onClick={() => run("save")}
							>
								{tr("Validate and save")}
							</button>
							<button
								type="button"
								disabled={!plugin.enabled || !key.trim()}
								onClick={() => run("test")}
							>
								{tr("Test new key")}
							</button>
							{plugin.configured && (
								<>
									<button
										type="button"
										disabled={!plugin.enabled}
										onClick={() => run("stored")}
									>
										{tr("Test saved key")}
									</button>
									<button
										type="button"
										className="text-red-300"
										onClick={() => run("clear")}
									>
										{tr("Clear")}
									</button>
								</>
							)}
						</div>
					</fieldset>
				</>
			)}
			<p className="mt-3 text-sm" role="status">
				{busy ? tr("Contacting server…") : message}
			</p>
		</section>
	);
}
