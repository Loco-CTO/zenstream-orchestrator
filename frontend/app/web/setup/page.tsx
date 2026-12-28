"use client";
import { useAdminTranslation } from "../../admin/use-admin-translation";
import { InterfaceLanguageSelector } from "../../admin/interface-language-selector";

import { useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { apiUrl } from "../api-url";
import { saveSession } from "../dashboard/components/admin-client";
import styles from "./setup.module.css";

type Stage = "loading" | "administrator" | "library" | "review" | "error";

async function request(path: string, method = "GET", data?: object) {
	const response = await fetch(apiUrl(path), {
		method,
		credentials: "include",
		cache: "no-store",
		headers: data ? { "Content-Type": "application/json" } : undefined,
		body: data ? JSON.stringify(data) : undefined,
	});
	const result = await response.json().catch(() => null);
	if (!response.ok) {
		if (response.status === 401) {
			window.location.replace("/admin/login/?signin=1");
		}
		throw new Error(
			typeof result?.detail === "string"
				? result.detail
				: "Unable to continue setup. Check your connection and try again.",
		);
	}
	return result;
}

export default function ServerSetup() {
	const tr = useAdminTranslation();
	const router = useRouter();
	const [stage, setStage] = useState<Stage>("loading");
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState("");
	const [library, setLibrary] = useState("");
	useEffect(() => {
		let active = true;
		async function resume() {
			const status = await request("/api/setup/status");
			if (!active) return;
			if (status.state === "ready") {
				router.replace("/admin/");
				return;
			}
			if (status.claimRequired) {
				setStage("administrator");
				return;
			}
			const progress = await request("/api/admin/setup");
			if (active) {
				setLibrary(progress.library ?? "");
				setStage(progress.library ? "review" : "library");
			}
		}
		resume().catch((reason: Error) => {
			if (active) {
				setError(reason.message);
				setStage("error");
			}
		});
		return () => {
			active = false;
		};
	}, [router]);

	async function submit(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		if (busy) return;
		const fields = new FormData(event.currentTarget);
		const text = (key: string) => String(fields.get(key) ?? "").trim();
		setBusy(true);
		setError("");
		try {
			if (stage === "administrator") {
				const password = String(fields.get("password"));
				if (password !== fields.get("confirmation"))
					throw new Error("The passwords do not match.");
				if (password !== password.trim())
					throw new Error("Remove spaces at the start or end of the password.");
				const result = await request("/api/setup/claim", "POST", {
					code: text("code"),
					username: text("username"),
					password,
				});
				saveSession({ username: result.username });
				setStage("library");
			} else if (stage === "library") {
				const progress = await request("/api/admin/setup");
				if (!progress.library) {
					await request("/api/admin/libraries", "POST", {
						name: text("name"),
						directory: text("directory"),
						type: text("type"),
					});
				}
				const saved = await request("/api/admin/setup", "PATCH", {
					step: "review",
				});
				setLibrary(saved.library);
				setStage("review");
			} else if (stage === "review") {
				await request("/api/admin/setup/complete", "POST");
				router.replace("/admin/");
			} else window.location.reload();
		} catch (reason) {
			setError(
				reason instanceof Error ? reason.message : "Setup could not be saved.",
			);
		} finally {
			setBusy(false);
		}
	}

	return (
		<main className={styles.main}>
			<div className="mb-4">
				<InterfaceLanguageSelector />
			</div>
			<form onSubmit={submit} className={styles.card} key={stage}>
				<header>ZenStream Server</header>
				{stage === "loading" && <p role="status">{tr("Checking setup…")}</p>}
				{stage === "error" && <h1>{tr("Resume setup")}</h1>}
				{stage === "administrator" && (
					<>
						<h1>{tr("Create your root administrator")}</h1>
						<p>
							{tr(
								"Find .zenstream-setup-code in the server metadata folder. The code lasts 15 minutes. Restart the server if it expires.",
							)}
						</p>
						<label>
							{tr("Setup code")}
							<input
								name="code"
								required
								autoComplete="one-time-code"
								type="password"
								maxLength={128}
							/>
						</label>
						<label>
							{tr("Administrator name")}
							<input
								name="username"
								autoComplete="username"
								defaultValue="root"
								required
								pattern={"[a-zA-Z0-9_.\\-]{1,64}"}
								title="Use letters, numbers, dots, underscores or hyphens."
								maxLength={64}
							/>
						</label>
						<label>
							{tr("Password")}
							<input
								name="password"
								required
								type="password"
								autoComplete="new-password"
								minLength={12}
								maxLength={128}
								pattern="[ -~]{12,128}"
								aria-describedby="password-help"
							/>
						</label>
						<small id="password-help">
							{tr(
								"Use 12–128 printable ASCII characters, without leading or trailing spaces.",
							)}
						</small>
						<label>
							{tr("Confirm password")}
							<input
								name="confirmation"
								required
								type="password"
								autoComplete="new-password"
							/>
						</label>
					</>
				)}
				{stage === "library" && (
					<>
						<h1>{tr("Connect your first library")}</h1>
						<p>
							{tr(
								"Choose a folder the server can read. For Docker, use the mounted path such as /media. Scanning runs in the background.",
							)}
						</p>
						<label>
							{tr("Library name")}
							<input required name="name" placeholder={tr("Movies")} maxLength={128} />
						</label>
						<label>
							{tr("Media type")}
							<select name="type">
								<option value="movies">{tr("Movies")}</option>
								<option value="tv_series">{tr("TV shows")}</option>
								<option value="music">{tr("Music")}</option>
							</select>
						</label>
						<label>
							{tr("Server folder")}
							<input required name="directory" placeholder="/media" />
						</label>
					</>
				)}
				{stage === "review" && (
					<>
						<h1>{tr("Your library is connected")}</h1>
						<p>
							{tr(
								"Optional settings open in a new tab. Return here to finish, or keep the defaults and configure them later.",
							)}
						</p>
						<a href="/admin/settings/" target="_blank" rel="noopener">
							{tr("Review server settings")}
						</a>
						<a href="/admin/providers/" target="_blank" rel="noopener">
							{tr("Configure metadata providers")}
						</a>
						<a href="/admin/libraries/" target="_blank" rel="noopener">
							{tr("Add another library")}
						</a>
						<p>
							<strong>{library}</strong>{" "}
							{tr(
								"is available for scanning. You can add viewer accounts, configure metadata providers and manage more libraries from the dashboard.",
							)}
						</p>
					</>
				)}
				{error && <div role="alert">{tr(error)}</div>}
				{stage !== "loading" && (
					<button type="submit" disabled={busy}>
						{busy
							? tr("Saving…")
							: stage === "administrator"
								? tr("Create administrator")
								: stage === "library"
									? tr("Add library")
									: stage === "review"
										? tr("Finish setup")
										: tr("Retry")}
					</button>
				)}
				{stage !== "loading" && stage !== "review" && stage !== "library" && (
					<a href="/admin/login/?signin=1">
						{tr("Sign in with an existing administrator")}
					</a>
				)}
			</form>
		</main>
	);
}
