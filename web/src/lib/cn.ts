/**
 * Class-name joiner.
 *
 * A 40-line replacement for `clsx` so the dependency list stays exactly what
 * the design contract allows. It accepts strings, numbers, arrays, and objects
 * whose keys are class names and whose values decide inclusion — the three
 * shapes every component here actually uses.
 */

export type ClassValue =
  | string
  | number
  | null
  | undefined
  | false
  | ClassValue[]
  | Record<string, boolean | null | undefined>;

function collect(value: ClassValue, out: string[]): void {
  if (value === null || value === undefined || value === false || value === '') return;

  if (typeof value === 'string') {
    // A single token, or a string of tokens — both are valid.
    const trimmed = value.trim();
    if (trimmed.length > 0) out.push(trimmed);
    return;
  }

  if (typeof value === 'number') {
    out.push(String(value));
    return;
  }

  if (Array.isArray(value)) {
    for (const item of value) collect(item, out);
    return;
  }

  if (typeof value === 'object') {
    for (const [key, enabled] of Object.entries(value)) {
      if (enabled) out.push(key);
    }
  }
}

/** Join truthy class names into one string, in argument order. */
export function cn(...inputs: ClassValue[]): string {
  const out: string[] = [];
  for (const input of inputs) collect(input, out);
  return out.join(' ');
}
