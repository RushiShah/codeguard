"use client";

import { useParams } from "next/navigation";
import { ReviewPage } from "@/components/ReviewPage";

export default function PullReviewPage() {
  const params = useParams<{ pullId: string }>();
  const raw = params?.pullId;
  const pullId = typeof raw === "string" ? raw : "";
  // api.* rejects a non-UUID id with ApiError(400, "Invalid id"), shown in an ErrorBox.
  return <ReviewPage pullId={pullId} />;
}
