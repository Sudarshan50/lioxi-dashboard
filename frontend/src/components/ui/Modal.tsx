import { X } from "lucide-react";
import { ReactNode } from "react";
import { createPortal } from "react-dom";

interface ModalProps {
  title: ReactNode;
  isOpen: boolean;
  onClose: () => void;
  children: ReactNode;
  widthClassName?: string;
}

export default function Modal({ title, isOpen, onClose, children, widthClassName = "max-w-lg" }: ModalProps) {
  if (!isOpen) return null;
  // Portal to <body>: ancestors with transform/backdrop-filter (glassy cards,
  // fade-up animation) would otherwise become the containing block for
  // position:fixed and trap the overlay inside the card.
  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-end justify-center overflow-y-auto bg-black/60 p-3 backdrop-blur-sm sm:items-center sm:p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className={`flex max-h-[min(90vh,100%)] min-h-0 w-full min-w-0 ${widthClassName} flex-col overflow-hidden rounded-2xl border border-surface-border bg-surface-raised p-4 shadow-card transition-[max-width] duration-500 ease-out sm:p-6`}
      >
        <div className="mb-4 flex shrink-0 items-start justify-between gap-3 sm:mb-5">
          <h2 className="min-w-0 flex-1 break-words text-lg font-semibold text-gray-100">{title}</h2>
          <button onClick={onClose} className="shrink-0 rounded-md p-1 text-gray-400 hover:bg-surface-border hover:text-gray-100">
            <X size={18} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden pr-1">{children}</div>
      </div>
    </div>,
    document.body
  );
}
