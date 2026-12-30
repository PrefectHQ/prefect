import { z } from "zod";

// Vue encoded JSON before passing it to the router, adding one extra URL encoding layer.
export const bookmarkRecord = z.preprocess(
	(value) => {
		if (typeof value !== "string") return value;
		try {
			return JSON.parse(decodeURIComponent(value)) as unknown;
		} catch {
			return value;
		}
	},
	z.record(z.string(), z.unknown()),
);
