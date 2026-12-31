// Independent v1 wire answers for the Python regression. No application imports.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

function frame(bytes) {
  const prefix = Buffer.alloc(4);
  prefix.writeUInt32BE(bytes.length);
  return Buffer.concat([prefix, bytes]);
}

const expected = {
  seq: Number.MAX_SAFE_INTEGER,
  v: 1,
  values: [
    ["null"], ["bool", false], ["bool", true],
    ["integer", "0"], ["integer", "-1"],
    ["integer", "-9223372036854775808"], ["integer", "9223372036854775807"],
    ["real", "0000000000000000"], ["real", "8000000000000000"],
    ["real", "0000000000000001"], ["real", "7fefffffffffffff"],
    ["real", "3ff0000000000001"],
    ["text", "e\u0301 🎏\u0000"], ["blob", "AP7/gA=="],
  ],
};
const answer = frame(Buffer.from(JSON.stringify(expected)));
const input = readFileSync(0);
assert.deepEqual(input, answer);
assert.equal(input.readUInt32BE(), input.length - 4);
const { values } = JSON.parse(input.subarray(4).toString("utf8"));
assert.deepEqual(values.slice(3, 7).map(([, n]) => BigInt(n)), [
  0n, -1n, -(1n << 63n), (1n << 63n) - 1n,
]);
assert.deepEqual(values.slice(7, 12).map(([, bits]) => Buffer.from(bits, "hex").readDoubleBE()), [
  0, -0, Number.MIN_VALUE, Number.MAX_VALUE, 1 + Number.EPSILON,
]);
assert.deepEqual(Buffer.from(values.at(-1)[1], "base64"), Buffer.from([0, 254, 255, 128]));

const malformed = [
  answer.subarray(0, -1),
  Buffer.concat([answer, answer]),
  frame(Buffer.from('\ufeff{}')),
  frame(Buffer.from('{"x":{"k":1,"\\u006b":2}}')),
  frame(Buffer.from('{"n":9007199254740992}')),
  frame(Buffer.from('{"n":1.0}')),
  frame(Buffer.from('{"s":"\\ud800"}')),
];
process.stdout.write(JSON.stringify({
  frame: answer.toString("hex"),
  malformed: malformed.map((bytes) => bytes.toString("hex")),
}));
