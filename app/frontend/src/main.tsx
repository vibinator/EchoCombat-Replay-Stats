import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { readEarly } from "./api";
import { App, preloadPage } from "./App";
import "./styles.css";

const FIRST_DATA_MS = 300;

// the opened page's own file first (a few KB, asked for at once), and its data (public/early.js), for a moment at most:
// the first render is then the whole page, with no skeleton and nothing that moves when the answers come in
void Promise.all([preloadPage(window.location.pathname), readEarly(FIRST_DATA_MS)]).then(() =>
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  ),
);
