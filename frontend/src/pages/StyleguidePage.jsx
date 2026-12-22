import { useCallback, useState } from 'react';
import { usePageTitle } from '../hooks/usePageTitle';

// Class names are written out in full because Tailwind only generates
// utilities it can find in the source.
const COLOURS = [
  { token: '--paper', fill: 'bg-paper', text: 'text-ink', use: 'Page background' },
  { token: '--paper-raised', fill: 'bg-paper-raised', text: 'text-ink', use: 'Navbar, footer, cards' },
  { token: '--paper-high', fill: 'bg-paper-high', text: 'text-ink', use: 'Inputs, hover rows, keys, code' },
  { token: '--ink', fill: 'bg-ink', text: 'text-paper', use: 'Main text' },
  { token: '--ink-muted', fill: 'bg-ink-muted', text: 'text-paper', use: 'Secondary text' },
  { token: '--line', fill: 'bg-line', text: 'text-ink', use: 'Borders, tags, inline code' },
  { token: '--crimson', fill: 'bg-crimson', text: 'text-paper', use: 'Main accent, links' },
  { token: '--maroon', fill: 'bg-maroon', text: 'text-paper', use: 'Crimson hover state' },
  { token: '--blossom', fill: 'bg-blossom', text: 'text-ink', use: 'Highlights, soft hover' },
  { token: '--gold', fill: 'bg-gold', text: 'text-paper', use: 'Warnings' },
  { token: '--green', fill: 'bg-green', text: 'text-paper', use: 'Success' },
];

const TEXT_COLOURS = [
  'text-ink',
  'text-ink-muted',
  'text-crimson',
  'text-maroon',
  'text-gold',
  'text-green',
];

const HEADINGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6'];

const BUTTONS = [
  { name: 'Primary', className: 'btn btn-primary' },
  { name: 'Secondary', className: 'btn btn-secondary' },
  { name: 'Outline', className: 'btn btn-outline' },
  { name: 'Ghost', className: 'btn btn-ghost' },
];

const FONTS = [
  { className: 'font-display', sample: 'Nothing stays hidden in the abyss.' },
  { className: 'font-sans', sample: 'Upload an image to look for hidden data.' },
  { className: 'font-mono', sample: '89 50 4E 47 0D 0A 1A 0A' },
];

export default function StyleguidePage() {
  usePageTitle('Styleguide');

  return (
    <section className="space-y-8">
      <div className="space-y-4">
        <h1>Styleguide</h1>
        <p className="max-w-2xl text-ink-muted">
          Every colour, heading level and button, shown in both modes. Use these classes when you
          build a new screen.
        </p>
      </div>
      <div className="grid gap-6 lg:grid-cols-2">
        <ModePanel name="Day" themeClass="light" />
        <ModePanel name="Night" themeClass="dark" />
      </div>
    </section>
  );
}

// The theme class here overrides the one on <html> for everything in the panel.
function ModePanel({ name, themeClass }) {
  return (
    <section
      aria-label={`${name} mode`}
      className={`${themeClass} min-w-0 space-y-8 rounded-lg border border-line bg-paper p-4 text-ink sm:p-6`}
    >
      <p className="font-sans text-2xl font-[650] tracking-[-0.02em]">{name} mode</p>

      <Group title="Colours">
        <ul className="grid gap-3 sm:grid-cols-2">
          {COLOURS.map((colour) => (
            <Swatch key={colour.token} {...colour} />
          ))}
        </ul>
      </Group>

      <Group title="Text colours">
        <ul className="grid gap-2 sm:grid-cols-2">
          {TEXT_COLOURS.map((className) => (
            <li key={className} className={`${className} font-medium`}>
              {className}
            </li>
          ))}
        </ul>
      </Group>

      <Group title="Headings">
        {HEADINGS.map((Tag) => (
          <Tag key={Tag}>{Tag.toUpperCase()} Hidden in plain sight</Tag>
        ))}
      </Group>

      <Group title="Fonts">
        {FONTS.map(({ className, sample }) => (
          <div key={className}>
            <p className="font-mono text-xs text-ink-muted">{className}</p>
            <p className={className}>{sample}</p>
          </div>
        ))}
      </Group>

      <Group title="Buttons">
        {BUTTONS.map(({ name: label, className }) => (
          <div key={label} className="flex flex-wrap items-center gap-3">
            <button type="button" className={className}>
              {label}
            </button>
            <button type="button" className={className} disabled>
              Disabled
            </button>
            <code className="text-xs text-ink-muted">{className}</code>
          </div>
        ))}
      </Group>
    </section>
  );
}

function Group({ title, children }) {
  return (
    <div className="space-y-3">
      <p className="border-b border-line pb-1 text-sm font-semibold text-ink-muted">{title}</p>
      {children}
    </div>
  );
}

function Swatch({ token, fill, text, use }) {
  const [value, setValue] = useState('');

  // Read the value from CSS so this page can't drift from tokens.css.
  const readValue = useCallback(
    (node) => {
      if (node) setValue(getComputedStyle(node).getPropertyValue(token).trim());
    },
    [token]
  );

  return (
    <li ref={readValue} className={`${fill} ${text} rounded-md border border-line p-3 text-sm`}>
      <p className="font-semibold">{fill}</p>
      <p className="font-mono text-xs">{value}</p>
      <p className="mt-2 text-xs">{use}</p>
    </li>
  );
}
