import { useEffect, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import { allowed } from '../../managed/roles';
import type { RolloutDetail } from '../../managed/types';
import styles from '../../managed/Managed.module.css';
import { RolloutOperation } from './RolloutOperation';

const t = opsStrings;

/**
 * Halt and Force promote for an open rollout (spec §7, §11): shown to everyone, disabled with the reason for a role that
 * cannot. Once a dialog has been opened the group stays, even if the poll finds the rollout promoted or halted, so the
 * dialog is never unmounted in the middle of a confirmation or a send. After an operation went through, the focus moves to
 * the group itself: the control that opened the dialog may be a different, disabled control by then.
 */
export function RolloutActions({ rollout, onChanged }: { rollout: RolloutDetail; onChanged: () => void }) {
  const { session } = useManagedSet();
  const [engaged, setEngaged] = useState(false);
  const group = useRef<HTMLDivElement>(null);
  const frame = useRef<number | null>(null);
  // The focus move waits one frame; a page left in between must not touch a detached group.
  useEffect(() => () => {
    if (frame.current !== null) cancelAnimationFrame(frame.current);
  }, []);
  const open = rollout.state === 'canary' || rollout.state === 'blocked' || rollout.state === 'halted';
  if ((!open && !engaged) || typeof rollout.version !== 'number') return null;
  const role = session.role ?? 'none';
  const haltable = rollout.state === 'canary' || rollout.state === 'blocked';
  const changed = () => {
    onChanged();
    if (frame.current !== null) cancelAnimationFrame(frame.current);
    frame.current = requestAnimationFrame(() => group.current?.focus());
  };
  const haltReason = !allowed(session.role, 'haltRollout') ? managedStrings.roles.requires('publisher', role) : !haltable ? t.halt.reason : null;
  const promoteReason = !allowed(session.role, 'forcePromote') ? managedStrings.roles.requires('admin', role) : !open ? t.promote.reason : null;
  return (
    <div ref={group} tabIndex={-1} role="group" aria-label={t.actions.label} className={styles.row}>
      <RolloutOperation kind="halt" rollout={rollout} disabledReason={haltReason} onEngage={() => setEngaged(true)} onChanged={changed} />
      <RolloutOperation kind="promote" rollout={rollout} disabledReason={promoteReason} onEngage={() => setEngaged(true)} onChanged={changed} />
    </div>
  );
}
