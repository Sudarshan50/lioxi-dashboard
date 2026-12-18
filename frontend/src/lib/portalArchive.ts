export const PORTAL_ARCHIVE_LABEL = "FM-Sept-Dec";

/** "FM-Sept-Dec" -> { code: "FM", period: "Sept – Dec" }. */
export function presentArchive(label: string): { code: string; period: string } {
  const [code, ...rest] = label.split("-").filter(Boolean);
  if (!code || rest.length === 0) return { code: label, period: "" };
  return { code, period: rest.join(" – ") };
}

const STORAGE_KEY = "lioxi.portalArchive";

function readStored(): string | null {
  try {
    const value = localStorage.getItem(STORAGE_KEY);
    return value === PORTAL_ARCHIVE_LABEL ? value : null;
  } catch {
    return null;
  }
}

let current = readStored();

export function portalArchiveLabel(): string | null {
  return current;
}

export function persistPortalArchive(label: string | null): void {
  current = label;
  try {
    if (label) localStorage.setItem(STORAGE_KEY, label);
    else localStorage.removeItem(STORAGE_KEY);
  } catch {
    // The header still follows the in-memory value for this tab.
  }
}
