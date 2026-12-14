import { strings } from '../../i18n/strings';
import { useRuntimePolling } from '../../local/Runtime';
import { PageHeader } from '../../ui/PageHeader';

/** Placeholder until the Configuration page (U3b Task 9); it already keeps runtime state fresh. */
export function ConfigurationPage() {
  useRuntimePolling();
  return <PageHeader title={strings.configuration.title} />;
}
