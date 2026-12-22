import markUrl from '../assets/brand/mark.svg';

export default function BrandMark({ className = '' }) {
  return (
    <span
      aria-hidden="true"
      className={`inline-block size-7 shrink-0 bg-current ${className}`}
      style={{
        WebkitMask: `url(${markUrl}) center / contain no-repeat`,
        mask: `url(${markUrl}) center / contain no-repeat`,
      }}
    />
  );
}
