import { useEffect, useState } from "react";

/**
 * Keep a query's last error visible until a retry succeeds.
 */
export function useRetainedQueryError<T>(
	currentError: T | undefined,
	isSuccess: boolean,
): T | undefined {
	const [retainedError, setRetainedError] = useState<T>();

	useEffect(() => {
		if (currentError !== undefined) {
			setRetainedError(currentError);
		} else if (isSuccess) {
			setRetainedError(undefined);
		}
	}, [currentError, isSuccess]);

	return currentError ?? (isSuccess ? undefined : retainedError);
}
