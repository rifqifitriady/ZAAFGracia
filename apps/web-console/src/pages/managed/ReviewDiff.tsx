import { memo, useEffect, useId, useRef, useState } from 'react';
import { publishStrings } from '../../i18n/managedPublish';
import type { ChangeGroup, ViewChange } from '../../managed/pointerDiff';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.diff;
/** The page builds this many changes of a group at first; a document with thousands of changes opens at once (R13). */
export const FIRST_CHANGES = 200;

/** A value as it is shown: JSON text, so a string is quoted and an object is one line. Cleaned and cut by `UntrustedText`. */
const show = (value: unknown) => JSON.stringify(value) ?? '';

/** Memoized: a re-render of the page (the set is polled) must not format up to 200 changes of a group again. */
const Change = memo(function Change({ change, focusable }: { change: ViewChange; focusable: boolean }) {
  return (
    <li className={styles.change} tabIndex={focusable ? -1 : undefined}>
      <p>
        <strong>{t.ops[change.op]}</strong> <UntrustedText value={change.label} /> <code>{change.pointer || '/'}</code>
      </p>
      {'before' in change && (
        <p className={styles.muted}>
          {t.before}: <UntrustedText value={show(change.before)} code />
        </p>
      )}
      {'after' in change && (
        <p className={styles.muted}>
          {t.after}: <UntrustedText value={show(change.after)} code />
        </p>
      )}
    </li>
  );
});

function Group({ group, changes }: { group: ChangeGroup; changes: ViewChange[] }) {
  const [all, setAll] = useState(false);
  const id = useId();
  const list = useRef<HTMLUListElement>(null);
  const shown = all ? changes : changes.slice(0, FIRST_CHANGES);
  // The button that showed the rest is gone once it is pressed: focus goes to the first change that was not there before.
  useEffect(() => {
    if (all) (list.current?.children[FIRST_CHANGES] as HTMLElement | undefined)?.focus();
  }, [all]);
  return (
    <section aria-labelledby={id} className={styles.stack}>
      <h3 id={id}>{t.groups[group]}</h3>
      <ul className={styles.diffList} ref={list}>
        {shown.map((change, index) => (
          <Change key={`${index}-${change.pointer}`} change={change} focusable={all && index === FIRST_CHANGES} />
        ))}
      </ul>
      {!all && changes.length > FIRST_CHANGES && (
        <Button variant="secondary" onPress={() => setAll(true)}>
          {t.showAll(changes.length)}
        </Button>
      )}
    </section>
  );
}

/** The changes of a review, by group (routes, upstreams, policies, other), before and after per pointer. Values are already masked. */
export function ReviewDiff({ groups }: { groups: { group: ChangeGroup; changes: ViewChange[] }[] }) {
  if (groups.length === 0) return <p>{publishStrings.diff.none}</p>;
  return (
    <>
      {groups.map(({ group, changes }) => (
        <Group key={group} group={group} changes={changes} />
      ))}
    </>
  );
}
