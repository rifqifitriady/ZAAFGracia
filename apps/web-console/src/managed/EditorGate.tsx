import type { ReactNode } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';
import { useManagedSet } from './ManagedContext';
import { DraftUnavailable } from './DraftUnavailable';
import { isUnavailable, useDraftSource } from './DraftSource';
import { allowed } from './roles';

/**
 * The route, upstream, policy and listener pages are an editor's. A viewer who follows a direct link reads why the page
 * is not for them (D8), not "Page not found", and the server stays the authority either way. For an editor without a draft it
 * says why in the page area.
 */
export function EditorGate({ children }: { children: ReactNode }) {
  const { session } = useManagedSet();
  const source = useDraftSource();
  if (allowed(session.role, 'editDraft')) {
    if (!isUnavailable(source)) return <>{children}</>;
    return (
      <>
        <PageHeader title={source.kind === 'failed' && source.part === 'revision' ? publishStrings.unavailable.revisionTitle : publishStrings.unavailable.title} />
        <DraftUnavailable />
      </>
    );
  }
  return (
    <>
      <PageHeader title={publishStrings.gate.title} />
      <section className={card.card}>
        <p>{managedStrings.roles.requires('editor', session.role ?? 'none')}</p>
        <Link to="/">{publishStrings.gate.back}</Link>
      </section>
    </>
  );
}
