import { test } from "node:test";
import assert from "node:assert/strict";
import { addressKey } from "../src/index.js";

test("an IPv4 address is its own key", () => {
  assert.equal(addressKey("203.0.113.9"), "203.0.113.9");
});

test("an IPv6 address is keyed by its /64, however it is written", () => {
  const key = "2001:db8:1:2/64";
  for (const ip of ["2001:db8:1:2::1", "2001:0DB8:0001:0002:aaaa:bbbb:cccc:dddd", "2001:db8:1:2:0:0:0:1", "2001:DB8:1:2::"]) assert.equal(addressKey(ip), key, ip);
  assert.notEqual(addressKey("2001:db8:1:3::1"), key);
  assert.equal(addressKey("::1"), "0:0:0:0/64");
  assert.equal(addressKey("fe80::1:2:3:4"), "fe80:0:0:0/64");
});

test("an IPv6 address is keyed by its /48 when asked", () => {
  assert.equal(addressKey("2001:db8:1:2::1", 3), "2001:db8:1/48");
  assert.equal(addressKey("2001:db8:1:ffff::1", 3), addressKey("2001:db8:1:2::1", 3));
  assert.equal(addressKey("203.0.113.9", 3), "203.0.113.9");
});

test("an IPv4-mapped IPv6 address is keyed as the IPv4 address", () => {
  assert.equal(addressKey("::ffff:203.0.113.9"), "203.0.113.9");
});

test("a missing, over-long or malformed address is refused", () => {
  for (const ip of [null, undefined, "", "1:2:3", "1::2::3", "2001:db8:1:2:3:4:5:6:7", "gggg::1", "a".repeat(46) + ":"]) assert.throws(() => addressKey(ip), { code: "bad_request" }, String(ip));
});
