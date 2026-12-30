import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { LogOut } from "lucide-react";
import { buildGetSettingsQuery } from "@/api/admin";
import { useAuthSafe } from "@/auth";
import { Button } from "@/components/ui/button";
import { PrefectLogo } from "@/components/ui/prefect-logo";
import {
	Sidebar,
	SidebarContent,
	SidebarFooter,
	SidebarGroup,
	SidebarHeader,
	SidebarMenu,
	SidebarMenuButton,
	SidebarMenuItem,
	useSidebar,
} from "@/components/ui/sidebar";

export function AppSidebar() {
	const auth = useAuthSafe();
	const navigate = useNavigate();
	const { setOpenMobile } = useSidebar();
	const closeMobileNav = () => setOpenMobile(false);

	const handleLogout = () => {
		auth?.logout();
		void navigate({ to: "/login" });
	};

	const authRequired = auth?.authRequired ?? false;

	const { data: settings } = useQuery(buildGetSettingsQuery());
	const showPromotionalContent = (() => {
		const server = (settings as Record<string, unknown> | undefined)?.server as
			| Record<string, unknown>
			| undefined;
		const ui = server?.ui as Record<string, unknown> | undefined;
		return (ui?.show_promotional_content as boolean | undefined) ?? true;
	})();
	return (
		<Sidebar>
			<SidebarHeader>
				<PrefectLogo />
			</SidebarHeader>
			<SidebarContent>
				<SidebarGroup>
					<SidebarMenu>
						<SidebarMenuItem>
							<Link to="/dashboard" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Dashboard</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/runs" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Runs</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/flows" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Flows</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/deployments" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Deployments</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/work-pools" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Work Pools</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/blocks" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Blocks</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/variables" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Variables</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/automations" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Automations</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/events" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Event Feed</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
						<SidebarMenuItem>
							<Link to="/concurrency-limits" onClick={closeMobileNav}>
								{({ isActive }) => (
									<SidebarMenuButton asChild isActive={isActive}>
										<span>Concurrency</span>
									</SidebarMenuButton>
								)}
							</Link>
						</SidebarMenuItem>
					</SidebarMenu>
				</SidebarGroup>
			</SidebarContent>
			<SidebarFooter>
				<SidebarMenu>
					{showPromotionalContent && (
						<>
							<SidebarMenuItem>
								<a
									href="https://prefect.io/cloud-vs-oss?utm_source=oss&utm_medium=oss&utm_campaign=oss&utm_term=none&utm_content=none"
									target="_blank"
									rel="noreferrer"
								>
									<SidebarMenuButton asChild>
										<div className="flex items-center justify-between">
											<span>Ready to scale?</span>
											<Button size="sm">Upgrade</Button>
										</div>
									</SidebarMenuButton>
								</a>
							</SidebarMenuItem>
							<SidebarMenuItem>
								<SidebarMenuButton asChild>
									<span>Join the community</span>
								</SidebarMenuButton>
							</SidebarMenuItem>
						</>
					)}
					<SidebarMenuItem>
						<Link to="/settings" onClick={closeMobileNav}>
							{({ isActive }) => (
								<SidebarMenuButton asChild isActive={isActive}>
									<span>Settings</span>
								</SidebarMenuButton>
							)}
						</Link>
					</SidebarMenuItem>
					{authRequired && (
						<SidebarMenuItem>
							<SidebarMenuButton onClick={handleLogout}>
								<LogOut className="h-4 w-4" />
								<span>Logout</span>
							</SidebarMenuButton>
						</SidebarMenuItem>
					)}
				</SidebarMenu>
			</SidebarFooter>
		</Sidebar>
	);
}
