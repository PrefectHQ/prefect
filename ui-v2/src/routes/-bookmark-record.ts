import { z } from "zod";

// Vue encoded JSON before passing it to the router, adding one extra URL encoding layer.
export const bookmarkRecord = z.preprocess(
	(value) => {
		if (typeof value !== "string") return value;
		try {
			const parsed: unknown = JSON.parse(decodeURIComponent(value));
			return parsed;
		} catch {
			return value;
		}
	},
	z.record(z.string(), z.unknown()),
);
