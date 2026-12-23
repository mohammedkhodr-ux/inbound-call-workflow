import { afterEach, beforeEach, describe, expect, test } from "bun:test";

import {
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { render, screen } from "@testing-library/react";

import { OperatorLayout } from "./_operator";

describe("operator layout route", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("wraps child routes in the bilingual shell and synthetic banner", async () => {
    const rootRoute = createRootRoute({ component: OperatorLayout });
    const childRoute = createRoute({
      getParentRoute: () => rootRoute,
      path: "/",
      component: () => <p>Operator child</p>,
    });
    const router = createRouter({
      routeTree: rootRoute.addChildren([childRoute]),
      history: createMemoryHistory(),
    });

    render(<RouterProvider router={router} />);

    expect(await screen.findByText("Operator child")).toBeTruthy();
    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
    expect(screen.getByRole("heading", { name: "DDA Operator" })).toBeTruthy();
  });
});
