"use client";
import { useAdminTranslation } from "../../../admin/use-admin-translation";

import Link from "next/link";
import { FormEvent, useEffect, useState } from "react";
import {
	IconChevronDown,
	IconChevronUp,
	IconEye,
	IconFolder,
	IconPencil,
	IconPlus,
	IconRefresh,
	IconTrash,
} from "@tabler/icons-react";
import { adminFetch, readSession, Session } from "../components/admin-client";
import { DashboardModal } from "../components/dashboard-surface";

type Library = {
	id: string;
	name: string;
	type: string;
	sortOrder: number;
	directory?: string | null;
	watchEnabled: boolean;
	scanIntervalMinutes: number;
	scanState: string;
	scanError?: string | null;
	sourceLibraryIds?: string[];
};
const labels: Record<string, string> = {
	tv_series: "TV Series",
	movies: "Movies",
	music: "Music",
	collection: "Collection",
};
const inputStyle: React.CSSProperties = {
	width: "100%",
	background: "#1a1a1a",
	border: "1px solid var(--border-strong)",
	borderRadius: 8,
	padding: "10px 14px",
	color: "var(--text)",
	fontSize: 14,
	fontFamily: "var(--font-sans)",
};

export default function LibrariesPage() {
	const tr = useAdminTranslation();
	const [session, setSession] = useState<Session | null>(null);
	const [libraries, setLibraries] = useState<Library[]>([]);
	const [name, setName] = useState("");
	const [type, setType] = useState("tv_series");
	const [directory, setDirectory] = useState("");
	const [sources, setSources] = useState<string[]>([]);
	const [watch, setWatch] = useState(true);
	const [interval, setIntervalValue] = useState(1440);
	const [message, setMessage] = useState("");
	const [addModal, setAddModal] = useState(false);
	const [renameModal, setRenameModal] = useState<Library | null>(null);
	const [renameName, setRenameName] = useState("");
	const [deleteModal, setDeleteModal] = useState<Library | null>(null);

	async function load(current = session) {
		if (!current) return;
		const response = await adminFetch("/api/admin/libraries", current);
		if (response.ok) setLibraries(await response.json());
	}
	useEffect(() => {
		const current = readSession();
		setSession(current);
		if (current) void load(current);
	}, []);
	async function create(event: FormEvent) {
		event.preventDefault();
		if (!session) return;
		const response = await adminFetch("/api/admin/libraries", session, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify({
				name,
				type,
				directory: type === "collection" ? null : directory,
				sourceLibraryIds: type === "collection" ? sources : [],
				watchEnabled: watch,
				scanIntervalMinutes: interval,
			}),
		});
		setMessage(
			response.ok
				? "Library created and scan queued."
				: (await response.json().catch(() => null))?.detail ||
						"Could not create library.",
		);
		if (response.ok) {
			setName("");
			setDirectory("");
			setSources([]);
			setAddModal(false);
			void load();
		}
	}
	async function moveLibrary(library: Library, direction: "up" | "down") {
		if (!session) return;
		const response = await adminFetch(
			`/api/admin/libraries/${library.id}/move`,
			session,
			{
				method: "POST",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ direction }),
			},
		);
		setMessage(
			response.ok
				? `${library.name} moved ${direction}.`
				: (await response.json().catch(() => null))?.detail ||
						"Could not move library.",
		);
		if (response.ok) void load();
	}
	async function rescan(library: Library) {
		if (!session) return;
		const response = await adminFetch(
			`/api/admin/libraries/${library.id}/scan`,
			session,
			{ method: "POST" },
		);
		setMessage(
			response.ok ? `Scan queued for ${library.name}.` : "Could not queue scan.",
		);
		void load();
	}
	async function remove(library: Library) {
		if (!session) return;
		const response = await adminFetch(
			`/api/admin/libraries/${library.id}`,
			session,
			{ method: "DELETE" },
		);
		setMessage(
			response.ok
				? "Library removed; files were left untouched."
				: "Could not remove library.",
		);
		setDeleteModal(null);
		void load();
	}
	async function rename(event: FormEvent) {
		event.preventDefault();
		if (!session || !renameModal) return;
		const nextName = renameName.trim();
		if (!nextName) {
			setMessage("A library name is required.");
			return;
		}
		const response = await adminFetch(
			`/api/admin/libraries/${renameModal.id}`,
			session,
			{
				method: "PATCH",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({ name: nextName }),
			},
		);
		setMessage(
			response.ok
				? `Library renamed to ${nextName}.`
				: (await response.json().catch(() => null))?.detail ||
						"Could not rename library.",
		);
		if (response.ok) {
			setRenameModal(null);
			void load();
		}
	}

	return (
		<div className="dashboard-page dashboard-design">
			<div
				style={{
					display: "flex",
					alignItems: "flex-start",
					justifyContent: "space-between",
					marginBottom: 36,
					gap: 16,
				}}
			>
				<div>
					<h1
						style={{
							margin: 0,
							fontSize: 22,
							fontWeight: 600,
							color: "#fff",
							letterSpacing: "-.02em",
						}}
					>
						{tr("Media sources")}
					</h1>
					<p
						style={{
							margin: "5px 0 0",
							fontSize: 13,
							color: "#666",
							lineHeight: 1.5,
						}}
					>
						{tr(
							"Connect media roots, monitor scans, and assemble collection libraries.",
						)}
					</p>
				</div>
				<div style={{ display: "flex", gap: 8 }}>
					<button
						type="button"
						onClick={() => void load()}
						aria-label={tr("Refresh libraries")}
						style={{
							width: 32,
							height: 32,
							border: 0,
							borderRadius: 8,
							background: "none",
							color: "#777",
							cursor: "pointer",
						}}
					>
						<IconRefresh size={15} />
					</button>
					<button
						type="button"
						onClick={() => setAddModal(true)}
						style={{
							display: "inline-flex",
							alignItems: "center",
							gap: 7,
							border: 0,
							background: "var(--primary)",
							color: "#000",
							borderRadius: 7,
							padding: "9px 14px",
							fontSize: 12,
							fontWeight: 600,
							cursor: "pointer",
						}}
					>
						<IconPlus size={14} />
						{tr("Add library")}
					</button>
				</div>
			</div>
			{message && (
				<div
					role="status"
					style={{ color: "var(--primary)", fontSize: 12, marginBottom: 12 }}
				>
					{tr(message)}
				</div>
			)}
			<div style={{ background: "#080808", borderRadius: 12, padding: 0 }}>
				{libraries.map((library, index) => (
					<div key={library.id}>
						<div
							style={{
								display: "flex",
								alignItems: "center",
								justifyContent: "space-between",
								padding: "16px 22px",
								gap: 14,
							}}
						>
							<div
								style={{ display: "flex", alignItems: "center", gap: 14, minWidth: 0 }}
							>
								<div
									style={{
										width: 36,
										height: 36,
										background: "var(--primary-dim)",
										border: "1px solid rgba(94,227,216,.12)",
										borderRadius: 9,
										display: "flex",
										alignItems: "center",
										justifyContent: "center",
										color: "var(--primary)",
										flexShrink: 0,
									}}
								>
									<IconFolder size={15} />
								</div>
								<div style={{ minWidth: 0 }}>
									<div style={{ fontSize: 14, fontWeight: 600, color: "#ddd" }}>
										{library.name}
									</div>
									<div style={{ fontSize: 11, color: "#555", marginTop: 2 }}>
										{tr(labels[library.type])} ·{" "}
										<span style={{ fontFamily: "var(--font-mono)", color: "#444" }}>
											{library.directory || "derived collection"}
										</span>
									</div>
									<div
										style={{
											fontSize: 11,
											color: library.scanState === "error" ? "var(--danger)" : "#555",
											marginTop: 3,
										}}
									>
										{library.scanState === "error"
											? library.scanError
											: library.scanState === "ready"
												? "Ready"
												: library.scanState === "scanning"
													? "Scanning…"
													: "Waiting for first scan"}{" "}
										· {library.watchEnabled ? "watching" : "watch disabled"}
									</div>
								</div>
							</div>
							<div style={{ display: "flex", gap: 2, flexShrink: 0 }}>
								<button
									type="button"
									onClick={() => void moveLibrary(library, "up")}
									disabled={index === 0}
									aria-label={`Move ${library.name} up`}
									title={tr("Move up")}
									style={{
										width: 32,
										height: 32,
										border: 0,
										background: "none",
										color: index === 0 ? "#222" : "#777",
										cursor: index === 0 ? "default" : "pointer",
										borderRadius: 8,
									}}
								>
									<IconChevronUp size={15} />
								</button>
								<button
									type="button"
									onClick={() => void moveLibrary(library, "down")}
									disabled={index === libraries.length - 1}
									aria-label={`Move ${library.name} down`}
									title={tr("Move down")}
									style={{
										width: 32,
										height: 32,
										border: 0,
										background: "none",
										color: index === libraries.length - 1 ? "#222" : "#777",
										cursor: index === libraries.length - 1 ? "default" : "pointer",
										borderRadius: 8,
									}}
								>
									<IconChevronDown size={15} />
								</button>
								<Link
									href={`/admin/libraries/view/?libraryId=${encodeURIComponent(library.id)}`}
									aria-label={`Browse ${library.name}`}
									style={{
										width: 32,
										height: 32,
										display: "inline-flex",
										alignItems: "center",
										justifyContent: "center",
										color: "#777",
										borderRadius: 8,
									}}
								>
									<IconEye size={15} />
								</Link>
								<button
									type="button"
									onClick={() => {
										setRenameName(library.name);
										setRenameModal(library);
									}}
									aria-label={`Rename ${library.name}`}
									title={tr("Rename library")}
									style={{
										width: 32,
										height: 32,
										border: 0,
										background: "none",
										color: "#777",
										cursor: "pointer",
										borderRadius: 8,
									}}
								>
									<IconPencil size={15} />
								</button>
								<button
									type="button"
									onClick={() => void rescan(library)}
									aria-label={`Rescan ${library.name}`}
									style={{
										width: 32,
										height: 32,
										border: 0,
										background: "none",
										color: "#777",
										cursor: "pointer",
										borderRadius: 8,
									}}
								>
									<IconRefresh size={15} />
								</button>
								<button
									type="button"
									onClick={() => setDeleteModal(library)}
									aria-label={`Delete ${library.name}`}
									style={{
										width: 32,
										height: 32,
										border: 0,
										background: "none",
										color: "#777",
										cursor: "pointer",
										borderRadius: 8,
									}}
								>
									<IconTrash size={15} />
								</button>
							</div>
						</div>
						{index < libraries.length - 1 && (
							<div style={{ height: 1, background: "#111" }} />
						)}
					</div>
				))}
				{!libraries.length && (
					<div style={{ padding: "24px 22px", color: "#555", fontSize: 13 }}>
						{tr("No libraries yet. Add your first media root.")}
					</div>
				)}
			</div>
			<DashboardModal
				open={addModal}
				onClose={() => setAddModal(false)}
				title={tr("Add library")}
			>
				<form
					onSubmit={create}
					style={{ display: "flex", flexDirection: "column", gap: 14 }}
				>
					<label
						style={{
							fontSize: 10,
							fontWeight: 600,
							color: "var(--primary)",
							letterSpacing: ".1em",
							textTransform: "uppercase",
						}}
					>
						{tr("Name")}
						<input
							required
							value={name}
							onChange={(event) => setName(event.target.value)}
							placeholder={tr("Library name")}
							style={{ ...inputStyle, marginTop: 8 }}
						/>
					</label>
					<label
						style={{
							fontSize: 10,
							fontWeight: 600,
							color: "var(--primary)",
							letterSpacing: ".1em",
							textTransform: "uppercase",
						}}
					>
						{tr("Type")}
						<select
							value={type}
							onChange={(event) => setType(event.target.value)}
							style={{ ...inputStyle, marginTop: 8 }}
						>
							<option value="tv_series">{tr("TV Series")}</option>
							<option value="movies">{tr("Movies")}</option>
							<option value="music">{tr("Music")}</option>
							<option value="collection">{tr("Collection")}</option>
						</select>
					</label>
					{type !== "collection" ? (
						<label
							style={{
								fontSize: 10,
								fontWeight: 600,
								color: "var(--primary)",
								letterSpacing: ".1em",
								textTransform: "uppercase",
							}}
						>
							{tr("Path")}
							<input
								required
								value={directory}
								onChange={(event) => setDirectory(event.target.value)}
								placeholder="/media/path"
								style={{ ...inputStyle, marginTop: 8 }}
							/>
						</label>
					) : (
						<div
							style={{
								display: "flex",
								flexDirection: "column",
								gap: 8,
								color: "#777",
								fontSize: 12,
							}}
						>
							{libraries
								.filter(
									(library) => library.type === "movies" || library.type === "tv_series",
								)
								.map((library) => (
									<label
										key={library.id}
										style={{ display: "flex", alignItems: "center", gap: 8 }}
									>
										<input
											type="checkbox"
											checked={sources.includes(library.id)}
											onChange={(event) =>
												setSources((current) =>
													event.target.checked
														? [...current, library.id]
														: current.filter((id) => id !== library.id),
												)
											}
										/>
										{library.name}
									</label>
								))}
						</div>
					)}
					<label
						style={{
							display: "flex",
							alignItems: "center",
							justifyContent: "space-between",
							color: "#777",
							fontSize: 12,
						}}
					>
						{tr("Watch file changes")}
						<input
							type="checkbox"
							checked={watch}
							onChange={(event) => setWatch(event.target.checked)}
						/>
					</label>
					<label style={{ color: "#777", fontSize: 12 }}>
						{tr("Repair interval (minutes)")}
						<input
							type="number"
							min={15}
							max={43200}
							value={interval}
							onChange={(event) => setIntervalValue(Number(event.target.value))}
							style={{ ...inputStyle, marginTop: 8 }}
						/>
					</label>
					<div
						style={{
							display: "flex",
							justifyContent: "flex-end",
							gap: 8,
							paddingTop: 4,
						}}
					>
						<button
							type="button"
							onClick={() => setAddModal(false)}
							style={{
								border: "1px solid var(--border-strong)",
								background: "transparent",
								color: "#aaa",
								borderRadius: 7,
								padding: "9px 14px",
								fontSize: 12,
								cursor: "pointer",
							}}
						>
							{tr("Cancel")}
						</button>
						<button
							type="submit"
							style={{
								display: "inline-flex",
								alignItems: "center",
								gap: 7,
								border: 0,
								background: "var(--primary)",
								color: "#000",
								borderRadius: 7,
								padding: "9px 14px",
								fontSize: 12,
								fontWeight: 600,
								cursor: "pointer",
							}}
						>
							<IconPlus size={14} />
							{tr("Create and scan")}
						</button>
					</div>
				</form>
			</DashboardModal>
			<DashboardModal
				open={Boolean(renameModal)}
				onClose={() => setRenameModal(null)}
				title={tr("Rename library")}
			>
				<form
					onSubmit={rename}
					style={{ display: "flex", flexDirection: "column", gap: 14 }}
				>
					<label
						style={{
							fontSize: 10,
							fontWeight: 600,
							color: "var(--primary)",
							letterSpacing: ".1em",
							textTransform: "uppercase",
						}}
					>
						{tr("Name")}
						<input
							autoFocus
							required
							value={renameName}
							onChange={(event) => setRenameName(event.target.value)}
							placeholder={tr("Library name")}
							style={{ ...inputStyle, marginTop: 8 }}
						/>
					</label>
					<div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
						<button
							type="button"
							onClick={() => setRenameModal(null)}
							style={{
								border: "1px solid var(--border-strong)",
								background: "transparent",
								color: "#aaa",
								borderRadius: 7,
								padding: "9px 14px",
								fontSize: 12,
								cursor: "pointer",
							}}
						>
							{tr("Cancel")}
						</button>
						<button
							type="submit"
							style={{
								border: 0,
								background: "var(--primary)",
								color: "#000",
								borderRadius: 7,
								padding: "9px 14px",
								fontSize: 12,
								fontWeight: 600,
								cursor: "pointer",
							}}
						>
							{tr("Save name")}
						</button>
					</div>
				</form>
			</DashboardModal>
			<DashboardModal
				open={Boolean(deleteModal)}
				onClose={() => setDeleteModal(null)}
				title={tr("Delete library")}
			>
				<p
					style={{
						color: "#777",
						fontSize: 13,
						lineHeight: 1.6,
						margin: "0 0 24px",
					}}
				>
					{tr("Remove")}{" "}
					<strong style={{ color: "#ccc" }}>{deleteModal?.name}</strong> and all its
					indexed metadata?
				</p>
				<div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
					<button
						type="button"
						onClick={() => setDeleteModal(null)}
						style={{
							border: "1px solid var(--border-strong)",
							background: "transparent",
							color: "#aaa",
							borderRadius: 7,
							padding: "9px 14px",
							fontSize: 12,
							cursor: "pointer",
						}}
					>
						{tr("Cancel")}
					</button>
					<button
						type="button"
						onClick={() => deleteModal && void remove(deleteModal)}
						style={{
							border: 0,
							background: "var(--danger)",
							color: "#000",
							borderRadius: 7,
							padding: "9px 14px",
							fontSize: 12,
							fontWeight: 600,
							cursor: "pointer",
						}}
					>
						<IconTrash size={14} /> {tr("Delete")}
					</button>
				</div>
			</DashboardModal>
		</div>
	);
}
