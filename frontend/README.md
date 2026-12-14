# Tartarus Frontend

React 19 + Vite + Tailwind CSS v4 + React Router v7 application scaffold for **Tartarus**.

## Prerequisites

- Node.js `22.13+` or `24.x` (dependencies are locked in `package-lock.json`)

## Commands

```bash
cd frontend
npm ci
npm run dev
npm run build
```

## Directory Structure

- `src/pages/` — Route-level placeholder pages (`UploadPage`, `ResultPage`, `HistoryPage`, `WikiPage`, `WikiArticlePage`, `CheatsheetPage`, `NotFoundPage`)
- `src/components/` — Shared layout and chrome (`Layout`, `Navbar`, `Footer`)
- `src/hooks/` — Reusable React hooks (`usePageTitle`)
- `src/lib/` — Route constants and navigation helpers (`routes.js`)
- `src/styles/` — Global Tailwind CSS entry point (`index.css`)

## Routes

| Path | Page |
| :--- | :--- |
| `/` | Upload |
| `/result/:id` | Analysis Result |
| `/history` | Analysis History |
| `/wiki` | Steganography Wiki |
| `/wiki/:slug` | Wiki Article |
| `/cheatsheet` | CTF Cheatsheet |
| `*` | 404 Not Found |
