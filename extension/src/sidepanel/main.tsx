import React from 'react';
import { createRoot } from 'react-dom/client';
import { createChromeSidePanelBridge } from './bridge';
import { SidePanelApp } from './SidePanelApp';
import './sidepanel.css';

const rootEl = document.getElementById('root');
if (rootEl) {
  createRoot(rootEl).render(
    <React.StrictMode>
      <SidePanelApp bridge={createChromeSidePanelBridge()} />
    </React.StrictMode>,
  );
}
