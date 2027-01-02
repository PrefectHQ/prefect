import { describe, expect, it } from "vitest";
import { getRectangleStyles } from "./bar";

describe("getRectangleStyles", () => {
	const style = {
		width: 100,
		height: 12,
		radius: 6,
		background: "#fff",
	};

	it("places a right-only cap at the rectangle end", () => {
		expect(
			getRectangleStyles({
				...style,
				capLeft: false,
				capRight: true,
			}),
		).toEqual({
			width: 94,
			x: 0,
			rightX: 94,
			visible: true,
		});
	});

	it("keeps the right cap aligned when both caps are visible", () => {
		expect(
			getRectangleStyles({
				...style,
				capLeft: true,
				capRight: true,
			}),
		).toEqual({
			width: 88,
			x: 6,
			rightX: 94,
			visible: true,
		});
	});
});
