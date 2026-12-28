import { describe, expect, it } from 'vitest';
import { LIMIT_MAX, LIMIT_MIN, parseLimit, parseSoak, SOAK_MAX } from './policyInput';

describe('the soak field', () => {
  it.each([['0', 0], ['600', 600], [String(SOAK_MAX), SOAK_MAX], [' 90 ', 90], ['007', 7], ['0000086400', SOAK_MAX], ['\u00a090\u00a0', 90], ['90\n', 90]])('accepts %j', (text, value) => {
    expect(parseSoak(text)).toBe(value);
  });
  it.each(['', ' ', '-1', '86401', '1.5', '1e3', '0x10', 'abc', '1 000', '٣', '+5', '-0', '１２', '1,000', '1_000', '8\u200b0', '12345678901', '9007199254740993'])('refuses %j', (text) => {
    expect(parseSoak(text)).toBeNull();
  });
});

describe('the limit field', () => {
  it.each([[String(LIMIT_MIN), LIMIT_MIN], ['3600', 3600], [String(LIMIT_MAX), LIMIT_MAX], ['0001800', LIMIT_MIN]])('accepts %j', (text, value) => {
    expect(parseLimit(text)).toBe(value);
  });
  it.each(['', '0', '1799', '31536001', '-5', '1.5', 'x', '+1800', '１８００', '1,800', '36000000000'])('refuses %j', (text) => {
    expect(parseLimit(text)).toBeNull();
  });
});
