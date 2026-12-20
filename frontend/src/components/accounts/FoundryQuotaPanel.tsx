import { ChevronRight, RefreshCw, Rocket } from "lucide-react";
import { useState } from "react";

import Badge from "@/components/ui/Badge";
import Button from "@/components/ui/Button";
import Modal from "@/components/ui/Modal";
import { useDeployFoundryModel, useRetryFoundry } from "@/hooks/useAccounts";
import { toastError } from "@/lib/toast";
import { Account, FoundryModel } from "@/types";

const MODEL_ORDER = [
  "gpt-5.5",
  "gpt-5.6-sol",
  "gpt-5.6-terra",
  "gpt-5.6-luna",
  "gpt-6-astra",
  "gpt-6-sol",
  "gpt-6-luna",
  "gpt-6.1-sol",
  "gpt-6.2-astra",
  "gpt-6.2-sol",
  "gpt-6.3-astra",
  "FW-Kimi-K3",
  "Kimi-K3.1-Pro",
];

function exact(value: number | null | undefined): string {
  if (value == null) return "—";
  return value.toLocaleString("en-US");
}

function rank(model: FoundryModel): number {
  const index = MODEL_ORDER.indexOf(model.model_name);
  return index === -1 ? MODEL_ORDER.length : index;
}

function needsRetry(model: FoundryModel): boolean {
  return model.state === "failed" || (model.state === "succeeded" && !model.ping_ok);
}

function statusTone(model: FoundryModel): "success" | "error" | "warning" | "info" | "neutral" {
  if (model.state === "succeeded" && model.ping_ok) return "success";
  if (needsRetry(model)) return "error";
  if (model.state === "available") return "info";
  if (model.state === "unavailable") return "neutral";
  return "warning";
}

function statusLabel(model: FoundryModel): string {
  if (model.state === "succeeded" && model.ping_ok) return "Live";
  if (model.state === "succeeded") return "Ping failed";
  if (model.state === "failed") return "Failed";
  if (model.state === "available") return "Ready";
  if (model.state === "unavailable") return "No quota";
  return model.state;
}

function ModelRow({
  model,
  readOnly,
  deploying,
  busy,
  onDeploy,
}: {
  model: FoundryModel;
  readOnly: boolean;
  deploying: boolean;
  busy: boolean;
  onDeploy: (name: string) => void;
}) {
  return (
    <div className="border-b border-white/[0.05] py-3 last:border-0">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="truncate font-medium text-gray-100">{model.model_name}</p>
          <p className="truncate text-[11px] text-gray-500">{model.error || model.sku || model.model_version || " "}</p>
        </div>
        <Badge tone={statusTone(model)} className="shrink-0">
          {statusLabel(model)}
        </Badge>
      </div>
      <div className="mt-2 grid grid-cols-2 gap-2">
        <div className="min-w-0 rounded-lg bg-white/[0.03] px-2.5 py-1.5">
          <p className="text-[10px] uppercase tracking-wide text-gray-500">TPM</p>
          <p className="truncate text-sm tabular-nums text-gray-100">{exact(model.tpm)}</p>
        </div>
        <div className="min-w-0 rounded-lg bg-white/[0.03] px-2.5 py-1.5">
          <p className="text-[10px] uppercase tracking-wide text-gray-500">RPM</p>
          <p className="truncate text-sm tabular-nums text-gray-100">{exact(model.rpm)}</p>
        </div>
      </div>
      {!readOnly && model.state === "available" && (
        <Button
          variant="secondary"
          className="mt-2 w-full px-2.5 py-1.5 text-xs sm:w-auto"
          onClick={() => onDeploy(model.model_name)}
          isLoading={deploying}
          disabled={busy}
        >
          <Rocket size={13} /> Deploy
        </Button>
      )}
    </div>
  );
}

