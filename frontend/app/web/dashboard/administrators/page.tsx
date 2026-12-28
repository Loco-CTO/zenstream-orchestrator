"use client";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import { FormEvent, useEffect, useState } from "react";
import { IconRefresh } from "@tabler/icons-react";
import { adminFetch, readSession, Session } from "../components/admin-client";
import { ReauthenticationDialog } from "../components/reauthentication-dialog";
import {
	PageHeader,
	StatusMessage,
	SurfaceCard,
} from "../components/dashboard-surface";
type Admin = { username: string; is_root: boolean; disabled: boolean };

async function fetchAdministrators(session: Session, signal?: AbortSignal) {
	const response = await adminFetch("/api/admin/accounts", session, { signal });
	return response.ok ? ((await response.json()) as Admin[]) : null;
}

export default function AdministratorsPage() {
	const tr = useAdminTranslation();
	const [session] = useState<Session | null>(readSession);
	const [accounts, setAccounts] = useState<Admin[]>([]);
	const [username, setUsername] = useState("");
	const [password, setPassword] = useState("");
	const [currentPassword, setCurrentPassword] = useState("");
	const [pendingAccount, setPendingAccount] = useState<Admin | null>(null);
	const [message, setMessage] = useState("");
	async function load() {
		if (!session) return;
		const accounts = await fetchAdministrators(session);
		if (accounts) setAccounts(accounts);
	}
	useEffect(() => {
		if (!session) return;
		const controller = new AbortController();
		void fetchAdministrators(session, controller.signal)
			.then((accounts) => {
				if (!controller.signal.aborted && accounts) setAccounts(accounts);
			})
			.catch(() => {
				if (!controller.signal.aborted)
					setMessage("Could not load administrators.");
			});
		return () => controller.abort();
	}, [session]);
	async function create(event: FormEvent) {
		event.preventDefault();
		if (!session) return;
		const r = await adminFetch("/api/admin/accounts", session, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify({ username, password, currentPassword }),
		});
		setMessage(
			r.ok
				? "Administrator created."
				: (await r.json().catch(() => null))?.detail ||
						"Could not create administrator.",
		);
		setCurrentPassword("");
		if (r.ok) {
			setUsername("");
			setPassword("");
			load();
		}
	}
	async function toggle(account: Admin, currentPassword: string) {
		if (!session?.isRoot || account.is_root)
			return "Root administrator access is required.";
		const r = await adminFetch(
			`/api/admin/accounts/${encodeURIComponent(account.username)}?disabled=${!account.disabled}`,
			session,
			{
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ currentPassword }),
			},
		);
		if (!r.ok)
			return (
				(await r.json().catch(() => null))?.detail ||
				"Could not update administrator."
			);
		setMessage("Administrator updated.");
		void load();
		return null;
	}
	return (
		<div className="max-w-6xl">
			{pendingAccount && (
				<ReauthenticationDialog
					title={
						pendingAccount.disabled
							? "Enable administrator?"
							: "Disable administrator?"
					}
					description={`Confirm this change for ${pendingAccount.username}.`}
					confirmLabel={pendingAccount.disabled ? "Enable" : "Disable"}
					onConfirm={(proof) => toggle(pendingAccount, proof)}
					onClose={() => setPendingAccount(null)}
				/>
			)}
			<PageHeader
				title={tr("Administrators")}
				description={tr(
					"Manage the local accounts that can configure this ZenStream server.",
				)}
				actions={
					<button
						onClick={() => load()}
						className="material-icon-button"
						aria-label={tr("Refresh administrators")}
						title={tr("Refresh administrators")}
					>
						<IconRefresh size={17} />
					</button>
				}
			/>
			<div className="mt-7 grid gap-6 lg:grid-cols-[1.4fr_1fr]">
				<SurfaceCard className="overflow-hidden">
					<div className="border-b console-divider px-5 py-4 text-[10px] font-bold uppercase tracking-[.16em] console-muted">
						{tr("Local administrators")}
					</div>
					{accounts.map((account) => (
						<div
							key={account.username}
							className="flex items-center justify-between border-b console-divider px-5 py-4 last:border-0"
						>
							<div>
								<p className="font-semibold">{account.username}</p>
								<p className="mt-1 text-xs console-muted">
									{account.is_root
										? "Root administrator"
										: account.disabled
											? tr("Disabled")
											: "Administrator"}
								</p>
							</div>
							{session?.isRoot && !account.is_root && (
								<button
									onClick={() => setPendingAccount(account)}
									className="rounded-lg border console-divider px-3 py-2 text-xs console-muted hover:bg-white/10"
								>
									{account.disabled ? "Enable" : "Disable"}
								</button>
							)}
						</div>
					))}
				</SurfaceCard>
				{session?.isRoot && (
					<form onSubmit={create} className="console-card rounded-2xl p-6">
						<h2 className="text-xl font-bold">{tr("Add administrator")}</h2>
						<p className="mt-2 text-sm console-muted">
							{tr(
								"Create an account that can access ZenStream and administer the server.",
							)}
						</p>
						<input
							required
							value={username}
							onChange={(e) => setUsername(e.target.value)}
							placeholder={tr("Username")}
							className="console-input mt-5 h-11 w-full rounded-xl px-4 text-sm outline-none placeholder:text-white/30"
						/>
						<input
							required
							type="password"
							autoComplete="current-password"
							value={currentPassword}
							onChange={(e) => setCurrentPassword(e.target.value)}
							placeholder={tr("Your current password")}
							aria-label={tr("Your current password")}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm"
						/>
						<input
							required
							minLength={8}
							type="password"
							value={password}
							onChange={(e) => setPassword(e.target.value)}
							placeholder={tr("Password (8+ characters)")}
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none placeholder:text-white/30"
						/>
						<button className="console-button mt-4 rounded-xl px-4 py-3 text-sm font-semibold">
							{tr("Create administrator")}
						</button>
						{message && <StatusMessage>{tr(message)}</StatusMessage>}
					</form>
				)}
			</div>
		</div>
	);
}
