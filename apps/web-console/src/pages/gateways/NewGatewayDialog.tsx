import { Cloud, FileCog, Server, Workflow } from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { strings } from '../../i18n/strings';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import dialogStyles from '../../ui/ConfirmDialog.module.css';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.newGateway;

type TypeId = keyof typeof t.types;

const icons: Record<TypeId, ReactNode> = {
  selfManaged: <Server aria-hidden="true" width={20} height={20} />,
  eventProxy: <Workflow aria-hidden="true" width={20} height={20} />,
  standalone: <FileCog aria-hidden="true" width={20} height={20} />,
  hosted: <Cloud aria-hidden="true" width={20} height={20} />,
};

const groups: Array<{ hint: string; types: TypeId[] }> = [
  { hint: t.youHost, types: ['selfManaged', 'standalone', 'eventProxy'] },
  { hint: t.cloudHosted, types: ['hosted'] },
];

/**
 * The New gateway form of the AI Gateway page, as a preview. The fields work (so the layout can be judged)
 * but the create button is disabled with its reason: there is no backend to create anything in.
 */
export function NewGatewayDialog({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }) {
  const [type, setType] = useState<TypeId>('selfManaged');
  const [advanced, setAdvanced] = useState(false);
  const groupName = useId();
  const nameId = useId();
  const descriptionId = useId();
  const labelsId = useId();
  const labelsHelpId = useId();
  const advancedId = useId();
  const reasonId = useId();
  return (
    <ModalOverlay isOpen={isOpen} isDismissable onOpenChange={(open) => !open && onClose()} className={styles.bigOverlay}>
      <Modal className={styles.bigModal}>
        <Dialog className={styles.bigDialog}>
          <Heading slot="title" className={dialogStyles.title}>
            {t.title}
          </Heading>
          <form onSubmit={(event) => event.preventDefault()} noValidate>
            <div className={styles.formSection}>
              <div>
                <h3>{t.chooseType}</h3>
                <p className={styles.formHint}>{t.typeHint}</p>
              </div>
              <div role="radiogroup" aria-label={t.typeLegend} className={styles.typeGroups}>
                {groups.map((group) => (
                  <div key={group.hint} className={styles.typeGroup}>
                    <p className={styles.typeGroupHint}>{group.hint}</p>
                    <div className={styles.typeCards}>
                      {group.types.map((id) => (
                        <label key={id} className={styles.typeCard}>
                          <input
                            type="radio"
                            className="visually-hidden"
                            name={groupName}
                            value={id}
                            checked={type === id}
                            onChange={() => setType(id)}
                          />
                          {icons[id]}
                          <span className={styles.typeName}>{t.types[id].name}</span>
                          <span className={styles.typeDescription}>{t.types[id].description}</span>
                          {t.types[id].tag && <Badge tone="neutral">{t.types[id].tag}</Badge>}
                        </label>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <div className={styles.formSection}>
              <div>
                <h3>{t.general}</h3>
                <p className={styles.formHint}>{t.generalHint}</p>
              </div>
              <div>
                <div className={styles.field}>
                  <label htmlFor={nameId}>
                    {t.name} <span aria-hidden="true">*</span>
                  </label>
                  <input id={nameId} type="text" required placeholder={t.namePlaceholder} />
                </div>
                <div className={styles.field}>
                  <label htmlFor={descriptionId}>{t.description}</label>
                  <textarea id={descriptionId} placeholder={t.descriptionPlaceholder} />
                </div>
                <Button variant="quiet" aria-expanded={advanced} aria-controls={advancedId} onPress={() => setAdvanced((v) => !v)}>
                  {t.advanced}
                </Button>
                <div id={advancedId} hidden={!advanced}>
                  <div className={styles.field}>
                    <label htmlFor={labelsId}>{t.labels}</label>
                    <input id={labelsId} type="text" aria-describedby={labelsHelpId} />
                    <span id={labelsHelpId} className={styles.formHint}>
                      {t.labelsHelp}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <div className={styles.dialogFooter}>
              <p id={reasonId} className={styles.reason}>
                {t.reason}
              </p>
              <div className={styles.dialogButtons}>
                <Button variant="secondary" onPress={onClose}>
                  {t.cancel}
                </Button>
                <Button variant="primary" isDisabled aria-describedby={reasonId}>
                  {t.create}
                </Button>
              </div>
            </div>
          </form>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
