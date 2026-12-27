"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { adminFetch, Session } from "../components/admin-client";
import { StatusMessage, SurfaceCard } from "../components/dashboard-surface";
import { ReauthenticationDialog } from "../components/reauthentication-dialog";

const base = "/api/admin/accounts";
const records = {
	itemState: "Saved item activity",
	playEvents: "Playback records",
	playlists: "Playlists",
	follows: "Follows",
	offlineSelections: "Server download selections",
	libraryGrants: "Library permissions",
} as const;
const inputClass = "console-input mt-1 h-10 w-full rounded-lg px-3";
const buttonClass =
	"console-button min-h-10 rounded-lg px-3 text-sm font-semibold disabled:opacity-50";

type Preview = {
	source: { username: string };
	destination: { username: string };
	serverRecords: Record<
		keyof typeof records,
		{ source: number; destination: number }
	>;
};

type Preparation = {
	operationId: string;
	state: "preparing" | "cancelled" | "expired";
	expiresAt: string;
};

async function failureMessage(response: Response, fallback: string) {
	const data = await response.json().catch(() => null);
	return typeof data?.detail === "string" ? data.detail : fallback;
}

function preparationRequestId() {
	if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
	const bytes = crypto.getRandomValues(new Uint8Array(16));
	bytes[6] = (bytes[6] & 0x0f) | 0x40;
	bytes[8] = (bytes[8] & 0x3f) | 0x80;
	const hex = Array.from(bytes, (byte) =>
		byte.toString(16).padStart(2, "0"),
	).join("");
	return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function AccountConsolidation({ session }: { session: Session }) {
	const [destination, setDestination] = useState("");
	const [review, setReview] = useState<{
		preview: Preview;
		requestId: string;
	} | null>(null);
	const [active, setActive] = useState<Preparation | null>(null);
	const [pending, setPending] = useState(false);
	const [cancelOpen, setCancelOpen] = useState(false);
	const [error, setError] = useState("");
	const [status, setStatus] = useState("");
	const inFlight = useRef(false);

	useEffect(() => {
		const controller = new AbortController();
		void (async () => {
			try {
				const response = await adminFetch(
					"/api/account/consolidation-preparations",
					session,
					{
						signal: controller.signal,
					},
				);
				if (!response.ok) throw new Error();
				const data = (await response.json()) as { preparations: Preparation[] };
				if (!controller.signal.aborted)
					setActive(
						(current) =>
							current ??
							data.preparations.find((value) => value.state === "preparing") ??
							null,
					);
			} catch {
				if (!controller.signal.aborted)
					setError(
						"Could not check for an existing preparation. Refresh this page to retry.",
					);
			}
		})();
		return () => controller.abort();
	}, [session]);

	async function submit(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		if (inFlight.current || !destination.trim() || active) return;
		inFlight.current = true;
		setPending(true);
		setError("");
		setStatus("");
		const form = event.currentTarget;
		const values = new FormData(form);
		const proof = {
			targetUsername: destination.trim(),
			currentPassword: values.get("sourcePassword"),
			targetPassword: values.get("destinationPassword"),
		};
		form.reset();
		try {
			const response = await adminFetch(
				`${base}/${review ? "consolidation-preparations" : "consolidation-preview"}`,
				session,
				{
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify(
						review ? { ...proof, requestId: review.requestId } : proof,
					),
				},
			);
			if (!response.ok) {
				setError(
					await failureMessage(response, "Could not open the account transfer."),
				);
				return;
			}
			if (review) {
				setActive((await response.json()) as Preparation);
				setReview(null);
				setStatus("Preparation opened.");
			} else {
				const preview = (await response.json()) as Preview;
				setReview({ preview, requestId: preparationRequestId() });
			}
		} catch {
			setError("Could not reach the server. Try again.");
		} finally {
			inFlight.current = false;
			setPending(false);
		}
	}

	async function cancel(password: string) {
		if (!active) return null;
		const response = await adminFetch(
			`${base}/consolidation-preparations/${encodeURIComponent(active.operationId)}/cancel`,
			session,
			{
				method: "POST",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ currentPassword: password }),
			},
		);
		if (!response.ok)
			return failureMessage(response, "Could not cancel the preparation.");
		setActive(null);
		setStatus("Preparation closed.");
		return null;
	}

	const preview = review?.preview;
	return (
		<SurfaceCard className="mt-6">
			<div className="max-w-xl space-y-3">
				<h2 className="font-semibold">Transfer account data and root access</h2>
				{active ? (
					<>
						<p className="text-sm console-muted">
							Preparation expires{" "}
							<time dateTime={active.expiresAt}>
								{new Date(active.expiresAt).toLocaleString()}
							</time>
							. Open Account Transfer on each registered device to stage its downloads
							and pending changes. Then sign in to each account in ZenStream to review
							and approve the same transfer.
						</p>
						<button
							type="button"
							className="material-icon-button px-3"
							onClick={() => setCancelOpen(true)}
						>
							Cancel preparation
						</button>
					</>
				) : (
					<form onSubmit={submit} className="space-y-3">
						<p className="text-sm console-muted">
							The destination will become the root administrator when the approved
							transfer finishes. The imported account will be retired. Sync pending
							changes on each device before opening the preparation.
						</p>
						{preview && (
							<div className="overflow-x-auto">
								<table className="w-full text-left text-sm">
									<caption className="text-left font-medium">Server preview</caption>
									<thead>
										<tr className="border-b console-divider">
											<th scope="col" className="py-2 pr-3">
												Records
											</th>
											<th scope="col" className="break-all pr-3">
												{preview.source.username}
											</th>
											<th scope="col" className="break-all">
												{preview.destination.username}
											</th>
										</tr>
									</thead>
									<tbody>
										{Object.entries(records).map(([key, label]) => (
											<tr key={key}>
												<th scope="row" className="py-1 pr-3 font-normal">
													{label}
												</th>
												<td>{preview.serverRecords[key as keyof typeof records].source}</td>
												<td>
													{preview.serverRecords[key as keyof typeof records].destination}
												</td>
											</tr>
										))}
									</tbody>
								</table>
								<p className="mt-2 text-sm console-muted">
									Device downloads and conflicts appear in the final review. Enter both
									passwords again to open the preparation.
								</p>
							</div>
						)}
						<label className="block text-sm">
							Destination username
							<input
								required
								value={destination}
								disabled={pending || Boolean(preview)}
								autoComplete="off"
								className={inputClass}
								onChange={(event) => setDestination(event.target.value)}
							/>
						</label>
						<label className="block text-sm">
							Your current password
							<input
								required
								name="sourcePassword"
								type="password"
								autoComplete="current-password"
								disabled={pending}
								className={inputClass}
							/>
						</label>
						<label className="block text-sm">
							Destination password
							<input
								required
								name="destinationPassword"
								type="password"
								autoComplete="off"
								disabled={pending}
								className={inputClass}
							/>
						</label>
						<div className="flex flex-wrap gap-2">
							<button disabled={pending} className={buttonClass}>
								{pending
									? "Contacting server…"
									: preview
										? "Open preparation"
										: "Preview account transfer"}
							</button>
							{preview && (
								<button
									type="button"
									disabled={pending}
									className="min-h-10 rounded-lg border console-divider px-3 text-sm font-semibold console-muted disabled:opacity-50"
									onClick={() => {
										setReview(null);
										setError("");
									}}
								>
									Change destination
								</button>
							)}
						</div>
					</form>
				)}
				{status && <StatusMessage>{status}</StatusMessage>}
				{error && (
					<p role="alert" className="text-sm text-[var(--danger)]">
						{error}
					</p>
				)}
			</div>
			{cancelOpen && (
				<ReauthenticationDialog
					title="Cancel the account transfer preparation?"
					description="Both accounts can continue using their current data. Devices release their staged changes when they reconnect and confirm cancellation."
					confirmLabel="Cancel preparation"
					onConfirm={cancel}
					onClose={() => setCancelOpen(false)}
				/>
			)}
		</SurfaceCard>
	);
}
