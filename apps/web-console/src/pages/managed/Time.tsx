import { localTime, utcTime } from './format';

/** A time: local text, UTC in the title, machine-readable `dateTime`. A value that is not a time shows a dash. */
export function Time({ value }: { value: string | null | undefined }) {
  if (typeof value !== 'string' || utcTime(value) === '') return <span>—</span>;
  return (
    <time dateTime={new Date(value).toISOString()} title={utcTime(value)}>
      {localTime(value)}
    </time>
  );
}
