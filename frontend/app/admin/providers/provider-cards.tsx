"use client";

import { IconChevronRight } from "@tabler/icons-react";
import { type RefObject, useEffect, useId, useRef, useState } from "react";
import { useAdminTranslation } from "../use-admin-translation";
import {
	adminFetch,
	readSession,
} from "../../web/dashboard/components/admin-client";
import {
	EmptyState,
	SurfaceCard,
} from "../../web/dashboard/components/dashboard-surface";

type Plugin = {
	id: string;
	name: string;
	credentialTypes: string[];
	supportsPin: boolean;
	configured: boolean;
	enabled: boolean;
	toggle: boolean;
	requiresEnablementReview?: boolean;
	capabilities: string[];
	health: string;
	credentialType?: string;
	updatedAt?: string;
};

type CredentialDraft = {
	credential: string;
	credentialType: string;
	pin?: string;
};
type CredentialStatus = Pick<
	Plugin,
	"configured" | "credentialType" | "updatedAt"
>;
type Operation =
	| { action: "enablement"; enabled: boolean }
	| { action: "save" | "test"; draft: CredentialDraft }
	| { action: "clear" | "stored" };

const observation: Record<string, string> = {
	ok: "Last request succeeded.",
	untested: "No request observed since startup or configuration change.",
	credential_rejected: "Credential rejected. Check expiry, key type and PIN.",
	rate_limited: "Rate limited. Wait before trying again.",
	unavailable: "Provider unavailable. Check connectivity and retry later.",
};

const failedStatus: Record<string, string> = {
	credential_rejected: "Credential rejected",
	rate_limited: "Rate limited",
	unavailable: "Connection failed",
};

const controls =
	"rounded-lg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--primary)] disabled:cursor-not-allowed disabled:opacity-50";
const button =
	"min-h-10 border border-[var(--border-strong)] px-3 py-2 text-sm " + controls;
const field = "console-input mt-1 min-h-10 w-full px-3 " + controls;
const muted = "text-sm text-[var(--text-2)]";

export function ProviderCards() {
	const tr = useAdminTranslation();
	const [plugins, setPlugins] = useState<Plugin[]>();
	const [failed, setFailed] = useState(false);
	const [attempt, setAttempt] = useState(0);

	useEffect(() => {
		const session = readSession();
		if (!session) return;
		const controller = new AbortController();
		adminFetch("/api/admin/metadata/plugins", session, {
			cache: "no-store",
			signal: controller.signal,
		})
			.then(async (response) => {
				if (!response.ok) throw new Error();
				const body = await response.json();
				if (!Array.isArray(body.plugins)) throw new Error();
				if (!controller.signal.aborted) setPlugins(body.plugins);
			})
			.catch(() => {
				if (!controller.signal.aborted) setFailed(true);
			});
		return () => controller.abort();
	}, [attempt]);

	if (failed)
		return (
			<SurfaceCard>
				<button
					type="button"
					className={button}
					onClick={() => {
						setFailed(false);
						setAttempt(attempt + 1);
					}}
				>
					{tr("Could not load providers. Retry")}
				</button>
			</SurfaceCard>
		);

	if (!plugins)
		return (
			<div className="console-card space-y-3 p-3" role="status">
				<span className="sr-only">{tr("Loading providers…")}</span>
				{[1, 2, 3, 4].map((row) => (
					<div
						key={row}
						className="h-12 rounded-lg bg-[var(--surface-2)] motion-safe:animate-pulse"
						aria-hidden="true"
					/>
				))}
			</div>
		);

	if (plugins.length === 0)
		return (
			<SurfaceCard>
				<EmptyState>{tr("No metadata providers are available.")}</EmptyState>
			</SurfaceCard>
		);

	return (
		<ul className="console-card divide-y divide-[var(--border)]">
			{plugins.map((plugin) => (
				<li key={plugin.id}>
					<ProviderRow initial={plugin} />
				</li>
			))}
		</ul>
	);
}

