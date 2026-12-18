import clsx from "clsx";
import { Archive, Bell, BellRing, Cloud, Cpu, Inbox, LayoutDashboard, LogOut, Rocket, ShieldBan, Sparkles, X } from "lucide-react";
import { NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { useAuth } from "@/context/AuthContext";
import { usePortalArchive } from "@/context/ArchiveContext";
import apiClient from "@/lib/apiClient";
import { presentArchive } from "@/lib/portalArchive";
import { PendingListResponse } from "@/types";

import SystemStatsPanel from "./SystemStatsPanel";

const navItems = [
  { to: "/", label: "Overview", icon: LayoutDashboard },
  { to: "/accounts", label: "Accounts", icon: Cloud },
  { to: "/deploy", label: "Deploy K3", icon: Rocket },
  { to: "/deploy-gpt", label: "Deploy GPT", icon: Sparkles },
  { to: "/pending", label: "Pending", icon: Inbox },
  { to: "/ban", label: "Ban", icon: ShieldBan },
  { to: "/models", label: "Models", icon: Cpu },
  { to: "/alerts", label: "Alerts", icon: BellRing },
  { to: "/notifications", label: "Notifications", icon: Bell },
];

interface SidebarProps {
  isOpen: boolean;
  onClose: () => void;
}

export default function Sidebar({ isOpen, onClose }: SidebarProps) {
  const { logout } = useAuth();
  const { label: archiveLabel, setArchive } = usePortalArchive();
  const archives = useQuery({
    queryKey: ["portal-archives"],
    queryFn: async () => (await apiClient.get<{ label: string }[]>("/api/archives")).data,
  });
  const pending = useQuery({
    queryKey: ["pending-submits"],
    queryFn: async () => (await apiClient.get<PendingListResponse>("/api/pending")).data,
    refetchInterval: 30_000,
  });
  const failedCount = pending.data?.failed_count ?? 0;
  const waitingCount = pending.data?.pending_count ?? 0;

  return (
    <>
      {isOpen && (
        <div className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm lg:hidden" onClick={onClose} aria-hidden="true" />
      )}
      <aside
        className={clsx(
          "fixed inset-y-0 left-0 z-50 flex w-64 shrink-0 flex-col border-r border-white/[0.06] bg-surface-raised/70 px-4 py-6 backdrop-blur-xl transition-transform duration-200 lg:static lg:translate-x-0",
          isOpen ? "translate-x-0" : "-translate-x-full"
        )}
      >
        <div className="mb-8 flex items-center justify-between px-2">
          <div className="flex items-center gap-2.5">
            <img src="/sb-ai-icon.svg" alt="" className="h-9 w-9 rounded-xl shadow-glow" />
            <div>
              <p className="gradient-title text-sm font-semibold leading-tight tracking-tight">SB-AI</p>
              <p className="text-[11px] leading-tight text-gray-500">Command center</p>
            </div>
          </div>
          <button onClick={onClose} className="rounded-md p-1 text-gray-400 hover:bg-surface-border hover:text-gray-100 lg:hidden">
            <X size={18} />
          </button>
        </div>
        <nav className="flex flex-1 flex-col gap-1.5">
          {navItems.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              end={to === "/"}
              onClick={onClose}
              className={({ isActive }) =>
                clsx(
                  "group relative flex items-center gap-3 rounded-xl px-3 py-2 text-sm font-medium transition-all duration-150",
                  isActive
                    ? "bg-accent/15 text-teal-200 shadow-[inset_0_0_0_1px_rgba(20,184,166,0.35)]"
                    : "text-gray-400 hover:bg-white/[0.04] hover:text-gray-100"
                )
              }
            >
              {({ isActive }) => (
                <>
                  {isActive && (
                    <span className="absolute left-0 top-1/2 h-5 w-0.5 -translate-y-1/2 rounded-full bg-accent-gradient" />
                  )}
                  <Icon size={17} className={clsx("transition-transform duration-150 group-hover:scale-110", isActive && "text-teal-300")} />
                  <span className="flex-1">{label}</span>
                  {to === "/pending" && (failedCount > 0 || waitingCount > 0) && (
                    <span
                      className={clsx(
                        "min-w-[1.25rem] rounded-full px-1.5 py-0.5 text-center text-[10px] font-semibold",
                        failedCount > 0 ? "bg-red-500/20 text-red-300" : "bg-accent/20 text-teal-200"
                      )}
                    >
                      {failedCount > 0 ? failedCount : waitingCount}
                    </span>
                  )}
                </>
              )}
            </NavLink>
          ))}
        </nav>
        {(archives.data?.length ?? 0) > 0 && (
          <div className="mb-3 flex flex-col gap-2">
            {archives.data?.map((archive) => {
              const selected = archiveLabel === archive.label;
              const { code, period } = presentArchive(archive.label);
              return (
                <button
                  key={archive.label}
                  type="button"
                  aria-pressed={selected}
                  onClick={() => {
                    setArchive(selected ? null : archive.label);
                    onClose();
                  }}
                  className={clsx(
                    "group relative w-full overflow-hidden rounded-2xl p-px text-left transition duration-200 hover:-translate-y-px",
                    selected ? "shadow-glow" : "shadow-[0_10px_28px_-18px_rgba(0,0,0,0.9)]"
                  )}
                >
                  <span
                    className={clsx(
                      "absolute inset-0 transition-opacity duration-200",
                      selected
                        ? "bg-accent-gradient opacity-100"
                        : "bg-gradient-to-br from-white/20 via-white/[0.06] to-transparent opacity-80 group-hover:opacity-100"
                    )}
                  />
                  <span
                    className={clsx(
                      "relative flex items-center gap-3 rounded-[15px] px-2.5 py-2.5",
                      selected ? "bg-[#07141c]/90" : "bg-[#0c1822]"
                    )}
                  >
                    <span className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-accent-gradient text-white shadow-btn-glow">
                      <Archive size={16} strokeWidth={2.25} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-1.5">
                        <span className="text-[10px] font-semibold uppercase tracking-[0.18em] text-gray-500">Archive</span>
                        {selected && (
                          <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.85)]" />
                        )}
                        <span
                          className={clsx(
                            "ml-auto rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide",
                            selected ? "bg-white/10 text-teal-100" : "text-gray-500 group-hover:text-gray-200"
                          )}
                        >
                          {selected ? "On" : "Open"}
                        </span>
                      </span>
                      <span className="mt-0.5 block text-sm font-semibold tracking-tight text-gray-50">{code}</span>
                      {period && <span className="block text-[11px] leading-4 text-gray-400">{period}</span>}
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        )}
        <SystemStatsPanel />
        <button
          onClick={logout}
          className="flex items-center gap-3 rounded-xl px-3 py-2 text-sm font-medium text-gray-400 transition-colors hover:bg-white/[0.04] hover:text-gray-100"
        >
          <LogOut size={17} />
          Log out
        </button>
      </aside>
    </>
  );
}
