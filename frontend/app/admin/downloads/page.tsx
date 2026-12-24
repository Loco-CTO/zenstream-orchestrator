"use client";
import { useEffect, useState } from "react";
import {
	adminFetch,
	readSession,
} from "../../web/dashboard/components/admin-client";
import {
	PageHeader,
	SurfaceCard,
} from "../../web/dashboard/components/dashboard-surface";

type Job = {
	id: string;
	item: string;
	profile: string;
	state: string;
	updatedMs: number;
	reservations: number;
};
type Overview = { counts: Record<string, number>; more: boolean; jobs: Job[] };
const base = "/api/admin/downloads";
const button =
	"rounded-xl border console-divider px-4 py-2 text-sm disabled:opacity-40";

export default function Downloads() {
	const [data, setData] = useState<Overview>();
	const [offset, setOffset] = useState(0);
	const [busy, setBusy] = useState(false);
	const [message, setMessage] = useState("");
	async function load(start: number, id?: string) {
		const session = readSession();
		if (!session) return;
		setBusy(true);
		setMessage("");
		try {
			if (id) {
				const retry = await adminFetch(
					base + "/" + encodeURIComponent(id) + "/retry",
					session,
					{ method: "POST" },
				);
				if (retry.status === 409)
					setMessage(
						"Preparation changed, expired or the queue is full. Check the updated list.",
					);
				else if (!retry.ok) throw new Error();
				else setMessage("Preparation queued.");
			}
			const response = await adminFetch(base + "?offset=" + start, session, {
				cache: "no-store",
			});
			if (response.status === 403) {
				setMessage("Only root administrators can view download preparations.");
				setData(undefined);
				return;
			}
			if (!response.ok) throw new Error();
			setData(await response.json());
			setOffset(start);
		} catch {
			setMessage("Could not confirm the queue state. Refresh to try again.");
		} finally {
			setBusy(false);
		}
	}
	useEffect(() => {
		void load(0);
	}, []);
	return (
		<div className="max-w-5xl space-y-6">
			<PageHeader
				title="Downloads"
				description="Server preparations can serve multiple devices. Manage saved files and transfers on each device."
				actions={
					<button className={button} disabled={busy} onClick={() => load(offset)}>
						Refresh
					</button>
				}
			/>
			<p role="status">{busy ? "Updating queue…" : message}</p>
			{data && (
				<>
					<div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
						{["queued", "preparing", "ready", "failed"].map((state) => (
							<SurfaceCard key={state} className="p-5">
								<p className="capitalize console-muted">{state}</p>
								<strong className="text-2xl">{data.counts[state] ?? 0}</strong>
							</SurfaceCard>
						))}
					</div>
					<SurfaceCard className="p-6">
						<h2 className="text-xl font-bold">Active and failed preparations</h2>
						<p className="mt-2 text-sm console-muted">
							Retry is available while a device still reserves the item. Expired
							requests must be renewed on the device.
						</p>
						{!data.jobs.length && (
							<p className="mt-6">No preparations on this page.</p>
						)}
						{data.jobs.map((job) => (
							<div
								key={job.id}
								className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t console-divider pt-4"
							>
								<div className="min-w-0">
									<p className="break-all font-semibold">{job.item}</p>
									<p className="text-sm console-muted">
										{job.profile} · {job.reservations} active reservations ·{" "}
										{new Date(job.updatedMs).toLocaleString()}
									</p>
								</div>
								<div className="flex items-center gap-4">
									<span className="capitalize">{job.state}</span>
									{job.state === "failed" && (
										<button
											className={button}
											disabled={busy || job.reservations === 0}
											onClick={() => load(offset, job.id)}
										>
											Retry
										</button>
									)}
								</div>
							</div>
						))}
					</SurfaceCard>
					{(offset > 0 || data.more) && (
						<div className="flex gap-4">
							<button
								className={button}
								disabled={busy || offset === 0}
								onClick={() => load(offset - 50)}
							>
								Previous
							</button>
							<button
								className={button}
								disabled={busy || !data.more}
								onClick={() => load(offset + 50)}
							>
								Next
							</button>
						</div>
					)}
				</>
			)}
		</div>
	);
}
