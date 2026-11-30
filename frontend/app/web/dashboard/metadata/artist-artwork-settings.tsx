"use client";

import { FormEvent, useEffect, useState } from "react";
import { IconPhoto } from "@tabler/icons-react";
import { adminFetch, Session } from "../components/admin-client";

type Settings = { deezer: boolean; utaitedb: boolean };

const path = "/api/admin/metadata/artist-artwork";
const providers = [
	{
		key: "deezer",
		name: "Deezer",
		document: "Deezer Developer Terms",
		href: "https://developers.deezer.com/termsofuse",
	},
	{
		key: "utaitedb",
		name: "UtaiteDB",
		document: "UtaiteDB image license exclusions",
		href: "https://wiki.vocadb.net/docs/license",
	},
] as const;

export function ArtistArtworkSettings({
	session,
}: {
	session: Session | null;
}) {
	const [values, setValues] = useState<Settings | null>(null);
	const [saved, setSaved] = useState<Settings | null>(null);
	const [busy, setBusy] = useState(false);
	const [notice, setNotice] = useState("");
	const [error, setError] = useState("");
	const changes: Partial<Settings> = {};
	if (values && saved) {
		for (const { key } of providers) {
			if (values[key] !== saved[key]) changes[key] = values[key];
		}
	}
	const dirty = Object.keys(changes).length > 0;

	useEffect(() => {
		if (!session) return;
		let current = true;
		void adminFetch(path, session)
			.then(async (response) => {
				if (!response.ok) throw new Error();
				const data = (await response.json()) as Settings;
				if (current) {
					setValues(data);
					setSaved(data);
				}
			})
			.catch(() => {
				if (current)
					setError(
						"Could not load artist artwork settings. Reload this page to retry.",
					);
			});
		return () => {
			current = false;
		};
	}, [session]);

	async function save(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		if (!session || busy || !values || !dirty) return;
		setBusy(true);
		setNotice("");
		setError("");
		try {
			const response = await adminFetch(path, session, {
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify(changes),
			});
			if (!response.ok) throw new Error();
			const data = (await response.json()) as Settings;
			setValues(data);
			setSaved(data);
			setNotice("Artist artwork settings saved.");
		} catch {
			setError(
				"Could not confirm the save. Your selections are still here; retry or reload.",
			);
		} finally {
			setBusy(false);
		}
	}

	return (
		<form
			onSubmit={save}
			aria-labelledby="artist-artwork-title"
			className="console-card rounded-2xl p-6 lg:col-span-2"
		>
			<div className="flex items-start gap-4">
				<span className="rounded-xl bg-[#5ee3d8]/10 p-3 text-[#5ee3d8]">
					<IconPhoto size={22} aria-hidden="true" />
				</span>
				<div>
					<h2 id="artist-artwork-title" className="text-xl font-bold">
						Artist artwork
					</h2>
					<p className="mt-2 text-sm leading-6 console-muted">
						Fill missing artist images from profiles linked by MusicBrainz. ZenStream
						stores the originals on this server. Existing artwork takes priority.
					</p>
				</div>
			</div>
			<p
				id="artist-artwork-permission"
				className="mt-4 text-sm leading-6 console-muted"
			>
				Enable a provider only if you have permission for automatic image reuse,
				server storage and normal client caching. Enabling a provider confirms that
				permission; it doesn&apos;t grant it.
			</p>
			{values && (
				<fieldset
					className="mt-4 grid gap-3 sm:grid-cols-2"
					disabled={busy}
					aria-describedby="artist-artwork-permission"
				>
					<legend className="sr-only">Choose artist artwork providers</legend>
					{providers.map(({ key, name, document, href }) => (
						<div key={key} className="rounded-xl border console-divider p-3">
							<label className="flex min-h-8 cursor-pointer items-center gap-3 text-sm font-semibold">
								<input
									type="checkbox"
									className="h-4 w-4 accent-[#5ee3d8]"
									checked={values[key]}
									onChange={(event) => {
										const checked = event.target.checked;
										setNotice("");
										setValues((current) =>
											current ? { ...current, [key]: checked } : current,
										);
									}}
								/>
								Use {name} artist images
							</label>
							<a
								className="mt-1 inline-block text-xs text-[#5ee3d8] underline"
								href={href}
								target="_blank"
								rel="noreferrer"
							>
								{document}
							</a>
						</div>
					))}
				</fieldset>
			)}
			<p className="mt-4 text-xs leading-5 console-muted">
				Use the metadata refresh task to update existing artist links. Turning a
				provider off stops new server reads; it does not erase saved files or copies
				already cached by clients.
			</p>
			<div className="mt-4 flex flex-wrap items-center gap-3">
				<button
					type="submit"
					className="console-button rounded-xl px-4 py-3 text-sm font-semibold disabled:cursor-not-allowed disabled:opacity-50"
					disabled={!dirty || busy}
				>
					{busy ? "Saving…" : "Save artist artwork settings"}
				</button>
				<p className="text-sm console-muted" role="status">
					{notice ||
						(dirty && !busy
							? "Unsaved changes"
							: !values && !error
								? "Loading settings…"
								: "")}
				</p>
			</div>
			{error && (
				<p className="mt-3 text-sm console-muted" role="alert">
					{error}
				</p>
			)}
		</form>
	);
}
