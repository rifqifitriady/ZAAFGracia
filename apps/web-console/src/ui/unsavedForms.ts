import { createContext, useContext, useEffect } from 'react';

/** Editor forms that hold edits not yet saved to the draft. */
export interface UnsavedForms {
  add: (key: symbol) => void;
  remove: (key: symbol) => void;
  any: () => boolean;
}

export function createUnsavedForms(): UnsavedForms {
  const keys = new Set<symbol>();
  return {
    add: (key) => void keys.add(key),
    remove: (key) => void keys.delete(key),
    any: () => keys.size > 0,
  };
}

/** Provided by the local console so logout and session loss can see open, unsaved forms. Null in example mode. */
export const UnsavedFormsContext = createContext<UnsavedForms | null>(null);

export function useUnsavedForms(): UnsavedForms | null {
  return useContext(UnsavedFormsContext);
}

/** Registers the calling form as unsaved while `when` is true. */
export function useRegisterUnsavedForm(when: boolean) {
  const forms = useUnsavedForms();
  useEffect(() => {
    if (!forms || !when) return;
    const key = Symbol('unsaved form');
    forms.add(key);
    return () => forms.remove(key);
  }, [forms, when]);
}
