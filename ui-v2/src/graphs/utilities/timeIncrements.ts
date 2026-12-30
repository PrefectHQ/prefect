import type { FormatDateFns } from "@/graphs/models/guides";
import type { RunGraphTimeFormat } from "@/graphs/models/RunGraph";

/**
 * `Intl.DateTimeFormat` options for the given clock. Uses `hourCycle: "h23"`
 * rather than `hour12: false`: with `hour12: false` some locales (including
 * en-US in Chromium and Node) resolve to "h24" and show midnight as `24:05`.
 */
function getHourCycleOptions(
	timeFormat: RunGraphTimeFormat,
): Pick<Intl.DateTimeFormatOptions, "hour12" | "hourCycle"> {
	return timeFormat === "24h" ? { hourCycle: "h23" } : { hour12: true };
}

function formatDate(date: Date): string {
	const currentLocale = navigator.language;
	return new Intl.DateTimeFormat(currentLocale, { dateStyle: "short" }).format(
		date,
	);
}

/**
 * The guide label formatters for the given clock.
 */
export function getFormatDateFns(
	timeFormat: RunGraphTimeFormat,
): FormatDateFns {
	const hourCycleOptions = getHourCycleOptions(timeFormat);

	function formatDateBySeconds(date: Date): string {
		return date.toLocaleTimeString(undefined, hourCycleOptions);
	}

	function formatDateByMinutes(date: Date): string {
		const currentLocale = navigator.language;
		return new Intl.DateTimeFormat(currentLocale, {
			timeStyle: "short",
			...hourCycleOptions,
		}).format(date);
	}

	function formatByMinutesWithDates(date: Date): string {
		if (date.getHours() === 0 && date.getMinutes() === 0) {
			return `${formatDate(date)}\n${formatDateByMinutes(date)}`;
		}

		return formatDateByMinutes(date);
	}

	return {
		timeBySeconds: formatDateBySeconds,
		timeByMinutesWithDates: formatByMinutesWithDates,
		date: formatDate,
	};
}

export const labelFormats = {
	seconds: "seconds",
	minutes: "minutes",
	date: "date",
};

const getRoundedAnchor = {
	day: (date: Date): number => {
		const dateCopy = new Date(date.getTime());
		dateCopy.setHours(0, 0, 0, 0);
		return dateCopy.getTime();
	},
	week: (date: Date): number => {
		const dateCopy = new Date(date.getTime());
		dateCopy.setHours(0, 0, 0, 0);
		dateCopy.setDate(date.getDate() - date.getDay() + 1);
		return dateCopy.getTime();
	},
};

export const timeLengths = {
	second: 1000,
	minute: 1000 * 60,
	hour: 1000 * 60 * 60,
	day: 1000 * 60 * 60 * 24,
	week: 1000 * 60 * 60 * 24 * 7,
};

export type TimeIncrement = {
	ceiling: number;
	increment: number;
	labelFormat: string;
	getAnchor?: (date: Date) => number;
};

export const timeIncrements: TimeIncrement[] = [
	{
		ceiling: timeLengths.second * 4,
		increment: timeLengths.second,
		labelFormat: labelFormats.seconds,
	},
	{
		ceiling: timeLengths.second * 8,
		increment: timeLengths.second * 5,
		labelFormat: labelFormats.seconds,
	},
	{
		ceiling: timeLengths.second * 13,
		increment: timeLengths.second * 10,
		labelFormat: labelFormats.seconds,
	},
	{
		ceiling: timeLengths.second * 20,
		increment: timeLengths.second * 15,
		labelFormat: labelFormats.seconds,
	},
	{
		ceiling: timeLengths.second * 45,
		increment: timeLengths.second * 30,
		labelFormat: labelFormats.seconds,
	},
	{
		ceiling: timeLengths.minute * 4,
		increment: timeLengths.minute,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.minute * 8,
		increment: timeLengths.minute * 5,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.minute * 13,
		increment: timeLengths.minute * 10,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.minute * 28,
		increment: timeLengths.minute * 15,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.hour * 1.24,
		increment: timeLengths.minute * 30,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.hour * 3,
		increment: timeLengths.hour,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.hour * 8,
		increment: timeLengths.hour * 2,
		getAnchor: getRoundedAnchor.day,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.hour * 13,
		increment: timeLengths.hour * 6,
		getAnchor: getRoundedAnchor.day,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.hour * 22,
		increment: timeLengths.hour * 12,
		getAnchor: getRoundedAnchor.day,
		labelFormat: labelFormats.minutes,
	},
	{
		ceiling: timeLengths.day * 4,
		increment: timeLengths.day,
		getAnchor: getRoundedAnchor.day,
		labelFormat: labelFormats.date,
	},
	{
		ceiling: timeLengths.week * 2,
		increment: timeLengths.week,
		getAnchor: getRoundedAnchor.week,
		labelFormat: labelFormats.date,
	},
	{
		ceiling: Number.POSITIVE_INFINITY,
		increment: timeLengths.week * 4,
		labelFormat: labelFormats.date,
	},
];
