import { useEffect, useRef, type ReactNode } from 'react';
import { cn } from '@/lib/cn';
import { Button } from './button';

/**
 * A modal built on the native `<dialog>` element.
 *
 * `showModal()` gives us, for free and correctly: an inert background, a focus
 * trap, Escape to dismiss, and the top layer above every z-index in the app.
 * What it does not give us is focus *return*, which is the one thing a keyboard
 * user notices most — so the trigger is remembered here and refocused on close.
 */
export function Dialog({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  className,
  labelledBy,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  description?: string;
  children?: ReactNode;
  footer?: ReactNode;
  className?: string;
  labelledBy?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const restoreTo = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const element = ref.current;
    if (!element) return;

    if (open && !element.open) {
      restoreTo.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      element.showModal();
    } else if (!open && element.open) {
      element.close();
    }
  }, [open]);

  useEffect(() => {
    const element = ref.current;
    if (!element) return;

    const handleCancel = (event: Event) => {
      // Let Escape route through React so the parent's state stays the source
      // of truth for "is this open".
      event.preventDefault();
      onClose();
    };
    const handleClose = () => {
      restoreTo.current?.focus({ preventScroll: true });
      restoreTo.current = null;
    };

    element.addEventListener('cancel', handleCancel);
    element.addEventListener('close', handleClose);
    return () => {
      element.removeEventListener('cancel', handleCancel);
      element.removeEventListener('close', handleClose);
    };
  }, [onClose]);

  const titleId = labelledBy ?? 'dialog-title';
  const descriptionId = description ? 'dialog-description' : undefined;

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
      className={cn(
        'm-auto w-[min(440px,calc(100vw-32px))] rounded-card border border-line-strong bg-surface p-0 text-ink',
        'shadow-2xl',
        className,
      )}
    >
      <div className="flex flex-col gap-2 p-4">
        <h2 id={titleId} className="text-body font-semibold text-ink">
          {title}
        </h2>
        {description ? (
          <p id={descriptionId} className="max-w-prose text-dense text-muted">
            {description}
          </p>
        ) : null}
        {children}
      </div>
      {footer ? <div className="flex items-center justify-end gap-2 border-t border-line p-3">{footer}</div> : null}
    </dialog>
  );
}

/**
 * Confirmation for a destructive action.
 *
 * The least destructive choice is focused on open, the destructive one is
 * labelled with the verb ("Delete rabbit hole"), and nothing is deleted until
 * it is pressed.
 */
export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  cancelLabel = 'Cancel',
  busy = false,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  title: string;
  description: string;
  confirmLabel: string;
  cancelLabel?: string;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const cancelRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (open) {
      const handle = window.setTimeout(() => cancelRef.current?.focus(), 0);
      return () => window.clearTimeout(handle);
    }
    return undefined;
  }, [open]);

  return (
    <Dialog
      open={open}
      onClose={onCancel}
      title={title}
      description={description}
      footer={
        <>
          <button
            ref={cancelRef}
            type="button"
            onClick={onCancel}
            className={cn(
              'inline-flex h-8 items-center rounded-control border border-line-strong bg-raised px-3 text-dense text-ink',
              'transition-colors duration-[180ms] ease-out hover:border-line-bright hover:bg-lift',
            )}
          >
            {cancelLabel}
          </button>
          <Button variant="danger" onClick={onConfirm} disabled={busy}>
            {busy ? 'Working…' : confirmLabel}
          </Button>
        </>
      }
    />
  );
}
