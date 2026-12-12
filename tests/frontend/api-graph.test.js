import assert from "node:assert/strict";
import test from "node:test";

import { buildApiMapModel } from "../../src/schemii/schemii/web/assets/api-map.js";

test("API graph connects operations to request, response, and nested schemas", () => {
  const apiModel = buildApiMapModel({
    info: { title: "Graph API", version: "1" },
    paths: {
      "/widgets": {
        post: {
          tags: ["widgets"],
          requestBody: {
            content: {
              "application/json": { schema: { $ref: "#/components/schemas/WidgetCreate" } },
            },
          },
          responses: {
            201: {
              description: "Created",
              content: {
                "application/json": { schema: { $ref: "#/components/schemas/Widget" } },
              },
            },
          },
        },
        get: {
          tags: ["widgets"],
          responses: {
            200: {
              description: "Listed",
              content: {
                "application/json": {
                  schema: { type: "array", items: { $ref: "#/components/schemas/Widget" } },
                },
              },
            },
          },
        },
      },
    },
    components: {
      schemas: {
        WidgetCreate: {
          type: "object",
          properties: { owner: { $ref: "#/components/schemas/Owner" } },
        },
        Widget: {
          type: "object",
          properties: { owner: { $ref: "#/components/schemas/Owner" } },
        },
        Owner: { type: "object" },
        Unused: { type: "string" },
      },
    },
  });

  const operation = apiModel.operations.find(item => item.method === "post");
  const request = operation.request.content[0].contract;
  const response = operation.responses[0].content[0].contract;
  assert.equal(request.reference, "WidgetCreate");
  assert.equal(response.reference, "Widget");
  assert.equal(request.properties[0].contract.reference, "Owner");
  assert.equal(response.properties[0].contract.reference, "Owner");
});
