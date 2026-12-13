import '@testing-library/jest-dom/vitest';
import { cleanup, configure } from '@testing-library/react';
import { afterEach } from 'vitest';

// findBy*/waitFor resolve as soon as their condition holds; the default 1 s ceiling was too tight for
// a full-app render or the 800 ms autosave under load. Do not pass smaller per-call timeouts.
configure({ asyncUtilTimeout: 10_000 });

afterEach(() => cleanup());
