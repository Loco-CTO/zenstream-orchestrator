"use client";
import { useAdminTranslation } from "../../../admin/use-admin-translation";

import { useCallback, useEffect, useRef, useState } from "react";
import { IconDownload, IconRefresh, IconTrash } from "@tabler/icons-react";
import { adminFetch, readSession, Session } from "../components/admin-client";
import { useVisiblePolling } from "../components/use-visible-polling";
import {
	ConfirmDialog,
	PageHeader,
	StatusMessage,
	SurfaceCard,
} from "../components/dashboard-surface";

type IntegrationState = "disabled" | "installing" | "ready" | "error";

type InstallProgress = {
	stage: string;
	current: number;
	total: number;
};

type Integration = {
	enabled: boolean;
	installed: boolean;
	loaded: boolean;
	state: IntegrationState;
	releaseTag: string | null;
	restartRequired: boolean;
	error: string | null;
	progress: InstallProgress | null;
};

type LumiModel = {
	id: string;
	label: string;
	sizeBytes: number | null;
	installed: boolean;
	enabled: boolean;
	downloading: boolean;
	downloadProgress: number | null;
	downloadStage: string | null;
	downloadError: string | null;
	downloadCancelAvailable: boolean;
	downloadCancelRequested: boolean;
	downloadCancelled: boolean;
	supportsThinking: boolean;
	isDefault: boolean;
};

type RuntimeLimits = {
	idleUnloadSeconds: number;
	contextMode: "automatic" | "manual";
	outputMode: "automatic" | "manual";
	turnTimeoutMinutes: number;
	maxContextTokens: number;
	maxOutputTokens: number;
	maxConcurrentChats: number;
	maxActiveConversations: number;
};

type NumericRuntimeLimitKey =
	| "idleUnloadSeconds"
	| "turnTimeoutMinutes"
	| "maxContextTokens"
	| "maxOutputTokens"
	| "maxConcurrentChats"
	| "maxActiveConversations";

type ContextManagement = {
	supported: boolean;
	allocatedContextTokens: number | null;
	verifiedMaximumContextTokens: number | null;
	growthCeilingContextTokens: number | null;
	memoryGrowthCeilingContextTokens: number | null;
	growthState: string;
	compactionState: string;
};

type GpuMode = "automatic" | "cpu_only" | "gpu_preferred";

type GpuAcceleration = {
	mode: GpuMode;
	supported: boolean;
	state: string;
	selectedBackend: string | null;
	selectedDevice: string | null;
	offloadedLayers: number;
	totalLayers: number | null;
	fallbackReason: string | null;
};

type LumiStatus = {
	integration: Integration;
	models: LumiModel[];
	defaultModel: string | null;
	defaultThinking: boolean;
};

type Release = { tag: string; releasedAt: string | null };

type ModelCatalog = {
	models: LumiModel[];
	defaultModel: string | null;
	defaultThinking: boolean;
	limits: RuntimeLimits;
	gpuMode: GpuMode;
	gpuAcceleration: GpuAcceleration;
	contextManagement: ContextManagement;
	modelInstallAvailable: boolean;
};

type ModelAction = {
	id: string;
	kind: "enable" | "default" | "download" | "cancel" | "delete";
} | null;

const DEFAULT_RUNTIME_LIMITS: RuntimeLimits = {
	idleUnloadSeconds: 300,
	contextMode: "automatic",
	outputMode: "automatic",
	turnTimeoutMinutes: 30,
	maxContextTokens: 8192,
	maxOutputTokens: 2048,
	maxConcurrentChats: 1,
	maxActiveConversations: 128,
};
const DEFAULT_CONTEXT_MANAGEMENT: ContextManagement = {
	supported: false,
	allocatedContextTokens: null,
	verifiedMaximumContextTokens: null,
	growthCeilingContextTokens: null,
	memoryGrowthCeilingContextTokens: null,
	growthState: "unsupported",
	compactionState: "unsupported",
};
const DEFAULT_GPU_ACCELERATION: GpuAcceleration = {
	mode: "automatic",
	supported: false,
	state: "not_installed",
	selectedBackend: null,
	selectedDevice: null,
	offloadedLayers: 0,
	totalLayers: null,
	fallbackReason: null,
};
const GPU_ACCELERATION_STATE_LABELS: Record<string, string> = {
	ready: "Accelerated",
	cpu_fallback: "CPU fallback active",
	fallback: "CPU fallback active",
	not_loaded: "Not loaded",
	not_installed: "Not installed",
	unavailable: "Temporarily unavailable",
	initializing: "Starting",
	cpu: "CPU only",
	error: "Unavailable",
};

function gpuAccelerationStateLabel(acceleration: GpuAcceleration): string {
	if (
		acceleration.state === "ready" &&
		(acceleration.mode === "cpu_only" ||
			acceleration.selectedBackend?.toLowerCase() === "cpu")
	) {
		return "CPU only";
	}
	return (
		GPU_ACCELERATION_STATE_LABELS[acceleration.state] ??
		safeText(acceleration.state).replaceAll("_", " ")
	);
}

const RUNTIME_LIMIT_FIELDS: {
	key: NumericRuntimeLimitKey;
	label: string;
	minimum: number;
	maximum: number;
	help: string;
}[] = [
	{
		key: "idleUnloadSeconds",
		label: "Unload model after idle",
		minimum: 0,
		maximum: 86400,
		help: "Seconds; set 0 to keep the model loaded.",
	},
	{
		key: "maxContextTokens",
		label: "Manual context limit",
		minimum: 512,
		maximum: 262144,
		help:
			"Used when context mode is manual; automatic mode starts at 32,768 tokens.",
	},
	{
		key: "maxOutputTokens",
		label: "Manual output limit",
		minimum: 64,
		maximum: 8192,
		help:
			"Used when output mode is manual. Automatic mode uses available native context.",
	},
	{
		key: "turnTimeoutMinutes",
		label: "Overall turn deadline",
		minimum: 1,
		maximum: 120,
		help: "Minutes shared by model loading, summaries, tools, and generation.",
	},
	{
		key: "maxConcurrentChats",
		label: "Concurrent chats",
		minimum: 1,
		maximum: 8,
		help: "Maximum simultaneous inference requests.",
	},
	{
		key: "maxActiveConversations",
		label: "Active conversations",
		minimum: 1,
		maximum: 2048,
		help: "Maximum conversations with active requests at once.",
	},
];

/** Narrows an unknown API value to a non-array object record. */
function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Validates progress data and clamps its counters to non-negative values. */
function normalizeProgress(value: unknown): InstallProgress | null {
	if (
		!isRecord(value) ||
		typeof value.stage !== "string" ||
		typeof value.current !== "number" ||
		!Number.isFinite(value.current) ||
		typeof value.total !== "number" ||
		!Number.isFinite(value.total)
	) {
		return null;
	}
	return {
		stage: safeText(value.stage),
		current: Math.max(0, value.current),
		total: Math.max(0, value.total),
	};
}

/** Parses the release installation state returned by the Orchestrator. */
function normalizeIntegration(value: unknown): Integration | null {
	if (
		!isRecord(value) ||
		typeof value.enabled !== "boolean" ||
		typeof value.installed !== "boolean" ||
		typeof value.loaded !== "boolean" ||
		!(["disabled", "installing", "ready", "error"] as unknown[]).includes(
			value.state,
		) ||
		!(typeof value.releaseTag === "string" || value.releaseTag === null) ||
		typeof value.restartRequired !== "boolean" ||
		!(typeof value.error === "string" || value.error === null)
	) {
		return null;
	}
	return {
		enabled: value.enabled,
		installed: value.installed,
		loaded: value.loaded,
		state: value.state as IntegrationState,
		releaseTag: value.releaseTag ? safeText(value.releaseTag) : null,
		restartRequired: value.restartRequired,
		error: value.error ? safeText(value.error) : null,
		progress: normalizeProgress(value.progress),
	};
}

