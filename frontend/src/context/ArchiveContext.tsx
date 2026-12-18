import { createContext, useContext, useState, type ReactNode } from "react";

import { queryClient } from "@/lib/queryClient";
import { persistPortalArchive, portalArchiveLabel } from "@/lib/portalArchive";

interface ArchiveContextValue {
  label: string | null;
  readOnly: boolean;
  setArchive: (label: string | null) => void;
}

const ArchiveContext = createContext<ArchiveContextValue>({
  label: null,
  readOnly: false,
  setArchive: () => undefined,
});

export function ArchiveProvider({ children }: { children: ReactNode }) {
  const [label, setLabel] = useState<string | null>(portalArchiveLabel);

  function setArchive(next: string | null) {
    if (next === label) return;
    persistPortalArchive(next);
    setLabel(next);
    void queryClient.invalidateQueries();
  }

  return (
    <ArchiveContext.Provider value={{ label, readOnly: label != null, setArchive }}>
      {children}
    </ArchiveContext.Provider>
  );
}

export function usePortalArchive(): ArchiveContextValue {
  return useContext(ArchiveContext);
}

export function usePortalReadOnly(): boolean {
  return usePortalArchive().readOnly;
}
