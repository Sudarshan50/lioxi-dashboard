import { Cloud, Layers, Pencil, Plus, RefreshCw, Rocket, Search, Trash2, Upload, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import AccountCard from "@/components/accounts/AccountCard";
import AddAccountModal from "@/components/accounts/AddAccountModal";
import BulkUploadAccountsModal from "@/components/accounts/BulkUploadAccountsModal";
import GroupFormModal from "@/components/accounts/GroupFormModal";
import Badge from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import Card from "@/components/ui/Card";
import EmptyState from "@/components/ui/EmptyState";
import OwnerChips from "@/components/ui/OwnerChips";
import Select from "@/components/ui/Select";
import Spinner from "@/components/ui/Spinner";
import { usePortalReadOnly } from "@/context/ArchiveContext";
import { useAccounts, useSyncAccounts } from "@/hooks/useAccounts";
import { useAccountGroups, useDeleteAccountGroup } from "@/hooks/useAccountGroups";
import { useUsdInrRate } from "@/hooks/useDashboard";
import {
  combinedSpendUsd,
  compareOptionalNumbers,
  compareOptionalText,
  consumedPercent,
  creditLeftRatio,
  creditOutstandingUsd,
  creditRemainingUsd,
  finiteNumber,
  gatewayRank,
  portalSpendUsd,
} from "@/lib/accountSort";
import { expandChannelCards } from "@/lib/channelCards";
import { grantTier, isGatewayEnabled } from "@/lib/grantTier";
import { GrantBucket, GrantTierBits, summarizeAccounts } from "@/lib/grantSpend";
import { amountPayableUsd } from "@/lib/payable";
import { formatCurrency } from "@/lib/format";
import { matchesOwner, ownerCounts, ownerLabel, uniqueOwners, UNTAGGED_OWNER } from "@/lib/ownerTag";
import GroupChips from "@/components/ui/GroupChips";
import { JoinGroup, groupCounts, groupLabel, matchesGroup, resolveGroup } from "@/lib/joinGroup";
import { toastError, toastSuccess } from "@/lib/toast";
import { Account, AccountGroup } from "@/types";

type AccountSort =
  | "name"
  | "name-desc"
  | "synced"
  | "credits-left"
  | "credits-left-desc"
  | "consumed"
  | "outstanding"
  | "newapi-spend"
  | "payable"
  | "newapi-o1"
  | "newapi-o2"
  | "gateway"
  | "owner"
  | "location"
  | "created";

type GatewayFilter = "all" | "enabled" | "o1" | "o2" | "both" | "disabled" | "blocked" | "banned" | "none";
type GrantFilter = "all" | "1k" | "10k";

export default function AccountsPage() {
  const navigate = useNavigate();
  const readOnly = usePortalReadOnly();
  const { data: accounts, isLoading, isError: accountsError } = useAccounts();
  const { data: groups, isLoading: isGroupsLoading, isError: groupsError } = useAccountGroups();
  const { syncAccounts, progress, isSyncing } = useSyncAccounts();
  const deleteGroup = useDeleteAccountGroup();
  const fx = useUsdInrRate();
  const usdInr = fx.data?.usd_inr ?? 87;

  const [isModalOpen, setIsModalOpen] = useState(false);
  const [isBulkOpen, setIsBulkOpen] = useState(false);
  const [isGroupModalOpen, setIsGroupModalOpen] = useState(false);
  const [editingGroup, setEditingGroup] = useState<AccountGroup | null>(null);
  const [search, setSearch] = useState("");
  const [ownerFilter, setOwnerFilter] = useState<string | null>(null);
  const [groupFilter, setGroupFilter] = useState<JoinGroup | null>(null);
  const [gatewayFilter, setGatewayFilter] = useState<GatewayFilter>("enabled");
  const [grantFilter, setGrantFilter] = useState<GrantFilter>("all");
  const [sort, setSort] = useState<AccountSort>("name");
  const [deletingGroupId, setDeletingGroupId] = useState<number | null>(null);

  useEffect(() => {
    if (accountsError || groupsError) {
      toastError("Could not load accounts or groups. Try refreshing the page.", { toastId: "accounts-load" });
    }
  }, [accountsError, groupsError]);

  useEffect(() => {
    if (readOnly) setGatewayFilter("all");
  }, [readOnly]);

  async function handleSyncAll() {
    const ids = (accounts ?? []).map((account) => account.id);
    if (ids.length === 0) {
      toastError("No accounts to sync.");
      return;
    }
    try {
      const result = await syncAccounts(ids);
      const failedNames = (result.failed ?? []).map((item) => item.name).filter((name): name is string => Boolean(name));
      if (result.synced > 0) {
        toastSuccess(`Synced ${result.synced} account${result.synced === 1 ? "" : "s"}.`);
      }
      if (failedNames.length > 0) {
        toastError(`Sync failed for ${failedNames.join(", ")}.`);
      } else if (result.failed.length > 0) {
        toastError("Sync failed for one or more accounts.");
      }
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? "Sync all failed - check individual accounts below.");
    }
  }

  async function handleDeleteGroup(group: AccountGroup) {
    setDeletingGroupId(group.id);
    try {
      await deleteGroup.mutateAsync(group.id);
      toastSuccess(`Deleted group ${group.name}.`);
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? "Could not delete this group.");
    } finally {
      setDeletingGroupId(null);
    }
  }

  function openCreateGroup() {
    setEditingGroup(null);
    setIsGroupModalOpen(true);
  }

  function openEditGroup(group: AccountGroup) {
    setEditingGroup(group);
    setIsGroupModalOpen(true);
  }

  const groupsByAccountId = useMemo(() => {
    const map = new Map<number, string[]>();
    for (const group of groups ?? []) {
      for (const member of group.accounts) {
        const names = map.get(member.id) ?? [];
        names.push(group.name);
        map.set(member.id, names);
      }
    }
    return map;
  }, [groups]);

  const ownerStats = useMemo(() => ownerCounts(accounts ?? []), [accounts]);
  const groupStats = useMemo(() => groupCounts(accounts ?? []), [accounts]);
  const owners = useMemo(() => uniqueOwners(accounts ?? []), [accounts]);

  const filteredAccounts = useMemo(() => {
    const visible = (accounts ?? []).filter((account) => {
      if (!matchesOwner(account.owner_tag, ownerFilter)) return false;
      if (!matchesGroup(account, groupFilter)) return false;
      if (!matchesGatewayFilter(account, gatewayFilter)) return false;
      if (grantFilter !== "all" && grantTier(account, usdInr) !== grantFilter) return false;
      return matchesAccountSearch(account, search, groupsByAccountId.get(account.id) ?? []);
    });
    return [...visible].sort((left, right) => compareAccounts(left, right, sort, usdInr));
  }, [accounts, gatewayFilter, grantFilter, groupFilter, groupsByAccountId, ownerFilter, search, sort, usdInr]);

  const hasActiveFilters = Boolean(
    search.trim() || ownerFilter || groupFilter || gatewayFilter !== "enabled" || grantFilter !== "all"
  );

  function resetFilters() {
    setSearch("");
    setOwnerFilter(null);
    setGroupFilter(null);
    setGatewayFilter("enabled");
    setGrantFilter("all");
  }

  function selectGrantTier(tier: GrantFilter) {
    if (grantFilter === tier) {
      setGrantFilter("all");
      return;
    }
    setGrantFilter(tier);
    setGatewayFilter("enabled");
  }

  const accountById = useMemo(() => new Map((accounts ?? []).map((account) => [account.id, account])), [accounts]);

  const scopedAccounts = useMemo(
    () => (accounts ?? []).filter((account) => matchesGatewayFilter(account, gatewayFilter)),
    [accounts, gatewayFilter]
  );

  const grantTotals = useMemo(() => summarizeAccounts(scopedAccounts, usdInr), [scopedAccounts, usdInr]);

  const ownerTotals = useMemo(() => {
    const ownerAccounts = scopedAccounts.filter((account) => matchesOwner(account.owner_tag, ownerFilter));
    return summarizeAccounts(ownerAccounts, usdInr);
  }, [ownerFilter, scopedAccounts, usdInr]);

  const accountsByTag = useMemo(() => {
    const groups = new Map<string, typeof filteredAccounts>();
    for (const account of filteredAccounts) {
      const tag = ownerLabel(account.owner_tag);
      const rows = groups.get(tag) ?? [];
      rows.push(account);
      groups.set(tag, rows);
    }
    return [...groups.entries()].sort((left, right) => left[0].localeCompare(right[0], undefined, { sensitivity: "base" }));
  }, [filteredAccounts]);

  return (
    <div className="flex flex-col gap-5 sm:gap-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="gradient-title text-2xl font-semibold tracking-tight">Accounts</h1>
          <p className="mt-1 text-sm text-gray-500">
            {readOnly
              ? "Archived accounts, including each account holder. Nothing on this page is deleted."
              : "Azure OpenAI / Foundry accounts monitored via read-only service principals"}
          </p>
        </div>
        {!readOnly && (
        <div className="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:shrink-0">
          {accounts && accounts.length > 0 && (
            <Button variant="secondary" onClick={handleSyncAll} isLoading={isSyncing} className="w-full tabular-nums sm:w-auto">
              {!isSyncing && <RefreshCw size={16} />}
              {isSyncing && progress ? `Sync all ${progress.current}/${progress.total}` : "Sync all"}
            </Button>
          )}
          <Button variant="secondary" onClick={() => navigate("/deploy")} className="w-full sm:w-auto">
            <Rocket size={16} /> Deploy Kimi K3
          </Button>
          <Button variant="secondary" onClick={() => setIsBulkOpen(true)} className="w-full sm:w-auto">
            <Upload size={16} /> Bulk upload
          </Button>
          <Button onClick={() => setIsModalOpen(true)} className="w-full sm:w-auto">
            <Plus size={16} /> Add account
          </Button>
        </div>
        )}
      </div>

      {accounts && accounts.length > 0 && (
        <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <GrantSpendCard
            label="1k accounts"
            bucket={grantTotals.oneK}
            selected={grantFilter === "1k"}
            onClick={() => selectGrantTier("1k")}
          />
          <GrantSpendCard
            label="10k accounts"
            bucket={grantTotals.tenK}
            selected={grantFilter === "10k"}
            onClick={() => selectGrantTier("10k")}
          />
        </section>
      )}

      <section className="flex flex-col gap-3">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <h2 className="text-sm font-semibold text-gray-200">Account groups</h2>
          {!readOnly && (
          <Button onClick={openCreateGroup} className="w-full text-xs sm:w-auto">
            <Plus size={14} /> Create group
          </Button>
          )}
        </div>

        {isGroupsLoading ? (
          <Spinner />
        ) : groups && groups.length > 0 ? (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {groups.map((group) => {
              const stats = groupSpendStats(group, accountById, usdInr, gatewayFilter);
              return (
                <Card key={group.id} className="flex flex-col gap-2">
                  <div className="flex items-start justify-between gap-2">
                    <p className="font-medium text-gray-100">{group.name}</p>
                    <div className="flex shrink-0 items-center gap-1">
                      {group.auto && <Badge tone="info">auto</Badge>}
                      <Badge tone="neutral">
                        {group.accounts.length} account{group.accounts.length === 1 ? "" : "s"}
                      </Badge>
                    </div>
                  </div>
                  <p className="truncate text-xs text-gray-500">
                    {group.auto
                      ? autoGroupHint(group.name)
                      : group.accounts.length > 0
                        ? group.accounts.map((a) => a.name).join(", ")
                        : "No accounts yet"}
                  </p>
                  {(stats.pool > 0 || stats.spend > 0) && (
                    <p className="text-xs text-gray-500">
                      <span className="tabular-nums text-cyan-300">{formatCurrency(stats.spend, "USD")}</span>
                      / <span className="tabular-nums text-gray-200">{formatCurrency(stats.pool, "USD")}</span> pool
                      {stats.count ? ` (${stats.count})` : ""}
                      {!group.auto && (stats.oneK.activeCount > 0 || stats.tenK.activeCount > 0) ? (
                        <span className="mt-0.5 block">
                          <GrantTierBits label="1k" tone="emerald" bucket={stats.oneK} />
                          {" · "}
                          <GrantTierBits label="10k" tone="sky" bucket={stats.tenK} />
                        </span>
                      ) : null}
                    </p>
                  )}
                  {!readOnly && (
                  <div className="mt-1 flex gap-2">
                    <Button variant="secondary" className="px-2.5 py-1.5 text-xs" onClick={() => openEditGroup(group)}>
                      <Pencil size={13} /> Edit
                    </Button>
                    <Button
                      variant="danger"
                      className="px-2.5 py-1.5"
                      onClick={() => handleDeleteGroup(group)}
                      isLoading={deletingGroupId === group.id}
                    >
                      <Trash2 size={13} />
                    </Button>
                  </div>
                  )}
                </Card>
              );
            })}
          </div>
        ) : (
          <EmptyState
            icon={<Layers size={28} className="text-gray-600" />}
            title="No account groups yet"
            description="Group accounts (e.g. by team) to filter and view combined usage for them on the Overview dashboard."
            action={<Button onClick={openCreateGroup}>Create group</Button>}
          />
        )}
      </section>

      <section className="flex flex-col gap-3">
        <div className="flex items-baseline justify-between gap-3">
          <h2 className="text-sm font-semibold text-gray-200">All accounts</h2>
          {accounts && accounts.length > 0 && (
            <p className="text-xs tabular-nums text-gray-500">
              {filteredAccounts.length === accounts.length
                ? `${accounts.length} account${accounts.length === 1 ? "" : "s"}`
                : `${filteredAccounts.length} of ${accounts.length}`}
            </p>
          )}
        </div>

        {accounts && accounts.length > 0 && (
          <div className="rounded-2xl border border-white/[0.06] bg-surface-raised/80 bg-card-sheen p-4 shadow-card backdrop-blur-sm sm:p-5">
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-[minmax(0,1fr)_11.5rem_13.5rem] xl:items-end">
              <div className="flex min-w-0 flex-col gap-1.5 md:col-span-2 xl:col-span-1">
                <label htmlFor="account-search" className="text-xs font-medium text-gray-400">
                  Search
                </label>
                <div className="relative">
                  <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-gray-500" />
                  <input
                    id="account-search"
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder="Name, email, resource, channel, tag, or group"
                    className="w-full rounded-lg border border-surface-border bg-black/30 py-2 pl-8 pr-9 text-sm text-gray-100 outline-none transition-colors placeholder:text-gray-600 focus:border-accent"
                  />
                  {search && (
                    <button
                      type="button"
                      onClick={() => setSearch("")}
                      className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-md p-0.5 text-gray-500 hover:text-gray-200"
                      aria-label="Clear search"
                    >
                      <X size={14} />
                    </button>
                  )}
                </div>
              </div>
              <Select
                id="account-gateway-filter"
                label="Gateway"
                value={gatewayFilter}
                onChange={(e) => setGatewayFilter(e.target.value as GatewayFilter)}
              >
                <option value="enabled">Enabled only</option>
                <option value="all">All gateways</option>
                <option value="both">O1 + O2</option>
                <option value="o1">On O1</option>
                <option value="o2">On O2</option>
                <option value="disabled">Disabled</option>
                <option value="blocked">Blocked</option>
                <option value="banned">Banned</option>
                <option value="none">No NewAPI match</option>
              </Select>
              <Select id="account-sort" label="Sort by" value={sort} onChange={(e) => setSort(e.target.value as AccountSort)}>
                <option value="name">Name A–Z</option>
                <option value="name-desc">Name Z–A</option>
                <option value="credits-left">Credits left (low)</option>
                <option value="credits-left-desc">Credits left (high)</option>
                <option value="consumed">Consumed %</option>
                <option value="outstanding">Outstanding</option>
                <option value="newapi-spend">NewAPI spend</option>
                <option value="payable">Amount payable</option>
                <option value="newapi-o1">O1 spend</option>
                <option value="newapi-o2">O2 spend</option>
                <option value="gateway">Gateway status</option>
                <option value="owner">Tag</option>
                <option value="location">Location</option>
                <option value="synced">Last synced</option>
                <option value="created">Recently added</option>
              </Select>
            </div>

            <GroupChips
              counts={groupStats}
              total={(accounts ?? []).length}
              value={groupFilter}
              onChange={setGroupFilter}
            />

            <OwnerChips
              owners={owners}
              counts={ownerStats.counts}
              untagged={ownerStats.untagged}
              value={ownerFilter}
              onChange={setOwnerFilter}
            />

            {ownerFilter && (
              <div className="mt-3 flex flex-col gap-1 text-xs text-gray-500">
                <p>
                  Combined for {ownerFilter === UNTAGGED_OWNER ? "untagged" : ownerFilter}:{" "}
                  <span className="tabular-nums text-cyan-300">{formatCurrency(ownerTotals.spend, "USD")}</span> spend ·{" "}
                  <span className="tabular-nums text-amber-200">{formatCurrency(ownerTotals.payable, "USD")}</span> payable ·{" "}
                  <span className="tabular-nums text-gray-300">{ownerTotals.count}</span> account
                  {ownerTotals.count === 1 ? "" : "s"}
                </p>
                <p>
                  <GrantTierBits label="1k" tone="emerald" bucket={ownerTotals.oneK} />
                  {" · "}
                  <GrantTierBits label="10k" tone="sky" bucket={ownerTotals.tenK} />
                </p>
              </div>
            )}

            {hasActiveFilters && (
              <div className="mt-3 flex items-center justify-end">
                <button type="button" onClick={resetFilters} className="text-xs text-gray-500 hover:text-gray-200">
                  Reset filters
                </button>
              </div>
            )}
          </div>
        )}

        {isLoading ? (
          <Spinner />
        ) : accounts && accounts.length > 0 ? (
          filteredAccounts.length > 0 ? (
            <div className="flex flex-col gap-6">
              {accountsByTag.map(([tag, rows]) => {
                const totals = summarizeAccounts(rows, usdInr);
                return (
                  <div key={tag} className="flex flex-col gap-3">
                    <div className="flex flex-wrap items-baseline justify-between gap-2">
                      <h3 className="text-sm font-semibold text-gray-200">{tag}</h3>
                      <p className="text-right text-xs text-gray-500">
                        <span className="tabular-nums text-cyan-300">{formatCurrency(totals.spend, "USD")}</span> spend ·{" "}
                        <span className="tabular-nums text-amber-200">{formatCurrency(totals.payable, "USD")}</span> payable ·{" "}
                        {totals.count} account{totals.count === 1 ? "" : "s"}
                        <span className="mt-0.5 block">
                          <GrantTierBits label="1k" tone="emerald" bucket={totals.oneK} />
                          {" · "}
                          <GrantTierBits label="10k" tone="sky" bucket={totals.tenK} />
                        </span>
                      </p>
                    </div>
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
                      {expandChannelCards(rows).map(({ key, item, channel, lead }) => (
                        <AccountCard key={key} account={item} channel={channel} lead={lead} />
                      ))}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            <EmptyState
              icon={<Search size={28} className="text-gray-600" />}
              title={hasActiveFilters ? "No accounts match your filters" : "No accounts match"}
            />
          )
        ) : (
          <EmptyState
            icon={<Cloud size={28} className="text-gray-600" />}
            title={readOnly ? "No archived accounts" : "No accounts yet"}
            description={
              readOnly
                ? "This period has no accounts."
                : "The live portal is ready for new accounts. Open FM-Sept-Dec under Past data to see the archived ones."
            }
            action={readOnly ? undefined : <Button onClick={() => setIsModalOpen(true)}>Add account</Button>}
          />
        )}
      </section>

      <AddAccountModal isOpen={isModalOpen} onClose={() => setIsModalOpen(false)} />
      <BulkUploadAccountsModal isOpen={isBulkOpen} onClose={() => setIsBulkOpen(false)} />
      <GroupFormModal isOpen={isGroupModalOpen} onClose={() => setIsGroupModalOpen(false)} group={editingGroup} />
    </div>
  );
}

function normalizeSearchText(value: string): string {
  return value.toLowerCase().replace(/[_\-\s./]+/g, " ").trim();
}

function matchesAccountSearch(account: Account, rawQuery: string, groupNames: string[]): boolean {
  const query = rawQuery.trim();
  if (!query) return true;

  const tagged = query.match(/^tag:\s*(.*)$/i);
  const needle = normalizeSearchText(tagged ? tagged[1] : query);
  if (tagged && !needle) return Boolean((account.new_api_tag ?? "").trim());
  if (!needle) return true;

  if (tagged) {
    return (
      tokensMatch(normalizeSearchText(account.new_api_tag ?? ""), needle) ||
      tokensMatch(normalizeSearchText(account.new_api_name ?? ""), needle)
    );
  }

  const haystack = normalizeSearchText(
    [
      account.name,
      account.email,
      account.resource_name,
      account.resource_group,
      account.endpoint,
      account.location,
      account.owner_tag,
      groupLabel(resolveGroup(account.group_tag, account.new_api_name)),
      account.new_api_name,
      account.new_api_tag,
      account.new_api_gateway,
      account.blocked ? "blocked" : "",
      account.banned ? "banned" : "",
      account.has_foundry ? "foundry" : "",
      ...(account.foundry_models ?? []).map((model) => model.model_name),
      ...groupNames,
    ]
      .filter(Boolean)
      .join(" ")
  );
  return tokensMatch(haystack, needle);
}

function tokensMatch(haystack: string, needle: string): boolean {
  if (haystack.includes(needle)) return true;
  return needle.split(/\s+/).filter(Boolean).every((token) => haystack.includes(token));
}

function gatewayLabels(account: Account): Set<string> {
  return new Set((account.new_api_gateway ?? "").split("+").filter((part) => part === "O1" || part === "O2"));
}

function matchesGatewayFilter(account: Account, filter: GatewayFilter): boolean {
  const labels = gatewayLabels(account);
  if (filter === "all") return true;
  if (filter === "enabled") return isGatewayEnabled(account) || Boolean(account.has_foundry);
  if (filter === "none") return labels.size === 0;
  if (filter === "both") return labels.has("O1") && labels.has("O2");
  if (filter === "o1") return labels.has("O1");
  if (filter === "o2") return labels.has("O2");
  if (filter === "blocked") return Boolean(account.blocked);
  if (filter === "banned") return Boolean(account.banned);
  return account.new_api_status != null && account.new_api_status !== 1;
}

function autoGroupHint(name: string): string {
  const key = name.trim().toLowerCase();
  if (key === "10k accounts") return "Auto-filled from ~$10,000 Azure credit grants";
  if (key === "1k accounts") return "Auto-filled from ~$1,000 Azure credit grants";
  return "Auto-filled from matching Azure credit grants";
}

function groupSpendStats(
  group: AccountGroup,
  accountById: Map<number, Account>,
  usdInr: number,
  gatewayFilter: GatewayFilter
) {
  const members = group.accounts
    .map((member) => accountById.get(member.id))
    .filter((account): account is Account => Boolean(account))
    .filter((account) => matchesGatewayFilter(account, gatewayFilter));
  return summarizeAccounts(members, usdInr);
}

function GrantSpendCard({
  label,
  bucket,
  selected,
  onClick,
}: {
  label: string;
  bucket: GrantBucket;
  selected: boolean;
  onClick: () => void;
}) {
  const hasSplit = bucket.o1 > 0 || bucket.o2 > 0;
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={selected}
      className={
        selected
          ? "rounded-2xl border border-cyan-400/40 bg-cyan-500/10 bg-card-sheen p-4 text-left shadow-card transition-colors"
          : "rounded-2xl border border-white/[0.06] bg-surface-raised/80 bg-card-sheen p-4 text-left shadow-card transition-colors hover:border-white/[0.12]"
      }
    >
      <p className="text-[11px] font-medium uppercase tracking-wider text-gray-500">{label}</p>
      <p className="mt-2 text-xl font-semibold tracking-tight text-gray-50 tabular-nums sm:text-2xl">
        {formatCurrency(bucket.active, "USD")}
        <span className="text-base font-medium text-gray-400">
          / {formatCurrency(bucket.pool, "USD")} pool
        </span>
      </p>
      <p className="mt-1 text-xs text-gray-500">
        NewAPI spend / grant pool · {bucket.activeCount} account
        {bucket.activeCount === 1 ? "" : "s"}
        {hasSplit ? ` · O1 ${formatCurrency(bucket.o1, "USD")} + O2 ${formatCurrency(bucket.o2, "USD")}` : ""}
      </p>
    </button>
  );
}

function compareAccounts(left: Account, right: Account, sort: AccountSort, usdInr: number): number {
  const name = compareOptionalText(left.name, right.name);
  let primary = 0;
  if (sort === "name") primary = name;
  else if (sort === "name-desc") primary = -name;
  else if (sort === "synced") primary = compareOptionalNumbers(syncTime(left), syncTime(right), "desc");
  else if (sort === "credits-left") {
    primary = compareOptionalNumbers(creditLeftRatio(left), creditLeftRatio(right), "asc");
  } else if (sort === "credits-left-desc") {
    primary = compareOptionalNumbers(creditLeftRatio(left), creditLeftRatio(right), "desc");
  } else if (sort === "consumed") primary = compareOptionalNumbers(consumedPercent(left), consumedPercent(right), "desc");
  else if (sort === "outstanding") {
    primary = compareOptionalNumbers(creditOutstandingUsd(left, usdInr), creditOutstandingUsd(right, usdInr), "desc");
  } else if (sort === "newapi-spend") primary = compareOptionalNumbers(combinedSpendUsd(left), combinedSpendUsd(right), "desc");
  else if (sort === "payable") {
    const leftSpend = combinedSpendUsd(left);
    const rightSpend = combinedSpendUsd(right);
    primary = compareOptionalNumbers(
      leftSpend == null ? null : amountPayableUsd(leftSpend),
      rightSpend == null ? null : amountPayableUsd(rightSpend),
      "desc"
    );
  } else if (sort === "newapi-o1") primary = compareOptionalNumbers(portalSpendUsd(left, "O1"), portalSpendUsd(right, "O1"), "desc");
  else if (sort === "newapi-o2") primary = compareOptionalNumbers(portalSpendUsd(left, "O2"), portalSpendUsd(right, "O2"), "desc");
  else if (sort === "gateway") primary = compareOptionalNumbers(gatewayRank(left), gatewayRank(right), "asc");
  else if (sort === "owner") primary = compareOptionalText(left.owner_tag, right.owner_tag);
  else if (sort === "location") primary = compareOptionalText(left.location, right.location);
  else if (sort === "created") primary = compareOptionalNumbers(createdTime(left), createdTime(right), "desc");
  if (primary !== 0) return primary;
  if (sort === "credits-left" || sort === "credits-left-desc") {
    const direction = sort === "credits-left" ? "asc" : "desc";
    const dollars = compareOptionalNumbers(creditRemainingUsd(left, usdInr), creditRemainingUsd(right, usdInr), direction);
    if (dollars !== 0) return dollars;
  }
  return name;
}

function syncTime(account: Account): number | null {
  if (!account.last_synced_at) return null;
  return finiteNumber(new Date(account.last_synced_at).getTime());
}

function createdTime(account: Account): number | null {
  if (!account.created_at) return null;
  return finiteNumber(new Date(account.created_at).getTime());
}

