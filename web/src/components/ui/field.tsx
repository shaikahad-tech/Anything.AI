import { useId, type ChangeEventHandler, type InputHTMLAttributes, type ReactNode } from 'react';
import { cn } from '@/lib/cn';
import { CheckIcon } from '@/components/icons';

/**
 * Form controls.
 *
 * Every control routes its label, hint and error through `FieldShell`, so the
 * `htmlFor`/`id`/`aria-describedby`/`aria-invalid` wiring is written once and
 * cannot be forgotten on a new field. Errors are announced (`role="alert"`) and
 * are never colour-only — the message is always present as text.
 */

export function FieldShell({
  id,
  label,
  hint,
  error,
  required,
  aside,
  children,
  className,
}: {
  id: string;
  label: string;
  hint?: string;
  error?: string | null;
  required?: boolean;
  aside?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const hintId = hint ? `${id}-hint` : undefined;
  const errorId = error ? `${id}-error` : undefined;

  return (
    <div className={cn('flex flex-col gap-1.5', className)}>
      <div className="flex items-baseline justify-between gap-2">
        <label htmlFor={id} className="text-meta text-muted">
          {label}
          {required ? (
            <span aria-hidden="true" className="ml-0.5 text-danger">
              *
            </span>
          ) : null}
        </label>
        {aside}
      </div>
      {children}
      {error ? (
        <p id={errorId} role="alert" className="text-micro text-danger">
          {error}
        </p>
      ) : hint ? (
        <p id={hintId} className="max-w-prose text-micro text-line-bright">
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export interface TextFieldProps
  extends Omit<InputHTMLAttributes<HTMLInputElement>, 'id' | 'onChange' | 'value' | 'size'> {
  id: string;
  label: string;
  value: string;
  onChange: ChangeEventHandler<HTMLInputElement>;
  hint?: string;
  error?: string | null;
  aside?: ReactNode;
}

export function TextField({
  id,
  label,
  value,
  onChange,
  hint,
  error,
  aside,
  required,
  className,
  ...rest
}: TextFieldProps) {
  return (
    <FieldShell
      id={id}
      label={label}
      hint={hint}
      error={error}
      required={required}
      aside={aside}
    >
      <input
        id={id}
        value={value}
        onChange={onChange}
        required={required}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-error` : hint ? `${id}-hint` : undefined}
        className={cn(
          'h-8 w-full rounded-control border bg-raised px-2 text-[16px] text-ink',
          'placeholder:text-muted/70 sm:text-dense',
          'transition-colors duration-[180ms] ease-out',
          error
            ? 'border-danger/60 hover:border-danger'
            : 'border-line-strong hover:border-line-bright focus:border-accent',
          'disabled:border-line disabled:bg-base disabled:text-muted',
          className,
        )}
        {...rest}
      />
    </FieldShell>
  );
}

export interface SelectOption {
  value: string;
  label: string;
}

export interface SelectFieldProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  hint?: string;
  error?: string | null;
  disabled?: boolean;
  className?: string;
}

/** A native `<select>`: it keeps the platform popup and full keyboard support. */
export function SelectField({
  id,
  label,
  value,
  onChange,
  options,
  hint,
  error,
  disabled,
  className,
}: SelectFieldProps) {
  return (
    <FieldShell id={id} label={label} hint={hint} error={error}>
      <select
        id={id}
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-error` : hint ? `${id}-hint` : undefined}
        className={cn(
          'h-8 w-full appearance-none rounded-control border border-line-strong bg-raised px-2 pr-7 text-dense text-ink',
          'transition-colors duration-[180ms] ease-out hover:border-line-bright focus:border-accent',
          'disabled:border-line disabled:bg-base disabled:text-muted',
          className,
        )}
        style={{
          backgroundImage:
            'linear-gradient(45deg, transparent 50%, currentColor 50%), linear-gradient(135deg, currentColor 50%, transparent 50%)',
          backgroundPosition: 'calc(100% - 13px) 13px, calc(100% - 9px) 13px',
          backgroundSize: '4px 4px, 4px 4px',
          backgroundRepeat: 'no-repeat',
        }}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value} className="bg-raised text-ink">
            {option.label}
          </option>
        ))}
      </select>
    </FieldShell>
  );
}

export interface CheckboxProps {
  label: string;
  description?: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  id?: string;
  className?: string;
}

/**
 * A checkbox card: the whole tile is the label, so the click target is the box
 * *and* the text. The visual box is drawn by us, the real `<input>` stays in the
 * accessibility tree and keeps the focus ring.
 */
export function Checkbox({
  label,
  description,
  checked,
  onChange,
  disabled,
  id,
  className,
}: CheckboxProps) {
  const generated = useId();
  const inputId = id ?? `checkbox-${generated}`;
  const descriptionId = description ? `${inputId}-description` : undefined;

  return (
    <label
      htmlFor={inputId}
      className={cn(
        'group flex cursor-pointer items-start gap-2 rounded-control border p-2',
        'transition-[background-color,border-color] duration-[180ms] ease-out',
        checked ? 'border-accent/50 bg-accent/10' : 'border-line bg-raised hover:border-line-bright',
        disabled && 'cursor-not-allowed opacity-60',
        className,
      )}
    >
      <span className="relative mt-[1px] grid size-3.5 shrink-0 place-items-center">
        <input
          id={inputId}
          type="checkbox"
          checked={checked}
          disabled={disabled}
          aria-describedby={descriptionId}
          onChange={(event) => onChange(event.target.checked)}
          className="peer size-3.5 appearance-none rounded-[3px] border border-line-strong bg-base checked:border-accent checked:bg-accent"
        />
        <CheckIcon
          size={10}
          className="pointer-events-none absolute hidden text-white peer-checked:block"
          strokeWidth={2.5}
        />
      </span>
      <span className="flex min-w-0 flex-col">
        <span className="text-dense leading-[18px] text-ink">{label}</span>
        {description ? (
          <span id={descriptionId} className="text-micro text-muted">
            {description}
          </span>
        ) : null}
      </span>
    </label>
  );
}
