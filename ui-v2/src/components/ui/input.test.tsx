import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";

import { SearchInput } from "./input";

describe("SearchInput", () => {
	it("calls onChange once with the final value after the debounce", async () => {
		const calls: string[] = [];

		function Parent() {
			const [value, setValue] = useState("");
			return (
				<SearchInput
					placeholder="search"
					value={value}
					onChange={(e) => {
						calls.push(e.target.value);
						setValue(e.target.value);
					}}
				/>
			);
		}

		render(<Parent />);
		const user = userEvent.setup({ delay: 300 });
		await user.type(screen.getByPlaceholderText("search"), "ab");

		await act(async () => {
			await new Promise((resolve) => setTimeout(resolve, 500));
		});

		expect(calls).toEqual(["a", "ab"]);
	});

	it("does not replay a keystroke's event when the onChange prop changes", async () => {
		const calls: string[] = [];

		function Parent() {
			const [value, setValue] = useState("");
			const [renders, setRenders] = useState(0);
			return (
				<>
					<button type="button" onClick={() => setRenders((n) => n + 1)}>
						rerender {renders}
					</button>
					<SearchInput
						placeholder="search"
						value={value}
						// A new function identity on every render, like the flows
						// search handler built from the column filter state.
						onChange={(e) => {
							calls.push(e.target.value);
							setValue(e.target.value);
							setRenders((n) => n + 1);
						}}
					/>
				</>
			);
		}

		render(<Parent />);
		const user = userEvent.setup({ delay: 300 });
		await user.type(screen.getByPlaceholderText("search"), "ab");

		await act(async () => {
			await new Promise((resolve) => setTimeout(resolve, 500));
		});

		expect(calls).toEqual(["a", "ab"]);
	});
});
