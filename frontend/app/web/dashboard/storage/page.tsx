"use client";
import { useAdminTranslation } from "../../../admin/use-admin-translation";

import { IconRefresh } from "@tabler/icons-react";
import { useEffect, useState } from "react";
import { adminFetch, readSession } from "../components/admin-client";
import { PageHeader, SurfaceCard } from "../components/dashboard-surface";

const categories = {
	media: ["Indexed media", "Files recorded by the library scanner"],
	metadata: ["Metadata", "Server database and extracted subtitles"],
	artwork: ["Artwork", "Local, provider, and generated image caches"],
	trickplay: ["Trickplay", "Playback preview thumbnails"],
	transcodes: ["Transcodes", "Temporary playback output"],
	offline: ["Offline assets", "Server-prepared downloads and bundles"],
	lumi: ["Lumi models", "Model files managed by the server"],
} as const;

type MeasurementStatus = "pending" | "delayed" | "ready" | "failed";

type StorageOverview = {
	cacheMeasuredAt: string | null;
	cacheStatus: MeasurementStatus;
	categories: {
		category: keyof typeof categories;
		bytes: number;
		unreadablePaths: number;
	}[];
	volumes: {
		path: string;
		freeBytes: number | null;
		totalBytes: number | null;
	}[];
	volumeStatus: MeasurementStatus;
};

function formatBytes(bytes: number) {
	const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
	let value = bytes;
	let unit = 0;
	while (value >= 1024 && unit < units.length - 1) {
		value /= 1024;
		unit += 1;
	}
	return (
		value.toLocaleString(undefined, { maximumFractionDigits: 1 }) +
		" " +
		units[unit]
	);
}

function MeasurementMessage({
	status,
	pending,
	delayed,
	failed,
}: {
	status: MeasurementStatus;
	pending: string;
	delayed: string;
	failed: string;
}) {
	const tr = useAdminTranslation();
	if (status === "ready") return null;

	const message = { pending, delayed, failed }[status];
	return (
		<p
			role="status"
			className={
				status === "pending"
					? "text-sm text-[var(--text-2)]"
					: "text-sm text-[var(--warning)]"
			}
		>
			{tr(message)}
		</p>
	);
}

