import type { ReactNode } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';
import { useManagedSet } from './ManagedContext';
import { allowed } from './roles';

/**
 * The route, upstream, policy and listener pages are an editor's. A viewer who follows a direct link reads why the page
 * is not for them (D8), not "Page not found", and the server stays the authority either way.
 */
export function EditorGate({ children }: { children: ReactNode }) {
  const { session } = useManagedSet();
  if (allowed(session.role, 'editDraft')) return <>{children}</>;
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
