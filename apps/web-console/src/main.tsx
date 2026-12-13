import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { ApiProvider } from './api/ApiContext';
import { createHttpConsoleApi } from './api/client';
import { appRoutes } from './routes';
import './styles/global.css';

const root = document.getElementById('root');
if (!root) throw new Error('#root element missing from index.html');

createRoot(root).render(
  <StrictMode>
    <ApiProvider api={createHttpConsoleApi()}>
      <RouterProvider router={createBrowserRouter(appRoutes)} />
    </ApiProvider>
  </StrictMode>,
);
