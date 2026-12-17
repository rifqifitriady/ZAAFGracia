import { localTime, utcTime } from './format';

/** A time: local text, UTC in the title, machine-readable `dateTime`. */
export function Time({ value }: { value: string | null | undefined }) {
  if (!value) return <span>—</span>;
  return (
    <time dateTime={value} title={utcTime(value)}>
      {localTime(value)}
    </time>
  );
}
