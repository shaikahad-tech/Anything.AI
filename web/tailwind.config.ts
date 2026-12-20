import type { Config } from 'tailwindcss';

/**
 * Tailwind 3.4 theme.
 *
 * Colour tokens are declared once in `src/index.css` as space-separated RGB
 * channels (`--ch-*`) and consumed here with `<alpha-value>` so every token
 * works with the `/40` opacity modifiers the components use. Tailwind 4's
 * native compiler could not run inside the build sandbox, so the token system
 * is expressed through this config instead — the tokens, the scale and the
 * naming are identical to `docs/DESIGN.md`.
 *
 * Surface ladder (canvas sits one step below chrome):
 *   canvas #0B0B0E → base #111113 → surface #18191B → raised #212225 → lift #26282B
 */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  // Touch devices never latch a hover state.
  future: { hoverOnlyWhenSupported: true },
  theme: {
    extend: {
      colors: {
        canvas: 'rgb(var(--ch-canvas) / <alpha-value>)',
        base: 'rgb(var(--ch-base) / <alpha-value>)',
        surface: 'rgb(var(--ch-surface) / <alpha-value>)',
        raised: 'rgb(var(--ch-raised) / <alpha-value>)',
        lift: 'rgb(var(--ch-lift) / <alpha-value>)',

        line: 'rgb(var(--ch-line) / <alpha-value>)',
        'line-strong': 'rgb(var(--ch-line-strong) / <alpha-value>)',
        'line-bright': 'rgb(var(--ch-line-bright) / <alpha-value>)',

        ink: 'rgb(var(--ch-ink) / <alpha-value>)',
        muted: 'rgb(var(--ch-muted) / <alpha-value>)',

        accent: 'rgb(var(--ch-accent) / <alpha-value>)',
        'accent-quiet': 'rgb(var(--ch-accent-quiet) / <alpha-value>)',
        'accent-ring': 'var(--accent-ring)',

        danger: 'rgb(var(--ch-danger) / <alpha-value>)',
        warning: 'rgb(var(--ch-warning) / <alpha-value>)',
        success: 'rgb(var(--ch-success) / <alpha-value>)',

        // Chat citation chips sit just outside the slate ladder by design
        // (docs/DESIGN.md §6); the pair is named in CitationChip.
        chip: 'rgb(var(--ch-chip) / <alpha-value>)',
        'chip-strong': 'rgb(var(--ch-chip-strong) / <alpha-value>)',
      },
      fontFamily: {
        sans: [
          'Inter',
          'ui-sans-serif',
          'system-ui',
          '-apple-system',
          'Segoe UI',
          'Roboto',
          'Helvetica Neue',
          'Arial',
          'sans-serif',
        ],
        mono: [
          'ui-monospace',
          'SFMono-Regular',
          'SF Mono',
          'JetBrains Mono',
          'Menlo',
          'Consolas',
          'monospace',
        ],
      },
      fontSize: {
        // 20/28 page title · 13/20 section heading · 14/22 body
        // 13/20 dense · 12/16 meta · 11/14 mono micro
        title: ['20px', { lineHeight: '28px', letterSpacing: '-0.01em' }],
        heading: ['13px', { lineHeight: '20px', letterSpacing: '0.02em' }],
        body: ['14px', { lineHeight: '22px' }],
        dense: ['13px', { lineHeight: '20px' }],
        meta: ['12px', { lineHeight: '16px' }],
        micro: ['11px', { lineHeight: '14px' }],
      },
      borderRadius: {
        control: '6px',
        card: '8px',
        node: '10px',
      },
      spacing: {
        'rail-collapsed': '56px',
        rail: '212px',
        inspector: '360px',
      },
      width: {
        'rail-collapsed': '56px',
        rail: '212px',
        inspector: '360px',
      },
      maxWidth: {
        prose: '68ch',
      },
      transitionDuration: {
        focus: '180ms',
        panel: '220ms',
        exit: '140ms',
        draw: '480ms',
      },
      transitionTimingFunction: {
        out: 'cubic-bezier(0.22, 1, 0.36, 1)',
      },
      keyframes: {
        'rhm-fade-in': {
          from: { opacity: '0' },
          to: { opacity: '1' },
        },
        'rhm-rise-in': {
          from: { opacity: '0', transform: 'translateY(4px)' },
          to: { opacity: '1', transform: 'translateY(0)' },
        },
      },
      animation: {
        'fade-in': 'rhm-fade-in 180ms ease-out both',
        'rise-in': 'rhm-rise-in 220ms cubic-bezier(0.22, 1, 0.36, 1) both',
      },
    },
  },
  plugins: [],
} satisfies Config;
