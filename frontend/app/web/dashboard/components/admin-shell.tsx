"use client";

import Image from "next/image";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import {
	IconAdjustments,
	IconArrowLeft,
	IconChartDonut,
	IconClock,
	IconKey,
	IconLibrary,
	IconLogout,
	IconMenu2,
	IconPlayerPlay,
	IconUsers,
	IconX,
} from "@tabler/icons-react";
import { useAdminTranslation } from "../../../admin/use-admin-translation";
import {
	RootAdminContext,
	saveSession,
	adminFetch,
	clearSession,
	Session,
} from "./admin-client";
import { AUTH_REFRESH_RESULT_HEADER } from "./browser-session-refresh";
import styles from "./admin-shell.module.css";

type Destination = { label: string; href: string; rootOnly?: boolean };

const groups = [
	{
		label: "Overview",
		icon: IconChartDonut,
		destinations: [{ label: "Overview", href: "/admin" }],
	},
	{
		label: "Libraries",
		icon: IconLibrary,
		destinations: [
			{ label: "Libraries", href: "/admin/libraries" },
			{ label: "Metadata and matching", href: "/admin/metadata" },
		],
	},
	{
		label: "Users",
		icon: IconUsers,
		destinations: [
			{ label: "Users", href: "/admin/users" },
			{ label: "Administrators", href: "/admin/administrators" },
			{ label: "Invitations", href: "/admin/invites" },
			{ label: "Devices", href: "/admin/devices" },
		],
	},
	{
		label: "Playback",
		icon: IconPlayerPlay,
		destinations: [
			{ label: "Playback", href: "/admin/playback" },
			{ label: "Intro & Outro", href: "/admin/intro-outro" },
		],
	},
	{
		label: "Providers",
		icon: IconKey,
		destinations: [
			{ label: "Metadata providers", href: "/admin/providers" },
			{ label: "Bazarr", href: "/admin/bazarr" },
			{ label: "Lumi assistant", href: "/admin/lumi" },
			{ label: "Webhooks", href: "/admin/webhooks" },
		],
	},
	{
		label: "System",
		icon: IconClock,
		destinations: [
			{ label: "Background tasks", href: "/admin/jobs" },
			{ label: "Storage", href: "/admin/storage" },
		],
	},
	{
		label: "Settings",
		icon: IconAdjustments,
		destinations: [
			{ label: "Server settings", href: "/admin/settings", rootOnly: true },
			{ label: "Profile & security", href: "/admin/profile" },
			{ label: "Calendar", href: "/admin/calendar" },
		],
	},
] satisfies Array<{
	label: string;
	icon: typeof IconChartDonut;
	destinations: Destination[];
}>;

function routeMatches(pathname: string, href: string) {
	return (
		pathname === href || (href !== "/admin" && pathname.startsWith(href + "/"))
	);
}

export default function AdminShell({
	children,
}: {
	children: React.ReactNode;
}) {
	const pathname = usePathname()?.replace(/\/$/, "");
	if (pathname === "/admin/login" || pathname === "/admin/setup")
		return children;
	return (
		<AuthenticatedShell key={pathname?.startsWith("/web/") ? "legacy" : "admin"}>
			{children}
		</AuthenticatedShell>
	);
}

