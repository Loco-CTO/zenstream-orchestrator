import { createContext } from "react";
import { apiUrl } from "../../api-url";
import {
	AUTH_REFRESH_RESULT_HEADER,
	retryBrowserRequest,
} from "./browser-session-refresh";

export const RootAdminContext = createContext(false);

export type Session = {
	username: string;
	isRoot?: boolean;
	userId?: string;
	legacyImported?: boolean;
};

export function readSession(): Session | null {
	if (typeof window === "undefined") return null;
	const raw = localStorage.getItem("zenstream.admin");
	if (!raw) return null;
	try {
		const value = JSON.parse(raw) as Partial<Session>;
		if (typeof value.username !== "string") return null;
		return {
			username: value.username,
			isRoot: value.isRoot === true,
			legacyImported: value.legacyImported === true,
			userId: typeof value.userId === "string" ? value.userId : undefined,
		};
	} catch {
		return null;
	}
}

export function saveSession(session: Session) {
	localStorage.setItem("zenstream.admin", JSON.stringify(session));
}

export function clearSession() {
	localStorage.removeItem("zenstream.admin");
}

export async function adminFetch(
	path: string,
	_session: Session | null,
	init: RequestInit = {},
) {
	const request = () =>
		fetch(apiUrl(path), {
			...init,
			credentials: "include",
		});
	const initial = await request();
	if (
		initial.status !== 401 ||
		typeof window === "undefined" ||
		init.signal?.aborted
	)
		return initial;
	const response = await retryBrowserRequest(request, initial, init.signal);
	if (
		!init.signal?.aborted &&
		response.status === 401 &&
		!response.headers.has(AUTH_REFRESH_RESULT_HEADER)
	) {
		clearSession();
		if (!window.location.pathname.replace(/\/$/, "").endsWith("/login"))
			window.location.replace("/admin/login/");
	}
	return response;
}
