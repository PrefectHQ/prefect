import { useMemo, useState } from "react";
import { DataTable } from "@/components/ui/data-table";
import { SearchInput } from "@/components/ui/input";
import { createColumnHelper, useTable } from "@/lib/tanstack-table";

export type TableRow = Record<string, unknown>;

export type DetailTableProps = {
	rows: TableRow[];
};

const columnHelper = createColumnHelper<Record<string, string>>();

export const DetailTable = ({ rows: tableRows }: DetailTableProps) => {
	const rows = tableRows as Record<string, string>[];
	const headers = useMemo(
		() => [...new Set(rows.flatMap((row) => Object.keys(row)))],
		[rows],
	);
	const [input, setInput] = useState<string>("");

	const columns = useMemo(
		() =>
			headers.map((header, index) =>
				columnHelper.display({
					id: `column-${index}`,
					header: () => header,
					cell: ({ row }) => {
						const value = Object.prototype.propertyIsEnumerable.call(
							row.original,
							header,
						)
							? String(row.original[header] ?? "")
							: "";
						return (
							<span className="truncate block" title={value}>
								{value}
							</span>
						);
					},
				}),
			),
		[headers],
	);

	const filteredRows = useMemo(() => {
		if (!input) return rows;
		return rows.filter((row) =>
			Object.values(row).some((value) =>
				String(value).toLowerCase().includes(input.toLowerCase()),
			),
		);
	}, [input, rows]);

	const table = useTable({
		data: filteredRows,
		columns,
		initialState: { pagination: { pageIndex: 0, pageSize: 10 } },
	});

	return (
		<div data-testid="table-display" className="mt-4">
			<div className="flex flex-row justify-end items-center mb-2">
				<SearchInput
					placeholder="Search"
					value={input}
					onChange={(e) => setInput(e.target.value)}
				/>
			</div>
			<DataTable table={table} />
		</div>
	);
};
