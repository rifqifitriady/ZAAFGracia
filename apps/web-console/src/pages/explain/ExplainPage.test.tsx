import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import type { ExplainMatch } from '../../api/types';
import { draftResponse, fakeApi } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';
import { parseHeaderLines } from './ExplainPage';

describe('parseHeaderLines', () => {
  it('reads Name: Value lines and skips blank ones', () => {
    expect(parseHeaderLines('X-Env: prod\n\n Accept : text/plain ')).toEqual([
      { name: 'X-Env', value: 'prod' },
      { name: 'Accept', value: 'text/plain' },
    ]);
  });

  it('reports the first line without a name', () => {
    expect(parseHeaderLines('X-A: 1\nnot a header\n: x')).toEqual({ badLine: 'not a header' });
  });
});

describe('Explain page', () => {
  it('is reached from the header and explains the request against the saved draft', async () => {
    const api = fakeApi();
    const { user } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Explain' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Explain a request' })).toBeInTheDocument();
    expect(screen.getByLabelText('Host')).toHaveValue('api.localhost');

    await user.clear(screen.getByLabelText('Path'));
    await user.type(screen.getByLabelText('Path'), '/api/orders');
    await user.type(screen.getByLabelText('Headers'), 'X-Env: prod');
    await user.selectOptions(screen.getByLabelText('Listener'), 'http');
    await user.click(screen.getByRole('button', { name: 'Explain request' }));

    expect(api.explain).toHaveBeenCalledWith({
      host: 'api.localhost',
      method: 'GET',
      path: '/api/orders',
      headers: [{ name: 'X-Env', value: 'prod' }],
      listener: 'http',
    });
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).getByRole('link', { name: 'echo-route' })).toHaveAttribute('href', '/routes/echo-route');
    expect(result).toHaveTextContent('ip-limit');
    expect(result).toHaveTextContent('echo (weight 1)');
    expect(result).toHaveTextContent('No traffic was sent.');
  });

  it('refuses a malformed header line before calling the server', async () => {
    const api = fakeApi();
    const { user } = renderApp('/explain', api);
    await user.type(await screen.findByLabelText('Headers'), 'nonsense');
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('"nonsense" is not in the form Name: Value.');
    expect(screen.getByLabelText('Headers')).toHaveFocus();
    expect(api.explain).not.toHaveBeenCalled();
  });

  it('shows gatewayd request errors and invalid-draft results', async () => {
    const api = fakeApi();
    api.explain
      .mockRejectedValueOnce(
        new ApiError(400, 'invalid_explain_request', 'rejected', {
          errors: [{ code: 'UNKNOWN_LISTENER', pointer: '', message: 'no listener has this ID' }],
        }),
      )
      .mockResolvedValueOnce({
        version: 1,
        valid: false,
        errors: [{ code: 'INVALID_MATCH', pointer: '/spec/routes/0/matches/0/path/value', message: 'bad path' }],
      });
    const { user } = renderApp('/explain', api);
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('no listener has this ID');
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    expect(await screen.findByText(/cannot be explained/)).toBeInTheDocument();
    expect(screen.getByText('/spec/routes/0/matches/0/path/value')).toBeInTheDocument();
  });

  it('stops showing a result once the draft changes, and keeps the error alert outside the live region', async () => {
    const api = fakeApi();
    const edited = draftResponse(1);
    edited.draft.spec.routes[0]!.hostnames = ['edited.localhost'];
    api.getDraft.mockResolvedValue(edited);
    const { user } = renderApp('/explain', api);
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    expect(await screen.findByRole('region', { name: 'Result' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Reset to base file' }));
    await user.click(await screen.findByRole('button', { name: 'Reset draft' }));
    expect(screen.queryByRole('region', { name: 'Result' })).not.toBeInTheDocument();
    expect(screen.getByText(/The draft changed after this result/)).toBeInTheDocument();

    api.explain.mockRejectedValueOnce(new Error('gatewayd timed out'));
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('gatewayd timed out');
    expect(alert.closest('[aria-live]')).toBeNull();
  });

  it('shows the conflict banner, not an endless stale note, when the server draft is ahead of this tab', async () => {
    const api = fakeApi();
    api.explain.mockResolvedValue({ version: 2, valid: false, errors: [] });
    const { user } = renderApp('/explain', api);
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    expect(await screen.findByText('This draft was changed in another tab or window.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reload server draft' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Keep my changes and overwrite' })).toBeInTheDocument();
  });

  it('shows the CORS preflight answer when gatewayd reports one', async () => {
    const api = fakeApi();
    const answer = (cors_preflight: NonNullable<ExplainMatch['cors_preflight']>): ExplainMatch => ({
      version: 1,
      valid: true,
      matched: true,
      evaluation_scope: 'static-routing-only',
      listener_id: 'http',
      route_id: 'echo-route',
      action: { type: 'forward', backend_refs: [{ backend_id: 'echo', weight: 1 }] },
      policy_ids: ['web-app'],
      plugin_ids: [],
      cors_preflight,
    });
    api.explain
      .mockResolvedValueOnce(answer({ policy_id: 'web-app', status: 204, reason: null }))
      .mockResolvedValueOnce(answer({ policy_id: 'web-app', status: 403, reason: 'origin_not_allowed' }));
    const { user } = renderApp('/explain', api);
    await user.selectOptions(await screen.findByLabelText('Method'), 'OPTIONS');
    await user.type(
      screen.getByLabelText('Headers'),
      'Origin: https://app.example.com{Enter}Access-Control-Request-Method: POST',
    );
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).getByText('CORS preflight')).toBeInTheDocument();
    expect(within(result).getByText('Allowed by the CORS policy: 204')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    // A new answer replaces the result region.
    const refused = await screen.findByRole('region', { name: 'Result' });
    expect(await within(refused).findByText('Refused: 403, origin not allowed')).toBeInTheDocument();
  });

  it('shows the rewrite and the header changes when the route has filters', async () => {
    const api = fakeApi();
    api.explain.mockResolvedValueOnce({
      version: 1,
      valid: true,
      matched: true,
      evaluation_scope: 'static-routing-only',
      listener_id: 'http',
      route_id: 'echo-route',
      action: { type: 'forward', backend_refs: [{ backend_id: 'echo', weight: 1 }] },
      policy_ids: [],
      plugin_ids: [],
      rewrite: {
        original_target: '/v1/orders?id=7',
        effective_target: '/orders?id=7&via=gw',
        effective_host: 'orders.internal',
        request_headers: { set: [{ name: 'x-api-version', value: '1' }], add: [], remove: ['x-debug'] },
        response_headers: { set: [], add: [{ name: 'cache-control', value: 'no-store' }], remove: [] },
      },
    } satisfies ExplainMatch);
    const { user } = renderApp('/explain', api);
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).getByText('/v1/orders?id=7 → /orders?id=7&via=gw')).toBeInTheDocument();
    expect(within(result).getByText('orders.internal')).toBeInTheDocument();
    expect(within(result).getByText('set x-api-version: 1; remove x-debug')).toBeInTheDocument();
    expect(within(result).getByText('add cache-control: no-store')).toBeInTheDocument();
  });

  it('has no rewrite rows for a route without filters', async () => {
    const { user } = renderApp('/explain', fakeApi());
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).queryByText('Upstream target')).toBeNull();
  });

  it('has no CORS preflight row for an ordinary request', async () => {
    const { user } = renderApp('/explain', fakeApi());
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).queryByText('CORS preflight')).toBeNull();
  });

  it('explains that the page needs the local console in example mode', async () => {
    renderApp('/explain');
    expect(await screen.findByText('Explain needs the local console (U2). Start zaaf-console to use it.')).toBeInTheDocument();
  });
});
