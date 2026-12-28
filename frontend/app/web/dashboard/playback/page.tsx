"use client";

import Link from "next/link";
import { FormEvent, useContext, useEffect, useState } from "react";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import {
	IconPhoto,
	IconPlayerPlay,
	IconRefresh,
	IconTrash,
} from "@tabler/icons-react";
import {
	adminFetch,
	readSession,
	RootAdminContext,
	Session,
} from "../components/admin-client";
import {
	ConfirmDialog,
	PageHeader,
	StatusMessage,
	SurfaceCard,
} from "../components/dashboard-surface";

type PlaybackSettings = {
	maxTranscodes: number;
	maxTranscodesPerUser: number;
	trickplayFrameWidth: number;
	trickplayIntervalSeconds: number;
	trickplayWorkers: number;
	trickplayFfmpegThreads: number;
};
type Library = { id: string; name: string; type: string };

const DEFAULTS: PlaybackSettings = {
	maxTranscodes: 0,
	maxTranscodesPerUser: 0,
	trickplayFrameWidth: 320,
	trickplayIntervalSeconds: 10,
	trickplayWorkers: 1,
	trickplayFfmpegThreads: 4,
};

function validTrickplaySettings(
	width: number,
	intervalSeconds: number,
	workers: number,
	ffmpegThreads: number,
) {
	return (
		Number.isInteger(width) &&
		width >= 160 &&
		width <= 640 &&
		width % 16 === 0 &&
		Number.isInteger(intervalSeconds) &&
		intervalSeconds >= 1 &&
		intervalSeconds <= 60 &&
		Number.isInteger(workers) &&
		workers >= 1 &&
		workers <= 64 &&
		Number.isInteger(ffmpegThreads) &&
		ffmpegThreads >= 0 &&
		ffmpegThreads <= 64
	);
}

