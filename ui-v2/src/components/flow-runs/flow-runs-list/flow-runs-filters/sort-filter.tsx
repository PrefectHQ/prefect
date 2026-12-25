import {
	Select,
	SelectContent,
	SelectItem,
	SelectTrigger,
	SelectValue,
} from "@/components/ui/select";
import type { SortFilters } from "./sort-filter.constants";

type SortFilterProps = {
	defaultValue?: SortFilters;
	onSelect: (filter: SortFilters) => void;
	value: undefined | SortFilters;
};

export const SortFilter = ({
	defaultValue,
	value,
	onSelect,
}: SortFilterProps) => {
	return (
		<Select
			defaultValue={defaultValue}
			value={value}
			onValueChange={(value) => {
				if (
					value === "NAME_ASC" ||
					value === "NAME_DESC" ||
					value === "START_TIME_ASC" ||
					value === "START_TIME_DESC" ||
					value === "DURATION_DESC" ||
					value === "DURATION_ASC"
				)
					onSelect(value);
			}}
		>
			<SelectTrigger aria-label="Flow run sort order" className="w-full">
				<SelectValue placeholder="Sort by" />
			</SelectTrigger>
			<SelectContent>
				<SelectItem value="START_TIME_DESC">Newest to oldest</SelectItem>
				<SelectItem value="START_TIME_ASC">Oldest to newest</SelectItem>
				<SelectItem value="NAME_ASC">A to Z</SelectItem>
				<SelectItem value="NAME_DESC">Z to A</SelectItem>
				<SelectItem value="DURATION_DESC">Longest to shortest</SelectItem>
				<SelectItem value="DURATION_ASC">Shortest to longest</SelectItem>
			</SelectContent>
		</Select>
	);
};
