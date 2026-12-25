"use client";
import { useAdminTranslation } from "../use-admin-translation";
import Link from "next/link";
import { PageHeader } from "../../web/dashboard/components/dashboard-surface";
import { ProviderCards } from "./provider-cards";
export default function Providers() {
	const tr = useAdminTranslation();
	return (
		<div className="max-w-5xl space-y-6">
			<PageHeader
				title={tr("Metadata providers")}
				description={tr(
					"Choose which services may receive library searches and identifiers. Disabling a service or clearing a key keeps existing metadata and artwork.",
				)}
				actions={
					<Link
						className="text-sm text-[var(--primary)] underline"
						href="/admin/metadata/"
					>
						{tr("Manage languages and refresh rules")}
					</Link>
				}
			/>
			<ProviderCards />
		</div>
	);
}
