import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { cleanShort, cleanText, MASKED, maskSecrets, MAX_UNTRUSTED, UntrustedText } from './untrusted';

describe('cleanShort', () => {
  it('cleans and cuts a short server value at the limit, counting characters not code units', () => {
    expect(cleanShort('a\u202eb')).toBe('a\ufffdb');
    expect(cleanShort('x'.repeat(32))).toBe('x'.repeat(32));
    expect(cleanShort('x'.repeat(33))).toBe(`${'x'.repeat(32)}…`);
    expect(cleanShort('😀'.repeat(5), 3)).toBe('😀😀😀…');
  });
});

describe('cleanText', () => {
  it('replaces controls and bidirectional overrides and keeps newlines and tabs', () => {
    expect(cleanText('a\u0000b\u001bc\u202ed\u2066e\u200ff')).toBe('a\ufffdb\ufffdc\ufffdd\ufffde\ufffdf');
    expect(cleanText('a\nb\tc')).toBe('a\nb\tc');
    expect(cleanText(null)).toBe('');
    expect(cleanText(undefined)).toBe('');
    expect(cleanText(42)).toBe('42');
  });

  it('replaces exactly the unsafe ranges and nothing next to them', () => {
    const replaced = [0x00, 0x08, 0x0b, 0x0c, 0x0d, 0x1f, 0x7f, 0x85, 0x9f, 0x61c, 0x200e, 0x200f, 0x2028, 0x2029, 0x202a, 0x202b, 0x202c,
      0x202d, 0x202e, 0x2066, 0x2067, 0x2068, 0x2069];
    const kept = [0x09, 0x0a, 0x20, 0x7e, 0xa0, 0xe9, 0x600, 0x200b, 0x200c, 0x200d, 0x2010, 0x202f, 0x2065, 0x206a, 0xfeff, 0x1f600, 0x627];
    for (const code of replaced) {
      const char = String.fromCodePoint(code);
      expect(cleanText(`a${char}b`), `U+${code.toString(16)}`).toBe('a\ufffdb');
    }
    for (const code of kept) {
      const char = String.fromCodePoint(code);
      expect(cleanText(`a${char}b`), `U+${code.toString(16)}`).toBe(`a${char}b`);
    }
  });

  it('replaces every occurrence, not only the first', () => {
    expect(cleanText('\u202e\u202e\u0000')).toBe('\ufffd\ufffd\ufffd');
  });
});

describe('cleanText: values that cannot be turned into text', () => {
  it('does not throw for an object with a toString that is not a function, one that throws, or no prototype', () => {
    const bad = JSON.parse('{"toString":"x"}') as unknown;
    const throwing = { toString: () => { throw new Error('no'); } };
    expect(() => cleanText(bad)).not.toThrow();
    expect(() => cleanText(throwing)).not.toThrow();
    expect(() => cleanText(Object.create(null))).not.toThrow();
    expect(() => cleanText(Symbol('s'))).not.toThrow();
    expect(cleanShort(bad)).toBe('');
    expect(cleanText('fine \u202e')).toBe('fine \ufffd');
  });
});

