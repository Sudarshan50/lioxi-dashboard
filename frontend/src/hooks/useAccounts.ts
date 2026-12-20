import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import apiClient from "@/lib/apiClient";
import { Account, Deployment, DiscoveredResource, FoundryModel, KimiDeployJob, SyncAccountResult, SyncAllResult } from "@/types";

const REDEPLOY_TIMEOUT_MS = 45 * 60 * 1000;

export function useAccounts() {
  return useQuery({
    queryKey: ["accounts"],
    queryFn: async () => (await apiClient.get<Account[]>("/api/accounts")).data,
  });
}

export function useDiscoverResources() {
  return useMutation({
    mutationFn: async (payload: { tenant_id: string; client_id: string; client_secret: string; subscription_id: string }) =>
      (await apiClient.post<DiscoveredResource[]>("/api/accounts/discover", payload)).data,
  });
}

export function useDiscoverDeployments() {
  return useMutation({
    mutationFn: async (payload: {
      tenant_id: string;
      client_id: string;
      client_secret: string;
      subscription_id: string;
      resource_id: string;
    }) => (await apiClient.post<Deployment[]>("/api/accounts/discover-deployments", payload)).data,
  });
}

export function useDiscoverAccountResources() {
  return useMutation({
    mutationFn: async (accountId: number) =>
      (await apiClient.post<DiscoveredResource[]>(`/api/accounts/${accountId}/discover`)).data,
  });
}

export function useDiscoverAccountDeployments() {
  return useMutation({
    mutationFn: async ({ accountId, resourceId }: { accountId: number; resourceId: string }) =>
      (await apiClient.post<Deployment[]>(`/api/accounts/${accountId}/discover-deployments`, { resource_id: resourceId })).data,
  });
}

export function useCreateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: Record<string, unknown>) => (await apiClient.post<Account>("/api/accounts", payload)).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
}

export function useUpdateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      accountId,
      ...payload
    }: {
      accountId: number;
      name?: string;
      resource_id?: string;
      resource_group?: string;
      resource_name?: string;
      endpoint?: string;
      kind?: string;
      location?: string;
      credits_limit?: number;
      credits_limit_manual?: boolean;
      owner_tag?: string;
      group_tag?: string;
    }) => (await apiClient.patch<Account>(`/api/accounts/${accountId}`, payload)).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
}

export function useDeleteAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) => apiClient.delete(`/api/accounts/${accountId}`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
    },
  });
}

export function useTestAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) => (await apiClient.post(`/api/accounts/${accountId}/test`)).data,
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
    },
  });
}

export function useSetAccountBanned() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ accountId, banned }: { accountId: number; banned: boolean }) =>
      (await apiClient.post<Account>(`/api/accounts/${accountId}/banned`, { banned })).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["ban-settings"] });
      queryClient.invalidateQueries({ queryKey: ["pending-submits"] });
      queryClient.invalidateQueries({ queryKey: ["gpt-accounts"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
}

export function useRevealAccountApiKey() {
  return useMutation({
    mutationFn: async (accountId: number) =>
      (await apiClient.post<{ api_key: string; endpoint: string; new_api_error?: string | null }>(
        `/api/accounts/${accountId}/api-key`
      )).data,
  });
}

export function useRotateAccountApiKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) =>
      (await apiClient.post<{ api_key: string; endpoint: string; new_api_error?: string | null }>(
        `/api/accounts/${accountId}/rotate-key`
      )).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
    },
  });
}

export function useDeployFoundryModel() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ accountId, modelName }: { accountId: number; modelName: string }) =>
      (
        await apiClient.post<FoundryModel[]>(`/api/accounts/${accountId}/foundry/deploy`, { model_name: modelName }, { timeout: 600000 })
      ).data,
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
    },
  });
}

export function useRetryFoundry() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) =>
      (await apiClient.post<FoundryModel[]>(`/api/accounts/${accountId}/foundry/retry`, null, { timeout: 1200000 })).data,
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
    },
  });
}

export function useIncubationTalk() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) =>
      (await apiClient.post<{ ok: boolean; model_name?: string | null; detail?: string }>(`/api/accounts/${accountId}/incubation-talk`)).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
}

export function useSetQuotaWatch() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ accountId, enabled }: { accountId: number; enabled: boolean }) =>
      (await apiClient.post<Account>(`/api/accounts/${accountId}/quota-watch`, { enabled })).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
    },
  });
}

