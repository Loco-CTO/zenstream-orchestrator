"use client";
import { useAdminTranslation } from "../../../admin/use-admin-translation";

import { useState } from "react";
import { DashboardModal } from "./dashboard-surface";

export function ReauthenticationDialog({
	title,
	description,
	confirmLabel,
	onConfirm,
	onClose,
}: {
	title: string;
	description: string;
	confirmLabel: string;
	onConfirm: (password: string) => Promise<string | null>;
	onClose: () => void;
}) {
	const tr = useAdminTranslation();
	const [password, setPassword] = useState("");
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState("");

	return (
		<DashboardModal
			open
			title={title}
			closeDisabled={busy}
			onClose={() => {
				if (!busy) onClose();
			}}
		>
			<form
				onSubmit={async (event) => {
					event.preventDefault();
					if (busy || !password) return;
					setBusy(true);
					setError("");
					try {
						const result = await onConfirm(password);
						if (result) setError(result);
						else onClose();
					} catch {
						setError("Could not reach the server. Try again.");
					} finally {
						setPassword("");
						setBusy(false);
					}
				}}
			>
				<p className="text-sm text-[var(--text-2)]">{tr(description)}</p>
				<label className="mt-4 block text-sm">
					{tr("Your current password")}
					<input
						autoFocus
						required
						type="password"
						autoComplete="current-password"
						value={password}
						onChange={(event) => setPassword(event.target.value)}
						className="console-input mt-2 h-11 w-full rounded-lg px-3"
					/>
				</label>
				{error && (
					<p className="mt-3 text-sm text-[var(--danger)]" role="alert">
						{tr(error)}
					</p>
				)}
				<div className="mt-5 flex flex-wrap justify-end gap-3">
					<button
						type="button"
						disabled={busy}
						onClick={onClose}
						className="material-icon-button px-3"
					>
						{tr("Cancel")}
					</button>
					<button
						disabled={busy || !password}
						className="console-button min-h-10 rounded-lg px-4 text-sm font-semibold disabled:opacity-50"
					>
						{busy ? tr("Saving…") : confirmLabel}
					</button>
				</div>
			</form>
		</DashboardModal>
	);
}
