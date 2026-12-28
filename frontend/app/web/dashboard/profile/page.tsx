"use client";
import { FormEvent, useState } from "react";
import { InterfaceLanguageSelector } from "../../../admin/interface-language-selector";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import { useRouter } from "next/navigation";
import {
	adminFetch,
	clearSession,
	readSession,
	saveSession,
	Session,
} from "../components/admin-client";
import { PageHeader, StatusMessage } from "../components/dashboard-surface";
export default function ProfilePage() {
	const tr = useAdminTranslation();
	const router = useRouter();
	const [session, setSession] = useState<Session | null>(readSession);
	const [username, setUsername] = useState(() => session?.username ?? "");
	const [password, setPassword] = useState("");
	const [currentPassword, setCurrentPassword] = useState("");
	const [message, setMessage] = useState("");
	async function submit(event: FormEvent) {
		event.preventDefault();
		if (!session) return;
		const r = await adminFetch("/api/admin/profile", session, {
			method: "PATCH",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify({
				username,
				...(password ? { password } : {}),
				currentPassword,
			}),
		});
		if (!r.ok) {
			setMessage(
				(await r.json().catch(() => null))?.detail ||
					tr("Could not update profile."),
			);
			return;
		}
		if (password) {
			clearSession();
			router.replace("/admin/login/?signin=1");
			return;
		}
		const data = await r.json();
		const next = { ...session, username: data.username };
		saveSession(next);
		setSession(next);
		setPassword("");
		setCurrentPassword("");
		setMessage("Profile updated successfully.");
	}
	return (
		<div className="max-w-3xl">
			<PageHeader
				title={tr("Profile & security")}
				description={tr(
					"Update the credentials used to administer this ZenStream server.",
				)}
			/>
			<form
				onSubmit={submit}
				className="console-card mt-7 max-w-xl rounded-2xl p-6"
			>
				<h2 className="text-xl font-bold">{tr("Administrator credentials")}</h2>
				<p className="mt-2 text-sm leading-6 console-muted">
					{tr("Changing your password signs you out of ZenStream on all devices.")}
				</p>
				<label className="mt-6 block text-sm console-muted">
					{tr("Username")}
					<input
						required
						value={username}
						onChange={(e) => setUsername(e.target.value)}
						className="console-input mt-2 h-11 w-full rounded-xl px-4 outline-none"
					/>
				</label>
				<label className="mt-4 block text-sm console-muted">
					{tr("Current password")}
					<input
						required
						type="password"
						autoComplete="current-password"
						value={currentPassword}
						onChange={(e) => setCurrentPassword(e.target.value)}
						className="console-input mt-2 h-11 w-full rounded-xl px-4 outline-none"
					/>
				</label>
				<label className="mt-4 block text-sm console-muted">
					{tr("New password")}
					<input
						minLength={8}
						type="password"
						value={password}
						onChange={(e) => setPassword(e.target.value)}
						placeholder={tr("Leave blank to keep current password")}
						className="console-input mt-2 h-11 w-full rounded-xl px-4 outline-none placeholder:text-white/30"
					/>
				</label>
				<button className="console-button mt-6 rounded-xl px-4 py-3 text-sm font-semibold">
					{tr("Save changes")}
				</button>
				{message && <StatusMessage>{tr(message)}</StatusMessage>}
			</form>
		</div>
	);
}
