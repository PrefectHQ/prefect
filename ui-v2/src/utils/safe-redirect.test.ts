import { describe, expect, it } from "vitest";
import { isSafeRedirectPath, loginDestination } from "./safe-redirect";

describe("isSafeRedirectPath", () => {
	it.each([
		"/dashboard",
		"/flows?x=1",
		"/flow-runs/flow-run/abc?tab=Logs#top",
		"/flows/%2F%2Fevil.example",
		"/",
	])("accepts same-origin path %j", (value) => {
		expect(isSafeRedirectPath(value)).toBe(true);
	});

	it.each([
		"https://evil.example/phish",
		"http://evil.example",
		"//evil.example/phish",
		"/\\evil.example",
		"\\\\evil.example",
		"/\t/evil.example",
		"/\n/evil.example",
		"javascript:alert(1)",
		"data:text/html,hi",
		"dashboard",
		" /dashboard",
		"",
		"//[",
		"/\\[",
		"//evil.example:99999",
		"//redirect-check-a.invalid/phish",
		"//redirect-check-b.invalid/phish",
		"/\\redirect-check-a.invalid/phish",
		"/\t/redirect-check-b.invalid/phish",
	])("rejects %j", (value) => {
		expect(isSafeRedirectPath(value)).toBe(false);
	});
});

it("keeps the custom run query separate from the path", () => {
	const to = "/deployments/deployment/abc/run";
	const parameters = { message: "legacy bookmark & 50%", count: 37 };
	const query = new URLSearchParams({ parameters: JSON.stringify(parameters) });
	expect(loginDestination(`${to}?${query.toString()}`)).toEqual({
		to,
		search: { parameters },
	});
	expect(loginDestination("/a/..//other.example")).toEqual({
		to: "/dashboard",
	});
});

it("keeps the exact text of V1 filters", () => {
	expect(loginDestination("/flows?flows.nameLike=1.0&page=2")).toEqual({
		to: "/flows",
		search: { "flows.nameLike": "1.0", page: 2 },
	});
});