/** Parses one supported model and its local installation status. */
function normalizeModel(value: unknown): LumiModel | null {
	if (
		!isRecord(value) ||
		typeof value.id !== "string" ||
		typeof value.label !== "string"
	)
		return null;
	const sizeBytes = value.sizeBytes;
	const downloadProgress = value.downloadProgress;
	const downloadStage = value.downloadStage;
	const downloadError = value.downloadError;
	return {
		id: safeText(value.id),
		label: safeText(value.label),
		sizeBytes:
			typeof sizeBytes === "number" && Number.isFinite(sizeBytes) && sizeBytes >= 0
				? sizeBytes
				: null,
		installed: value.installed === true,
		enabled: value.enabled === true,
		downloading: value.downloading === true,
		downloadProgress:
			typeof downloadProgress === "number" && Number.isFinite(downloadProgress)
				? downloadProgress
				: null,
		downloadStage:
			typeof downloadStage === "string" ? safeText(downloadStage) : null,
		downloadError:
			typeof downloadError === "string" && downloadError.trim()
				? safeText(downloadError.trim())
				: null,
		downloadCancelAvailable: value.downloadCancelAvailable === true,
		downloadCancelRequested: value.downloadCancelRequested === true,
		downloadCancelled: value.downloadCancelled === true,
		supportsThinking: value.supportsThinking === true,
		isDefault: value.isDefault === true,
	};
}

/** Validates every integer in the server's model runtime limits. */
function normalizeRuntimeLimits(value: unknown): RuntimeLimits | null {
	if (!isRecord(value)) return null;
	if (
		(value.contextMode !== "automatic" && value.contextMode !== "manual") ||
		(value.outputMode !== "automatic" && value.outputMode !== "manual")
	) {
		return null;
	}
	const limits: Partial<RuntimeLimits> = {
		contextMode: value.contextMode,
		outputMode: value.outputMode,
	};
	const keys: NumericRuntimeLimitKey[] = [
		"idleUnloadSeconds",
		"turnTimeoutMinutes",
		"maxContextTokens",
		"maxOutputTokens",
		"maxConcurrentChats",
		"maxActiveConversations",
	];
	for (const key of keys) {
		const candidate = value[key];
		if (
			typeof candidate !== "number" ||
			!Number.isSafeInteger(candidate) ||
			candidate < 0
		) {
			return null;
		}
		limits[key] = candidate;
	}
	return limits as RuntimeLimits;
}

function normalizeContextManagement(value: unknown): ContextManagement {
	if (!isRecord(value) || typeof value.supported !== "boolean") {
		return DEFAULT_CONTEXT_MANAGEMENT;
	}
	const readTokens = (key: keyof ContextManagement): number | null => {
		const candidate = value[key];
		return typeof candidate === "number" &&
			Number.isSafeInteger(candidate) &&
			candidate > 0
			? candidate
			: null;
	};
	return {
		supported: value.supported,
		allocatedContextTokens: readTokens("allocatedContextTokens"),
		verifiedMaximumContextTokens: readTokens("verifiedMaximumContextTokens"),
		growthCeilingContextTokens: readTokens("growthCeilingContextTokens"),
		memoryGrowthCeilingContextTokens: readTokens(
			"memoryGrowthCeilingContextTokens",
		),
		growthState:
			typeof value.growthState === "string"
				? safeText(value.growthState)
				: "unknown",
		compactionState:
			typeof value.compactionState === "string"
				? safeText(value.compactionState)
				: "unknown",
	};
}

/** Parses a model list, rejecting the whole payload if any entry is invalid. */
function normalizeModels(value: unknown): LumiModel[] | null {
	if (!Array.isArray(value)) return null;
	const result = value.map(normalizeModel);
	return result.every((model): model is LumiModel => model !== null)
		? result
		: null;
}

/** Parses the integration status payload used by the dashboard. */
function normalizeStatus(value: unknown): LumiStatus | null {
	if (!isRecord(value)) return null;
	const integration = normalizeIntegration(value.integration);
	const models = normalizeModels(value.models);
	if (
		!integration ||
		!models ||
		!(typeof value.defaultModel === "string" || value.defaultModel === null) ||
		typeof value.defaultThinking !== "boolean"
	) {
		return null;
	}
	return {
		integration,
		models,
		defaultModel: value.defaultModel ? safeText(value.defaultModel) : null,
		defaultThinking: value.defaultThinking,
	};
}

/** Parses the installed model catalog and its admin-managed defaults. */
function normalizeModelCatalog(value: unknown): ModelCatalog | null {
	if (!isRecord(value)) return null;
	const models = normalizeModels(value.models);
	const limits = normalizeRuntimeLimits(value.limits);
	const gpuMode = normalizeGpuMode(value.gpuMode);
	const gpuAcceleration = normalizeGpuAcceleration(value.gpuAcceleration);
	if (
		!models ||
		!limits ||
		!gpuMode ||
		!gpuAcceleration ||
		!(typeof value.defaultModel === "string" || value.defaultModel === null) ||
		typeof value.defaultThinking !== "boolean" ||
		typeof value.modelInstallAvailable !== "boolean"
	) {
		return null;
	}
	return {
		models,
		defaultModel: value.defaultModel ? safeText(value.defaultModel) : null,
		defaultThinking: value.defaultThinking,
		limits,
		gpuMode,
		gpuAcceleration,
		contextManagement: normalizeContextManagement(value.contextManagement),
		modelInstallAvailable: value.modelInstallAvailable,
	};
}

function normalizeGpuMode(value: unknown): GpuMode | null {
	return value === "automatic" ||
		value === "cpu_only" ||
		value === "gpu_preferred"
		? value
		: null;
}

function normalizeGpuAcceleration(value: unknown): GpuAcceleration | null {
	if (!isRecord(value)) return null;
	const mode = normalizeGpuMode(value.mode);
	if (
		!mode ||
		typeof value.supported !== "boolean" ||
		typeof value.state !== "string" ||
		!(
			typeof value.selectedBackend === "string" || value.selectedBackend === null
		) ||
		!(
			typeof value.selectedDevice === "string" || value.selectedDevice === null
		) ||
		typeof value.offloadedLayers !== "number" ||
		!Number.isInteger(value.offloadedLayers) ||
		value.offloadedLayers < 0 ||
		!(
			value.totalLayers === null ||
			(typeof value.totalLayers === "number" &&
				Number.isInteger(value.totalLayers) &&
				value.totalLayers >= 0)
		) ||
		!(typeof value.fallbackReason === "string" || value.fallbackReason === null)
	) {
		return null;
	}
	return {
		mode,
		supported: value.supported,
		state: safeText(value.state),
		selectedBackend: value.selectedBackend
			? safeText(value.selectedBackend)
			: null,
		selectedDevice: value.selectedDevice ? safeText(value.selectedDevice) : null,
		offloadedLayers: value.offloadedLayers,
		totalLayers: value.totalLayers,
		fallbackReason: value.fallbackReason ? safeText(value.fallbackReason) : null,
	};
}

/** Parses the stable Lumi releases offered for installation. */
function normalizeReleases(value: unknown): Release[] | null {
	if (!isRecord(value) || !Array.isArray(value.releases)) return null;
	const releases: Release[] = [];
	for (const entry of value.releases) {
		if (
			!isRecord(entry) ||
			typeof entry.tag !== "string" ||
			!(typeof entry.releasedAt === "string" || entry.releasedAt === null)
		) {
			return null;
		}
		releases.push({
			tag: safeText(entry.tag),
			releasedAt: entry.releasedAt,
		});
	}
	return releases;
}

/** Removes control characters and caps untrusted server text for display. */
function safeText(value: string) {
	return value.replace(/\p{Cc}/gu, " ").slice(0, 500);
}

/** Extracts a safe server detail string or uses the supplied fallback. */
function responseError(value: unknown, fallback: string) {
	if (isRecord(value) && typeof value.detail === "string" && value.detail.trim())
		return safeText(value.detail.trim());
	return fallback;
}

