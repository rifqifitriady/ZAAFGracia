import { strings } from '../../i18n/strings';
import { useRuntimePolling } from '../../local/Runtime';
import { PageHeader } from '../../ui/PageHeader';

/** Placeholder until the Gateways page (U3b Task 9); it already keeps runtime state fresh. */
export function GatewaysPage() {
  useRuntimePolling();
  return <PageHeader title={strings.gateways.title} />;
}
