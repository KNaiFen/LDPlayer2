import { createRoot, type Root } from "react-dom/client";
import { App } from "./app/App";
import "./styles.css";

declare global {
  interface Window {
    __ldplayer2Root?: Root;
  }
}

const rootElement = document.getElementById("root");
if (!rootElement) throw new Error("Root element #root was not found");

const root = window.__ldplayer2Root ?? createRoot(rootElement);
window.__ldplayer2Root = root;
root.render(<App />);