export default function PlaybackPage() {
	const root = useContext(RootAdminContext);
	const tr = useAdminTranslation();
	const [session, setSession] = useState<Session | null>(null);
	const [settings, setSettings] = useState<PlaybackSettings>(DEFAULTS);
	const [libraries, setLibraries] = useState<Library[]>([]);
	const [libraryId, setLibraryId] = useState("");
	const [loading, setLoading] = useState(true);
	const [saving, setSaving] = useState(false);
	const [clearing, setClearing] = useState(false);
	const [confirmClear, setConfirmClear] = useState(false);
	const [message, setMessage] = useState("");

	async function load(current: Session) {
		setLoading(true);
		const response = await adminFetch("/api/admin/playback/settings", current);
		const data = await response.json().catch(() => null);
		if (response.ok) {
			const maxTranscodes = Number(data?.maxTranscodes);
			const maxTranscodesPerUser = Number(data?.maxTranscodesPerUser);
			const trickplayFrameWidth = Number(data?.trickplayFrameWidth);
			const trickplayIntervalSeconds = Number(data?.trickplayIntervalSeconds);
			const trickplayWorkers = Number(data?.trickplayWorkers);
			const trickplayFfmpegThreads = Number(data?.trickplayFfmpegThreads);
			setSettings({
				maxTranscodes: Number.isFinite(maxTranscodes)
					? maxTranscodes
					: DEFAULTS.maxTranscodes,
				maxTranscodesPerUser: Number.isFinite(maxTranscodesPerUser)
					? maxTranscodesPerUser
					: DEFAULTS.maxTranscodesPerUser,
				trickplayFrameWidth:
					Number.isFinite(trickplayFrameWidth) && trickplayFrameWidth > 0
						? trickplayFrameWidth
						: DEFAULTS.trickplayFrameWidth,
				trickplayIntervalSeconds:
					Number.isFinite(trickplayIntervalSeconds) && trickplayIntervalSeconds > 0
						? trickplayIntervalSeconds
						: DEFAULTS.trickplayIntervalSeconds,
				trickplayWorkers:
					Number.isFinite(trickplayWorkers) && trickplayWorkers >= 1
						? trickplayWorkers
						: DEFAULTS.trickplayWorkers,
				trickplayFfmpegThreads:
					Number.isFinite(trickplayFfmpegThreads) && trickplayFfmpegThreads >= 0
						? trickplayFfmpegThreads
						: DEFAULTS.trickplayFfmpegThreads,
			});
		} else {
			setMessage(data?.detail || "Could not load playback settings.");
		}
		setLoading(false);
	}

	async function loadLibraries(current: Session) {
		const response = await adminFetch("/api/admin/libraries", current);
		if (!response.ok) return;
		const value = await response.json().catch(() => []);
		setLibraries(
			Array.isArray(value)
				? value.filter(
						(library): library is Library =>
							library?.type === "movies" || library?.type === "tv_series",
					)
				: [],
		);
	}

	useEffect(() => {
		const current = readSession();
		if (current) {
			setSession(current);
			void load(current);
			void loadLibraries(current);
		}
	}, []);

	async function clearTrickplay() {
		if (!session) return;
		setClearing(true);
		const response = await adminFetch("/api/admin/trickplay/clear", session, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify({ libraryId: libraryId || null }),
		});
		const value = await response.json().catch(() => null);
		setMessage(
			response.ok
				? `Removed ${value?.removedAssets ?? 0} trickplay records, ${value?.removedSheets ?? 0} sheets, and ${value?.removedCacheDirectories ?? 0} cache directories from ${libraryId ? "the selected library" : "all movie and TV libraries"}. The next scheduled or manual extraction will rebuild the data.`
				: value?.detail || "Could not remove trickplay data.",
		);
		setClearing(false);
		setConfirmClear(false);
	}

	async function save(event: FormEvent) {
		event.preventDefault();
		if (!session) return;
		if (
			!validTrickplaySettings(
				settings.trickplayFrameWidth,
				settings.trickplayIntervalSeconds,
				settings.trickplayWorkers,
				settings.trickplayFfmpegThreads,
			)
		) {
			setMessage(
				"Choose a frame width from 160 to 640 in 16 px steps, an interval from 1 to 60 seconds, 1 to 64 workers, and 0 to 64 FFmpeg threads.",
			);
			return;
		}
		setSaving(true);
		const response = await adminFetch("/api/admin/playback/settings", session, {
			method: "PUT",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify({
				...settings,
				trickplayFrameHeight: (settings.trickplayFrameWidth * 9) / 16,
			}),
		});
		const data = await response.json().catch(() => null);
		setMessage(
			response.ok
				? "Playback settings saved. New sessions use the updated limits."
				: data?.detail || "Could not save playback limits.",
		);
		if (response.ok) {
			setSettings((current) => ({
				maxTranscodes: Number.isFinite(Number(data?.maxTranscodes))
					? Number(data.maxTranscodes)
					: current.maxTranscodes,
				maxTranscodesPerUser: Number.isFinite(Number(data?.maxTranscodesPerUser))
					? Number(data.maxTranscodesPerUser)
					: current.maxTranscodesPerUser,
				trickplayFrameWidth:
					Number.isFinite(Number(data?.trickplayFrameWidth)) &&
					Number(data.trickplayFrameWidth) > 0
						? Number(data.trickplayFrameWidth)
						: current.trickplayFrameWidth,
				trickplayIntervalSeconds:
					Number.isFinite(Number(data?.trickplayIntervalSeconds)) &&
					Number(data.trickplayIntervalSeconds) > 0
						? Number(data.trickplayIntervalSeconds)
						: current.trickplayIntervalSeconds,
				trickplayWorkers:
					Number.isFinite(Number(data?.trickplayWorkers)) &&
					Number(data.trickplayWorkers) >= 1
						? Number(data.trickplayWorkers)
						: current.trickplayWorkers,
				trickplayFfmpegThreads:
					Number.isFinite(Number(data?.trickplayFfmpegThreads)) &&
					Number(data.trickplayFfmpegThreads) >= 0
						? Number(data.trickplayFfmpegThreads)
						: current.trickplayFfmpegThreads,
			}));
		}
		setSaving(false);
	}

	const trickplayFrameWidth = Math.max(1, settings.trickplayFrameWidth);
	const trickplayFrameHeight = (trickplayFrameWidth * 9) / 16;
	const trickplaySettingsAreValid = validTrickplaySettings(
		settings.trickplayFrameWidth,
		settings.trickplayIntervalSeconds,
		settings.trickplayWorkers,
		settings.trickplayFfmpegThreads,
	);
	const selectedLibrary = libraries.find((library) => library.id === libraryId);
	const scopeLabel = selectedLibrary?.name || "all movie and TV libraries";

	return (
		<div className="max-w-3xl">
			<ConfirmDialog
				open={confirmClear}
				title={`Delete all trickplay data from ${scopeLabel}?`}
				description={tr(
					"This removes cached trickplay records, sprite sheets, and generated cache directories for the selected scope. Library configuration, catalog data, source fingerprints, and media files remain untouched.",
				)}
				confirmLabel={tr("Delete all trickplay data")}
				destructive
				busy={clearing}
				onClose={() => setConfirmClear(false)}
				onConfirm={() => void clearTrickplay()}
			/>
			<PageHeader
				title={tr("Playback")}
				description={tr(
					"Set the server capacity available to HLS transcodes and timeline preview extraction.",
				)}
				actions={
					<button
						onClick={() => session && void load(session)}
						className="material-icon-button"
						aria-label={tr("Refresh playback settings")}
						title={tr("Refresh playback settings")}
					>
						<IconRefresh size={17} />
					</button>
				}
			/>
			{message && <StatusMessage>{tr(message)}</StatusMessage>}
			<SurfaceCard className="mt-7 p-6">
				<div className="flex items-start justify-between gap-4">
					<div>
						<h2 className="text-xl font-bold">{tr("Transcoding limits")}</h2>
						<p className="mt-3 text-sm leading-6 console-muted">
							{tr(
								"Limit concurrent FFmpeg sessions to keep the server responsive. Enter 0 for unlimited. Direct play and remux sessions do not count against these limits.",
							)}
						</p>
					</div>
					<IconPlayerPlay className="text-[#5ee3d8]" size={22} />
				</div>
				<form onSubmit={save} className="mt-6 space-y-5">
					<label className="block">
						<span className="text-sm font-semibold">
							{tr("Maximum global transcodes")}
						</span>
						<span className="mt-1 block text-xs console-muted">
							{tr(
								"Maximum number of active FFmpeg playback sessions across all users; 0 is unlimited.",
							)}
						</span>
						<input
							type="number"
							min={0}
							max={64}
							step={1}
							value={settings.maxTranscodes}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									maxTranscodes: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<label className="block">
						<span className="text-sm font-semibold">
							{tr("Trickplay FFmpeg threads per process")}
						</span>
						<span className="mt-1 block text-xs console-muted">
							{tr(
								"Explicit per-process FFmpeg threads; 0 lets FFmpeg choose automatically. Total pressure is approximately workers × threads.",
							)}
						</span>
						<input
							type="number"
							min={0}
							max={64}
							step={1}
							value={settings.trickplayFfmpegThreads}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									trickplayFfmpegThreads: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<label className="block">
						<span className="text-sm font-semibold">{tr("Trickplay workers")}</span>
						<span className="mt-1 block text-xs console-muted">
							{tr(
								"Maximum concurrent FFmpeg trickplay extractions. Use 1–64 workers.",
							)}
						</span>
						<input
							type="number"
							min={1}
							max={64}
							step={1}
							value={settings.trickplayWorkers}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									trickplayWorkers: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<label className="block">
						<span className="text-sm font-semibold">
							{tr("Maximum transcodes per user")}
						</span>
						<span className="mt-1 block text-xs console-muted">
							{tr(
								"Prevents one account from using all global transcoding capacity; 0 is unlimited.",
							)}
						</span>
						<input
							type="number"
							min={0}
							max={64}
							step={1}
							value={settings.maxTranscodesPerUser}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									maxTranscodesPerUser: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<div className="flex items-center gap-3">
						<button
							type="submit"
							disabled={loading || saving || !trickplaySettingsAreValid}
							className="console-button rounded-xl px-4 py-3 text-sm font-semibold disabled:opacity-40"
						>
							{saving ? tr("Saving…") : "Save playback limits"}
						</button>
					</div>
				</form>
			</SurfaceCard>
			<SurfaceCard className="mt-5 p-6">
				<div className="flex items-start justify-between gap-4">
					<div>
						<h2 className="text-xl font-bold">{tr("Timeline previews")}</h2>
						<p className="mt-3 text-sm leading-6 console-muted">
							{tr(
								"Choose the size of each extracted timeline-preview frame. Frames are always 16:9; narrower source media is fitted fully inside a black frame.",
							)}
						</p>
					</div>
					<IconPhoto className="text-[#5ee3d8]" size={22} />
				</div>
				<form onSubmit={save} className="mt-6 space-y-5">
					<label className="block">
						<span className="text-sm font-semibold">{tr("Frame width")}</span>
						<span className="mt-1 block text-xs console-muted">
							{tr("Frame height is locked to 16:9:")} {trickplayFrameWidth} ×{" "}
							{trickplayFrameHeight} px.
						</span>
						<input
							type="number"
							min={160}
							max={640}
							step={16}
							value={settings.trickplayFrameWidth}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									trickplayFrameWidth: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<div>
						<span className="text-sm font-semibold">{tr("Presets")}</span>
						<div className="mt-3 flex flex-wrap gap-2">
							{[160, 320, 640].map((width) => (
								<button
									key={width}
									type="button"
									onClick={() =>
										setSettings((current) => ({
											...current,
											trickplayFrameWidth: width,
										}))
									}
									className={`rounded-lg border px-3 py-2 text-sm font-semibold transition ${settings.trickplayFrameWidth === width ? "border-[#5ee3d8] bg-[#5ee3d8]/15 text-[#d8fffb]" : "border-white/15 text-white/75 hover:border-white/35"}`}
								>
									{width} × {(width * 9) / 16}
								</button>
							))}
						</div>
					</div>
					<label className="block">
						<span className="text-sm font-semibold">{tr("Frame interval")}</span>
						<span className="mt-1 block text-xs console-muted">
							{tr(
								"Seconds between extracted frames. Shorter intervals make seeking previews more precise and use more storage.",
							)}
						</span>
						<input
							type="number"
							min={1}
							max={60}
							step={1}
							value={settings.trickplayIntervalSeconds}
							onChange={(event) =>
								setSettings((current) => ({
									...current,
									trickplayIntervalSeconds: Number(event.target.value),
								}))
							}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none"
						/>
					</label>
					<div className="flex items-center gap-3">
						<button
							type="submit"
							disabled={loading || saving || !trickplaySettingsAreValid}
							className="console-button rounded-xl px-4 py-3 text-sm font-semibold disabled:opacity-40"
						>
							{saving ? tr("Saving…") : "Save timeline preview settings"}
						</button>
					</div>
				</form>
			</SurfaceCard>
			<SurfaceCard className="mt-5 p-6">
				<div className="flex items-start justify-between gap-4">
					<div>
						<h2 className="text-xl font-bold">{tr("Trickplay cache")}</h2>
						<p className="mt-3 text-sm leading-6 console-muted">
							{tr(
								"Delete generated timeline-preview data without changing the configured library or any media files. The next scheduled or manual extraction rebuilds the cache.",
							)}
						</p>
					</div>
					<IconTrash className="text-red-200" size={22} />
				</div>
				<div className="mt-6 flex flex-col gap-5 sm:flex-row sm:items-end">
					<label className="block flex-1 text-sm">
						<span className="font-semibold">{tr("Library")}</span>
						<select
							value={libraryId}
							disabled={clearing}
							onChange={(event) => setLibraryId(event.target.value)}
							className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-50"
						>
							<option value="">{tr("All movie and TV libraries")}</option>
							{libraries.map((library) => (
								<option key={library.id} value={library.id}>
									{library.name}
								</option>
							))}
						</select>
					</label>
					<button
						type="button"
						disabled={clearing}
						onClick={() => setConfirmClear(true)}
						className="flex h-11 items-center justify-center gap-2 rounded-xl border border-red-400/30 px-4 text-sm font-semibold text-red-200 hover:bg-red-400/10 disabled:opacity-50"
					>
						<IconTrash size={16} />
						{tr("Delete all trickplay data")}
					</button>
				</div>
			</SurfaceCard>
			{root && (
				<SurfaceCard className="mt-5 p-6">
					<h2 className="text-xl font-bold">{tr("Offline preparation cache")}</h2>
					<p className="mt-3 text-sm leading-6 console-muted">
						{tr(
							"The server temporarily keeps media prepared for device downloads. Set the server cache limit in bytes with",
						)}{" "}
						<code>OFFLINE_PREPARED_MAX_BYTES</code>.{" "}
						{tr(
							"The default is 20 GiB (range: 1 GiB to 1 TiB). Restart the server after changing this setting.",
						)}
					</p>
					<Link
						className="mt-3 inline-block text-sm underline"
						href="/admin/jobs/#media-preparations"
					>
						{tr("View media preparations")}
					</Link>
				</SurfaceCard>
			)}
		</div>
	);
}
