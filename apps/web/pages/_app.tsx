import type { AppProps } from "next/app";
import type { ReactElement } from "react";

// FTF-H029-P0-F1: the design tokens (FINE_TUNING_FACTORY_RELEASE_1.md section 72.1) are the app's
// one global stylesheet. Without this import the live app rendered with browser defaults; only the
// test harnesses injected tokens.css.
import "../styles/tokens.css";

import { installTraceContext } from "../lib/trace_context";

// FTF-0006-F1: requests to the API origin carry a W3C `traceparent` (lib/trace_context.ts), so a
// trace crosses from the web app into the API. Browser only; installed once.
installTraceContext(process.env.NEXT_PUBLIC_API_BASE_URL);

export default function App({ Component, pageProps }: AppProps): ReactElement {
  return <Component {...pageProps} />;
}