/** Formats an optional model size using binary byte units. */
function formatBytes(value: number | null) {
	if (value === null) return "Size unavailable";
	if (value === 0) return "0 B";
	const units = ["B", "KiB", "MiB", "GiB", "TiB"];
	const exponent = Math.max(
		0,
		Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1),
	);
	return `${(value / 1024 ** exponent).toFixed(exponent === 0 ? 0 : 1)} ${units[exponent]}`;
}

/** Converts a progress ratio or percentage into a bounded integer percent. */
function progressPercent(value: number | null) {
	if (value === null) return null;
	const percent = value >= 0 && value <= 1 ? value * 100 : value;
	return Math.round(Math.min(100, Math.max(0, percent)));
}

/** Formats a release date, falling back for missing or invalid values. */
function formatReleaseDate(value: string | null) {
	if (!value) return "Release date unavailable";
	const date = new Date(value);
	return Number.isNaN(date.getTime())
		? "Release date unavailable"
		: date.toLocaleDateString();
}

/** Combines supported model metadata with current installation status. */
function mergeModels(
	statusModels: LumiModel[],
	catalogModels: LumiModel[],
	defaultModel: string | null,
) {
	const statusById = new Map(statusModels.map((model) => [model.id, model]));
	const sourceModels = catalogModels.length > 0 ? catalogModels : statusModels;
	return sourceModels.map((model) => {
		const status = statusById.get(model.id);
		return {
			...status,
			...model,
			installed: status?.installed ?? model.installed,
			downloading: status?.downloading ?? model.downloading,
			downloadProgress: status?.downloadProgress ?? model.downloadProgress,
			downloadCancelAvailable:
				status?.downloadCancelAvailable ?? model.downloadCancelAvailable,
			downloadCancelRequested:
				status?.downloadCancelRequested ?? model.downloadCancelRequested,
			downloadCancelled: status?.downloadCancelled ?? model.downloadCancelled,
			isDefault: model.id === defaultModel,
		};
	});
}

