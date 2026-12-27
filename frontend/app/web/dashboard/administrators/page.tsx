"use client";
import { FormEvent, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { IconRefresh } from "@tabler/icons-react";
import {
	adminFetch,
	clearSession,
	readSession,
	Session,
} from "../components/admin-client";
import { ReauthenticationDialog } from "../components/reauthentication-dialog";
import { AccountConsolidation } from "./account-consolidation";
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
	const router = useRouter();
	const [session] = useState<Session | null>(readSession);
	const [accounts, setAccounts] = useState<Admin[]>([]);
	const [username, setUsername] = useState("");
	const [password, setPassword] = useState("");
	const [currentPassword, setCurrentPassword] = useState("");
	const [pendingAccount, setPendingAccount] = useState<Admin | null>(null);
	const [transferOpen, setTransferOpen] = useState(false);
	const [targetUsername, setTargetUsername] = useState("");
	const [targetPassword, setTargetPassword] = useState("");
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
	async function transfer(currentPassword: string) {
		if (!session?.isRoot || !targetUsername.trim() || !targetPassword)
			return "Enter the destination username and password.";
		const response = await adminFetch(
			"/api/admin/accounts/transfer-legacy-role",
			session,
			{
				method: "POST",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ targetUsername, targetPassword, currentPassword }),
			},
		);
		setTargetPassword("");
		if (!response.ok)
			return (
				(await response.json().catch(() => null))?.detail ||
				"Could not transfer root access."
			);
		clearSession();
		router.replace("/admin/login/?signin=1");
		return null;
	}
	return (
		<div className="max-w-6xl">
			{transferOpen && (
				<ReauthenticationDialog
					title="Transfer root access?"
					description={`Transfer root access to ${targetUsername}. Both accounts will be signed out, and you can sign in to ZenStream with the destination account.`}
					confirmLabel="Transfer root access"
					onConfirm={transfer}
					onClose={() => {
						setTransferOpen(false);
						setTargetPassword("");
					}}
				/>
			)}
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
				title="Administrators"
				description="Manage the local accounts that can configure this ZenStream server."
				actions={
					<button
						onClick={() => load()}
						className="material-icon-button"
						aria-label="Refresh administrators"
						title="Refresh administrators"
					>
						<IconRefresh size={17} />
					</button>
				}
			/>
			<div className="mt-7 grid gap-6 lg:grid-cols-[1.4fr_1fr]">
				<SurfaceCard className="overflow-hidden">
					<div className="border-b console-divider px-5 py-4 text-[10px] font-bold uppercase tracking-[.16em] console-muted">
						Local administrators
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
											? "Disabled"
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
						<h2 className="text-xl font-bold">Add administrator</h2>
						<p className="mt-2 text-sm console-muted">
							Create an account that can access ZenStream and administer the server.
						</p>
						<input
							required
							value={username}
							onChange={(e) => setUsername(e.target.value)}
							placeholder="Username"
							className="console-input mt-5 h-11 w-full rounded-xl px-4 text-sm outline-none placeholder:text-white/30"
						/>
						<input
							required
							type="password"
							autoComplete="current-password"
							value={currentPassword}
							onChange={(e) => setCurrentPassword(e.target.value)}
							placeholder="Your current password"
							aria-label="Your current password"
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm"
						/>
						<input
							required
							minLength={8}
							type="password"
							value={password}
							onChange={(e) => setPassword(e.target.value)}
							placeholder="Password (8+ characters)"
							className="console-input mt-3 h-11 w-full rounded-xl px-4 text-sm outline-none placeholder:text-white/30"
						/>
						<button className="console-button mt-4 rounded-xl px-4 py-3 text-sm font-semibold">
							Create administrator
						</button>
						{message && <StatusMessage>{message}</StatusMessage>}
					</form>
				)}
			</div>
			{session?.isRoot && session.legacyImported && (
				<AccountConsolidation session={session} />
			)}
			{session?.isRoot && session.legacyImported && (
				<SurfaceCard className="mt-6">
					<form
						className="max-w-xl space-y-3"
						onSubmit={(event) => {
							event.preventDefault();
							setTransferOpen(true);
						}}
					>
						<h2 className="font-semibold">Transfer root access only</h2>
						<p className="text-sm text-[var(--text-2)]">
							Transfer root access to the account you already use for media. Each
							account keeps its library access, watch history, and downloads.
						</p>
						<label className="block text-sm">
							Destination username
							<input
								required
								value={targetUsername}
								onChange={(event) => setTargetUsername(event.target.value)}
								className="console-input mt-1 h-10 w-full rounded-lg px-3"
							/>
						</label>
						<label className="block text-sm">
							Destination password
							<input
								required
								type="password"
								autoComplete="off"
								value={targetPassword}
								onChange={(event) => setTargetPassword(event.target.value)}
								className="console-input mt-1 h-10 w-full rounded-lg px-3"
							/>
						</label>
						<button className="console-button min-h-10 rounded-lg px-3 text-sm font-semibold">
							Review root access transfer
						</button>
					</form>
				</SurfaceCard>
			)}
		</div>
	);
}
