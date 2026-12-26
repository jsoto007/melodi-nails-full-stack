import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import App from './App.jsx';
import { AuthProvider } from './contexts/AuthContext.jsx';
import { AppProvider } from './contexts/AppContext.jsx';
import { LanguageProvider } from './contexts/LanguageContext.jsx';
import './index.css';

// After a deploy, a tab opened earlier asks for page files that no longer exist.
// Reload once to pick up the new build; the timestamp stops a reload loop.
window.addEventListener('vite:preloadError', (event) => {
  const key = 'melodi-nails:chunk-reload';
  try {
    if (Date.now() - Number(window.sessionStorage.getItem(key) || 0) < 60000) return;
    window.sessionStorage.setItem(key, String(Date.now()));
  } catch {
    return;
  }
  event.preventDefault();
  window.location.reload();
});

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <BrowserRouter>
      <AppProvider>
        <LanguageProvider>
          <AuthProvider>
            <App />
          </AuthProvider>
        </LanguageProvider>
      </AppProvider>
    </BrowserRouter>
  </React.StrictMode>
);