/** Renders release installation, local model management, and runtime settings. */
export default function LumiSettingsPage() {
	const tr = useAdminTranslation();
	const [session, setSession] = useState<Session | null>(null);
	const [integration, setIntegration] = useState<Integration | null>(null);
	const [models, setModels] = useState<LumiModel[]>([]);
	const [releases, setReleases] = useState<Release[]>([]);
	const [defaultModel, setDefaultModel] = useState<string | null>(null);
	const [defaultThinking, setDefaultThinking] = useState(false);
	const [runtimeLimits, setRuntimeLimits] = useState(DEFAULT_RUNTIME_LIMITS);
	const [contextManagement, setContextManagement] = useState(
		DEFAULT_CONTEXT_MANAGEMENT,
	);
	const [gpuMode, setGpuMode] = useState<GpuMode>("automatic");
	const [gpuAcceleration, setGpuAcceleration] = useState(
		DEFAULT_GPU_ACCELERATION,
	);
	const [runtimeSettingsDirty, setRuntimeSettingsDirty] = useState(false);
	const [runtimeSettingsBusy, setRuntimeSettingsBusy] = useState(false);
	const [modelInstallAvailable, setModelInstallAvailable] = useState(false);
	const [selectedReleaseTag, setSelectedReleaseTag] = useState("");
	const [loading, setLoading] = useState(true);
	const [integrationBusy, setIntegrationBusy] = useState(false);
	const [modelAction, setModelAction] = useState<ModelAction>(null);
	const [modelToDelete, setModelToDelete] = useState<LumiModel | null>(null);
	const [error, setError] = useState("");
	const [releaseError, setReleaseError] = useState("");
	const [modelsError, setModelsError] = useState("");
	const [message, setMessage] = useState("");
	const [confirmRemoveIntegration, setConfirmRemoveIntegration] =
		useState(false);
	const requestInFlight = useRef(false);
	const runtimeSettingsDirtyRef = useRef(false);

	const load = useCallback(
		async (current: Session, silent = false, refreshReleases = true) => {
			if (requestInFlight.current) return;
			requestInFlight.current = true;
			if (!silent) {
				setLoading(true);
				setError("");
			}
			try {
				const [statusResponse, releasesResponse, modelsResponse] =
					await Promise.all([
						adminFetch("/api/admin/lumi/status", current),
						refreshReleases
							? adminFetch("/api/admin/lumi/releases", current)
							: Promise.resolve(null),
						adminFetch("/api/admin/lumi/models", current),
					]);
				const [statusValue, modelsValue] = await Promise.all([
					statusResponse.json().catch(() => null),
					modelsResponse.json().catch(() => null),
				]);
				const releasesValue = releasesResponse
					? await releasesResponse.json().catch(() => null)
					: null;
				if (!statusResponse.ok) {
					throw new Error(
						responseError(statusValue, "Could not load Lumi integration status."),
					);
				}
				const status = normalizeStatus(statusValue);
				if (!status)
					throw new Error("The Lumi status response was not recognized.");

				const modelCatalog = modelsResponse.ok
					? normalizeModelCatalog(modelsValue)
					: null;
				const nextDefaultModel = modelCatalog
					? modelCatalog.defaultModel
					: status.defaultModel;
				setIntegration(status.integration);
				setModels(
					mergeModels(status.models, modelCatalog?.models ?? [], nextDefaultModel),
				);
				setDefaultModel(nextDefaultModel);
				if (modelCatalog) setGpuAcceleration(modelCatalog.gpuAcceleration);
				if (modelCatalog) setContextManagement(modelCatalog.contextManagement);
				if (!runtimeSettingsDirtyRef.current) {
					setDefaultThinking(
						modelCatalog?.defaultThinking ?? status.defaultThinking,
					);
					if (modelCatalog) setRuntimeLimits(modelCatalog.limits);
					if (modelCatalog) setGpuMode(modelCatalog.gpuMode);
				}
				setModelInstallAvailable(modelCatalog?.modelInstallAvailable ?? false);
				setSelectedReleaseTag(
					(currentTag) => currentTag || status.integration.releaseTag || "",
				);
				setError("");
				if (releasesResponse && !releasesResponse.ok) {
					setReleaseError(
						responseError(releasesValue, "Could not load supported Lumi releases."),
					);
				} else if (releasesResponse) {
					const normalizedReleases = normalizeReleases(releasesValue);
					if (normalizedReleases) {
						setReleases(normalizedReleases);
						setReleaseError("");
					} else {
						setReleaseError("The Lumi release list response was not recognized.");
					}
				}
				if (!modelsResponse.ok) {
					setModelsError(
						responseError(modelsValue, "Could not load Lumi model settings."),
					);
				} else if (!modelCatalog) {
					setModelsError("The Lumi model list response was not recognized.");
				} else {
					setModelsError("");
				}
			} catch (cause) {
				setError(
					cause instanceof Error && cause.message
						? safeText(cause.message)
						: "Could not connect to the Orchestrator.",
				);
			} finally {
				requestInFlight.current = false;
				if (!silent) setLoading(false);
			}
		},
		[],
	);

	useEffect(() => {
		const current = readSession();
		if (current) {
			setSession(current);
			load(current).catch((cause) => {
				setError(
					cause instanceof Error && cause.message
						? safeText(cause.message)
						: "Could not connect to the Orchestrator.",
				);
			});
		} else {
			setLoading(false);
		}
	}, [load]);

	const hasDownload = models.some((model) => model.downloading);
	const shouldPoll =
		integrationBusy || integration?.state === "installing" || hasDownload;

	useVisiblePolling(
		async () => {
			if (session) await load(session, true, false);
		},
		{
			intervalMs: 5_000,
			enabled: Boolean(session && shouldPoll),
			onError: (cause) =>
				setError(
					cause instanceof Error && cause.message
						? safeText(cause.message)
						: "Could not connect to the Orchestrator.",
				),
		},
	);

	/** Enables or disables the explicitly selected Lumi release. */
	async function updateIntegration(enabled: boolean) {
		if (!session) return;
		if (enabled && !selectedReleaseTag) {
			setError("Select a supported Lumi release before enabling the integration.");
			return;
		}
		setIntegrationBusy(true);
		setError("");
		setMessage("");
		try {
			const response = await adminFetch("/api/admin/lumi/settings", session, {
				method: "PUT",
				headers: { "Content-Type": "application/json" },
				body: JSON.stringify({
					enabled,
					...(enabled ? { releaseTag: selectedReleaseTag } : {}),
				}),
			});
			const value = await response.json().catch(() => null);
			if (!response.ok) {
				throw new Error(
					responseError(value, `Could not ${enabled ? "enable" : "disable"} Lumi.`),
				);
			}
			setMessage(
				enabled
					? "Lumi installation and enable request submitted."
					: "Lumi disabled.",
			);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setIntegrationBusy(false);
		}
	}

	/** Removes the integration package while retaining conversations and model files. */
	async function removeIntegration() {
		if (!session || !integration?.installed || hasDownload) return;
		setIntegrationBusy(true);
		setError("");
		setMessage("");
		try {
			const response = await adminFetch("/api/admin/lumi/installation", session, {
				method: "DELETE",
			});
			const value = await response.json().catch(() => null);
			if (!response.ok) {
				throw new Error(responseError(value, "Could not remove Lumi."));
			}
			setConfirmRemoveIntegration(false);
			setSelectedReleaseTag("");
			setMessage(
				"Lumi runtime removed. Saved conversations and downloaded model files were kept.",
			);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setIntegrationBusy(false);
		}
	}

	/** Toggles a model after checking its local installation constraints. */
	async function updateModel(model: LumiModel, enabled: boolean) {
		if (!session) return;
		if (enabled && !model.installed) {
			setError("Download this model before enabling it.");
			return;
		}
		if (!enabled && model.isDefault) {
			setError("Choose another default model before disabling this one.");
			return;
		}
		setModelAction({ id: model.id, kind: "enable" });
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				`/api/admin/lumi/models/${encodeURIComponent(model.id)}`,
				session,
				{
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ enabled }),
				},
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(responseError(value, "Could not update this model."));
			setMessage(`${model.label} ${enabled ? "enabled" : "disabled"}.`);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setModelAction(null);
		}
	}

	/** Sets an installed model as the server-wide default. */
	async function makeDefault(model: LumiModel) {
		if (!session || !model.installed || model.downloading) return;
		setModelAction({ id: model.id, kind: "default" });
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				`/api/admin/lumi/models/${encodeURIComponent(model.id)}`,
				session,
				{
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ enabled: true, isDefault: true }),
				},
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(responseError(value, "Could not set the default model."));
			setMessage(`${model.label} is now the default model.`);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setModelAction(null);
		}
	}

	/** Starts installation of a supported model into host-managed storage. */
	async function downloadModel(model: LumiModel) {
		if (
			!session ||
			!integration?.enabled ||
			!modelInstallAvailable ||
			model.installed ||
			model.downloading
		)
			return;
		setModelAction({ id: model.id, kind: "download" });
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				`/api/admin/lumi/models/${encodeURIComponent(model.id)}/download`,
				session,
				{ method: "POST" },
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(
					responseError(value, "Could not start this model download."),
				);
			setMessage(`${model.label} model download started.`);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setModelAction(null);
		}
	}

	/** Requests cooperative cancellation of a supported model download. */
	async function cancelModelDownload(model: LumiModel) {
		if (!session || !model.downloading || !model.downloadCancelAvailable) return;
		setModelAction({ id: model.id, kind: "cancel" });
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				`/api/admin/lumi/models/${encodeURIComponent(model.id)}/cancel`,
				session,
				{ method: "POST" },
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(
					responseError(value, "Could not stop this model download."),
				);
			setMessage(
				`${model.label} download is stopping. Partial files will be removed.`,
			);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setModelAction(null);
		}
	}

	/** Updates a runtime limit while marking the form as unsaved. */
	function changeRuntimeLimit(key: NumericRuntimeLimitKey, rawValue: string) {
		runtimeSettingsDirtyRef.current = true;
		setRuntimeSettingsDirty(true);
		const value = Number(rawValue);
		if (!Number.isFinite(value)) return;
		setRuntimeLimits((current) => ({
			...current,
			[key]: Math.trunc(value),
		}));
	}

	function changeRuntimeMode(
		key: "contextMode" | "outputMode",
		value: "automatic" | "manual",
	) {
		runtimeSettingsDirtyRef.current = true;
		setRuntimeSettingsDirty(true);
		setRuntimeLimits((current) => ({ ...current, [key]: value }));
	}

	/** Saves the default behavior, inference limits, and GPU mode. */
	async function saveRuntimeSettings() {
		if (!session || !runtimeSettingsDirty) return;
		setRuntimeSettingsBusy(true);
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				"/api/admin/lumi/models/settings",
				session,
				{
					method: "PATCH",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({
						defaultThinking,
						limits: runtimeLimits,
						gpuMode,
					}),
				},
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(
					responseError(value, "Could not save Lumi runtime settings."),
				);
			runtimeSettingsDirtyRef.current = false;
			setRuntimeSettingsDirty(false);
			setMessage("Lumi runtime settings saved.");
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setRuntimeSettingsBusy(false);
		}
	}

	/** Removes a downloaded model after confirmation in the dashboard dialog. */
	async function deleteModel(model: LumiModel) {
		if (!session || !model.installed || model.enabled || model.isDefault) return;
		setModelAction({ id: model.id, kind: "delete" });
		setError("");
		setMessage("");
		try {
			const response = await adminFetch(
				`/api/admin/lumi/models/${encodeURIComponent(model.id)}`,
				session,
				{ method: "DELETE" },
			);
			const value = await response.json().catch(() => null);
			if (!response.ok)
				throw new Error(responseError(value, "Could not delete this model."));
			setMessage(`${model.label} model files deleted.`);
			await load(session, true);
		} catch (cause) {
			setError(
				cause instanceof Error && cause.message
					? safeText(cause.message)
					: "Could not connect to the Orchestrator.",
			);
		} finally {
			setModelAction(null);
			setModelToDelete(null);
		}
	}

	/** Confirms deletion through the accessible dashboard dialog. */
	function confirmModelDeletion() {
		if (modelToDelete) deleteModel(modelToDelete);
	}

	const refreshing = loading || integrationBusy || modelAction !== null;
	const canEnable = Boolean(
		session &&
		integration &&
		integration.state !== "installing" &&
		!integration.enabled &&
		selectedReleaseTag &&
		!integrationBusy,
	);

	return (
		<div className="max-w-5xl">
			<PageHeader
				title={tr("Lumi assistant")}
				description={tr(
					"Install a supported Lumi release and manage its local models. Lumi runs inside the Orchestrator when enabled.",
				)}
				actions={
					<button
						type="button"
						onClick={() => session && load(session)}
						disabled={!session || refreshing}
						className="console-button inline-flex items-center gap-2 rounded-xl px-4 py-2 text-sm font-semibold disabled:opacity-40"
					>
						<IconRefresh size={16} />
						{tr("Refresh")}
					</button>
				}
			/>
			{message && <StatusMessage>{tr(message)}</StatusMessage>}
			{error && <ErrorNotice message={tr(error)} />}
			{loading || !session ? (
				<DashboardAvailability loading={loading} />
			) : (
				<div className="mt-7 space-y-5" aria-busy={refreshing}>
					<IntegrationPanel
						integration={integration}
						releases={releases}
						selectedReleaseTag={selectedReleaseTag}
						releaseError={releaseError}
						integrationBusy={integrationBusy}
						hasDownload={hasDownload}
						canEnable={canEnable}
						onReleaseChange={setSelectedReleaseTag}
						onIntegrationToggle={updateIntegration}
						onRequestRemove={() => setConfirmRemoveIntegration(true)}
					/>
					<ModelPanel
						defaultModel={defaultModel}
						defaultThinking={defaultThinking}
						modelsError={modelsError}
						integration={integration}
						modelInstallAvailable={modelInstallAvailable}
						models={models}
						modelAction={modelAction}
						onUpdateModel={updateModel}
						onMakeDefault={makeDefault}
						onDownloadModel={downloadModel}
						onCancelDownload={cancelModelDownload}
						onRequestDelete={setModelToDelete}
					/>
					<RuntimeSettingsPanel
						defaultThinking={defaultThinking}
						contextManagement={contextManagement}
						gpuMode={gpuMode}
						gpuAcceleration={gpuAcceleration}
						runtimeSettingsBusy={runtimeSettingsBusy}
						runtimeSettingsDirty={runtimeSettingsDirty}
						runtimeLimits={runtimeLimits}
						onModeChange={changeRuntimeMode}
						onThinkingChange={(enabled) => {
							runtimeSettingsDirtyRef.current = true;
							setRuntimeSettingsDirty(true);
							setDefaultThinking(enabled);
						}}
						onLimitChange={changeRuntimeLimit}
						onGpuModeChange={(mode) => {
							runtimeSettingsDirtyRef.current = true;
							setRuntimeSettingsDirty(true);
							setGpuMode(mode);
						}}
						onSave={saveRuntimeSettings}
					/>
				</div>
			)}
			<ConfirmDialog
				open={modelToDelete !== null}
				title="Delete model files?"
				description={
					modelToDelete
						? `Delete the downloaded files for ${safeText(modelToDelete.label)}? You can download them again later.`
						: ""
				}
				confirmLabel={tr("Delete files")}
				destructive
				busy={modelAction?.kind === "delete"}
				onClose={() => setModelToDelete(null)}
				onConfirm={confirmModelDeletion}
			/>
			<ConfirmDialog
				open={confirmRemoveIntegration}
				title="Remove Lumi runtime?"
				description={tr(
					"This disables Lumi and removes its managed package and runtime wheels. Saved conversations and downloaded model files will be kept. You can install a release again later.",
				)}
				confirmLabel={tr("Remove Lumi")}
				destructive
				busy={integrationBusy}
				onClose={() => setConfirmRemoveIntegration(false)}
				onConfirm={removeIntegration}
			/>
		</div>
	);
}

