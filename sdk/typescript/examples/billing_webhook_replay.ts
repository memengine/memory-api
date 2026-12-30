import { MemoryOS } from "../src/index.js";

const billingEvent = {
  eventId: "billing_evt_001",
  customerId: "cust_123",
  plan: "Growth",
} as const;

let attempt = 0;

const mockedFetch: typeof fetch = async (input, init) => {
  attempt += 1;
  const url = input instanceof Request ? input.url : String(input);
  const headers = init?.headers ? new Headers(init.headers) : new Headers();
  const idempotencyKey = headers.get("Idempotency-Key");

  console.log(`Request ${attempt}: ${url}`);
  console.log(`  Idempotency-Key: ${idempotencyKey}`);

  return new Response(
    JSON.stringify({
      job_id: "job_billing_001",
      status: "queued",
      request_id: `req_replay_${attempt}`,
    }),
    {
      status: 200,
      headers: { "Content-Type": "application/json" },
    },
  );
};

async function main(): Promise<void> {
  const client = new MemoryOS(
    "mem_synthetic_billing_key",
    MemoryOS.DEFAULT_BASE_URL,
    MemoryOS.DEFAULT_TIMEOUT,
    mockedFetch,
  );

  for (let delivery = 1; delivery <= 2; delivery += 1) {
    const result = await client.add({
      externalUserId: billingEvent.customerId,
      messages: [
        {
          role: "assistant",
          content: `Subscription plan: ${billingEvent.plan}`,
        },
      ],
      source: MemoryOS.source("billing-service", {
        eventId: billingEvent.eventId,
      }),
      idempotencyKey: billingEvent.eventId,
    });
    console.log(`  Response ${delivery}: status=${result.status}, jobId=${result.jobId}`);
  }
}

void main();