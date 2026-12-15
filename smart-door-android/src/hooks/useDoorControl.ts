import { useState, useCallback } from "react";
import { ref, push, set, onValue } from "firebase/database";
import { rtdb } from "@/lib/firebase";

// The door controller (Pi) writes door_status itself once the relay is really on.
// It may hold a command up to 10 s while a cooldown ends, so wait a bit longer.
const CONFIRM_TIMEOUT_MS = 15000;

function waitForUnlocked(timeoutMs: number): Promise<boolean> {
  return new Promise((resolve) => {
    let done = false;
    let unsubscribe: (() => void) | null = null;
    const finish = (ok: boolean) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      unsubscribe?.();
      resolve(ok);
    };
    const timer = setTimeout(() => finish(false), timeoutMs);
    unsubscribe = onValue(ref(rtdb!, "door_status"), (snap) => {
      if (snap.val() === "Unlocked") finish(true);
    });
    if (done) unsubscribe(); // callback can fire synchronously from cache
  });
}

export function useDoorControl(userEmail: string | null | undefined) {
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [status, setStatus] = useState<"idle" | "success" | "error">("idle");

  const unlockDoor = useCallback(async () => {
    if (!rtdb) return;
    setLoading(true);
    setMessage(null);
    setStatus("idle");

    try {
      // Listen first so a fast confirmation is not missed.
      const confirmed = waitForUnlocked(CONFIRM_TIMEOUT_MS);
      await set(push(ref(rtdb, "door_commands")), {
        command: "OPEN",
        timestamp: new Date().toISOString(),
        requestedBy: userEmail || "Admin",
        status: "PENDING",
      });
      if (await confirmed) {
        setMessage("Door unlocked. It locks again by itself.");
        setStatus("success");
      } else {
        setMessage("No response from the door. Check that the door controller is online.");
        setStatus("error");
      }
    } catch (e) {
      console.error("Door control error:", e);
      setMessage("Command failed. Check connection.");
      setStatus("error");
    } finally {
      setLoading(false);
      setTimeout(() => setMessage(null), 5000);
    }
  }, [userEmail]);

  return { loading, message, status, unlockDoor };
}
