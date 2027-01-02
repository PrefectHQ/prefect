import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useColorMode } from "../src/hooks/use-color-mode";

describe("shared DOM test setup cleanup", () => {
	it("starts with a clean document.body and active React act environment from previous test files", () => {
		expect(document.body.className).toBe("");
		expect(document.body.attributes).toHaveLength(0);
		expect(
			(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT,
		).toBe(true);
	});

	it("applies color mode class and body attributes during a test", () => {
		renderHook(() => useColorMode());
		document.body.setAttribute("data-scroll-locked", "1");
		document.body.style.setProperty("--state-failed-600", "#ee2fee");
		document.body.style.pointerEvents = "none";

		expect(document.body.classList.contains("color-mode-default")).toBe(true);
		expect(document.body.getAttribute("data-scroll-locked")).toBe("1");
	});

	it("restores document.body to a clean state for subsequent tests", () => {
		expect(document.body.classList.contains("color-mode-default")).toBe(false);
		expect(document.body.className).toBe("");
		expect(document.body.getAttribute("data-scroll-locked")).toBeNull();
		expect(document.body.style.pointerEvents).toBe("");
		expect(document.body.style.getPropertyValue("--state-failed-600")).toBe("");
		expect(document.body.attributes).toHaveLength(0);
	});
});
