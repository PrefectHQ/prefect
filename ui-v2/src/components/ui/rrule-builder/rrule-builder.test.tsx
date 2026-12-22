import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { RRuleBuilder } from "./rrule-builder";

const initial = "DTSTART;TZID=UTC:20260301T093000\nRRULE:FREQ=DAILY";
function Controlled({ initialValue = initial }: { initialValue?: string }) {
	const [value, setValue] = useState(initialValue);
	return (
		<>
			<RRuleBuilder value={value} onChange={setValue} />
			<output>{value}</output>
		</>
	);
}

const timeSelect = (part: "hour" | "minute" | "AM/PM") =>
	screen.getByRole("combobox", { name: `Time (UTC) ${part}` });

describe("rrule-builder", () => {
	beforeEach(() => {
		Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
			configurable: true,
			value: vi.fn(),
		});
	});
	afterEach(() => {
		Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
	});
	it("switches to weekly and toggles weekday chips", async () => {
		const user = userEvent.setup();
		render(<Controlled />);
		fireEvent.keyDown(
			screen.getByRole("combobox", { name: "Recurrence unit" }),
			{
				key: "Enter",
			},
		);
		await user.click(screen.getByRole("option", { name: "week" }));
		expect(screen.getByRole("button", { name: "Monday" })).toHaveTextContent(
			/^M$/,
		);
		expect(screen.getByRole("button", { name: "Thursday" })).toHaveTextContent(
			/^T$/,
		);
		await user.click(screen.getByRole("button", { name: "Monday" }));
		expect(screen.getByRole("status")).toHaveTextContent("BYDAY=MO,SU");
		await user.click(screen.getByRole("button", { name: "Sunday" }));
		expect(screen.getByRole("status")).toHaveTextContent(
			"BYDAY=MO;BYHOUR=9;BYMINUTE=30;BYSECOND=0",
		);
	});
	it("edits end conditions", async () => {
		const user = userEvent.setup();
		render(<Controlled />);
		expect(
			screen.queryByRole("radio", { name: "After" }),
		).not.toBeInTheDocument();
		expect(screen.queryByLabelText("Occurrences")).not.toBeInTheDocument();
		await user.click(screen.getByRole("radio", { name: "On" }));
		fireEvent.change(screen.getByLabelText("End date"), {
			target: { value: "2026-12-31" },
		});
		expect(screen.getByRole("status")).toHaveTextContent(
			"UNTIL=20261231T235959Z",
		);
		await user.click(screen.getByRole("radio", { name: "Never" }));
		expect(screen.getByLabelText("End date")).toBeDisabled();
		expect(screen.getByRole("status")).not.toHaveTextContent("UNTIL=");
		expect(screen.getByRole("status")).not.toHaveTextContent("COUNT=");
	});
	it("can switch to weekly after clearing an active yearly day", async () => {
		const user = userEvent.setup();
		render(
			<Controlled
				initialValue={
					"DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=28"
				}
			/>,
		);
		fireEvent.change(screen.getByLabelText("Day of month"), {
			target: { value: "" },
		});
		expect(
			await screen.findByText("Enter a day between 1 and 31."),
		).toBeVisible();
		fireEvent.keyDown(
			screen.getByRole("combobox", { name: "Recurrence unit" }),
			{ key: "Enter" },
		);
		await user.click(screen.getByRole("option", { name: "week" }));
		expect(screen.getByRole("status")).toHaveTextContent("FREQ=WEEKLY");
		expect(screen.getByRole("status")).not.toHaveTextContent("BYMONTH");
		await waitFor(() =>
			expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
		);
	});
	it("shows a COUNT rule read-only instead of exposing count editing", () => {
		const onChange = vi.fn();
		render(
			<RRuleBuilder
				value={"DTSTART;TZID=UTC:20260301T093000\nRRULE:FREQ=DAILY;COUNT=5"}
				onChange={onChange}
			/>,
		);
		expect(
			screen.getByText("This rule uses COUNT, which Prefect doesn't support."),
		).toBeVisible();
		expect(screen.queryByRole("radiogroup")).not.toBeInTheDocument();
		expect(onChange).not.toHaveBeenCalled();
	});
	it("initializes yearly month and day from DTSTART instead of the monthly day", async () => {
		const user = userEvent.setup();
		render(
			<Controlled
				initialValue={
					"DTSTART;TZID=UTC:20260430T090000\nRRULE:FREQ=MONTHLY;BYMONTHDAY=31"
				}
			/>,
		);
		fireEvent.keyDown(
			screen.getByRole("combobox", { name: "Recurrence unit" }),
			{ key: "Enter" },
		);
		await user.click(screen.getByRole("option", { name: "year" }));
		expect(screen.getByRole("status")).toHaveTextContent(
			"FREQ=YEARLY;INTERVAL=1;BYMONTH=4;BYMONTHDAY=30",
		);
		expect(screen.queryByRole("alert")).not.toBeInTheDocument();
	});
	it("edits the local start and time together with the recurrence time", async () => {
		const user = userEvent.setup();
		render(<Controlled />);
		fireEvent.change(screen.getByLabelText("Start date"), {
			target: { value: "2026-04-02" },
		});
		expect(timeSelect("hour")).toHaveDisplayValue("09");
		expect(timeSelect("minute")).toHaveDisplayValue("30");
		expect(timeSelect("AM/PM")).toHaveDisplayValue("AM");
		await user.selectOptions(timeSelect("AM/PM"), "PM");
		await user.selectOptions(timeSelect("hour"), "04");
		await user.selectOptions(timeSelect("minute"), "45");
		expect(screen.getByRole("status")).toHaveTextContent(
			"DTSTART;TZID=UTC:20260402T164500",
		);
		expect(screen.getByRole("status")).toHaveTextContent(
			"BYHOUR=16;BYMINUTE=45;BYSECOND=0",
		);
	});
	describe("on a 24-hour clock", () => {
		let restoreLocalStorage: () => void;
		beforeEach(() => {
			restoreLocalStorage = mockInMemoryLocalStorage();
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify("24h"));
		});
		afterEach(() => {
			restoreLocalStorage();
		});
		it("edits the time without an AM/PM select", async () => {
			const user = userEvent.setup();
			render(
				<Controlled
					initialValue={"DTSTART;TZID=UTC:20260301T163000\nRRULE:FREQ=DAILY"}
				/>,
			);
			expect(timeSelect("hour")).toHaveDisplayValue("16");
			expect(timeSelect("minute")).toHaveDisplayValue("30");
			expect(
				screen.queryByRole("combobox", { name: "Time (UTC) AM/PM" }),
			).not.toBeInTheDocument();
			await user.selectOptions(timeSelect("hour"), "07");
			await user.selectOptions(timeSelect("minute"), "05");
			expect(screen.getByRole("status")).toHaveTextContent(
				"DTSTART;TZID=UTC:20260301T070500",
			);
			expect(screen.getByRole("status")).toHaveTextContent(
				"BYHOUR=7;BYMINUTE=5;BYSECOND=0",
			);
		});
	});
	it("keeps empty rules empty until edited", () => {
		const onChange = vi.fn();
		render(<RRuleBuilder value="" onChange={onChange} />);
		expect(screen.getByText("No recurrence rule")).toBeVisible();
		expect(onChange).not.toHaveBeenCalled();
	});
	it("keeps unsupported rules read-only and collapsed until Show rule is clicked", async () => {
		const onChange = vi.fn();
		const user = userEvent.setup();
		render(<RRuleBuilder value="RRULE:FREQ=HOURLY" onChange={onChange} />);
		expect(screen.getByText("every hour")).toBeVisible();
		expect(
			screen.getByText("This schedule can only be edited in code."),
		).toBeVisible();
		const docsLink = screen.getByRole("link", {
			name: "Learn how to define RRule schedules",
		});
		expect(docsLink).toHaveAttribute(
			"href",
			"https://www.prefect.io/docs/v3/concepts/schedules#rrule",
		);
		expect(docsLink).toHaveAttribute("target", "_blank");
		expect(docsLink).toHaveAttribute("rel", "noopener noreferrer");
		expect(
			screen.getByText(
				"The builder requires one DTSTART and one RRULE, without additional rules or dates.",
			),
		).toBeVisible();
		expect(screen.queryByText("RRULE:FREQ=HOURLY")).not.toBeInTheDocument();
		const toggle = screen.getByRole("button", { name: "Show rule" });
		expect(toggle).toHaveAttribute("aria-expanded", "false");
		await user.click(toggle);
		expect(toggle).toHaveAttribute("aria-expanded", "true");
		expect(screen.getByText("RRULE:FREQ=HOURLY")).toBeVisible();
		await user.click(toggle);
		expect(screen.queryByText("RRULE:FREQ=HOURLY")).not.toBeInTheDocument();
		expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
		expect(onChange).not.toHaveBeenCalled();
	});
	it.each([initial, "RRULE:FREQ=HOURLY"])(
		"has no raw editing controls for %s",
		(value) => {
			render(<RRuleBuilder value={value} onChange={vi.fn()} />);
			expect(
				screen.queryByRole("button", { name: "Edit raw rule" }),
			).not.toBeInTheDocument();
			expect(
				screen.queryByRole("button", { name: "Use builder" }),
			).not.toBeInTheDocument();
			expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
		},
	);
	it.each(["", "0", "1.5"])(
		"shows a friendly interval error for %s without emitting it",
		async (value) => {
			const onChange = vi.fn();
			render(<RRuleBuilder value={initial} onChange={onChange} />);
			fireEvent.change(screen.getByLabelText("Repeat every"), {
				target: { value },
			});
			const message = await screen.findByRole("alert");
			expect(message).toBeVisible();
			expect(message).toHaveTextContent("Enter a whole number of 1 or more.");
			expect(message).toHaveClass("basis-full");
			expect(message.parentElement).toContainElement(
				screen.getByRole("combobox", { name: "Recurrence unit" }),
			);
			expect(screen.getByLabelText("Repeat every")).toHaveAttribute(
				"aria-invalid",
				"true",
			);
			expect(screen.getByLabelText("Repeat every")).toHaveAttribute(
				"aria-describedby",
				expect.stringContaining(message.id),
			);
			expect(onChange).not.toHaveBeenCalled();
			fireEvent.change(screen.getByLabelText("Repeat every"), {
				target: { value: "2" },
			});
			await waitFor(() =>
				expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
			);
			expect(onChange).toHaveBeenCalledWith(
				expect.stringContaining("INTERVAL=2"),
			);
		},
	);
	it("renders empty and invalid rules without losing their raw text", () => {
		render(<RRuleBuilder value="not a rule" onChange={vi.fn()} />);
		expect(screen.getAllByText("not a rule").length).toBeGreaterThan(0);
	});
	it("pluralizes recurrence units and removes the separate frequency label", () => {
		render(<Controlled />);
		expect(
			screen.getByRole("combobox", { name: "Recurrence unit" }),
		).toHaveTextContent("day");
		fireEvent.change(screen.getByLabelText("Repeat every"), {
			target: { value: "2" },
		});
		expect(
			screen.getByRole("combobox", { name: "Recurrence unit" }),
		).toHaveTextContent("days");
		expect(screen.queryByText("Frequency")).not.toBeInTheDocument();
	});
	it("offers start-derived monthly choices while preserving an existing ordinal", async () => {
		const user = userEvent.setup();
		render(
			<Controlled
				initialValue={
					"DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=MONTHLY;BYDAY=FR;BYSETPOS=-1"
				}
			/>,
		);
		const choice = screen.getByRole("combobox", { name: "Monthly recurrence" });
		expect(choice).toHaveTextContent("Monthly on the last Friday");
		fireEvent.keyDown(choice, { key: "Enter" });
		expect(
			screen.getByRole("option", { name: "Monthly on day 19" }),
		).toBeVisible();
		await user.click(
			screen.getByRole("option", { name: "Monthly on the third Thursday" }),
		);
		expect(screen.getByRole("status")).toHaveTextContent("BYDAY=TH;BYSETPOS=3");
		fireEvent.keyDown(
			screen.getByRole("combobox", { name: "Monthly recurrence" }),
			{ key: "Enter" },
		);
		await user.click(screen.getByRole("option", { name: "Monthly on day 19" }));
		expect(screen.getByRole("status")).toHaveTextContent("BYMONTHDAY=19");
	});
	it.each([
		["BYMONTHDAY=19", "2026-12-20", "Monthly on day 20", "BYMONTHDAY=20"],
		[
			"BYDAY=TH;BYSETPOS=3",
			"2026-12-20",
			"Monthly on the third Sunday",
			"BYDAY=SU;BYSETPOS=3",
		],
		["BYMONTHDAY=31", "2026-12-20", "Monthly on day 31", "BYMONTHDAY=31"],
		[
			"BYDAY=FR;BYSETPOS=-1",
			"2026-12-20",
			"Monthly on the last Friday",
			"BYDAY=FR;BYSETPOS=-1",
		],
	])(
		"syncs only start-matching monthly settings for %s",
		(pattern, start, label, emitted) => {
			render(
				<Controlled
					initialValue={`DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=MONTHLY;${pattern}`}
				/>,
			);
			fireEvent.change(screen.getByLabelText("Start date"), {
				target: { value: start },
			});
			expect(
				screen.getByRole("combobox", { name: "Monthly recurrence" }),
			).toHaveTextContent(label);
			expect(screen.getByRole("status")).toHaveTextContent(emitted);
		},
	);
	it("follows matching last-week monthly rules when the start changes", () => {
		render(
			<Controlled
				initialValue={
					"DTSTART;TZID=UTC:20261126T090000\nRRULE:FREQ=MONTHLY;BYDAY=TH;BYSETPOS=-1"
				}
			/>,
		);
		fireEvent.change(screen.getByLabelText("Start date"), {
			target: { value: "2026-12-27" },
		});
		expect(
			screen.getByRole("combobox", { name: "Monthly recurrence" }),
		).toHaveTextContent("Monthly on the last Sunday");
		expect(screen.getByRole("status")).toHaveTextContent(
			"BYDAY=SU;BYSETPOS=-1",
		);
	});
	it.each([
		["BYMONTHDAY=19", "BYMONTHDAY=20"],
		["BYDAY=TH;BYSETPOS=3", "BYDAY=SU;BYSETPOS=3"],
		["BYMONTHDAY=31", "BYMONTHDAY=31"],
		["BYDAY=FR;BYSETPOS=-1", "BYDAY=FR;BYSETPOS=-1"],
	])(
		"preserves monthly start derivation through a cleared start for %s",
		async (pattern, emitted) => {
			render(
				<Controlled
					initialValue={`DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=MONTHLY;${pattern}`}
				/>,
			);
			fireEvent.change(screen.getByLabelText("Start date"), {
				target: { value: "" },
			});
			expect(
				await screen.findByText("Enter a valid start date."),
			).toBeVisible();
			expect(screen.getByRole("status")).toHaveTextContent(
				"DTSTART;TZID=UTC:20261119T090000",
			);
			fireEvent.change(screen.getByLabelText("Start date"), {
				target: { value: "2026-12-20" },
			});
			expect(screen.getByRole("status")).toHaveTextContent(
				"DTSTART;TZID=UTC:20261220T090000",
			);
			expect(screen.getByRole("status")).toHaveTextContent(emitted);
			await waitFor(() =>
				expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
			);
		},
	);
	it("shows an annual summary and follows start-date edits for matching rules", () => {
		render(
			<Controlled
				initialValue={
					"DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=19"
				}
			/>,
		);
		expect(screen.getByText("Annually on November 19")).toBeVisible();
		fireEvent.change(screen.getByLabelText("Start date"), {
			target: { value: "2026-12-20" },
		});
		expect(screen.getByText("Annually on December 20")).toBeVisible();
		expect(screen.getByRole("status")).toHaveTextContent(
			"BYMONTH=12;BYMONTHDAY=20",
		);
	});
	it("keeps nonmatching annual month and day editable without changing the rule", () => {
		const onChange = vi.fn();
		render(
			<RRuleBuilder
				value={
					"DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29"
				}
				onChange={onChange}
			/>,
		);
		expect(screen.getByLabelText("Month of year")).toHaveValue(2);
		expect(screen.getByLabelText("Day of month")).toHaveValue(29);
		expect(onChange).not.toHaveBeenCalled();
	});
	it.each([
		[
			"YEARLY;BYMONTH=11;BYMONTHDAY=19",
			"BYMONTH=12;BYMONTHDAY=20",
			"BYMONTH=1;BYMONTHDAY=21",
		],
		[
			"YEARLY;BYMONTH=2;BYMONTHDAY=28",
			"BYMONTH=2;BYMONTHDAY=28",
			"BYMONTH=2;BYMONTHDAY=28",
		],
		["WEEKLY;BYDAY=TH", "BYDAY=SU", "BYDAY=TH"],
		["WEEKLY;BYDAY=MO", "BYDAY=MO", "BYDAY=MO"],
		["WEEKLY;BYDAY=MO,TH", "BYDAY=MO,TH", "BYDAY=MO,TH"],
		[
			"MONTHLY;BYDAY=TH;BYSETPOS=3",
			"BYDAY=SU;BYSETPOS=3",
			"BYDAY=TH;BYSETPOS=3",
		],
	])(
		"retains start derivation across successive cleared starts for %s",
		async (rule, december, january) => {
			render(
				<Controlled
					initialValue={`DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=${rule}`}
				/>,
			);
			for (const [date, pattern] of [
				["2026-12-20", december],
				["2027-01-21", january],
			]) {
				const previous = screen.getByRole("status").textContent;
				fireEvent.change(screen.getByLabelText("Start date"), {
					target: { value: "" },
				});
				expect(
					await screen.findByText("Enter a valid start date."),
				).toBeVisible();
				expect(screen.getByRole("status").textContent).toBe(previous);
				fireEvent.change(screen.getByLabelText("Start date"), {
					target: { value: date },
				});
				expect(screen.getByRole("status")).toHaveTextContent(pattern);
				expect(screen.getByRole("status")).toHaveTextContent(
					`DTSTART;TZID=UTC:${date.replaceAll("-", "")}T090000`,
				);
				await waitFor(() =>
					expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
				);
			}
		},
	);
	const transitionRules = [
		"DAILY",
		"WEEKLY;BYDAY=MO,WE",
		"MONTHLY;BYMONTHDAY=31",
		"YEARLY;BYMONTH=2;BYMONTHDAY=28",
	];
	it.each(
		transitionRules.flatMap((from) =>
			(["day", "week", "month", "year"] as const)
				.filter((_, index) => index !== transitionRules.indexOf(from))
				.flatMap((to) =>
					[false, true].map((cleared) => ({ from, to, cleared })),
				),
		),
	)(
		"initializes $to fields from DTSTART when leaving $from (cleared=$cleared)",
		async ({ from, to, cleared }) => {
			const user = userEvent.setup();
			render(
				<Controlled
					initialValue={`DTSTART;TZID=UTC:20261119T090000\nRRULE:FREQ=${from}`}
				/>,
			);
			fireEvent.change(screen.getByLabelText("Start date"), {
				target: { value: "2026-12-20" },
			});
			if (cleared)
				fireEvent.change(screen.getByLabelText("Start date"), {
					target: { value: "" },
				});
			fireEvent.keyDown(
				screen.getByRole("combobox", { name: "Recurrence unit" }),
				{ key: "Enter" },
			);
			await user.click(screen.getByRole("option", { name: to }));
			if (cleared) {
				expect(screen.getByRole("status")).toHaveTextContent(
					`FREQ=${from.split(";")[0]}`,
				);
				fireEvent.change(screen.getByLabelText("Start date"), {
					target: { value: "2027-01-21" },
				});
			}
			const output = screen.getByRole("status");
			const frequency = {
				day: "DAILY",
				week: "WEEKLY",
				month: "MONTHLY",
				year: "YEARLY",
			}[to];
			expect(output).toHaveTextContent(`FREQ=${frequency}`);
			if (to === "week")
				expect(output).toHaveTextContent(cleared ? "BYDAY=TH" : "BYDAY=SU");
			if (to === "year")
				expect(output).toHaveTextContent(
					cleared ? "BYMONTH=1;BYMONTHDAY=21" : "BYMONTH=12;BYMONTHDAY=20",
				);
			if (to === "month") {
				expect(output).toHaveTextContent(
					cleared ? "BYMONTHDAY=21" : "BYMONTHDAY=20",
				);
				fireEvent.keyDown(
					screen.getByRole("combobox", { name: "Monthly recurrence" }),
					{ key: "Enter" },
				);
				await user.click(
					screen.getByRole("option", {
						name: cleared
							? "Monthly on the third Thursday"
							: "Monthly on the third Sunday",
					}),
				);
				expect(output).toHaveTextContent(
					cleared ? "BYDAY=TH;BYSETPOS=3" : "BYDAY=SU;BYSETPOS=3",
				);
			}
			await waitFor(() =>
				expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
			);
		},
	);
});
