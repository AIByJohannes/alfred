const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");
const fs = require("node:fs");

test("resetting the microphone removes stale Gradio constraints", async () => {
  const mediaDevices = { getUserMedia: async ({audio}) => audio };
  const values = new Map();
  const window = {localStorage: {
    getItem: key => values.get(key),
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  }};
  vm.runInNewContext(fs.readFileSync("app/microphone.js", "utf8"), {
    navigator: {mediaDevices}, window, MutationObserver: class {},
    document: {readyState: "loading", addEventListener() {}},
  });
  const capture = () => mediaDevices.getUserMedia({audio: {deviceId: {exact: "old"}}});
  window.alfredMicrophone.setSelectedDeviceId("usb");
  assert.equal((await capture()).deviceId.ideal, "usb");
  window.alfredMicrophone.setSelectedDeviceId("default");
  assert.equal(await capture(), true);
});
