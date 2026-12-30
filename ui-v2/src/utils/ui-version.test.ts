import { describe, expect, it } from "vitest";
import {
	getUiPathPrefix,
	normalizeBasePath,
	resolveVisibleUiBasePath,
	stripV2BasePath,
} from "./ui-version";

describe("ui-version utils", () => {
	it("normalizes router base paths", () => {
		expect(normalizeBasePath("")).toBe("/");
		expect(normalizeBasePath("/v2/")).toBe("/v2");
		expect(normalizeBasePath("prefect/v2")).toBe("/prefect/v2");
	});

	it("derives the settings base path from the app base path", () => {
		expect(stripV2BasePath("/v2")).toBe("/");
		expect(stripV2BasePath("/prefect/v2")).toBe("/prefect");
		expect(stripV2BasePath("/prefect")).toBe("/prefect");
	});

	it("preserves proxy prefixes when resolving visible UI base paths", () => {
		expect(getUiPathPrefix("/proxy/prefect/v2/settings", "/prefect/v2")).toBe(
			"/proxy",
		);
		expect(getUiPathPrefix("/company/v2/prefect/v2/settings", "/v2")).toBe(
			"/company/v2/prefect",
		);
		expect(
			resolveVisibleUiBasePath({
				configuredBasePath: "/prefect",
				currentBasePath: "/prefect/v2",
				location: {
					pathname: "/proxy/prefect/v2/settings",
				},
			}),
		).toBe("/proxy/prefect");
		expect(
			resolveVisibleUiBasePath({
				configuredBasePath: "/v2",
				currentBasePath: "/v2",
				location: {
					pathname: "/company/v2/prefect/v2/settings",
				},
			}),
		).toBe("/company/v2/prefect/v2");
	});
});
