import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { createApi, tokenFromPage } from "./api/client";
import { createMockApi, isMockMode } from "./api/mock";
import { loadTheme } from "./theme";
import "./styles/fonts.css";
import "./styles/tokens.css";
import "./styles/app.css";

const token = tokenFromPage();
const api = isMockMode(location.search, token) ? createMockApi() : createApi(location.origin, token!);

loadTheme();
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App api={api} />
  </StrictMode>,
);
