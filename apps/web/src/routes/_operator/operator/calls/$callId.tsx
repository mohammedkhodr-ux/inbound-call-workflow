import { createFileRoute } from "@tanstack/react-router";

import { CallDetail } from "@/components/call-detail";

export const CallDetailPage = () => {
  const { callId } = Route.useParams();
  return <CallDetail callId={callId} />;
};

export const Route = createFileRoute("/_operator/operator/calls/$callId")({
  component: CallDetailPage,
});
