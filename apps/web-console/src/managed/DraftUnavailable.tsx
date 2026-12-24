import type { ReactNode } from 'react';
import card from '../ui/Card.module.css';
import { publishStrings } from '../i18n/managedPublish';
import { isUnavailable, useDraftSource } from './DraftSource';
import { EmptyDraftPage } from './EmptyDraftPage';
import { ProblemCard } from './ui';

/** Why there is no configuration to work on, in the page area: the problem and Try again, or the choice of where to start. */
export function DraftUnavailable() {
  const source = useDraftSource();
  if (source.kind === 'failed') {
    return (
      <section className={card.card}>
        <p>{source.part === 'revision' ? publishStrings.unavailable.revisionFailed : publishStrings.unavailable.draftFailed}</p>
        <ProblemCard error={source.error} onRetry={source.retry} />
      </section>
    );
  }
  if (source.kind === 'none' && source.failure) {
    return (
      <section className={card.card}>
        <p>{publishStrings.unavailable.revisionFailed}</p>
        <ProblemCard error={source.failure.error} onRetry={source.failure.retry} />
      </section>
    );
  }
  if (source.kind === 'unopenable') {
    return <EmptyDraftPage reason={source.reason} example={source.example} revision={source.revision} generation={source.generation} onStart={source.onStart} />;
  }
  return null;
}

/** The children when there is a draft (or a revision, or nothing to wait for); the reason there is none, otherwise. */
export function WhenDraftReady({ children }: { children: ReactNode }) {
  const source = useDraftSource();
  return isUnavailable(source) ? <DraftUnavailable /> : <>{children}</>;
}
