import type { ComponentProps } from "react";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";

const HOURS_24 = Array.from({ length: 24 }, (_, i) => i);
// Clock order for a 12-hour clock: 12 (midnight or noon), then 1 through 11.
const HOURS_12 = [12, ...Array.from({ length: 11 }, (_, i) => i + 1)];
const MINUTES = Array.from({ length: 60 }, (_, i) => i);
const PERIODS = ["AM", "PM"] as const;

const pad = (value: number) => String(value).padStart(2, "0");

function parseTime(value: string): { hours?: number; minutes?: number } {
	const [hours, minutes] = value.split(":").map((part) => Number(part));
	if (!value || Number.isNaN(hours) || Number.isNaN(minutes)) {
		return {};
	}
	return { hours, minutes };
}

function TimePartSelect({
	className,
	children,
	...props
}: ComponentProps<"select">) {
	return (
		<select
			className={cn(
				"h-9 rounded-md border border-input bg-card dark:bg-background dark:[color-scheme:dark] px-2 text-sm tabular-nums shadow-xs transition-colors focus-visible:outline-hidden focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50",
				className,
			)}
			{...props}
		>
			<option value="" disabled hidden>
				--
			</option>
			{children}
		</select>
	);
}

export type TimeInputProps = {
	/** Time of day as a 24-hour `HH:mm` string, or `""` when not set */
	value: string;
	onValueChange: (value: string) => void;
	/** Prefix for the accessible names, e.g. "From" gives "From hour" */
	label: string;
};

/**
 * Hour and minute selects that follow the user's 12/24-hour clock
 * preference. `<input type="time">` can't be used here: browsers pick its
 * clock from the browser locale, so it could disagree with the rest of the UI.
 */
export function TimeInput({ value, onValueChange, label }: TimeInputProps) {
	const { timeFormat } = useTimeFormat();
	const is24Hour = timeFormat === "24h";
	const { hours, minutes } = parseTime(value);
	const isPm = hours !== undefined && hours >= 12;

	const emit = (nextHours: number, nextMinutes: number) =>
		onValueChange(`${pad(nextHours)}:${pad(nextMinutes)}`);

	let hourValue = "";
	if (hours !== undefined) {
		hourValue = String(is24Hour ? hours : hours % 12 || 12);
	}

	let periodValue = "";
	if (hours !== undefined) {
		periodValue = isPm ? "PM" : "AM";
	}

	function handleHourChange(next: string) {
		const hour = Number(next);
		emit(is24Hour ? hour : (hour % 12) + (isPm ? 12 : 0), minutes ?? 0);
	}

	function handlePeriodChange(next: string) {
		emit(((hours ?? 0) % 12) + (next === "PM" ? 12 : 0), minutes ?? 0);
	}

	return (
		<fieldset aria-label={`${label} time`} className="flex items-center gap-1">
			<TimePartSelect
				aria-label={`${label} hour`}
				value={hourValue}
				onChange={(event) => handleHourChange(event.target.value)}
			>
				{(is24Hour ? HOURS_24 : HOURS_12).map((hour) => (
					<option key={hour} value={hour}>
						{pad(hour)}
					</option>
				))}
			</TimePartSelect>
			<span aria-hidden="true">:</span>
			<TimePartSelect
				aria-label={`${label} minute`}
				value={minutes === undefined ? "" : String(minutes)}
				onChange={(event) => emit(hours ?? 0, Number(event.target.value))}
			>
				{MINUTES.map((minute) => (
					<option key={minute} value={minute}>
						{pad(minute)}
					</option>
				))}
			</TimePartSelect>
			{!is24Hour && (
				<TimePartSelect
					aria-label={`${label} AM/PM`}
					value={periodValue}
					onChange={(event) => handlePeriodChange(event.target.value)}
				>
					{PERIODS.map((period) => (
						<option key={period} value={period}>
							{period}
						</option>
					))}
				</TimePartSelect>
			)}
		</fieldset>
	);
}