function ProviderRow({ initial }: { initial: Plugin }) {
	const tr = useAdminTranslation();
	const [plugin, setPlugin] = useState(initial);
	const [open, setOpen] = useState(false);
	const [busy, setBusy] = useState(false);
	const [feedback, setFeedback] = useState<{ text: string; error?: boolean }>();
	const pending = useRef(false);
	const requiresCredential = plugin.credentialTypes.length > 0;
	const failure = plugin.enabled ? failedStatus[plugin.health] : undefined;

	async function run(operation: Operation): Promise<boolean> {
		const session = readSession();
		if (!session || pending.current) return false;
		const { action } = operation;
		const testing = action === "test" || action === "stored";
		const path = "/api/admin/metadata/providers/" + encodeURIComponent(plugin.id);
		const suffix = testing ? "/test" : "?redact=true";
		let payload;
		switch (action) {
			case "enablement":
				payload = { enabled: operation.enabled };
				break;
			case "clear":
				payload = { clear: true };
				break;
			case "stored":
				payload = { useStored: true };
				break;
			default:
				payload = { ...operation.draft, validate: true };
		}

		pending.current = true;
		setBusy(true);
		setFeedback(undefined);
		try {
			const response = await adminFetch(path + suffix, session, {
				method: testing ? "POST" : "PUT",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(payload),
			});
			if (!response.ok) throw new Error();

			if (action === "enablement") {
				const result: Plugin = await response.json();
				setPlugin(result);
				setFeedback({
					text: tr(result.enabled ? "Provider enabled." : "Provider disabled."),
				});
			} else if (testing) {
				setFeedback({ text: tr("Connection verified.") });
			} else {
				const result: CredentialStatus = await response.json();
				setPlugin((current) => ({
					...current,
					configured: result.configured,
					credentialType: result.credentialType,
					updatedAt: result.updatedAt,
					health: action === "clear" ? "missing_credentials" : "untested",
				}));
				setFeedback({
					text: tr(action === "save" ? "Credential saved." : "Credential cleared."),
				});
			}
			return true;
		} catch {
			const text = testing
				? "Connection failed. Check for an invalid or expired key, subscriber PIN or provider outage."
				: action === "enablement"
					? "Could not update this provider. Check administrator permissions and reload for current settings."
					: "Could not confirm the update. Check the credential and reload to verify its status.";
			setFeedback({ text: tr(text), error: true });
			return false;
		} finally {
			pending.current = false;
			setBusy(false);
		}
	}

	return (
		<details
			name="metadata-providers"
			className="group"
			onToggle={(event) => setOpen(event.currentTarget.open)}
		>
			<summary
				className={`grid min-h-16 cursor-pointer list-none grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-2 px-4 py-3 hover:bg-[var(--surface-2)] sm:grid-cols-[minmax(0,1fr)_auto_auto] [&::-webkit-details-marker]:hidden ${controls}`}
			>
				<span className="min-w-0">
					<span className="block font-semibold">{tr(plugin.name)}</span>
					<span className={`block ${muted}`}>
						{plugin.capabilities.map((capability) => tr(capability)).join(" · ")}
					</span>
				</span>
				<span className="col-start-1 row-start-2 flex flex-wrap gap-2 text-xs sm:col-start-2 sm:row-start-1 sm:justify-end">
					<Badge tone={plugin.enabled ? "enabled" : undefined}>
						{tr(plugin.enabled ? "Enabled" : "Disabled")}
					</Badge>
					{requiresCredential && (
						<Badge tone={plugin.configured ? undefined : "warning"}>
							{tr(plugin.configured ? "Configured" : "Key required")}
						</Badge>
					)}
					{failure && <Badge tone="error">{tr(failure)}</Badge>}
				</span>
				<IconChevronRight
					aria-hidden="true"
					size={18}
					className="col-start-2 row-start-1 text-[var(--text-2)] group-open:rotate-90 sm:col-start-3"
				/>
			</summary>
			{open && <ProviderDetails plugin={plugin} busy={busy} run={run} />}
			{open && (
				<div role="status">
					{(busy || feedback) && (
						<p
							className={`px-4 pb-4 text-sm ${feedback?.error ? "text-[var(--danger)]" : "text-[var(--primary)]"}`}
						>
							{busy ? tr("Contacting server…") : feedback?.text}
						</p>
					)}
				</div>
			)}
		</details>
	);
}

function Badge({
	children,
	tone,
}: {
	children: string;
	tone?: "enabled" | "warning" | "error";
}) {
	return (
		<span
			className={
				"rounded-full border border-[var(--border-strong)] px-2.5 py-1 " +
				(tone === "enabled"
					? "bg-[var(--primary-dim)] text-[var(--primary)]"
					: tone === "warning"
						? "text-[var(--warning)]"
						: tone === "error"
							? "text-[var(--danger)]"
							: "text-[var(--text-2)]")
			}
		>
			{children}
		</span>
	);
}

