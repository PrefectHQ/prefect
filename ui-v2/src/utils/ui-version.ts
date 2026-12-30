export type UiVersion = "v1" | "v2";

export type LocationLike = {
	pathname: string;
	search?: string;
	hash?: string;
};

export function normalizeBasePath(basePath?: string | null): string {
	if (!basePath || basePath === "/") {
		return "/";
	}

	const trimmedBasePath = basePath.replace(/^\/+|\/+$/g, "");
	return trimmedBasePath ? `/${trimmedBasePath}` : "/";
}

export function stripV2BasePath(basePath?: string | null): string {
	const normalizedBasePath = normalizeBasePath(basePath);
	if (normalizedBasePath === "/v2") {
		return "/";
	}
	if (normalizedBasePath.endsWith("/v2")) {
		return normalizedBasePath.slice(0, -3) || "/";
	}
	return normalizedBasePath;
}

export function getUiPathPrefix(
	pathname: string,
	currentBasePath?: string | null,
): string {
	const normalizedCurrentBasePath = normalizeBasePath(currentBasePath);
	if (normalizedCurrentBasePath === "/") {
		return "";
	}

	const normalizedPathname = normalizeBasePath(pathname);
	let lastMatchingIndex = -1;
	let searchIndex = 0;

	while (searchIndex < normalizedPathname.length) {
		const index = normalizedPathname.indexOf(
			normalizedCurrentBasePath,
			searchIndex,
		);
		if (index === -1) {
			break;
		}

		const nextCharacter =
			normalizedPathname[index + normalizedCurrentBasePath.length];
		if (nextCharacter === undefined || nextCharacter === "/") {
			lastMatchingIndex = index;
		}

		searchIndex = index + 1;
	}

	return lastMatchingIndex === -1
		? ""
		: normalizedPathname.slice(0, lastMatchingIndex);
}

export function resolveVisibleUiBasePath(args: {
	configuredBasePath?: string | null;
	location: LocationLike;
	currentBasePath?: string | null;
}): string {
	const normalizedConfiguredBasePath = normalizeBasePath(
		args.configuredBasePath,
	);
	const prefix = getUiPathPrefix(
		args.location.pathname || "/",
		args.currentBasePath ?? args.configuredBasePath,
	);

	if (!prefix) {
		return normalizedConfiguredBasePath;
	}

	if (normalizedConfiguredBasePath === "/") {
		return prefix;
	}

	return `${prefix}${normalizedConfiguredBasePath}`;
}
