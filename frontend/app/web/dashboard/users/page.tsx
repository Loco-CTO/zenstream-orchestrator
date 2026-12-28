"use client";

import { FormEvent, useEffect, useMemo, useState } from "react";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import {
	IconBan,
	IconKey,
	IconPlus,
	IconRefresh,
	IconShield,
	IconTrash,
} from "@tabler/icons-react";
import { adminFetch, readSession, Session } from "../components/admin-client";
import { UserAvatar } from "../components/user-avatar";
import { ReauthenticationDialog } from "../components/reauthentication-dialog";
import {
	ConfirmDialog,
	DashboardModal,
	EmptyState,
	PageHeader,
	StatusMessage,
	SurfaceCard,
} from "../components/dashboard-surface";

type Role = "member" | "admin" | "root";
const roleLabels: Record<Role, string> = {
	member: "Member",
	admin: "Administrator",
	root: "Root administrator",
};

type User = {
	id: string;
	username: string;
	avatarVersion?: string | null;
	disabled: boolean;
	role: Role;
	libraryIds: string[];
	subtitlePermissions: {
		allowSubtitleUploads: boolean;
		allowSubtitleReplacement: boolean;
	};
};
type Library = { id: string; name: string; type: string };

async function fetchUserSettings(session: Session, signal?: AbortSignal) {
	const [userResponse, libraryResponse] = await Promise.all([
		adminFetch("/api/admin/users", session, { signal }),
		adminFetch("/api/admin/libraries", session, { signal }),
	]);
	const users: User[] | null = userResponse.ok
		? (await userResponse.json()).users || []
		: null;
	const libraries: Library[] | null = libraryResponse.ok
		? await libraryResponse.json()
		: null;
	return { users, libraries };
}

