"use client";

import { useEffect, useRef, useState } from "react";
import { adminFetch, type Session } from "./admin-client";

export function IntegrationConnectionTest({
	session,
	provider,
	values,
}: {
	session: Session | null;
	provider: "bazarr" | "sonarr" | "radarr";
	values: Record<string, unknown>;
}) {
	const [testing, setTesting] = useState(false);
	const [result, setResult] = useState<{ ok: boolean; message: string } | null>(
		null,
	);
	const revision = useRef(0);
	const signature = JSON.stringify(values);

	useEffect(() => {
		revision.current += 1;
		setResult(null);
	}, [signature]);

	async function test() {
		if (!session) return;
		const current = revision.current;
		setTesting(true);
		setResult(null);
		try {
			const response = await adminFetch(
				`/api/admin/integrations/${provider}/test`,
				session,
				{
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: signature,
				},
			);
			const data = await response.json().catch(() => null);
			if (current === revision.current) {
				setResult({
					ok: response.ok && data?.ok === true,
					message:
						data?.message ||
						(typeof data?.detail === "string"
							? data.detail
							: "Could not test the connection."),
				});
			}
		} catch {
			if (current === revision.current)
				setResult({
					ok: false,
					message: "Could not reach ZenStream to test the connection.",
				});
		} finally {
			setTesting(false);
		}
	}

	return (
		<div className="space-y-2">
			<button
				type="button"
				onClick={() => void test()}
				disabled={!session || testing}
				className="rounded-xl border border-white/15 px-4 py-2 text-sm font-semibold hover:bg-white/10 disabled:opacity-50"
			>
				{testing ? "Testing connection…" : "Test connection"}
			</button>
			{result && (
				<p
					role="status"
					className={
						result.ok ? "text-sm text-emerald-300" : "text-sm text-amber-200"
					}
				>
					{result.message}
				</p>
			)}
		</div>
	);
}
