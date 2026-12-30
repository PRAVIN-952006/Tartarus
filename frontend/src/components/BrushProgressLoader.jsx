import './BrushProgressLoader.css';

/**
 * Enso brush-circle progress loader from the winning Tartarus design.
 */
export default function BrushProgressLoader({
  completedTools = 0,
  totalTools = 0,
  progress = 0,
  size = 200,
  label = 'tools finished',
}) {
  const clampedProgress = Math.max(0, Math.min(100, Math.round(progress)));
  const primaryText =
    totalTools > 0 ? `${completedTools}/${totalTools}` : `${clampedProgress}%`;
  const subLabel = totalTools > 0 ? label : 'preparing analyzers';

  return (
    <div
      className="enso-loader"
      style={{ '--size': `${size}px` }}
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={clampedProgress}
      aria-label={`Analysis progress: ${primaryText} ${subLabel}`}
    >
      <svg viewBox="0 0 200 200" aria-hidden="true">
        <path
          className="brush"
          d="M 150 38 C 192 72, 190 146, 132 170 C 80 192, 22 162, 14 104 C 8 56, 52 14, 104 12 C 124 12, 138 18, 146 26"
        />
        <path
          className="bristle"
          d="M 150 45 C 186 78, 182 140, 130 162 C 82 182, 30 156, 22 104"
        />
      </svg>
      <div className="inner">
        <b className="num">{primaryText}</b>
        <span>{subLabel}</span>
      </div>
    </div>
  );
}
