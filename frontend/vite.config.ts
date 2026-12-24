import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
const backendPort = Number(process.env.UAD_PORT || 8000);
const frontendPort = Number(process.env.UAD_FRONTEND_PORT || 5173);
export default defineConfig({ plugins: [react()], server: { host: '127.0.0.1', port: frontendPort, strictPort: true, proxy: { '/api': `http://127.0.0.1:${backendPort}` } } });
