import { screen } from '@testing-library/react';

/**
 * The visible `role="status"` notices of the page (banners, "no match" lines). The visually hidden region that
 * announces state changes is not one of them: it is on the page whether or not anything changed.
 */
export const noticeStatuses = (): HTMLElement[] => screen.queryAllByRole('status').filter((el) => !el.classList.contains('visually-hidden'));