describe('UntrustedText', () => {
  it('renders markup, javascript: strings and RTL text as plain text, never as elements or links', () => {
    const hostile = '<img src=x onerror="window.pwned=1"> javascript:alert(1) \u202egnp.exe';
    const { container } = render(<UntrustedText value={hostile} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('a')).toBeNull();
    expect(container.textContent).toBe(cleanText(hostile));
    expect(container.textContent).not.toContain('\u202e');
    expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();
  });

  it('isolates its direction so an RTL value cannot reorder the text around it', () => {
    const { container } = render(<UntrustedText value={"\u05e9\u05dc\u05d5\u05dd"} />);
    expect(container.querySelector('bdi')?.textContent).toBe('\u05e9\u05dc\u05d5\u05dd');
  });

  it('cuts a very long value at 512 characters and expands on request', async () => {
    expect(MAX_UNTRUSTED).toBe(512);
    const long = 'x'.repeat(MAX_UNTRUSTED + 100);
    render(<UntrustedText value={long} />);
    expect(screen.getByText(`${'x'.repeat(MAX_UNTRUSTED)}…`)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show all' })).toHaveAttribute('aria-expanded', 'false');
    await userEvent.click(screen.getByRole('button', { name: 'Show all' }));
    expect(screen.getByText(long)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show less' })).toHaveAttribute('aria-expanded', 'true');
    await userEvent.click(screen.getByRole('button', { name: 'Show less' }));
    expect(screen.getByRole('button', { name: 'Show all' })).toHaveAttribute('aria-expanded', 'false');
  });

  it('keeps exactly 512 characters whole and cuts from 513', () => {
    const exact = 'y'.repeat(MAX_UNTRUSTED);
    const { unmount } = render(<UntrustedText value={exact} />);
    expect(screen.getByText(exact)).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
    unmount();
    render(<UntrustedText value={`${exact}z`} />);
    expect(screen.getByText(`${exact}…`)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show all' })).toBeInTheDocument();
  });

  it('counts characters, not UTF-16 units, so a cut never splits a surrogate pair', () => {
    render(<UntrustedText value={'😀'.repeat(MAX_UNTRUSTED + 1)} />);
    expect(screen.getByText(`${'😀'.repeat(MAX_UNTRUSTED)}…`)).toBeInTheDocument();
  });

  it('cleans the value before it counts and before it shows', () => {
    const { container } = render(<UntrustedText value={`\u0000${'x'.repeat(MAX_UNTRUSTED - 1)}`} />);
    expect(container.textContent).toBe(`\ufffd${'x'.repeat(MAX_UNTRUSTED - 1)}`);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('can render as code, and a short value has no expander', () => {
    const { container } = render(<UntrustedText value="1.4.2" code />);
    expect(container.querySelector('code')?.textContent).toBe('1.4.2');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('renders a plain span otherwise, and nothing for a missing value', () => {
    const { container } = render(<UntrustedText value="plain" />);
    expect(container.querySelector('span')?.textContent).toBe('plain');
    expect(container.querySelector('code')).toBeNull();
    const empty = render(<UntrustedText value={null} />);
    expect(empty.container.textContent).toBe('');
  });
});

describe('maskSecrets', () => {
  it('masks values under secret-looking keys at any depth, case-insensitively, and copies the rest', () => {
    const input = {
      name: 'a',
      Password: 'p',
      nested: { api_key: 'k', apiKey: 'k2', list: [{ Authorization: 'Bearer x', ok: 1 }], tokenTtl: 5 },
      plain: [1, 'two'],
      nothing: null,
    };
    expect(maskSecrets(input)).toEqual({
      name: 'a',
      Password: MASKED,
      nested: { api_key: MASKED, apiKey: MASKED, list: [{ Authorization: MASKED, ok: 1 }], tokenTtl: MASKED },
      plain: [1, 'two'],
      nothing: null,
    });
    expect(input.Password).toBe('p');
    expect(input.nested.api_key).toBe('k');
  });

  it('masks every key word of the spec and keeps similar harmless keys', () => {
    const secret = ['secret', 'client_secret', 'token', 'access_token', 'password', 'passwd', 'api_key', 'apikey', 'key', 'credential', 'credentials', 'authorization', 'private', 'private_key',
      'SECRET', 'TOKEN', 'Passwd', 'ApiKey', 'KEY', 'Credential', 'AUTHORIZATION', 'Private'];
    const harmless = ['name', 'description', 'path', 'host', 'timeout', 'listener', 'api', 'pass', 'auth', 'priv'];
    for (const key of secret) expect(maskSecrets({ [key]: 'v' }), key).toEqual({ [key]: MASKED });
    for (const key of harmless) expect(maskSecrets({ [key]: 'v' }), key).toEqual({ [key]: 'v' });
  });

  it('masks a whole object or array under a secret key, and leaves a missing value as it is', () => {
    expect(maskSecrets({ secret: { a: 1 }, token: ['x'], key: null, password: undefined })).toEqual({
      secret: MASKED,
      token: MASKED,
      key: null,
      password: undefined,
    });
    // A zero and an empty text are values; a boolean is a flag and cannot be a secret (`allow_credentials` is one).
    expect(maskSecrets({ password: 0, token: false, secret: '' })).toEqual({ password: MASKED, token: false, secret: MASKED });
  });

  it('copies arrays and primitives at the root, and masks inside array entries', () => {
    expect(maskSecrets([{ token: 't' }, 'x', 1, null])).toEqual([{ token: MASKED }, 'x', 1, null]);
    expect(maskSecrets('abc')).toBe('abc');
    expect(maskSecrets(5)).toBe(5);
    expect(maskSecrets(null)).toBeNull();
  });

  it('does not let a masked key from the parent reach an array entry as a key', () => {
    expect(maskSecrets({ items: [{ a: 'x' }], secrets: [{ a: 'y' }] })).toEqual({ items: [{ a: 'x' }], secrets: MASKED });
  });

  it('keeps the marker visible as text with no value in it', () => {
    expect(MASKED).toBe('••• masked');
  });
});

describe('maskSecrets by value', () => {
  it('masks only by key unless asked to look at the values', () => {
    expect(maskSecrets({ note: 'Bearer abc' })).toEqual({ note: 'Bearer abc' });
    expect(maskSecrets({ note: 'Bearer abc', list: ['x.y.z'] }, '', true)).toEqual({ note: MASKED, list: ['x.y.z'] });
  });
});