function ProviderDetails({
	plugin,
	busy,
	run,
}: {
	plugin: Plugin;
	busy: boolean;
	run: (operation: Operation) => Promise<boolean>;
}) {
	const tr = useAdminTranslation();
	const switchNote = useId();
	const credentialHeading = useId();
	const [editing, setEditing] = useState(false);
	const editButton = useRef<HTMLButtonElement>(null);
	const credentialField = useRef<HTMLInputElement>(null);
	const restoreEditFocus = useRef(false);
	const hasCredentialFields = plugin.credentialTypes.length > 0;
	const lastObservation = observation[plugin.health];

	useEffect(() => {
		if (editing) credentialField.current?.focus();
	}, [editing]);
	useEffect(() => {
		if (editing || busy || !restoreEditFocus.current) return;
		restoreEditFocus.current = false;
		editButton.current?.focus();
	}, [busy, editing]);

	function finishEditing() {
		restoreEditFocus.current = true;
		setEditing(false);
	}

	return (
		<div className="space-y-5 border-t border-[var(--border)] px-4 py-4">
			{plugin.toggle && (
				<div className="max-w-2xl space-y-3">
					<div id={switchNote} className={`${muted} space-y-2`}>
						<ConsentDescription plugin={plugin} />
					</div>
					<label className="inline-flex min-h-10 cursor-pointer items-center gap-2.5 text-sm font-semibold">
						<input
							className="peer sr-only"
							type="checkbox"
							role="switch"
							aria-describedby={switchNote}
							checked={plugin.enabled}
							disabled={busy}
							onChange={async (event) => {
								const enabled = event.target.checked;
								if ((await run({ action: "enablement", enabled })) && !enabled)
									setEditing(false);
							}}
						/>
						<span
							aria-hidden="true"
							className="relative h-6 w-10 shrink-0 rounded-full border border-[var(--border-strong)] bg-[var(--surface-3)] before:absolute before:top-0.5 before:left-0.5 before:size-[18px] before:rounded-full before:bg-[var(--text-2)] peer-checked:bg-[var(--primary-dim)] peer-checked:before:translate-x-4 peer-checked:before:bg-[var(--primary)] peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-[var(--primary)] peer-disabled:opacity-50"
						/>
						{tr("Enable provider")}
					</label>
				</div>
			)}

			{hasCredentialFields ? (
				<section aria-labelledby={credentialHeading} className="space-y-3">
					<h2 id={credentialHeading} className="text-sm font-semibold">
						{tr("Credentials")}
					</h2>
					<p className={muted}>
						{tr(
							plugin.configured
								? "A credential is saved on the server."
								: "Add the credential issued by this provider.",
						)}
					</p>
					{!plugin.enabled && (
						<p className={muted}>
							{tr("Enable this provider to validate and save a credential.")}
						</p>
					)}
					<div className="flex flex-wrap gap-2">
						<button
							ref={editButton}
							type="button"
							className={button}
							aria-expanded={editing}
							disabled={!plugin.enabled || busy}
							onClick={() => setEditing(!editing)}
						>
							{tr(plugin.configured ? "Replace credential" : "Add credential")}
						</button>
						{plugin.configured && (
							<>
								<button
									type="button"
									className={button}
									disabled={!plugin.enabled || busy}
									onClick={() => void run({ action: "stored" })}
								>
									{tr("Test saved key")}
								</button>
								<button
									type="button"
									className={`${button} text-[var(--danger)]`}
									disabled={busy}
									onClick={async () => {
										if (
											!window.confirm(
												tr("Clear the saved ") +
													plugin.name +
													tr(" credential? Existing metadata will remain."),
											)
										)
											return;
										if (await run({ action: "clear" })) setEditing(false);
									}}
								>
									{tr("Clear saved credential")}
								</button>
							</>
						)}
					</div>
					{editing && (
						<CredentialEditor
							plugin={plugin}
							busy={busy}
							run={run}
							finishEditing={finishEditing}
							credentialField={credentialField}
						/>
					)}
				</section>
			) : (
				<p className={muted}>{tr("No API key required.")}</p>
			)}

			{(lastObservation || plugin.updatedAt) && (
				<details className="group/diagnostics rounded-lg border border-[var(--border-strong)] px-3">
					<summary
						className={`flex min-h-10 cursor-pointer items-center text-sm font-semibold ${controls}`}
					>
						<span>{tr("Connection diagnostics")}</span>
						<IconChevronRight
							aria-hidden="true"
							size={16}
							className="ml-auto group-open/diagnostics:rotate-90"
						/>
					</summary>
					<div className={`${muted} space-y-2 pb-3`}>
						{lastObservation && <p>{tr(lastObservation)}</p>}
						{plugin.updatedAt && (
							<p>
								{tr("Credential updated")}{" "}
								<time dateTime={plugin.updatedAt}>
									{new Date(plugin.updatedAt).toLocaleString()}
								</time>
							</p>
						)}
					</div>
				</details>
			)}
		</div>
	);
}