function AuthenticatedShell({ children }: { children: React.ReactNode }) {
	const router = useRouter();
	const pathname = usePathname() ?? "";
	const route = pathname
		.replace(/^\/web\/dashboard(?=\/|$)/, "/admin")
		.replace(/\/$/, "");
	const tr = useAdminTranslation();
	const wideContent =
		routeMatches(route, "/admin/libraries/view") ||
		routeMatches(route, "/admin/libraries/preview") ||
		routeMatches(route, "/admin/devices");
	const [root, setRoot] = useState(false);
	const [failed, setFailed] = useState(false);
	const [forbidden, setForbidden] = useState(false);
	const [session, setSession] = useState<Session | null>(null);
	const [collapsed, setCollapsed] = useState(false);
	const drawer = useRef<HTMLDialogElement>(null);
	const trigger = useRef<HTMLButtonElement>(null);

	useEffect(() => {
		const controller = new AbortController();
		const options = {
			credentials: "include",
			cache: "no-store",
			signal: controller.signal,
		} as const;
		async function restore() {
			const response = await adminFetch("/api/admin/profile", null, options);
			if (response.headers.has(AUTH_REFRESH_RESULT_HEADER)) throw new Error();
			if (response.status === 401) return;
			if (response.status === 403) {
				setForbidden(true);
				return;
			}
			if (!response.ok) throw new Error();
			const profile = await response.json();
			if (controller.signal.aborted) return;
			const identity = {
				username: profile.username,
				isRoot: profile.is_root === true,
				userId: profile.id,
				legacyImported: profile.legacy_imported === true,
			};
			saveSession(identity);
			setRoot(profile.is_root === true);
			setSession(identity);
		}
		restore().catch(() => {
			if (!controller.signal.aborted) setFailed(true);
		});
		return () => controller.abort();
	}, [router]);

	useEffect(() => {
		drawer.current?.close();
	}, [pathname]);

	useEffect(() => {
		const breakpoint = window.matchMedia("(min-width: 1080px)");
		function closeAtDesktop(event: MediaQueryListEvent) {
			if (event.matches) drawer.current?.close();
		}
		breakpoint.addEventListener("change", closeAtDesktop);
		return () => breakpoint.removeEventListener("change", closeAtDesktop);
	}, []);

	if (!session) {
		return (
			<main
				style={{
					minHeight: "100vh",
					background: "#000",
					color: "#666",
					display: "grid",
					placeItems: "center",
				}}
			>
				{forbidden ? (
					<div className="space-y-3 text-center text-sm text-white">
						<p>This account does not have administrator access.</p>
						<a className="block underline" href="/">
							Back to ZenStream
						</a>
						<Link className="block underline" href="/admin/login/?signin=1">
							Sign in with another account
						</Link>
					</div>
				) : failed ? (
					<button onClick={() => window.location.reload()}>
						Unable to load administrator profile. Retry
					</button>
				) : (
					"Loading console…"
				)}
			</main>
		);
	}

	async function logout() {
		if (!session) return;
		const response = await adminFetch("/api/admin/logout", session, {
			method: "POST",
		});
		if (!response.ok) return;
		clearSession();
		router.replace("/admin/login");
	}

	const navigation = groups.map((group) => ({
		...group,
		destinations: group.destinations.filter(
			(destination: Destination) => root || !destination.rootOnly,
		),
	}));
	const activeGroup = navigation.find(({ destinations }) =>
		destinations.some(({ href }) => routeMatches(route, href)),
	);
	const signOut = tr("Sign out");
	const backToZenStream = tr("Back to ZenStream");

	function returnLink(inDrawer = false) {
		return (
			<a
				href="/"
				className={styles.navigationLink}
				onClick={inDrawer ? closeDrawer : undefined}
				title={!inDrawer && collapsed ? backToZenStream : undefined}
			>
				<IconArrowLeft size={19} stroke={1.7} aria-hidden="true" />
				<span className={styles.linkLabel}>{backToZenStream}</span>
			</a>
		);
	}
	const navigationLabel = tr("Dashboard navigation");
	const closeDrawer = () => drawer.current?.close();

	function primaryLinks(inDrawer = false) {
		return (
			<nav aria-label={navigationLabel} className={styles.primaryNavigation}>
				{navigation.map(({ label, destinations, icon: Icon }) => {
					const href = destinations[0].href;
					const current =
						route === href
							? "page"
							: activeGroup?.label === label
								? "location"
								: undefined;
					return (
						<Link
							key={label}
							href={href}
							aria-current={current}
							className={styles.navigationLink}
							title={!inDrawer && collapsed ? tr(label) : undefined}
							onNavigate={inDrawer ? closeDrawer : undefined}
						>
							<Icon size={19} stroke={1.7} aria-hidden="true" />
							<span className={styles.linkLabel}>{tr(label)}</span>
						</Link>
					);
				})}
			</nav>
		);
	}

	return (
		<div className={`dashboard-design ${styles.shell}`}>
			<aside className={styles.sidebar} data-collapsed={collapsed}>
				<div className={styles.sidebarTop}>
					<Link href="/admin/" className={styles.brand}>
						<Image src="/icons/icon.png" alt="" width={28} height={28} unoptimized />
						<span className={styles.linkLabel}>ZenStream</span>
					</Link>
					<button
						type="button"
						className={styles.iconButton}
						onClick={() => setCollapsed(!collapsed)}
						aria-label={tr("Compact sidebar")}
						aria-pressed={collapsed}
						title={tr("Compact sidebar")}
					>
						<IconMenu2 size={19} stroke={1.7} aria-hidden="true" />
					</button>
				</div>
				{primaryLinks()}
				<div className={styles.sidebarActions}>
					{returnLink()}
					<button
						type="button"
						className={styles.navigationLink}
						onClick={logout}
						title={collapsed ? signOut : undefined}
					>
						<IconLogout size={19} stroke={1.7} aria-hidden="true" />
						<span className={styles.linkLabel}>{signOut}</span>
					</button>
				</div>
			</aside>

			<header className={styles.mobileBar}>
				<button
					ref={trigger}
					type="button"
					className={styles.iconButton}
					onClick={() => drawer.current?.showModal()}
					aria-label={tr("Open dashboard navigation")}
					aria-haspopup="dialog"
				>
					<IconMenu2 size={20} aria-hidden="true" />
				</button>
				<Link href="/admin/" className={styles.brand} aria-label="ZenStream">
					<Image src="/icons/icon.png" alt="" width={28} height={28} unoptimized />
				</Link>
				<button
					type="button"
					className={styles.iconButton}
					onClick={logout}
					aria-label={signOut}
				>
					<IconLogout size={19} aria-hidden="true" />
				</button>
			</header>

			<dialog
				ref={drawer}
				className={styles.drawer}
				aria-label={navigationLabel}
				onClose={() => trigger.current?.focus()}
				onClick={(event) => {
					if (event.target === event.currentTarget) closeDrawer();
				}}
			>
				<div className={styles.drawerContent}>
					<div className={styles.drawerTop}>
						<Link href="/admin/" className={styles.brand} onNavigate={closeDrawer}>
							<Image src="/icons/icon.png" alt="" width={28} height={28} unoptimized />
							<span>ZenStream</span>
						</Link>
						<button
							autoFocus
							type="button"
							className={styles.iconButton}
							onClick={closeDrawer}
							aria-label={tr("Close navigation")}
						>
							<IconX size={20} aria-hidden="true" />
						</button>
					</div>
					{primaryLinks(true)}
					{returnLink(true)}
				</div>
			</dialog>

			<main className={styles.content} data-wide={wideContent}>
				{activeGroup && activeGroup.destinations.length > 1 && (
					<nav
						aria-label={tr(activeGroup.label)}
						className={styles.secondaryNavigation}
					>
						{activeGroup.destinations.map(({ label, href }) => (
							<Link
								key={href}
								href={href}
								aria-current={
									route === href
										? "page"
										: routeMatches(route, href)
											? "location"
											: undefined
								}
							>
								{tr(label)}
							</Link>
						))}
					</nav>
				)}
				<RootAdminContext.Provider value={root}>
					{children}
				</RootAdminContext.Provider>
			</main>
		</div>
	);
}
