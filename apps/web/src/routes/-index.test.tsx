import { describe, expect, test } from "bun:test";

import { Route as IndexRoute } from "./index";

describe("the root route", () => {
  test("redirects / to the operator call queue", async () => {
    const beforeLoad = IndexRoute.options.beforeLoad;
    if (beforeLoad === undefined) {
      throw new Error("Expected the index route to redirect before loading");
    }
    const args = {
      context: { landingPath: () => undefined },
    } as NonNullable<Parameters<typeof beforeLoad>[0]>;
    let redirected: unknown = null;

    try {
      await beforeLoad(args);
    } catch (error) {
      redirected = error;
    }

    expect(redirected).toBeInstanceOf(Response);
    if (redirected instanceof Response) {
      expect(redirected.status).toBe(307);
      expect(redirected.headers.get("location")).toBe("/operator/calls");
    }
  });
});