/** Displays an accessible dashboard error message. */
function ErrorNotice({ message }: { message: string }) {
	const tr = useAdminTranslation();
	return (
		<p
			role="alert"
			className="mt-5 rounded-lg border border-red-900/70 bg-red-950/30 px-4 py-3 text-sm text-red-200"
		>
			{tr(message)}
		</p>
	);
}

/** Shows loading or sign-in guidance for the Lumi settings page. */
function DashboardAvailability({ loading }: { loading: boolean }) {
	return (
		<SurfaceCard className="mt-7 p-6 console-muted">
			{loading
				? "Loading Lumi integration status…"
				: "Sign in to manage the Lumi integration."}
		</SurfaceCard>
	);
}

type IntegrationPanelProps = {
	integration: Integration | null;
	releases: Release[];
	selectedReleaseTag: string;
	releaseError: string;
	integrationBusy: boolean;
	hasDownload: boolean;
	canEnable: boolean;
	onReleaseChange: (tag: string) => void;
	onIntegrationToggle: (enabled: boolean) => void;
	onRequestRemove: () => void;
};

/** Renders Lumi release selection, integration state, and enable controls. */
function IntegrationPanel(props: IntegrationPanelProps) {
	return (
		<SurfaceCard className="space-y-5 p-6">
			<IntegrationSummary integration={props.integration} />
			<IntegrationControls {...props} />
		</SurfaceCard>
	);
}

/** Shows the installed version and current integration progress or error. */
function IntegrationSummary({
	integration,
}: {
	integration: Integration | null;
}) {
	const tr = useAdminTranslation();
	return (
		<>
			<div className="flex flex-wrap items-start justify-between gap-4">
				<div>
					<h2 className="text-lg font-bold">{tr("Integration")}</h2>
					<p className="mt-2 text-sm leading-6 console-muted">
						{tr(
							"Lumi is installed from a supported release only after you select a version and enable it. The selected package is loaded in-process.",
						)}
					</p>
				</div>
				{integration && <IntegrationBadges integration={integration} />}
			</div>
			{integration?.releaseTag && (
				<p className="text-sm text-white/70">
					Selected release:{" "}
					<span className="font-semibold">{integration.releaseTag}</span>
				</p>
			)}
			{integration?.state === "installing" && (
				<ProgressPanel
					title="Installing Lumi"
					stage={integration.progress?.stage || "Preparing release"}
					current={integration.progress?.current ?? null}
					total={integration.progress?.total ?? null}
				/>
			)}
			{integration?.state === "error" && integration.error && (
				<ErrorNotice message={safeText(integration.error)} />
			)}
		</>
	);
}

/** Lets an administrator choose a supported stable Lumi release. */
function ReleasePicker({
	integration,
	releases,
	selectedReleaseTag,
	releaseError,
	integrationBusy,
	onReleaseChange,
}: IntegrationPanelProps) {
	const tr = useAdminTranslation();
	const installedReleaseMissing = Boolean(
		integration?.releaseTag &&
		!releases.some((release) => release.tag === integration.releaseTag),
	);
	const releaseHint = releaseError
		? releaseError
		: releases.length === 0
			? "No supported Lumi releases are currently available."
			: "Choose a published stable release to install or enable.";

	return (
		<label className="block min-w-0">
			<span className="text-sm font-semibold">{tr("Supported release")}</span>
			<select
				value={selectedReleaseTag}
				onChange={(event) => onReleaseChange(event.target.value)}
				disabled={
					integration?.enabled ||
					integration?.state === "installing" ||
					integrationBusy ||
					releases.length === 0
				}
				className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-40"
			>
				<option value="">
					{releases.length ? "Select a release" : "No supported releases available"}
				</option>
				{installedReleaseMissing && integration?.releaseTag && (
					<option value={integration.releaseTag}>
						{integration.releaseTag} (currently installed)
					</option>
				)}
				{releases.map((release) => (
					<option key={release.tag} value={release.tag}>
						{release.tag} · {formatReleaseDate(release.releasedAt)}
					</option>
				))}
			</select>
			<span
				className={`mt-2 block text-xs ${releaseError ? "text-amber-200" : "console-muted"}`}
				role={releaseError ? "alert" : undefined}
			>
				{releaseHint}
			</span>
		</label>
	);
}

/** Provides the safe enable or disable action for the integration. */
function IntegrationToggle({
	integration,
	integrationBusy,
	hasDownload,
	canEnable,
	onToggle,
}: {
	integration: Integration | null;
	integrationBusy: boolean;
	hasDownload: boolean;
	canEnable: boolean;
	onToggle: (enabled: boolean) => void;
}) {
	if (integration?.enabled) {
		return (
			<button
				type="button"
				onClick={() => onToggle(false)}
				disabled={
					integrationBusy || integration.state === "installing" || hasDownload
				}
				className="console-button rounded-xl px-4 py-2.5 text-sm font-semibold disabled:opacity-40"
			>
				{integrationBusy ? "Disabling…" : "Disable Lumi"}
			</button>
		);
	}

	return (
		<button
			type="button"
			onClick={() => onToggle(true)}
			disabled={!canEnable}
			className="console-button-primary rounded-xl px-4 py-2.5 text-sm font-semibold disabled:opacity-40"
		>
			{integrationButtonLabel(integration, integrationBusy)}
		</button>
	);
}

