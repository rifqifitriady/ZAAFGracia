import '@testing-library/jest-dom/vitest';
import { cleanup, configure } from '@testing-library/react';
import { afterEach, beforeAll } from 'vitest';
import { loadSchemaValidator } from '../schema/schemaCheck';

// findBy*/waitFor resolve as soon as their condition holds; the default 1 s ceiling was too tight for
// a full-app render or the 800 ms autosave under load. Do not pass smaller per-call timeouts.
configure({ asyncUtilTimeout: 10_000 });

// checkSchema is synchronous but the generated validator is a chunk of its own (see schemaCheck.ts).
beforeAll(() => loadSchemaValidator());

afterEach(() => cleanup());
