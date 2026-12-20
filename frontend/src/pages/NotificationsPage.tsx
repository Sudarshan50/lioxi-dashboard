import { Bell } from "lucide-react";

import Badge from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import GroupBadge from "@/components/ui/GroupBadge";
import Card from "@/components/ui/Card";
import EmptyState from "@/components/ui/EmptyState";
import Spinner from "@/components/ui/Spinner";
import { useAccounts, useIncubationTalk, useSetQuotaWatch } from "@/hooks/useAccounts";
import { usePortalReadOnly } from "@/context/ArchiveContext";
import { useNotifications } from "@/hooks/useNotifications";
import { formatRelative } from "@/lib/format";
import { toastError, toastSuccess } from "@/lib/toast";
import { Account } from "@/types";

function noticeTone(kind: string, status: string): "success" | "error" | "warning" | "info" {
  if (status !== "ok") return "error";
  if (kind === "quota_upgrade") return "warning";
  return "success";
}

function noticeLabel(kind: string, status: string): string {
  if (status !== "ok") return "failed";
  if (kind === "quota_upgrade") return "quota upgraded";
  return "upgraded";
}

export default function NotificationsPage() {
  const feed = useNotifications();
  const accounts = useAccounts();
  const items = feed.data?.items ?? [];
  const watched = (accounts.data ?? []).filter((account) => account.has_foundry);
  const incubating = (accounts.data ?? []).filter((account) => account.incubation);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="gradient-title text-2xl font-semibold tracking-tight">Notifications</h1>
        <p className="mt-1 text-sm text-gray-500">
          Watch a Foundry account and its TPM/RPM is raised in Azure when the subscription quota grows. Upgrade results are listed below.
        </p>
      </div>
      <Card className="space-y-3">
        <div>
          <p className="text-sm font-medium text-gray-100">Quota watch</p>
          <p className="text-xs text-gray-500">Turn this on for an account. The next sync raises any deployed model that Azure now allows more TPM or RPM for.</p>
        </div>
        {accounts.isLoading ? (
          <Spinner />
        ) : watched.length === 0 ? (
          <p className="text-sm text-gray-500">No Foundry accounts to watch yet.</p>
        ) : (
          <div className="space-y-2">
            {watched.map((account) => (
              <WatchRow key={account.id} account={account} />
            ))}
          </div>
        )}
      </Card>
      <Card className="space-y-3">
        <div>
          <p className="text-sm font-medium text-gray-100">Incubation chat</p>
          <p className="text-xs text-gray-500">
            These accounts keep a basic model talking so Azure can see usage. Invoke chat to send one call now. Quota upgrades are checked every 2 minutes and logged below.
          </p>
        </div>
        {accounts.isLoading ? (
          <Spinner />
        ) : incubating.length === 0 ? (
          <p className="text-sm text-gray-500">No accounts are under incubation.</p>
        ) : (
          <div className="space-y-2">
            {incubating.map((account) => (
              <IncubationRow key={account.id} account={account} />
            ))}
          </div>
        )}
      </Card>
      {feed.isLoading ? (
        <div className="flex justify-center py-16">
          <Spinner />
        </div>
      ) : items.length === 0 ? (
        <EmptyState
          icon={<Bell size={22} className="text-gray-500" />}
          title="No upgrades logged"
          description="When a watched account gets more Azure TPM or RPM, the Foundry deployment is raised and logged here."
        />
      ) : (
        <div className="space-y-3">
          {items.map((row) => (
            <Card key={row.id} className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <p className="truncate font-medium text-gray-100">{row.email || "No email"}</p>
                  {row.owner_tag && <Badge tone="info">{row.owner_tag}</Badge>}
                  <GroupBadge channel={row.new_api_name} />
                  <Badge tone={noticeTone(row.kind, row.status)}>{noticeLabel(row.kind, row.status)}</Badge>
                </div>
                <p className="text-sm text-gray-300">{row.detail}</p>
                <p className="truncate text-xs text-gray-500">
                  {[row.account_name, row.resource_name, row.new_api_name].filter(Boolean).join(" · ") || "—"}
                </p>
                {row.error && <p className="text-xs text-red-300">{row.error}</p>}
              </div>
              <p className="shrink-0 text-xs text-gray-500">{formatRelative(row.created_at)}</p>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
}

function IncubationRow({ account }: { account: Account }) {
  const readOnly = usePortalReadOnly();
  const talk = useIncubationTalk();

  async function invoke() {
    try {
      const result = await talk.mutateAsync(account.id);
      toastSuccess(result.detail || `Invoked ${result.model_name || "the incubation model"}.`);
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? "Could not invoke the incubation model.");
    }
  }

  return (
    <div className="flex items-center justify-between gap-3 rounded-xl border border-white/[0.05] bg-white/[0.02] px-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <p className="truncate text-sm font-medium text-gray-100">{account.name}</p>
          {account.owner_tag && <Badge tone="info">{account.owner_tag}</Badge>}
          <Badge tone="warning">Incubation</Badge>
          {account.banned && <Badge tone="error">Banned</Badge>}
        </div>
        <p className="truncate text-xs text-gray-500">{account.email || account.resource_name || "—"}</p>
      </div>
      {!readOnly && !account.banned && (
        <Button
          variant="secondary"
          className="shrink-0 px-3 py-1.5 text-xs"
          disabled={talk.isPending}
          isLoading={talk.isPending}
          onClick={() => void invoke()}
        >
          Invoke chat
        </Button>
      )}
    </div>
  );
}

function WatchRow({ account }: { account: Account }) {
  const readOnly = usePortalReadOnly();
  const watch = useSetQuotaWatch();
  const enabled = Boolean(account.quota_watch);

  async function toggle() {
    try {
      await watch.mutateAsync({ accountId: account.id, enabled: !enabled });
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? "Could not update quota watch.");
    }
  }

  return (
    <div className="flex items-center justify-between gap-3 rounded-xl border border-white/[0.05] bg-white/[0.02] px-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <p className="truncate text-sm font-medium text-gray-100">{account.name}</p>
          {account.owner_tag && <Badge tone="info">{account.owner_tag}</Badge>}
          {account.incubation && <Badge tone="warning">Incubation</Badge>}
          {account.banned && <Badge tone="error">Banned</Badge>}
        </div>
        <p className="truncate text-xs text-gray-500">{account.email || account.resource_name || "—"}</p>
      </div>
      {!readOnly && (
        <button
          type="button"
          role="switch"
          aria-label={`Watch ${account.name}`}
          aria-checked={enabled}
          disabled={watch.isPending || (Boolean(account.banned) && !enabled)}
          onClick={() => void toggle()}
          className="shrink-0 rounded-full p-0.5"
        >
          <span className={`relative block h-5 w-9 overflow-hidden rounded-full transition-colors ${enabled ? "bg-accent" : "bg-white/15"}`}>
            <span className={`absolute left-0.5 top-0.5 h-4 w-4 rounded-full bg-white transition-transform ${enabled ? "translate-x-4" : ""}`} />
          </span>
        </button>
      )}
    </div>
  );
}
