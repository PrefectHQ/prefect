import { expect, isAuthRequired, test, waitForServerHealth } from "../fixtures";

const TEST_CREDENTIALS = "admin:secret";

test.describe("Auth Smoke Test", () => {
	test.beforeAll(async ({ apiClient }) => {
		await waitForServerHealth(apiClient);
	});

	for (const param of ["redirectTo", "redirect"]) {
		test(`should complete the full login flow with ${param} when auth is enabled`, async ({
			page,
		}) => {
			const authRequired = await isAuthRequired();
			test.skip(!authRequired, "Auth is not enabled on this server");

			// Navigate directly to login page with redirect parameter
			const bookmark = encodeURIComponent("/flows?name=demo#saved-view");
			await page.goto(`/login?${param}=${bookmark}`);

			// Verify login form is visible by checking for the password input
			await expect(page.getByPlaceholder("admin:pass")).toBeVisible();

			// Enter credentials
			await page.getByPlaceholder("admin:pass").fill(TEST_CREDENTIALS);

			// Submit the form
			await page.getByRole("button", { name: /login/i }).click();

			// Verify redirect to flows after successful login
			await expect(page).toHaveURL(
				(url) =>
					url.pathname === "/flows" &&
					url.searchParams.get("name") === "demo" &&
					url.hash === "#saved-view" &&
					url.searchParams.has("limit"),
			);
		});
	}
});
