import { createFileRoute } from "@tanstack/react-router";

import { CallDetail } from "@/components/call-detail";
import { TicketActions } from "@/components/ticket-actions";

export const CallDetailPage = () => {
  const { callId } = Route.useParams();
  return (
    <>
      <CallDetail callId={callId} />
      <TicketActions callId={callId} />
    </>
  );
};

export const Route = createFileRoute("/_operator/operator/calls/$callId")({
  component: CallDetailPage,
});
