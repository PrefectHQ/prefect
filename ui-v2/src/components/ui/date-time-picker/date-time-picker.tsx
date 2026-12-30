import { CalendarIcon } from "@radix-ui/react-icons";
import { formatISO, parseISO } from "date-fns";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Calendar } from "@/components/ui/calendar";
import {
	Popover,
	PopoverContent,
	PopoverTrigger,
} from "@/components/ui/popover";
import { ScrollArea, ScrollBar } from "@/components/ui/scroll-area";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";
import { formatWithTimeFormat } from "@/utils/date";

const getInitialDate = (value: string | undefined) =>
	value ? parseISO(value) : undefined;

const DATE_TIME_FORMAT = "MM/dd/yyyy hh:mm aa";

const PLACEHOLDERS = {
	"12h": "MM/DD/YYYY hh:mm aa",
	"24h": "MM/DD/YYYY HH:mm",
} as const;

// 12-hour clock: 12, 11, ..., 1 plus an AM/PM column. 24-hour clock: 0-23.
const HOURS_12 = Array.from({ length: 12 }, (_, i) => 12 - i);
const HOURS_24 = Array.from({ length: 24 }, (_, i) => i);

export type DateTimePickerProps = {
	/** Expected as an ISO string */
	value: string | undefined;
	onValueChange: (value: string | undefined) => void;
	defaultMonth?: Date;
	/** Used for schema form */
	id?: string;
};

export function DateTimePicker({
	value,
	onValueChange,
	id,
	defaultMonth,
}: DateTimePickerProps) {
	const [date, setDate] = useState<Date | undefined>(getInitialDate(value));
	const { timeFormat } = useTimeFormat();
	const is24Hour = timeFormat === "24h";

	function handleDateChange(date: Date | undefined) {
		setDate(date);
		onValueChange(date ? formatISO(date) : undefined);
	}

	const hours = is24Hour ? HOURS_24 : HOURS_12;

	const isSelectedHour = (hour: number) =>
		date !== undefined &&
		(is24Hour ? date.getHours() === hour : date.getHours() % 12 === hour % 12);

	const handleTimeChange = (
		type: "hour" | "minute" | "ampm",
		value: string,
	) => {
		if (date) {
			const newDate = new Date(date);
			if (type === "hour" && is24Hour) {
				newDate.setHours(Number.parseInt(value, 10));
			} else if (type === "hour") {
				newDate.setHours(
					(Number.parseInt(value, 10) % 12) +
						(newDate.getHours() >= 12 ? 12 : 0),
				);
			} else if (type === "minute") {
				newDate.setMinutes(Number.parseInt(value, 10));
			} else if (type === "ampm") {
				const currentHours = newDate.getHours();
				newDate.setHours((currentHours % 12) + (value === "PM" ? 12 : 0));
			}

			handleDateChange(newDate);
		}
	};

	return (
		<Popover>
			<PopoverTrigger asChild>
				<Button
					variant="outline"
					className={cn(
						"w-full justify-start text-left font-normal bg-card dark:bg-background",
						!date && "text-muted-foreground",
					)}
					id={id}
				>
					<CalendarIcon className="mr-2 h-4 w-4" />
					{date ? (
						formatWithTimeFormat(date, DATE_TIME_FORMAT, timeFormat)
					) : (
						<span>{PLACEHOLDERS[timeFormat]}</span>
					)}
				</Button>
			</PopoverTrigger>
			<PopoverContent className="w-auto p-0" align="start">
				<div className="sm:flex">
					<Calendar
						mode="single"
						selected={date}
						onSelect={handleDateChange}
						defaultMonth={defaultMonth}
						autoFocus
					/>
					<div className="flex flex-col sm:flex-row sm:h-[300px] divide-y sm:divide-y-0 sm:divide-x">
						<ScrollArea className="w-64 sm:w-auto">
							<div className="flex sm:flex-col p-2">
								{hours.map((hour) => (
									<Button
										key={hour}
										size="icon"
										variant={isSelectedHour(hour) ? "default" : "ghost"}
										className="sm:w-full shrink-0 aspect-square"
										onClick={() => handleTimeChange("hour", hour.toString())}
									>
										{hour}
									</Button>
								))}
							</div>
							<ScrollBar orientation="horizontal" className="sm:hidden" />
						</ScrollArea>
						<ScrollArea className="w-64 sm:w-auto">
							<div className="flex sm:flex-col p-2">
								{Array.from({ length: 12 }, (_, i) => i * 5).map((minute) => (
									<Button
										key={minute}
										size="icon"
										variant={
											date && date.getMinutes() === minute ? "default" : "ghost"
										}
										className="sm:w-full shrink-0 aspect-square"
										onClick={() =>
											handleTimeChange("minute", minute.toString())
										}
									>
										{minute}
									</Button>
								))}
							</div>
							<ScrollBar orientation="horizontal" className="sm:hidden" />
						</ScrollArea>
						{!is24Hour && (
							<ScrollArea className="">
								<div className="flex sm:flex-col p-2">
									{["AM", "PM"].map((ampm) => (
										<Button
											key={ampm}
											size="icon"
											variant={
												date &&
												((ampm === "AM" && date.getHours() < 12) ||
													(ampm === "PM" && date.getHours() >= 12))
													? "default"
													: "ghost"
											}
											className="sm:w-full shrink-0 aspect-square"
											onClick={() => handleTimeChange("ampm", ampm)}
										>
											{ampm}
										</Button>
									))}
								</div>
							</ScrollArea>
						)}
					</div>
				</div>
			</PopoverContent>
		</Popover>
	);
}
