"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import { adminFetch, type Session } from "../components/admin-client";
import { SurfaceCard } from "../components/dashboard-surface";
import { useVisiblePolling } from "../components/use-visible-polling";

type Preparation = {
	id: string;
	item: string;
	profile: string;
	state: "queued" | "preparing" | "failed";
	updatedMs: number;
	reservations: number;
};
type Overview = {
	counts: Record<string, number>;
	more: boolean;
	jobs: Preparation[];
};
const BASE = "/api/admin/downloads";
const PAGE_SIZE = 50;
const COUNTS = [
	["queued", "Queued"],
	["preparing", "Preparing"],
	["ready", "Ready in cache"],
	["failed", "Failed"],
] as const;
const STATE_LABELS = {
	queued: "Queued",
	preparing: "Preparing",
	failed: "Failed",
};
const button =
	"rounded-lg border console-divider px-3 py-2 text-sm disabled:opacity-40";

export default function MediaPreparations({ session }: { session: Session }) {
	const tr = useAdminTranslation();
	const [data, setData] = useState<Overview>();
	const [offset, setOffset] = useState(0);
	const [busy, setBusy] = useState(false);
	const [denied, setDenied] = useState(false);
	const [error, setError] = useState("");
	const [notice, setNotice] = useState("");
	const request = useRef<{
		controller: AbortController;
		background: boolean;
	} | null>(null);
	useEffect(() => () => request.current?.controller.abort(), []);
	useEffect(() => {
		if (window.location.hash === "#media-preparations") {
			document.getElementById("media-preparations")?.scrollIntoView();
		}
	}, []);

	async function load(
		start: number,
		options: { background?: boolean; retry?: string } = {},
	) {
		const background = options.background ?? false;
		if (request.current && !request.current.controller.signal.aborted) {
			if (background || !request.current.background) return;
			request.current.controller.abort();
		}
		const current = new AbortController();
		request.current = { controller: current, background };
		if (!options.background) {
			setBusy(true);
			setError("");
			setNotice("");
		}
		try {
			if (options.retry) {
				const response = await adminFetch(
					BASE + "/" + encodeURIComponent(options.retry) + "/retry",
					session,
					{ method: "POST", signal: current.signal },
				);
				if (response.status === 403) {
					setDenied(true);
					setData(undefined);
					return;
				}
				if (response.status === 409)
					setNotice("Preparation changed, expired or the queue is full.");
				else if (!response.ok) throw new Error();
				else setNotice("Preparation queued.");
			}
			if (options.retry && start > 0) start = 0;
			const response = await adminFetch(BASE + "?offset=" + start, session, {
				cache: "no-store",
				signal: current.signal,
			});
			if (response.status === 403) {
				setDenied(true);
				setData(undefined);
				return;
			}
			if (!response.ok) throw new Error();
			const overview = (await response.json()) as Overview;
			if (current.signal.aborted) return;
			setData(overview);
			setOffset(start);
			setError("");
		} catch {
			if (!current.signal.aborted)
				setError("Could not confirm the preparation queue. Refresh to try again.");
		} finally {
			if (request.current?.controller === current) {
				request.current = null;
				if (!current.signal.aborted && !options.background) setBusy(false);
			}
		}
	}
	useVisiblePolling(() => load(offset, { background: Boolean(data) }), {
		intervalMs: 5000,
		immediate: true,
		enabled: !denied,
	});

	return (
		<section
			id="media-preparations"
			aria-labelledby="media-preparations-heading"
			className="mb-6 scroll-mt-5"
		>
			<SurfaceCard className="space-y-4 p-4 sm:p-5">
				<div className="flex flex-wrap items-start justify-between gap-3">
					<div>
						<h2 id="media-preparations-heading" className="text-lg font-semibold">
							{tr("Media preparations")}
						</h2>
						<p className="mt-1 text-sm console-muted">
							{tr(
								"The server prepares shared media files. Manage saved files and transfers on the device.",
							)}
						</p>
					</div>
					{!denied && (
						<button
							type="button"
							className={button}
							disabled={busy}
							onClick={() => void load(offset)}
						>
							{tr("Refresh preparations")}
						</button>
					)}
				</div>
				{denied ? (
					<p role="alert" className="text-sm console-muted">
						{tr("Only root administrators can view media preparations.")}
					</p>
				) : (
					<>
						{error && (
							<p role="alert" className="text-sm text-red-200">
								{tr(error)}
							</p>
						)}
						{(busy || notice) && (
							<p role="status" className="text-sm console-muted">
								{tr(busy ? "Updating preparations…" : notice)}
							</p>
						)}
						{data && (
							<>
								<dl className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
									{COUNTS.map(([key, label]) => (
										<div key={key} className="flex items-baseline gap-2">
											<dt className="console-muted">{tr(label)}</dt>
											<dd className="font-semibold tabular-nums">
												{(data.counts[key] ?? 0).toLocaleString()}
											</dd>
										</div>
									))}
								</dl>
								{data.jobs.length === 0 ? (
									<p className="text-sm console-muted">
										{tr(
											offset
												? "No preparations on this page."
												: "No queued, preparing or failed items.",
										)}
									</p>
								) : (
									<ul className="divide-y console-divider">
										{data.jobs.map((job) => (
											<li
												key={job.id}
												className="flex flex-wrap items-center justify-between gap-3 py-3"
											>
												<div className="min-w-0">
													<p className="text-sm font-semibold">
														{tr(STATE_LABELS[job.state])}
													</p>
													<p className="mt-1 text-sm console-muted">
														{job.profile} · {tr("Active reservations")}:{" "}
														{job.reservations.toLocaleString()} ·{" "}
														<time dateTime={new Date(job.updatedMs).toISOString()}>
															{new Date(job.updatedMs).toLocaleString()}
														</time>
													</p>
													<details className="mt-1 text-sm console-muted">
														<summary className="cursor-pointer">{tr("Media ID")}</summary>
														<code className="break-all">{job.item}</code>
													</details>
													{job.state === "failed" && job.reservations === 0 && (
														<p className="mt-1 text-sm console-muted">
															{tr(
																"Start the download again on the device to renew the request.",
															)}
														</p>
													)}
												</div>
												{job.state === "failed" && job.reservations > 0 && (
													<button
														type="button"
														className={button}
														disabled={busy}
														onClick={() => void load(offset, { retry: job.id })}
													>
														{tr("Retry preparation")}
													</button>
												)}
											</li>
										))}
									</ul>
								)}
								{(offset > 0 || data.more) && (
									<div className="flex gap-3">
										<button
											type="button"
											className={button}
											disabled={busy || offset === 0}
											onClick={() => void load(offset - PAGE_SIZE)}
										>
											{tr("Previous")}
										</button>
										<button
											type="button"
											className={button}
											disabled={busy || !data.more}
											onClick={() => void load(offset + PAGE_SIZE)}
										>
											{tr("Next")}
										</button>
									</div>
								)}
							</>
						)}
						<div className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
							<Link className="underline" href="/admin/playback/">
								{tr("Preparation cache settings")}
							</Link>
							<Link className="underline" href="/admin/storage/">
								{tr("Storage diagnostics")}
							</Link>
						</div>
					</>
				)}
			</SurfaceCard>
		</section>
	);
}
