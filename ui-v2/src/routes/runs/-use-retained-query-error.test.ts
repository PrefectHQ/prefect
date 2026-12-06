import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useRetainedQueryError } from "./-use-retained-query-error";

type HookProps = {
	currentError: Error | undefined;
	isSuccess: boolean;
};

describe("useRetainedQueryError", () => {
	it("keeps the last error visible while a retry is fetching and clears it on success", () => {
		const error: Error | undefined = new Error("Request failed");
		const initialProps: HookProps = { currentError: error, isSuccess: false };
		const { result, rerender } = renderHook(
			({ currentError, isSuccess }) =>
				useRetainedQueryError(currentError, isSuccess),
			{ initialProps },
		);

		expect(result.current).toBe(error);

		act(() => {
			rerender({ currentError: undefined, isSuccess: false });
		});

		expect(result.current).toBe(error);

		act(() => {
			rerender({ currentError: undefined, isSuccess: true });
		});

		expect(result.current).toBeUndefined();
	});

	it("keeps the last error visible while a retry is paused", () => {
		const error: Error | undefined = new Error("Request failed");
		const initialProps: HookProps = { currentError: error, isSuccess: false };
		const { result, rerender } = renderHook(
			({ currentError, isSuccess }) =>
				useRetainedQueryError(currentError, isSuccess),
			{ initialProps },
		);

		act(() => {
			rerender({ currentError: undefined, isSuccess: false });
		});

		expect(result.current).toBe(error);
	});

	it("uses a new error after a retry fails", () => {
		const firstError: Error | undefined = new Error("First failure");
		const nextError = new Error("Second failure");
		const initialProps: HookProps = {
			currentError: firstError,
			isSuccess: false,
		};
		const { result, rerender } = renderHook(
			({ currentError, isSuccess }) =>
				useRetainedQueryError(currentError, isSuccess),
			{ initialProps },
		);

		act(() => {
			rerender({ currentError: undefined, isSuccess: false });
		});
		expect(result.current).toBe(firstError);

		act(() => {
			rerender({ currentError: nextError, isSuccess: false });
		});

		expect(result.current).toBe(nextError);
	});
});
