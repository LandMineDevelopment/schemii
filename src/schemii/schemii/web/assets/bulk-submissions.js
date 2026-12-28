import { requestJson } from "#common/http.js";

// Persist one opaque key per interrupted request, never SQL or a target.
// Every read and settlement still requires the authenticated workspace owner.
export function bulkSubmissions(workspace, base, signal) {
  const prefix = `schemii.bulk.${workspace.id}.`;
  const unknown = "Submission not confirmed. Use Check submission before starting or resuming a job.";
  function pending() {
    try {
      return Object.keys(localStorage).find(key => key.startsWith(prefix))?.slice(prefix.length);
    } catch {
      throw new Error("Enable browser storage to check interrupted requests and start bulk jobs.");
    }
  }

  async function submit(path, body) {
    if (pending()) throw new Error(unknown);
    const submissionKey = `${Date.now()}_${crypto.randomUUID().replaceAll("-", "")}`;
    try {
      localStorage.setItem(prefix + submissionKey, "pending");
    } catch {
      throw new Error("Could not save the submission key. No job was submitted.");
    }
    try {
      const job = await requestJson(path, { method: "POST", body: { ...body, submissionKey }, signal });
      if (!job?.id) throw new Error(unknown);
      localStorage.removeItem(prefix + submissionKey);
      return job;
    } catch (error) {
      // Recognized input rejections precede admission. A transport failure,
      // including an unreadable success response, requires a receipt check.
      if ([403, 404, 409, 410, 422].includes(error.status) && error.code !== "request_failed") {
        localStorage.removeItem(prefix + submissionKey);
        throw error;
      }
      throw new Error(unknown);
    }
  }

  async function resolve() {
    const submissionKey = pending();
    if (!submissionKey) return { message: "No interrupted submission." };
    let result;
    try {
      result = await requestJson(`${base}/resolve-submission`, { method: "POST", body: { submissionKey }, signal });
    } catch (error) {
      if (error.code !== "bulk_submission_expired") throw error;
      result = { status: "expired" };
    }
    const messages = {
      accepted: "Submission accepted. Check saved progress before starting another write.",
      not_accepted: "Submission was not accepted. Review again to start or resume.",
      deleted: "Submission was accepted and its job record was deleted. Check the database before another write.",
      expired: "Receipt expired. Its outcome is unknown. Check saved jobs and the database before another write.",
    };
    if (!Object.hasOwn(messages, result?.status) || (result.status === "accepted" && !result.jobId)) throw new Error(unknown);
    localStorage.removeItem(prefix + submissionKey);
    return { message: messages[result.status], jobId: result.jobId };
  }

  return { submit, resolve, pending };
}
