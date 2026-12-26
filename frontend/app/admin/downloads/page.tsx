"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAdminTranslation } from "../use-admin-translation";

const DESTINATION = "/admin/jobs/#media-preparations";

export default function LegacyDownloadsPage() {
	const router = useRouter();
	const tr = useAdminTranslation();
	useEffect(() => {
		router.replace(DESTINATION);
	}, [router]);
	return <Link href={DESTINATION}>{tr("View media preparations")}</Link>;
}
