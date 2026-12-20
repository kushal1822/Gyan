import { notFound } from "next/navigation";
import { DevVoiceClient } from "./DevVoiceClient";

export default function DevVoicePage() {
  if (process.env.NODE_ENV === "production") {
    notFound();
  }
  return <DevVoiceClient />;
}
