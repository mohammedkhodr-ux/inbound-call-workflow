import { Outlet, createFileRoute } from "@tanstack/react-router";

import { OperatorShell } from "@/components/operator-shell";
import { OperatorI18nProvider } from "@/operator/i18n";

export const OperatorLayout = () => (
  <OperatorI18nProvider>
    <OperatorShell>
      <Outlet />
    </OperatorShell>
  </OperatorI18nProvider>
);

export const Route = createFileRoute("/_operator")({
  component: OperatorLayout,
});
