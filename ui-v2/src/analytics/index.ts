import * as amplitude from "@amplitude/analytics-browser";

const SESSION_STORAGE_KEY = "prefect-web-app-loaded";

function getAmplitudeApiKey(): string | undefined {
	return import.meta.env.VITE_AMPLITUDE_API_KEY;
}

export function isAmplitudeConfigured(): boolean {
	return Boolean(getAmplitudeApiKey());
}

export function initAmplitude(): boolean {
	const amplitudeApiKey = getAmplitudeApiKey();
	if (!amplitudeApiKey) {
		return false;
	}

	amplitude.init(amplitudeApiKey, {
		trackingOptions: {
			ipAddress: false,
			language: false,
			platform: false,
		},
		autocapture: false,
	});

	return true;
}

export type WebAppLoadedEventProperties = {
	environment: string;
	prefect_version: string;
};

export function trackWebAppLoaded(
	analyticsEnabled: boolean,
	properties: WebAppLoadedEventProperties,
): void {
	if (!getAmplitudeApiKey()) {
		return;
	}

	if (!analyticsEnabled) {
		return;
	}

	const alreadyTracked = sessionStorage.getItem(SESSION_STORAGE_KEY);
	if (alreadyTracked) {
		return;
	}

	amplitude.track("Web App Loaded", properties);
	sessionStorage.setItem(SESSION_STORAGE_KEY, "true");
}