export default function StoragePage() {
	const tr = useAdminTranslation();
	const [overview, setOverview] = useState<StorageOverview | null>(null);
	const [attempt, setAttempt] = useState(0);
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState("");

	useEffect(() => {
		const session = readSession();
		if (!session) return;
		const controller = new AbortController();
		let retry: number | undefined;

		const load = async (refresh: boolean) => {
			try {
				const response = await adminFetch(
					"/api/admin/storage?includePending=true" +
						(refresh ? "&refresh=true" : ""),
					session,
					{ signal: controller.signal },
				);
				if (!response.ok) throw new Error("Storage usage is unavailable.");
				const result: StorageOverview = await response.json();
				if (controller.signal.aborted) return;
				setOverview(result);
				setError("");

				const states = [result.cacheStatus, result.volumeStatus];
				const delay = states.includes("pending")
					? 2_000
					: states.includes("delayed")
						? 15_000
						: 0;
				if (delay) retry = window.setTimeout(() => void load(false), delay);
			} catch {
				if (controller.signal.aborted) return;
				setError("Storage usage could not be loaded. Try refreshing.");
			}
			setLoading(false);
		};

		void load(attempt > 0);
		return () => {
			controller.abort();
			window.clearTimeout(retry);
		};
	}, [attempt]);

	const media = overview?.categories.find((entry) => entry.category === "media");
	const managed =
		overview?.categories.filter((entry) => entry.category !== "media") ?? [];
	const partial = managed.some((entry) => entry.unreadablePaths > 0);
	const managedBytes = managed.reduce((sum, entry) => sum + entry.bytes, 0);

	return (
		<div className="dashboard-page dashboard-design">
			<PageHeader
				title={tr("Server storage")}
				actions={
					<button
						type="button"
						disabled={loading}
						onClick={() => {
							setLoading(true);
							setError("");
							setAttempt((previous) => previous + 1);
						}}
						className="inline-flex min-h-9 items-center gap-2 rounded-lg border border-[var(--border-strong)] bg-[var(--surface)] px-3 text-xs font-medium text-[var(--text)] hover:bg-[var(--surface-2)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--primary)] disabled:opacity-60"
					>
						<IconRefresh size={15} aria-hidden="true" />
						{tr("Refresh")}
					</button>
				}
			/>
			{loading && !overview && (
				<p role="status" className="mb-4 text-sm text-[var(--text-2)]">
					{tr("Loading storage overview…")}
				</p>
			)}
			{error && (
				<p role="alert" className="mb-4 text-sm text-[var(--danger)]">
					{tr(error)}
				</p>
			)}
			{overview && (
				<div className="space-y-4">
					{media && (
						<SurfaceCard>
							<h2 className="text-sm font-semibold">{categories.media[0]}</h2>
							<p className="mt-1 text-3xl font-semibold tabular-nums">
								{formatBytes(media.bytes)}
							</p>
							<p className="mt-2 text-xs text-[var(--text-2)]">
								{categories.media[1]}.
							</p>
						</SurfaceCard>
					)}
					<SurfaceCard>
						<h2 className="text-sm font-semibold">
							{tr("Free space by drive or share")}
						</h2>
						<div className="mt-2">
							<MeasurementMessage
								status={overview.volumeStatus}
								pending="Checking available space…"
								delayed="Some drives or shares are taking longer to respond."
								failed="Free space could not be refreshed."
							/>
						</div>
						{overview.volumes.length ? (
							<dl className="mt-3 divide-y divide-[var(--border)] border-t border-[var(--border)]">
								{overview.volumes.map(({ path, freeBytes, totalBytes }) => (
									<div
										key={path}
										className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 py-3 text-sm"
									>
										<dt className="min-w-0 break-all font-medium">{path}</dt>
										<dd className="tabular-nums">
											{freeBytes === null || totalBytes === null ? (
												<span className="text-[var(--warning)]">{tr("Unavailable")}</span>
											) : (
												<>
													{formatBytes(freeBytes)} free{" "}
													<span className="text-[var(--text-2)]">
														of {formatBytes(totalBytes)}
													</span>
												</>
											)}
										</dd>
									</div>
								))}
							</dl>
						) : (
							overview.volumeStatus === "ready" && (
								<p className="text-sm text-[var(--text-2)]">
									{tr("No drives or shares are available.")}
								</p>
							)
						)}
					</SurfaceCard>
					<SurfaceCard>
						<div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-2">
							<div>
								<h2 className="text-sm font-semibold">{tr("Managed server data")}</h2>
								{overview.cacheMeasuredAt && (
									<p className="mt-1 text-2xl font-semibold tabular-nums">
										{formatBytes(managedBytes)}
									</p>
								)}
							</div>
							{overview.cacheMeasuredAt && (
								<p className="text-xs text-[var(--text-2)]">
									{tr("Measured")}{" "}
									<time dateTime={overview.cacheMeasuredAt}>
										{new Date(overview.cacheMeasuredAt).toLocaleString(undefined, {
											dateStyle: "medium",
											timeStyle: "medium",
										})}
									</time>
								</p>
							)}
						</div>
						<div className="mt-2">
							<MeasurementMessage
								status={overview.cacheStatus}
								pending="Measuring server data in the background…"
								delayed="The server data measurement is taking longer than expected."
								failed="Server data could not be measured. Try refreshing."
							/>
						</div>
						{partial && (
							<p className="mt-3 text-sm text-[var(--warning)]">
								{tr(
									"Some locations could not be read. The total covers the files that were measured.",
								)}
							</p>
						)}
						{managed.length > 0 && (
							<dl className="mt-4 divide-y divide-[var(--border)] border-t border-[var(--border)]">
								{managed.map(({ category, bytes, unreadablePaths }) => {
									const [label, description] = categories[category];
									return (
										<div
											key={category}
											className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-3 py-3 text-sm"
										>
											<dt className="font-medium">
												{tr(label)}
												<span className="mt-1 block text-xs font-normal text-[var(--text-2)]">
													{tr(description)}
												</span>
											</dt>
											<dd className="text-right tabular-nums">
												{unreadablePaths > 0 && bytes === 0 ? (
													<span className="text-xs text-[var(--warning)]">
														{tr("Unavailable")}
													</span>
												) : (
													formatBytes(bytes)
												)}
												{unreadablePaths > 0 && bytes > 0 && (
													<span className="block text-xs text-[var(--warning)]">
														{tr("Partial")}
													</span>
												)}
											</dd>
										</div>
									);
								})}
							</dl>
						)}
					</SurfaceCard>
				</div>
			)}
		</div>
	);
}
