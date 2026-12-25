import {
	IconBrowser,
	IconDeviceDesktop,
	IconDeviceMobile,
} from "@tabler/icons-react";

type Device = {
	type?: string | null;
	browser?: string | null;
	clientName?: string | null;
};

export function devicePresentation(device: Device) {
	if (device.clientName === "ZenStream Desktop" || device.type === "desktop")
		return {
			Icon: IconDeviceDesktop,
			client: device.clientName || "Desktop",
			native: true,
		};
	if (device.clientName === "ZenStream Android" || device.type === "mobile")
		return {
			Icon: IconDeviceMobile,
			client: device.clientName || "Mobile",
			native: true,
		};
	return {
		Icon: IconBrowser,
		client: device.browser || device.clientName || "Unknown device",
		native: false,
	};
}

export function DeviceIcon({ device, size }: { device: Device; size: number }) {
	const { Icon } = devicePresentation(device);
	return <Icon size={size} stroke={1.5} aria-hidden="true" />;
}
