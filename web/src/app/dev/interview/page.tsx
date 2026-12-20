import { notFound } from "next/navigation";
import { DevInterviewClient } from "./DevInterviewClient";

export default function DevInterviewPage() {
  if (process.env.NODE_ENV === "production") {
    notFound();
  }
  return <DevInterviewClient />;
}
