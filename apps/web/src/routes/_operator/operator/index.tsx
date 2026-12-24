import { createFileRoute, redirect } from "@tanstack/react-router";

// A root pathless layout needs a child before TanStack Router will generate it alongside `/`.
// This session-entry redirect supplies that child without implementing Task 7's queue page.
export const Route = createFileRoute("/_operator/operator/")({
  beforeLoad: () => {
    // oxlint-disable-next-line typescript/only-throw-error -- TanStack Router's redirect is thrown, by design
    throw redirect({ href: "/operator/sign-in" });
  },
});
