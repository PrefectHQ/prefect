import type { Meta, StoryObj } from "@storybook/react";
import { useState } from "react";
import {
	getTimeFormatPreference,
	setTimeFormatPreference,
} from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { TimeInput, type TimeInputProps } from "./time-input";

function Controlled({ value: initialValue, ...props }: TimeInputProps) {
	const [value, setValue] = useState(initialValue);
	return (
		<div className="flex flex-col gap-2 p-4">
			<TimeInput {...props} value={value} onValueChange={setValue} />
			<output className="text-sm text-muted-foreground">
				Value: {value || "(not set)"}
			</output>
		</div>
	);
}

/**
 * `TimeInput` reads the clock from the saved preference, so each story saves
 * the one it shows before rendering and puts the previous one back afterwards.
 */
const withTimeFormat = (timeFormat: TimeFormat) => () => {
	const previous = getTimeFormatPreference();
	setTimeFormatPreference(timeFormat);
	return () => setTimeFormatPreference(previous);
};

const meta = {
	title: "UI/TimeInput",
	component: TimeInput,
	args: { label: "From", value: "13:30", onValueChange: () => {} },
	render: (args) => <Controlled {...args} />,
} satisfies Meta<typeof TimeInput>;

export default meta;
type Story = StoryObj<typeof meta>;

export const TwelveHour: Story = {
	beforeEach: withTimeFormat("12h"),
};

export const TwentyFourHour: Story = {
	beforeEach: withTimeFormat("24h"),
};

export const Empty: Story = {
	args: { value: "" },
	beforeEach: withTimeFormat("12h"),
};
