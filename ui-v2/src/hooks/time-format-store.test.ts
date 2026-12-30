import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import {
	afterEach,
	beforeEach,
	describe,
	expect,
	type MockInstance,
	test,
	vi,
} from "vitest";
import {
	clearUnsavedTimeFormatPreference,
	getTimeFormatPreference,
	setTimeFormatPreference,
	TIME_FORMAT_STORAGE_KEY,
} from "./time-format-store";

describe("getTimeFormatPreference", () => {
	let getItem: MockInstance<Storage["getItem"]>;

	beforeEach(() => {
		getItem = vi.spyOn(localStorage, "getItem");
	});

	test("defaults to a 12-hour clock", () => {
		getItem.mockReturnValue(null);

		expect(getTimeFormatPreference()).toBe("12h");
	});

	test("reads the saved preference", () => {
		getItem.mockReturnValue('"24h"');

		expect(getTimeFormatPreference()).toBe("24h");
		expect(getItem).toHaveBeenCalledWith(TIME_FORMAT_STORAGE_KEY);
	});

	test("falls back to a 12-hour clock when localStorage throws", () => {
		getItem.mockImplementation(() => {
			throw new DOMException("denied", "SecurityError");
		});

		expect(getTimeFormatPreference()).toBe("12h");
	});

	test.each(['"36h"', "not json", "24", '{"value":"24h"}', "null"])(
		"falls back to a 12-hour clock for invalid value %s",
		(value) => {
			getItem.mockReturnValue(value);

			expect(getTimeFormatPreference()).toBe("12h");
		},
	);
});

describe("setTimeFormatPreference", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
	});

	afterEach(() => {
		restoreLocalStorage();
		vi.restoreAllMocks();
		clearUnsavedTimeFormatPreference();
	});

	test("saves the preference so it can be read back", () => {
		setTimeFormatPreference("24h");

		expect(localStorage.getItem(TIME_FORMAT_STORAGE_KEY)).toBe('"24h"');
		expect(getTimeFormatPreference()).toBe("24h");
	});

	test("keeps the preference for this session when localStorage is full", () => {
		vi.spyOn(localStorage, "setItem").mockImplementation(() => {
			throw new DOMException("full", "QuotaExceededError");
		});

		expect(() => setTimeFormatPreference("24h")).not.toThrow();
		expect(getTimeFormatPreference()).toBe("24h");
	});

	test("uses the saved value again once localStorage can be written", () => {
		vi.spyOn(localStorage, "setItem").mockImplementationOnce(() => {
			throw new DOMException("denied", "SecurityError");
		});
		setTimeFormatPreference("24h");
		setTimeFormatPreference("12h");

		expect(getTimeFormatPreference()).toBe("12h");
		expect(localStorage.getItem(TIME_FORMAT_STORAGE_KEY)).toBe('"12h"');
	});
});
