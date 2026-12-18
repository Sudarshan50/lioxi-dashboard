import { Archive, Menu } from "lucide-react";
import { useState } from "react";
import { Outlet } from "react-router-dom";

import { usePortalArchive } from "@/context/ArchiveContext";
import { presentArchive } from "@/lib/portalArchive";
import { useO1NewApiAuth } from "@/hooks/useKimiDeploy";

import Sidebar from "./Sidebar";

export default function AppLayout() {
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const o1Auth = useO1NewApiAuth();
  const tokenExpired = Boolean(o1Auth.data?.auth_expired);
  const { label: archiveLabel, setArchive } = usePortalArchive();
  const archive = archiveLabel ? presentArchive(archiveLabel) : null;

  return (
    <div className="app-aurora flex h-screen bg-surface">
      <Sidebar isOpen={isSidebarOpen} onClose={() => setIsSidebarOpen(false)} />
      <div className="flex min-w-0 flex-1 flex-col">
        {archive && (
          <div className="sticky top-0 z-40 border-b border-white/[0.06] bg-surface-raised/80 backdrop-blur-xl">
            <div className="flex items-center justify-between gap-3 px-4 py-2.5 sm:px-6 lg:px-10">
              <div className="flex min-w-0 items-center gap-3">
                <span className="grid h-8 w-8 shrink-0 place-items-center rounded-lg bg-accent-gradient text-white shadow-glow-sm">
                  <Archive size={14} strokeWidth={2.25} />
                </span>
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-gray-100">
                    <span className="text-teal-200">{archive.code}</span>
                    {archive.period && <span className="text-gray-500"> · {archive.period}</span>}
                  </p>
                  <p className="truncate text-[11px] text-gray-500">Read-only archive. Account holders stay as they were.</p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setArchive(null)}
                className="shrink-0 rounded-full border border-white/10 bg-white/[0.04] px-3 py-1.5 text-xs font-medium text-gray-200 transition-colors hover:bg-white/[0.08]"
              >
                Live portal
              </button>
            </div>
          </div>
        )}
        {tokenExpired && (
          <div
            role="alert"
            className="sticky top-0 z-50 animate-token-flash border-b border-red-400/50 bg-red-600/90 px-4 py-2.5 text-center text-sm font-semibold tracking-wide text-white shadow-glow"
          >
            O1 portal token expired
          </div>
        )}
        <header className="flex items-center gap-3 border-b border-white/[0.06] bg-surface-raised/70 px-4 py-3 backdrop-blur-xl lg:hidden">
          <button
            onClick={() => setIsSidebarOpen(true)}
            className="rounded-md p-1.5 text-gray-300 hover:bg-surface-border hover:text-gray-100"
            aria-label="Open menu"
          >
            <Menu size={20} />
          </button>
          <img src="/sb-ai-icon.svg" alt="" className="h-7 w-7 rounded-lg shadow-glow-sm" />
          <p className="gradient-title text-sm font-semibold tracking-tight">SB-AI</p>
        </header>
        <main className="min-w-0 flex-1 overflow-y-auto px-4 py-6 sm:px-6 lg:px-10 lg:py-8">
          <div className="mx-auto w-full max-w-7xl animate-fade-up">
            <Outlet />
          </div>
        </main>
      </div>
    </div>
  );
}
