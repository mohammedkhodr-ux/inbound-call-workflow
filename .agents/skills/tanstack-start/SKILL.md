---
name: tanstack-start
description: Use when adding or changing pages, layouts, data loading or styles in this app's web frontend, `apps/web`, a TanStack Start app with TanStack Router, TanStack Query, Vite and Tailwind CSS.
---

# TanStack Start web app

`apps/web` is a TanStack Start app on React 19. Routes are files, data goes through TanStack Query, styles are Tailwind CSS 4, and Vite builds it with Nitro serving the result.

## Where things live

| Path | What |
| --- | --- |
| `src/routes/` | One file per route; the file path is the URL. `__root.tsx` renders the HTML document, `index.tsx` is `/`. |
| `src/routeTree.gen.ts` | The route tree the TanStack Start Vite plugin writes. It is gitignored; `bunx nx run web:gen-routes` writes it without a build. |
| `src/router.tsx` | Creates the router, with a fresh `QueryClient` per request on the server and one in the browser. |
| `src/landing.ts` | Lets a route claim `/` with `staticData: { landing: true }`, so `/` redirects to it; `landing: false` keeps a route out of the fallbacks. Only a route with a URL of its own can land: a claim on a pathless layout or a route with a `$` param, optional param or splat is skipped. |
| `src/landing-fallbacks/` | Where `/` goes when no route claims it. Each file default-exports a `LandingFallback`, asked in filename order. |
| `src/app-name.ts` | The app's display name, from `APP_NAME` in the app-root `.env`. |
| `src/index.css` | The Tailwind entry point and global styles. |
| `vite-plugins/` | Vite plugins: `tanstack-start.ts`, which loads split route components through `src/lazy-route.ts`, and those other capabilities add. Each file default-exports one plugin, or an array of them. |

## Add a page

Create a file under `src/routes/`. `src/routes/reports/index.tsx` serves `/reports` and `src/routes/reports/$reportId.tsx` serves `/reports/<id>`:

```tsx
import { createFileRoute } from "@tanstack/react-router";

const Report = () => {
  const { reportId } = Route.useParams();
  return <h1 className="text-2xl font-semibold">{reportId}</h1>;
};

export const Route = createFileRoute("/reports/$reportId")({
  component: Report,
});
```

The dev server regenerates the route tree when a route file changes, and fills a route file created empty with a page that renders nothing, in a form that already passes the checks. Renaming or moving a route file updates the path in its `createFileRoute` call. Link between pages with `<Link to="/reports/$reportId" params={{ reportId }}>`, which type-checks the path and its params.

Import the app's own modules through `@/` (`@/components/report-card` is `src/components/report-card.tsx`), never through `../`: a file you move keeps its imports, and lint fails on a `../` import under `src/`. Imports within one directory stay `./`.

Keep layout out of `__root.tsx`. A pathless layout route, `src/routes/_app.tsx` rendering an `<Outlet />`, wraps every page under `src/routes/_app/` without adding a URL segment.

## Load data

Fetch through TanStack Query, with the query described once by `queryOptions` and read with `useQuery`. Here `listReports` stands for the call to your API:

```tsx
import { queryOptions, useQuery } from "@tanstack/react-query";

const reportsQuery = queryOptions({
  queryKey: ["reports"],
  queryFn: () => listReports(),
});

const Reports = () => {
  const { data = [] } = useQuery(reportsQuery);
  return (
    <ul>
      {data.map((name) => (
        <li key={name}>{name}</li>
      ))}
    </ul>
  );
};
```

The router does not carry the query cache from the server render to the browser, so data a route `loader` prefetches on the server is fetched again in the browser. Keep queries in components unless you add TanStack Query's SSR integration to `src/router.tsx`. When the app has the FastAPI backend, call it through the typed client generated into `src/api/`.

## Run and check

`mistral apps dev` from the app root runs the web app with the rest of the app. On its own:

- `bunx nx run web:dev` serves it on port 3001. The button at the bottom right of each page opens the TanStack devtools: the route tree, the current matches and the query cache. A module that fails to compile shows Vite's error overlay with its file and line, and the terminal prints the same error. The server never needs a restart or a cleared cache: it restarts by itself when a capability package, a file in `vite-plugins/`, the app-root `.env`, `package.json` or `bun.lock` changes, and the page reloads.
- `bunx nx run web:build` builds it, and `bunx nx run web:test` runs its tests with `bun test`.
- `bunx nx run quality:check-ts` checks the format, lint and types of all the app's TypeScript in seconds: run it after each change. `quality:lint`, `quality:fmt-check` and `quality:typecheck` check the Python.
- `bunx nx run web:check` builds the app, starts the built server and renders `/`, every route without a parameter, the pages they link to and the not-found page. It fails when one answers with a 5xx or throws while the server renders it, and prints that error's stack.
- Public client settings must start with `VITE_`; everything else stays on the server.