function ConsentDescription({ plugin }: { plugin: Plugin }) {
	const tr = useAdminTranslation();
	return (
		<>
			{plugin.id === "netease" ? (
				<p>
					{tr(
						"When local lyrics are missing, ZenStream sends the track title and artist to NetEase.",
					)}
				</p>
			) : plugin.id === "coverartarchive" ? (
				<p>
					{tr("Requires MusicBrainz release lookup. Local artwork takes priority.")}
				</p>
			) : (
				<p>
					{tr(
						"Enabling this provider allows ZenStream to send matching searches and identifiers to it for the listed capabilities.",
					)}
				</p>
			)}
			{plugin.requiresEnablementReview && (
				<p className="text-[var(--warning)]">
					{tr(
						"UtaiteDB was disabled during the upgrade because only one of its capabilities was enabled. Turning it on now enables both linked artist metadata and portraits.",
					)}
				</p>
			)}
			{(plugin.id === "deezer" || plugin.id === "utaitedb") && (
				<p>
					{tr(
						"Enable only if you have permission to use and cache this provider’s artist images.",
					)}{" "}
					{tr("Excluded from new offline exports.")}{" "}
					<a
						className={`text-[var(--primary)] underline ${controls}`}
						href={
							plugin.id === "deezer"
								? "https://developers.deezer.com/termsofuse"
								: "https://wiki.vocadb.net/docs/license"
						}
						target="_blank"
						rel="noreferrer"
					>
						{tr("Review image rights")}
					</a>
				</p>
			)}
		</>
	);
}

function CredentialEditor({
	plugin,
	busy,
	run,
	finishEditing,
	credentialField,
}: {
	plugin: Plugin;
	busy: boolean;
	run: (operation: Operation) => Promise<boolean>;
	finishEditing: () => void;
	credentialField: RefObject<HTMLInputElement | null>;
}) {
	const tr = useAdminTranslation();
	const tokenType = "read_access_token";
	const legacyTokenTypes = ["bearer", "v4"];
	const supportsCanonicalToken = plugin.credentialTypes.includes(tokenType);
	const credentialTypes = supportsCanonicalToken
		? plugin.credentialTypes.filter((type) => !legacyTokenTypes.includes(type))
		: plugin.credentialTypes;
	const [kind, setKind] = useState(
		supportsCanonicalToken &&
			legacyTokenTypes.includes(plugin.credentialType ?? "")
			? tokenType
			: plugin.credentialType || credentialTypes[0],
	);
	const [credential, setCredential] = useState("");
	const [pin, setPin] = useState("");
	const disabled = !plugin.enabled || busy;
	const draft = {
		credential: credential.trim(),
		credentialType: kind,
		...(plugin.supportsPin ? { pin } : {}),
	};

	return (
		<form
			className="max-w-lg space-y-4 rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] p-4"
			onSubmit={async (event) => {
				event.preventDefault();
				if (!disabled && draft.credential && (await run({ action: "save", draft })))
					finishEditing();
			}}
		>
			<fieldset className="space-y-3 text-sm" disabled={disabled}>
				{credentialTypes.length > 1 && (
					<label className="block">
						{tr("Credential type")}
						<select
							className={field}
							value={kind}
							onChange={(event) => setKind(event.target.value)}
						>
							{credentialTypes.map((type) => (
								<option key={type} value={type}>
									{tr(
										type === "api_key"
											? "v3 API key"
											: type === tokenType
												? "v4 read access token"
												: type,
									)}
								</option>
							))}
						</select>
					</label>
				)}
				<label className="block">
					{tr(kind === "api_key" ? "API key" : "Access token")}
					<input
						ref={credentialField}
						className={field}
						type="password"
						autoComplete="new-password"
						value={credential}
						onChange={(event) => setCredential(event.target.value)}
					/>
				</label>
				{plugin.supportsPin && (
					<label className="block">
						{tr("Subscriber PIN")}
						<input
							className={field}
							type="password"
							autoComplete="new-password"
							value={pin}
							onChange={(event) => setPin(event.target.value)}
						/>
						<span className={`mt-1 block ${muted}`}>
							{tr(
								"Enter the subscriber PIN with the new key if your account requires one.",
							)}{" "}
							{tr("An empty PIN replaces any saved PIN.")}
						</span>
					</label>
				)}
			</fieldset>
			<div className="flex flex-wrap gap-2">
				<button
					type="submit"
					className={`console-button min-h-10 px-3 py-2 text-sm font-semibold ${controls}`}
					disabled={disabled || !draft.credential}
				>
					{tr("Validate and save")}
				</button>
				<button
					type="button"
					className={button}
					disabled={disabled || !draft.credential}
					onClick={() => void run({ action: "test", draft })}
				>
					{tr("Test new key")}
				</button>
				<button
					type="button"
					className={button}
					disabled={busy}
					onClick={finishEditing}
				>
					{tr("Cancel")}
				</button>
			</div>
		</form>
	);
}
