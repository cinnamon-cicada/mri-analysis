import { readFileSync } from "fs";
import { deleteObject, getBytes, ref, uploadBytes } from "firebase/storage";
import { afterAll, beforeAll, describe, it } from "vitest";
import { assertFails, initializeTestEnvironment } from "@firebase/rules-unit-testing";

let testEnv;

// Minimal gzip magic bytes; the rules never look at the payload.
const gzipBytes = new Uint8Array([0x1f, 0x8b, 0x08, 0x00]);

beforeAll(async () => {
  testEnv = await initializeTestEnvironment({
    projectId: "mri-analysis-rules-test",
    storage: {
      rules: readFileSync("../storage.rules", "utf8"),
      host: "127.0.0.1",
      port: 9199,
    },
  });
});

afterAll(async () => {
  await testEnv.cleanup();
});

describe("storage.rules — uploads/{fileName}", () => {
  it("denies an unauthenticated upload, even when correctly typed and named", async () => {
    const unauth = testEnv.unauthenticatedContext();
    const fileRef = ref(unauth.storage(), "uploads/job123.nii.gz");
    await assertFails(uploadBytes(fileRef, gzipBytes, { contentType: "application/gzip" }));
  });

  it("denies an authenticated upload", async () => {
    const auth = testEnv.authenticatedContext("user1", { job_id: "job123" });
    const fileRef = ref(auth.storage(), "uploads/job123.nii.gz");
    await assertFails(uploadBytes(fileRef, gzipBytes, { contentType: "application/gzip" }));
  });

  it("denies client reads, overwrites and deletes of an existing scan", async () => {
    const path = "uploads/existing.nii.gz";
    await testEnv.withSecurityRulesDisabled(async (admin) => {
      await uploadBytes(ref(admin.storage(), path), gzipBytes, { contentType: "application/gzip" });
    });
    const fileRef = ref(testEnv.unauthenticatedContext().storage(), path);
    await assertFails(getBytes(fileRef));
    await assertFails(uploadBytes(fileRef, gzipBytes, { contentType: "application/gzip" }));
    await assertFails(deleteObject(fileRef));
  });
});

describe("storage.rules — default deny", () => {
  it("denies writes to any path outside uploads/", async () => {
    const unauth = testEnv.unauthenticatedContext();
    const fileRef = ref(unauth.storage(), "other/job123.nii.gz");
    await assertFails(uploadBytes(fileRef, gzipBytes, { contentType: "application/gzip" }));
  });
});