/** Describes the next enable action or installation retry. */
function integrationButtonLabel(
	integration: Integration | null,
	integrationBusy: boolean,
) {
	if (integrationBusy) return "Installing…";
	if (integration?.state === "error") return "Retry installation";
	if (integration?.installed) return "Enable Lumi";
	return "Install and enable Lumi";
}

/** Displays the integration enable or disable control. */
function IntegrationActions({
	integration,
	integrationBusy,
	hasDownload,
	canEnable,
	onIntegrationToggle,
	onRequestRemove,
}: Pick<
	IntegrationPanelProps,
	| "integration"
	| "integrationBusy"
	| "hasDownload"
	| "canEnable"
	| "onIntegrationToggle"
	| "onRequestRemove"
>) {
	const tr = useAdminTranslation();
	return (
		<div className="flex flex-wrap gap-2">
			<IntegrationToggle
				integration={integration}
				integrationBusy={integrationBusy}
				hasDownload={hasDownload}
				canEnable={canEnable}
				onToggle={onIntegrationToggle}
			/>
			{integration?.installed && (
				<button
					type="button"
					onClick={onRequestRemove}
					disabled={
						integrationBusy || integration.state === "installing" || hasDownload
					}
					className="console-button inline-flex items-center gap-2 rounded-xl px-4 py-2.5 text-sm font-semibold text-red-200 disabled:opacity-40"
				>
					<IconTrash size={15} />
					{tr("Remove Lumi")}
				</button>
			)}
		</div>
	);
}

/** Combines release selection and integration action controls. */
function IntegrationControls(props: IntegrationPanelProps) {
	return (
		<div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-end">
			<ReleasePicker {...props} />
			<IntegrationActions {...props} />
		</div>
	);
}

/** Renders the integration status badges. */
function IntegrationBadges({ integration }: { integration: Integration }) {
	const tr = useAdminTranslation();
	return (
		<div className="flex flex-wrap gap-2 text-xs font-semibold">
			<span
				className={`rounded-full px-3 py-1 ${integration.enabled ? "bg-emerald-950/60 text-emerald-300" : "bg-white/5 text-white/55"}`}
			>
				{integration.enabled ? tr("Enabled") : tr("Disabled")}
			</span>
			<span className="rounded-full bg-white/5 px-3 py-1 capitalize text-white/55">
				{integration.state}
			</span>
			<span className="rounded-full bg-white/5 px-3 py-1 text-white/55">
				{integration.loaded ? "Loaded" : "Not loaded"}
			</span>
			<span
				className={`rounded-full px-3 py-1 ${integration.installed ? "bg-cyan-950/50 text-cyan-200" : "bg-white/5 text-white/55"}`}
			>
				{integration.installed ? "Package installed" : "Package not installed"}
			</span>
		</div>
	);
}

type ModelPanelProps = {
	defaultModel: string | null;
	defaultThinking: boolean;
	modelsError: string;
	integration: Integration | null;
	modelInstallAvailable: boolean;
	models: LumiModel[];
	modelAction: ModelAction;
	onUpdateModel: (model: LumiModel, enabled: boolean) => void;
	onMakeDefault: (model: LumiModel) => void;
	onDownloadModel: (model: LumiModel) => void;
	onCancelDownload: (model: LumiModel) => void;
	onRequestDelete: (model: LumiModel) => void;
};

/** Lists supported model files and the controls that govern chat access. */
function ModelPanel({
	defaultModel,
	defaultThinking,
	modelsError,
	integration,
	modelInstallAvailable,
	models,
	modelAction,
	onUpdateModel,
	onMakeDefault,
	onDownloadModel,
	onCancelDownload,
	onRequestDelete,
}: ModelPanelProps) {
	const tr = useAdminTranslation();
	return (
		<SurfaceCard className="space-y-5 p-6">
			<div className="flex flex-wrap items-start justify-between gap-3">
				<div>
					<h2 className="text-lg font-bold">{tr("Model files and access")}</h2>
					<p className="mt-2 text-sm leading-6 console-muted">
						{tr(
							"Enable downloaded models for chat users, set the default, or remove local model files. Download size is shown for each model.",
						)}
					</p>
				</div>
				{defaultModel && (
					<p className="text-xs console-muted">
						Default:{" "}
						<span className="font-semibold text-white/75">{defaultModel}</span>
						<span className="mx-1">·</span>Thinking {defaultThinking ? "on" : "off"}
					</p>
				)}
			</div>
			{modelsError && (
				<p role="alert" className="text-sm text-amber-200">
					{modelsError}
				</p>
			)}
			<ModelAvailability
				integration={integration}
				modelInstallAvailable={modelInstallAvailable}
			/>
			{models.length === 0 ? (
				<p className="text-sm console-muted">No models are currently available.</p>
			) : (
				<ul className="divide-y divide-white/5">
					{models.map((model) => (
						<ModelRow
							key={model.id}
							model={model}
							integrationEnabled={integration?.enabled === true}
							modelInstallAvailable={modelInstallAvailable}
							modelAction={modelAction}
							onUpdateModel={onUpdateModel}
							onMakeDefault={onMakeDefault}
							onDownloadModel={onDownloadModel}
							onCancelDownload={onCancelDownload}
							onRequestDelete={onRequestDelete}
						/>
					))}
				</ul>
			)}
		</SurfaceCard>
	);
}

/** Explains whether Lumi model installation and management are available. */
function ModelAvailability({
	integration,
	modelInstallAvailable,
}: {
	integration: Integration | null;
	modelInstallAvailable: boolean;
}) {
	const status = !integration?.installed
		? "Install a Lumi release before managing model files."
		: !integration.enabled
			? "Enable the Lumi integration before managing model files."
			: !modelInstallAvailable
				? "This release has no model installer assets. Install a supported release that includes them to download Qwen3.5 models."
				: "Model files are installed locally by Lumi. The Orchestrator does not use a model API URL.";
	return (
		<p className="rounded-lg border border-white/10 bg-white/[0.025] px-4 py-3 text-sm console-muted">
			{status}
		</p>
	);
}

type ModelRowProps = {
	model: LumiModel;
	integrationEnabled: boolean;
	modelInstallAvailable: boolean;
	modelAction: ModelAction;
	onUpdateModel: (model: LumiModel, enabled: boolean) => void;
	onMakeDefault: (model: LumiModel) => void;
	onDownloadModel: (model: LumiModel) => void;
	onCancelDownload: (model: LumiModel) => void;
	onRequestDelete: (model: LumiModel) => void;
};

/** Renders one model's status and its enable, default, download, and delete actions. */
function ModelRow({
	model,
	integrationEnabled,
	modelInstallAvailable,
	modelAction,
	onUpdateModel,
	onMakeDefault,
	onDownloadModel,
	onCancelDownload,
	onRequestDelete,
}: ModelRowProps) {
	const tr = useAdminTranslation();
	const busy = modelAction?.id === model.id;
	const progress = progressPercent(model.downloadProgress);
	const defaultModelNeedsReplacement = model.enabled && model.isDefault;
	return (
		<li className="flex flex-col gap-4 py-5 first:pt-0 last:pb-0 xl:flex-row xl:items-center xl:justify-between">
			<ModelSummary model={model} progress={progress} />
			<div className="flex flex-wrap items-center gap-3 xl:justify-end">
				{model.installed && (
					<label className="flex items-center gap-2 text-xs text-white/75">
						<input
							type="checkbox"
							checked={model.enabled}
							disabled={
								!integrationEnabled ||
								busy ||
								modelAction !== null ||
								(!model.enabled && model.downloading) ||
								(model.enabled && model.isDefault)
							}
							onChange={(event) => onUpdateModel(model, event.target.checked)}
							className="h-4 w-4 accent-cyan-400"
						/>
						<span>{tr("Enabled")}</span>
					</label>
				)}
				<button
					type="button"
					onClick={() => onMakeDefault(model)}
					disabled={
						!integrationEnabled ||
						!model.installed ||
						model.isDefault ||
						model.downloading ||
						modelAction !== null
					}
					className="console-button rounded-xl px-3 py-2 text-xs font-semibold disabled:opacity-40"
				>
					{busy && modelAction?.kind === "default" ? tr("Saving…") : "Make default"}
				</button>
				<ModelActionButton
					model={model}
					busy={busy}
					modelAction={modelAction}
					integrationEnabled={integrationEnabled}
					modelInstallAvailable={modelInstallAvailable}
					onDownload={() => onDownloadModel(model)}
					onCancelDownload={() => onCancelDownload(model)}
					onDelete={() => onRequestDelete(model)}
				/>
				{defaultModelNeedsReplacement && (
					<span className="text-[11px] console-muted">
						{tr("Choose another default before disabling or deleting.")}
					</span>
				)}
			</div>
		</li>
	);
}

