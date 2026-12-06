import { useEffect, useState } from "react";

/**
 * Keep a query's last error visible while a retry is fetching without data.
 */
export function useRetainedQueryError<T>(
	currentError: T | undefined,
	isFetching: boolean,
): T | undefined {
	const [retainedError, setRetainedError] = useState<T>();

	useEffect(() => {
		if (currentError !== undefined) {
			setRetainedError(currentError);
		} else if (!isFetching) {
			setRetainedError(undefined);
		}
	}, [currentError, isFetching]);

	return currentError ?? (isFetching ? retainedError : undefined);
}
