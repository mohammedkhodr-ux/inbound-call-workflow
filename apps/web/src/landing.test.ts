import { describe, expect, test } from "bun:test";

import {
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";

import { landingPath } from "./landing";
import type { LandingFallback } from "./landing";

const routerWith = (
  ...pages: { path: string; landing?: boolean | number }[]
) => {
  const rootRoute = createRootRoute();

  return createRouter({
    routeTree: rootRoute.addChildren(
      pages.map(({ path, landing }) =>
        createRoute({
          getParentRoute: () => rootRoute,
          path,
          staticData: { landing },
        })
      )
    ),
  });
};

const lastRoute: LandingFallback = (routes) => routes.at(-1);

/** Answers the route at `path`, whether or not it may be landed on. */
const routeAt =
  (path: string): LandingFallback =>
  (routes) =>
    routes.find((candidate) => candidate.fullPath === path);

describe("landingPath", () => {
  test("is the route that declares staticData.landing", () => {
    expect(
      landingPath(routerWith({ path: "/a" }, { path: "/b", landing: true }))
    ).toBe("/b");
  });

  test("ignores a route that declares it false", () => {
    expect(
      landingPath(routerWith({ path: "/a", landing: false }))
    ).toBeUndefined();
  });

  test.each([
    ["a path param", "/a/$id"],
    ["an optional param", "/a/{-$lang}"],
    ["a splat", "/a/$"],
  ])(
    "skips a claim on a route with %s, which has no URL of its own",
    (_, path) => {
      const router = routerWith(
        { path, landing: 10 },
        { path: "/b", landing: true }
      );

      expect(landingPath(router)).toBe("/b");
    }
  );
});

describe("landingPath's fallbacks", () => {
  test("cannot pick a route that declares it false, even ignoring canLand", () => {
    const router = routerWith({ path: "/a" }, { path: "/b", landing: false });

    expect(landingPath(router, [routeAt("/b")])).toBeUndefined();
    expect(landingPath(router, [routeAt("/b"), routeAt("/a")])).toBe("/a");
  });

  test("answer in order, an undefined answer passing to the next", () => {
    const router = routerWith({ path: "/a" });

    expect(
      landingPath(router, [routeAt("/missing"), routeAt("/a"), lastRoute])
    ).toBe("/a");
  });
});
