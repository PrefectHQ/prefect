import { act, renderHook } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
	clearUnsavedTimeFormatPreference,
	getTimeFormatPreference,
	TIME_FORMAT_STORAGE_KEY,
} from "./time-format-store";
import { useTimeFormat } from "./use-time-format";

describe("useTimeFormat", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
	});

	afterEach(() => {
		restoreLocalStorage();
		vi.restoreAllMocks();
		clearUnsavedTimeFormatPreference();
	});

	it("defaults to a 12-hour clock", () => {
		const { result } = renderHook(() => useTimeFormat());
		expect(result.current.timeFormat).toBe("12h");
		expect(result.current.timeFormats).toEqual(["12h", "24h"]);
	});

	it("persists the time format in localStorage", () => {
		const { result } = renderHook(() => useTimeFormat());
		act(() => {
			result.current.setTimeFormat("24h");
		});
		expect(result.current.timeFormat).toBe("24h");
		expect(vi.spyOn(localStorage, "setItem")).toHaveBeenCalledWith(
			TIME_FORMAT_STORAGE_KEY,
			'"24h"',
		);
	});

	it("saves a value the date formatting utilities can read", () => {
		const { result } = renderHook(() => useTimeFormat());
		act(() => {
			result.current.setTimeFormat("24h");
		});
		expect(getTimeFormatPreference()).toBe("24h");
	});

	it("restores the time format from localStorage on mount", () => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, '"24h"');
		const { result } = renderHook(() => useTimeFormat());
		expect(result.current.timeFormat).toBe("24h");
	});

	it("falls back to a 12-hour clock for a corrupted stored value", () => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, '"twenty-four"');
		const { result } = renderHook(() => useTimeFormat());
		expect(result.current.timeFormat).toBe("12h");
	});

	it("does not write to localStorage just by reading the preference", () => {
		renderHook(() => useTimeFormat());
		expect(vi.spyOn(localStorage, "setItem")).not.toHaveBeenCalled();
	});

	it("updates every component using the hook in the same tab", () => {
		const first = renderHook(() => useTimeFormat());
		const second = renderHook(() => useTimeFormat());

		act(() => {
			first.result.current.setTimeFormat("24h");
		});

		expect(first.result.current.timeFormat).toBe("24h");
		expect(second.result.current.timeFormat).toBe("24h");
	});

	it("picks up changes made in another tab", () => {
		const { result } = renderHook(() => useTimeFormat());

		act(() => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, '"24h"');
			window.dispatchEvent(
				new StorageEvent("storage", {
					key: TIME_FORMAT_STORAGE_KEY,
					newValue: '"24h"',
				}),
			);
		});

		expect(result.current.timeFormat).toBe("24h");
	});

	it("supports functional updates", () => {
		const { result } = renderHook(() => useTimeFormat());

		act(() => {
			result.current.setTimeFormat((previous) =>
				previous === "12h" ? "24h" : "12h",
			);
		});

		expect(result.current.timeFormat).toBe("24h");
	});

	it("still switches the clock when localStorage cannot be written", () => {
		vi.spyOn(localStorage, "setItem").mockImplementation(() => {
			throw new DOMException("full", "QuotaExceededError");
		});
		const { result } = renderHook(() => useTimeFormat());

		act(() => {
			result.current.setTimeFormat("24h");
		});

		expect(result.current.timeFormat).toBe("24h");
	});

	it("removes its event listeners on unmount", () => {
		const addEventListener = vi.spyOn(window, "addEventListener");
		const removeEventListener = vi.spyOn(window, "removeEventListener");
		const { unmount } = renderHook(() => useTimeFormat());

		const added = addEventListener.mock.calls.map(([type]) => type);
		unmount();
		const removed = removeEventListener.mock.calls.map(([type]) => type);

		expect(added).toContain("storage");
		expect(removed).toEqual(expect.arrayContaining(added));
	});
});
