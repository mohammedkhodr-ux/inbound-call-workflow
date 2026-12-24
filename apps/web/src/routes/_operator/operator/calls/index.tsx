import { createFileRoute } from "@tanstack/react-router";

import { CallQueue } from "@/components/call-queue";

export const CallQueuePage = () => <CallQueue />;

export const Route = createFileRoute("/_operator/operator/calls/")({
  component: CallQueuePage,
});
