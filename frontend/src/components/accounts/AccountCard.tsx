import { Ban, Check, Copy, Eye, EyeOff, KeyRound, Pencil, PlugZap, Power, RefreshCw, Rocket, Trash2, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";

import DeploymentLinkPicker, {
  REGISTER_NEW,
  linkSelectedDeployments,
  matchRegisteredId,
} from "@/components/models/DeploymentLinkPicker";
import RegisterModelModal from "@/components/models/RegisterModelModal";
import ManualResourceFields, {
  emptyManualResource,
  ManualResourceValues,
  parseCreditGrant,
} from "@/components/accounts/ManualResourceFields";
import FoundryQuotaPanel from "@/components/accounts/FoundryQuotaPanel";
import GroupTagField from "@/components/accounts/GroupTagField";
import OwnerTagField from "@/components/accounts/OwnerTagField";
import Badge from "@/components/ui/Badge";
import BlockedBadge from "@/components/ui/BlockedBadge";
import GroupBadge from "@/components/ui/GroupBadge";
import { JoinGroup, groupLabel, normalizeGroup } from "@/lib/joinGroup";
import Button from "@/components/ui/Button";
import { usePortalReadOnly } from "@/context/ArchiveContext";
import Card from "@/components/ui/Card";
import Input from "@/components/ui/Input";
import Select from "@/components/ui/Select";
import Spinner from "@/components/ui/Spinner";
import {
  useDeleteAccount,
  useDiscoverAccountDeployments,
  useDiscoverAccountResources,
  useRedeployAccount,
  useRevealAccountApiKey,
  useRotateAccountApiKey,
  useSetChannelStatus,
  useSetGatewayStatus,
  useSetAccountBanned,
  useSyncAccount,
  useTestAccount,
  useUpdateAccount,
} from "@/hooks/useAccounts";
import { useCreateModel, useModels } from "@/hooks/useModels";
import { useRegisteredModels } from "@/hooks/useRegisteredModels";
import { copyText } from "@/lib/copyText";
import { formatCurrency, formatDateTime, formatRelative } from "@/lib/format";
import { grantTier } from "@/lib/grantTier";
import { Account, ChannelCard, Deployment, DiscoveredResource } from "@/types";

export default function AccountCard({
  account,
  channel,
  lead = true,
}: {
  account: Account;
  channel?: ChannelCard;
  lead?: boolean;
}) {
  const readOnly = usePortalReadOnly();
  const testAccount = useTestAccount();
  const setBanned = useSetAccountBanned();
  const syncAccount = useSyncAccount();
  const rotateKey = useRotateAccountApiKey();
  const redeployAccount = useRedeployAccount();
  const deleteAccount = useDeleteAccount();
  const updateAccount = useUpdateAccount();
  const discover = useDiscoverAccountResources();
  const discoverDeployments = useDiscoverAccountDeployments();
  const setGatewayStatus = useSetGatewayStatus();
  const setChannelStatus = useSetChannelStatus();
  const createModel = useCreateModel();
  const { data: models } = useModels();
  const { data: registeredModels } = useRegisteredModels();
  const [testResult, setTestResult] = useState<string | null>(null);
  const [testOk, setTestOk] = useState<boolean | null>(null);
  const [apiKey, setApiKey] = useState<string | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [nameDraft, setNameDraft] = useState(account.name);
  const [ownerTagDraft, setOwnerTagDraft] = useState(account.owner_tag ?? "");
  const [groupDraft, setGroupDraft] = useState<JoinGroup>(normalizeGroup(account.group_tag));
  const [resources, setResources] = useState<DiscoveredResource[]>([]);
  const [selectedResourceId, setSelectedResourceId] = useState(account.resource_id);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [deploymentLinks, setDeploymentLinks] = useState<Record<string, string>>({});
  const [registeringDeployment, setRegisteringDeployment] = useState<Deployment | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [pendingPortal, setPendingPortal] = useState<string | null>(null);
  const [creditsLimitDraft, setCreditsLimitDraft] = useState(
    account.credits_limit != null ? String(account.credits_limit) : ""
  );
  const [manual, setManual] = useState<ManualResourceValues>(
    emptyManualResource(account.credits_limit != null ? String(account.credits_limit) : "")
  );
  const [useManualResource, setUseManualResource] = useState(false);
  const [keepManualGrant, setKeepManualGrant] = useState(Boolean(account.credits_limit_manual));
  const [manualDeploymentName, setManualDeploymentName] = useState("");
  const [manualRegisteredId, setManualRegisteredId] = useState("");

  const tier = grantTier(account);
  const portals = useMemo(
    () => (account.new_api_gateway ?? "").split("+").filter((p): p is "O1" | "O2" => p === "O1" || p === "O2"),
    [account.new_api_gateway]
  );
  const focusedChannel = channel ?? null;
  const split = Boolean(focusedChannel) && (account.channel_cards?.length ?? 0) > 1;

  function portalStatus(portal: "O1" | "O2"): number | null {
    if (focusedChannel) return focusedChannel.gateway === portal ? focusedChannel.status : null;
    return portal === "O1" ? (account.new_api_status_o1 ?? null) : (account.new_api_status_o2 ?? null);
  }

  const visiblePortals: ("O1" | "O2")[] = focusedChannel
    ? focusedChannel.gateway === "O1" || focusedChannel.gateway === "O2"
      ? [focusedChannel.gateway]
      : []
    : portals;
  const gatewayOff = focusedChannel
    ? focusedChannel.status != null && focusedChannel.status !== 1
    : account.new_api_status != null && account.new_api_status !== 1;

  const alreadyLinked = useMemo(() => {
    const names = new Set<string>();
    for (const model of models ?? []) {
      if (model.provider_account_id === account.id) names.add(model.deployment_name);
    }
    return names;
  }, [models, account.id]);

  async function handleTest() {
    setError(null);
    setTestResult(null);
    setTestOk(null);
    try {
      const result = await testAccount.mutateAsync(account.id);
      const ok = result.status === "ok";
      setTestOk(ok);
      setTestResult(ok ? result.detail || "The model replied." : result.detail ?? "The model did not reply.");
    } catch (err: any) {
      setTestOk(false);
      setError(err?.response?.data?.detail ?? "Could not test this account.");
    }
  }

  async function handleBan() {
    const name = (account.owner_tag ?? "").trim();
    if (!name) {
      setError("Add a name tag before banning this account.");
      return;
    }
    const group = groupLabel(account.group_tag);
    const next = !account.banned;
    if (
      !window.confirm(
        next
          ? `Ban ${name} from ${group}? Their accounts will show Banned, and Join, deploy, incubation, and quota upgrades will stay off.`
          : `Unban ${name} from ${group}?`
      )
    ) {
      return;
    }
    setError(null);
    try {
      await setBanned.mutateAsync({ accountId: account.id, banned: next });
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? `Could not ${next ? "ban" : "unban"} ${name}.`);
    }
  }

  async function handleSync() {
    setError(null);
    try {
      const result = await syncAccount.mutateAsync(account.id);
      if (result.status === "error") {
        setError(result.error ?? `Sync failed for ${result.name ?? "this account"}.`);
      }
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? "Sync failed.");
    }
  }

  async function handleGatewayToggle(enable: boolean, gateway?: "O1" | "O2") {
    setError(null);
    setPendingPortal(gateway ?? "ALL");
    try {
      if (focusedChannel?.id != null && gateway) {
        await setChannelStatus.mutateAsync({
          accountId: account.id,
          channelId: focusedChannel.id,
          enable,
          gateway,
        });
      } else {
        await setGatewayStatus.mutateAsync({ accountId: account.id, enable, gateway });
      }
    } catch (err: any) {
      setError(
        err?.response?.data?.detail ??
          `Could not ${enable ? "enable" : "disable"} the ${gateway ?? "gateway"} channel.`
      );
    } finally {
      setPendingPortal(null);
    }
  }

  async function handleRedeploy() {
    const channel = account.new_api_name || "the NewAPI channel";
    if (
      !window.confirm(
        `Redeploy ${account.name}? Azure will create a new Foundry stack and point ${channel} at it.`
      )
    ) {
      return;
    }
    setError(null);
    setTestResult(null);
    setTestOk(null);
    try {
      const done = await redeployAccount.mutateAsync(account.id);
      const stack = done.result?.account_name;
      const proxy = done.result?.new_api_name || channel;
      const enabled = done.result?.new_api_status === 1;
      setError(null);
      setTestOk(true);
      setTestResult(
        [
          stack ? `Redeployed to ${stack}` : `Redeploy finished for ${account.name}`,
          enabled ? `${proxy} is on` : `${proxy} updated`,
        ].join(". ") + "."
      );
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? err?.message ?? "Could not redeploy this account.");
    }
  }

  async function handleRotateKey() {
    if (
      !window.confirm(
        `Rotate the Foundry API key for ${account.name}? The current key stops working immediately. NewAPI will be pointed at the new key.`
      )
    ) {
      return;
    }
    setError(null);
    setTestResult(null);
    setTestOk(null);
    try {
      const result = await rotateKey.mutateAsync(account.id);
      setApiKey(result.api_key);
      setTestOk(!result.new_api_error);
      setTestResult(
        result.new_api_error
          ? `Rotated the API key. NewAPI update failed: ${result.new_api_error}`
          : "Rotated the API key. NewAPI is using the new key."
      );
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? "Could not rotate this API key.");
    }
  }

  async function handleDelete() {
    setError(null);
    try {
      await deleteAccount.mutateAsync(account.id);
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? "Could not delete this account.");
    }
  }

  function cancelEditing() {
    setIsEditing(false);
    setResources([]);
    setDeployments([]);
    setDeploymentLinks({});
    setRegisteringDeployment(null);
    setError(null);
    setModelsLoading(false);
    setKeepManualGrant(Boolean(account.credits_limit_manual));
    setManualDeploymentName("");
    setManualRegisteredId("");
  }

  async function retryDiscover() {
    setError(null);
    setModelsLoading(true);
    try {
      const found = await discover.mutateAsync(account.id);
      setResources(found);
      if (found.length === 0) {
        setUseManualResource(true);
        setError("Azure listed no resources. Keep the manual resource, or retry when ARM is reachable.");
        setModelsLoading(false);
        return false;
      }
      const resourceId = found.some((resource) => resource.resource_id === account.resource_id)
        ? account.resource_id
        : found.some((resource) => resource.name === account.resource_name)
          ? found.find((resource) => resource.name === account.resource_name)!.resource_id
          : found[0].resource_id;
      setSelectedResourceId(resourceId);
      setUseManualResource(false);
      setKeepManualGrant(false);
      return true;
    } catch (err: any) {
      setUseManualResource(true);
      setModelsLoading(false);
      setError(err?.response?.data?.detail ?? "Could not discover resources. Edit them manually, or retry when Azure is reachable.");
      return false;
    }
  }

  async function startEditing() {
    setNameDraft(account.name);
    setOwnerTagDraft(account.owner_tag ?? "");
    setGroupDraft(normalizeGroup(account.group_tag));
    setSelectedResourceId(account.resource_id);
    setCreditsLimitDraft(account.credits_limit != null ? String(account.credits_limit) : "");
    setManual({
      resourceName: account.resource_name,
      resourceGroup: account.resource_group === "manual" ? "" : account.resource_group,
      location: account.location,
      kind: account.kind || "AIServices",
      endpoint: account.endpoint,
      creditsLimit: account.credits_limit != null ? String(account.credits_limit) : "",
    });
    setKeepManualGrant(Boolean(account.credits_limit_manual));
    setManualDeploymentName("");
    setManualRegisteredId("");
    setUseManualResource(false);
    setResources([]);
    setDeployments([]);
    setDeploymentLinks({});
    setRegisteringDeployment(null);
    setError(null);
    setIsEditing(true);
    await retryDiscover();
  }

  useEffect(() => {
    if (!isEditing || useManualResource || !selectedResourceId || discover.isPending) return;
    let cancelled = false;
    setModelsLoading(true);
    setDeployments([]);
    setDeploymentLinks({});
    (async () => {
      try {
        const found = await discoverDeployments.mutateAsync({
          accountId: account.id,
          resourceId: selectedResourceId,
        });
        if (cancelled) return;
        setDeployments(found);
      } catch (err: any) {
        if (!cancelled) {
          setError(err?.response?.data?.detail ?? "Could not load deployments for this resource.");
        }
      } finally {
        if (!cancelled) setModelsLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isEditing, selectedResourceId, account.id, discover.isPending, useManualResource]);

  useEffect(() => {
    if (!isEditing || modelsLoading || deployments.length === 0) return;
    setDeploymentLinks((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const deployment of deployments) {
        if (alreadyLinked.has(deployment.name)) {
          if (deployment.name in next) {
            delete next[deployment.name];
            changed = true;
          }
          continue;
        }
        if (next[deployment.name]) continue;
        const matchedId = matchRegisteredId(registeredModels, deployment.model_name);
        if (matchedId) {
          next[deployment.name] = matchedId;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [isEditing, deployments, alreadyLinked, registeredModels, modelsLoading]);

  function handleResourceChange(resourceId: string) {
    setSelectedResourceId(resourceId);
    setError(null);
  }

  function toggleDeployment(deployment: Deployment) {
    if (alreadyLinked.has(deployment.name)) return;
    setDeploymentLinks((prev) => {
      const next = { ...prev };
      if (deployment.name in next) delete next[deployment.name];
      else next[deployment.name] = matchRegisteredId(registeredModels, deployment.model_name);
      return next;
    });
  }

  function handleRegisteredChange(deploymentName: string, value: string) {
    if (value === REGISTER_NEW) {
      const deployment = deployments.find((item) => item.name === deploymentName) ?? null;
      setRegisteringDeployment(deployment);
      return;
    }
    setDeploymentLinks((prev) => ({ ...prev, [deploymentName]: value }));
  }

  async function handleSave() {
    const trimmed = nameDraft.trim();
    if (!trimmed) {
      setError("Account name is required.");
      return;
    }
    const resource = resources.find((r) => r.resource_id === selectedResourceId);
    const payload: {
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
    } = {};
    if (trimmed !== account.name) payload.name = trimmed;
    const nextTag = ownerTagDraft.trim();
    const prevTag = (account.owner_tag ?? "").trim();
    if (nextTag !== prevTag) payload.owner_tag = nextTag;
    if (groupDraft !== normalizeGroup(account.group_tag)) payload.group_tag = groupDraft;
    if (useManualResource) {
      if (!manual.resourceName.trim()) {
        setError("Resource name is required.");
        return;
      }
      payload.resource_name = manual.resourceName.trim();
      payload.resource_group = manual.resourceGroup.trim();
      payload.endpoint = manual.endpoint.trim();
      payload.kind = manual.kind;
      payload.location = manual.location.trim();
      payload.resource_id = "";
    } else if (resource) {
      const sameResource =
        resource.resource_id === account.resource_id &&
        resource.resource_group === account.resource_group &&
        resource.name === account.resource_name &&
        resource.endpoint === account.endpoint &&
        resource.kind === account.kind &&
        resource.location === account.location;
      if (!sameResource) {
        payload.resource_id = resource.resource_id;
        payload.resource_group = resource.resource_group;
        payload.resource_name = resource.name;
        payload.endpoint = resource.endpoint;
        payload.kind = resource.kind;
        payload.location = resource.location;
      }
    }
    const grantRaw = useManualResource ? manual.creditsLimit : creditsLimitDraft;
    const grant = parseCreditGrant(grantRaw);
    if (Number.isNaN(grant)) {
      setError("Credit grant must be a number greater than 0.");
      return;
    }
    if (useManualResource) {
      if (grant == null) {
        setError("Set a credit grant in USD so alerts keep a cap until Azure credits load.");
        return;
      }
      if (grant !== account.credits_limit) payload.credits_limit = grant;
      payload.credits_limit_manual = true;
    } else if (keepManualGrant) {
      if (grant != null && grant !== account.credits_limit) payload.credits_limit = grant;
      payload.credits_limit_manual = true;
    } else if (account.credits_limit_manual) {
      payload.credits_limit_manual = false;
      if (grant != null && grant !== account.credits_limit) payload.credits_limit = grant;
    } else if (grant != null && grant !== account.credits_limit) {
      payload.credits_limit = grant;
    }
    const links = { ...deploymentLinks };
    if (manualDeploymentName.trim() && manualRegisteredId) {
      links[manualDeploymentName.trim()] = manualRegisteredId;
    }
    const incompleteLinks = Object.entries(links).filter(([, registeredId]) => !registeredId);
    if (incompleteLinks.length > 0) {
      setError("Pick a registered model for each selected deployment, or uncheck it.");
      return;
    }
    const hasAccountChanges = Object.keys(payload).length > 0;
    const hasNewLinks = Object.keys(links).length > 0;
    if (!hasAccountChanges && !hasNewLinks) {
      cancelEditing();
      return;
    }
    setError(null);
    try {
      if (hasAccountChanges) {
        await updateAccount.mutateAsync({ accountId: account.id, ...payload });
      }
      if (hasNewLinks) {
        const failed = await linkSelectedDeployments(createModel.mutateAsync, account.id, links);
        if (failed.length > 0) {
          setError(`Account saved, but could not link ${failed.join(", ")}.`);
          return;
        }
      }
      if (!useManualResource) {
        await syncAccount.mutateAsync(account.id).catch(() => undefined);
      }
      cancelEditing();
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? "Could not update this account.");
    }
  }

  const statusTone = account.last_sync_status === "success" ? "success" : account.last_sync_status === "error" ? "error" : "neutral";
  const isSaving = updateAccount.isPending || createModel.isPending || syncAccount.isPending;
  const isDiscovering = discover.isPending || modelsLoading || discoverDeployments.isPending;
  const email = accountEmail(account.email);

  return (
    <>
      <Card className="flex flex-col gap-3">
        <div className="flex items-start justify-between gap-3">
          {isEditing ? (
            <div className="flex min-w-0 flex-1 flex-col gap-3">
              <div className="flex items-center gap-2">
                <Input
                  autoFocus
                  value={nameDraft}
                  onChange={(e) => setNameDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Escape") cancelEditing();
                  }}
                  className="py-1.5"
                />
                <button
                  type="button"
                  onClick={handleSave}
                  disabled={isSaving}
                  className="text-emerald-400 hover:text-emerald-300 disabled:opacity-60"
                  aria-label="Save account"
                >
                  {isSaving ? <Spinner className="h-4 w-4" /> : <Check size={16} />}
                </button>
                <button type="button" onClick={cancelEditing} className="text-gray-500 hover:text-gray-300" aria-label="Cancel">
                  <X size={16} />
                </button>
              </div>
              <OwnerTagField value={ownerTagDraft} onChange={setOwnerTagDraft} id={`edit-owner-tag-${account.id}`} compact />
              <GroupTagField value={groupDraft} onChange={setGroupDraft} id={`edit-group-tag-${account.id}`} compact />
              <div className="flex items-end gap-3">
                <div className="min-w-0 flex-1">
                  {!useManualResource ? (
                    <Select
                      label="Resource"
                      value={selectedResourceId}
                      onChange={(e) => handleResourceChange(e.target.value)}
                      disabled={discover.isPending || resources.length === 0}
                    >
                      {resources.length === 0 ? (
                        <option value={account.resource_id}>
                          {account.resource_name} ({account.kind}, {account.location})
                        </option>
                      ) : (
                        resources.map((resource) => (
                          <option key={resource.resource_id} value={resource.resource_id}>
                            {resource.name} ({resource.kind}, {resource.location})
                          </option>
                        ))
                      )}
                    </Select>
                  ) : (
                    <ManualResourceFields values={manual} onChange={(patch) => setManual((prev) => ({ ...prev, ...patch }))} />
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => void retryDiscover()}
                  disabled={isDiscovering}
                  className="mb-1.5 shrink-0 text-gray-500 hover:text-gray-200 disabled:opacity-50"
                  aria-label="Retry Azure discover"
                  title="Retry Azure discover"
                >
                  {isDiscovering ? <Spinner className="h-4 w-4" /> : <RefreshCw size={16} />}
                </button>
              </div>
              {!useManualResource && (
                <>
                  <Input
                    label="Credit grant (USD)"
                    type="number"
                    min={0}
                    step="1"
                    placeholder="e.g. 1000"
                    value={creditsLimitDraft}
                    onChange={(e) => setCreditsLimitDraft(e.target.value)}
                  />
                  <label className="flex items-start gap-2 text-xs text-gray-400">
                    <input
                      type="checkbox"
                      checked={keepManualGrant}
                      onChange={(e) => setKeepManualGrant(e.target.checked)}
                      className="mt-0.5 h-4 w-4 rounded border-surface-border bg-surface text-accent focus:ring-accent"
                    />
                    <span>
                      Keep this grant for alerts. Uncheck so the next Azure sync replaces it with live credits.
                    </span>
                  </label>
                  <button
                    type="button"
                    onClick={() => setUseManualResource(true)}
                    className="self-start text-xs text-gray-400 hover:text-gray-200"
                  >
                    Enter resource manually
                  </button>
                </>
              )}
              {useManualResource && (
                <button
                  type="button"
                  onClick={() => void retryDiscover()}
                  className="self-start text-xs text-gray-400 hover:text-gray-200"
                >
                  Retry Azure discover
                </button>
              )}
              {!useManualResource && (
                <DeploymentLinkPicker
                  deployments={deployments}
                  isLoading={discover.isPending || modelsLoading || discoverDeployments.isPending}
                  alreadyLinked={alreadyLinked}
                  registeredModels={registeredModels}
                  links={deploymentLinks}
                  onToggle={toggleDeployment}
                  onRegisteredChange={handleRegisteredChange}
                />
              )}
              {(useManualResource || deployments.length === 0) && (
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <Input
                    label="Deployment name (manual)"
                    placeholder="e.g. FW-Kimi-K3"
                    value={manualDeploymentName}
                    onChange={(e) => setManualDeploymentName(e.target.value)}
                  />
                  <Select
                    label="Registered model"
                    value={manualRegisteredId}
                    onChange={(e) => {
                      if (e.target.value === REGISTER_NEW) {
                        setRegisteringDeployment({
                          name: manualDeploymentName || "deployment",
                          model_name: manualDeploymentName,
                          model_version: "",
                          sku: "",
                          capacity: 0,
                        });
                        return;
                      }
                      setManualRegisteredId(e.target.value);
                    }}
                  >
                    <option value="">Select a registered model</option>
                    {(registeredModels ?? []).map((model) => (
                      <option key={model.id} value={model.id}>
                        {model.name}
                      </option>
                    ))}
                    <option value={REGISTER_NEW}>+ Register a new model...</option>
                  </Select>
                </div>
              )}
              {error && <p className="break-words text-xs text-red-400">{error}</p>}
            </div>
          ) : (
            <div className="min-w-0 flex-1">
              <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                <p className="max-w-full truncate font-medium text-gray-100">{account.name}</p>
                {tier !== "other" && (
                  <Badge tone="neutral" className="shrink-0" title="Azure credit grant">
                    {tier}
                  </Badge>
                )}
                {account.owner_tag && (
                  <Badge tone="info" className="max-w-[8rem] shrink-0 truncate" title="Tag">
                    {account.owner_tag}
                  </Badge>
                )}
                {account.has_foundry && (
                  <Badge tone="success" className="shrink-0">
                    Foundry
                  </Badge>
                )}
                {account.incubation && (
                  <Badge tone="warning" className="shrink-0" title="Basic model is running while this account waits for a quota upgrade">
                    Incubation
                  </Badge>
                )}
                <GroupBadge group={account.group_tag} channel={account.new_api_name} />
                {focusedChannel?.role === "gpt" && (
                  <Badge tone="info" className="shrink-0">
                    GPT
                  </Badge>
                )}
                {account.banned && (
                  <Badge tone="error" className="shrink-0" title="Banned — Join, deploy, incubation, and quota upgrades stay off until unbanned">
                    Banned
                  </Badge>
                )}
                {account.blocked && <BlockedBadge />}
                {lead && !readOnly && (
                  <button type="button" onClick={startEditing} className="text-gray-600 hover:text-gray-300" aria-label="Edit account">
                    <Pencil size={12} />
                  </button>
                )}
              </div>
              {(focusedChannel?.name || account.new_api_name) && (
                <p className="truncate text-[11px] text-gray-400" title="NewAPI channel">
                  {focusedChannel?.name || account.new_api_name}
                </p>
              )}
              {lead && !readOnly && !account.banned && (tier === "10k" || tier === "1k") && (
                <Link
                  to={`/deploy-gpt?account=${account.id}`}
                  className="mt-0.5 inline-flex text-[11px] font-medium text-teal-300 hover:text-teal-100"
                >
                  Deploy GPT
                </Link>
              )}
              {email && (
                <p className="truncate text-xs text-gray-400" title={email}>
                  {email}
                </p>
              )}
              <p className="truncate text-xs text-gray-500">
                {account.resource_name} - {account.location}
                {account.credits_limit_manual ? " · manual grant" : ""}
              </p>
              {(visiblePortals.length > 0 || gatewayOff) && (
                <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                  {gatewayOff && <Badge tone="warning">gateway disabled</Badge>}
                  {visiblePortals.map((portal) => {
                    const status = portalStatus(portal);
                    const enabled = status === 1;
                    const unknown = status == null;
                    const isPending =
                      (setGatewayStatus.isPending || setChannelStatus.isPending) && pendingPortal === portal;
                    const enableBlocked = (Boolean(account.blocked) || Boolean(account.banned)) && !enabled;
                    return (
                      <button
                        key={portal}
                        type="button"
                        onClick={() => handleGatewayToggle(!enabled, portal)}
                        disabled={readOnly || setGatewayStatus.isPending || setChannelStatus.isPending || unknown || enableBlocked}
                        title={
                          unknown
                            ? `${portal} status unknown — wait for the next NewAPI sync`
                            : enableBlocked
                              ? account.banned
                                ? "Unban this name before enabling"
                                : "Unblock this account on Alerts before enabling"
                              : `${enabled ? "Disable" : "Enable"} ${focusedChannel?.name || `the ${portal} channel`}`
                        }
                        className={
                          unknown
                            ? "inline-flex items-center gap-1 rounded-md border border-amber-500/30 bg-amber-500/10 px-1.5 py-0.5 text-[10px] font-medium text-amber-200 disabled:opacity-70"
                            : enabled
                              ? "inline-flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-1.5 py-0.5 text-[10px] font-medium text-emerald-300 transition-colors hover:border-red-500/40 hover:bg-red-500/10 hover:text-red-300 disabled:opacity-60"
                              : "inline-flex items-center gap-1 rounded-md border border-gray-600/50 bg-gray-500/10 px-1.5 py-0.5 text-[10px] font-medium text-gray-400 transition-colors hover:border-emerald-500/40 hover:bg-emerald-500/10 hover:text-emerald-300 disabled:opacity-60"
                        }
                      >
                        {isPending ? <Spinner className="h-3 w-3" /> : <Power size={10} />}
                        {portal} {unknown ? "?" : enabled ? "on" : "off"}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          )}
          {!isEditing && (
            <Badge tone={statusTone} className="shrink-0">
              {account.last_sync_status ?? "not synced"}
            </Badge>
          )}
        </div>
        {!isEditing && (
          <>
            <div className="flex flex-col gap-1">
              {account.endpoint ? <CopyValueRow label="Endpoint" value={account.endpoint} /> : null}
              <AccountApiKeyRow accountId={account.id} apiKey={apiKey} onApiKey={setApiKey} />
            </div>
            <div className="flex flex-col gap-1">
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="truncate text-gray-500">Credits remaining</span>
                <div className="flex shrink-0 items-center gap-1.5">
                  <span className={`tabular-nums ${hasMonetaryCredits(account) ? "text-gray-200" : "text-gray-600"}`}>
                    {formatCreditBalance(account)}
                  </span>
                  {!readOnly && (
                  <button
                    type="button"
                    onClick={handleSync}
                    disabled={syncAccount.isPending}
                    className="text-gray-600 hover:text-gray-300 disabled:opacity-50"
                    aria-label="Refresh credits"
                  >
                    {syncAccount.isPending ? <Spinner className="h-3 w-3" /> : <RefreshCw size={12} />}
                  </button>
                  )}
                </div>
              </div>
              {creditOutstanding(account) != null && (
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="text-gray-500">Outstanding</span>
                  <span className="tabular-nums text-amber-300">{formatCurrency(creditOutstanding(account)!, account.credits_currency || "USD")}</span>
                </div>
              )}
              {account.new_api_cost_usd != null && (
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="text-gray-500">NewAPI spend</span>
                  <span className="text-right">
                    <span className="tabular-nums text-cyan-300">
                      {formatCurrency(split && focusedChannel ? focusedChannel.spend_usd : account.new_api_cost_usd, "USD")}
                    </span>
                    {split && lead && account.new_api_cost_usd != null && (
                      <span className="mt-0.5 block text-[11px] text-gray-500">
                        combined {formatCurrency(account.new_api_cost_usd, "USD")}
                      </span>
                    )}
                    {!split && account.new_api_cost_o1_usd != null && account.new_api_cost_o2_usd != null && (
                      <span className="mt-0.5 block text-[11px] text-gray-500">
                        O1 {formatCurrency(account.new_api_cost_o1_usd, "USD")} + O2{" "}
                        {formatCurrency(account.new_api_cost_o2_usd, "USD")}
                      </span>
                    )}
                  </span>
                </div>
              )}
              {(account.new_api_weight != null || account.new_api_priority != null) && (
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="text-gray-500">Gateway weight / priority</span>
                  <span className="tabular-nums text-gray-200">
                    {account.new_api_weight ?? "—"} / {account.new_api_priority ?? "—"}
                  </span>
                </div>
              )}
            </div>
            <p className="truncate text-xs text-gray-500">
              Last synced {formatRelative(account.last_synced_at)}
              {account.last_synced_at && (
                <span className="hidden text-gray-600 sm:inline"> · {formatDateTime(account.last_synced_at)}</span>
              )}
            </p>
            {error && <p className="break-words text-xs text-red-400">{error}</p>}
            {account.last_sync_error && <p className="break-words text-xs text-red-400">{account.last_sync_error}</p>}
            {testResult && (
              <p className={`break-words text-xs ${testOk ? "text-accent" : "text-red-400"}`}>{testResult}</p>
            )}
            {lead && <FoundryQuotaPanel account={account} readOnly={readOnly || Boolean(account.banned)} />}
            {!readOnly && (
            <div className="mt-2 flex flex-wrap gap-2">
              <Button variant="secondary" className="px-3 py-1.5 text-xs" onClick={handleTest} isLoading={testAccount.isPending}>
                <PlugZap size={14} /> Test
              </Button>
              <Button variant="secondary" className="px-3 py-1.5 text-xs" onClick={handleSync} isLoading={syncAccount.isPending}>
                <RefreshCw size={14} /> Sync now
              </Button>
              {lead && (
                <Button
                  variant="secondary"
                  className="px-3 py-1.5 text-xs"
                  onClick={handleBan}
                  isLoading={setBanned.isPending}
                  disabled={!account.owner_tag}
                  title={account.owner_tag ? undefined : "Add a name tag before banning"}
                >
                  <Ban size={14} /> {account.banned ? "Unban" : "Ban"}
                </Button>
              )}
              {lead && !account.banned && (
                <Button
                  variant="secondary"
                  className="px-3 py-1.5 text-xs"
                  onClick={handleRotateKey}
                  isLoading={rotateKey.isPending}
                  title="Regenerate the Foundry API key and update NewAPI"
                >
                  <KeyRound size={14} /> Rotate keys
                </Button>
              )}
              {lead && !account.banned && resourceMissing(account.last_sync_error) && (
                <Button
                  variant="secondary"
                  className="px-3 py-1.5 text-xs"
                  onClick={handleRedeploy}
                  isLoading={redeployAccount.isPending}
                  title="Recreate the Foundry stack and retarget the existing NewAPI channel"
                >
                  <Rocket size={14} /> Redeploy
                </Button>
              )}
              {lead && (
                <Button variant="danger" className="ml-auto px-2.5 py-1.5" onClick={handleDelete} isLoading={deleteAccount.isPending}>
                  <Trash2 size={14} />
                </Button>
              )}
            </div>
            )}
          </>
        )}
      </Card>

      <RegisterModelModal
        isOpen={registeringDeployment !== null}
        onClose={() => setRegisteringDeployment(null)}
        initialName={registeringDeployment?.model_name}
        onRegistered={(id) => {
          if (!registeringDeployment) return;
          if (deployments.some((item) => item.name === registeringDeployment.name)) {
            setDeploymentLinks((prev) => ({ ...prev, [registeringDeployment.name]: String(id) }));
          } else {
            setManualRegisteredId(String(id));
          }
        }}
      />
    </>
  );
}

function AccountApiKeyRow({
  accountId,
  apiKey,
  onApiKey,
}: {
  accountId: number;
  apiKey: string | null;
  onApiKey: (key: string) => void;
}) {
  const reveal = useRevealAccountApiKey();
  const [visible, setVisible] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (apiKey) setVisible(true);
  }, [apiKey]);

  async function ensureKey(): Promise<string | null> {
    if (apiKey) return apiKey;
    try {
      const data = await reveal.mutateAsync(accountId);
      onApiKey(data.api_key);
      setError(null);
      return data.api_key;
    } catch (err: any) {
      setError(err?.response?.data?.detail ?? "Could not load this API key.");
      return null;
    }
  }

  async function handleReveal() {
    if (visible) {
      setVisible(false);
      return;
    }
    const value = await ensureKey();
    if (value) setVisible(true);
  }

  async function handleCopy() {
    const value = await ensureKey();
    if (!value) return;
    if (await copyText(value)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    }
  }

  const display = visible && apiKey ? apiKey : "••••••••••••••••";
  const busy = reveal.isPending;

  return (
    <div className="flex flex-col gap-0.5">
      <div className="flex items-center justify-between gap-2 text-xs">
        <span className="shrink-0 text-gray-500">API key</span>
        <div className="flex min-w-0 items-center gap-1.5">
          <span
            className="min-w-0 flex-1 truncate font-mono text-gray-300"
            title={visible && apiKey ? apiKey : undefined}
          >
            {display}
          </span>
          <button
            type="button"
            onClick={() => void handleReveal()}
            disabled={busy}
            className="text-gray-600 hover:text-gray-300 disabled:opacity-50"
            aria-label={visible ? "Hide API key" : "Reveal API key"}
            title={visible ? "Hide API key" : "Reveal API key"}
          >
            {busy ? <Spinner className="h-3 w-3" /> : visible ? <EyeOff size={12} /> : <Eye size={12} />}
          </button>
          <button
            type="button"
            onClick={() => void handleCopy()}
            disabled={busy}
            className="text-gray-600 hover:text-gray-300 disabled:opacity-50"
            aria-label="Copy API key"
            title="Copy API key"
          >
            {copied ? <Check size={12} className="text-emerald-400" /> : <Copy size={12} />}
          </button>
        </div>
      </div>
      {error && <p className="break-words text-[11px] text-red-400">{error}</p>}
    </div>
  );
}

function CopyValueRow({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    if (await copyText(value)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    }
  }

  return (
    <div className="flex items-center justify-between gap-2 text-xs">
      <span className="shrink-0 text-gray-500">{label}</span>
      <div className="flex min-w-0 items-center gap-1.5">
        <span className="min-w-0 flex-1 truncate font-mono text-gray-300" title={value}>
          {value}
        </span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="text-gray-600 hover:text-gray-300"
          aria-label={`Copy ${label.toLowerCase()}`}
          title={`Copy ${label.toLowerCase()}`}
        >
          {copied ? <Check size={12} className="text-emerald-400" /> : <Copy size={12} />}
        </button>
      </div>
    </div>
  );
}

function accountEmail(value?: string | null): string {
  const text = (value || "").trim();
  return text.includes("@") && !text.includes(" ") ? text : "";
}

function resourceMissing(error?: string | null) {
  const text = (error || "").toLowerCase();
  return (
    text.includes("was not found") ||
    text.includes("could not be found") ||
    text.includes("does not exist") ||
    text.includes("resourcenotfound") ||
    text.includes("resourcegroupnotfound")
  );
}

function hasMonetaryCredits(account: Account): boolean {
  return account.credits_available && account.credits_unit === "currency";
}

function formatCreditBalance(account: Account): string {
  if (!hasMonetaryCredits(account) || account.credits_remaining == null) return "Unavailable";
  const currency = account.credits_currency || "USD";
  const remaining = formatCurrency(account.credits_remaining, currency);
  if (account.credits_limit != null) return `${remaining} / ${formatCurrency(account.credits_limit, currency)}`;
  return remaining;
}

function creditOutstanding(account: Account): number | null {
  if (!hasMonetaryCredits(account)) return null;
  if (account.credits_used != null) return Math.max(account.credits_used, 0);
  if (account.credits_limit != null && account.credits_remaining != null) {
    return Math.max(account.credits_limit - account.credits_remaining, 0);
  }
  return null;
}
