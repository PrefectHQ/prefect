import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useRetainedQueryError } from "./-use-retained-query-error";

type HookProps = {
	currentError: Error | undefined;
	isFetching: boolean;
};

describe("useRetainedQueryError", () => {
	it("keeps the last error visible while a retry is fetching and clears it on success", () => {
		const error: Error | undefined = new Error("Request failed");
		const initialProps: HookProps = { currentError: error, isFetching: false };
		const { result, rerender } = renderHook(
			({ currentError, isFetching }) =>
				useRetainedQueryError(currentError, isFetching),
			{ initialProps },
		);

		expect(result.current).toBe(error);

		act(() => {
			rerender({ currentError: undefined, isFetching: true });
		});

		expect(result.current).toBe(error);

		act(() => {
			rerender({ currentError: undefined, isFetching: false });
		});

		expect(result.current).toBeUndefined();
	});

	it("uses a new error after a retry fails", () => {
		const firstError: Error | undefined = new Error("First failure");
		const nextError = new Error("Second failure");
		const initialProps: HookProps = {
			currentError: firstError,
			isFetching: false,
		};
		const { result, rerender } = renderHook(
			({ currentError, isFetching }) =>
				useRetainedQueryError(currentError, isFetching),
			{ initialProps },
		);

		act(() => {
			rerender({ currentError: undefined, isFetching: true });
		});
		expect(result.current).toBe(firstError);

		act(() => {
			rerender({ currentError: nextError, isFetching: false });
		});

		expect(result.current).toBe(nextError);
	});
});
