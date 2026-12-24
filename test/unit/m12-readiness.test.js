import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";


test("README documents beta tag and local tarball install paths", async () => {
  const readme = await readFile("README.md", "utf8");

  assert.match(readme, /npm Beta 安装/);
  assert.match(readme, /npm\.cmd install -g @dongh4o\/wechat-ilink-bridge@beta/);
  assert.match(readme, /dongh4o-wechat-ilink-bridge-0\.2\.0\.tgz/);
  assert.match(readme, /已可通过 `@dongh4o\/wechat-ilink-bridge@beta` 安装/);
});