export default function FoundryQuotaPanel({
  account,
  readOnly = false,
  showAccount = false,
}: {
  account: Account;
  readOnly?: boolean;
  showAccount?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const models = [...(account.foundry_models ?? [])].sort((a, b) => rank(a) - rank(b));
  const deploy = useDeployFoundryModel();
  const retry = useRetryFoundry();
  if (models.length === 0) return null;

  const live = models.filter((model) => model.state === "succeeded" && model.ping_ok);
  const failed = models.filter(needsRetry);
  const ready = models.filter((model) => model.state === "available");
  const unavailable = models.filter((model) => model.state === "unavailable");
  const sharedTpm = live.length > 0 && live.every((model) => model.tpm === live[0].tpm) ? live[0].tpm : null;
  const summary = [
    `${live.length} live`,
    sharedTpm != null ? `${exact(sharedTpm)} TPM` : "",
    failed.length ? `${failed.length} need retry` : "",
    ready.length ? `${ready.length} to deploy` : "",
  ]
    .filter(Boolean)
    .join(" · ");

  async function deployOne(modelName: string) {
    try {
      await deploy.mutateAsync({ accountId: account.id, modelName });
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? `Could not deploy ${modelName}.`);
    }
  }

  async function retryFailed() {
    try {
      await retry.mutateAsync(account.id);
    } catch (err: any) {
      toastError(err?.response?.data?.detail ?? "Could not retry the failed models.");
    }
  }

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="flex w-full items-center justify-between gap-3 rounded-xl border border-white/[0.07] bg-white/[0.03] px-3 py-2 text-left transition hover:border-accent/40 hover:bg-white/[0.05]"
      >
        <span className="min-w-0">
          {showAccount ? (
            <span className="flex items-center gap-2">
              <span className="truncate text-sm font-medium text-gray-100">{account.name}</span>
              {account.owner_tag && (
                <Badge tone="info" className="max-w-[8rem] shrink-0 truncate">
                  {account.owner_tag}
                </Badge>
              )}
              {account.banned && (
                <Badge tone="error" className="shrink-0">
                  Banned
                </Badge>
              )}
            </span>
          ) : (
            <span className="block text-[11px] font-medium uppercase tracking-[0.12em] text-gray-500">Model quota</span>
          )}
          <span className="mt-0.5 block text-xs leading-5 text-gray-300">{summary}</span>
        </span>
        <ChevronRight size={16} className="shrink-0 text-gray-500" />
      </button>

      <Modal
        title={account.owner_tag ? `${account.name} · ${account.owner_tag}` : account.name}
        isOpen={open}
        onClose={() => setOpen(false)}
        widthClassName="max-w-2xl"
      >
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm text-gray-400">
            {summary}
            {account.quota_watch ? " · watching TPM/RPM" : ""}
            {account.banned ? " · Banned" : ""}
          </p>
          {!readOnly && failed.length > 0 && (
            <Button variant="secondary" className="px-3 py-1.5 text-xs" onClick={() => void retryFailed()} isLoading={retry.isPending}>
              <RefreshCw size={13} /> Retry failed
            </Button>
          )}
        </div>

        {live.length > 0 && (
          <section>
            <h3 className="text-[11px] font-medium uppercase tracking-[0.14em] text-gray-500">Deployed</h3>
            {live.map((model) => (
              <ModelRow key={model.model_name} model={model} readOnly={readOnly} deploying={false} busy={false} onDeploy={deployOne} />
            ))}
          </section>
        )}

        {failed.length > 0 && (
          <section className="mt-5">
            <h3 className="text-[11px] font-medium uppercase tracking-[0.14em] text-red-300/80">Needs attention</h3>
            {failed.map((model) => (
              <ModelRow
                key={model.model_name}
                model={model}
                readOnly={readOnly}
                deploying={false}
                busy={retry.isPending}
                onDeploy={deployOne}
              />
            ))}
          </section>
        )}

        {ready.length > 0 && (
          <section className="mt-5">
            <h3 className="text-[11px] font-medium uppercase tracking-[0.14em] text-gray-500">Not deployed</h3>
            {ready.map((model) => (
              <ModelRow
                key={model.model_name}
                model={model}
                readOnly={readOnly}
                deploying={deploy.isPending && deploy.variables?.modelName === model.model_name}
                busy={deploy.isPending || retry.isPending}
                onDeploy={(name) => void deployOne(name)}
              />
            ))}
          </section>
        )}

        {unavailable.length > 0 && (
          <details className="mt-5 rounded-xl border border-white/[0.06] px-3 py-2">
            <summary className="cursor-pointer text-sm text-gray-400">
              {unavailable.length} model{unavailable.length === 1 ? "" : "s"} with no quota
            </summary>
            <div className="mt-1">
              {unavailable.map((model) => (
                <ModelRow key={model.model_name} model={model} readOnly deploying={false} busy={false} onDeploy={deployOne} />
              ))}
            </div>
          </details>
        )}
      </Modal>
    </>
  );
}