export default function UsersPage() {
	const tr = useAdminTranslation();
	const [session] = useState<Session | null>(readSession);
	const [users, setUsers] = useState<User[]>([]);
	const [libraries, setLibraries] = useState<Library[]>([]);
	const [query, setQuery] = useState("");
	const [message, setMessage] = useState("");
	const [accountDialog, setAccountDialog] = useState<
		"create" | "reset" | "role" | "permissions" | null
	>(null);
	const [targetUser, setTargetUser] = useState<User | null>(null);
	const [draftUsername, setDraftUsername] = useState("");
	const [draftPassword, setDraftPassword] = useState("");
	const [currentPassword, setCurrentPassword] = useState("");
	const [draftRole, setDraftRole] = useState<Role>("member");
	const [draftUpload, setDraftUpload] = useState(false);
	const [draftReplacement, setDraftReplacement] = useState(false);
	const [accountBusy, setAccountBusy] = useState(false);
	const [userToDelete, setUserToDelete] = useState<User | null>(null);
	const [protectedChange, setProtectedChange] = useState<{
		title: string;
		description: string;
		label: string;
		confirm: (password: string) => Promise<string | null>;
	} | null>(null);

	async function load() {
		if (!session) return;
		const result = await fetchUserSettings(session);
		if (result.users) setUsers(result.users);
		if (result.libraries) setLibraries(result.libraries);
	}

	useEffect(() => {
		if (!session) return;
		const controller = new AbortController();
		void fetchUserSettings(session, controller.signal)
			.then((result) => {
				if (controller.signal.aborted) return;
				if (result.users) setUsers(result.users);
				if (result.libraries) setLibraries(result.libraries);
			})
			.catch(() => {
				if (!controller.signal.aborted) setMessage("Could not load user settings.");
			});
		return () => controller.abort();
	}, [session]);

	useEffect(() => {
		if (!accountDialog) return;
		const closeOnEscape = (event: KeyboardEvent) => {
			if (event.key === "Escape" && !accountBusy) setAccountDialog(null);
		};
		window.addEventListener("keydown", closeOnEscape);
		return () => window.removeEventListener("keydown", closeOnEscape);
	}, [accountBusy, accountDialog]);

	const filtered = useMemo(
		() =>
			users.filter((user) =>
				user.username.toLowerCase().includes(query.toLowerCase()),
			),
		[users, query],
	);

	function openCreateUser() {
		setDraftUsername("");
		setDraftPassword("");
		setDraftUpload(false);
		setDraftReplacement(false);
		setTargetUser(null);
		setAccountDialog("create");
	}

	function openPasswordReset(user: User) {
		setDraftPassword("");
		setCurrentPassword("");
		setTargetUser(user);
		setAccountDialog("reset");
	}

	function openRole(user: User) {
		setCurrentPassword("");
		setDraftRole(user.role);
		setTargetUser(user);
		setAccountDialog("role");
	}

	function openPermissions(user: User) {
		setCurrentPassword("");
		setDraftUpload(user.subtitlePermissions?.allowSubtitleUploads === true);
		setDraftReplacement(
			user.subtitlePermissions?.allowSubtitleReplacement === true,
		);
		setTargetUser(user);
		setAccountDialog("permissions");
	}

	async function submitAccount(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		if (!session || !accountDialog) return;
		setAccountBusy(true);
		const response =
			accountDialog === "create"
				? await adminFetch("/api/admin/users", session, {
						method: "POST",
						headers: { "Content-Type": "application/json" },
						body: JSON.stringify({
							username: draftUsername.trim(),
							password: draftPassword,
							subtitlePermissions: {
								allowSubtitleUploads: draftUpload,
								allowSubtitleReplacement: draftReplacement,
							},
						}),
					})
				: accountDialog === "permissions"
					? await adminFetch(
							`/api/admin/users/${encodeURIComponent(targetUser?.id || "")}/subtitle-permissions`,
							session,
							{
								method: "PUT",
								headers: { "Content-Type": "application/json" },
								body: JSON.stringify({
									subtitlePermissions: {
										allowSubtitleUploads: draftUpload,
										allowSubtitleReplacement: draftReplacement,
									},
									currentPassword: currentPassword || undefined,
								}),
							},
						)
					: accountDialog === "role"
						? await adminFetch(
								`/api/admin/users/${encodeURIComponent(targetUser?.id || "")}/role`,
								session,
								{
									method: "PUT",
									headers: { "Content-Type": "application/json" },
									body: JSON.stringify({ role: draftRole, currentPassword }),
								},
							)
						: await adminFetch(
								`/api/admin/users/${encodeURIComponent(targetUser?.id || "")}/reset-password`,
								session,
								{
									method: "POST",
									headers: { "Content-Type": "application/json" },
									body: JSON.stringify({ password: draftPassword, currentPassword }),
								},
							);
		setMessage(
			response.ok
				? accountDialog === "create"
					? "User created with no library access."
					: accountDialog === "role"
						? "Role updated and existing sessions revoked."
						: accountDialog === "permissions"
							? tr("Subtitle permissions updated.")
							: "Password reset and existing sessions revoked."
				: (await response.json().catch(() => null))?.detail ||
						(accountDialog === "create"
							? "Could not create user."
							: accountDialog === "role"
								? "Could not update role."
								: accountDialog === "permissions"
									? tr("Could not update subtitle permissions.")
									: "Could not reset password."),
		);
		if (response.ok) {
			setAccountDialog(null);
			void load();
		}
		setCurrentPassword("");
		setAccountBusy(false);
	}

	async function setAccess(user: User, libraryId: string, allowed: boolean) {
		if (!session) return;
		const libraryIds = allowed
			? [...new Set([...user.libraryIds, libraryId])]
			: user.libraryIds.filter((value) => value !== libraryId);
		const confirm = async (password?: string) => {
			const response = await adminFetch(
				`/api/admin/users/${encodeURIComponent(user.id)}/libraries`,
				session,
				{
					method: "PUT",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ libraryIds, currentPassword: password }),
				},
			);
			if (!response.ok)
				return (
					(await response.json().catch(() => null))?.detail ||
					"Could not update library access."
				);
			setUsers((current) =>
				current.map((value) =>
					value.id === user.id ? { ...value, libraryIds } : value,
				),
			);
			return null;
		};
		if (user.role !== "member")
			setProtectedChange({
				title: "Update library access?",
				description: `Confirm the new library access for ${user.username}.`,
				label: "Update access",
				confirm,
			});
		else {
			const error = await confirm();
			if (error) setMessage(error);
		}
	}

	async function toggleDisabled(user: User, password?: string) {
		if (!session) return "Sign in as an administrator.";
		if (user.role !== "member" && password === undefined) {
			const label = user.disabled ? "Enable user" : "Disable user";
			setProtectedChange({
				title: label + "?",
				description: `Confirm this change for ${user.username}.`,
				label,
				confirm: (proof) => toggleDisabled(user, proof),
			});
			return null;
		}
		const response = await adminFetch(
			`/api/admin/users/${encodeURIComponent(user.id)}`,
			session,
			{
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({
					disabled: !user.disabled,
					currentPassword: password,
				}),
			},
		);
		if (!response.ok) {
			const error =
				(await response.json().catch(() => null))?.detail ||
				"Could not update user.";
			if (password === undefined) setMessage(error);
			return error;
		}
		setMessage(
			user.disabled ? "User enabled." : "User disabled and sessions revoked.",
		);
		void load();
		return null;
	}

	async function deleteUser(user: User, password?: string) {
		if (!session) return "Sign in as an administrator.";
		if (user.role !== "member" && password === undefined) {
			setProtectedChange({
				title: "Delete user?",
				description: `Deleting ${user.username} permanently removes their preferences and watch state.`,
				label: "Delete user",
				confirm: (proof) => deleteUser(user, proof),
			});
			return null;
		}
		const response = await adminFetch(
			`/api/admin/users/${encodeURIComponent(user.id)}`,
			session,
			{
				method: "DELETE",
				...(password === undefined
					? {}
					: {
							headers: { "Content-Type": "application/json" },
							body: JSON.stringify({ currentPassword: password }),
						}),
			},
		);
		setUserToDelete(null);
		if (!response.ok) {
			const error =
				(await response.json().catch(() => null))?.detail ||
				"Could not delete user.";
			if (password === undefined) setMessage(error);
			return error;
		}
		setMessage("User deleted.");
		void load();
		return null;
	}

	return (
		<div className="max-w-6xl">
			{protectedChange && (
				<ReauthenticationDialog
					title={protectedChange.title}
					description={protectedChange.description}
					confirmLabel={protectedChange.label}
					onConfirm={protectedChange.confirm}
					onClose={() => setProtectedChange(null)}
				/>
			)}
			<ConfirmDialog
				open={Boolean(userToDelete)}
				title={tr("Delete user?")}
				description={`Delete ${userToDelete?.username || "this user"}. This permanently removes their preferences and watch state.`}
				confirmLabel={tr("Delete user")}
				destructive
				onClose={() => setUserToDelete(null)}
				onConfirm={() => userToDelete && void deleteUser(userToDelete)}
			/>
			<DashboardModal
				open={Boolean(accountDialog)}
				onClose={() => setAccountDialog(null)}
				title={
					accountDialog === "create"
						? tr("Create user")
						: accountDialog === "role"
							? `Change role for ${targetUser?.username || "user"}`
							: accountDialog === "permissions"
								? `${tr("Edit user")}: ${targetUser?.username || "user"}`
								: `Reset ${targetUser?.username || "user"} password`
				}
				closeDisabled={accountBusy}
			>
				<form onSubmit={submitAccount}>
					<p className="mt-3 text-sm leading-6 console-muted">
						{accountDialog === "create"
							? "New accounts start with no library access."
							: accountDialog === "permissions"
								? tr("Choose which subtitle actions this user may perform.")
								: "This change will revoke the account’s existing sessions."}
					</p>
					{accountDialog === "create" && (
						<label className="mt-6 block text-sm">
							<span className="console-muted">{tr("Username")}</span>
							<input
								autoFocus
								required
								value={draftUsername}
								onChange={(event) => setDraftUsername(event.target.value)}
								className="console-input mt-2 h-11 w-full rounded-xl px-3 outline-none"
							/>
						</label>
					)}
					{accountDialog === "role" ? (
						<label className="mt-5 block text-sm">
							{tr("Role")}
							<select
								className="console-input mt-2 h-11 w-full rounded-xl px-3"
								value={draftRole}
								onChange={(event) => setDraftRole(event.target.value as Role)}
							>
								{(Object.keys(roleLabels) as Role[]).map((role) => (
									<option key={role} value={role}>
										{roleLabels[role]}
									</option>
								))}
							</select>
						</label>
					) : accountDialog !== "permissions" ? (
						<label className="mt-5 block text-sm">
							<span className="console-muted">
								{accountDialog === "create" ? "Temporary password" : tr("New password")}
							</span>
							<input
								required
								minLength={8}
								type="password"
								value={draftPassword}
								onChange={(event) => setDraftPassword(event.target.value)}
								className="console-input mt-2 h-11 w-full rounded-xl px-3 outline-none"
							/>
						</label>
					) : null}
					{(accountDialog === "create" || accountDialog === "permissions") && (
						<fieldset className="mt-5 space-y-3 text-sm">
							<legend className="font-medium">{tr("Permissions")}</legend>
							<label className="flex items-center gap-3">
								<input
									type="checkbox"
									checked={draftUpload}
									className="accent-[#5ee3d8]"
									onChange={(event) => {
										setDraftUpload(event.target.checked);
										if (!event.target.checked) setDraftReplacement(false);
									}}
								/>
								{tr("Allow subtitle uploads")}
							</label>
							<label className="flex items-center gap-3">
								<input
									type="checkbox"
									checked={draftReplacement}
									disabled={!draftUpload}
									className="accent-[#5ee3d8]"
									onChange={(event) => setDraftReplacement(event.target.checked)}
								/>
								{tr("Allow subtitle replacement")}
							</label>
							<p className="console-muted">
								{tr("Replacement requires subtitle upload permission.")}
							</p>
						</fieldset>
					)}
					{accountDialog !== "create" &&
						(accountDialog !== "permissions" || targetUser?.role !== "member") && (
							<label className="mt-5 block text-sm">
								{tr("Your current password")}
								<input
									required
									type="password"
									autoComplete="current-password"
									value={currentPassword}
									onChange={(event) => setCurrentPassword(event.target.value)}
									className="console-input mt-2 h-11 w-full rounded-xl px-3"
								/>
							</label>
						)}
					<div className="mt-7 flex flex-col-reverse gap-3 sm:flex-row sm:justify-end">
						<button
							type="button"
							disabled={accountBusy}
							onClick={() => setAccountDialog(null)}
							className="material-icon-button h-11 px-4 text-sm font-semibold"
						>
							{tr("Cancel")}
						</button>
						<button
							disabled={accountBusy}
							className="console-button h-11 rounded-xl px-4 text-sm font-semibold disabled:opacity-60"
						>
							{accountBusy
								? tr("Saving…")
								: accountDialog === "create"
									? tr("Create user")
									: accountDialog === "role"
										? "Save role"
										: accountDialog === "permissions"
											? tr("Save permissions")
											: tr("Reset password")}
						</button>
					</div>
				</form>
			</DashboardModal>
			<PageHeader
				title={tr("Users")}
				description={tr(
					"Create accounts, manage access to libraries, and control user sessions.",
				)}
				actions={
					<>
						<button
							onClick={() => void load()}
							className="material-icon-button"
							aria-label={tr("Refresh users")}
						>
							<IconRefresh size={17} />
						</button>
						<div className="flex min-w-0 flex-1 gap-3 sm:flex-none">
							<input
								value={query}
								onChange={(event) => setQuery(event.target.value)}
								placeholder={tr("Search users")}
								className="console-input h-11 min-w-0 flex-1 rounded-xl px-4 text-sm outline-none placeholder:text-white/30"
							/>
							<button
								onClick={openCreateUser}
								className="console-button flex shrink-0 items-center gap-2 whitespace-nowrap rounded-xl px-4 text-sm font-semibold"
							>
								<IconPlus size={16} />
								{tr("Create user")}
							</button>
						</div>
					</>
				}
			/>
			{message && <StatusMessage>{tr(message)}</StatusMessage>}
			<div className="mt-7 space-y-4">
				{filtered.map((user) => (
					<SurfaceCard key={user.id} className="p-5">
						<div className="flex flex-wrap items-center justify-between gap-4">
							<div className="flex min-w-0 items-center gap-3">
								<UserAvatar
									displayName={user.username}
									userId={user.id}
									avatarVersion={user.avatarVersion}
								/>
								<div className="min-w-0">
									<p className="truncate font-semibold">{user.username}</p>
									<p className="mt-1 text-xs console-muted">
										{user.disabled ? tr("Disabled") : "Active"} · {roleLabels[user.role]}
									</p>
								</div>
							</div>
							<div className="flex flex-wrap items-center gap-2">
								{(user.role === "member" || session?.isRoot) && (
									<button
										onClick={() => openPermissions(user)}
										className="inline-flex min-h-8 shrink-0 items-center whitespace-nowrap rounded-lg px-3 text-sm hover:bg-white/10 focus-visible:outline-2"
										aria-label={`${tr("Edit user")}: ${user.username}`}
									>
										{tr("Edit user")}
									</button>
								)}
								<span className="mr-2 text-xs console-muted">
									{user.libraryIds.length} libraries
								</span>
								{session?.isRoot && (
									<button
										onClick={() => openRole(user)}
										className="material-icon-button"
										aria-label={`Change ${user.username} role`}
										title={tr("Change role")}
									>
										<IconShield size={16} />
									</button>
								)}
								{(user.role === "member" || session?.isRoot) && (
									<>
										<button
											onClick={() => openPasswordReset(user)}
											className="material-icon-button"
											aria-label={`Reset ${user.username} password`}
											title={tr("Reset password")}
										>
											<IconKey size={16} />
										</button>
										<button
											onClick={() => void toggleDisabled(user)}
											className="material-icon-button"
											aria-label={`${user.disabled ? "Enable" : "Disable"} ${user.username}`}
											title={user.disabled ? "Enable user" : "Disable user"}
										>
											<IconBan size={16} />
										</button>
										<button
											onClick={() =>
												user.role === "member"
													? setUserToDelete(user)
													: void deleteUser(user)
											}
											className="material-icon-button text-[#5ee3d8]"
											aria-label={`Delete ${user.username}`}
											title={tr("Delete user")}
										>
											<IconTrash size={16} />
										</button>
									</>
								)}
							</div>
						</div>
						<div className="mt-5 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
							{libraries.map((library) => {
								const checked = user.libraryIds.includes(library.id);
								return (
									<label
										key={library.id}
										className="flex cursor-pointer items-center gap-3 rounded-xl border console-divider px-3 py-3 text-sm"
									>
										<input
											type="checkbox"
											checked={checked}
											disabled={user.role !== "member" && !session?.isRoot}
											onChange={(event) =>
												void setAccess(user, library.id, event.target.checked)
											}
											className="accent-[#5ee3d8]"
										/>
										<span className="min-w-0">
											<span className="block truncate font-medium">{library.name}</span>
											<span className="text-[11px] console-muted">{library.type}</span>
										</span>
									</label>
								);
							})}
						</div>
					</SurfaceCard>
				))}
				{filtered.length === 0 && (
					<SurfaceCard>
						<EmptyState>{tr("No users found.")}</EmptyState>
					</SurfaceCard>
				)}
			</div>
		</div>
	);
}
