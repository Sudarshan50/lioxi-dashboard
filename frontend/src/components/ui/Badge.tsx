import clsx from "clsx";
import { ReactNode } from "react";

type Tone = "success" | "error" | "neutral" | "warning" | "info";

const toneClasses: Record<Tone, string> = {
  success: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30",
  error: "bg-red-500/15 text-red-400 border-red-500/30",
  neutral: "bg-gray-500/15 text-gray-400 border-gray-500/30",
  warning: "bg-amber-500/15 text-amber-400 border-amber-500/30",
  info: "bg-cyan-400/10 text-cyan-200 border-cyan-300/30",
};

export default function Badge({
  tone = "neutral",
  className,
  title,
  children,
}: {
  tone?: Tone;
  className?: string;
  title?: string;
  children: ReactNode;
}) {
  return (
    <span
      title={title}
      className={clsx("inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium", toneClasses[tone], className)}
    >
      {children}
    </span>
  );
}
