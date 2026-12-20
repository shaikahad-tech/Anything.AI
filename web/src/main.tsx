import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';

// React Flow's stylesheet must load BEFORE ours: it sets the same custom
// properties (`--xy-*`) and the same element selectors, and our overrides only
// win if they come second.
import '@xyflow/react/dist/style.css';
import './index.css';

import App from './App';
import { ErrorBoundary } from '@/components/error-boundary';

const container = document.getElementById('root');
if (!container) {
  throw new Error('Rabbit Hole Mapper: #root is missing from index.html.');
}

createRoot(container).render(
  <StrictMode>
    <ErrorBoundary>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </ErrorBoundary>
  </StrictMode>,
);