/** Shows model metadata, installation state, and any download progress. */
function ModelSummary({
	model,
	progress,
}: {
	model: LumiModel;
	progress: number | null;
}) {
	const tr = useAdminTranslation();
	return (
		<div className="min-w-0 flex-1">
			<div className="flex flex-wrap items-center gap-2">
				<h3 className="text-sm font-semibold text-white">{model.label}</h3>
				{model.isDefault && (
					<span className="rounded-full bg-violet-950/70 px-2.5 py-1 text-[11px] font-semibold text-violet-200">
						{tr("Default")}
					</span>
				)}
				<span
					className={`rounded-full px-2.5 py-1 text-[11px] font-semibold ${model.installed ? "bg-emerald-950/60 text-emerald-200" : "bg-white/5 text-white/50"}`}
				>
					{model.installed ? "Installed" : "Not installed"}
				</span>
				{model.enabled && (
					<span className="rounded-full bg-cyan-950/60 px-2.5 py-1 text-[11px] font-semibold text-cyan-200">
						{tr("Enabled for chat")}
					</span>
				)}
			</div>
			<p className="mt-1 break-all text-xs console-muted">{model.id}</p>
			<p className="mt-1 text-xs console-muted">
				Download size: {formatBytes(model.sizeBytes)}
				{model.supportsThinking && " · Supports thinking"}
			</p>
			{model.downloading && (
				<ModelDownloadProgress model={model} progress={progress} />
			)}
			{model.downloadCancelled && !model.downloading && (
				<p role="status" className="mt-3 max-w-xl text-xs text-white/60">
					Download cancelled. Partial files were removed; you can try again.
				</p>
			)}
			{model.downloadError && !model.downloading && (
				<p role="alert" className="mt-3 max-w-xl text-xs text-red-200">
					{safeText(model.downloadError)}
				</p>
			)}
		</div>
	);
}

/** Displays the progress bar for a supported model download. */
function ModelDownloadProgress({
	model,
	progress,
}: {
	model: LumiModel;
	progress: number | null;
}) {
	return (
		<div className="mt-3 max-w-xl">
			<div className="mb-1 flex justify-between text-xs console-muted">
				<span>{model.downloadStage || "Downloading model"}</span>
				<span>{progress === null ? "In progress" : `${progress}%`}</span>
			</div>
			<div
				role="progressbar"
				aria-label={`${model.label} download progress`}
				aria-valuemin={0}
				aria-valuemax={100}
				aria-valuenow={progress ?? undefined}
				className="h-1.5 overflow-hidden rounded-full bg-white/10"
			>
				<div
					className={`h-full rounded-full bg-cyan-400 ${progress === null ? "w-1/3 animate-pulse" : ""}`}
					style={progress === null ? undefined : { width: `${progress}%` }}
				/>
			</div>
		</div>
	);
}

/** Selects the available action for an uninstalled or installed model. */
function ModelActionButton({
	model,
	busy,
	modelAction,
	integrationEnabled,
	modelInstallAvailable,
	onDownload,
	onCancelDownload,
	onDelete,
}: {
	model: LumiModel;
	busy: boolean;
	modelAction: ModelAction;
	integrationEnabled: boolean;
	modelInstallAvailable: boolean;
	onDownload: () => void;
	onCancelDownload: () => void;
	onDelete: () => void;
}) {
	const tr = useAdminTranslation();
	if (model.downloading) {
		if (model.downloadCancelRequested) {
			return (
				<span role="status" className="text-xs text-cyan-200">
					Stopping download…
				</span>
			);
		}
		if (model.downloadCancelAvailable) {
			return (
				<button
					type="button"
					onClick={onCancelDownload}
					disabled={!integrationEnabled || (busy && modelAction?.kind === "cancel")}
					className="console-button rounded-xl px-3 py-2 text-xs font-semibold disabled:opacity-40"
				>
					{busy && modelAction?.kind === "cancel" ? "Stopping…" : "Cancel download"}
				</button>
			);
		}
		return (
			<span className="inline-flex items-center gap-2 text-xs text-cyan-200">
				<IconDownload size={15} /> {tr("Downloading…")}
			</span>
		);
	}
	if (!model.installed) {
		if (!modelInstallAvailable) {
			return (
				<span
					className="text-xs console-muted"
					title="This release does not include installer assets"
				>
					Installer unavailable
				</span>
			);
		}
		return (
			<button
				type="button"
				onClick={onDownload}
				disabled={!integrationEnabled || modelAction !== null}
				className="console-button inline-flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-semibold disabled:opacity-40"
			>
				<IconDownload size={15} />
				{busy && modelAction?.kind === "download" ? "Starting…" : "Download model"}
			</button>
		);
	}
	return (
		<button
			type="button"
			onClick={onDelete}
			disabled={
				!integrationEnabled ||
				model.enabled ||
				model.isDefault ||
				modelAction !== null
			}
			className="console-button inline-flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-semibold text-red-200 disabled:opacity-40"
		>
			<IconTrash size={15} />
			{busy && modelAction?.kind === "delete" ? "Deleting…" : tr("Delete files")}
		</button>
	);
}

type RuntimeSettingsPanelProps = {
	defaultThinking: boolean;
	contextManagement: ContextManagement;
	gpuMode: GpuMode;
	gpuAcceleration: GpuAcceleration;
	runtimeSettingsBusy: boolean;
	runtimeSettingsDirty: boolean;
	runtimeLimits: RuntimeLimits;
	onThinkingChange: (enabled: boolean) => void;
	onGpuModeChange: (mode: GpuMode) => void;
	onModeChange: (
		key: "contextMode" | "outputMode",
		value: "automatic" | "manual",
	) => void;
	onLimitChange: (key: NumericRuntimeLimitKey, value: string) => void;
	onSave: () => void;
};