export function useRedeployAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) => {
      const queued = (
        await apiClient.post<{ status: string; job_id: string | null; name: string }>(`/api/accounts/${accountId}/redeploy`)
      ).data;
      const deadline = Date.now() + REDEPLOY_TIMEOUT_MS;
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 4000));
        const job = (await apiClient.get<KimiDeployJob>("/api/kimi-deploy/job")).data;
        if (queued.job_id && job.job_id && job.job_id !== queued.job_id) {
          continue;
        }
        if (job.running) {
          continue;
        }
        if (job.error) {
          throw new Error(job.error);
        }
        const result = job.results?.[0];
        if (result && result.ok === false) {
          throw new Error(result.error || "Redeploy failed.");
        }
        return { queued, result };
      }
      throw new Error("Redeploy is still running. Check Deploy K3 for progress.");
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard"] });
      queryClient.invalidateQueries({ queryKey: ["models"] });
      queryClient.invalidateQueries({ queryKey: ["kimi-deploy-job"] });
      queryClient.invalidateQueries({ queryKey: ["kimi-inventory"] });
      queryClient.invalidateQueries({ queryKey: ["kimi-capacity"] });
      queryClient.invalidateQueries({ queryKey: ["kimi-newapi"] });
    },
  });
}

export function useSyncAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (accountId: number) => (await apiClient.post<SyncAccountResult>(`/api/accounts/${accountId}/sync`)).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
}

export function useSetChannelStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      accountId,
      channelId,
      enable,
      gateway,
    }: {
      accountId: number;
      channelId: number;
      enable: boolean;
      gateway: string;
    }) =>
      (
        await apiClient.post<{ status: string; channel_id: number; channel_status: number }>(
          `/api/accounts/${accountId}/channels/${channelId}/status`,
          null,
          { params: { status: enable ? 1 : 2, gateway } }
        )
      ).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
      queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
}

export function useSetGatewayStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ accountId, enable, gateway }: { accountId: number; enable: boolean; gateway?: "O1" | "O2" }) =>
      (
        await apiClient.post<{ status: string; flipped: Record<string, number[]>; errors: Record<string, string> }>(
          `/api/accounts/${accountId}/gateway-${enable ? "enable" : "disable"}`,
          null,
          { params: gateway ? { gateway } : undefined }
        )
      ).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["account-groups"] });
    },
  });
}

export function useSyncAccounts() {
  const queryClient = useQueryClient();
  const [progress, setProgress] = useState<{ current: number; total: number } | null>(null);

  async function syncAccounts(accountIds: number[]): Promise<SyncAllResult> {
    const total = accountIds.length;
    if (total === 0) return { status: "completed", synced: 0, failed: [] };

    setProgress({ current: 0, total });
    const failed: SyncAllResult["failed"] = [];
    let synced = 0;
    let completed = 0;
    try {
      // Azure credits first so the following NewAPI alert/auto-disable pass
      // sees this run's balances, not the previous cycle.
      await Promise.all(
        accountIds.map(async (accountId) => {
          try {
            const result = (await apiClient.post<SyncAccountResult>(`/api/accounts/${accountId}/sync`)).data;
            if (result.status === "error" || result.status === "missing") {
              failed.push({ id: result.id, name: result.name, error: result.error });
            } else {
              synced += 1;
            }
          } catch (err: any) {
            failed.push({
              id: accountId,
              name: null,
              error: err?.response?.data?.detail ?? "Sync failed.",
            });
          } finally {
            completed += 1;
            setProgress({ current: completed, total });
          }
        })
      );
      await apiClient.post("/api/accounts/newapi-sync").catch(() => undefined);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["accounts"] }),
        queryClient.invalidateQueries({ queryKey: ["dashboard"] }),
      ]);
      return {
        status: failed.length === 0 ? "completed" : synced > 0 ? "partial" : "error",
        synced,
        failed,
      };
    } finally {
      setProgress(null);
    }
  }

  return { syncAccounts, progress, isSyncing: progress !== null };
}

export function useSyncAllAccounts() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => (await apiClient.post<SyncAllResult>("/api/accounts/sync-all")).data,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["accounts"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard"] });
    },
  });
}

export function useAccountDeployments(accountId: number | null) {
  return useQuery({
    queryKey: ["deployments", accountId],
    queryFn: async () => (await apiClient.get<Deployment[]>(`/api/accounts/${accountId}/deployments`)).data,
    enabled: accountId !== null,
  });
}
