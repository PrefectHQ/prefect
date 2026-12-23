import { formatDistanceToNow, isValid, parseISO } from "date-fns";
import {
	Tooltip,
	TooltipContent,
	TooltipProvider,
	TooltipTrigger,
} from "@/components/ui/tooltip";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";
import { formatWithTimeFormat } from "@/utils/date";

type FormattedDateProps = {
	date: string | Date | null | undefined;
	format?: "relative" | "absolute" | "both" | "timestamp";
	showTooltip?: boolean;
	className?: string;
};

export const FormattedDate = ({
	date,
	format: formatType = "relative",
	showTooltip = true,
	className,
}: FormattedDateProps) => {
	// Subscribe to the clock preference so absolute times update when it changes
	const { timeFormat } = useTimeFormat();

	// Handle null/undefined dates
	if (!date) {
		return (
			<span className={cn("text-muted-foreground", className)}>Never</span>
		);
	}

	// Parse the date
	let parsedDate: Date;
	try {
		parsedDate = typeof date === "string" ? parseISO(date) : date;
		if (!isValid(parsedDate)) {
			return (
				<span className={cn("text-muted-foreground", className)}>
					Invalid date
				</span>
			);
		}
	} catch {
		return (
			<span className={cn("text-muted-foreground", className)}>
				Invalid date
			</span>
		);
	}

	// Format the date based on the type
	const getFormattedText = () => {
		switch (formatType) {
			case "relative":
				return formatDistanceToNow(parsedDate, { addSuffix: true });
			case "absolute":
				return formatWithTimeFormat(
					parsedDate,
					"MMM d, yyyy 'at' h:mm a",
					timeFormat,
				);
			case "timestamp":
				return formatWithTimeFormat(
					parsedDate,
					"yyyy/MM/dd hh:mm:ss a",
					timeFormat,
				);
			case "both":
				return formatDistanceToNow(parsedDate, { addSuffix: true });
			default:
				return formatDistanceToNow(parsedDate, { addSuffix: true });
		}
	};

	const formattedText = getFormattedText();
	const absoluteText = formatWithTimeFormat(
		parsedDate,
		"MMMM d, yyyy 'at' h:mm:ss a",
		timeFormat,
	);
	const rawIsoString = typeof date === "string" ? date : date.toISOString();

	const dateElement = <span className={className}>{formattedText}</span>;

	// Show tooltip for relative, both, or absolute dates when explicitly requested
	if (
		showTooltip &&
		(formatType === "relative" ||
			formatType === "both" ||
			formatType === "absolute")
	) {
		const tooltipContent =
			formatType === "absolute" ? rawIsoString : absoluteText;
		return (
			<TooltipProvider>
				<Tooltip>
					<TooltipTrigger asChild>{dateElement}</TooltipTrigger>
					<TooltipContent>
						<p>{tooltipContent}</p>
					</TooltipContent>
				</Tooltip>
			</TooltipProvider>
		);
	}

	return dateElement;
};
