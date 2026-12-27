import "../globals.css";
import type { Metadata } from "next";

export const metadata: Metadata = {
	title: "ZenStream — Admin",
	icons: { icon: { url: "/icons/icon.png", type: "image/png" } },
};

export default function WebLayout({ children }: { children: React.ReactNode }) {
	return children;
}
