import type { SVGProps } from 'react';

/**
 * One icon set, hand-drawn to a 16px grid with a 1.5px stroke that matches the
 * 400-weight UI text it sits beside. Every icon inherits `currentColor` so a
 * single asset covers hover, selected and disabled states.
 */
type IconProps = Omit<SVGProps<SVGSVGElement>, 'children'> & { size?: number };

function Svg({ size = 16, strokeWidth = 1.5, ...rest }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      {...rest}
    />
  );
}

export function GraphIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <circle cx="8" cy="3.4" r="1.7" />
      <circle cx="3.4" cy="12" r="1.7" />
      <circle cx="12.6" cy="12" r="1.7" />
      <path d="M7.1 4.9 4.2 10.4M8.9 4.9l2.9 5.5M5.1 12h5.8" />
    </Svg>
  );
}

export function TimelineIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M4 2v12" />
      <circle cx="4" cy="4.6" r="1.3" />
      <circle cx="4" cy="11.4" r="1.3" />
      <path d="M7 4.6h6M7 11.4h4.5" />
    </Svg>
  );
}

export function ContradictionIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M2.5 4.5h4l3 3.5-3 3.5h-4" />
      <path d="M13.5 4.5h-4" />
      <path d="M13.5 11.5h-4" />
      <path d="M10.6 3.2 12.2 4.5l-1.6 1.3M10.6 10.2l1.6 1.3-1.6 1.3" />
    </Svg>
  );
}

export function SparkIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M8 1.8 9.4 6 13.6 7.4 9.4 8.8 8 13 6.6 8.8 2.4 7.4 6.6 6 8 1.8Z" />
      <path d="M12.6 11.4 13.1 12.9 14.6 13.4 13.1 13.9 12.6 15.4 12.1 13.9 10.6 13.4 12.1 12.9 12.6 11.4Z" />
    </Svg>
  );
}

export function SendIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M14 2 7.2 8.8M14 2 9.6 14l-2.4-5.2L2 6.4 14 2Z" />
    </Svg>
  );
}

export function ArrowLeftIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M12.5 8h-9M6 4.5 2.5 8 6 11.5" />
    </Svg>
  );
}

export function PlusIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M8 3v10M3 8h10" />
    </Svg>
  );
}

export function TrashIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M2.8 4.2h10.4M6.2 4.2V2.6h3.6v1.6M4.2 4.2l.6 8.4a.9.9 0 0 0 .9.8h4.6a.9.9 0 0 0 .9-.8l.6-8.4" />
    </Svg>
  );
}

export function RefreshIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M13.4 8a5.4 5.4 0 1 1-1.6-3.8" />
      <path d="M13.6 2.6v3.1h-3.1" />
    </Svg>
  );
}

export function ExternalLinkIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M9.4 2.6h4v4M13.4 2.6 7.6 8.4" />
      <path d="M12 9.6v3.2a.6.6 0 0 1-.6.6H3.2a.6.6 0 0 1-.6-.6V4.6a.6.6 0 0 1 .6-.6h3.2" />
    </Svg>
  );
}

export function CheckIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M2.8 8.4 6.2 11.8 13.2 4.2" />
    </Svg>
  );
}

export function AlertIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M8 2.4 14.2 13H1.8L8 2.4Z" />
      <path d="M8 6.2v3.1M8 11.4v.1" />
    </Svg>
  );
}

export function CloseIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M3.6 3.6l8.8 8.8M12.4 3.6l-8.8 8.8" />
    </Svg>
  );
}

export function DownloadIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M8 2.4v7.4M4.8 6.8 8 10l3.2-3.2" />
      <path d="M2.8 11.6v1.2a.8.8 0 0 0 .8.8h8.8a.8.8 0 0 0 .8-.8v-1.2" />
    </Svg>
  );
}

export function PanelIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <rect x="2.2" y="3" width="11.6" height="10" rx="1.2" />
      <path d="M6 3v10" />
    </Svg>
  );
}

export function TargetIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <circle cx="8" cy="8" r="5.4" />
      <circle cx="8" cy="8" r="1.6" />
      <path d="M8 .8v2M8 13.2v2M.8 8h2M13.2 8h2" />
    </Svg>
  );
}

export function ChevronDownIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <path d="M3.6 6 8 10.4 12.4 6" />
    </Svg>
  );
}

export function InfoIcon(props: IconProps) {
  return (
    <Svg {...props}>
      <circle cx="8" cy="8" r="5.6" />
      <path d="M8 7.2v3.6M8 5.1v.1" />
    </Svg>
  );
}
