import Link from "next/link";
import { PageHeader } from "../../web/dashboard/components/dashboard-surface";
import { ProviderCards } from "./provider-cards";
export default function Providers() {
	return (
		<div className="max-w-5xl space-y-6">
			<PageHeader
				title="Metadata providers"
				description="Choose which services may receive library searches and identifiers. Disabling a service or clearing a key keeps existing metadata and artwork."
			/>
			<div className="grid gap-5 lg:grid-cols-2">
				<ProviderCards />
			</div>
			<Link className="block text-teal-300" href="/web/dashboard/metadata/">
				Manage languages and refresh rules
			</Link>
		</div>
	);
}
