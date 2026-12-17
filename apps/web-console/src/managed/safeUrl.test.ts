import { describe, expect, it } from 'vitest';
import { LOGIN_PATH, safeLoginUrl, safeLogoutUrl, setHref } from './safeUrl';

const ORIGIN = 'https://console.example';

describe('safeLoginUrl', () => {
  it('takes the sign-in path the server names, and defaults to it when the server names none', () => {
    expect(safeLoginUrl('/auth/login', ORIGIN)).toBe(LOGIN_PATH);
    expect(safeLoginUrl(`${ORIGIN}/auth/login`, ORIGIN)).toBe(LOGIN_PATH);
    expect(safeLoginUrl(undefined, ORIGIN)).toBe(LOGIN_PATH);
  });

  it.each([
    ['another origin', 'https://evil.example/auth/login'],
    ['a protocol-relative address', '//evil.example/auth/login'],
    ['a script address', 'javascript:alert(1)'],
    ['a data address', 'data:text/html,x'],
    ['another path of this origin', '/api/auth/logout'],
    ['the path with a query', '/auth/login?next=1'],
    ['the path with a fragment', '/auth/login#x'],
    ['the path with a dot segment', '/auth/../auth/login'],
    ['a backslash', '/auth\\login'],
    ['a space', '/auth/login '],
    ['an empty string', ''],
    ['a number', 42],
    ['null', null],
    ['an object', { href: '/auth/login' }],
  ])('refuses %s', (_name, value) => {
    expect(safeLoginUrl(value, ORIGIN)).toBeNull();
  });
});

describe('safeLogoutUrl', () => {
  const ok = (value: unknown) => safeLogoutUrl(value);

  it('accepts no address, an https address and a path of this origin, and returns them as given', () => {
    expect(ok(null)).toEqual({ ok: true, url: null });
    expect(ok(undefined)).toEqual({ ok: true, url: null });
    expect(ok('https://idp.example/logout?x=1')).toEqual({ ok: true, url: 'https://idp.example/logout?x=1' });
    expect(ok('https://idp.example')).toEqual({ ok: true, url: 'https://idp.example' });
    expect(ok('/signin')).toEqual({ ok: true, url: '/signin' });
  });

  it('accepts a plain http address only for a loopback host', () => {
    expect(ok('http://localhost:8080/logout')).toEqual({ ok: true, url: 'http://localhost:8080/logout' });
    expect(ok('http://127.0.0.1/logout')).toEqual({ ok: true, url: 'http://127.0.0.1/logout' });
    expect(ok('http://[::1]:9000/logout')).toEqual({ ok: true, url: 'http://[::1]:9000/logout' });
    expect(ok('http://idp.example/logout')).toEqual({ ok: false });
    expect(ok('http://localhost.evil.example/logout')).toEqual({ ok: false });
  });

  it.each([
    ['a script address', 'javascript:alert(1)'],
    ['a script address that hides a newline', 'java\nscript:alert(1)'],
    ['a data address', 'data:text/html,x'],
    ['a blob address', 'blob:https://idp.example/x'],
    ['an address with credentials', 'https://user:secret@idp.example/logout'],
    ['an address with a user name only', 'https://user@idp.example/logout'],
    ['a protocol-relative address', '//evil.example/logout'],
    ['a backslash path', '/\\evil.example'],
    ['a backslash in the host part', 'https://idp.example\\@evil.example/'],
    ['a space', 'https://idp.example/a b'],
    ['a tab', 'https://idp.example/a\tb'],
    ['no host', 'https:///logout'],
    ['a single slash after the scheme', 'https:/idp.example/logout'],
    ['no slashes after the scheme', 'https:idp.example'],
    ['a relative path without a slash', 'logout'],
    ['an empty string', ''],
    ['a number', 7],
    ['an object', { url: 'https://idp.example' }],
    ['more than 2048 characters', `https://idp.example/${'a'.repeat(2048)}`],
  ])('refuses %s', (_name, value) => {
    expect(ok(value)).toEqual({ ok: false });
  });
});

describe('setHref', () => {
  it('encodes the name as one path segment', () => {
    expect(setHref('payments')).toBe('/sets/payments/');
    expect(setHref('<img src=x onerror=1>/..')).toBe(`/sets/${encodeURIComponent('<img src=x onerror=1>/..')}/`);
  });

  it('never makes a dot segment out of a name', () => {
    expect(setHref('..')).toBe('/');
    expect(setHref('.')).toBe('/');
    expect(setHref('')).toBe('/');
  });
});