/** Edits Lumi's default thinking mode and bounded runtime limits. */
function RuntimeSettingsPanel({
	defaultThinking,
	contextManagement,
	gpuMode,
	gpuAcceleration,
	runtimeSettingsBusy,
	runtimeSettingsDirty,
	runtimeLimits,
	onModeChange,
	onThinkingChange,
	onGpuModeChange,
	onLimitChange,
	onSave,
}: RuntimeSettingsPanelProps) {
	const tr = useAdminTranslation();
	return (
		<SurfaceCard className="space-y-5 p-6">
			<div>
				<h2 className="text-lg font-bold">
					{tr("Default behavior and runtime limits")}
				</h2>
				<p className="mt-2 text-sm leading-6 console-muted">
					{tr(
						"These server-wide settings apply to new conversations and bound Lumi's local inference workload.",
					)}
				</p>
			</div>
			<label className="flex items-start gap-3 rounded-xl border border-white/10 bg-white/[0.025] p-4">
				<input
					type="checkbox"
					checked={defaultThinking}
					disabled={runtimeSettingsBusy}
					onChange={(event) => onThinkingChange(event.target.checked)}
					className="mt-0.5 h-4 w-4 accent-cyan-400"
				/>
				<span>
					<span className="block text-sm font-semibold text-white">
						Enable thinking by default
					</span>
					<span className="mt-1 block text-xs console-muted">
						{tr(
							"Users can still change thinking for each conversation when the selected model supports it.",
						)}
					</span>
				</span>
			</label>
			<div className="grid gap-4 sm:grid-cols-2">
				<label className="block">
					<span className="text-sm font-semibold">{tr("Conversation context")}</span>
					<select
						value={runtimeLimits.contextMode}
						disabled={runtimeSettingsBusy}
						onChange={(event) =>
							onModeChange("contextMode", event.target.value as "automatic" | "manual")
						}
						className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-40"
					>
						<option value="automatic">
							{tr("Automatic growth and history summaries")}
						</option>
						<option value="manual">{tr("Manual fixed context limit")}</option>
					</select>
					<span className="mt-1 block text-xs console-muted">
						{tr(
							"Automatic mode starts at 32,768 tokens, then grows within verified model and available memory limits.",
						)}
					</span>
				</label>
				<label className="block">
					<span className="text-sm font-semibold">{tr("Answer output")}</span>
					<select
						value={runtimeLimits.outputMode}
						disabled={runtimeSettingsBusy}
						onChange={(event) =>
							onModeChange("outputMode", event.target.value as "automatic" | "manual")
						}
						className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-40"
					>
						<option value="automatic">{tr("Use available native context")}</option>
						<option value="manual">{tr("Manual output token limit")}</option>
					</select>
					<span className="mt-1 block text-xs console-muted">
						{tr(
							"Automatic output ends on the model end token, cancellation, context exhaustion, or the overall deadline.",
						)}
					</span>
				</label>
			</div>
			<label className="block max-w-xl">
				<span className="text-sm font-semibold">{tr("GPU acceleration")}</span>
				<select
					value={gpuMode}
					disabled={runtimeSettingsBusy}
					onChange={(event) => {
						const mode = normalizeGpuMode(event.target.value);
						if (mode) onGpuModeChange(mode);
					}}
					className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-40"
				>
					<option value="automatic">{tr("Automatic")}</option>
					<option value="cpu_only">{tr("CPU only")}</option>
					<option value="gpu_preferred">{tr("GPU preferred")}</option>
				</select>
				<span className="mt-1 block text-xs console-muted">
					{tr(
						"Automatic selects a supported accelerator and safe partial offload when available, then falls back to CPU if initialization fails.",
					)}
				</span>
				<div className="mt-3 rounded-xl border border-white/10 bg-white/[0.025] p-4 text-xs console-muted">
					<p>
						{gpuAcceleration.supported
							? `Acceleration: ${gpuAccelerationStateLabel(gpuAcceleration)}`
							: "GPU acceleration requires a compatible Lumi release."}
						{gpuAcceleration.selectedBackend
							? ` · Backend: ${gpuAcceleration.selectedBackend}`
							: ""}
						{gpuAcceleration.selectedDevice
							? ` · Device: ${gpuAcceleration.selectedDevice}`
							: ""}
					</p>
					{gpuAcceleration.totalLayers !== null && (
						<p className="mt-1">
							Layers on GPU: {gpuAcceleration.offloadedLayers} of{" "}
							{gpuAcceleration.totalLayers}
						</p>
					)}
					{gpuAcceleration.fallbackReason && (
						<p className="mt-1 text-amber-300">{gpuAcceleration.fallbackReason}</p>
					)}
				</div>
			</label>
			<div className="rounded-xl border border-white/10 bg-white/[0.025] p-4 text-xs console-muted">
				<p className="font-semibold text-white">Conversation context status</p>
				<p className="mt-1">
					{contextManagement.supported
						? `Growth: ${contextManagement.growthState.replaceAll("_", " ")} · Compaction: ${contextManagement.compactionState.replaceAll("_", " ")}`
						: "Automatic context status requires a compatible Lumi release."}
					{contextManagement.allocatedContextTokens !== null
						? ` · Allocated: ${contextManagement.allocatedContextTokens.toLocaleString()} tokens`
						: ""}
					{contextManagement.verifiedMaximumContextTokens !== null
						? ` · Verified maximum: ${contextManagement.verifiedMaximumContextTokens.toLocaleString()} tokens`
						: ""}
				</p>
				{(contextManagement.growthCeilingContextTokens !== null ||
					contextManagement.memoryGrowthCeilingContextTokens !== null) && (
					<p className="mt-1">
						Growth ceiling:{" "}
						{(contextManagement.growthCeilingContextTokens ??
							contextManagement.memoryGrowthCeilingContextTokens)!.toLocaleString()}{" "}
						tokens
						{contextManagement.memoryGrowthCeilingContextTokens !== null
							? " (memory estimate)"
							: ""}
					</p>
				)}
				{contextManagement.memoryGrowthCeilingContextTokens !== null && (
					<p className="mt-1">
						{tr(
							"Memory availability is an estimate; native allocation can still fail.",
						)}
					</p>
				)}
			</div>
			<div className="grid gap-4 sm:grid-cols-2">
				{RUNTIME_LIMIT_FIELDS.map((field) => (
					<label key={field.key} className="block">
						<span className="text-sm font-semibold">{field.label}</span>
						<input
							type="number"
							min={field.minimum}
							max={field.maximum}
							step={1}
							value={runtimeLimits[field.key]}
							disabled={
								runtimeSettingsBusy ||
								(field.key === "maxContextTokens" &&
									runtimeLimits.contextMode === "automatic") ||
								(field.key === "maxOutputTokens" &&
									runtimeLimits.outputMode === "automatic")
							}
							onChange={(event) => onLimitChange(field.key, event.target.value)}
							className="console-input mt-2 h-11 w-full rounded-xl px-4 text-sm outline-none disabled:opacity-40"
						/>
						<span className="mt-1 block text-xs console-muted">
							{field.help} Range: {field.minimum.toLocaleString()}–
							{field.maximum.toLocaleString()}.
						</span>
					</label>
				))}
			</div>
			<div className="flex flex-wrap items-center justify-between gap-3">
				<p className="text-xs console-muted">
					{tr(
						"Changes are saved to this Orchestrator and do not call an external model API.",
					)}
				</p>
				<button
					type="button"
					onClick={onSave}
					disabled={!runtimeSettingsDirty || runtimeSettingsBusy}
					className="console-button-primary rounded-xl px-4 py-2.5 text-sm font-semibold disabled:opacity-40"
				>
					{runtimeSettingsBusy ? tr("Saving…") : "Save runtime settings"}
				</button>
			</div>
		</SurfaceCard>
	);
}

/** Displays bounded progress for an installation or model download. */
function ProgressPanel({
	title,
	stage,
	current,
	total,
}: {
	title: string;
	stage: string;
	current: number | null;
	total: number | null;
}) {
	const percent =
		current !== null && total !== null && total > 0
			? Math.round(Math.min(100, Math.max(0, (current / total) * 100)))
			: null;
	return (
		<div className="rounded-xl border border-cyan-900/60 bg-cyan-950/20 p-4">
			<div className="flex flex-wrap items-center justify-between gap-2 text-sm">
				<span className="font-semibold text-cyan-100">{title}</span>
				<span className="text-xs text-cyan-100/70">
					{percent === null ? "In progress" : `${percent}%`}
				</span>
			</div>
			<p className="mt-1 text-xs text-cyan-100/65">
				{stage}
				{current !== null &&
					total !== null &&
					total > 0 &&
					` · ${current} of ${total}`}
			</p>
			<div
				role="progressbar"
				aria-label={`${title}: ${stage}`}
				aria-valuemin={0}
				aria-valuemax={100}
				aria-valuenow={percent ?? undefined}
				className="mt-3 h-1.5 overflow-hidden rounded-full bg-white/10"
			>
				<div
					className={`h-full rounded-full bg-cyan-400 ${percent === null ? "w-1/3 animate-pulse" : ""}`}
					style={percent === null ? undefined : { width: `${percent}%` }}
				/>
			</div>
		</div>
	);
}
