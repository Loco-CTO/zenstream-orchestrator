"use client";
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
	credentialType?: string;
	updatedAt?: string;
};
export function ProviderCards({ keyedOnly = false }: { keyedOnly?: boolean }) {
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
				Could not load providers. Retry
			</button>
		);
	if (!plugins) return <p role="status">Loading providers…</p>;
	return (
		<>
			{plugins
				.filter((p) => !keyedOnly || p.credentialTypes.length > 0)
				.map((plugin) => (
					<Card key={plugin.id} initial={plugin} />
				))}
		</>
	);
}
function Card({ initial }: { initial: Plugin }) {
	const [plugin, setPlugin] = useState(initial);
	const [kind, setKind] = useState(initial.credentialType || "api_key");
	const [key, setKey] = useState("");
	const [pin, setPin] = useState("");
	const [busy, setBusy] = useState(false);
	const [message, setMessage] = useState("");
	const builtIn = !plugin.credentialTypes.length;
	async function run(action: "save" | "clear" | "test" | "stored") {
		const session = readSession();
		if (!session || busy) return;
		if (
			action === "clear" &&
			!window.confirm(
				"Clear the saved " +
					plugin.name +
					" credential? Existing metadata will remain.",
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
				setMessage("Connection verified.");
				return;
			}
			const result = await response.json();
			setPlugin({
				...initial,
				configured: result.configured,
				credentialType: result.credentialType,
				updatedAt: result.updatedAt,
			});
			setKey("");
			setPin("");
			setMessage(action === "save" ? "Credential saved." : "Credential cleared.");
		} catch {
			setMessage(
				test
					? "Connection failed. Check the credential and provider availability."
					: "Could not confirm the update. Check the credential and reload to verify its status.",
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
					{builtIn ? "Built in" : plugin.configured ? "Configured" : "No key"}
				</span>
			</div>
			{builtIn ? (
				<p className="mt-3 console-muted">
					No API key required. Local artwork takes priority over the Cover Art
					Archive.
				</p>
			) : (
				<>
					{plugin.id === "lastfm" && (
						<>
							<p className="mt-3 text-sm leading-6 text-[var(--text-2)]">
								Optional music enrichment for artist, album, and track biographies,
								tags, and artwork. MusicBrainz and local tags keep working without
								Last.fm. Your key is stored encrypted and never shown again.
							</p>
							<p
								id="lastfm-api-notice"
								className="mt-3 text-sm leading-6 text-[var(--text-2)]"
							>
								<strong className="font-semibold text-[var(--warning)]">
									Last.fm Pro is required from 1 December 2026.
								</strong>{" "}
								The account that owns the key needs an active Pro subscription to create
								new keys or fetch metadata with an existing key. The scrobbling
								exception does not cover ZenStream’s metadata lookups.{" "}
								<a
									className="text-[var(--primary)] underline underline-offset-2"
									href="https://support.last.fm/t/api-update-pro-will-not-be-required-to-use-scrobbling-methods/121188"
									target="_blank"
									rel="noreferrer"
								>
									Read the Last.fm API announcement
								</a>
								.
							</p>
							<p className="mt-3 text-xs console-muted">
								Create a key in the{" "}
								<a
									className="text-[#5ee3d8]"
									href="https://www.last.fm/api/account/create"
									target="_blank"
									rel="noreferrer"
								>
									Last.fm API account
								</a>
								.
							</p>
						</>
					)}
					{plugin.supportsPin && (
						<p className="mt-3 console-muted">
							Enter the subscriber PIN with the new key if your account requires one.
							An empty PIN replaces any saved PIN.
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
								Credential type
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
							{plugin.configured ? "Replacement" : "New"}{" "}
							{kind === "api_key" ? "API key" : "token"}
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
								Subscriber PIN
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
								disabled={!key.trim()}
								onClick={() => run("save")}
							>
								Validate and save
							</button>
							<button type="button" disabled={!key.trim()} onClick={() => run("test")}>
								Test new key
							</button>
							{plugin.configured && (
								<>
									<button type="button" onClick={() => run("stored")}>
										Test saved key
									</button>
									<button
										type="button"
										className="text-red-300"
										onClick={() => run("clear")}
									>
										Clear
									</button>
								</>
							)}
						</div>
					</fieldset>
					<p className="mt-3 text-sm" role="status">
						{busy ? "Contacting server…" : message}
					</p>
				</>
			)}
		</section>
	);
}
